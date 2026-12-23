"""Two people, one fleet: a member machine joins over TLS with an invite code, holds its own key, and is held to its invite.

Real daemons, real sockets and a real TLS listener on loopback. The certificate is made with the openssl program,
the way a person would; the test is skipped where it is missing.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from tz.daemon import members as mb
from tz.daemon.lifecycle import daemon_stop
from tz.daemon.listener import Listener
from tz.daemon.paths import fleet_dir
from tz.daemon.remote import link_of, name_machine

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))


@unittest.skipUnless(shutil.which("openssl"), "needs the openssl program to make a certificate")
class TestTwoPeopleOneFleet(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="tzn-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.hub, self.guest = os.path.join(self.tmp, "h"), os.path.join(self.tmp, "f")
        for d in (self.hub, self.guest):
            os.makedirs(d)
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run([*git, "init", "-q", os.path.join(self.hub, "repo")], check=True)
        subprocess.run([*git, "-C", os.path.join(self.hub, "repo"), "commit", "-q", "--allow-empty", "-m", "first"], check=True)
        subprocess.run([*git, "clone", "-q", os.path.join(self.hub, "repo"), os.path.join(self.guest, "repo")], check=True, capture_output=True)
        program = os.path.join(self.tmp, "shared.py")
        with open(program, "w", encoding="utf-8") as fh:
            fh.write('NAME = "shared"\nFLEET = {"rights": {"owner": ["steer"]}}\nTASKS = []\n')
        up = self.tz(self.hub, "owner", "up", program, "--daemon", "--home", self.hub, fleet=False)
        self.assertEqual(up.returncode, 0, up.stderr)
        self.addCleanup(daemon_stop, "shared", home=self.hub)
        self.assertEqual(self.tz(self.hub, "owner", "put", "notes/plan", "ship friday").returncode, 0)
        cert, key = os.path.join(self.tmp, "c.pem"), os.path.join(self.tmp, "k.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", key,
                        "-out", cert, "-days", "2", "-subj", "/CN=tz-test"], check=True, capture_output=True)
        self.heard: list[str] = []
        self.listener = Listener("shared", self.hub, "127.0.0.1", 0, cert, key, say=self.heard.append)
        threading.Thread(target=self.listener.serve, daemon=True).start()
        self.addCleanup(self.listener.stop)
        invite = mb.make_machine_invite(fleet_dir("shared", self.hub), "shared", kind="collaborator")
        self.url = f"tzn://127.0.0.1:{self.listener.port}/{invite['code']}#{self.listener.pin}"

    def tz(self, home: str, agent: str, *args: str, fleet: bool = True) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("TZ_")}
        env.update(PYTHONPATH=SRC, TZ_AGENT=agent, TZ_SEAT_FILE=os.path.join(home, f"seat-{agent}.json"), TZ_TELEMETRY="0",
                   XDG_STATE_HOME=os.path.join(home, "state"))  # each person is another login: one computer's id per state folder
        extra = ["-f", "shared", "--home", home] if fleet else []
        return subprocess.run([sys.executable, "-m", "tz", *args, *extra], cwd=os.path.join(home, "repo"), env=env, capture_output=True, text=True, timeout=60)

    def join(self) -> dict:
        got = self.tz(self.guest, "ana", "join", self.url, "--home", self.guest, fleet=False)
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.addCleanup(daemon_stop, "shared", home=self.guest)
        link = link_of(fleet_dir("shared", self.guest))
        self.machine = link["here"]
        self.ana = f"ana.{self.machine}"  # a member's seats live in its own namespace
        self.assertEqual((self.machine, link["net"]["fleet"]), (list(mb.members(fleet_dir("shared", self.hub)))[0], "shared"))
        return link

    def test_a_friend_joins_by_code_and_is_held_to_the_invite(self) -> None:
        self.join()
        folder = fleet_dir("shared", self.guest)
        with open(os.path.join(fleet_dir("shared", self.hub), "face", "key"), "rb") as fh:
            fleet_key = fh.read()
        for root, _dirs, files in os.walk(folder):
            for name in (n for n in files if os.path.isfile(os.path.join(root, n))):
                with open(os.path.join(root, name), "rb") as fh:
                    self.assertNotIn(fleet_key, fh.read(), f"a member never holds the fleet key ({name})")

        # (b) records cross both ways
        ok = self.tz(self.guest, self.ana, "put", "dogfood/tz-recv-empty", "tz recv prints nothing when empty")
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        got = self.tz(self.hub, "owner", "get", "dogfood/tz-recv-empty", "--full", "--jsonl")
        self.assertEqual(json.loads(got.stdout)["agent"], self.ana)
        self.assertIn("ship friday", self.tz(self.guest, self.ana, "get", "notes/plan").stdout)

        # (b) claims and overlap warnings cross both ways
        mine = self.tz(self.hub, "owner", "claim", "release.md", "cut 2.7.0")
        self.assertEqual(mine.returncode, 0, mine.stdout + mine.stderr)
        theirs = self.tz(self.guest, self.ana, "claim", "release.md", "me too")
        self.assertEqual(theirs.returncode, 0, theirs.stdout + theirs.stderr)  # across machines a claim only warns
        self.assertIn("note: owner also holds release.md", theirs.stdout + theirs.stderr)
        first = self.tz(self.guest, self.ana, "claim", "faq.md", "rewrite")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        second = self.tz(self.hub, "owner", "claim", "faq.md", "typo")
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)  # across machines a claim is a note, never a stop
        self.assertIn("note: ana", second.stdout + second.stderr)
        self.claims = (theirs.stdout + theirs.stderr, second.stdout + second.stderr)

        # (c) refusals, each exit 2 with a line that says why
        outside = self.tz(self.guest, self.ana, "put", "notes/plan", "ship monday")
        self.assertEqual(outside.returncode, 2, outside.stdout + outside.stderr)
        self.assertIn("key must start with one of: change/, dogfood/, finding/, handback/, note/", outside.stderr)
        steer = self.tz(self.guest, self.ana, "put", "dogfood/rule", "x", "--kind", "decision")
        self.assertEqual(steer.returncode, 2, steer.stdout + steer.stderr)
        self.assertIn("takes no --kind", steer.stderr)
        posing = self.tz(self.guest, "owner", "put", "dogfood/as-owner", "x")
        self.assertEqual(posing.returncode, 0, posing.stdout + posing.stderr)  # it is written, but as this machine's own owner
        seen = json.loads(self.tz(self.hub, "owner", "get", "dogfood/as-owner", "--json").stdout)
        self.assertIn(f"owner.{self.machine}", json.dumps(seen))
        self.assertNotIn('"owner"', json.dumps(seen))
        self.assertIn("ship friday", self.tz(self.hub, "owner", "get", "notes/plan").stdout)
        self.evidence = (outside.stderr, steer.stderr)
        self.assertEqual(self.tz(self.guest, self.ana, "done", "faq.md", "rewritten").returncode, 0)

        # (e) revoking cuts the link and keeps the records, with where they came from
        mb.revoke_machine(fleet_dir("shared", self.hub), self.machine)
        after = self.tz(self.guest, self.ana, "put", "dogfood/after", "x")
        self.assertEqual(after.returncode, 2, after.stdout + after.stderr)
        self.assertIn("removed from this fleet", after.stdout + after.stderr)
        kept = json.loads(self.tz(self.hub, "owner", "get", "dogfood/tz-recv-empty", "--full", "--jsonl").stdout)
        self.assertEqual(kept["agent"], self.ana)
        self.assertIn(self.machine, self.tz(self.hub, "owner", "get", f"member/{self.ana}").stdout)

    def test_a_signed_line_is_tied_to_its_machine_and_its_connection(self) -> None:
        link = self.join()
        folder, log_id = fleet_dir("shared", self.hub), link["net"]["log_id"]
        with open(os.path.join(fleet_dir("shared", self.guest), "face", mb.SEED_FILE), "rb") as fh:
            seed = fh.read()
        challenge = mb.new_challenge()
        line = mb.sign_hello(seed, log_id, self.machine, {"ops": {}}, challenge)
        self.assertEqual(mb.verify_signed(folder, log_id, line, challenge)[0], self.machine)
        with self.assertRaisesRegex(mb.Refused, "not signed"):  # a copied line, shown to a new connection
            mb.verify_signed(folder, log_id, line, mb.new_challenge())
        with self.assertRaisesRegex(mb.Refused, "not signed"):
            mb.verify_signed(folder, log_id, {**line, "hello": {"ops": {}, "x": 1}}, challenge)
        with self.assertRaisesRegex(mb.Refused, "not signed by a machine of this fleet"):  # a stranger cannot tell an unknown name from a bad key
            mb.verify_signed(folder, log_id, {**line, "machine": "nobody"}, challenge)
        late = mb.sign_hello(seed, log_id, self.machine, {"ops": {}}, challenge, now_ms=int(time.time() * 1000) - 10 * 60_000)
        with self.assertRaisesRegex(mb.Refused, "clock"):
            mb.verify_signed(folder, log_id, late, challenge)

    def test_silent_strangers_do_not_shut_a_member_out(self) -> None:
        """300 connections that say nothing, and one that sends a byte at a time. The door stays open, and all of them are gone in time."""
        import socket as _s
        from unittest import mock
        from tz.daemon import listener as ln

        self.join()
        quiet: list[_s.socket] = []
        self.addCleanup(lambda: [s.close() for s in quiet])
        with mock.patch.object(ln, "PROVE_S", 4.0):
            for _ in range(300):
                with contextlib.suppress(OSError):
                    quiet.append(_s.create_connection(("127.0.0.1", self.listener.port), timeout=5))
            self.assertLessEqual(len(self.listener.new), ln.STRANGERS_IP)
            got = self.tz(self.guest, "ana", "put", "dogfood/meanwhile", "here")
            self.assertEqual(got.returncode, 0, "a member gets in while they hold every place: " + got.stderr)
            end = time.monotonic() + 15
            while self.listener.new and time.monotonic() < end:
                with contextlib.suppress(OSError):
                    quiet[0].send(b"\x16")
                time.sleep(0.1)
            self.assertEqual(self.listener.new, {})
            got = self.tz(self.guest, "ana", "put", "dogfood/still", "here")
        self.assertEqual(got.returncode, 0, got.stderr)

    def test_many_calls_at_once_from_one_machine_all_get_through(self) -> None:
        self.join()
        self.assertEqual(self.tz(self.guest, "ana", "put", "dogfood/n", "x").returncode, 0)
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(40) as pool:
            got = list(pool.map(lambda n: self.tz(self.guest, f"ana{n % 8}", "put", f"dogfood/n{n}", "x"), range(40)))
        self.assertEqual([g.stderr for g in got if g.returncode], [])

    def test_a_member_older_than_the_hub_is_told_to_update_and_sends_nothing(self) -> None:
        self.join()
        before = self.tz(self.hub, "owner", "get", "dogfood/", "--jsonl").stdout
        with mock.patch.object(mb, "TZN", 3):  # the hub, in this process, now speaks a newer member protocol
            for verb in (("brief",), ("put", "dogfood/old", "x")):
                got = self.tz(self.guest, self.ana, *verb)
                self.assertEqual(got.returncode, 2, got.stdout + got.stderr)
                self.assertIn("this machine's tz is older than the hub's (member protocol 2 here, 3 there). Update tz here: uv tool upgrade thinkzero",
                              got.stdout + got.stderr)
        self.assertEqual(self.tz(self.hub, "owner", "get", "dogfood/", "--jsonl").stdout, before)
        self.assertEqual(self.tz(self.guest, self.ana, "put", "dogfood/new", "x").returncode, 0)

    def test_the_hub_turns_away_floods(self) -> None:
        self.join()
        import socket as _s
        import ssl as _ssl
        from tz.daemon import listener as ln

        def attempt(first: dict) -> dict:
            ctx = _ssl.SSLContext(_ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname, ctx.verify_mode = False, _ssl.CERT_NONE
            with ctx.wrap_socket(_s.create_connection(("127.0.0.1", self.listener.port), timeout=5)) as c:
                f = c.makefile("rb")
                self.assertIn("challenge", json.loads(f.readline()))
                c.sendall((json.dumps(first) + "\n").encode())
                return json.loads(f.readline() or b"{}")

        for _ in range(ln.FAILS):
            self.assertIn("not found", attempt({"tzn": 2, "join": {"code": "aaaa-bbbb-cccc", "pub": "00" * 32, "want": "x"}})["error"])
        folder = fleet_dir("shared", self.hub)
        code = mb.make_machine_invite(folder, "shared")["code"]
        self.assertIn("too many failed joins", attempt({"tzn": 2, "join": {"code": code, "pub": "00" * 32, "want": "x"}})["error"])
        self.assertEqual(self.tz(self.guest, "ana", "put", "dogfood/same-router", "x").returncode, 0)  # a member at that address still gets in
        # a stranger does not learn which names are members
        told = {attempt({"tzn": 2, "machine": m, "ts": int(time.time() * 1000), "sig": "00" * 64, "hello": {"ops": {}}})["error"] for m in (self.machine, "nobody")}
        self.assertEqual(len(told), 1, told)
        self.listener.fails.clear()
        self.assertNotIn(code, os.listdir(os.path.join(folder, "face", mb.INVITES_DIR)))  # the hub keeps a hash, not a code that works
        for _ in range(ln.FAILS + 1):  # another member protocol is told the fix, and is never counted as a failed join
            newer = attempt({"tzn": 3, "join": {"code": code, "pub": "00" * 32, "want": "x"}})["error"]
            self.assertEqual(newer, "the hub's tz is older than this machine's (member protocol 2 there, 3 here). "
                                    "Ask the fleet's owner to update tz there: uv tool upgrade thinkzero")
        older = attempt({"join": {"code": code, "pub": "00" * 32, "want": "x"}})["error"]
        self.assertIn("this machine's tz is older than the hub's (member protocol 1 here, 2 there). Update tz here", older)
        self.assertEqual(attempt({"tzn": 2, "join": {"code": code, "pub": mb.public_hex(b"\x05" * 32), "want": "bob"}})["machine"], "bob")


class TestRules(unittest.TestCase):
    rights = {"kind": "reporter", "prefixes": ["dogfood/", "contract/"], "claim": True, "steer": True}  # the kind decides, not the rest

    def write(self, key: str | None, kind: str = "evidence", priority: str = "low", board: str | None = None) -> str | None:
        return mb.record_refusal("m", self.rights, "ana.m", {"kind": kind, "priority": priority, "board": board, "key": key})

    def test_keys_and_rights(self) -> None:
        for key in ("dogfood/x", "dogfood/ana.m-3"):  # under its prefixes, and its own reports
            self.assertIsNone(self.write(key), key)
        for key in ("status/ana.m", "ask/owner/ana.m-1", "reply/owner", "status/owner", "notes/x", "contract/now", "dogfoodx", "handoff/ana.m"):  # no other key: mail goes by the member protocol's reply
            self.assertIn("may not write", self.write(key) or "", key)
        self.assertIn("never steers", self.write("dogfood/x", priority="standing") or "")
        self.assertIn("never steers", self.write("dogfood/x", priority="high") or "")
        self.assertIn("never steers", self.write("dogfood/x", board="ops") or "")
        self.assertIn("never steers", self.write("dogfood/x", kind="decision") or "")
        self.assertIn("keyed", self.write(None) or "")
        self.assertIn("keyed", self.write("dogfood/x\x1b[2J") or "")
        self.assertIn("may not claim", mb.tool_refusal("m", self.rights, "ana.m", "acquire_resource", {"scope": "a.py"}) or "")
        for tool in ("resource_policy", "spawn", "take", "note", "finish", "cancel", "invite", "offer"):
            self.assertIn(f"may not use {tool}: an invited machine never steers", mb.tool_refusal("m", self.rights, "ana.m", tool, {}) or "")
        self.assertIsNone(mb.tool_refusal("m", self.rights, "ana.m", "find", {"query": "x"}))

    def test_names_do_not_clash_with_the_hub_or_ssh_machines(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "face"))
            hub, ssh = name_machine(d, "ssh-machine-id", "spare-work")
            code = mb.make_machine_invite(d, "shared")["code"]
            got = mb.enroll_machine(d, "shared", code, mb.public_hex(b"\x03" * 32), ssh)
            self.assertEqual((got["hub"], got["machine"]), (hub, f"{ssh}-2"))
            code = mb.make_machine_invite(d, "shared")["code"]
            self.assertNotEqual(mb.enroll_machine(d, "shared", code, mb.public_hex(b"\x04" * 32), hub)["machine"].casefold(), hub.casefold())

    def test_a_lost_join_answer_can_be_asked_again(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "face"))
            code = mb.make_machine_invite(d, "shared")["code"]
            pub, other = mb.public_hex(b"\x01" * 32), mb.public_hex(b"\x02" * 32)
            first = mb.enroll_machine(d, "shared", code, pub, "ana-machine")
            self.assertEqual(mb.enroll_machine(d, "shared", code, pub, "something-else"), first)
            with self.assertRaisesRegex(mb.Refused, "already used"):
                mb.enroll_machine(d, "shared", code, other, "bob")
            mb.revoke_machine(d, first["machine"])
            with self.assertRaisesRegex(mb.Refused, "already used"):
                mb.enroll_machine(d, "shared", code, pub, "ana-machine")


if __name__ == "__main__":
    unittest.main()

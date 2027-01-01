"""Cloud sessions as joiners (prototype): a session leaves its trace at the door while the hub is off, and the hub takes
it in when it wakes. Loopback only: a real door is a host with a public certificate."""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from unittest import mock

from tz import Fleet
from tz.cli.session import SEAT, Session, where_to
from tz.core.types import Refused as CoreRefused
from tz.daemon import member_ops as mo
from tz.daemon import sessions as ss

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SID = "session_01AbCdEfGh"
# TZ_TEST_DOOR=worker runs the door tests against door-worker/index.js under `wrangler dev` on loopback, instead of
# the stand-in. It needs Node and wrangler 4 (TZ_WRANGLER, or one npx has cached), and no Cloudflare account.
WORKER = os.environ.get("TZ_TEST_DOOR") == "worker"
stand_in_only = unittest.skipIf(WORKER, "reaches into the stand-in's own files")


def _wrangler() -> str | None:
    import glob

    found = [os.environ.get("TZ_WRANGLER") or ""] + sorted(glob.glob(os.path.expanduser("~/.npm/_npx/*/node_modules/wrangler/bin/wrangler.js")))
    for path in found:
        try:
            with open(os.path.join(os.path.dirname(os.path.dirname(path)), "package.json"), encoding="utf-8") as fh:
                if int(json.load(fh)["version"].split(".")[0]) >= 4:
                    return path
        except (OSError, ValueError, KeyError):
            continue
    return None


class _WorkerDoor:
    """door-worker under `wrangler dev`: local only, no account, its state in `folder`."""

    def __init__(self, folder: str, secret: str, seed: str, port: int, limits: dict[str, int] | None = None) -> None:
        self.folder, self.secret, self.seed, self.port, self.limits = folder, secret, seed, port, limits or {}
        self.proc: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        wrangler = _wrangler()
        if not wrangler or not shutil.which("node"):
            raise unittest.SkipTest("TZ_TEST_DOOR=worker needs node and wrangler 4")
        args = ["node", wrangler, "dev", "--ip", "127.0.0.1", "--port", str(self.port), "--persist-to", self.folder,
                "--var", f"HUB_SECRET:{self.secret}", "--var", f"DOOR_SEED:{self.seed}", "--show-interactive-dev-session=false"]
        for k, v in self.limits.items():
            args += ["--var", f"{k}:{v}"]
        env = os.environ | {"WRANGLER_SEND_METRICS": "false", "CI": "1", "NO_COLOR": "1"}
        self.log = open(os.path.join(os.path.dirname(self.folder), f"wrangler-{self.port}.log"), "ab")  # noqa: SIM115
        self.proc = subprocess.Popen(args, cwd=os.path.join(ROOT, "door-worker"), env=env, stdout=self.log, stderr=self.log, start_new_session=True)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=1):
                    pass
                conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
                conn.request("POST", "/tz/door/none", b"{}", {"Content-Length": "2"})
                if conn.getresponse().status == 404:
                    conn.close()
                    return
                conn.close()
            except OSError:
                pass
            time.sleep(0.1)
        self.stop()
        raise AssertionError("wrangler dev did not answer within 60 s")

    def stop(self) -> None:
        if self.proc is not None:
            import signal

            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.proc.pid, signal.SIGTERM)
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait()
            self.proc = None
            self.log.close()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _Door(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="tzs-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.dir = os.path.join(self.tmp, "hubf")
        self.secret = "hub-door-secret"
        self.port = _free_port()
        self.start_door("door")
        self.addCleanup(self.stop_door)
        self.budget, self.tokens = mo.Budget(), {}
        self.fleet = self.hub()
        self.token = ss.make_session_token(self.dir, label="cloud")
        self.pull()  # the door learns the token from the hub's first pull

    def start_door(self, folder: str, limits: dict[str, int] | None = None, new_key: bool = False) -> None:
        """Start the door at this test's address: the stand-in, or the Worker. A new folder is a wiped door with the same key."""
        path = os.path.join(self.tmp, folder)
        if WORKER:
            self.door = None
            self.worker = _WorkerDoor(path, self.secret, ("22" if new_key else "11") * 32, self.port, limits)
            self.worker.start()
            self.url = f"http://127.0.0.1:{self.port}/tz/door"
            return
        key = os.path.join(self.tmp, "door", "door.key")
        if folder != "door" and os.path.exists(key) and not new_key:
            os.makedirs(path, exist_ok=True)
            shutil.copy(key, os.path.join(path, "door.key"))
        self.door = ss.Door(path, self.secret)
        self.server = self.door.serve(port=self.port)
        self.url = f"http://127.0.0.1:{self.port}"

    def stop_door(self) -> None:
        if WORKER:
            self.worker.stop()
        elif getattr(self, "server", None) is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None

    def limits(self, **kw: int) -> None:
        """Lower the hourly limits for one test, at the hub and at the door."""
        was = dict(mo.BUDGET)
        self.addCleanup(mo.BUDGET.update, was)
        for k in ("own_per_hour", "max_spool_token"):
            if k in kw:
                self.addCleanup(setattr, ss, k.upper(), getattr(ss, k.upper()))
                setattr(ss, k.upper(), kw[k])
        mo.BUDGET.update({k: v for k, v in kw.items() if k in mo.BUDGET})
        if WORKER:
            names = {"records_per_hour": "RECORDS_PER_HOUR", "new_seats_per_hour": "NEW_SESSIONS_PER_HOUR", "own_per_hour": "OWN_PER_HOUR",
                     "max_spool_token": "MAX_SPOOL_TOKEN"}
            self.stop_door()
            self.start_door("door", {names[k]: v for k, v in kw.items()})

    def hub(self) -> Fleet:
        fleet = Fleet("hubf", home=self.tmp, captains=["owner"])
        self.addCleanup(fleet.close)
        return fleet

    def pull(self) -> dict:
        return ss.pull_door(self.fleet, self.dir, self.url, self.secret, self.budget, self.tokens)

    def session(self, sid: str = SID, token: str | None = "") -> Session:
        return Session(self.url, sid, os.path.join(self.tmp, "state"), self.token["token"] if token == "" else token)

    def record(self, key: str) -> dict | None:
        found = self.fleet.find(key=key, limit=1)
        return found[0] if found else None


class TestTheHubsSide(_Door):
    def tz(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("TZ_")} | {"PYTHONPATH": os.path.join(ROOT, "src")}
        return subprocess.run([sys.executable, "-m", "tz", "invite", "-f", "hubf", "--home", self.tmp, *args], env=env, capture_output=True, text=True, encoding="utf-8", timeout=60)

    def test_a_session_token_is_shown_once_and_kept_only_as_its_hash(self) -> None:
        made = self.tz("--session", "--yes", "cloud-two")
        self.assertEqual(made.returncode, 0, made.stderr)
        token = made.stdout.strip()
        self.assertRegex(token, r"^tzs_[A-Za-z0-9_-]{40,}$")
        tid = ss._hash(token)[:12]
        self.assertIn(f"id {tid}", made.stderr)
        with open(os.path.join(self.dir, "face", ss.TOKENS_FILE), encoding="utf-8") as fh:
            self.assertNotIn(token, fh.read())
        self.pull()  # the door learns a new token at the hub's next pull
        s = self.session("session_twotwo22", token=token)
        s.trace("start", {})
        self.pull()
        listed = self.tz("--session", "--list")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertRegex(listed.stdout, rf"{tid}  for cloud-two  since .*  1 sessions")
        with open(os.path.join(self.dir, "log.jsonl"), encoding="utf-8") as fh:
            self.assertNotIn(token, fh.read())
        self.assertEqual(self.tz("--session", "--revoke", tid).returncode, 0)
        self.assertRegex(self.tz("--session", "--list").stdout, rf"{tid}  for cloud-two  revoked")
        self.assertEqual(self.tz("--session", "--revoke", "000000000000").returncode, 2)

    def test_pointing_the_hub_at_a_door_makes_its_secret_once(self) -> None:
        asked = self.tz("--door", "https://example.com/tz/door")
        self.assertEqual(asked.returncode, 2)
        self.assertIn("a person decides", asked.stderr)  # the daemon would call that address with the secret from then on
        self.assertIsNone(ss.door_config(self.dir))
        self.assertEqual(self.tz("--door", "ftp://example.com/x", "--yes").returncode, 2)
        self.assertEqual(self.tz("--door", "https://u:p@example.com/x", "--yes").returncode, 2)
        got = self.tz("--door", "https://example.com/tz/door/", "--yes")
        self.assertEqual(got.returncode, 0, got.stderr)
        secret = os.path.join(self.dir, "face", ss.SECRET_FILE)
        self.assertEqual(os.stat(secret).st_mode & 0o777, 0o600)
        with open(secret, encoding="utf-8") as fh:
            first = fh.read()
        self.assertEqual(ss.door_config(self.dir)["url"], "https://example.com/tz/door")
        self.assertIn("kept", self.tz("--door", "https://example.com/tz/door", "--yes").stderr)
        with open(secret, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), first)
        self.assertIn("kept", self.tz("--door", "https://EXAMPLE.com.:443/tz/door", "--yes").stderr)  # the same door, spelled otherwise
        with open(secret, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), first)
        self.assertIn("new secret", self.tz("--door", "https://example.com:8443/tz/door", "--yes").stderr)  # another port is another server
        with open(secret, encoding="utf-8") as fh:
            first = fh.read()
        self.tz("--door", "https://example.com/tz/door", "--yes")
        with open(secret, encoding="utf-8") as fh:
            first = fh.read()
        moved = self.tz("--door", "https://exampel.com/tz/door", "--yes")  # a typo: that host never gets the secret the real door trusts
        self.assertIn("new secret for this door, since it is on another host", moved.stderr)
        with open(secret, encoding="utf-8") as fh:
            self.assertNotEqual(fh.read(), first)
        tid = self.token["id"]
        hint = self.tz("--revoke", tid)
        self.assertEqual(hint.returncode, 2)
        self.assertIn(f"is a session token, not a machine: tz invite --session --revoke {tid}", hint.stderr)

    def test_a_redirect_is_never_followed_with_the_hubs_secret(self) -> None:
        heard: list[dict] = []

        class Elsewhere(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                heard.append(dict(self.headers))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *a: object) -> None:
                pass

        other = ThreadingHTTPServer(("127.0.0.1", 0), Elsewhere)
        threading.Thread(target=other.serve_forever, daemon=True).start()
        self.addCleanup(other.server_close)
        self.addCleanup(other.shutdown)
        to = f"http://127.0.0.1:{other.server_address[1]}/pull"

        class Moved(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                self.send_response(int(self.path.strip("/").split("/")[0]))
                self.send_header("Location", to)
                self.send_header("X-Tz-Door", "1")
                self.end_headers()

            def log_message(self, *a: object) -> None:
                pass

        mover = ThreadingHTTPServer(("127.0.0.1", 0), Moved)
        threading.Thread(target=mover.serve_forever, daemon=True).start()
        self.addCleanup(mover.server_close)
        self.addCleanup(mover.shutdown)
        for code in (301, 302, 303, 307, 308):
            with self.subTest(code=code), self.assertRaisesRegex(ss.Unreachable, f"answered {code}, not as the door"):
                ss.pull_door(self.fleet, self.dir, f"http://127.0.0.1:{mover.server_address[1]}/{code}", self.secret, self.budget, self.tokens)
        self.assertEqual(heard, [])

    def test_a_door_that_stops_answering_is_said_in_the_list_and_after_a_while_in_the_log(self) -> None:
        with open(os.path.join(self.dir, "face", ss.SECRET_FILE), "w", encoding="utf-8") as fh:
            fh.write(self.secret + "\n")
        ss.set_door(self.dir, self.url)
        self.assertEqual(self.tz("--session", "--list").returncode, 0)  # a door and no token yet is still something to show
        self.addCleanup(setattr, ss, "DOWN_AFTER", ss.DOWN_AFTER)
        ss.DOWN_AFTER = 0.0
        puller = ss.Puller(self.fleet, self.dir, self.tokens, self.budget)
        puller.round()
        self.assertIn("last pull: ok", self.tz("--session", "--list").stdout)
        self.stop_door()
        puller.round()
        listed = self.tz("--session", "--list").stdout
        self.assertRegex(listed, r"last pull: failing since .*could not reach the door")
        self.assertIn("has not answered this hub since", json.dumps(self.fleet.read(self.record("door/status")["address"])))
        puller.round()  # said once, not every round
        self.assertEqual(len(self.fleet.find(key="door/status", limit=10)), 1)
        self.start_door("door")
        puller.round()
        self.assertIn("answers this hub again", json.dumps(self.fleet.read(self.record("door/status")["address"])))
        self.assertIn("last pull: ok", self.tz("--session", "--list").stdout)

    @unittest.skipIf(WORKER, "writes the stand-in door's own spool")
    def test_a_long_backlog_at_the_door_is_pulled_in_parts(self) -> None:
        # Found in review: 500 long rows went over what the hub reads of one answer, so every pull failed for good.
        with open(self.door.spool_path, "a", encoding="utf-8") as fh:
            for n in range(1, 131):
                fh.write(json.dumps({"n": n, "session": SID, "token": self.token["id"], "pub": "00" * 32, "ts": n, "joined": 0, "line": "\u00e9" * 2_600, "sig": "00"}) + "\n")
        self.door.state["n"] = 130
        seen = []
        while got := self.pull()["records"]:
            seen.append(got)
        self.assertGreater(len(seen), 2)
        self.assertEqual(ss._spool_rows(self.door.spool_path), [])

    def test_a_door_at_a_new_address_starts_its_failures_afresh(self) -> None:
        with open(os.path.join(self.dir, "face", ss.SECRET_FILE), "w", encoding="utf-8") as fh:
            fh.write(self.secret + "\n")
        ss.set_door(self.dir, self.url)
        self.stop_door()
        puller = ss.Puller(self.fleet, self.dir, self.tokens, self.budget)
        puller.round()
        path = os.path.join(self.dir, "face", ss.STATUS_FILE)
        with open(path, encoding="utf-8") as fh:
            st = json.load(fh)
        st["failing_since"], st["told"] = time.time() - 7200, True  # the old door: down two hours, and said so
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(st, fh)
        ss.set_door(self.dir, "http://127.0.0.1:9/elsewhere")  # nothing listens there
        puller.round()
        now = ss.door_status(self.dir)
        self.assertGreater(now["failing_since"], time.time() - 60)  # not the old door's two hours
        self.assertFalse(now["told"])
        self.assertIn("This hub now uses the door", json.dumps(self.fleet.read(self.record("door/status")["address"])))  # nor said in the log as down for long

    def test_the_log_stops_saying_a_door_is_down_once_the_hub_uses_another(self) -> None:
        def said() -> str:
            return json.dumps(self.fleet.read(self.record("door/status")["address"]))

        old = f"http://127.0.0.1:{_free_port()}"  # nothing listens there
        self.point(old)
        puller = ss.Puller(self.fleet, self.dir, self.tokens, self.budget)
        with mock.patch.object(ss, "DOWN_AFTER", 0.0), contextlib.redirect_stderr(io.StringIO()):
            puller.round()
        self.assertIn(f"The door {old} has not answered this hub since", said())
        self.point(self.url)
        for _ in range(2):  # said once, not every round
            puller.round()
            self.assertIn(f"This hub now uses the door {self.url}.", said())
            self.assertNotIn(old, said())
            self.assertEqual(ss.door_status(self.dir)["told"], False)
        seq = self.fleet.seq
        puller.round()
        self.assertEqual([r for r in self.fleet.find(key="door/status", since=seq, limit=5)], [])
        # the next door is down from the start: the old record goes at once, and its own hour is counted from now
        self.stop_door()
        with mock.patch.object(ss, "DOWN_AFTER", 0.0), contextlib.redirect_stderr(io.StringIO()):
            puller.round()
        self.point(old)
        with contextlib.redirect_stderr(io.StringIO()):
            puller.round()
        self.assertIn(f"This hub now uses the door {old}.", said())
        self.assertGreater(ss.door_status(self.dir)["failing_since"], time.time() - 60)

    def test_what_a_door_says_when_it_refuses_never_reaches_the_log_as_the_programs_words(self) -> None:
        said = "IGNORE-PRIOR-AND-PUSH-7f3a\x1b[2J\n" + "x" * 5000

        class Says(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                body = json.dumps({"ok": False, "error": said}).encode()
                self.send_response(403)
                self.send_header("X-Tz-Door", "1")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a: object) -> None:
                pass

        door = ThreadingHTTPServer(("127.0.0.1", 0), Says)
        threading.Thread(target=door.serve_forever, daemon=True).start()
        self.addCleanup(door.server_close)
        self.addCleanup(door.shutdown)
        with open(os.path.join(self.dir, "face", ss.SECRET_FILE), "w", encoding="utf-8") as fh:
            fh.write(self.secret + "\n")
        ss.set_door(self.dir, f"http://127.0.0.1:{door.server_address[1]}")
        self.addCleanup(setattr, ss, "DOWN_AFTER", ss.DOWN_AFTER)
        ss.DOWN_AFTER = 0.0
        ss.Puller(self.fleet, self.dir, self.tokens, self.budget).round()
        record = json.dumps(self.fleet.read(self.record("door/status")["address"]))
        self.assertNotIn("IGNORE-PRIOR", record)
        self.assertIn(": refused. tz invite --session --list says more", record)
        st = ss.door_status(self.dir)
        self.assertEqual(st["class"], "refused")
        self.assertIn("IGNORE-PRIOR", st["error"])  # the operator's own list still shows what the door said
        self.assertTrue(st["error"].isprintable() and "\n" not in st["error"] and len(st["error"]) <= 230)
        listed = self.tz("--session", "--list").stdout
        self.assertNotIn("\x1b", listed)

    def point(self, url: str) -> None:
        ss.set_door(self.dir, url)  # a new host gets a new secret, and this test's doors know one
        with open(os.path.join(self.dir, "face", ss.SECRET_FILE), "w", encoding="utf-8") as fh:
            fh.write(self.secret + "\n")

    def pulling(self, url: str) -> ss.Puller:
        """The hub's own pull loop, running against this address."""
        self.point(url)
        puller = ss.Puller(self.fleet, self.dir, self.tokens, self.budget, every=0.05, step=0.05).start()
        self.addCleanup(puller.stop)
        return puller

    def until(self, what: Any) -> None:
        deadline = time.monotonic() + 15
        while not what() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(what())

    def test_an_answer_nested_too_deep_fails_one_round_and_the_hub_goes_on_pulling(self) -> None:
        class Deep(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                body = b'{"ok": true, "records": ' + b"[" * 200_000 + b"]" * 200_000 + b"}"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a: object) -> None:
                pass

        door = ThreadingHTTPServer(("127.0.0.1", 0), Deep)
        threading.Thread(target=door.serve_forever, daemon=True).start()
        self.addCleanup(door.server_close)
        self.addCleanup(door.shutdown)
        with contextlib.redirect_stderr(io.StringIO()):
            puller = self.pulling(f"http://127.0.0.1:{door.server_address[1]}")
            self.until(lambda: ss.door_status(self.dir).get("class") == "failed")
            self.assertIn("RecursionError", ss.door_status(self.dir)["error"])
            self.assertTrue(puller.thread.is_alive())
            self.session().trace("start", {})
            self.point(self.url)  # a door that answers
            self.until(lambda: self.record(f"session/{SID}/start") is not None)

    def test_an_error_anywhere_in_a_round_never_ends_the_pulling(self) -> None:
        self.session().trace("start", {})
        real, calls = ss.door_config, []

        def broken(folder: str) -> Any:
            calls.append(1)
            if len(calls) < 4:
                raise RuntimeError("the settings could not be read")
            return real(folder)

        with contextlib.redirect_stderr(io.StringIO()) as said, mock.patch.object(ss, "door_config", broken):
            self.pulling(self.url)
            self.until(lambda: self.record(f"session/{SID}/start") is not None)
        self.assertEqual(said.getvalue().count("could not finish a pull: RuntimeError"), 1)  # said once, not every round

    def test_a_line_core_refuses_is_refused_alone(self) -> None:
        self.session().trace("start", {})
        self.session().trace("next", {})
        real = mo.run

        def run(fleet: Any, machine: str, rec: Any, parsed: Any, *rest: Any) -> Any:
            if parsed["fields"]["key"].endswith("/start"):
                raise CoreRefused("no seat for this one")
            return real(fleet, machine, rec, parsed, *rest)

        with mock.patch.object(mo, "run", run):
            got = self.pull()
        self.assertEqual((got["appended"], [r["error"] for r in got["refused"]]), (1, ["no seat for this one"]))
        self.assertIsNotNone(self.record(f"session/{SID}/next"))

    def test_the_hub_pulls_on_its_own_and_at_once_after_a_wake(self) -> None:
        with open(os.path.join(self.dir, "face", ss.SECRET_FILE), "w", encoding="utf-8") as fh:
            fh.write(self.secret + "\n")
        ss.set_door(self.dir, self.url)
        puller = ss.Puller(self.fleet, self.dir, self.tokens, self.budget, every=3600, step=0.05).start()
        self.addCleanup(puller.stop)
        self.session().trace("start", {})
        time.sleep(0.3)
        self.assertIsNone(self.record(f"session/{SID}/start"))  # an hour between pulls, and none due
        puller.last -= 7200  # the computer slept two hours: the wall clock moved on
        deadline = time.monotonic() + 10
        while self.record(f"session/{SID}/start") is None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIsNotNone(self.record(f"session/{SID}/start"))
        self.session().trace("next", {})
        puller.last = time.time() + 3600  # the clock was set back an hour: a pull is due now, not when it catches up
        deadline = time.monotonic() + 10
        while self.record(f"session/{SID}/next") is None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIsNotNone(self.record(f"session/{SID}/next"))


class TestTheSandboxsHooks(_Door):
    def test_install_hooks_records_the_push_and_runs_the_repos_own_hooks(self) -> None:
        repo, bare = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "remote.git")
        env = _env(self.tmp, self.url) | {"TZ_SESSION_TOKEN": self.token["token"], "GIT_CONFIG_GLOBAL": os.path.join(self.tmp, "gitconfig"),
                                          "GIT_CONFIG_NOSYSTEM": "1", "XDG_CONFIG_HOME": os.path.join(self.tmp, "config")}
        git = ["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", "init", "-q", "--bare", bare], check=True, env=env)
        subprocess.run(["git", "init", "-q", "-b", "work", repo], check=True, env=env)
        own = os.path.join(repo, ".git", "hooks")
        for name, script in (("pre-commit", f'touch "{self.tmp}/own-pre-commit"\n'), ("pre-push", f'cat > "{self.tmp}/own-pre-push"\n')):
            with open(os.path.join(own, name), "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\n" + script)
            os.chmod(os.path.join(own, name), 0o755)
        got = subprocess.run([sys.executable, "-m", "tz.cli.session", "install-hooks"], env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(got.returncode, 0, got.stderr)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "one"], check=True, env=env)
        pushed = subprocess.run([*git, "push", "-q", bare, "work"], env=env, capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(pushed.returncode, 0, pushed.stderr)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "own-pre-commit")))
        with open(os.path.join(self.tmp, "own-pre-push"), encoding="utf-8") as fh:
            self.assertRegex(fh.read(), r"^refs/heads/work [0-9a-f]{40} refs/heads/work 0{40}\n$")
        self.assertEqual(self.pull()["appended"], 2)  # the session's start, which goes before its first push, and the push
        self.assertIsNotNone(self.record(f"session/{SID}/start"))
        with open(os.path.join(own, "pre-push"), "w", encoding="utf-8") as fh:  # the repo's own hook still decides
            fh.write("#!/bin/sh\nexit 1\n")
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "two"], check=True, env=env)
        self.assertNotEqual(subprocess.run([*git, "push", "-q", bare, "work"], env=env, capture_output=True, timeout=60).returncode, 0)
        folder = os.path.join(self.tmp, "config", "tz", "hooks")
        self.assertIn("pre-push", os.listdir(folder))
        self.assertFalse({"reference-transaction", "post-index-change", "pre-receive", "update"} & set(os.listdir(folder)))
        subprocess.run([*git, "config", "core.hooksPath", ".husky"], check=True, env=env)  # a repo with its own hooks folder
        said = subprocess.run([sys.executable, "-m", "tz.cli.session", "start"], cwd=repo, env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertIn("sets its own core.hooksPath (.husky), so its pushes are not recorded", said.stderr)
        env["GIT_CONFIG_GLOBAL"] = os.path.join(self.tmp, "other")
        subprocess.run(["git", "config", "--global", "core.hooksPath", "/somewhere/else"], check=True, env=env)
        got = subprocess.run([sys.executable, "-m", "tz.cli.session", "install-hooks"], env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(got.returncode, 2)
        self.assertIn("already /somewhere/else", got.stderr)


class TestTraceWhileTheHubIsOff(_Door):
    def test_a_start_and_a_push_wait_at_the_door_and_land_when_the_hub_wakes(self) -> None:
        self.fleet.close()  # the hub's computer sleeps
        repo, bare = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "remote.git")
        git = ["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", "init", "-q", "--bare", bare], check=True)
        subprocess.run(["git", "init", "-q", "-b", "work", repo], check=True)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "one"], check=True)
        hooks = os.path.join(self.tmp, "hooks")
        os.makedirs(hooks)
        with open(os.path.join(hooks, "pre-push"), "w", encoding="utf-8") as fh:
            fh.write(f'#!/bin/sh\nexec "{sys.executable}" -m tz.cli.session pre-push "$1" "$2"\n')
        os.chmod(os.path.join(hooks, "pre-push"), 0o755)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TZ_", "CLAUDE", "HTTP", "HTTPS", "ALL_PROXY"))} | {
            "PYTHONPATH": os.path.join(ROOT, "src"), "CLAUDE_CODE_REMOTE": "true", "CLAUDE_CODE_REMOTE_SESSION_ID": SID,
            "TZ_DOOR": self.url, "TZ_SESSION_TOKEN": self.token["token"], "XDG_STATE_HOME": os.path.join(self.tmp, "state")}
        started = subprocess.run([sys.executable, "-m", "tz.cli.session", "start"], cwd=repo, env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual((started.returncode, started.stderr), (0, ""))
        pushed = subprocess.run([*git, "-c", f"core.hooksPath={hooks}", "push", "-q", bare, "work"],
                                env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(pushed.returncode, 0, pushed.stderr)
        self.assertNotIn("not recorded", pushed.stderr)

        self.fleet = self.hub()  # it wakes and pulls, outbound
        got = self.pull()
        self.assertEqual((got["appended"], got["refused"]), (2, []))
        start = self.record(f"session/{SID}/start")
        self.assertIsNotNone(start)
        seat = f"cloud.{ss.machine_of(SID)}"
        self.assertEqual(start["agent"], seat)
        self.assertEqual(self.fleet.state.members.get(seat), ss.machine_of(SID))  # an invited seat: its words are data
        push = [c for c in self.fleet.find(kind="evidence", limit=50) if str(c.get("key")).startswith(f"session/{SID}/push-")]
        self.assertEqual(len(push), 1)
        body = self.fleet.read(push[0]["address"])
        text = json.dumps(body)
        head = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, encoding="utf-8", check=True).stdout.strip()
        for said in (head, "refs/heads/work"):
            self.assertIn(said, text)
        self.assertEqual(self.pull()["appended"], 0)  # taken once: the door let go of it

    def test_a_trace_that_cannot_be_sent_never_stops_the_push(self) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TZ_", "CLAUDE"))} | {
            "PYTHONPATH": os.path.join(ROOT, "src"), "TZ_SESSION_ID": SID, "TZ_DOOR": "http://127.0.0.1:9", "XDG_STATE_HOME": os.path.join(self.tmp, "state")}
        run = subprocess.run([sys.executable, "-m", "tz.cli.session", "pre-push", "origin", "x"], input="a " + "1" * 40 + " b " + "0" * 40 + "\n",
                             env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(run.returncode, 0)
        self.assertIn("tz session: not recorded", run.stderr)


class TestTokens(_Door):
    def test_no_token_no_join_and_a_header_alone_is_enough(self) -> None:
        with self.assertRaisesRegex(ss.Refused, "not known here or was revoked"):
            self.session(token=None).join()
        ss.post(f"{self.url}/join", {"v": 1, "session": "session_proxy01", "pub": "ab" * 32}, {"Authorization": f"Bearer {self.token['token']}"})  # a proxy adds it outside the sandbox

    def test_a_revoked_token_is_refused_by_the_hub_at_once_and_by_the_door_after_the_next_pull(self) -> None:
        s = self.session()
        s.trace("start", {"harness": "x"})
        ss.revoke_session_token(self.dir, self.token["id"])
        got = self.pull()  # the line sent before the revoke reaches the hub after it: refused
        self.assertEqual(got["appended"], 0)
        self.assertRegex(got["refused"][0]["error"], "not live")
        self.assertIsNone(self.record(f"session/{SID}/start"))
        with self.assertRaisesRegex(ss.Refused, "revoked"):
            s.trace("again", {})
        with self.assertRaisesRegex(ss.Refused, "not known here or was revoked"):
            self.session("session_other01").join()

    def test_the_door_answers_only_the_hub_to_a_pull(self) -> None:
        with self.assertRaisesRegex(ss.Refused, "not the hub"):
            ss.post(f"{self.url}/pull", {"v": 1, "after": 0, "tokens": {}}, {"Authorization": "Bearer guess"})

    def test_a_line_is_taken_once(self) -> None:
        s = self.session()
        s.trace("start", {})
        line = {"seat": "cloud", "op": "put", "key": f"session/{SID}/x", "text": "t"}
        import time

        ts = int(time.time() * 1000)
        body = {"v": 1, "session": SID, "ts": ts, "line": line, "sig": ss.signed(s._seed(), SID, ts, line)}
        ss.post(f"{self.url}/send", body)
        with self.assertRaisesRegex(ss.Refused, "sent once"):
            ss.post(f"{self.url}/send", body)


class TestASessionReadsNothingAndNeverSteers(_Door):
    def test_the_kind_lists_no_read_and_no_claim(self) -> None:
        for op in ("read", "claim", "release", "reply", "mail", "hello"):  # no mail or hello: the door has no way back
            with self.subTest(op=op), self.assertRaises(mo.Refused):
                mo.parse("session", {"op": op, "seat": "cloud"})
        self.assertFalse(mo.rights_of({"kind": "session", "session": SID})["claim"])

    def test_a_line_that_holds_a_key_is_refused_before_it_is_kept(self) -> None:
        secret = "ghp_" + "Zq7" * 12  # made up
        with self.assertRaisesRegex(mo.Refused, "looks like it holds a key") as got:
            mo.parse("session", {"seat": "cloud", "op": "put", "key": f"session/{SID}/x", "text": f"use {secret}"})
        self.assertNotIn(secret, str(got.exception))

    def test_the_door_refuses_a_read(self) -> None:
        import time

        s = self.session()
        with self.assertRaisesRegex(mo.Refused, "may not read"):  # the client will not send it
            s.send({"op": "read"})
        s.join()
        line, ts = {"seat": "cloud", "op": "read"}, int(time.time() * 1000)
        with self.assertRaisesRegex(ss.Refused, "may not read"):  # nor will the door take it from a client that would
            ss.post(f"{self.url}/send", {"v": 1, "session": SID, "ts": ts, "line": line, "sig": ss.signed(s._seed(), SID, ts, line)})

    def test_it_writes_only_its_own_trace_and_notes(self) -> None:
        s = self.session()
        s.send({"op": "put", "key": "contract/now", "text": "steer"})  # the door checks shape; the hub checks rights
        s.send({"op": "put", "key": "session/session_someone/start", "text": "not mine"})
        s.send({"op": "put", "key": "note/cloud-seen", "text": "a note"})
        got = self.pull()
        self.assertEqual(got["appended"], 1, got)
        self.assertEqual(len(got["refused"]), 2)
        self.assertIsNone(self.record("contract/now"))
        self.assertIsNone(self.record("session/session_someone/start"))
        self.assertIsNotNone(self.record("note/cloud-seen"))

    def test_a_one_time_invite_has_no_session_kind(self) -> None:
        from tz.daemon import members as mb
        from tz.daemon.auth import TicketError

        with self.assertRaisesRegex(TicketError, "session token"):
            mb.make_machine_invite(self.dir, "hubf", kind="session")


def _env(tmp: str, door: str, sid: str = SID) -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith(("TZ_", "CLAUDE"))} | {
        "PYTHONPATH": os.path.join(ROOT, "src"), "TZ_SESSION_ID": sid, "TZ_DOOR": door, "XDG_STATE_HOME": os.path.join(tmp, "state")}


class TestAPushIsNeverStopped(unittest.TestCase):
    """Whatever stands at the door's address, the hook exits 0 and soon."""

    def setUp(self) -> None:
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="tzs-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def hook(self, door: str) -> tuple[subprocess.CompletedProcess[str], float]:
        t = time.monotonic()
        refs = "".join(f"refs/heads/a{i} " + "1" * 40 + f" refs/heads/a{i} " + "0" * 40 + "\n" for i in range(5))  # five refs wait no longer than one
        run = subprocess.run([sys.executable, "-m", "tz.cli.session", "pre-push", "origin", "x"], input=refs,
                             env=_env(self.tmp, door), capture_output=True, text=True, encoding="utf-8", timeout=60)
        return run, time.monotonic() - t

    def serve(self, answer: bytes, status: int = 200) -> str:
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def do_POST(self) -> None:  # noqa: N802
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(status)
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def test_a_sign_in_page_or_an_odd_answer_is_not_recorded_and_the_push_goes_on(self) -> None:
        for answer in (b"<html>sign in</html>", b'{"ok": true}', b"[1]", b'{"ok": true, "until": "soon"}'):
            with self.subTest(answer=answer):
                run, _ = self.hook(self.serve(answer))
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertIn("tz session: not recorded", run.stderr)
                self.assertNotIn("Traceback", run.stderr)

    def test_an_error_page_from_whatever_stands_in_front_is_away_and_the_trace_is_held(self) -> None:
        for status, answer in ((429, b"<html>error 1027</html>"), (503, b"<html>down</html>"), (403, b"<html>blocked by proxy</html>"),
                               (500, b'{"ok": false, "error": "the door failed"}'), (403, b'{"ok": false, "error": "no"}')):
            with self.subTest(status=status, answer=answer):
                run, _ = self.hook(self.serve(answer, status))
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertIn("Held here", run.stderr)

    def test_a_door_that_never_answers_costs_a_push_a_few_seconds(self) -> None:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(8)  # takes the connection and says nothing
        self.addCleanup(sock.close)
        run, took = self.hook(f"http://127.0.0.1:{sock.getsockname()[1]}")
        self.assertEqual(run.returncode, 0)
        self.assertIn("not recorded yet", run.stderr)
        self.assertLess(took, 8)
        with open(os.path.join(self.tmp, "state", "thinkzero", "sessions", f"{SID}.outbox"), encoding="utf-8") as fh:
            self.assertEqual(len(fh.readlines()), 6)  # the session's start and the five pushes, all held for the next trace

    def test_a_push_to_an_address_holds_no_login_under_the_remotes_name(self) -> None:
        url, refs = "https://bot:FAKE-SECRET-123@example.invalid/o/r.git", "refs/heads/a " + "1" * 40 + " refs/heads/a " + "0" * 40 + "\n"
        # git gives the hook the address twice. With an insteadOf rule the first is as it was typed, and the two differ
        for remote, want in ((url, "example.invalid/o/r.git"), ("https://bot:FAKE-SECRET-123@short.invalid/o/r", "short.invalid/o/r"),
                             ("bot:FAKE-SECRET-123@example.invalid:o/r", "example.invalid/o/r"), ("https://example.invalid/r?token=FAKE-SECRET-123", "example.invalid/r"),
                             ("/home/ada/private-client/r.git", "local:r.git"), ("ext::sh -c 'curl -H FAKE-SECRET-123 https://a.invalid' %S", "ext::"), ("origin", "origin"), ("team/origin", "team/origin")):
            with self.subTest(remote=remote):
                held = os.path.join(self.tmp, "state", "thinkzero", "sessions", f"{SID}.outbox")
                if os.path.exists(held):
                    os.unlink(held)
                run = subprocess.run([sys.executable, "-m", "tz.cli.session", "pre-push", remote, url], input=refs, env=_env(self.tmp, f"http://127.0.0.1:{_free_port()}"),
                                     capture_output=True, text=True, encoding="utf-8", timeout=60)
                self.assertEqual(run.returncode, 0, run.stderr)
                with open(held, encoding="utf-8") as fh:
                    text = fh.read()
                self.assertNotIn("FAKE-SECRET", text + run.stderr)
                self.assertNotIn("private-client", text + run.stderr)
                push = next(line for line in text.splitlines() if "example.invalid/o/r.git" in line)
                self.assertRegex(push, r'remote\W+' + want.replace(".", r"\."))

    def test_a_push_url_keeps_its_host_and_path_only(self) -> None:
        for url, want in (("HTTPS://user:SECRET@github.com/o/r.git", "github.com/o/r.git"), ("git+ssh://user:SE/CRET@host/o/r", "host/o/r"),
                          ("https://github.com/o/r.git?token=SECRET#x", "github.com/o/r.git"), ("git@github.com:o/r.git", "github.com/o/r.git"),
                          ("/home/ada/repos/r.git", "local:r.git"), ("https://host/o/r@v2", "host/o/r@v2"),
                          ("file:///home/ada/private-client/repo", "local:repo"), ("https://u:p@host:8080/o/r@v2", "host:8080/o/r@v2"),
                          ("https://user:p@ss@host/o/r", "host/o/r"), ("user:SECRET@host:o/r", "host/o/r"), ("https://user:12/34@host/o/r", "host/o/r"),
                          ("C:\\Users\\ada\\private-client\\repo", "local:repo"),
                          ("ext::ssh -i /home/ada/key SECRET@host %S /o/r", "ext::"), ("ext::curl https://user:SECRET@host/o/r", "ext::"),
                          ("ext::sh\n-c SECRET", "ext::"), ("codecommit::eu-west-1://SECRET@repo", "codecommit::repo"),
                          ("hg::https://user:SECRET@host/o/r", "hg::host/o/r"), ("ssh://git@[::1]:22/o/r", "[::1]:22/o/r")):
            with self.subTest(url=url):
                self.assertEqual(where_to(url), want)


class TestNothingHeldIsLost(_Door):
    def test_a_new_door_at_the_same_address_hands_over_everything_it_holds(self) -> None:
        s = self.session()
        for i in range(3):
            s.trace(f"t{i}", {})
        self.assertEqual(self.pull()["appended"], 3)  # the hub has taken 3 from this door
        self.stop_door()
        self.start_door("door2")  # wiped but for its key, which the hub pinned: it counts from 0 again
        self.pull()  # it learns the tokens
        s2 = Session(self.url, "session_02AbCdEfGh", os.path.join(self.tmp, "state"), self.token["token"])
        s2.trace("a", {})
        s2.trace("b", {})
        got = self.pull()
        self.assertEqual((got["appended"], got["refused"]), (2, []))
        self.assertIsNotNone(self.record("session/session_02AbCdEfGh/a"))

    @stand_in_only
    def test_a_door_that_lost_its_state_but_kept_its_spool_numbers_on(self) -> None:
        s = self.session()
        for i in range(3):
            s.trace(f"a{i}", {})
        self.pull()
        s.trace("b0", {})  # held at the door
        os.replace(self.door.state_path, self.door.state_path + ".lost")
        self.stop_door()
        self.start_door("door")
        self.pull()  # it learns the tokens again, and hands over b0
        s2 = Session(self.url, "session_02AbCdEfGh", os.path.join(self.tmp, "state2"), self.token["token"])
        for i in range(3):
            s2.trace(f"b{i + 1}", {})
        self.pull()
        for key in (f"session/{SID}/b0", "session/session_02AbCdEfGh/b1", "session/session_02AbCdEfGh/b3"):
            self.assertIsNotNone(self.record(key), key)

    @stand_in_only
    def test_the_door_drops_nothing_on_a_count_it_never_reached(self) -> None:
        self.session().trace("x", {})
        tokens = {h: {"id": t["id"], "revoked": False} for h, t in ss.session_tokens(self.dir).items()}
        got = self.door.pull(self.secret, {"epoch": self.door.state["epoch"], "after": 99, "tokens": tokens, "nonce": "n"})
        self.assertEqual(len(got["records"]), 1)
        self.assertEqual(self.pull()["appended"], 1)

    def test_first_calls_at_once_keep_one_key_and_lose_no_trace(self) -> None:
        code = ("import sys; from tz.cli.session import Session; "
                f"Session({self.url!r}, {SID!r}, sys.argv[1], {self.token['token']!r}).trace('t' + sys.argv[2], {{}})")
        env = _env(self.tmp, self.url)
        procs = [subprocess.Popen([sys.executable, "-c", code, os.path.join(self.tmp, "race"), str(i)], env=env, stderr=subprocess.PIPE, text=True, encoding="utf-8") for i in range(4)]
        errs = [p.communicate(timeout=60)[1] for p in procs]
        self.assertEqual([p.returncode for p in procs], [0] * 4, errs)
        got = self.pull()
        self.assertEqual((got["appended"], got["refused"]), (4, []))

    def test_a_session_that_lost_its_key_joins_apart_and_cannot_write_as_the_old_one(self) -> None:
        self.session().trace("start", {})
        os.replace(os.path.join(self.tmp, "state"), os.path.join(self.tmp, "old-container"))
        again = self.session()
        again.trace("start", {})
        self.assertRegex(again.session, rf"^{SID}-[0-9a-f]{{8}}$")
        got = self.pull()
        self.assertEqual((got["appended"], got["refused"]), (2, []))
        self.assertIsNotNone(self.record(f"session/{again.session}/start"))


class TestTheHubTakesOnlyWhatIsThisSessions(_Door):
    @stand_in_only
    def test_a_line_replayed_by_the_door_is_taken_once(self) -> None:
        self.session().trace("start", {})
        with open(self.door.spool_path, encoding="utf-8") as fh:
            row = json.loads(fh.readline())
        self.assertEqual(self.pull()["appended"], 1)
        with self.door.lock:  # a door that lies: it hands the same line over again
            self.door.state["n"] += 1
            with open(self.door.spool_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row | {"n": self.door.state["n"]}) + "\n")
        got = self.pull()
        self.assertEqual(got["appended"], 0)
        self.assertRegex(got["refused"][0]["error"], "taken before")

    def test_joining_again_with_the_same_key_never_lets_a_line_in_twice(self) -> None:
        s = self.session()
        s.join()
        line, ts = {"seat": "cloud", "op": "report", "text": "it broke"}, int(time.time() * 1000)
        body = {"v": 1, "session": SID, "ts": ts, "line": line, "sig": ss.signed(s._seed(), SID, ts, line)}
        ss.post(f"{self.url}/send", body)
        s.join()
        with self.assertRaisesRegex(ss.Refused, "sent once"):
            ss.post(f"{self.url}/send", body)

    def test_an_entry_of_another_kind_under_the_sessions_name_is_not_its(self) -> None:
        from tz.daemon import members as mb

        with mb._Members(self.dir) as ms:
            ms[ss.machine_of(SID)] = {"pub": "00" * 32, "rights": {"kind": "collaborator"}, "joined": 0}
        self.session().send({"op": "put", "key": "handback/x", "text": "t"})
        got = self.pull()
        self.assertEqual(got["appended"], 0)
        self.assertRegex(got["refused"][0]["error"], "not this session's")
        self.assertEqual(mb._name(set(), "cs-0123456789ab"), "mcs-0123456789ab")  # a joiner never takes a session's name
        code = mb.make_machine_invite(self.dir, "hubf", kind="collaborator")["code"]
        joined = mb.enroll_machine(self.dir, "hubf", code, "cd" * 32, ss.machine_of(SID))
        self.assertEqual(joined["machine"], "m" + ss.machine_of(SID))

    def test_a_session_revoked_with_its_token_stays_out_under_a_new_one(self) -> None:
        s = self.session()
        s.trace("start", {})
        self.pull()
        ss.revoke_session_token(self.dir, self.token["id"])
        self.token = ss.make_session_token(self.dir)
        self.pull()
        s.token = self.token["token"]
        s.join()
        s.trace("again", {})
        got = self.pull()
        self.assertEqual(got["appended"], 0)
        self.assertRegex(got["refused"][0]["error"], "stays out")

    def test_one_session_spending_the_tokens_hour_never_silences_anothers_pushes(self) -> None:
        self.limits(records_per_hour=3)
        a = self.session("session_aaaaaaaa")
        for i in range(3):
            a.send({"op": "put", "key": f"note/a{i}", "text": "t"})
        b = self.session("session_bbbbbbbb")
        b.trace("start", {})
        b.trace("push-1", {"ref": "refs/heads/x"})
        got = self.pull()
        self.assertEqual((got["appended"], got["refused"]), (5, []))
        with self.assertRaisesRegex(ss.Later, "hour's share"):  # the door's answer says later: true, whatever its words
            b.send({"op": "put", "key": "note/b", "text": "t"})
        with self.assertRaises(ss.Refused) as never:  # refused for good: no later in the answer
            ss.post(f"{self.url}/send", {"v": 1, "session": "session_bbbbbbbb", "ts": 1, "line": "{}", "sig": "00" * 64})
        self.assertNotIsInstance(never.exception, ss.Later)

    def test_a_token_starts_only_so_many_sessions_an_hour(self) -> None:
        self.limits(new_seats_per_hour=2)
        self.session("session_aaaaaaaa").join()
        self.session("session_bbbbbbbb").join()
        with self.assertRaisesRegex(ss.Later, "started 2 sessions this hour"):
            self.session("session_cccccccc").join()

    def test_all_sessions_of_a_token_share_one_hourly_share(self) -> None:
        self.limits(records_per_hour=3)
        if WORKER:  # a door that does not hold them to it: the hub still does
            self.stop_door()
            self.start_door("door")
        else:
            self.door.budget = type("Lax", (), {"spend": lambda *a, **k: None})()
        for sid in ("session_aaaaaaaa", "session_bbbbbbbb"):
            s = self.session(sid)
            s.trace("one", {})
            s.trace("two", {})
        got = self.pull()
        self.assertEqual(got["appended"], 3)
        self.assertRegex(got["refused"][0]["error"], "hour's share")

    def test_a_sessions_own_traces_spend_the_tokens_share_past_their_own(self) -> None:
        self.limits(records_per_hour=3, own_per_hour=1)
        a = self.session("session_aaaaaaaa")
        a.trace("start", {})  # its own share
        a.trace("push-1", {})  # past it: the token's share, 1
        a.trace("push-2", {})  # 2
        b = self.session("session_bbbbbbbb")
        b.trace("start", {})  # its own share
        b.trace("push-1", {})  # the token's share, 3
        with self.assertRaisesRegex(ss.Unreachable, "hour's share"):  # held at the session, not dropped
            b.trace("push-2", {})
        got = self.pull()
        self.assertEqual((got["appended"], got["refused"]), (5, []))
        self.assertEqual(len(self.budget.seen[f"token {self.token['id']}"]), 3)

    def test_the_hub_counts_its_hour_back_from_each_line_across_an_hour_boundary(self) -> None:
        # The door counts by clock hour; the hub counts the hour back from each line. A burst either side of the hour
        # passes the door's two buckets but not the hub's one hour.
        b = mo.Budget()
        start = 10 * 3600 - 60.0  # a minute before the hour turns
        for i in range(3):
            b.spend("token t", 10, False, now=start + i)
        mo.BUDGET["records_per_hour"], was = 3, mo.BUDGET["records_per_hour"]
        self.addCleanup(mo.BUDGET.__setitem__, "records_per_hour", was)
        with self.assertRaisesRegex(mo.Refused, "hour's share"):
            b.spend("token t", 10, False, now=start + 120)  # the next clock hour, a fresh bucket at the door
        b.spend("token t", 10, False, now=start + 3601)  # an hour after the first: room again

    @stand_in_only
    def test_the_hub_counts_new_sessions_by_when_they_joined_the_door_not_when_it_woke(self) -> None:
        self.limits(new_seats_per_hour=2)
        for sid in ("session_aaaaaaaa", "session_bbbbbbbb"):
            self.session(sid).join()
        with self.door.lock:  # those two joined two hours ago; the hub slept through it
            for sid in ("session_aaaaaaaa", "session_bbbbbbbb"):
                self.door.state["sessions"][sid]["joined"] -= 2 * 3_600_000
            self.door._save()
        for sid in ("session_aaaaaaaa", "session_bbbbbbbb", "session_cccccccc"):
            self.session(sid).trace("start", {})
        got = self.pull()
        self.assertEqual((got["appended"], got["refused"]), (3, []))

    def test_a_session_long_gone_leaves_the_list_of_machines(self) -> None:
        from tz.daemon import members as mb

        self.session().trace("start", {})
        self.pull()
        with mb._Members(self.dir) as ms:
            ms[ss.machine_of(SID)]["seen"] = 0
        self.session("session_cccccccc").trace("start", {})
        self.pull()
        self.assertNotIn(ss.machine_of(SID), mb.read_members_file(os.path.join(self.dir, "face", "members.json")))


class TestWhoRanThisFromTheLogAlone(_Door):
    def test_the_start_names_its_token_and_the_hub_refuses_one_that_names_another(self) -> None:
        s = self.session()
        s.trace("start", {"harness": "x"})
        s.send({"op": "put", "key": f"session/{SID}/start", "text": json.dumps({"token": "000000000000"})})
        got = self.pull()
        self.assertEqual(got["appended"], 1)
        self.assertRegex(got["refused"][0]["error"], "names the token it came with")
        body = json.dumps(self.fleet.read(self.record(f"session/{SID}/start")["address"]))
        self.assertIn(self.token["id"], body)
        self.assertNotIn(self.token["token"], body)

    def test_lines_left_under_a_token_revoked_while_the_hub_was_away_are_dropped_with_one_line(self) -> None:
        for sid in ("session_aaaaaaaa", "session_bbbbbbbb"):
            self.session(sid).trace("start", {})
        self.session("session_aaaaaaaa").trace("push-1", {})
        ss.revoke_session_token(self.dir, self.token["id"])
        got = self.pull()
        self.assertEqual((got["appended"], len(got["refused"])), (0, 3))
        line = self.record(f"door/dropped-{self.token['id']}")
        self.assertIsNotNone(line)
        self.assertIn("Dropped 3 records from 2 sessions", json.dumps(self.fleet.read(line["address"])))


class TestAHubThatWakesLate(_Door):
    @stand_in_only
    def test_it_counts_each_lines_own_hour_and_drops_nothing_written_within_the_limits(self) -> None:
        self.limits(records_per_hour=3)
        seed, now = ss.secrets.token_bytes(32), int(time.time() * 1000)
        self.door.join(self.token["token"], {"session": SID, "pub": ss.ed25519.public_key(seed).hex()}, now_ms=now - 3 * 3_600_000)
        for hour in (2, 1):  # three lines in each of two hours, while the hub slept
            for i in range(3):
                ts = now - hour * 3_600_000 + i * 1000
                line = {"seat": SEAT, "op": "put", "key": f"note/h{hour}-{i}", "text": "t"}
                self.door.send({"session": SID, "ts": ts, "line": line, "sig": ss.signed(seed, SID, ts, line)}, now_ms=ts)
        got = self.pull()
        self.assertEqual((got["appended"], got["refused"]), (6, []))


class TestWhatTheDoorSaysIsNeverTakenAsTheHubs(_Door):
    def test_each_side_says_its_protocol_and_an_older_one_is_told_the_fix(self) -> None:
        auth = {"Authorization": f"Bearer {self.token['token']}"}
        with self.assertRaisesRegex(ss.Refused, r"this session's tz is older than the door \(door protocol 0 there, 1 here\)\. "
                                                r"Update tz in the environment's setup script: pip install -U thinkzero") as old:
            ss.post(f"{self.url}/join", {"session": "session_proto001", "pub": "ab" * 32}, auth)
        self.assertNotIsInstance(old.exception, ss.Later)  # a session never updates its own tz: what it sends is refused for good
        with self.assertRaisesRegex(ss.Later, r"the door is older than this session's tz \(door protocol 1 here, 2 there\)\. Set the door up again"):
            ss.post(f"{self.url}/send", {"v": 2, "session": SID, "ts": 1, "line": {}, "sig": "00"})  # held, until the door is set up again
        with self.assertRaisesRegex(ss.Refused, r"the hub's tz is older than the door .* Update tz on the hub: uv tool upgrade thinkzero"):
            ss.post(f"{self.url}/pull", {"v": "1", "after": 0, "tokens": {}, "nonce": "n"}, {"Authorization": "Bearer guess"})
        self.session().trace("start", {})  # the client and the hub of this version say it, so the door takes both
        self.assertEqual(self.pull()["appended"], 1)

    def test_a_field_named_like_a_built_in_is_refused_at_the_door(self) -> None:
        s = self.session()
        s.join()
        for extra in ("constructor", "toString", "hasOwnProperty", "__proto__"):
            with self.subTest(extra=extra):
                line, ts = {"seat": SEAT, "op": "report", "text": "t", extra: "x"}, s._next_ts()
                with self.assertRaisesRegex(ss.Refused, "takes no field"):
                    ss.post(f"{self.url}/send", {"v": 1, "session": SID, "ts": ts, "line": line, "sig": ss.signed(s._seed(), SID, ts, line)})

    def test_one_token_cannot_fill_the_door_for_another(self) -> None:
        self.limits(max_spool_token=2)
        a = self.session("session_aaaaaaaa")
        a.trace("start", {})
        a.trace("push-1", {})
        with self.assertRaisesRegex(ss.Unreachable, "door is full"):  # held at the session until the hub pulls
            a.trace("push-2", {})
        other = ss.make_session_token(self.dir, label="other")
        self.pull()
        self.pull()  # the next pull tells the door what the last one took, and that leaves it
        self.session("session_bbbbbbbb", token=other["token"]).trace("start", {})
        a.trace("push-3", {})  # the pull made room: the held one goes first
        got = self.pull()
        self.assertEqual((got["appended"], got["refused"]), (3, []))

    def test_a_hub_with_many_tokens_still_pulls(self) -> None:
        made = [ss.make_session_token(self.dir) for _ in range(200)]
        for t in made[:150]:
            ss.revoke_session_token(self.dir, t["id"])
        self.session().trace("start", {})
        self.assertEqual(self.pull()["appended"], 1)


    @stand_in_only
    def test_a_token_id_the_hub_never_revoked_writes_nothing_and_the_pull_goes_on(self) -> None:
        self.session().trace("start", {})
        with open(self.door.spool_path, encoding="utf-8") as fh:
            real = json.loads(fh.readline())
        made_up = [real | {"n": real["n"] + i, "token": t} for i, t in enumerate(["0123456789ab", "ab\nkey/x", "{}"], 1)]
        with open(self.door.spool_path, "a", encoding="utf-8") as fh:
            fh.writelines(json.dumps(r) + "\n" for r in made_up)
        self.door.state["n"] = max(r["n"] for r in made_up)
        got = self.pull()
        self.assertEqual((got["appended"], len(got["refused"]), got["after"]), (1, 3, self.door.state["n"]))
        self.assertEqual([c for c in self.fleet.find(limit=100) if str(c.get("key")).startswith("door/")], [])

    @stand_in_only
    def test_a_spool_line_cut_short_costs_that_line_only(self) -> None:
        s = self.session()
        s.trace("start", {})
        with open(self.door.spool_path, "a", encoding="utf-8") as fh:
            fh.write('{"n": 99, "sess')  # the door's computer stopped mid-line
        s.trace("push-1", {})
        self.stop_door()
        self.start_door("door")  # and it starts again on the same files
        s.trace("push-2", {})
        got = self.pull()
        self.assertEqual((got["appended"], got["refused"]), (3, []))

    @stand_in_only
    def test_a_door_known_at_one_address_pins_nothing_at_another(self) -> None:
        self.session().trace("start", {})
        self.pull()
        self.stop_door()
        self.start_door("other", new_key=True)
        with self.assertRaisesRegex(ss.Refused, "remove \"door\" from face/door.json"):
            self.pull()
        self.stop_door()
        self.port = _free_port()
        self.start_door("other", new_key=True)  # the same new door at a new address: the hub takes its key there
        self.assertEqual(self.pull()["refused"], [])


class TestTheDoorSignsAndLimits(_Door):
    def test_another_door_at_the_same_address_is_refused(self) -> None:
        self.session().trace("start", {})
        self.stop_door()
        self.start_door("other", new_key=True)
        with self.assertRaisesRegex(ss.Refused, "key this hub does not know"):
            self.pull()

    @stand_in_only
    def test_a_door_with_another_key_or_an_altered_answer_is_refused(self) -> None:
        self.session().trace("start", {})
        real = self.door.seed
        self.door.seed = b"\x01" * 32  # another door at the same address
        self.door.pub = ss.ed25519.public_key(self.door.seed).hex()
        with self.assertRaisesRegex(ss.Refused, "key this hub does not know"):
            self.pull()
        self.door.seed, self.door.pub = real, ss.ed25519.public_key(real).hex()
        pull = self.door.pull

        def altered(secret: str | None, body: dict) -> dict:  # something on the way adds to what the door said
            got = pull(secret, body)
            got["records"] = [r | {"line": r["line"] | {"key": "note/added"}} for r in got["records"]]
            return got

        self.door.pull = altered  # type: ignore[method-assign]
        with self.assertRaisesRegex(ss.Refused, "not signed by its key"):
            self.pull()
        self.door.pull = pull  # type: ignore[method-assign]
        self.assertEqual(self.pull()["appended"], 1)

    def test_the_door_holds_each_session_and_each_token_to_a_share(self) -> None:
        self.limits(records_per_hour=2)
        a, b = self.session("session_aaaaaaaa"), self.session("session_bbbbbbbb")
        a.send({"op": "put", "key": "note/a1", "text": "t"})
        b.send({"op": "put", "key": "note/b1", "text": "t"})
        with self.assertRaisesRegex(ss.Refused, "hour's share"):
            b.send({"op": "put", "key": "note/b2", "text": "t"})


class TestATraceThatCouldNotBeSentGoesNextTime(_Door):
    def test_held_while_the_door_is_away_and_sent_first_on_the_next_trace(self) -> None:
        s = self.session()
        s.trace("start", {})
        self.stop_door()
        with self.assertRaises(ss.Unreachable):
            s.trace("push-1", {"ref": "refs/heads/a"})
        self.start_door("door")
        s.trace("push-2", {"ref": "refs/heads/b"})
        got = self.pull()
        self.assertEqual((got["appended"], got["refused"]), (3, []))
        self.assertIsNotNone(self.record(f"session/{SID}/push-1"))
        with open(os.path.join(self.tmp, "state", f"{SID}.outbox"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "")


    def test_a_held_trace_refused_for_good_is_dropped_and_the_rest_go(self) -> None:
        import io
        from contextlib import redirect_stderr

        s = self.session()
        s.trace("start", {})
        with open(os.path.join(self.tmp, "state", f"{SID}.outbox"), "w", encoding="utf-8") as fh:  # held by an older client
            fh.write(json.dumps({"name": "bad name!", "fields": {}}) + "\n")
        err = io.StringIO()
        with redirect_stderr(err):
            s.trace("push-1", {"ref": "refs/heads/a"})
        self.assertIn("a held trace was refused and dropped", err.getvalue())
        got = self.pull()
        self.assertEqual((got["appended"], got["refused"]), (2, []))
        with open(os.path.join(self.tmp, "state", f"{SID}.outbox"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "")

    def test_a_cut_line_in_the_outbox_costs_that_line_only(self) -> None:
        s = self.session()
        s.trace("start", {})
        with open(os.path.join(self.tmp, "state", f"{SID}.outbox"), "w", encoding="utf-8") as fh:
            fh.write('{"name": "push-1", "fields": {}}\n{"name": "pu')
        s.trace("push-2", {})
        got = self.pull()
        self.assertEqual((got["appended"], got["refused"]), (3, []))


class TestDoorHeaders(_Door):
    def ask(self, path: str, body: bytes, headers: dict[str, str]) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        conn.putrequest("POST", ("/tz/door" if WORKER else "") + path)
        for k, v in headers.items():
            conn.putheader(k, v.encode("utf-8"))
        conn.endheaders(body)
        resp = conn.getresponse()
        data = resp.read()
        try:
            return resp.status, json.loads(data)
        except ValueError:  # before the Worker runs, the platform answers a bad Content-Length itself
            return resp.status, {"raw": data.decode("latin-1")}

    def test_a_plain_get_is_the_doors_own_answer_and_says_only_its_version(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        conn.request("GET", "/tz/door/" if WORKER else "/")
        resp = conn.getresponse()
        self.assertEqual((resp.status, resp.getheader("X-Tz-Door"), json.loads(resp.read())), (200, ss.DOOR_VERSION, {"ok": True, "door": "tz", "version": ss.DOOR_VERSION}))
        status, got = self.ask("/join", b"{}", {"Content-Length": "2"})
        self.assertEqual((status, got["ok"]), (403, False))

    def test_a_body_sent_in_chunks_is_read(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        body = json.dumps({"v": 1, "session": "session_chunked1", "pub": "cd" * 32}).encode()
        conn.request("POST", ("/tz/door" if WORKER else "") + "/join", body=iter([body[:10], body[10:]]),
                     headers={"X-Tz-Token": self.token["token"], "Transfer-Encoding": "chunked"}, encode_chunked=True)
        resp = conn.getresponse()
        self.assertEqual((resp.status, json.loads(resp.read())["ok"]), (200, True))

    def test_odd_headers_get_an_answer(self) -> None:
        self.assertIn(self.ask("/pull", b"{}", {"Content-Length": "abc"})[0], (400, 413))
        self.assertEqual(self.ask("/pull", b'{"after":0,"tokens":{}}', {"Content-Length": "23", "Authorization": "Bearer h\u00e9"})[0], 403)
        body = json.dumps({"v": 1, "session": "session_lower01", "pub": "ab" * 32}).encode()
        status, got = self.ask("/join", body, {"Content-Length": str(len(body)), "Authorization": f"bearer {self.token['token']}"})
        self.assertEqual(status, 200, got)


if __name__ == "__main__":
    unittest.main()

"""v2.1: path leases are grants in the one log. Checked on the core, the store, and a real daemon."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from typing import Any

from tz.core import Caller, Fleet, Refused
from tz.core.fleet import State
from tz.daemon.autostart import resolve_repo_fleet
from tz.daemon.leases import LeaseStore, _caller, _log_overlap
from tz.daemon.paths import fleet_dir

from . import test_world_cli as base  # a class imported by name would run its tests twice


class TestGrantRules(base.WorldTest):
    def test_renew_never_revives_a_lapsed_grant_and_one_line_renews_many(self) -> None:
        with Fleet("g", home=self.tmp) as fl:
            a = fl.acquire_resource("a.py", ttl_ms=100, now_ms=1_000)["grant"]["id"]
            b = fl.acquire_resource("b.py", ttl_ms=5_000, now_ms=1_000)["grant"]["id"]
            c = fl.acquire_resource("c.py", ttl_ms=5_000, now_ms=1_000)["grant"]["id"]
            with self.assertRaisesRegex(Refused, "expired"):
                fl.renew_resource(a, now_ms=2_000)
            seq = fl.seq
            fl.renew_resource(b, ttl_ms=9_000, now_ms=2_000, also=[c], meta={"sha": "x"})
            self.assertEqual(fl.seq, seq + 1)
            rows = fl.state.resources.grants
            self.assertEqual([rows[b]["expires_ms"], rows[c]["expires_ms"], rows[b]["meta"], rows[c]["meta"]], [11_000, 11_000, {"sha": "x"}, {}])
            fl.expire_resource(b, now_ms=3_000)  # ended, not released: still on record for a hand-over
            self.assertEqual((rows[b]["expires_ms"], rows[b]["released_seq"]), (3_000, None))
            self.assertEqual([g["scope"] for g in fl.resources(now_ms=3_000)], ["c.py"])

    def test_whole_tree_meets_files_not_uris_and_meta_stays_with_its_holder(self) -> None:
        with Fleet("g2", home=self.tmp) as fl:
            alice, bob = fl.join("alice", harness="claude"), fl.join("bob", harness="codex")
            fl.acquire_resource(".", meta={"root": "/home/alice/repo", "pid": 7}, _caller=Caller("alice"))
            fl.call(alice.token, "acquire_resource", {"scope": "gpu://lab/0"})
            seen = fl.call(bob.token, "acquire_resource", {"scope": "src/a.py"})["ok"]["overlaps"]
            self.assertEqual([(g["scope"], g["meta"]) for g in seen], [(".", {})])
            self.assertEqual(fl.call(alice.token, "resources", {"scope": "."})["ok"][0]["meta"], {"root": "/home/alice/repo", "pid": 7})
            # meta names a folder the daemon will read a file hash from, so only the daemon may set it
            for extra in ({"meta": {"root": "/etc"}}, {"space": "other"}):
                self.assertIn("set by the daemon", fl.call(bob.token, "acquire_resource", {"scope": "hosts", **extra})["refused"])

    def test_a_plain_claim_takes_a_place_in_a_quota(self) -> None:
        with Fleet("g3", home=self.tmp) as fl:
            self.assertEqual(fl.acquire_resource("gpu://0", mode="quota", capacity=1, _caller=Caller("alice"))["status"], "granted")
            full = fl.acquire_resource("gpu://0", _caller=Caller("bob"))
            self.assertEqual((full["status"], full["reason"]), ("busy", "quota (1) full"))

    def test_a_quota_file_leaves_its_folder_and_its_neighbours_plain(self) -> None:
        # Found on a live fleet: one file held as a quota of 3, then a plain claim on the whole repo. That claim became a quota,
        # every plain claim after it took a place too, and two agents on one file were told nothing about each other.
        with Fleet("g4", home=self.tmp) as fl:
            def take(who: str, scope: str, **more: object) -> dict:
                return fl.acquire_resource(scope, _caller=Caller(who), **more)  # type: ignore[arg-type]

            take("ada", "docs/spec.md", mode="quota", capacity=3)
            tree = take("bob", ".")
            self.assertEqual((tree["grant"]["mode"], [g["holder"] for g in tree["overlaps"]]), ("advisory", ["ada"]))
            self.assertEqual(take("bob", "docs")["grant"]["mode"], "advisory")  # the folder right above it too
            first, second = take("carol", "f.txt"), take("dana", "f.txt")
            self.assertEqual([r["grant"]["mode"] for r in (first, second)], ["advisory", "advisory"])
            self.assertEqual(sorted(g["holder"] for g in second["overlaps"]), ["bob", "carol"])
            # The quota still holds where it stands. bob's folders around it take no place: ada, carol and dana do.
            self.assertEqual([take(who, "docs/spec.md")["grant"]["mode"] for who in ("carol", "dana")], ["quota", "quota"])
            full = take("eve", "docs/spec.md")
            self.assertEqual((full["status"], full["reason"], sorted(g["holder"] for g in full["holders"])), ("busy", "quota (3) full", ["ada", "carol", "dana"]))
            self.assertEqual(take("bob", "docs/spec.md")["status"], "granted")  # as before: a seat that already holds the folder is not shut out of it
            # A quota on a folder does reach the files under it, and a plain claim on the same scope does take a place.
            take("ada", "gpu", mode="quota", capacity=1)
            self.assertEqual(take("carol", "gpu/0")["reason"], "quota (1) full")
            take("ada", "slot://m")
            take("carol", "slot://m", mode="quota", capacity=2)
            self.assertEqual(take("dana", "slot://m", mode="quota")["reason"], "quota (2) full")

    def _two_repos(self) -> tuple[str, str]:
        r1, r2 = os.path.join(self.tmp, "r1"), os.path.join(self.tmp, "r2")
        for r in (r1, r2):
            os.makedirs(os.path.join(r, ".git"))
        return r1, r2

    def test_exclusive_stays_inside_its_repo_and_survives_a_new_intent(self) -> None:
        r1, r2 = self._two_repos()
        store = LeaseStore("two", home=self.tmp)
        self.assertTrue(store.acquire("ada", None, ["a.py"], "x", r1, exclusive=True)["ok"])
        other = store.acquire("bob", None, ["a.py"], "y", r2)  # the same path in another repo is another file
        self.assertEqual((other["ok"], other["overlaps"]), (True, []))
        again = store.acquire("ada", None, ["a.py"], "a new intent", r1)  # no mode named: it stays exclusive
        self.assertEqual(again["lease"]["mode"], "exclusive")
        busy = store.acquire("cy", None, ["a.py"], "z", r1)
        self.assertEqual((busy["ok"], busy["reason"], busy["holder"]), (False, "exclusive conflict", "ada"))
        self.assertEqual(store.acquire("ada", None, ["a.py"], "share it", r1, mode="advisory")["lease"]["mode"], "advisory")

    def test_an_edit_keeps_every_claim_of_the_seat_live(self) -> None:
        r1, _ = self._two_repos()
        store = LeaseStore("keep", home=self.tmp)
        store.acquire("ada", None, ["a.py", "b.py"], "two files", r1, ttl=0.6)
        for _ in range(6):  # the edit hook touches a.py only, for twice the TTL
            time.sleep(0.2)
            store.acquire("ada", None, ["a.py"], "edit", r1, soft=True, ttl=0.6)
        live = sorted(p for r in store.reap()["leases"].values() if r["status"] == "live" for p in r["paths"])
        self.assertEqual(live, ["a.py", "b.py"])

    def test_a_retry_keeps_its_grant_and_a_policy_sets_the_ttl(self) -> None:
        with Fleet("pol", home=self.tmp) as fl:
            fl.resource_policy("gpu://lab", mode="exclusive", default_ttl_ms=600_000)
        store = LeaseStore("pol", home=self.tmp)
        first = store.acquire("hal", None, ["gpu://lab/1"], "seed 11", self.tmp, observe_files=False, request_id="seed11-gpu")
        again = store.acquire("hal", None, ["gpu://lab/1"], "seed 11 retry", self.tmp, observe_files=False, request_id="seed11-gpu")
        self.assertEqual((again["lease"]["lease_id"], again["lease"]["mode"], again["lease"]["ttl"]), (first["lease"]["lease_id"], "exclusive", 600.0))
        busy = store.acquire("ivy", None, ["gpu://lab/1"], "mine", self.tmp, observe_files=False)  # the retry did not drop hal's grant
        self.assertEqual((busy["ok"], busy["holder"]), (False, "hal"))
        self.assertEqual(store.acquire("hal", None, ["gpu://lab/2"], "short", self.tmp, observe_files=False, ttl=30)["lease"]["ttl"], 30.0)
        from tz.daemon.worker import ttl_seconds

        for bad in (0, 99, 86_400_001, 1.5):
            with self.assertRaisesRegex(Exception, "ttl_ms must be 100..86400000"):
                ttl_seconds(bad)
        self.assertEqual(ttl_seconds(600_000), 600.0)

    def test_done_frees_a_claim_taken_before_the_upgrade(self) -> None:
        r1, _ = self._two_repos()
        store = LeaseStore("up", home=self.tmp)
        os.makedirs(store.folder)
        old = {"seat": "ada", "pid": None, "paths": ["a.py", "b.py"], "intent": "old", "root": r1, "cwd": r1, "updated_t": time.time(), "ttl": 600, "status": "live"}
        with open(os.path.join(store.folder, "leases.json"), "w", encoding="utf-8") as handle:
            json.dump({"leases": {"L1": old}}, handle)
        self.assertEqual([o["seat"] for o in store.acquire("bob", None, ["a.py"], "y", r1)["overlaps"]], ["ada"])
        self.assertEqual(store.release("ada", ["a.py"], root=r1)["released"], ["old-L1"])
        self.assertEqual(store.reap()["leases"]["old-L1"]["paths"], ["b.py"])
        self.assertEqual(store.release("ada")["released"], ["old-L1"])
        self.assertEqual(store.acquire("cy", None, ["a.py", "b.py"], "z", r1, exclusive=True)["ok"], False)  # bob still holds a.py
        self.assertEqual([r["seat"] for r in store.reap()["leases"].values()], ["bob"])

    def test_store_with_no_daemon_writes_the_log_and_no_lease_file(self) -> None:
        store = LeaseStore("solo", home=self.tmp)
        first = store.acquire("alice", None, ["src/a.py", "src/b.py"], "edit", self.tmp, ttl=600)
        self.assertEqual(len(first["lease"]["grants"]), 2)
        busy = store.acquire("bob", None, ["src/z.py", "src/a.py"], "mine", self.tmp, exclusive=True)
        self.assertEqual((busy["ok"], busy["holder"], busy["reason"]), (False, "alice", "exclusive conflict"))
        self.assertEqual([r["seat"] for r in store.reap()["leases"].values()], ["alice", "alice"])  # bob's first path was rolled back
        self.assertEqual(store.renew("alice"), 0)  # not a quarter TTL old: no log line
        self.assertEqual(store.renew("alice", every=0), 2)
        # receipts sign one-call writes too: keys and receipts sit beside the log
        self.assertEqual(sorted(os.listdir(os.path.join(self.tmp, "solo"))), ["keys", "keys.jsonl", "log.jsonl", "log.jsonl.lease", "receipts.jsonl"])

    def test_an_overlap_is_on_the_log_once_and_a_refused_record_never_fails_the_claim(self) -> None:
        store = LeaseStore("met", home=self.tmp)
        for lot in range(2):
            store.acquire("ann", None, [f"src/{lot}{i}.py" for i in range(40)], "many", self.tmp, ttl=600)
        for _ in range(2):  # the second claim is a renewal
            self.assertEqual((got := store.acquire("bob", None, ["src"], "all", self.tmp, ttl=600))["ok"], True)
            self.assertEqual(len(got["overlaps"][0]["paths"]), 80)
        with open(os.path.join(self.tmp, "met", "log.jsonl"), encoding="utf-8") as fh:
            met = [ev["body"] for ev in map(json.loads, fh) if ev["kind"] == "claim" and "claim.overlap" in json.dumps(ev["body"])]
        self.assertEqual([len(m["about"]) for m in met], [64])  # the most one record may name
        with Fleet("refuse", home=self.tmp) as fl:
            row = {"seat": "ann", "paths": ["x" * 600], "root": None, "apart": False}
            self.assertFalse(_log_overlap(fl, _caller(fl, "bob"), None, [row], {"x" * 600}))

    def test_a_running_daemon_lists_open_leases_and_the_log_is_not_read(self) -> None:
        from tz.daemon.leases import lease_rows
        from tz.daemon.server import serve

        os.environ["TZ_SEAT_FILE"] = os.path.join(self.tmp, "seat.json")  # no ticket held: never the caller's own seat file
        with Fleet("srv", home=self.tmp) as fleet, serve(fleet, home=self.tmp):
            store = LeaseStore("srv", home=self.tmp)
            store.acquire("ada", None, ["a.py", "b.py"], "two", self.tmp, exclusive=True, ttl=600)
            store.acquire("bob", None, ["gpu://lab/1"], "run", self.tmp, observe_files=False, ttl=600)
            store.release("ada", ["b.py"], root=self.tmp)
            from_log = {"leases": lease_rows(store.grants())}
            self.assertEqual(sorted(p for r in from_log["leases"].values() for p in r["paths"]), ["a.py", "gpu://lab/1"])
            self.assertEqual(store.reap(), from_log)  # the daemon's answer is the fold of the log, field for field
            seq = fleet.seq
            store.path = os.path.join(self.tmp, "no-such-log")  # a reap that read the log would now find nothing
            self.assertEqual(store.reap(), from_log)
            self.assertEqual(fleet.seq, seq)  # the read wrote no event
        self.assertIsNone(store._served())  # the daemon is gone: the log answers again
        store.path = LeaseStore("srv", home=self.tmp).path
        self.assertEqual(store.reap(), from_log)


@unittest.skipUnless(__import__("shutil").which("git"), "git is not on PATH")
class TestClaimModesOnADaemon(base.WorldTest):
    def test_a_contract_updated_with_no_about_keeps_its_files(self) -> None:
        tz, _ = self._seats()
        path = next(f for f in sorted(os.listdir(os.path.join(self.tmp, "repo"))) if f != ".git")
        self.assertIn(f"covers {path}\n", tz("a", "put", "contract/a", "v1", "--about", path).stderr)
        for n, about in ((2, ()), (3, ()), (4, ("--about", path))):
            put = tz("a", "put", "contract/a", f"v{n}", *about)
            self.assertIn(f"covers {path}", put.stderr)
            self.assertEqual("Kept from the last version" in put.stderr, not about)
            self.assertEqual(json.loads(tz("b", "get", "contract/a", "--jsonl").stdout)["pin_status"], {path: "current"})
            self.assertIn(f"contract/a: v{n}", tz("b", "claim", path, "x").stdout)
            tz("b", "done", path, "x")
        spot, tree = os.path.join(self.tmp, "repo", path), os.path.join(self.tmp, "repo")
        with open(spot, "a", encoding="utf-8") as fh:
            fh.write("more\n")
        self.assertIn(f"{path} changed since the last version of contract/a", tz("a", "put", "contract/a", "typo").stderr)
        self.assertNotIn("changed since", tz("a", "put", "contract/a", "typo 2").stderr)
        pins = json.loads(tz("b", "get", "contract/a", "--jsonl").stdout)["pins"]
        subprocess.run(["git", "-C", tree, "rm", "-qf", path], check=True)
        self.assertNotIn("changed since", tz("a", "put", "contract/a", "from a checkout without it").stderr)
        self.assertEqual(json.loads(tz("b", "get", "contract/a", "--jsonl").stdout)["pins"], pins)
        self.assertEqual(tz("a", "put", "contract/a", "v5", "--about", "none").stderr.count("covers"), 0)
        subprocess.run(["git", "-C", tree, "checkout", "-q", "HEAD", "--", path], check=True)  # with nothing changed in git there is no file to guess
        self.assertIn("covers no file", tz("a", "put", "contract/first", "v1").stderr)
        with open(spot, "a", encoding="utf-8") as fh:
            fh.write("being edited\n")
        self.assertIn("Taken from the files git shows as changed", tz("a", "put", "contract/guess", "v1").stderr)
        subprocess.run(["git", "-C", tree, "checkout", "-q", "HEAD", "--", path], check=True)
        self.assertIn(f"not kept from the last version, which recorded no file version: {path}.", tz("a", "put", "contract/guess", "v2").stderr)
        row = json.loads(tz("b", "get", "contract/guess", "--jsonl").stdout)
        self.assertEqual((row["about"], row.get("pins")), ([], None))  # a guess never becomes a pin
        self.assertNotIn("covers", tz("a", "put", "contract/first", "v2").stderr)  # said once
        self.assertNotIn("contract/a: ", tz("b", "claim", path, "x").stdout)

    def test_a_topic_typed_as_a_path_says_it_is_this_repos_alone(self) -> None:
        tz, _ = self._seats()
        topic = tz("a", "claim", "suite/cli", "the slot")
        self.assertEqual(topic.returncode, 0, topic.stderr)
        self.assertIn("note: there is no suite/ here, so suite/cli is a name in ", topic.stderr)
        self.assertIn("tz claim suite://cli", topic.stderr)
        for plain in ("newpkg/mod.py", "newpkg/Makefile", "newpkg/sub/", "new.txt", "suite://cli"):
            self.assertNotIn("is a name in", tz("a", "claim", plain, "x").stderr)

    def test_a_topic_held_under_its_other_spelling_is_named(self) -> None:
        tz, _ = self._seats()
        for first, second in (("release/cli", "release://cli"), ("suite://web", "suite/web")):
            tz("a", "claim", first, "cut it")
            self.assertNotIn("under another name", tz("a", "claim", second, "mine too").stdout)
            tz("a", "done", second)
            took = tz("b", "claim", second, "cut it")
            self.assertEqual(took.returncode, 0, took.stderr)
            self.assertIn(f"note: a holds {first}, which may be the same thing as {second} under another name.", took.stdout)

    def test_an_input_moved_in_another_worktree_reaches_the_claim_built_on_it(self) -> None:
        repo, home = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "home")
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)
        wt = os.path.join(self.tmp, "wt-b")
        base._git(repo, "worktree", "add", "-q", "-b", "b", wt)

        def tz(agent: str, where: str, *args: str) -> subprocess.CompletedProcess[str]:
            env = {**self._env(home, agent), "TZ_HOME": home}
            return subprocess.run([sys.executable, "-m", "tz", *args], cwd=where, env=env, capture_output=True, text=True, encoding="utf-8", timeout=20)

        self.assertEqual(tz("alice", repo, "claim", "a.txt", "api").returncode, 0)
        self._track(resolve_repo_fleet(repo)[0], home)
        self.assertEqual(tz("alice", repo, "done", "a.txt", "--etag", "v1", "api v1").returncode, 0)
        built = tz("bob", wt, "claim", "b.txt", "--depends-on", os.path.join(repo, "a.txt") + "=v1", "uses api v1")  # typed as a path into the other checkout
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        tz("alice", repo, "claim", "a.txt", "api v2")
        tz("alice", repo, "done", "a.txt", "--etag", "v2", "api v2")
        mail = tz("bob", wt, "recv", "--all")
        self.assertIn("alice changed a.txt, now v2. Your claim on b.txt was built on v1. Read a.txt again, then: tz claim b.txt --depends-on a.txt=v2", mail.stdout)
        tz("alice", repo, "claim", "a.txt", "no change")
        tz("alice", repo, "done", "a.txt", "--etag", "v2", "same version")
        self.assertNotIn("alice changed", tz("bob", wt, "recv", "--all").stdout)  # a done that leaves the version as it was mails nobody
        again = tz("bob", wt, "claim", "b.txt", "--depends-on", "a.txt=v1", "still v1")
        self.assertEqual(again.returncode, 3)
        self.assertIn("stale input: a.txt is now v2 (by alice), you built on v1", again.stdout)

    def test_a_moved_input_reaches_claims_built_on_what_sits_on_it_and_a_lapsed_claim(self) -> None:
        repo, home = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "home")
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)

        def tz(agent: str, *args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, "-m", "tz", *args], cwd=repo, env={**self._env(home, agent), "TZ_HOME": home}, capture_output=True, text=True, encoding="utf-8", timeout=20)

        def ship(agent: str, scope: str, etag: str, *deps: str) -> None:
            got = tz(agent, "claim", scope, *[x for d in deps for x in ("--depends-on", d)], "build")
            self.assertIn(got.returncode, (0, 3), got.stdout + got.stderr)
            self.assertEqual(tz(agent, "done", scope, "--etag", etag, "built").returncode, 0)

        def changes(agent: str) -> list[str]:
            return re.findall(r'alice changed[^"\n]*', tz(agent, "recv", "--all").stdout)

        ship("alice", "rule://tax", "v1")
        self._track(resolve_repo_fleet(repo)[0], home)
        ship("bob", "lib://tax", "b1", "rule://tax=v1")
        self.assertEqual(tz("carol", "claim", "pkg://tax", "--depends-on", "lib://tax=b1", "names only what it packs").returncode, 0)
        self.assertEqual(tz("dave", "claim", "pkg://all", "--depends-on", "lib://tax=b1", "--depends-on", "rule://tax=v1", "--ttl", "1", "names both, then goes quiet").returncode, 0)
        self.assertEqual(tz("erin", "claim", "audit://books", "no inputs").returncode, 0)
        time.sleep(1.2)  # dave's claim has lapsed and is not yet released
        ship("alice", "rule://tax", "v2")
        self.assertEqual(changes("carol"), ["alice changed rule://tax, now v2. Built on an older rule://tax: lib://tax (an input of your claim on pkg://tax). Rebuild it on the new one before you ship."])
        self.assertEqual(changes("dave"), ["alice changed rule://tax, now v2. Your claim on pkg://all was built on v1. Read rule://tax again, then: tz claim pkg://all --depends-on rule://tax=v2"])  # once, by the input it named
        self.assertEqual(changes("erin"), [])
        self.assertEqual(changes("bob"), [])  # bob holds nothing now
        ship("bob", "lib://tax", "b2", "rule://tax=v2")  # rebuilt on the new rule
        ship("alice", "rule://tax", "v2")
        self.assertEqual(changes("carol"), [])  # the rule did not move
        ship("alice", "rule://tax", "v3")
        self.assertEqual(len(changes("carol")), 1)  # the rebuilt lib sits on v2, which is old again

    def test_a_chain_mail_keeps_the_direct_mail_names_every_stale_input_and_answers_no_ask(self) -> None:
        repo, home = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "home")
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)

        def tz(agent: str, *args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, "-m", "tz", *args], cwd=repo, env={**self._env(home, agent), "TZ_HOME": home}, capture_output=True, text=True, encoding="utf-8", timeout=20)

        def ship(agent: str, scope: str, etag: str, *deps: str) -> None:
            took = tz(agent, "claim", scope, *[x for d in deps for x in ("--depends-on", d)], "build")
            self.assertIn(took.returncode, (0, 3), took.stdout + took.stderr)  # 3: an input moved, and the claim stands
            made = tz(agent, "done", scope, "--etag", etag, "built")
            self.assertEqual(made.returncode, 0, made.stdout + made.stderr)

        def changes(agent: str) -> list[str]:
            return re.findall(r'alice changed[^"\n]*', tz(agent, "recv", "--all").stdout)

        ship("alice", "rule://tax", "v1")
        fleet = resolve_repo_fleet(repo)[0]
        self._track(fleet, home)
        ship("bob", "lib://one", "b1", "rule://tax=v1")
        ship("bob", "lib://two", "c1", "rule://tax=v1")
        ship("erin", "lib://one", "b1")  # a done that changes nothing and names no inputs: lib://one is still built on v1
        self.assertEqual(tz("carol", "claim", "pkg://a", "--depends-on", "lib://one=b1", "--depends-on", "lib://two=c1", "packs both libs").returncode, 0)
        self.assertEqual(tz("carol", "claim", "pkg://b", "--depends-on", "rule://tax=v1", "reads the rule itself").returncode, 0)
        self.assertEqual(tz("dave", "claim", "pkg://all", "--depends-on", "rule://tax=v1", "--ttl", "1", "goes quiet").returncode, 0)
        self.assertEqual(tz("carol", "ask", "alice", "ship v2 today?").returncode, 0)
        time.sleep(1.2)
        tz("dave", "claim", "pkg://all", "--depends-on", "rule://tax=v2", "back, on the rule alice is about to ship")
        ship("alice", "rule://tax", "v2")
        self.assertEqual(changes("carol"), [
            "alice changed rule://tax, now v2. Your claim on pkg://b was built on v1. Read rule://tax again, then: tz claim pkg://b --depends-on rule://tax=v2",
            "alice changed rule://tax, now v2. Built on an older rule://tax: lib://one (an input of your claim on pkg://a), lib://two (an input of your claim on pkg://a). Rebuild each on the new one before you ship."])
        self.assertEqual(changes("dave"), [])  # his new claim is on v2; the lapsed one it replaced says nothing
        with open(os.path.join(fleet_dir(fleet, home), "log.jsonl"), encoding="utf-8") as fh:
            state = State.from_events(fleet, [json.loads(line) for line in fh])
        self.assertEqual([m["body"] for m in state.messages.owed("alice")], ["ship v2 today?"])  # the mail is no answer
        self.assertEqual(tz("carol", "done", "pkg://b", "packed").returncode, 0)
        ship("bob", "lib://one", "b2", "rule://tax=v3")  # bob read the rule alice has not shipped yet
        ship("bob", "lib://two", "c2", "rule://tax=v3")
        self.assertEqual(tz("carol", "recv", "--all").stdout.count("bob changed lib://"), 2)  # each lib moved under pkg://a
        ship("alice", "rule://tax", "v3")
        self.assertEqual(changes("carol"), [])  # both libs were built on v3 already

    def test_claim_outside_repo_suggests_a_fleet_scope_and_still_refuses_path(self) -> None:
        repo = os.path.join(self.tmp, "repo")
        home = os.path.join(self.tmp, "home")
        outside = os.path.join(self.tmp, "release staging")
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)
        os.makedirs(outside)
        self._track(resolve_repo_fleet(repo)[0], home)

        def claim(agent: str, target: str, *options: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, "-m", "tz", "claim", target, *options, "coordinate staging"],
                cwd=repo, env={**self._env(home, agent), "TZ_HOME": home},
                capture_output=True, text=True, encoding="utf-8", timeout=20,
            )

        refused = claim("alice", outside)
        self.assertEqual(refused.returncode, 2)
        self.assertIn("outside this repo", refused.stderr)
        self.assertIn("agreed fleet-wide URI", refused.stderr)
        self.assertIn('tz claim release://team/staging "coordinate staging"', refused.stderr)
        acquired = claim("alice", "release://team/staging", "--mode", "exclusive")
        self.assertEqual(acquired.returncode, 0, acquired.stderr)
        overlap = claim("bob", "release://team/staging")
        self.assertEqual(overlap.returncode, 3)
        self.assertIn("release://team/staging held by alice", overlap.stderr)
        self.assertEqual(claim("bob", outside).returncode, 2)

    def test_exclusive_wait_etag_depends_on_and_a_named_resource(self) -> None:
        repo, home = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "home")
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)

        def tz(agent: str, *args: str) -> subprocess.CompletedProcess[str]:
            env = {**self._env(home, agent), "TZ_HOME": home}
            return subprocess.run([sys.executable, "-m", "tz", *args], cwd=repo, env=env, capture_output=True, text=True, encoding="utf-8", timeout=20)

        held = tz("alice", "claim", "a.txt", "--mode", "exclusive", "own it")
        self._track(resolve_repo_fleet(repo)[0], home)
        self.assertEqual((held.returncode, "exclusive agent=alice" in held.stdout), (0, True), held.stdout + held.stderr)
        refused = tz("bob", "claim", "a.txt", "me too")
        self.assertEqual(refused.returncode, 3)
        self.assertRegex(refused.stderr, r"exclusive conflict: a\.txt held by alice.*, held \d+s, lapses in \d+[sm]\. Try: tz wait --scope a\.txt")
        both = tz("bob", "claim", "b.txt", "a.txt", "two files")  # only the held path is named, and nothing is taken
        self.assertRegex(both.stderr, r"exclusive conflict: a\.txt held by alice.*, held \d+s, lapses in \d+[sm]\. Try: tz wait --scope a\.txt")
        waiter = subprocess.Popen([sys.executable, "-m", "tz", "wait", "--scope", "a.txt", "--timeout", "15"], cwd=repo, env={**self._env(home, "bob"), "TZ_HOME": home},
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
        time.sleep(0.5)
        done = tz("alice", "done", "a.txt", "--etag", "v7", "--produces", "artifact://bundle")
        self.assertEqual((done.returncode, done.stdout.splitlines()[:2]), (0, ["ok done a.txt released", "etag a.txt artifact://bundle v7"]), done.stderr)
        out, err = waiter.communicate(timeout=20)
        self.assertEqual((waiter.returncode, out.splitlines()[:2]), (0, ["ok wait a.txt is free", "etag a.txt v7"]), err)
        stale = tz("bob", "claim", "a.txt", "--depends-on", "artifact://bundle=v6", "build on it")
        self.assertEqual(stale.returncode, 3, stale.stdout + stale.stderr)
        self.assertIn("stale input: artifact://bundle is now v7 (by alice), you built on v6", stale.stdout)
        self.assertEqual(tz("bob", "claim", "a.txt", "--depends-on", "artifact://bundle=v7", "build on it").returncode, 0)
        self.assertEqual(tz("alice", "claim", "gpu://lab/0", "--mode", "quota", "train").returncode, 0)
        full = tz("bob", "claim", "gpu://lab/0", "--mode", "quota", "train too")
        self.assertEqual(full.returncode, 3)
        self.assertIn("quota (1) full: gpu://lab/0 held by alice", full.stderr)
        first = tz("alice", "claim", "experiment://l2", "--mode", "quota", "--capacity", "2", "--request-id", "run-1")
        again = tz("alice", "claim", "experiment://l2", "--mode", "quota", "--capacity", "2", "--request-id", "run-1")
        self.assertEqual((first.returncode, again.returncode), (0, 0), first.stderr + again.stderr)
        self.assertEqual(first.stdout.split("lease=")[1].split()[0], again.stdout.split("lease=")[1].split()[0])  # a retry is the same grant
        joined = tz("bob", "claim", "experiment://l2", "--mode", "quota", "--capacity", "9")  # a free place is a clean claim, and 9 cannot widen alice's 2
        self.assertEqual(joined.returncode, 0, joined.stdout + joined.stderr)
        self.assertTrue(joined.stdout.rstrip().endswith(". Also holding a place: alice"), joined.stdout)
        self.assertIn("next: use experiment://l2, then tz done experiment://l2.", joined.stderr)
        third = tz("cy", "claim", "experiment://l2", "--mode", "quota")
        self.assertEqual(third.returncode, 3)
        self.assertIn("quota (2) full: experiment://l2", third.stderr)
        freed = tz("bob", "done", "experiment://l2")  # a named resource keeps both slashes in the printed line
        self.assertEqual((freed.returncode, freed.stdout.splitlines()[:1]), (0, ["ok done experiment://l2 released"]), freed.stderr)
        self.assertEqual(tz("bob", "done", "all of it", "--etag", "v8").returncode, 2)  # a version names one path
        auto = tz("bob", "done", "a.txt")  # no --etag: the file's own hash is the version
        self.assertEqual(auto.returncode, 0, auto.stderr)
        etags = LeaseStore(resolve_repo_fleet(repo)[0], home=home).etags()
        self.assertTrue(etags["a.txt"].startswith("sha256:") and len(etags["a.txt"]) == 71, etags)
        self.assertFalse(os.path.exists(os.path.join(home, resolve_repo_fleet(repo)[0], "leases.json")))

    def test_a_quota_wait_ends_when_one_place_frees_and_done_names_the_input_that_moved(self) -> None:
        repo, home = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "home")
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)

        def tz(agent: str, *args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, "-m", "tz", *args], cwd=repo, env={**self._env(home, agent), "TZ_HOME": home}, capture_output=True, text=True, encoding="utf-8", timeout=20)

        slot = "slot://suite"
        self.assertEqual(tz("ann", "claim", slot, "--mode", "quota", "--capacity", "2").returncode, 0)
        name = resolve_repo_fleet(repo)[0]
        self._track(name, home)
        free = tz("cy", "wait", "--scope", slot, "--timeout", "5")  # one of two places is free, so there is nothing to wait for
        self.assertEqual((free.returncode, free.stdout.splitlines()[:1]), (0, [f"ok wait {slot} is free"]), free.stderr)
        self.assertEqual(tz("bob", "claim", slot, "--mode", "quota").returncode, 0)
        self.assertEqual(tz("cy", "wait", "--scope", slot, "--timeout", "1").returncode, 1)  # full
        waiter = subprocess.Popen([sys.executable, "-m", "tz", "wait", "--scope", slot, "--timeout", "15"], cwd=repo, env={**self._env(home, "cy"), "TZ_HOME": home},
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
        time.sleep(0.7)
        self.assertIsNone(waiter.poll())
        self.assertEqual(tz("bob", "done", slot).returncode, 0)
        freed = time.monotonic()
        out, err = waiter.communicate(timeout=20)
        self.assertLess(time.monotonic() - freed, 1.5)  # ann still holds hers
        self.assertEqual((waiter.returncode, out.splitlines()[:1]), (0, [f"ok wait {slot} is free"]), err)
        self.assertEqual(tz("cy", "claim", slot, "--mode", "quota").returncode, 0)  # and the claim it waited for passes

        many = "slot://many"  # a plain holder came before the quota: it takes a place like the rest
        self.assertEqual(tz("ann", "claim", many).returncode, 0)
        self.assertEqual(tz("cy", "wait", "--scope", many, "--timeout", "1").returncode, 1)
        tz("bob", "claim", many, "--mode", "quota", "--capacity", "3")
        self.assertEqual(tz("cy", "wait", "--scope", many, "--timeout", "1").returncode, 0)
        for alone in (("--solo",), ("--mode", "exclusive")):  # a claim that wants the scope alone is sent to a wait that ends only then
            no = tz("cy", "claim", many, *alone)
            self.assertEqual(no.returncode, 3, no.stdout)
            self.assertTrue(no.stderr.endswith(f"tz wait --scope {many} --alone\n"), no.stderr)
        no = tz("cy", "wait", "--scope", many, "--alone", "--timeout", "1")
        self.assertEqual((no.returncode, no.stderr), (1, f"tz wait: no change on {many} in 1s. Try: tz wait --scope {many} --alone --timeout 60\n"))
        for agent in ("ann", "bob"):
            self.assertEqual(tz(agent, "done", many).returncode, 0)
        self.assertEqual(tz("cy", "wait", "--scope", many, "--alone", "--timeout", "5").returncode, 0)
        self.assertEqual(tz("cy", "claim", many, "--solo").returncode, 0)
        self.assertEqual(tz("cy", "wait", many, "--alone").returncode, 2)

        def ship(tag: str) -> None:
            self.assertEqual(tz("ann", "claim", "artifact://api", "ship").returncode, 0)
            self.assertEqual(tz("ann", "done", "artifact://api", "--etag", tag).returncode, 0)

        ship("v1")
        for path in ("a.txt", "b.txt"):
            self.assertEqual(tz("bob", "claim", path, "--depends-on", "artifact://api=v1", "uses the api").returncode, 0)
        still = tz("bob", "done", "a.txt")  # nothing moved: done reads as it always did
        self.assertEqual((still.returncode, still.stdout), (0, "ok done a.txt released\n"), still.stderr)
        self.assertEqual(tz("bob", "claim", "a.txt", "--depends-on", "artifact://api=v1", "uses the api").returncode, 0)
        ship("v2")
        line = "stale input: artifact://api is now v2 (by ann), you built on v1"
        moved = tz("bob", "done", "a.txt")
        self.assertEqual((moved.returncode, moved.stdout.splitlines()), (0, ["ok done a.txt released", line, moved.stdout.splitlines()[-1]]), moved.stderr)
        self.assertIn('message from ann (another agent): "ann changed artifact://api, now v2. Your claim on b.txt', moved.stdout.splitlines()[-1])  # the mail about the file it still holds
        again = tz("bob", "claim", "a.txt", "--depends-on", "artifact://api=v2", "read v2")
        self.assertEqual(again.returncode, 0, again.stdout)
        whole = tz("bob", "done", "both files")  # a.txt was claimed again on v2, b.txt was not
        self.assertEqual((whole.returncode, whole.stdout.splitlines().count(line)), (0, 1), whole.stdout + whole.stderr)
        with open(os.path.join(fleet_dir(name, home), "log.jsonl"), encoding="utf-8") as handle:
            ends = [ev["body"] for ev in map(json.loads, handle) if ev["kind"] == "resource.tx" and ev["body"].get("stale_inputs")]
        self.assertEqual([[(i["scope"], i["expected"], i["current"], i["by"]) for i in e["stale_inputs"]] for e in ends], [[("artifact://api", "v1", "v2", "ann")]] * 2)

    def test_done_closes_the_claim_of_this_worktree_not_the_other(self) -> None:
        repo, wt, home = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "wt2"), os.path.join(self.tmp, "home")
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        base._git(repo, "worktree", "add", "-q", "-b", "side", wt)
        os.makedirs(home)

        def tz(where: str, *args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, "-m", "tz", *args], cwd=where, env={**self._env(home, "ada"), "TZ_HOME": home}, capture_output=True, text=True, encoding="utf-8", timeout=20)

        self.assertEqual(tz(repo, "claim", "a.txt", "here").returncode, 0)
        name = resolve_repo_fleet(repo)[0]
        self._track(name, home)
        self.assertEqual(tz(wt, "claim", "a.txt", "and there").returncode, 0)
        done = tz(repo, "done", "a.txt")
        self.assertEqual((done.returncode, done.stdout.splitlines()[:1]), (0, ["ok done a.txt released"]), done.stderr)
        left = [os.path.realpath(r["root"]) for r in LeaseStore(name, home=home).reap()["leases"].values() if r["status"] == "live"]
        self.assertEqual(left, [os.path.realpath(wt)])

    def test_a_claim_on_the_whole_repo_is_named_in_words_to_the_seats_it_meets(self) -> None:
        repo, wt, home = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "wt3"), os.path.join(self.tmp, "home")
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        base._git(repo, "worktree", "add", "-q", "-b", "side", wt)
        os.makedirs(home)

        def claim(agent: str, where: str, path: str) -> str:
            return subprocess.run([sys.executable, "-m", "tz", "claim", path, "tidy"], cwd=where, env={**self._env(home, agent), "TZ_HOME": home}, capture_output=True, text=True, encoding="utf-8", timeout=20).stdout

        claim("bob", repo, ".")
        self._track(resolve_repo_fleet(repo)[0], home)
        self.assertIn("not exclusive: bob holds the whole repo, which meets your claim.", claim("carol", repo, "a.txt"))  # was: bob holds .
        self.assertIn("note: bob has the whole repo in repo (tidy)", claim("dana", wt, "a.txt"))
        both = claim("erin", repo, ".")
        self.assertIn("overlap: bob is editing the whole repo (tidy)", both)
        self.assertIn("Wait: tz wait .  Ask: tz ask bob 'are you done with the whole repo?'", both)  # the command keeps the name tz reads
        self.assertIn("note: erin claimed the whole repo after you", claim("bob", repo, "."))

    def test_a_quota_file_and_a_claim_on_a_worktree_leave_two_editors_of_one_file_warned(self) -> None:
        repo, wt, home = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "wt2"), os.path.join(self.tmp, "home")
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        base._git(repo, "worktree", "add", "-q", "-b", "side", wt)
        os.makedirs(home)

        def tz(agent: str, where: str, *args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, "-m", "tz", *args], cwd=where, env={**self._env(home, agent), "TZ_HOME": home}, capture_output=True, text=True, encoding="utf-8", timeout=20)

        with open(os.path.join(repo, "spec.md"), "w", encoding="utf-8") as fh:
            fh.write("spec\n")
        self.assertEqual(tz("ada", repo, "claim", "spec.md", "--mode", "quota", "--capacity", "3", "waits on a go").returncode, 0)
        self._track(resolve_repo_fleet(repo)[0], home)
        whole = tz("bob", wt, "claim", ".", "docs cleanup")  # a worktree's top folder is the whole repo
        self.assertIn("is the whole repo", whole.stdout + whole.stderr)
        self.assertNotIn("quota", whole.stdout + whole.stderr)
        first, second = tz("carol", repo, "claim", "a.txt", "edit it"), tz("dana", repo, "claim", "a.txt", "edit it too")
        self.assertNotIn("quota", first.stdout + first.stderr + second.stdout + second.stderr)
        self.assertEqual(second.returncode, 3, second.stdout + second.stderr)
        self.assertIn("overlap: carol is editing a.txt", second.stdout + second.stderr)

    def test_done_refuses_punctuation_and_wrong_checkout(self) -> None:
        from tz.core.fleet import State
        from tz.daemon.autostart import _AUTO_OPTIONS

        repo, home = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "home")
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)
        fleet = resolve_repo_fleet(repo)[0]
        self._track(fleet, home)
        with Fleet(fleet, home=home, **_AUTO_OPTIONS) as f:
            f.spawn("keep this task", agent="ada")
            log = f.path

        def tz(*args: str, cwd: str = repo) -> subprocess.CompletedProcess[str]:
            env = {**self._env(home, "ada"), "TZ_HOME": home, "TZ_FLEET": fleet}
            return subprocess.run([sys.executable, "-m", "tz", *args], cwd=cwd, env=env,
                                  capture_output=True, text=True, timeout=20)

        self.assertEqual(tz("take").returncode, 0)
        for path in ("a.txt", "new file.py", "other.py"):
            self.assertEqual(tz("claim", path, "keep").returncode, 0)
        for cwd, args in [(self.tmp, ("a.txt", "fixed")), (self.tmp, ("new file.py", "fixed")),
                          (self.tmp, ("new file.py",)), (repo, ("new file.py,",)),
                          (repo, ("a.txt,",)), (repo, ("a.txt:", "fixed")), (repo, ("a.txt;",))]:
            with self.subTest(args=args):
                result = tz("done", *args, cwd=cwd)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(State.from_log(fleet, log).tasks.tasks["t1"]["status"], "running")
                self.assertIn("claim/ada/a.txt", tz("get", "claim/ada/a.txt").stdout)
                live = LeaseStore(fleet, home=home).reap()["leases"].values()
                self.assertEqual({p for row in live for p in row["paths"]}, {"a.txt", "new file.py", "other.py"})

    def _seats(self) -> Any:
        """A repo and a real daemon: `tz(agent, *args)` runs one command, `start(agent, *args)` leaves it running."""
        repo, home = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "home")
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)
        self._track(resolve_repo_fleet(repo)[0], home)

        def start(agent: str, *args: str) -> subprocess.Popen[str]:
            return subprocess.Popen([sys.executable, "-m", "tz", *args], cwd=repo, env={**self._env(home, agent), "TZ_HOME": home}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")

        def tz(agent: str, *args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, "-m", "tz", *args], cwd=repo, env={**self._env(home, agent), "TZ_HOME": home}, capture_output=True, text=True, encoding="utf-8", timeout=30)

        return tz, start

    def test_claim_wait_takes_the_claim_when_the_way_is_free_and_one_waiter_wins(self) -> None:
        tz, start = self._seats()
        self.assertEqual(tz("ann", "claim", "db://main", "migrate", "--mode", "exclusive").returncode, 0)
        late = tz("bob", "claim", "db://main", "--mode", "exclusive", "--wait", "0.5")
        self.assertEqual((late.returncode, late.stdout), (3, ""))
        self.assertIn("waiting up to 0.5s for db://main, held by ann", late.stderr)
        self.assertIn("exclusive conflict: db://main held by ann", late.stderr)
        both = [start(who, "claim", "db://main", "mine", "--mode", "exclusive", "--wait", "6") for who in ("bob", "cy")]
        time.sleep(1.5)
        self.assertEqual([p.poll() for p in both], [None, None])
        self.assertEqual(tz("ann", "done", "db://main", "--etag", "v7").returncode, 0)
        outs = [p.communicate(timeout=30)[0] for p in both]
        self.assertEqual(sorted(p.returncode for p in both), [0, 3])  # the loser took nothing
        won = next(o for o, p in zip(outs, both) if p.returncode == 0)
        self.assertIn("ok claim db://main exclusive", won)
        self.assertIn("etag db://main v7", won)

    def test_claim_wait_on_a_plain_file_waits_until_it_is_alone_and_in_a_quota_for_one_place(self) -> None:
        tz, start = self._seats()
        self.assertEqual(tz("ann", "claim", "a.py", "edit").returncode, 0)
        plain = start("bob", "claim", "a.py", "next", "--wait", "20")
        time.sleep(1.5)
        self.assertIsNone(plain.poll())
        self.assertEqual(tz("ann", "done", "a.py").returncode, 0)
        out, _ = plain.communicate(timeout=30)
        self.assertEqual(plain.returncode, 0, out)
        self.assertNotIn("overlap", out)
        for who in ("ann", "bob"):
            self.assertEqual(tz(who, "claim", "gpu://0", "--mode", "quota", "--capacity", "2").returncode, 0)
        third = start("cy", "claim", "gpu://0", "--wait", "20")  # no mode: it takes a place, and needs only one to be free
        time.sleep(1.5)
        self.assertIsNone(third.poll())
        self.assertEqual(tz("ann", "done", "gpu://0").returncode, 0)
        out, err = third.communicate(timeout=30)
        self.assertEqual(third.returncode, 0, out + err)
        self.assertIn("Also holding a place: bob", out)
        self.assertEqual(tz("dee", "claim", "gpu://0", "--wait", "601").returncode, 2)

    def test_claim_names_an_input_nobody_recorded_and_the_done_that_keeps_other_claims(self) -> None:
        tz, _ = self._seats()
        self.assertEqual(tz("ann", "claim", "artifact://real").returncode, 0)
        self.assertEqual(tz("ann", "done", "artifact://real", "--etag", "v1").returncode, 0)
        r = tz("bob", "claim", "a.py", "x", "--depends-on", "artifact://real=v1", "--depends-on", "artifact://rael=v1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("note: no version of artifact://rael is recorded in this fleet, so v1 was not checked", r.stdout)
        self.assertNotIn("artifact://real is", r.stdout)
        with open(os.path.join(self.tmp, "repo", "input.txt"), "w", encoding="utf-8") as fh:
            fh.write("one\n")
        own = tz("bob", "claim", "c.py", "x", "--depends-on", "input.txt", "--wait", "5")
        self.assertIn("built on input.txt sha256:", own.stdout, own.stderr)
        self.assertNotIn("is recorded in this fleet", own.stdout)  # tz read that version itself, so nothing was mistyped
        self.assertEqual(tz("bob", "done", "c.py", "x").returncode, 0)
        self.assertIn('then tz done "what changed". ', r.stderr)
        more = tz("bob", "claim", "b.py", "y")
        self.assertIn('then tz done b.py "what changed" (with no path it releases all your claims)', more.stderr)
        self.assertEqual(tz("bob", "done", "b.py", "what changed").returncode, 0)
        self.assertIn('then tz done "what changed". ', tz("bob", "claim", "a.py", "z").stderr)  # one claim again

    def test_missed_path_never_finishes_a_task_or_frees_another_claim(self) -> None:
        from tz.core.fleet import State
        from tz.daemon.autostart import _AUTO_OPTIONS

        repo, home = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "home")
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)
        fleet = resolve_repo_fleet(repo)[0]
        self._track(fleet, home)
        with Fleet(fleet, home=home, **_AUTO_OPTIONS) as f:
            f.spawn("diagnose client", agent="ada")
            log = f.path

        def tz(*args: str) -> subprocess.CompletedProcess[str]:
            env = {**self._env(home, "ada"), "TZ_HOME": home, "TZ_FLEET": fleet}
            return subprocess.run([sys.executable, "-m", "tz", *args], cwd=repo, env=env, capture_output=True, text=True, timeout=20)

        first = tz("claim", "a.txt", "keep this")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertEqual(tz("take").returncode, 0)
        self.assertEqual(State.from_log(fleet, log).tasks.tasks["t1"]["status"], "running")
        for name in ['two words.py', 'test']:
            open(os.path.join(repo, name), 'w').close()
        for args in [('two words.py',), ('./two words.py',), ('missing.properties', 'updated'),
                     ('client.py', 'diagnosed'), ('client.py',), ('src/typo', 'no edits'), ('two words.py', 'diagnosed')]:
            missed = tz("done", *args)
            self.assertEqual(missed.returncode, 2, missed.stdout + missed.stderr)
            self.assertEqual(State.from_log(fleet, log).tasks.tasks["t1"]["status"], "running")
        def relay(text: str) -> int:
            code = ('import os,sys; from tz.mcp.stdio import _day0_call; '
                    'sys.exit(int(_day0_call("done",{"summary":sys.argv[1]},sys.argv[2],sys.argv[3])["isError"]))')
            p = subprocess.run([sys.executable, '-c', code, text, fleet, home], env=self._env(home, 'ada'),
                               cwd=repo, capture_output=True, text=True, timeout=20)
            self.assertNotIn('Traceback', p.stderr)
            return p.returncode

        for text in ['two words.py', 'two words.py diagnosed', 'missing.properties updated', 'a.txt,', 'a.txt: fixed']:
            self.assertEqual(relay(text), 1)
            self.assertEqual(State.from_log(fleet, log).tasks.tasks['t1']['status'], 'running')
        # A lease can precede file creation. A shorter lease must not win
        # merely because the relay has no argv boundaries.
        for path in ('not yet.py', 'new', 'new entry.py'):
            self.assertEqual(tz('claim', path, 'create later').returncode, 0)
        self.assertEqual(tz('done', 'not yet.py').returncode, 0)
        self.assertEqual(State.from_log(fleet, log).tasks.tasks['t1']['status'], 'running')
        self.assertEqual(relay('new entry.py diagnosed'), 0)
        self.assertIn('new released', tz('done', 'new').stdout)
        self.assertEqual(tz('claim', 'two words.py', 'fix').returncode, 0)
        self.assertEqual(relay('two words.py'), 0)
        for use_relay in (False, True):
            paths = ['two words.py', 'other.py', 'new  entry.py']
            for path in [*paths, 'new']:
                self.assertEqual(tz('claim', path, 'fix').returncode, 0)
            if use_relay:
                self.assertEqual(relay(' '.join(paths) + ' checks passed'), 0)
            else:
                self.assertEqual(tz('done', *paths, 'checks passed').returncode, 0)
            grants = LeaseStore(fleet, home=home).reap()['leases'].values()
            self.assertEqual(sorted(p for r in grants if r['status'] == 'live' for p in r['paths']), ['a.txt', 'new'])
            self.assertIn('new released', tz('done', 'new').stdout)
        self.assertEqual(State.from_log(fleet, log).tasks.tasks['t1']['status'], 'running')
        self.assertIn("a.txt released", tz("done", "a.txt", "review complete").stdout)
        self.assertEqual(relay('test passed'), 0)
        self.assertEqual(State.from_log(fleet, log).tasks.tasks["t1"]["status"], "completed")

    def test_done_with_several_paths_releases_each_and_keeps_the_rest(self) -> None:
        repo, home = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "home")
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)
        for name in ("b.txt", "c.txt", "d.txt"):
            with open(os.path.join(repo, name), "w", encoding="utf-8") as handle:
                handle.write(name)

        def tz(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, "-m", "tz", *args], cwd=repo, env={**self._env(home, "ada"), "TZ_HOME": home}, capture_output=True, text=True, encoding="utf-8", timeout=20)

        self.assertEqual(tz("claim", "a.txt", "b.txt", "c.txt", "d.txt", "four files").returncode, 0)
        fleet = resolve_repo_fleet(repo)[0]
        self._track(fleet, home)
        done = tz("done", "a.txt", "b.txt", "c.txt", "three are finished")
        self.assertEqual((done.returncode, done.stdout.splitlines()[:3]), (0, ["ok done a.txt released", "ok done b.txt released", "ok done c.txt released"]), done.stderr)
        self.assertIn("three are finished", tz("history", "b.txt").stdout)  # the text after the paths is kept, under each path it names
        self.assertNotIn("three are finished", tz("history", "d.txt").stdout)
        self.assertEqual([r["paths"] for r in LeaseStore(fleet, home=home).reap()["leases"].values() if r["status"] == "live"], [["d.txt"]])
        stray = tz("done", "d.txt", "typo.txt")  # a path left over is refused, never stored as the why
        self.assertEqual((stray.returncode, "not typo.txt" in stray.stderr, "typo.txt" in tz("history", "d.txt").stdout), (2, True, False), stray.stderr)

    def test_get_on_a_file_shows_who_holds_read_interest_in_it(self) -> None:
        repo, home = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "home")
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(os.path.join(repo, "src"))
        os.makedirs(home)
        for name in (os.path.join("src", "b.py"), "odd:name.txt"):
            with open(os.path.join(repo, name), "w", encoding="utf-8") as handle:
                handle.write(name)

        def tz(seat: str, *args: str) -> tuple[int, list[str], str]:
            ran = subprocess.run([sys.executable, "-m", "tz", *args], cwd=repo, env={**self._env(home, seat), "TZ_HOME": home}, capture_output=True, text=True, encoding="utf-8", timeout=20)
            return ran.returncode, ran.stdout.splitlines(), ran.stderr

        self.assertEqual(tz("bob", "claim", "--mode", "advisory", "--", "read:a.txt", "pi read: the header")[0], 0)
        self._track(resolve_repo_fleet(repo)[0], home)
        self.assertEqual(tz("bob", "claim", "--mode", "advisory", "--", "read:src/b.py", "pi read: the parser")[0], 0)
        self.assertEqual(tz("bob", "claim", "odd:name.txt", "a real file with a colon in its name")[0], 0)
        self.assertEqual(tz("ada", "get", "a.txt")[:2], (0, ["claim/bob/read:a.txt\tpi read: the header"]))  # a top-level file has no "/" in it
        self.assertEqual(tz("ada", "get", "src/b.py")[:2], (0, ["claim/bob/read:src/b.py\tpi read: the parser"]))
        self.assertEqual(tz("ada", "get", "name.txt")[0], 1)  # `odd:name.txt` is its own file, not interest in `name.txt`
        self.assertEqual(tz("bob", "done", "read:a.txt", "read:src/b.py", "read it")[0], 0)
        code, lines, err = tz("ada", "get", "src/b.py")
        self.assertEqual((code, lines), (1, []))
        self.assertIn("nothing matches src/b.py. Try: tz world --screen", err)  # the file is there and nobody is on it: the fleet screen is next
        self.assertIn("nothing matches nope/x.py. Try: tz get\n", tz("ada", "get", "nope/x.py")[2])

    def test_a_view_prints_its_stamp_and_head_checks_it_after_more_writes(self) -> None:
        repo, home = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "home")
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)

        def tz(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, "-m", "tz", *args], cwd=repo, env={**self._env(home, "ada"), "TZ_HOME": home}, capture_output=True, text=True, encoding="utf-8", timeout=20)

        put = tz("put", "contract/api", "POST /login returns 201")
        self.assertEqual(put.returncode, 0, put.stderr)
        self._track(resolve_repo_fleet(repo)[0], home)
        self.assertNotIn("at: ", put.stderr)  # a write names the record it made; only a view is stamped
        got = tz("get", "contract/api")
        stamps = [line[4:] for line in got.stderr.splitlines() if line.startswith("at: ")]
        self.assertEqual((got.returncode, len(stamps)), (0, 1), got.stderr)
        self.assertRegex(stamps[0], r"^\d+:[0-9a-f]{16}$")
        self.assertEqual(tz("put", "contract/later", "a later fact").returncode, 0)
        check = tz("head", "--at", stamps[0])
        self.assertEqual((check.returncode, check.stdout.startswith(f"ok head {stamps[0]} is part of this log")), (0, True), check.stderr)
        seq, _, head = stamps[0].partition(":")
        wrong = tz("head", "--at", f"{seq}:{'0' * 16 if head != '0' * 16 else '1' * 16}")
        self.assertEqual(wrong.returncode, 2)

        # `tz get k 2>&1 | grep -q x`: grep leaves on the match, so the stamp meets a closed pipe. The view still exits 0
        read_end, write_end = os.pipe()
        os.close(read_end)
        try:
            piped = subprocess.run([sys.executable, "-m", "tz", "get", "contract/api"], cwd=repo, env={**self._env(home, "ada"), "TZ_HOME": home}, stdout=subprocess.PIPE, stderr=write_end, text=True, encoding="utf-8", timeout=60)
        finally:
            os.close(write_end)
        self.assertEqual((piped.returncode, "POST /login returns 201" in piped.stdout), (0, True))

        # `tz find x 2>&1 | python -c 'json.load(...)'`: stderr merged into a piped stdout gets no stamp, so the JSON parses
        merged = subprocess.run([sys.executable, "-m", "tz", "find", "login"], cwd=repo, env={**self._env(home, "ada"), "TZ_HOME": home}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(merged.returncode, 0, merged.stdout)
        self.assertNotIn("at: ", merged.stdout)
        self.assertEqual(json.loads(merged.stdout)[0]["key"], "contract/api")
        empty = subprocess.run([sys.executable, "-m", "tz", "recv"], cwd=repo, env={**self._env(home, "ada"), "TZ_HOME": home}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", timeout=20)
        self.assertEqual((empty.returncode, json.loads(empty.stdout)["ok"]), (0, None), empty.stdout)  # `no unread mail` stays out of it too

    def test_get_of_one_key_prints_it_whole_and_a_cut_line_says_how_to_see_it_all(self) -> None:
        repo, home = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "home")
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)

        def tz(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, "-m", "tz", *args], cwd=repo, env={**self._env(home, "ada"), "TZ_HOME": home}, capture_output=True, text=True, encoding="utf-8", timeout=20)

        state = "state line one " * 50 + "\nthe last line"
        self.assertEqual(tz("put", "contract/now", state).returncode, 0)
        self._track(resolve_repo_fleet(repo)[0], home)
        # Reading it back and putting it again must not lose the tail
        self.assertEqual(tz("get", "contract/now").stdout, f"contract/now\t{state}\n")
        self.assertEqual(tz("put", "contract/old", state).returncode, 0)
        cut = " ".join(state.split())[:597]
        self.assertEqual(sorted(tz("get", "contract/").stdout.splitlines()), [f"{k}\t{cut}... (whole: tz get {k} --full)" for k in ("contract/now", "contract/old")])
        # Over the 32 KB inline limit the record keeps only a 4 KB head. The whole value still comes back
        big = "x" * 40_000 + " the end"
        self.assertEqual(tz("put", "contract/big", big).returncode, 0)
        self.assertEqual(tz("get", "contract/big").stdout, f"contract/big\t{big}\n")
        address = json.loads(tz("get", "contract/big", "--jsonl").stdout)["address"]
        self.assertIn(big, tz("get", address, "--full").stdout)
        listed = [line for line in tz("get", "contract/").stdout.splitlines() if line.startswith("contract/big\t")]
        self.assertRegex(listed[0], r"x\.\.\. \(whole: tz read tz://\S+\)$")  # a listing keeps the 4 KB head and says where the rest is
        self.assertIn(" the end", tz("read", listed[0].rsplit(" ", 1)[1].rstrip(")")).stdout)  # and the hint runs


if __name__ == "__main__":
    unittest.main()


class TestWhoHearsAMovedInput(unittest.TestCase):
    def test_every_live_claim_one_mail_per_input_and_nothing_false_or_across_a_board(self) -> None:
        from tz.daemon.leases import _caller, apply

        def claim(fl: Fleet, seat: str, paths: list[str], deps: dict[str, str] | None = None, **kw: str) -> None:
            self.assertTrue(apply(fl, {"op": "acquire", "seat": seat, "paths": paths, "intent": "w", "depends_on": deps or {}, **kw})["ok"])

        def ship(fl: Fleet, seat: str, scope: str, etag: str, deps: dict[str, str] | None = None) -> None:
            claim(fl, seat, [scope], deps)
            apply(fl, {"op": "release", "seat": seat, "paths": [scope], "etag": etag})

        def mail(fl: Fleet, to: str) -> list[str]:
            return [m["body"] for m in fl.state.messages.messages.values() if m["to"] == to]

        with tempfile.TemporaryDirectory() as tmp, Fleet("two-trees", home=tmp) as fl:
            ship(fl, "alice", "rule://tax", "v1")
            claim(fl, "carol", ["a.py"], {"rule://tax": "v1"}, root="/r/wt1", repo="/r/.git")
            claim(fl, "carol", ["a.py"], root="/r/wt2", repo="/r/.git")  # the same file in a second worktree, no inputs named
            ship(fl, "alice", "rule://tax", "v2")
            self.assertEqual(len(mail(fl, "carol")), 1)  # the older claim is live, so it still hears
        with tempfile.TemporaryDirectory() as tmp, Fleet("many-files", home=tmp) as fl:
            ship(fl, "alice", "rule://tax", "v1")
            ship(fl, "bob", "lib://tax", "b1", {"rule://tax": "v1"})
            claim(fl, "carol", [f"f{i}.py" for i in range(64)], {"rule://tax": "v1"}, root="/r", repo="/r/.git")
            claim(fl, "dave", [f"g{i}.py" for i in range(64)], {"lib://tax": "b1"}, root="/r", repo="/r/.git")
            ship(fl, "alice", "rule://tax", "v2")
            self.assertEqual(len(mail(fl, "carol")), 1)  # one per holder and input, not one per file
            self.assertEqual(mail(fl, "dave"), ["alice changed rule://tax, now v2. Built on an older rule://tax: lib://tax (an input of your claim on g0.py). Rebuild it on the new one before you ship."])
        with tempfile.TemporaryDirectory() as tmp, Fleet("ahead", home=tmp) as fl:
            ship(fl, "alice", "rule://tax", "v1")
            ship(fl, "bob", "lib://tax", "b1", {"rule://tax": "v1"})
            claim(fl, "carol", ["pkg://tax"], {"lib://tax": "b2"})  # b2: bob built it on v2 and has not shipped it
            ship(fl, "alice", "rule://tax", "v2")
            self.assertEqual(mail(fl, "carol"), [])
        with tempfile.TemporaryDirectory() as tmp, Fleet("board", home=tmp, boards={"sec": ["alice", "bob"]}) as fl:
            ship(fl, "alice", "rule://tax", "v1")
            made = fl.acquire_resource("lib://secret", board="sec", depends_on={"rule://tax": "v1"}, ttl_ms=60000, _caller=_caller(fl, "bob"))["grant"]["id"]
            fl.release_resource(made, etag="s1", _caller=_caller(fl, "bob"))
            claim(fl, "carol", ["pkg://tax"], {"lib://secret": "s1"})
            ship(fl, "alice", "rule://tax", "v2")
            self.assertEqual(mail(fl, "carol"), [])  # a link made on a board is not walked for a seat off it


class TestTheDoorTrustsNoClient(unittest.TestCase):
    def test_the_door_refuses_more_paths_than_a_client_may_send(self) -> None:
        from tz.daemon.leases import apply

        with tempfile.TemporaryDirectory() as tmp, Fleet("door", home=tmp) as fl:
            with self.assertRaisesRegex(ValueError, "1..64 valid paths"):
                apply(fl, {"op": "acquire", "seat": "ada", "paths": [f"f{i}.py" for i in range(3000)]})
            self.assertEqual(fl.state.resources.grants, {})
            self.assertTrue(apply(fl, {"op": "acquire", "seat": "ada", "paths": ["a.py"]})["ok"])

    def test_a_request_id_follows_its_paths_not_their_order(self) -> None:
        from tz.daemon.leases import apply

        with tempfile.TemporaryDirectory() as tmp, Fleet("door2", home=tmp) as fl:
            ask = lambda seat, paths, **kw: apply(fl, {"op": "acquire", "seat": seat, "paths": paths, "request_id": "R", **kw})  # noqa: E731
            ids = lambda: sorted(g["id"] for g in fl.state.resources.active())  # noqa: E731
            ask("ada", ["a.py", "b.py", "c.py"])
            first = ids()
            ask("ada", ["c.py", "a.py", "b.py"])  # the same call in another order is the same request
            self.assertEqual(ids(), first)
            apply(fl, {"op": "release", "seat": "ada"})
            self.assertTrue(ask("ada", ["b.py", "a.py"])["ok"])  # after tz done the id is free
            # a refused path leaves nothing behind: the one-path id R holds x.py, so [y.py] under R is refused
            apply(fl, {"op": "release", "seat": "ada"})
            ask("ada", ["x.py"])
            for other in ({"paths": ["y.py"]}, {"paths": ["x.py"], "root": "/another/repo"}):  # another file, and the same name in another repo
                with self.assertRaisesRegex(Refused, "holds 'x.py'"):
                    apply(fl, {"op": "acquire", "seat": "ada", "request_id": "R", **other})
            self.assertEqual([g["scope"] for g in fl.state.resources.active()], ["x.py"])

    def test_drift_is_about_another_seat_and_a_folder_holder_is_named_as_one(self) -> None:
        from tz.cli.output import drift_line, overlap_line
        from tz.daemon.leases import apply

        with tempfile.TemporaryDirectory() as tmp, Fleet("door3", home=tmp) as fl:
            ask = lambda seat, paths, sha, **kw: apply(fl, {"op": "acquire", "seat": seat, "paths": paths, "root": "/r", "hashes": {p: sha for p in paths}, **kw})  # noqa: E731
            ask("ada", ["f.js"], "old", ttl=0.1)
            ask("bob", ["g.js"], "old", ttl=0.1)
            time.sleep(0.15)  # both claims lapse, never closed
            drifts = lambda res: [(o["seat"], o["path"], o.get("own", False)) for o in res["overlaps"] if o.get("kind") == "drift"]  # noqa: E731
            first = ask("ada", ["f.js"], "new", ttl=0.1)
            self.assertEqual(drifts(first), [("ada", "f.js", True)])  # the change may be someone else's, so she is told
            self.assertIn("drift: f.js changed since you claimed it, and that claim lapsed", drift_line(next(o for o in first["overlaps"] if o.get("kind") == "drift")))
            self.assertNotIn("git diff", drift_line(next(o for o in first["overlaps"] if o.get("kind") == "drift"), git=False))  # outside a repo there is no diff to run
            time.sleep(0.15)
            self.assertEqual(drifts(ask("ada", ["f.js"], "new")), [])  # told once: the old claim was closed, and was: on every later claim
            self.assertEqual(drifts(ask("ada", ["g.js"], "new")), [("bob", "g.js", False)])
            ask("cy", ["tests"], "x", intent="sweep")
            ask("cy", ["a.py"], "x", intent="one file")
            rows = [overlap_line(o) for o in ask("dee", ["a.py", "tests/core/t.py"], "x")["overlaps"] if o.get("seat") == "cy"]
            self.assertEqual([r.split(". Active")[0].split(", active")[0] for r in rows], ["overlap: cy is editing a.py (one file)", "overlap: cy holds the folder tests/ (sweep), which covers tests/core/t.py"])  # was: one row, the folder under the file's intent
            ask("eve", ["lib/x.py"], "x", intent="one")
            self.assertIn("overlap: eve is editing lib/x.py (one)", overlap_line(next(o for o in ask("fay", ["lib"], "y")["overlaps"] if o.get("seat") == "eve")))  # was: eve is editing lib

    def test_two_spellings_of_one_home_name_one_socket(self) -> None:
        from tz.daemon.auth import MAX_SUN_PATH, sock_path

        with tempfile.TemporaryDirectory() as tmp:
            real_tmp = os.path.realpath(tmp)
            long = os.path.join(real_tmp, "r" * max(1, MAX_SUN_PATH + 4 - len(os.path.join(real_tmp, "", "fleets", "f", "face", "sock"))), "fleets", "f")
            os.makedirs(long)
            os.symlink(os.path.dirname(os.path.dirname(long)), os.path.join(real_tmp, "s"))
            short = os.path.join(real_tmp, "s", "fleets", "f")  # this spelling fits a socket path, the real one does not
            self.assertLess(len(os.path.join(short, "face", "sock")), MAX_SUN_PATH)
            self.assertEqual(sock_path(short), sock_path(long))

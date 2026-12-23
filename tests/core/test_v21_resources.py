"""End-to-end tests for v2.1 single-log TTL resource grants, tz.ext packs, and audit fixes."""
from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest

from tz.core import Fleet, Refused, State
from tz.ext import CODE_PACK, RESEARCH_PACK, PackRegistry
from tz.hooks.install import _rel_inside


class TestV21SingleLogResources(unittest.TestCase):
    def test_cross_harness_single_log_and_deterministic_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Fleet("v21", home=tmp) as fl:
                s_claude = fl.join("alice-dev", role="dev", harness="claude")
                s_codex = fl.join("bob-dev", role="dev", harness="codex")
                s_pi = fl.join("carol-lead", role="lead", harness="pi")

                r1 = fl.call(s_claude.token, "acquire_resource", {"scope": "file://repo/src/api.py", "ttl_ms": 60_000, "request_id": "req-1", "note": "refactor api"})
                self.assertEqual(r1["ok"]["status"], "granted")
                gid1 = r1["ok"]["grant"]["id"]
                self.assertEqual(r1["ok"]["overlaps"], [])

                r1_dup = fl.call(s_claude.token, "acquire_resource", {"scope": "file://repo/src/api.py", "ttl_ms": 60_000, "request_id": "req-1"})
                self.assertTrue(r1_dup["ok"]["idempotent"])
                self.assertEqual(r1_dup["ok"]["grant"]["id"], gid1)

                r2 = fl.call(s_codex.token, "acquire_resource", {"scope": "file://repo/src/api.py", "ttl_ms": 60_000})
                self.assertEqual(r2["ok"]["status"], "granted")
                self.assertEqual([h["holder"] for h in r2["ok"]["overlaps"]], ["alice-dev"])

                live = fl.call(s_pi.token, "resources", {"scope": "file://repo/src/"})["ok"]
                self.assertEqual([g["holder"] for g in live], ["alice-dev", "bob-dev"])
                self.assertFalse(os.path.exists(os.path.join(fl.folder, "leases.json")))

                fl.call(s_claude.token, "release_resource", {"grant_id": gid1, "etag": "sha256:aaa111", "produces": ["artifact://api-schema"]})
                replayed = State.from_log("v21", fl.log.path)
                self.assertEqual(replayed, fl.state)
                self.assertEqual(replayed.resources.etags[(None, "artifact://api-schema")]["etag"], "sha256:aaa111")

    def test_a_refused_claim_leaves_one_log_line_per_grant_in_its_way(self) -> None:
        from tz.core.log import read_log
        from tz.ui import top

        def refusals(path: str) -> list[dict]:
            return [ev for ev in read_log(path)[0] if ev["kind"] == "resource.tx" and ev["body"]["op"] == "refuse"]

        with tempfile.TemporaryDirectory() as tmp:
            with Fleet("refuse", home=tmp) as fl:
                a, b = fl.join("alice"), fl.join("bob")
                held = fl.call(a.token, "acquire_resource", {"scope": "shop/money.py", "mode": "exclusive", "ttl_ms": 60_000})["ok"]
                for _ in range(3):  # a retry loop must not flood the log
                    busy = fl.call(b.token, "acquire_resource", {"scope": "shop/money.py"})["ok"]
                    self.assertEqual((busy["status"], busy["reason"]), ("busy", "exclusive conflict"))
                rows = refusals(fl.log.path)
                self.assertEqual(len(rows), 1)
                self.assertEqual((rows[0]["agent"], rows[0]["body"]["scope"], rows[0]["body"]["held_by"], rows[0]["body"]["id"]),
                                 ("bob", "shop/money.py", ["alice"], held["grant"]["id"]))
                self.assertEqual(top._words(rows[0], rows[0]["body"], "resource.tx"), "bob was refused shop/money.py: alice holds it")
                self.assertEqual([g["holder"] for g in fl.resources("shop/money.py")], ["alice"])  # a refusal grants nothing

                fl.call(a.token, "release_resource", {"grant_id": held["grant"]["id"]})
                fl.call(a.token, "acquire_resource", {"scope": "shop/money.py", "mode": "exclusive", "ttl_ms": 60_000})
                self.assertEqual(fl.call(b.token, "acquire_resource", {"scope": "shop/money.py"})["ok"]["status"], "busy")
                self.assertEqual(len(refusals(fl.log.path)), 2)  # a new grant in the way is a new conflict
                self.assertEqual(State.from_log("refuse", fl.log.path), fl.state)
            with Fleet("refuse", home=tmp) as again:  # the dedupe set comes back from the log
                bob = again.join("bob")
                self.assertEqual(again.call(bob.token, "acquire_resource", {"scope": "shop/money.py"})["ok"]["status"], "busy")
                self.assertEqual(len(refusals(again.log.path)), 2)

    def test_exclusive_and_quota_policies_via_tz_ext(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Fleet("v21ext", home=tmp, captains=("lead",)) as fl:
                reg = PackRegistry()
                self.assertIs(reg.resolve("gpu://lab/0"), RESEARCH_PACK)
                self.assertIs(reg.resolve("src/main.py"), CODE_PACK)
                reg.install_all(fl, ("tz-code", "tz-research"))

                a = fl.join("alice", harness="claude")
                b = fl.join("bob", harness="codex")
                c = fl.join("cy", harness="pi")

                ga = fl.call(a.token, "acquire_resource", {"scope": "gpu://lab/0"})["ok"]
                self.assertEqual(ga["status"], "granted")
                gb = fl.call(b.token, "acquire_resource", {"scope": "gpu://lab/0"})["ok"]
                self.assertEqual(gb["status"], "busy")
                self.assertEqual(gb["wait_on"], "gpu://lab/0")

                e1 = fl.call(a.token, "acquire_resource", {"scope": "experiment://l2"})["ok"]
                e2 = fl.call(b.token, "acquire_resource", {"scope": "experiment://l2"})["ok"]
                e3 = fl.call(c.token, "acquire_resource", {"scope": "experiment://l2"})["ok"]
                self.assertEqual((e1["status"], e2["status"], e3["status"]), ("granted", "granted", "busy"))
                fl.call(a.token, "release_resource", {"grant_id": e1["grant"]["id"], "etag": "run-v2"})
                e3_retry = fl.call(c.token, "acquire_resource", {"scope": "experiment://l2", "depends_on": {"experiment://l2": "run-v1"}})["ok"]
                self.assertEqual(e3_retry["status"], "granted")
                self.assertEqual(len(e3_retry["stale_inputs"]), 1)
                self.assertEqual(e3_retry["stale_inputs"][0]["current"], "run-v2")

    def test_all_holder_wait_resource_and_ttl_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Fleet("v21wait", home=tmp) as fl:
                a = fl.join("alice")
                b = fl.join("bob")
                c = fl.join("cy")

                g_a = fl.call(a.token, "acquire_resource", {"scope": "file://repo/shared.py", "ttl_ms": 10_000})["ok"]["grant"]["id"]
                g_b = fl.call(b.token, "acquire_resource", {"scope": "file://repo/shared.py", "ttl_ms": 10_000})["ok"]["grant"]["id"]

                result: dict = {}

                def waiter() -> None:
                    result["res"] = fl.call(c.token, "wait_resource", {"scope": "file://repo/shared.py", "timeout": 3.0})["ok"]

                t = threading.Thread(target=waiter)
                t.start()
                time.sleep(0.08)
                fl.call(a.token, "release_resource", {"grant_id": g_a, "etag": "e1"})
                time.sleep(0.08)
                self.assertTrue(t.is_alive())
                fl.call(b.token, "release_resource", {"grant_id": g_b, "etag": "e2"})
                t.join(timeout=2.0)
                self.assertFalse(t.is_alive())
                self.assertTrue(result["res"]["free"])
                self.assertEqual(result["res"]["etag"]["etag"], "e2")

                fl.call(a.token, "acquire_resource", {"scope": "file://repo/expiring.py", "ttl_ms": 150})
                w_exp = fl.call(c.token, "wait_resource", {"scope": "file://repo/expiring.py", "timeout": 2.0})["ok"]
                self.assertTrue(w_exp["free"])

    def test_a_quota_wait_agrees_with_the_claim_that_follows_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, Fleet("place", home=tmp, captains=["boss"]) as fl:
            a, b, c, boss = fl.join("ann"), fl.join("bob"), fl.join("cy"), fl.join("boss")
            free = lambda scope, **k: c.call("wait_resource", {"scope": scope, "timeout": 0, **k})["ok"]  # noqa: E731
            a.call("acquire_resource", {"scope": "slot://m"})
            self.assertFalse(free("slot://m")["free"])
            b.call("acquire_resource", {"scope": "slot://m", "mode": "quota", "capacity": 3})
            seen = free("slot://m")
            self.assertEqual((seen["free"], sorted(g["holder"] for g in seen["holders"])), (True, ["ann", "bob"]))
            self.assertFalse(free("slot://m", alone=True)["free"])
            boss.call("resource_policy", {"scope": "slot://m", "mode": "exclusive"})  # set after the quota: a claim is refused now
            self.assertFalse(free("slot://m")["free"])
            self.assertEqual(c.call("acquire_resource", {"scope": "slot://m"})["ok"]["status"], "busy")
            boss.call("resource_policy", {"scope": "gpu", "mode": "quota", "capacity": 2})
            a.call("acquire_resource", {"scope": "gpu"})
            self.assertTrue(free("gpu")["free"])
            b.call("acquire_resource", {"scope": "gpu"})
            self.assertFalse(free("gpu")["free"])
            self.assertEqual(c.call("acquire_resource", {"scope": "gpu"})["ok"]["status"], "busy")
            a.call("acquire_resource", {"scope": "docs/spec.md", "mode": "quota", "capacity": 3})  # a quota on a file inside a folder
            self.assertTrue(free("docs/spec.md")["free"])
            self.assertFalse(free("docs")["free"])  # a claim on the folder stays plain and meets it, so the wait goes on
            self.assertEqual(c.call("acquire_resource", {"scope": "docs"})["ok"]["grant"]["mode"], "advisory")

    def test_grant_rules_a_caller_cannot_talk_its_way_round(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, Fleet("rules", home=tmp, boards={"team": ["bob"], "ops": ["dave"]}, captains=["boss"]) as fl:
            a, b, c, d, boss = fl.join("alice"), fl.join("bob"), fl.join("carol"), fl.join("dave"), fl.join("boss")
            status = lambda r: r["ok"]["status"]  # noqa: E731
            # the policy is a floor: asking for advisory on an exclusive or quota scope does not loosen it
            boss.call("resource_policy", {"scope": "locked", "mode": "exclusive"})
            boss.call("resource_policy", {"scope": "gpu", "mode": "quota", "capacity": 1})
            self.assertEqual(status(a.call("acquire_resource", {"scope": "locked/x.py", "mode": "advisory"})), "granted")
            self.assertEqual(status(c.call("acquire_resource", {"scope": "locked/x.py", "mode": "advisory"})), "busy")
            self.assertEqual(status(a.call("acquire_resource", {"scope": "gpu", "mode": "advisory"})), "granted")
            self.assertEqual(status(c.call("acquire_resource", {"scope": "gpu", "mode": "advisory"})), "busy")
            # a looser policy on a child does not loosen its parent, and still rules inside the child
            boss.call("resource_policy", {"scope": "tree", "mode": "exclusive"})
            boss.call("resource_policy", {"scope": "tree/free/*", "mode": "advisory"})
            self.assertEqual(a.call("acquire_resource", {"scope": "tree"})["ok"]["grant"]["mode"], "exclusive")
            a.call("release_resource", {"grant_id": a.call("resources", {"scope": "tree"})["ok"][0]["id"]})
            self.assertEqual([status(s.call("acquire_resource", {"scope": "tree/free/x.py"})) for s in (a, c)], ["granted", "granted"])
            # a file is one file on every board, and one file under every spelling
            self.assertEqual(status(a.call("acquire_resource", {"scope": "src/a.py", "mode": "exclusive"})), "granted")
            self.assertEqual(status(b.call("acquire_resource", {"scope": "src/a.py", "mode": "exclusive", "board": "team"})), "busy")
            for spelling in ("./src/a.py", "src//a.py", "src/./a.py", "./", "./*"):
                self.assertEqual(status(c.call("acquire_resource", {"scope": spelling, "mode": "exclusive"})), "busy", spelling)
            # a seat that is not on the board learns who holds the scope, never the board or its note
            b.call("acquire_resource", {"scope": "secret/plan.md", "mode": "exclusive", "board": "team", "note": "team-only note"})
            busy = c.call("acquire_resource", {"scope": "secret/plan.md"})["ok"]
            waited = c.call("wait_resource", {"scope": "secret", "timeout": 0})["ok"]
            for seen in (busy["holders"], waited["holders"]):
                self.assertEqual([(g["holder"], g["board"], g["note"]) for g in seen], [("bob", None, "")])
            self.assertIn("refused", c.call("wait_resource", {"scope": "secret", "board": "team", "timeout": 0}))
            self.assertEqual(status(d.call("acquire_resource", {"scope": "secret/plan.md", "mode": "exclusive", "board": "ops"})), "busy")  # two boards, one file
            held = fl.state.resources.active("secret/plan.md")[0]["id"]
            self.assertEqual([boss.call("renew_resource", {"grant_id": held})["ok"][k] for k in ("holder", "board", "note")], ["bob", None, ""])
            # one request_id names one scope; a retry of the same call still gets its grant back
            first = a.call("acquire_resource", {"scope": "one.py", "request_id": "r1"})["ok"]
            again = a.call("acquire_resource", {"scope": "one.py", "request_id": "r1"})["ok"]
            self.assertEqual((again["idempotent"], again["grant"]["id"]), (True, first["grant"]["id"]))
            self.assertTrue(a.call("acquire_resource", {"scope": "./one.py", "request_id": "r1"})["ok"]["idempotent"])
            self.assertIn("holds 'one.py'", a.call("acquire_resource", {"scope": "two.py", "request_id": "r1"})["refused"])
            a.call("release_resource", {"grant_id": first["grant"]["id"]})  # once the grant is gone the id is free again
            self.assertEqual(status(a.call("acquire_resource", {"scope": "two.py", "request_id": "r1"})), "granted")
            first = a.call("acquire_resource", {"scope": "n.py"})["ok"]
            # renew takes the null the tool schema allows
            self.assertIn("ok", a.call("renew_resource", {"grant_id": first["grant"]["id"], "ttl_ms": None}))

    def test_audit_fixes_r1_and_dotfile_hook(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dot = os.path.join(tmp, ".github", "workflows", "ci.yml")
            os.makedirs(os.path.dirname(dot), exist_ok=True)
            with open(dot, "w", encoding="utf-8") as fh:
                fh.write("name: ci\n")
            self.assertEqual(_rel_inside(dot, tmp), ".github/workflows/ci.yml")

        with tempfile.TemporaryDirectory() as tmp:
            with Fleet("r1test", home=tmp) as fl:
                fl.join("alice")
                fl.join("bob")
                log_path = fl.log.path
            with open(log_path, "rb") as fh:
                raw_lines = fh.read().splitlines(keepends=True)
            with open(log_path, "wb") as fh:
                fh.writelines(raw_lines)
                fh.write(b'{"v":2,"seq":999,"broken')
            with Fleet("r1test", home=tmp) as fl_ok:
                self.assertEqual(fl_ok.log.torn, 1)

            bad_lines = list(raw_lines)
            bad_lines[1] = b"NOT_VALID_JSON_IN_MIDDLE\n"
            with open(log_path, "wb") as fh:
                fh.writelines(bad_lines)
            with self.assertRaises((ValueError, Refused)):
                Fleet("r1test", home=tmp)

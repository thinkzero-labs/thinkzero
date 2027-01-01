"""`tz fleet merge`: two real fleets, one brought into the other, checked through the CLI and tz verify."""

import io
import json
import os
from pathlib import Path
from unittest.mock import patch

from .test_world_cli import WorldTest


class TestFleetMerge(WorldTest):
    def setUp(self):
        super().setUp()
        for name in ("alpha", "beta"):
            program = Path(self.tmp, f"{name}.py")
            program.write_text(f'NAME = "{name}"\nFLEET = {{"admins": ["ann"]}}\nTASKS = []\n', encoding="utf-8")  # ann may steer in both
            self._track(name, self.tmp)
            up = self._tz(self.tmp, "up", str(program), "--daemon", "--home", self.tmp)
            self.assertEqual(up.returncode, 0, up.stderr)
        self.big = "long note " * 3000
        for key, value in (("shared/same", "x"), ("shared/diff", "from alpha"), ("only/alpha", "a")):
            self.call("alpha", "ann", "put", key, value)
        for key, value in (("shared/same", "x"), ("shared/diff", "from beta"), ("only/beta", "b"), ("only/big", self.big)):
            self.call("beta", "bea", "put", key, value)
        self.call("beta", "bea", "ask", "ann", "still there?")

    def call(self, fleet, agent, *args, code=0):
        result = self._tz(self.tmp, *args, "-f", fleet, "--home", self.tmp, agent=agent)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result

    def record(self, key):
        return json.loads(self.call("alpha", "ann", "get", key, "--full", "--jsonl").stdout)

    def merge(self, *extra, code=0):
        return self.call("alpha", "ann", "fleet", "merge", "beta", *extra, code=code)

    def log_size(self, fleet):
        return os.path.getsize(os.path.join(self.tmp, fleet, "log.jsonl"))

    def test_merge_keeps_both_histories_and_settles_nothing_silently(self):
        before = self.log_size("alpha")
        dry = self.merge("--dry-run", code=3)
        self.assertIn("would merge fleet beta", dry.stdout)
        self.assertIn("2 new, 0 updated, 1 same, 1 conflicts", dry.stdout)
        self.assertEqual(self.log_size("alpha"), before, "a dry run writes nothing")

        out = self.merge(code=3).stdout
        self.assertIn("ok merged fleet beta", out)
        self.assertIn("2 new, 0 updated, 1 same, 1 conflicts", out)
        self.assertIn("stayed behind: seats, leases, mail, 1 open asks", out)
        self.assertFalse([k for k in self.keys() if k.startswith("ask/")], "an open ask stays history")

        only = self.record("only/beta")
        self.assertEqual(only["body"], "b")
        origin = [c for c in only["cites"] if c.startswith("origin:")]
        self.assertEqual(len(origin), 1)
        self.assertTrue(origin[0].endswith(":bea"), origin)
        self.assertEqual(self.call("alpha", "ann", "get", "only/big", "--full").stdout.count("long note"), 3000)

        self.assertEqual(self.record("shared/diff")["body"], "from alpha", "this fleet's value stays current")
        merged = self.record(next(k for k in self.keys() if k.startswith("merged/")))["body"]
        conflict = self.record(f"conflict/{merged['id'][:8]}/shared/diff")["body"]
        self.assertEqual((conflict["kept"]["value"], conflict["other"]["value"]), ("from alpha", "from beta"))
        self.assertEqual((merged["from"], merged["new"], merged["conflicts"]), ("beta", 2, 1))
        self.assertTrue(merged["hub"].count(":") == 1 and len(merged["head"]) == 64)

        copy = Path(self.tmp, "alpha", merged["copy"])
        self.assertEqual(copy.read_bytes(), Path(self.tmp, "beta", "log.jsonl").read_bytes()[: copy.stat().st_size])

        again = self.merge()
        self.assertIn("nothing new from fleet beta", again.stdout)

        self.call("beta", "bea", "put", "only/beta", "b2")
        third = self.merge().stdout
        self.assertIn("0 new, 1 updated, 0 same, 0 conflicts", third)
        self.assertEqual(self.record("only/beta")["body"], "b2")

        for fleet in ("alpha", "beta"):
            check = self.call(fleet, "ann", "verify")
            self.assertIn("ok tz verify", check.stdout)

    def test_merged_records_are_data_here(self):
        """B1 (a captain's merge must not bring direction), B2 (records tied to a seat
        name must not act for the seat of that name here)."""
        self.call("beta", "ann", "put", "rule/ship-friday", "ship friday")  # decision, standing
        self.call("beta", "ann", "put", "contract/direction", "ship it all")
        self.call("beta", "ann", "put", "direction/now", "rewrite it all", "--kind", "decision", "--priority", "standing")
        self.call("beta", "ann", "put", "proposal/steer-ann", json.dumps({"text": "ship now"}))
        self.call("beta", "ann", "put", "watch/ann/w1", json.dumps({"when": {"key": "handback/"}, "for": "bob"}))
        self.call("alpha", "bob", "ask", "ann", "is alpha green?")
        ask = next(k for k in self.keys() if k.startswith("ask/ann/bob"))
        self.call("beta", "ann", "put", f"done/ann-1", "answered there", "--cites", ask)
        out = self.merge(code=3).stdout  # shared/diff still conflicts
        self.assertIn("seat records", out)
        got = self.record("direction/now")
        self.assertEqual((got["kind"], got["priority"]), ("evidence", "low"))
        keys = self.keys()
        for key in ("rule/ship-friday", "contract/direction", "proposal/steer-ann", "watch/ann/w1"):
            self.assertNotIn(key, keys)
        self.assertIn(ask, keys, "the hub's own ask of the same key stays open")
        self.assertEqual([c for c in self.record("done/ann-1")["cites"] if not c.startswith("origin:")], [f"was:{ask}"])

    def test_plan_leaves_member_records_and_counts_unkeyed_ones_once(self):
        """B3 (an unkeyed record copied again when merged/<id> was not written) and spec item a (records by
        the other fleet's invited machines stay behind)."""
        from tz.cli.fleetmerge import plan

        def claim(seq, key, agent, body="x", cites=()):
            return {"seq": seq, "key": key, "agent": agent, "kind": "evidence", "priority": "low", "body": body, "cites": list(cites), "about": [], "address": f"tz://o/claim/{seq}"}

        other = {"member/eve.lap": claim(1, "member/eve.lap", "_tz", "lap"), "dogfood/eve.lap-1": claim(2, "dogfood/eve.lap-1", "eve.lap"),
                 "tz://o/claim/3": claim(3, None, "bea", "unkeyed"), "notes/a": claim(4, "notes/a", "bea")}
        first = plan({}, other, "oid", 0, self.tmp)
        self.assertEqual([args.get("key") for _, args in first["calls"]], [None, "notes/a"])
        self.assertEqual((first["tally"]["member_records"], first["tally"]["new"]), (1, 2))
        hub = {"tz://h/claim/9": {**claim(9, None, "ann", "unkeyed", cites=["origin:oid:3:bea"])}}
        again = plan(hub, other, "oid", 0, self.tmp)  # merged/<id> never written: upto is 0
        self.assertEqual([args.get("key") for _, args in again["calls"]], ["notes/a"])

    def test_a_key_written_while_the_merge_runs_is_kept(self):
        """ann may replace any record here, so only the read position keeps her merge from replacing bob's newer one."""
        from tz.cli import fleetmerge

        self.merge(code=3)
        self.call("beta", "bea", "put", "only/beta", "b2")
        self.call("beta", "bea", "put", "late/key", "from beta")
        plan, out = fleetmerge.plan, io.StringIO()

        def write_then_plan(*args):  # both logs are read by now, and nothing is written yet
            self.call("alpha", "ann", "put", "only/beta", "settled here")
            self.call("alpha", "bob", "put", "late/key", "from bob")
            return plan(*args)

        with patch.dict(os.environ, {"TZ_AGENT": "ann"}), patch.object(fleetmerge, "plan", write_then_plan):
            fleetmerge.run_merge("alpha", self.tmp, "beta", out=out)
        self.assertEqual((self.record("only/beta")["body"], self.record("late/key")["body"]), ("settled here", "from bob"))
        self.assertIn("refused only/beta: ", out.getvalue())
        self.assertIn("refused late/key: ", out.getvalue())

    def test_a_seat_that_cannot_finish_a_merge_is_told_who_can(self):
        self.merge(code=3)
        self.call("beta", "bea", "put", "only/beta", "b2")
        out = self.call("alpha", "cat", "fleet", "merge", "beta", code=2)
        self.assertIn("refused only/beta: ", out.stderr)
        self.assertIn('Try: tz ask ann "run tz fleet merge beta"', out.stderr)

    def test_a_key_in_the_other_log_stays_out(self):
        secret = "ghp_" + "Zq7" * 12  # made up
        why = self.call("beta", "bea", "put", "only/leak", secret, code=2).stderr
        allow = "allow/key/" + why.split("by its id (")[1].split(")")[0]
        self.call("beta", "ann", "put", allow, "made up")
        self.call("beta", "bea", "put", "only/leak", secret)
        out = self.merge(code=3)  # a yes in beta is no yes here, so the key and the yes both stay out
        self.assertNotIn(allow, self.keys())
        self.assertIn("refused only/leak: ", out.stdout)
        self.assertNotIn(secret, out.stdout + out.stderr)
        self.assertNotIn("only/leak", self.keys())
        self.assertIn("only/beta", self.keys())
        log = Path(self.tmp, "alpha", "log.jsonl").read_text(encoding="utf-8")
        self.assertNotIn(secret, log)
        self.assertNotIn(allow, log)

    def test_a_fleet_cannot_merge_itself(self):
        out = self.call("alpha", "ann", "fleet", "merge", "alpha", code=2)
        self.assertIn("own log", out.stderr + out.stdout)
        bare = self.call("alpha", "ann", "fleet", "merge", code=2)  # tz fleet merge with no OTHER exits 2 and names the form
        self.assertIn("needs the other fleet. Try: tz fleet merge <other", bare.stderr + bare.stdout)

    def keys(self):
        listing = self.call("alpha", "ann", "get").stdout
        return [line.split()[0] for line in listing.splitlines() if line.strip()]

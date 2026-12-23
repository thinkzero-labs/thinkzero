"""The dogfood log: which bugs are open, which a later record fixed, and who hears about it."""

from __future__ import annotations

import json
import os
import unittest

from tz.cli import bugs

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))


def claim(seq: int, agent: str, key: str | None, body: object, cites: tuple[str, ...] = (), cid: str | None = None) -> dict:
    return {"seq": seq, "t": "2026-12-22T00:00:00Z", "kind": "claim", "agent": agent,
            "body": {"id": cid or f"c{seq}", "key": key, "board": None, "cites": list(cites), "body": body}}


class TestFold(unittest.TestCase):
    def test_a_cite_fixes_a_bug_and_the_reporter_hears_once(self) -> None:
        events = [
            claim(1, "ana", "dogfood/ana-1", "tz recv printed nothing"),
            claim(2, "ana", "dogfood/ana-2", "claim warned twice"),
            claim(3, "owner", "done/owner", json.dumps({"summary": "recv shows replies"}), cites=("tz://shared/claim/c1",)),
            claim(4, "owner", "done/owner", json.dumps({"summary": "dedupe warnings"}), cites=("dogfood/ana-2",)),
        ]
        got = bugs.fold(events, "shared")
        self.assertEqual(got["dogfood/ana-1"]["fixed"]["agent"], "owner")
        self.assertEqual(got["dogfood/ana-1"]["fixed"]["text"], "recv shows replies")
        self.assertEqual(got["dogfood/ana-2"]["fixed"]["seq"], 4)  # by key works as well as by address
        self.assertEqual(bugs.fixed_lines(events, "shared", "ana", 0), ["fixed your dogfood/ana-1 by owner: recv shows replies", "fixed your dogfood/ana-2 by owner: dedupe warnings"])
        self.assertEqual(bugs.fixed_lines(events, "shared", "ana", 3), ["fixed your dogfood/ana-2 by owner: dedupe warnings"])  # the brief's cursor: once each
        self.assertEqual(bugs.fixed_lines(events, "shared", "owner", 0), [])

    def test_reported_again_opens_it_and_withdrawn_closes_it(self) -> None:
        events = [
            claim(1, "ana", "dogfood/ana-1", "slow claim"),
            claim(2, "owner", "done/owner", "faster", cites=("tz://shared/claim/c1",)),
            claim(3, "ana", "dogfood/ana-1", "still slow on Linux"),
            claim(4, "ana", "dogfood/ana-2", "typo"),
            claim(5, "ana", "dogfood/ana-2", None),
            claim(6, "owner", "done/owner", "fixed typo", cites=("dogfood/ana-2",)),
        ]
        got = bugs.fold(events, "shared")
        self.assertIsNone(got["dogfood/ana-1"]["fixed"])
        self.assertEqual(got["dogfood/ana-1"]["text"], "still slow on Linux")
        self.assertEqual(got["dogfood/ana-2"]["withdrawn"], 5)
        self.assertIsNone(got["dogfood/ana-2"]["fixed"])  # a closed bug is not fixed by a later cite

    def test_a_bug_citing_another_does_not_fix_it(self) -> None:
        events = [claim(1, "ana", "dogfood/ana-1", "a"), claim(2, "bob", "dogfood/bob-1", "same as ana's", cites=("dogfood/ana-1",))]
        self.assertIsNone(bugs.fold(events, "shared")["dogfood/ana-1"]["fixed"])

    def test_other_boards_and_kinds_are_not_bugs(self) -> None:
        events = [{"seq": 1, "kind": "msg", "agent": "a", "body": {}}, {**claim(2, "a", "dogfood/a-1", "x"), "body": {**claim(2, "a", "dogfood/a-1", "x")["body"], "board": "ops"}}]
        self.assertEqual(bugs.fold(events, "shared"), {})



class TestBugsCli(unittest.TestCase):
    """`tz bug`, `tz bugs`, a fix that cites one, and the reporter's brief, against a real daemon."""

    def setUp(self) -> None:
        import shutil
        import tempfile

        from tz.daemon.lifecycle import daemon_stop

        self.home = os.path.realpath(tempfile.mkdtemp(prefix="tzb-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.home, True)
        program = os.path.join(self.home, "bugs.py")
        with open(program, "w", encoding="utf-8") as fh:
            fh.write('NAME = "bugsfleet"\nTASKS = []\n')
        self.assertEqual(self.tz("ana", "up", program, "--daemon", "--home", self.home, fleet=False).returncode, 0)
        self.addCleanup(daemon_stop, "bugsfleet", home=self.home)

    def tz(self, agent: str, *args: str, fleet: bool = True):
        import subprocess
        import sys

        env = {k: v for k, v in os.environ.items() if not k.startswith("TZ_")}
        env.update(PYTHONPATH=SRC, TZ_AGENT=agent, TZ_SEAT_FILE=os.path.join(self.home, f"seat-{agent}.json"), TZ_TELEMETRY="0")
        extra = ["-f", "bugsfleet", "--home", self.home] if fleet else []
        return subprocess.run([sys.executable, "-m", "tz", *args, *extra], cwd=self.home, env=env, capture_output=True, text=True, timeout=60)

    def test_report_fix_and_hear(self) -> None:
        self.tz("ana", "brief")
        first = self.tz("ana", "bug", "tz recv printed nothing")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertTrue(first.stdout.startswith("ok bug dogfood/ana-1 tz://bugsfleet/claim/"), first.stdout)
        second = self.tz("ana", "bug", "claim", "warned", "twice")
        self.assertIn("dogfood/ana-2", second.stdout)
        board = self.tz("owner", "bugs")
        self.assertEqual(board.returncode, 0, board.stderr)
        self.assertEqual([ln.split()[1] for ln in board.stdout.splitlines()[:2]], ["dogfood/ana-2", "dogfood/ana-1"])
        self.assertIn("2 open, 0 fixed", board.stdout)
        self.assertEqual(self.tz("owner", "claim", "src/recv.py", "fix").returncode, 0)
        fix = self.tz("owner", "done", "recv shows replies", "--cites", "dogfood/ana-1")
        self.assertEqual(fix.returncode, 0, fix.stdout + fix.stderr)
        self.assertNotIn("dogfood/ana-1", self.tz("owner", "bugs").stdout)
        self.assertIn("fixed  dogfood/ana-1", self.tz("owner", "bugs", "--all").stdout)
        brief = self.tz("ana", "brief").stdout
        self.assertIn("fixed your dogfood/ana-1 by owner: recv shows replies", brief)
        self.assertNotIn("fixed your", self.tz("ana", "brief").stdout)  # once
        again = self.tz("ana", "bug", "--again", "dogfood/ana-1", "still empty on Linux")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("still empty on Linux", self.tz("owner", "bugs").stdout)
        self.assertEqual(self.tz("ana", "bug", "--again", "dogfood/ana-9", "x").returncode, 2)
        self.assertEqual(self.tz("ana", "bug", " ").returncode, 2)
        listed = json.loads(self.tz("owner", "bugs", "--json").stdout)
        self.assertEqual(listed["open"], 2)


if __name__ == "__main__":
    unittest.main()

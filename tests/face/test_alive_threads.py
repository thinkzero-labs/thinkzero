"""tz alive says whether a seat is still working before anyone takes over its work. tz thread registers a thread tz cannot see."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from tz.cli.agents import ALIVE_S, alive, role_holders, seat_rows
from tz.cli.threads import threads_from
from tz.ui.top import Snap

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "src")


def _note(agent: str, key: str, body: str | None, t: str = "2026-12-21T03:00:00Z") -> dict:
    return {"kind": "claim", "agent": agent, "t": t, "body": {"key": key, "board": None, "body": body}}


class Pure(unittest.TestCase):
    def test_a_seat_that_acted_recently_or_holds_a_claim_is_working(self) -> None:
        row = {"seat": "ada", "joined": True, "acted_s": 30, "holds": 0, "closed": None}
        self.assertEqual(alive(row, "ada")[0], True)
        self.assertIn("Do not take over: tz ask ada", alive(row, "ada")[1])
        self.assertTrue(alive({**row, "acted_s": ALIVE_S * 4, "holds": 2}, "ada")[0])  # quiet, but a live claim says it is mid-edit
        quiet = alive({**row, "acted_s": ALIVE_S + 60}, "ada")
        self.assertEqual(quiet[0], False)
        self.assertIn("Safe to take over", quiet[1])

    def test_a_closed_or_unknown_seat_is_not_working(self) -> None:
        self.assertFalse(alive({"seat": "ada", "joined": True, "acted_s": 5, "holds": 0, "closed": "left: done"}, "ada")[0])
        self.assertFalse(alive(None, "nobody")[0])

    def test_a_registered_thread_may_be_working(self) -> None:
        ok, line = alive({"seat": "homepage", "thread": True, "harness": "cloud", "parent": "meloj"}, "homepage")
        self.assertTrue(ok)
        self.assertIn("ask meloj", line)

    def test_role_holders_reads_the_latest_role_note(self) -> None:
        evs = [_note("x", "role/evals", "claude-3"), _note("y", "role/evals", "claude-3, gepun  pair")]
        self.assertEqual(role_holders(evs, "evals"), ["claude-3", "gepun", "pair"])
        self.assertEqual(role_holders(evs, "eng"), [])

    def test_threads_from_keeps_the_latest_and_drops_a_removed_one(self) -> None:
        evs = [_note("meloj", "thread/homepage", "title: Homepage\nbranch: home"), _note("meloj", "thread/kit", "title: Setup kit"),
               _note("ada", "thread/homepage", "title: Homepage v2\ntouches: site/"), _note("meloj", "thread/kit", None)]
        got = threads_from(evs)
        self.assertEqual(sorted(got), ["homepage"])
        self.assertEqual(got["homepage"]["card"], {"title": "Homepage v2", "touches": "site/"})
        self.assertEqual(got["homepage"]["by"], "ada")

    def test_a_registered_thread_is_a_seat_row_on_harness_cloud(self) -> None:
        rows = seat_rows(Snap(fleet="f", now=0.0), [], 0.0, {}, {"homepage": {"card": {"title": "Homepage", "where": "cloud"}, "by": "meloj", "t": "1970-01-01T00:00:00Z"}})
        self.assertEqual([(r["seat"], r["harness"], r["thread"], r["parent"]) for r in rows], [("homepage", "cloud", True, "meloj")])


class Cli(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="tz-al-", dir="/tmp")
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        subprocess.run(["git", "init", "-q", self.repo], check=True)

    def tz(self, agent: str, *args: str) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("TZ_")} | {"HOME": self.tmp, "TZ_HOME": os.path.join(self.tmp, "home"), "TZ_AGENT": agent,
                                                                                  "PYTHONPATH": SRC, "TZ_TELEMETRY": "0", "TZ_NO_AUTOSTART": ""}
        return subprocess.run([sys.executable, "-m", "tz", *args, "--fleet", "al"], cwd=self.repo, env=env, capture_output=True, text=True, encoding="utf-8", timeout=60)

    def tearDown(self) -> None:
        subprocess.run([sys.executable, "-m", "tz", "stop", "--fleet", "al"], cwd=self.repo, capture_output=True, timeout=60,
                       env={**os.environ, "HOME": self.tmp, "TZ_HOME": os.path.join(self.tmp, "home"), "PYTHONPATH": SRC})
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_alive_and_thread_end_to_end(self) -> None:
        self.assertEqual(self.tz("ada", "claim", "a.py", "edit").returncode, 0)
        got = self.tz("bob", "alive", "ada", "nobody")
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertIn("ada: working", got.stdout)
        self.assertIn("nobody: not in this fleet", got.stdout)
        self.assertEqual(self.tz("bob", "alive", "nobody").returncode, 1)
        added = self.tz("bob", "thread", "add", "homepage", 'title=Rewrite the homepage', "touches=site/")
        self.assertEqual(added.returncode, 0, added.stdout + added.stderr)
        rows = json.loads(self.tz("bob", "agents", "--json", "--all").stdout)["agents"]
        home = next(r for r in rows if r["seat"] == "homepage")
        self.assertEqual((home["harness"], home["state"], home["parent"]), ("cloud", "unseen", "bob"))
        self.assertEqual(self.tz("bob", "thread", "done", "homepage").returncode, 0)
        self.assertEqual(self.tz("bob", "thread").returncode, 1)


if __name__ == "__main__":
    unittest.main()

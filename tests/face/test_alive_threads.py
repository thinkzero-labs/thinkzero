"""tz alive says whether a seat may still be running before anyone takes over its work. tz thread registers a thread tz cannot see."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from tz.cli.agents import alive, mark_gone, seat_rows
from tz.cli.threads import threads_from
from tz.ui.seat_state import SeatState
from tz.ui.top import Snap

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "src")


def _note(agent: str, key: str, body: str | None, t: str = "2026-12-21T03:00:00Z") -> dict:
    return {"kind": "claim", "agent": agent, "t": t, "body": {"key": key, "board": None, "body": body}}


class Pure(unittest.TestCase):
    def test_only_a_closed_seat_is_free_to_take_over(self) -> None:
        row = {"seat": "ada", "joined": True, "acted_s": 30, "holds": 0, "closed": None}
        ok, state, line = alive(row, "ada", 1000.0)
        self.assertEqual((ok, state), (True, "active"))
        self.assertIn("Do not take over: tz ask ada", line)
        ok, state, line = alive({**row, "acted_s": 3 * 3600}, "ada", 20000.0)  # quiet is unknown: it may sit in tz wait --mail
        self.assertEqual((ok, state), (True, "quiet"))
        self.assertIn("no reply yet", line)
        self.assertIn("tz ask ada first", line)
        self.assertNotIn("Safe", line)
        ok, state, line = alive({**row, "closed": "left: done"}, "ada", 1000.0)
        self.assertEqual((ok, state), (False, "closed"))
        self.assertIn("free to take", line)
        ok, state, line = alive({**row, "closed": "left: session ended"}, "ada", 1000.0, hosted=True)
        self.assertEqual((ok, state), (True, "quiet"))
        self.assertIn("tz host opens it again when mail comes. Do not take over: tz ask ada", line)

    def test_a_seat_whose_window_ended_holding_files_is_gone_however_recently_it_acted(self) -> None:
        row = {"seat": "ada", "joined": True, "acted_s": 2, "holds": 0, "closed": None}
        ok, state, line = alive(row, "ada", 1000.0, gone=1)
        self.assertEqual((ok, state), (False, "gone"))
        self.assertIn("The process that held 1 file has ended, last acted 2s ago", line)
        self.assertIn("free to take", line)
        self.assertIn("held 3 files", alive(row, "ada", 1000.0, gone=3)[2])
        self.assertEqual(alive({**row, "holds": 1}, "ada", 1000.0, gone=1)[:2], (True, "active"))  # another window of it holds a file now
        self.assertEqual(alive({**row, "closed": "left: done"}, "ada", 1000.0, gone=1)[:2], (False, "closed"))
        self.assertEqual(alive({"seat": "homepage", "thread": True}, "homepage", 0.0, gone=1)[:2], (True, "thread"))

    def test_agents_marks_a_gone_seat_and_the_seat_that_waits_on_it(self) -> None:
        def rows() -> list[dict]:
            return [{"seat": "ada", "holds": 0, "owes": 2, "closed": None, "state": "running", "state_reason": "wrote 5s ago"},
                    {"seat": "bo", "holds": 0, "owes": 0, "closed": None, "state": "blocked", "state_reason": "waits on ada for 5s: which branch?"},
                    {"seat": "cy", "holds": 1, "owes": 0, "closed": None, "state": "running", "state_reason": "holds 1 live claim: a.py, wrote 5s ago"},
                    {"seat": "di", "holds": 0, "owes": 0, "closed": "left: done", "state": "finished", "state_reason": "closed (left: done)"}]
        states = {"ada": SeatState("running", "wrote 5s ago"), "bo": SeatState("blocked", "waits on ada for 5s: which branch?", "ada", 995.0, "which branch?")}
        got = rows()
        mark_gone(got, {"ada": 3, "cy": 1, "di": 1}, states)
        self.assertEqual((got[0]["state"], got[0]["gone"]), ("gone", 3))
        self.assertEqual(got[0]["state_reason"], "its window's process has ended, holding 3 files. Nobody runs that work. It owes 2 answers that will not come unless it comes back")
        self.assertEqual(got[1]["state_reason"], "waits on ada for 5s: which branch? (ada is gone: its window's process has ended)")
        self.assertEqual(got[2:], rows()[2:])  # another window of it holds a file, or it was closed: left as they were
        same = rows()
        mark_gone(same, {}, states)
        self.assertEqual(same, rows())

    def test_a_seat_not_in_the_fleet_is_absent(self) -> None:
        self.assertEqual(alive(None, "nobody", 0.0)[:2], (False, "absent"))
        lease = {"seat": "ci", "joined": False, "acted_s": 0, "holds": 1, "closed": None}  # wrote to the log (a lease) without a seat
        self.assertEqual(alive(lease, "ci", 1000.0)[:2], (True, "active"))

    def test_a_registered_thread_may_be_working(self) -> None:
        ok, state, line = alive({"seat": "homepage", "thread": True, "harness": "cloud", "parent": "megan"}, "homepage", 0.0)
        self.assertEqual((ok, state), (True, "thread"))
        self.assertIn("ask megan", line)

    def test_threads_from_keeps_the_latest_and_drops_a_removed_one(self) -> None:
        evs = [_note("megan", "thread/homepage", "title: Homepage\nbranch: home"), _note("megan", "thread/kit", "title: Setup kit"),
               _note("ada", "thread/homepage", "title: Homepage v2\ntouches: site/"), _note("megan", "thread/kit", None)]
        got = threads_from(evs)
        self.assertEqual(sorted(got), ["homepage"])
        self.assertEqual(got["homepage"]["card"], {"title": "Homepage v2", "touches": "site/"})
        self.assertEqual(got["homepage"]["by"], "ada")

    def test_a_registered_thread_is_a_seat_row_on_harness_cloud(self) -> None:
        rows = seat_rows(Snap(fleet="f", now=0.0), [], 0.0, {}, {"homepage": {"card": {"title": "Homepage", "where": "cloud"}, "by": "megan", "t": "1970-01-01T00:00:00Z"}})
        self.assertEqual([(r["seat"], r["harness"], r["thread"], r["parent"]) for r in rows], [("homepage", "cloud", True, "megan")])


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
        self.assertIn("ada: active", got.stdout)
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

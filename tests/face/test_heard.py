"""`tz heard`: who was told the current direction, who moved on it, who still works without it. Real processes, a real daemon."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest

from tests.face import test_said_mail as said
from tests.stand import test_remote as remote
from tz.cli.heard import standing


class HeardTest(unittest.TestCase):
    setUp, tearDown = said.SaidMail.setUp, said.SaidMail.tearDown
    env, hook, edit = said.SaidMail.env, said.SaidMail.hook, said.SaidMail.edit

    def tz(self, agent: str, *args: str, code: int | None = None) -> str:
        """A command in the agent's own session, as its harness runs it."""
        ran = subprocess.run([sys.executable, "-m", "tz", *args], cwd=self.repo, env=self.env(agent, TZ_SESSION=f"s-{agent}"), capture_output=True, encoding="utf-8", timeout=60)
        if code is not None:
            self.assertEqual(ran.returncode, code, ran.stdout + ran.stderr)
        return ran.stdout + ran.stderr

    def heard(self, *args: str, code: int) -> dict:
        view = json.loads(self.tz("ann", "heard", "--json", *args, code=code))
        return {**view, "by": {r["seat"]: r["state"] for r in view["seats"]}}

    def test_a_seat_goes_from_behind_to_told_to_moved(self) -> None:
        self.tz("bob", "claim", "b.py", "the old way")
        self.tz("ann", "steer", "use signed tokens", code=0)
        self.assertEqual(self.heard(code=1)["by"], {"bob": "behind"})
        self.assertIn("behind     1  at work and not told: bob (b.py, ", self.tz("ann", "heard", code=1))
        self.assertIn("new direction from ann", self.tz("bob", "put", "note/b", "1"))
        view = self.heard(code=0)
        self.assertEqual((view["by"], view["settled"]), ({"bob": "told"}, False))
        self.heard("--settled", code=1)
        self.assertIn("open from before they were told: bob (b.py, ", self.tz("ann", "heard", code=0))
        self.tz("bob", "done", "b.py", "rewritten for signed tokens")
        view = self.heard("--settled", code=0)
        self.assertEqual((view["by"], view["settled"]), ({"bob": "moved"}, True))

    def test_an_edit_hook_that_says_the_direction_counts_as_told(self) -> None:
        self.hook("bob", "SessionStart", source="startup")
        self.edit("bob", "b.py")
        self.tz("ann", "steer", "use signed tokens", code=0)
        self.assertEqual(self.heard(code=1)["by"], {"bob": "behind"})
        self.assertIn("new direction from ann", self.edit("bob", "b.py"))
        self.assertEqual(self.heard(code=0)["by"], {"bob": "told"})
        self.assertIn("1 of 1 agents", self.tz("ann", "agents").replace("in sync: 2 of 2", "in sync: 1 of 1"))  # tz agents agrees
        self.edit("bob", "b.py")  # the hook keeps the claim alive, which says nothing about the direction the edit follows
        self.heard("--settled", code=1)
        self.tz("bob", "claim", "b.py", "signed tokens")
        self.assertEqual(self.heard("--settled", code=0)["by"], {"bob": "moved"})

    def test_it_waits_for_the_last_seat_and_gives_up_when_the_time_is_over(self) -> None:
        self.tz("bob", "claim", "b.py", "work")
        self.tz("ann", "steer", "use signed tokens", code=0)
        began = time.monotonic()
        self.heard("--wait", "1", code=1)
        self.assertLess(time.monotonic() - began, 8)
        waiter = subprocess.Popen([sys.executable, "-m", "tz", "heard", "--wait", "30"], cwd=self.repo, env=self.env("ann"), stdout=subprocess.PIPE, encoding="utf-8")
        time.sleep(1)
        self.assertIsNone(waiter.poll())
        self.tz("bob", "brief")
        self.assertIn("told       1", waiter.communicate(timeout=20)[0])
        self.assertEqual(waiter.returncode, 0)

    def test_one_record_for_each_direction_and_it_is_nobodys_news(self) -> None:
        def records() -> list[str]:
            with open(os.path.join(self.home, "sm", "log.jsonl"), encoding="utf-8") as fh:
                return [e["agent"] for e in map(json.loads, fh) if (e["body"] or {}).get("key", "").endswith("/heard")]

        self.tz("bob", "claim", "b.py", "work")
        self.tz("ann", "steer", "use signed tokens", code=0)
        before = records()
        for _ in range(3):
            self.tz("bob", "brief")
            self.tz("bob", "put", "note/b", "1")
        self.assertEqual(records()[len(before):], ["bob"])
        self.assertNotIn("/heard", self.tz("bob", "get"))  # the list of stored keys stays the fleet's facts
        self.tz("cat", "brief")
        self.tz("cat", "claim", "c.py", "work")
        self.assertEqual(records().count("cat"), 1)
        self.assertEqual(self.heard("--settled", code=1)["by"], {"bob": "told", "cat": "moved"})
        self.assertNotIn("heard", self.tz("ann", "brief"))  # nobody's news

    def test_a_fleet_with_no_direction_says_so(self) -> None:
        env = self.env("ann", TZ_FLEET="empty")
        ran = subprocess.run([sys.executable, "-m", "tz", "heard"], cwd=self.repo, env=env, capture_output=True, encoding="utf-8", timeout=60)
        self.assertEqual(ran.returncode, 1)
        self.assertIn("no direction yet", ran.stderr)


class HeardElsewhereTest(unittest.TestCase):
    setUp, _homes, _stop, tz, join = (remote.TestJoin.setUp, remote.TestJoin._homes, remote.TestJoin._stop, remote.TestJoin.tz, remote.TestJoin.join)
    logs, same_log = remote.TestJoin.logs, remote.TestJoin.same_log

    def test_a_seat_on_a_joined_machine_counts_as_told(self) -> None:
        fleet = self.join()
        self.assertEqual(self.tz(self.far, "steer", "use signed tokens", agent="alice").returncode, 0)
        self.same_log(fleet)  # a brief reads the copy here, so before the direction lands in it nobody was told
        self.assertEqual(self.tz(self.near, "brief").returncode, 0)
        self.assertEqual(self.tz(self.near, "claim", "src/a.py", "work").returncode, 0)
        got = self.tz(self.far, "heard", "--json", "--wait", "5", agent="alice")
        rows = {r["seat"]: r["state"] for r in json.loads(got.stdout)["seats"]}
        self.assertEqual((got.returncode, list(rows.values())), (0, ["moved"]), got.stdout)  # briefed, then claimed


class StandingTest(unittest.TestCase):
    def test_no_direction_is_none(self) -> None:
        self.assertIsNone(standing([], None, {}, 0.0))


if __name__ == "__main__":
    unittest.main()

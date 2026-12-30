"""Work finished under a direction that changed since: `tz heard --finished`, `tz find --about`, `tz steer`. Real processes, a real daemon."""
from __future__ import annotations

import json
import subprocess
import sys
import unittest

from tests.face import test_said_mail as said
from tz.cli.finished import finished


class FinishedTest(unittest.TestCase):
    setUp, tearDown = said.SaidMail.setUp, said.SaidMail.tearDown
    env, hook, edit = said.SaidMail.env, said.SaidMail.hook, said.SaidMail.edit

    def tz(self, agent: str, *args: str, code: int | None = None) -> str:
        ran = subprocess.run([sys.executable, "-m", "tz", *args], cwd=self.repo, env=self.env(agent, TZ_SESSION=f"s-{agent}"), capture_output=True, encoding="utf-8", timeout=60)
        if code is not None:
            self.assertEqual(ran.returncode, code, ran.stdout + ran.stderr)
        return ran.stdout + ran.stderr

    def left(self, code: int) -> list[tuple[str, str, str]]:
        view = json.loads(self.tz("ann", "heard", "--finished", "--json", code=code))
        return [(f["path"], f["seat"], f["under"]["text"]) for f in view["finished"]]

    def test_a_file_stays_listed_until_it_is_finished_again(self) -> None:
        self.tz("bob", "claim", "b.py", "cookies")
        self.tz("bob", "done", "b.py", "by path")
        self.tz("bob", "claim", "c.py", "cookies")
        self.tz("bob", "done", "all of it")
        self.assertEqual(self.left(0), [])
        self.assertNotIn("stale:", self.tz("ann", "find", "--about", "b.py"))
        self.assertIn("next: tz heard --finished, if this changes what was said before: 2 files were finished under it", self.tz("ann", "steer", "use signed tokens", code=0))
        self.assertEqual(self.left(1), [("b.py", "bob", "keep the cookie name"), ("c.py", "bob", "keep the cookie name")])
        self.assertIn('stale: b.py (bob) finished under an earlier direction, seq=', self.tz("ann", "find", "--about", "b.py", code=0))
        self.tz("ann", "heard", "--settled", code=0)  # as before: it asks about work that is still open
        self.assertIn("so check: b.py (bob), c.py (bob)", self.tz("ann", "heard", "--finished", code=1))
        self.tz("cat", "brief")
        self.tz("cat", "claim", "b.py", "signed tokens")
        self.assertEqual(len(self.left(1)), 2)  # taken again is not finished again
        self.tz("cat", "done", "signed")
        self.assertEqual(self.left(1), [("c.py", "bob", "keep the cookie name")])
        self.tz("ann", "steer", "keep the  cookie name", code=0)
        self.assertEqual(self.left(1), [("b.py", "cat", "use signed tokens")])  # the first answer again: now the other one is out of date

    def test_a_later_done_that_only_sees_the_file_in_git_status_is_no_redo(self) -> None:
        self.tz("bob", "claim", "b.py", "work")
        self.tz("bob", "done", "b.py")  # no summary: the log holds the release alone
        self.tz("ann", "steer", "use signed tokens", code=0)
        self.tz("bob", "claim", "c.py", "work")
        self.assertIn("ok done", self.tz("bob", "done", "c is done"))
        self.assertEqual(self.left(1), [("b.py", "bob", "keep the cookie name")])

    def test_a_direction_the_hook_says_around_done_comes_too_late(self) -> None:
        for command, want in (('tz done "b.py"', 1), ("ls", 0)):
            self.tz("bob", "claim", "b.py", "work")
            self.tz("ann", "steer", f"before {command}", code=0)
            self.assertIn("new direction from ann", self.hook("bob", "PreToolUse", "--claim", tool_name="Bash", tool_input={"command": command}))
            self.tz("bob", "done", *(["b.py"] if want else ["all of it"]))
            self.assertEqual(len(self.left(want)), want)


    def offered(self) -> list[str]:
        return [json.loads(row)["head"].split(":")[0] for row in self.tz("ann", "tasks", "--status", "ready", "--jsonl").splitlines() if row.startswith("{")]

    def finish(self, seat: str, path: str, *used: str) -> None:
        self.tz(seat, "claim", path, "work")
        self.assertIn("ok ", self.tz(seat, "done", path, *used, code=0))

    def test_work_that_said_what_it_used_is_listed_only_when_that_changes(self) -> None:
        self.assertIn('tz done --used "<its words>", or --used none', self.tz("bob", "brief"))
        self.tz("ann", "steer", "Dates as DD/MM. Weights in kg", code=0)
        self.finish("bob", "a.py", "--used", "dates as DD/MM")
        self.finish("bob", "b.py", "--used", "Weights in kg")
        self.finish("bob", "c.py", "--used", "none")
        self.tz("bob", "claim", "b.py", "work")
        refused = self.tz("bob", "done", "b.py", "--used", "prices in USD", code=2)
        self.assertIn('no direction says "prices in USD". The direction is: "Dates as DD/MM. Weights in kg". Nothing was released', refused)
        self.tz("bob", "done", "b.py", "--used", "Weights in kg", code=0)
        self.assertEqual(self.left(0), [])
        self.tz("ann", "steer", "Dates as YYYY-MM-DD. Weights in kg", code=0)
        self.assertEqual([f[0] for f in self.left(1)], ["a.py"])
        self.assertEqual(self.offered(), [])  # nothing is offered unless asked
        self.tz("ann", "steer", "Dates as DD/MM. Never give weights in kg", code=0)  # holds the old words and says the opposite
        self.assertEqual([f[0] for f in self.left(1)], ["b.py"])

    def test_redo_offers_each_file_once_for_a_direction(self) -> None:
        self.finish("bob", "a.py", "--used", "cookie name")
        self.finish("bob", "b.py", "--used", "none")
        self.tz("cat", "brief")
        self.tz("cat", "claim", "c.py", "work")
        self.assertIn("redo: offered 1 task: a.py. Free agents get them with tz take", self.tz("ann", "steer", "use signed tokens", "--redo", code=0))
        self.assertEqual(self.offered(), ["a.py"])
        self.assertIn("so c.py is offered as a task", self.tz("cat", "done", "finished on the old plan", code=0))
        self.assertEqual(sorted(self.offered()), ["a.py", "c.py"])
        self.assertIn('is now "use signed tokens". bob finished it under "keep the cookie name"', self.tz("dan", "take", code=0))
        self.finish("dan", "a.py", "--used", "cookie name")  # its redo used the old answer too: no second task
        self.assertIn("a.py", [f[0] for f in self.left(1)])
        self.tz("ann", "steer", "--answer", "handoff/x", "--redo", "yes", code=2)
        self.assertIn("redo: no finished work used what changed", self.tz("ann", "steer", "keep the cookie name", "--redo", code=0))


class PureTest(unittest.TestCase):
    def test_no_direction_or_an_odd_record_lists_nothing(self) -> None:
        self.assertEqual(finished([]), [])
        odd = [{"seq": 1, "kind": "claim", "agent": "b", "body": {"key": "seat/b/heard", "body": bad}} for bad in ("", "[]", "{}", '{"direction":1,"at":"x"}', None)]
        self.assertEqual(finished(odd), [])


if __name__ == "__main__":
    unittest.main()

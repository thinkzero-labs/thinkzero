"""Task verbs print one line, a sibling editor is named, a hand to a stranger says why."""
from __future__ import annotations

import json
import re
import os
import subprocess
import sys
import tempfile
import unittest

from tz.core import Fleet
from tz.daemon.autostart import resolve_repo_fleet

from . import test_world_cli as base  # a class imported by name would run its tests twice


class HandRefusal(unittest.TestCase):
    def test_a_hand_to_a_seat_that_never_joined_says_so(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        f = Fleet("tt", home=tmp.name)
        self.addCleanup(f.close)
        a, sam = f.join("a"), f.join("sam")
        t = sam.call("spawn", {"objective": "x"})["ok"]
        a.call("take")
        seq = f.state.tasks.tasks[t.rsplit("/", 1)[1]]["updated_seq"]
        self.assertIn("ghost has not joined", a.call("handoff", {"task": t, "agent": "ghost", "if_seq": seq})["refused"])
        self.assertIn("already with a", a.call("handoff", {"task": t, "agent": "a", "if_seq": seq})["refused"])


class QuietTaskVerbs(base.WorldTest):
    def setUp(self) -> None:
        super().setUp()
        self.repo, self.home = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "home")
        base.TestRepoFleet._commit_repo(self, self.repo)  # type: ignore[arg-type]
        os.makedirs(self.home)

    def tz(self, agent: str, *args: str, holder: str | None = None) -> subprocess.CompletedProcess[str]:
        env = {**self._env(self.home, agent), "TZ_HOME": self.home}
        env.pop("TZ_HOLDER", None)
        if holder:
            env["TZ_HOLDER"] = holder
        return subprocess.run([sys.executable, "-m", "tz", *args], cwd=self.repo, env=env, capture_output=True, text=True, encoding="utf-8", timeout=20)

    def test_take_note_finish_print_one_line_and_refusals_say_why(self) -> None:
        empty = self.tz("bob", "take")
        self._track(resolve_repo_fleet(self.repo)[0], self.home)
        self.assertEqual((empty.returncode, empty.stdout.count("\n")), (0, 1), empty.stdout)
        self.assertIn("nothing to take", empty.stdout)
        self.assertEqual(self.tz("lead", "offer", "fix the parser\nkeep the old flags").returncode, 0)
        took = self.tz("bob", "take")
        self.assertEqual(took.returncode, 0, took.stderr)
        self.assertNotIn("{", took.stdout)
        self.assertTrue(took.stdout.startswith("ok take tz://"), took.stdout)
        self.assertIn("fix the parser\nkeep the old flags", took.stdout)  # the objective in full: it is the work
        noted = self.tz("bob", "note", "half done")
        self.assertEqual((noted.returncode, noted.stdout.count("\n")), (0, 1), noted.stdout)
        self.assertTrue(noted.stdout.startswith("ok note tz://"), noted.stdout)
        done = self.tz("bob", "finish", "parser fixed")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertRegex(done.stdout, r"^ok finish tz://\S+ completed\n$")
        again = self.tz("bob", "finish", "again")
        self.assertEqual((again.returncode, again.stdout), (1, ""))
        self.assertRegex(again.stderr, r"^tz finish: .* is completed\. Try: tz tasks\n$")
        raw = self.tz("bob", "take", "--jsonl")
        self.assertEqual(json.loads(raw.stdout), None)  # --jsonl keeps the reply for scripts

    def test_a_plain_take_after_a_seat_leaves_pins_the_inputs_again(self) -> None:
        self.assertEqual(self.tz("lead", "put", "request/pricing", "v1").returncode, 0)
        self._track(resolve_repo_fleet(self.repo)[0], self.home)
        self.assertEqual(self.tz("lead", "offer", "quote the price").returncode, 0)
        self.assertIn("pins: request/pricing=", self.tz("bob", "take", "--input", "request/pricing").stdout)
        self.assertEqual(self.tz("bob", "leave").returncode, 0)
        took = self.tz("carol", "take").stdout  # no --input: the inputs come with the task
        rev, attempt = re.search(r"pins: request/pricing=(\d+)", took)[1], re.search(r"attempt (\d+)", took)[1]  # type: ignore[index]
        miss = self.tz("carol", "finish", "x", "--attempt", attempt)
        self.assertEqual(miss.returncode, 1)
        self.assertIn("input_missing", miss.stderr)
        self.assertEqual(self.tz("lead", "put", "request/pricing", "v2").returncode, 0)
        stale = self.tz("carol", "finish", "x", "--attempt", attempt, "--input", f"request/pricing={rev}")
        self.assertIn("input_changed", stale.stderr)
        self.assertEqual(self.tz("carol", "note", "checked v2", "--attempt", attempt, "--input", "request/pricing").returncode, 0)
        new = json.loads(self.tz("lead", "get", "request/pricing", "--jsonl").stdout.splitlines()[-1])["seq"]
        done = self.tz("carol", "finish", "v2 price", "--attempt", attempt, "--input", f"request/pricing={new}")
        self.assertRegex(done.stdout, r"^ok finish tz://\S+ completed\n$")

    def test_done_on_a_pinned_task_frees_the_files_and_says_how_to_finish(self) -> None:
        self.assertEqual(self.tz("lead", "put", "request/pricing", "v1").returncode, 0)
        self._track(resolve_repo_fleet(self.repo)[0], self.home)
        self.assertEqual(self.tz("lead", "offer", "quote the price").returncode, 0)
        attempt = re.search(r"attempt (\d+)", self.tz("bob", "take", "--input", "request/pricing").stdout)[1]  # type: ignore[index]
        self.assertEqual(self.tz("bob", "claim", "a.txt", "price table").returncode, 0)
        done = self.tz("bob", "done", "priced")
        self.assertEqual(done.returncode, 2, done.stdout)
        self.assertRegex(done.stderr, r"released 1 file, but tz://\S+ is pinned to inputs, so done cannot finish it\. "
                                      r'Try: tz finish "priced" --attempt N, with the attempt tz take printed\n$')
        self.assertEqual(self.tz("carol", "claim", "a.txt", "next").returncode, 0)  # the file is free
        rev = json.loads(self.tz("lead", "get", "request/pricing", "--jsonl").stdout.splitlines()[-1])["seq"]
        fin = self.tz("bob", "finish", "priced", "--attempt", attempt, "--input", f"request/pricing={rev}")
        self.assertRegex(fin.stdout, r"^ok finish tz://\S+ completed\n$")  # the task stayed bob's

    def test_a_claim_that_meets_your_own_sibling_editor_names_it(self) -> None:
        self.assertEqual(self.tz("lead", "claim", "a.txt", "one", holder="cliw/1").returncode, 0)
        self._track(resolve_repo_fleet(self.repo)[0], self.home)
        hit = self.tz("lead", "claim", "a.txt", "two", holder="cliw/2")
        said = hit.stdout + hit.stderr
        self.assertIn("TZ_HOLDER=cliw/1", said)
        self.assertNotIn("tz ask lead", said)  # asking yourself answers nothing

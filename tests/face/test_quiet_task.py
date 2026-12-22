"""Task verbs print one line, a sibling editor is named, a hand to a stranger says why."""
from __future__ import annotations

import argparse
import json
import re
import os
import shlex
import subprocess
import sys
import tempfile
import unittest

from tz.__main__ import _pin_hint, _task_cmd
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

    def _paste(self, agent: str, said: str) -> subprocess.CompletedProcess[str]:
        """Run printed commands as an agent would, one after the other."""
        done = None
        for cmd in said.strip().split(" && "):
            words = shlex.split(cmd)
            self.assertEqual(words[0], "tz", said)
            done = self.tz(agent, *words[1:])
        assert done is not None
        return done

    def test_a_pinned_task_prints_the_finish_that_works(self) -> None:
        self.assertEqual(self.tz("lead", "put", "request/pricing", "v1").returncode, 0)
        self._track(resolve_repo_fleet(self.repo)[0], self.home)
        self.assertEqual(self.tz("lead", "offer", "quote the price").returncode, 0)
        took = self.tz("bob", "take", "--input", "request/pricing").stdout
        finish = re.search(r"^finish: (tz finish result --attempt \d+ --input request/pricing=\d+)$", took, re.M)
        assert finish is not None, took
        bare = self.tz("bob", "finish", "the price")
        self.assertEqual(bare.returncode, 1)
        self.assertIn("Try: tz finish 'the price' --attempt N --input KEY=REV, with the numbers tz take printed", bare.stderr)
        self.assertNotRegex(bare.stderr, r"--attempt \d")  # a replaced worker reads this too
        miss = self.tz("bob", "finish", "x", *finish[1].split()[3:5])
        self.assertIn(f"Try: tz finish x {' '.join(finish[1].split()[3:5])} --input request/pricing=REV, with", miss.stderr)
        self.assertRegex(self._paste("bob", finish[1]).stdout, r"^ok finish tz://\S+ completed\n$")
        self.assertEqual(self.tz("lead", "offer", "guarded", "--protect").returncode, 0)
        self.assertRegex(self.tz("bob", "take").stdout, r"(?m)^finish: tz finish result --attempt \d+$")
        self.assertIn("Try: tz finish x --attempt N, with the numbers tz take printed", self.tz("bob", "finish", "x").stderr)

    def test_a_printed_command_keeps_a_bare_input_and_the_commit(self) -> None:
        self.assertEqual(_task_cmd("take", None, None, {"contract/plan": None}), "tz take --input contract/plan")
        args = argparse.Namespace(result="x", input=["contract/plan=3"], task=None, attempt=7, sha="abc123")
        for reason in ("t1 is pinned to inputs. Pass the attempt", "input_changed: contract/plan pinned at 3, now 9."):
            self.assertIn("--sha abc123", _pin_hint("finish", reason, args))
        self.assertNotIn("--sha", _pin_hint("finish", reason, args).split(" && ")[0])  # the note names no commit

    def test_a_changed_input_prints_the_commands_that_get_past_it(self) -> None:
        for key in ("contract/plan", "contract/api"):
            self.assertEqual(self.tz("lead", "put", key, "v1").returncode, 0)
        self._track(resolve_repo_fleet(self.repo)[0], self.home)
        self.assertEqual(self.tz("lead", "offer", "build the plan").returncode, 0)
        took = self.tz("bob", "take", "--input", "contract/plan", "--input", "contract/api").stdout
        finish = re.search(r"^finish: (.+)$", took, re.M)[1].replace("result", "'built it'")  # type: ignore[index]
        self.assertEqual(self.tz("lead", "put", "contract/plan", "v2").returncode, 0)
        stale = self._paste("bob", finish)
        self.assertEqual(stale.returncode, 1)
        new = json.loads(self.tz("lead", "get", "contract/plan", "--jsonl").stdout.splitlines()[-1])["seq"]
        see, again = stale.stderr.strip().split("Try: ", 1)[1].split(", and if your result still holds: ")
        self.assertIn(f"now {new}", stale.stderr)
        self.assertIn("v2", self._paste("bob", see).stdout)
        self.assertRegex(self._paste("bob", again).stdout, r"^ok finish tz://\S+ completed\n$")  # both inputs are named, not only the moved one

    def test_naming_the_new_revision_without_a_check_prints_the_same_way_out(self) -> None:
        self.assertEqual(self.tz("lead", "put", "contract/plan", "v1").returncode, 0)
        self._track(resolve_repo_fleet(self.repo)[0], self.home)
        self.assertEqual(self.tz("lead", "offer", "build the plan").returncode, 0)
        attempt = re.search(r"attempt (\d+)", self.tz("bob", "take", "--input", "contract/plan").stdout)[1]  # type: ignore[index]
        self.assertEqual(self.tz("lead", "put", "contract/plan", "v2").returncode, 0)
        new = json.loads(self.tz("lead", "get", "contract/plan", "--jsonl").stdout.splitlines()[-1])["seq"]
        hasty = self.tz("bob", "finish", "x", "--attempt", attempt, "--input", f"contract/plan={new}")
        self.assertEqual(hasty.returncode, 1)
        again = hasty.stderr.strip().split("still holds: ", 1)[1]
        self.assertEqual(self.tz("lead", "put", "contract/plan", "v3").returncode, 0)
        late = self._paste("bob", again.split(" && ")[0])  # it moved again before the note: the note says so with the next number
        self.assertRegex(late.stderr, r"Try: tz get contract/plan --full, then tz note .* --input contract/plan=\d+\n$")
        self.assertEqual(self._paste("bob", late.stderr.strip().rsplit(", then ", 1)[1]).returncode, 0)

    def test_done_on_a_pinned_task_frees_the_files_and_says_how_to_finish(self) -> None:
        self.assertEqual(self.tz("lead", "put", "request/pricing", "v1").returncode, 0)
        self._track(resolve_repo_fleet(self.repo)[0], self.home)
        self.assertEqual(self.tz("lead", "offer", "quote the price").returncode, 0)
        attempt = re.search(r"attempt (\d+)", self.tz("bob", "take", "--input", "request/pricing").stdout)[1]  # type: ignore[index]
        self.assertEqual(self.tz("bob", "claim", "a.txt", "price table").returncode, 0)
        done = self.tz("bob", "done", "priced")
        self.assertEqual(done.returncode, 2, done.stdout)
        self.assertRegex(done.stderr, r"released 1 file, but tz://\S+ is pinned to inputs, so done cannot finish it\. "
                                      r'Try: tz finish "priced" --attempt N --input KEY=REV, with the numbers tz take printed\n$')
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

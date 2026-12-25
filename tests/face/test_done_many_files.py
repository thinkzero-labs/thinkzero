"""`tz done` in a checkout with many uncommitted files, as one shared by many agents has. Real processes, a real daemon."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import unittest

from tests.face import test_said_mail as said


class DoneManyFilesTest(unittest.TestCase):
    setUp, tearDown = said.SaidMail.setUp, said.SaidMail.tearDown
    env, tz = said.SaidMail.env, said.SaidMail.tz

    def changed(self, count: int) -> None:
        for n in range(count):
            with open(os.path.join(self.repo, f"m{n:03}.py"), "w") as f:
                f.write("x = 1\n")
        subprocess.check_call(["git", "-C", self.repo, "add", "-A"])

    def record(self) -> dict:
        return json.loads(self.tz("ann", "get", "done/ann", "--json"))

    def test_a_summary_done_past_64_changed_files_frees_the_files_and_is_about_this_seats_first(self) -> None:
        self.changed(100)
        self.tz("ann", "claim", "m099.py", "work")
        self.assertIn("released=1 file", self.tz("ann", "done", "the parser takes a path"))
        self.assertIn("ok claim", self.tz("bob", "claim", "m099.py", "next"))
        row = self.record()
        self.assertEqual(len(row["about"]), 64)
        self.assertEqual(row["about"][0], "m099.py")
        self.assertEqual(len(json.loads(row["body"])["dirty"]), 103)  # the record still names every one

    def test_the_git_calls_of_a_done_do_not_grow_with_the_changed_files(self) -> None:
        bin_dir, calls = os.path.join(self.tmp, "bin"), os.path.join(self.tmp, "calls")
        os.makedirs(bin_dir)
        with open(os.path.join(bin_dir, "git"), "w") as f:
            f.write(f'#!/bin/sh\necho x >> "{calls}"\nexec "{shutil.which("git")}" "$@"\n')
        os.chmod(os.path.join(bin_dir, "git"), 0o755)

        def spent() -> int:
            self.tz("ann", "claim", "a.py", "work")
            open(calls, "w").close()
            env = self.env("ann", PATH=bin_dir + os.pathsep + os.environ["PATH"])
            subprocess.run([sys.executable, "-m", "tz", "done", "one step is done"], cwd=self.repo, env=env, check=True, capture_output=True)
            with open(calls) as f:
                return len(f.readlines())

        few = spent()
        self.changed(50)
        self.assertLess(spent(), few + 5)  # at two calls a file this was 115
        self.assertEqual(len(self.record()["pins"]), 53)  # and every file still has its pin


if __name__ == "__main__":
    unittest.main()

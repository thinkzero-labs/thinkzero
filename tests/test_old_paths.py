"""The installed post-commit hook and the old daemon names must keep working after the v2.1 package move."""
from __future__ import annotations

import os
import subprocess
import sys
import unittest

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")


class TestOldPaths(unittest.TestCase):
    def test_old_names_are_the_new_objects(self) -> None:
        import tz
        from tz.daemon import lifecycle

        self.assertEqual((lifecycle.Stand, lifecycle.StandError, lifecycle.stand_status, tz.Agent),
                         (lifecycle.Daemon, lifecycle.DaemonError, lifecycle.daemon_status, tz.Seat))

    def test_installed_git_hook_module_still_runs(self) -> None:
        # every installed .git/hooks/post-commit runs exactly this
        proc = subprocess.run([sys.executable, "-W", "error", "-P", "-m", "tz.stand.git_hook", "--help"], env={**os.environ, "PYTHONPATH": SRC}, capture_output=True, text=True, timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--install", proc.stdout)


if __name__ == "__main__":
    unittest.main()

"""2.0 import paths and the installed post-commit hook must keep working after the v2.1 package move."""
from __future__ import annotations

import importlib
import os
import subprocess
import sys
import unittest

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
MOVED = {"tz.face.auto": "tz.daemon.autostart", "tz.face.world_cli": "tz.cli.verbs", "tz.face.init_hook": "tz.hooks.install", "tz.face.relay": "tz.mcp.stdio",
         "tz.stand.up": "tz.daemon.lifecycle", "tz.stand.board": "tz.cli.status_table"}


class TestOldPaths(unittest.TestCase):
    def test_old_module_paths_are_the_new_modules(self) -> None:
        for old, new in MOVED.items():
            self.assertIs(importlib.import_module(old), importlib.import_module(new), old)

    def test_old_names_are_the_new_objects(self) -> None:
        import tz
        from tz.daemon import lifecycle, server
        from tz.face import FaceServer, query_radar
        from tz.hooks import install
        from tz.stand import Stand, StandError, fleet_dir, stand_status
        from tz.daemon.paths import fleet_dir as new_fleet_dir

        from tz.daemon import leases
        from tz.face.auto import LeaseFileError, LeaseStore  # 2.0 kept the store there

        self.assertEqual((LeaseStore, LeaseFileError), (leases.LeaseStore, leases.LeaseFileError))
        self.assertEqual((FaceServer, Stand, StandError, stand_status, query_radar, fleet_dir, tz.Agent),
                         (server.Server, lifecycle.Daemon, lifecycle.DaemonError, lifecycle.daemon_status, install.query_overlaps, new_fleet_dir, tz.Seat))

    def test_installed_git_hook_module_still_runs(self) -> None:
        # .git/hooks/post-commit files written by 2.0 run exactly this
        proc = subprocess.run([sys.executable, "-W", "error", "-P", "-m", "tz.stand.git_hook", "--help"], env={**os.environ, "PYTHONPATH": SRC}, capture_output=True, text=True, timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--install", proc.stdout)


if __name__ == "__main__":
    unittest.main()

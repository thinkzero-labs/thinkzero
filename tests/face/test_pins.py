import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from tz.core import Fleet
from tz.cli.file_versions import freshness, pin_scopes


class PinTest(unittest.TestCase):
    def test_dirty_pin_replay_and_other_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, other = Path(tmp, "a"), Path(tmp, "b")
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            path = repo / "sub" / "file"
            path.parent.mkdir()
            path.write_text("base")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=test", "-c",
                            "user.email=test@example.invalid", "commit", "-qm", "base"], check=True)
            subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "--detach", str(other)], check=True)
            path.write_text("worktree")
            claim = {"kind": "evidence", "body": "fact"}
            scopes = pin_scopes(claim, ["file", "."], str(path.parent))
            self.assertEqual(set(claim["pins"]), {"sub/file"})
            with Fleet("pins", home=tmp) as fleet:
                addr = fleet.publish(claim, about=scopes)
            with Fleet("pins", home=tmp) as fleet:
                row = fleet.read(addr)
                def status(cwd):
                    return freshness(row, str(cwd))["pin_status"]["sub/file"]
                self.assertEqual(status(repo), "current")
                self.assertEqual(status(other), "stale")
                self.assertEqual(status(tmp), "unknown")
                os.rename(path, repo / "saved")
                self.assertEqual(status(repo), "stale")
                path.write_text("worktree")
                self.assertEqual(status(repo), "current")
                self.assertNotIn("pin_status", fleet.read(addr))
                old = fleet.read(fleet.publish({"kind": "evidence", "body": "legacy"}, about=["sub/file"]))
                self.assertEqual(freshness(old, str(repo)), old)

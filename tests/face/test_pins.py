import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tz.core import Fleet
from tz.cli.file_versions import freshness, pin_scopes
from tz.daemon.process import git_text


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

    def test_a_new_file_is_pinned_before_git_add_and_outside_git(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, plain, elsewhere = (Path(os.path.realpath(tmp), n) for n in ("repo", "plain", "elsewhere"))
            for folder in (repo, plain, elsewhere):
                folder.mkdir()
            (elsewhere / "api.py").write_text("another file of that name")
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / ".gitignore").write_text("out.json")
            for folder, name in ((repo, "contract.py"), (repo, "out.json"), (plain, "api.py")):  # never added, ignored, no git
                with self.subTest(name):
                    path = folder / name
                    path.write_text("one")
                    claim = {"kind": "evidence", "body": "fact"}
                    pin = name if folder == repo else str(path)
                    about = pin_scopes(claim, [name], str(folder))
                    self.assertEqual(set(about), {name, pin})
                    with Fleet("pins", home=tmp) as fleet:  # the log takes it as written
                        row = fleet.read(fleet.publish(claim, about=about))
                    self.assertEqual(freshness(row, str(folder))["pin_status"], {pin: "current"})
                    path.write_text("two")
                    self.assertEqual(freshness(row, str(folder))["pin_status"], {pin: "stale"})
                    self.assertEqual(freshness(row, str(elsewhere))["pin_status"], {pin: "unknown" if folder == repo else "stale"})  # a full path is one file from any folder
            new = {}
            pin_scopes(new, ["contract.py"], str(repo))
            subprocess.run(["git", "-C", str(repo), "add", "contract.py"], check=True)
            self.assertEqual(freshness(new, str(repo))["pin_status"], {"contract.py": "current"})  # git add moves no pin
            (plain / "link.py").symlink_to(plain / "api.py")
            none = {}
            pin_scopes(none, ["link.py", ".", "gone.py", "gpu://lab/0", "../repo/contract.py"], str(plain))
            self.assertNotIn("pins", none)

    def test_a_file_that_was_never_in_this_worktree_is_unknown_and_one_that_was_removed_is_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, other = Path(os.path.realpath(tmp), "a"), Path(os.path.realpath(tmp), "b")

            def git(where, *args):
                subprocess.run(["git", "-C", str(where), "-c", "user.name=test", "-c", "user.email=test@example.invalid", *args], check=True, capture_output=True)

            repo.mkdir()
            git(repo, "init", "-q")
            (repo / "old.py").write_text("old")
            git(repo, "add", ".")
            git(repo, "commit", "-qm", "base")
            git(repo, "worktree", "add", "-q", "--detach", str(other))
            (repo / "new.py").write_text("new")
            row = {"kind": "evidence", "body": "fact"}
            pin_scopes(row, ["old.py", "new.py"], str(repo))
            self.assertEqual(freshness(row, str(other))["pin_status"], {"old.py": "current", "new.py": "unknown"})
            git(other, "rm", "-q", "old.py")
            git(other, "commit", "-qm", "remove it")
            self.assertEqual(freshness(row, str(other))["pin_status"], {"old.py": "stale", "new.py": "unknown"})
            for name in "abcdef":  # never committed: one look at the history for all of them, and only at its recent part
                (repo / name).write_text(name)
            many = {"kind": "evidence", "body": "fact", "t": "2026-12-28T14:43:00.354Z"}
            pin_scopes(many, list("abcdef"), str(repo))
            with mock.patch("tz.cli.file_versions.git_text", side_effect=git_text) as asked:
                self.assertEqual(freshness(many, str(other))["pin_status"], dict.fromkeys("abcdef", "unknown"))
            logs = [c.args[1] for c in asked.call_args_list if "log" in c.args[1]]
            self.assertEqual(len(logs), 1)
            self.assertIn("--since=2026-11-28T14:43:00.354000+00:00", logs[0])
            self.assertLessEqual(asked.call_count, 3)
            with mock.patch("tz.cli.file_versions.git_text", side_effect=git_text) as asked:
                pin_scopes({}, ["a", "gone.py"], str(repo))
            self.assertFalse([c for c in asked.call_args_list if "log" in c.args[1]])  # a new pin asks no history
            with mock.patch("tz.cli.file_versions.MAX_BYTES", 2):
                self.assertEqual(freshness(row, str(repo))["pin_status"], {"old.py": "unknown", "new.py": "unknown"})

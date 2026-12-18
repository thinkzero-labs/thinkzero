"""`git_common_dir` answers a plain folder from files alone. It must still agree with git everywhere."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest

from tz.daemon.process import _no_repo_above, git_common_dir


def _git(cwd: str, *args: str) -> subprocess.CompletedProcess[str]:
    """The same git and config the code under test sees, so a local `safe.bareRepository` cuts both ways."""
    return subprocess.run(["git", "-C", cwd, "-c", "user.name=t", "-c", "user.email=t@t", *args], capture_output=True, text=True)


def _asked(cwd: str) -> str | None:
    """What git itself says."""
    proc = _git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return os.path.realpath(proc.stdout.strip()) if proc.returncode == 0 and proc.stdout.strip() else None


class GitCommonDirTest(unittest.TestCase):
    def test_agrees_with_git_in_every_layout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = os.path.realpath(tmp)
            plain, stray, repo, bare = (os.path.join(tmp, n) for n in ("plain/a/b", "stray", "repo", "bare.git"))
            for path in (plain, stray, os.path.join(repo, "src")):
                os.makedirs(path)
            with open(os.path.join(stray, "HEAD"), "w", encoding="utf-8") as handle:
                handle.write("not a repo\n")
            _git(repo, "init", "-q")
            _git(repo, "commit", "-q", "--allow-empty", "-m", "one")
            tree = os.path.join(tmp, "tree")
            _git(repo, "worktree", "add", "-q", tree)
            _git(tmp, "init", "-q", "--bare", bare)
            layouts = [plain, stray, repo, os.path.join(repo, "src"), tree, bare, os.path.join(bare, "refs")]
            for cwd in layouts:
                self.assertEqual(git_common_dir(cwd), _asked(cwd), cwd)
            # The shortcut is taken only where no `.git` or `HEAD` sits above, and git finds nothing there.
            self.assertEqual([_no_repo_above(cwd) for cwd in layouts], [True, False, False, False, False, False, False])
            self.assertIsNone(_asked(plain))


if __name__ == "__main__":
    unittest.main()

"""`git_common_dir` and `git_text` answer a plain folder with no git spawn. They must still agree with git everywhere."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from tz.daemon.process import git_common_dir, git_text


def _git(cwd: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", cwd, "-c", "user.name=t", "-c", "user.email=t@t", *args], capture_output=True, text=True)


def _asked(cwd: str) -> str | None:
    """What git itself says."""
    proc = _git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return os.path.realpath(proc.stdout.strip()) if proc.returncode == 0 and proc.stdout.strip() else None


@unittest.skipUnless(os.name == "posix" and shutil.which("git"), "needs git and a shell")
class GitCommonDirTest(unittest.TestCase):
    def setUp(self) -> None:
        # No inherited GIT_DIR (a git hook sets one) and no user config: `safe.bareRepository=explicit`
        # would make git refuse the bare repo, and then nothing here would catch a dropped HEAD check.
        clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        clean.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
        patch = mock.patch.dict(os.environ, clean, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)

    def _path(self, *parts: str) -> str:
        return os.path.join(self.tmp, *parts)

    def test_agrees_with_git_in_every_layout(self) -> None:
        plain, stray, repo, bare = self._path("plain", "a", "b"), self._path("stray"), self._path("repo"), self._path("bare.git")
        for path in (plain, stray, os.path.join(repo, "src")):
            os.makedirs(path)
        with open(os.path.join(stray, "HEAD"), "w", encoding="utf-8") as handle:
            handle.write("not a repo\n")
        _git(repo, "init", "-q")
        _git(repo, "commit", "-q", "--allow-empty", "-m", "one")
        _git(repo, "worktree", "add", "-q", self._path("tree"))
        _git(self.tmp, "init", "-q", "--bare", bare)
        _git(self.tmp, "init", "-q", "--separate-git-dir", self._path("apart.git"), self._path("apart"))
        os.symlink(os.path.join(repo, "src"), self._path("link-in"))
        os.symlink(plain, self._path("link-out"))
        layouts = [plain, stray, repo, os.path.join(repo, "src"), self._path("tree"), bare, os.path.join(bare, "refs"),
                   self._path("apart"), self._path("link-in"), self._path("link-out"), self._path("missing", "x")]
        found = [git_common_dir(cwd) for cwd in layouts]
        self.assertEqual(found, [_asked(cwd) for cwd in layouts])
        self.assertEqual([bool(f) for f in found], [False, False, True, True, True, True, True, True, True, False, False])
        for args in (["status", "--porcelain"], ["rev-parse", "HEAD"], ["rev-parse", "--show-toplevel"], ["rev-parse", "--git-dir"]):  # what tz asks
            said = [(lambda proc: proc.stdout if proc.returncode == 0 else "")(_git(cwd, *args)) for cwd in layouts]
            self.assertEqual([git_text(cwd, args) for cwd in layouts], said, args)

    def test_plain_folder_does_not_run_git(self) -> None:
        """A real `git` first on PATH that leaves a mark when it runs."""
        plain, stray, shim, mark, repo = self._path("plain"), self._path("stray"), self._path("bin"), self._path("ran"), self._path("repo")
        for path in (plain, stray, shim, repo):
            os.makedirs(path)
        _git(repo, "init", "-q")
        _git(repo, "commit", "-q", "--allow-empty", "-m", "one")
        with open(os.path.join(stray, "HEAD"), "w", encoding="utf-8") as handle:
            handle.write("not a repo\n")
        with open(os.path.join(shim, "git"), "w", encoding="utf-8") as handle:
            handle.write(f'#!/bin/sh\n: > "{mark}"\nexec "{shutil.which("git")}" "$@"\n')
        os.chmod(os.path.join(shim, "git"), 0o755)
        with mock.patch.dict(os.environ, {"PATH": shim + os.pathsep + os.environ["PATH"]}):
            self.assertIsNone(git_common_dir(plain))
            self.assertEqual(git_text(plain, ["status", "--porcelain"]), "")
            self.assertEqual(git_text(plain, ["rev-parse", "HEAD"]), "")
            self.assertFalse(os.path.exists(mark), "git ran for a folder with no .git or HEAD above it")
            with mock.patch.dict(os.environ, {"GIT_DIR": os.path.join(repo, ".git")}):  # git obeys GIT_DIR from any folder, so it is asked
                self.assertEqual(len(git_text(plain, ["rev-parse", "HEAD"]).strip()), 40)
            self.assertTrue(os.path.exists(mark))
            os.unlink(mark)
            self.assertIsNone(git_common_dir(stray))
            self.assertTrue(os.path.exists(mark), "a stray HEAD must still be put to git")


if __name__ == "__main__":
    unittest.main()

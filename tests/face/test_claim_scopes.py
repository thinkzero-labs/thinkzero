"""`pkg/**` is a whole-folder claim, any other pattern is refused, `--depends-on PATH` reads the version itself, and `tz stop` names daemons elsewhere."""

from __future__ import annotations

import hashlib
import os
import subprocess
import unittest

from tz.core.types import overlap_scope, whole_folder

from . import test_world_cli as base  # a class imported by name would run its tests twice


def sha(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


class WholeFolderTest(unittest.TestCase):
    def test_every_spelling_of_a_whole_folder_is_one(self) -> None:
        for typed, want in {"pkg/**": "pkg/*", "pkg/**/": "pkg/*", "pkg/**/*": "pkg/*", "**": "*", "**/*": "*", "gpu://lab/**": "gpu://lab/*",
                            "pkg/*": "pkg/*", "pkg/**/a.py": "pkg/**/a.py", "pkg/a**": "pkg/a**", "gpu://**": "gpu://**", "/**": "/**", "a#b": "a#b"}.items():
            self.assertEqual(whole_folder(typed), want, typed)
        for path in ("pkg", "pkg/a.py", "pkg/sub/deep/b.py", "pkg/a.py#f"):
            self.assertTrue(overlap_scope("pkg/**", path) and overlap_scope(path, "pkg/**"), path)
        self.assertFalse(overlap_scope("pkg/**", "pkgs/a.py", tails=False))
        self.assertTrue(overlap_scope("gpu://lab/**", "gpu://lab/0"))


class ClaimScopesTest(base.WorldTest):
    def setUp(self) -> None:
        super().setUp()
        self.home, self.repo = os.path.join(self.tmp, "h"), os.path.join(self.tmp, "repo")
        for folder in (self.home, os.path.join(self.repo, "pkg", "sub"), os.path.join(self.repo, "api")):
            os.makedirs(folder)
        self.write("pkg/a.py", "a"), self.write("pkg/sub/b.py", "b"), self.write("api/amount.py", "dollars\n")
        for args in (("init", "-q"), ("add", "-A"), ("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "one")):
            subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True)
        self._track("cs", self.home)

    def write(self, rel: str, text: str, root: str | None = None) -> None:
        with open(os.path.join(root or self.repo, rel), "w", encoding="utf-8") as f:
            f.write(text)

    def tz(self, agent: str, *args: str, cwd: str | None = None) -> subprocess.CompletedProcess[str]:
        env = self._env(self.home, agent) | {"TZ_HOME": self.home, "TZ_FLEET": "cs"}
        return subprocess.run([base.sys.executable, "-m", "tz", *args], cwd=cwd or self.repo, env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)

    def test_a_double_star_claim_locks_everything_under_the_folder(self) -> None:
        for scope, held in (("pkg/**", "pkg/*"), ("**", "*"), ("gpu://lab/**", "gpu://lab/*")):
            got = self.tz("alice", "claim", scope, "all of it", "--mode", "exclusive")
            self.assertEqual(got.returncode, 0, got.stderr)
            self.assertIn(f"ok claim {held} exclusive", got.stdout)
            for path in ("gpu://lab/0",) if "://" in scope else ("pkg/a.py", "pkg/sub/b.py", "pkg/new.py"):
                for mode in ((), ("--mode", "exclusive")):
                    no = self.tz("bob", "claim", path, "mine", *mode)
                    self.assertEqual(no.returncode, 3, (scope, path, no.stdout))
                    self.assertIn("held by alice", no.stderr)
            self.assertEqual(self.tz("alice", "done", scope).returncode, 0)  # the spelling it was typed in lets it go
            self.assertEqual(self.tz("bob", "claim", "gpu://lab/0" if "://" in scope else "pkg/a.py", "mine").returncode, 0)
            self.tz("bob", "done", "free again")

    def test_a_pattern_that_cannot_lock_is_refused(self) -> None:
        for scope in ("pkg/*.py", "*.py", "pkg/**/a.py", "gpu://**", "gpu://lab/*-1"):
            no = self.tz("alice", "claim", scope, "x", "--mode", "exclusive")
            self.assertEqual((no.returncode, no.stdout), (2, ""), scope)
            self.assertIn("nothing was claimed", no.stderr)
        self.write("pkg/a*b.py", "odd name")
        self.assertEqual(self.tz("alice", "claim", "pkg/a*b.py", "a file really named that").returncode, 0)

    def test_depends_on_a_bare_path_reads_the_version_and_mails_the_next_one(self) -> None:
        got = self.tz("bob", "claim", "../pkg/a.py", "client", "--depends-on", "amount.py", cwd=os.path.join(self.repo, "api"))
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertIn(f"built on api/amount.py {sha(f'dollars{chr(10)}')[:19]}…", got.stdout)
        self.tz("alice", "claim", "api/amount.py", "cents")
        self.write("api/amount.py", "cents\n")
        # mid-edit in this same checkout: not stale, and the next done still reaches the claim
        self.tz("alice", "done", "api/amount.py")
        mail = self.tz("bob", "recv").stdout
        self.assertIn(f"alice changed api/amount.py, now {sha(f'cents{chr(10)}')}", mail)
        self.tz("alice", "claim", "api/amount.py", "mills")
        self.write("api/amount.py", "mills\n")
        carl = self.tz("carl", "claim", "pkg/sub/b.py", "server", "--depends-on", "api/amount.py")
        self.assertEqual((carl.returncode, "stale" in carl.stdout), (0, False), carl.stdout)
        self.tz("alice", "done", "api/amount.py")
        self.assertIn(f"now {sha(f'mills{chr(10)}')}", self.tz("carl", "recv").stdout)

    def test_a_worktree_with_the_old_copy_is_told(self) -> None:
        other = os.path.join(self.tmp, "wt")
        subprocess.run(["git", "worktree", "add", "-q", other], cwd=self.repo, check=True, capture_output=True)
        self.tz("alice", "claim", "api/amount.py", "cents")
        self.write("api/amount.py", "cents\n")
        self.tz("alice", "done", "api/amount.py")
        old = self.tz("dan", "claim", "pkg/a.py", "client", "--depends-on", "api/amount.py", cwd=other)
        self.assertEqual(old.returncode, 3)
        self.assertIn(f"stale input: api/amount.py is now {sha(f'cents{chr(10)}')} (by alice)", old.stdout)

    def test_depends_on_with_no_version_to_find_is_refused(self) -> None:
        for dep, why in (("api", "is a folder"), ("api/nope.py", "is no file here"), ("artifact://ckpt", "is no file here"), ("api/amount.py=", "wants a path"), ("", "wants a path")):
            no = self.tz("bob", "claim", "pkg/a.py", "x", "--depends-on", dep)
            self.assertEqual((no.returncode, why in no.stderr), (2, True), (dep, no.stderr))
        self.tz("alice", "claim", "artifact://ckpt", "train")
        self.tz("alice", "done", "artifact://ckpt", "--etag", "run-v2")
        self.assertIn("built on artifact://ckpt run-v2", self.tz("bob", "claim", "artifact://eval", "eval", "--depends-on", "artifact://ckpt").stdout)

    def test_stop_names_the_daemons_that_run_for_other_folders(self) -> None:
        self.tz("alice", "claim", "pkg/a.py", "x")
        self.tz("alice", "steer", "ship it")  # joins the folder to the fleet's list
        no = self._tz(self.home, "stop", "-f", "other", "--home", self.home)
        self.assertEqual(no.returncode, 1)
        self.assertIn(f"running: cs ({os.path.realpath(self.repo)}). Stop one from anywhere: tz stop -f cs", no.stderr)
        self.tz("alice", "stop")
        self.assertNotIn("running:", self.tz("alice", "stop").stderr.replace("no running", ""))


if __name__ == "__main__":
    unittest.main()

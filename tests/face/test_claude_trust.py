"""`tz doctor` says a quiet Claude Code session may be waiting on the trust question, and tz never opens Claude Code's config."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tz.cli.claude_trust import claude_joined, trust_folder
from tz.daemon.paths import fleet_log_path


class ClaudeTrust(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="tzt-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "h")
        self.repo = os.path.join(self.tmp, "repo")
        subprocess.run(["git", "init", "-q", self.repo], check=True)

    def _log(self, *lines: str) -> None:
        path = fleet_log_path("chk", self.home)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write("".join(line + "\n" for line in lines))

    def test_only_a_claude_seat_counts_as_joined(self) -> None:
        def join(harness: str) -> str:
            return json.dumps({"kind": "seat.join", "agent": "a", "body": {"harness": harness}})

        self.assertFalse(claude_joined("chk", self.home))  # no log yet
        self._log(join("codex"), json.dumps({"kind": "msg", "body": {"text": '"seat.join" claude'}}))
        self.assertFalse(claude_joined("chk", self.home))
        self._log('{"seat.join"', '["seat.join"]', join("codex"), join("claude"))  # a bad line does not hide a later join
        self.assertTrue(claude_joined("chk", self.home))

    def test_a_worktree_names_the_main_checkout(self) -> None:
        git = ["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
        tree = os.path.join(self.tmp, "tree")
        subprocess.run([*git, "worktree", "add", "-q", tree], check=True, capture_output=True)
        os.makedirs(os.path.join(tree, "a"))
        self.assertEqual(trust_folder(os.path.join(tree, "a")), self.repo)
        self.assertEqual(trust_folder(self.tmp), self.tmp)

    def test_nothing_in_tz_names_the_config(self) -> None:
        import tz

        for path in Path(tz.__file__).parent.rglob("*.py"):
            self.assertNotIn(".claude.json", path.read_text(encoding="utf-8"), f"{path} names the file that holds the login")

    def test_doctor_says_it_until_one_joins(self) -> None:
        from tz.cli.output import run_doctor
        from tz.hooks.install import run_init

        def doctor() -> str:
            out = io.StringIO()
            with mock.patch.dict(os.environ, {"HOME": self.tmp}), mock.patch("sys.stderr", io.StringIO()):
                run_doctor("chk", self.home, cwd=self.repo, out=out)
            return out.getvalue()

        self.assertNotIn("no session has joined", doctor())  # tz is not wired for Claude Code here
        run_init(directory=self.repo, fleet="chk", home=self.home, no_daemon=True, stream=io.StringIO(), environ={"HOME": self.tmp}, home_dir=self.tmp, which_fn=lambda _n: None)
        self.assertIn(f"run claude in {self.repo} once and accept", doctor())
        with mock.patch("tz.cli.claude_trust.claude_joined", return_value=True):
            self.assertNotIn("no session has joined", doctor())


if __name__ == "__main__":
    unittest.main()

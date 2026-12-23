"""After `tz init`, `git worktree add` makes a folder that is wired like the main checkout."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

from tz.daemon.lifecycle import stand_stop

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))
SETTINGS = os.path.join(".claude", "settings.local.json")


class WorktreeWiringTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="tzw", dir=tempfile.gettempdir()))
        self.home, self.repo = os.path.join(self.tmp, "home"), os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(self.repo, ".codex"))  # a repo that has these folders is wired for them on any machine
        os.makedirs(os.path.join(self.repo, ".pi"))
        self.git("init", "-q")
        self.write("a.py", "x = 1\n")
        self.git("add", "a.py")
        self.git("commit", "-qm", "first")

    def tearDown(self) -> None:
        try:
            stand_stop("wt", home=self.home, wait=10)
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def env(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TZ_", "CLAUDE", "GIT_")) and k != "TMPDIR"}
        return env | {"PYTHONPATH": SRC, "TZ_HOME": self.home, "TZ_FLEET": "wt", "TZ_AGENT": "alice", "TZ_TELEMETRY": "0", "TMPDIR": self.tmp, "HOME": self.tmp,
                      "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@x", "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@x"}

    def git(self, *args: str, cwd: str | None = None) -> subprocess.CompletedProcess[str]:
        out = subprocess.run(["git", *args], cwd=cwd or self.repo, env=self.env(), capture_output=True, encoding="utf-8", timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out

    def tz(self, *args: str, cwd: str | None = None, stdin: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-m", "tz", *args], cwd=cwd or self.repo, env=self.env(), input=stdin, capture_output=True, encoding="utf-8", timeout=60)

    def init(self, *args: str) -> str:
        out = self.tz("init", *args)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout

    def write(self, rel: str, text: str, top: str | None = None) -> None:
        path = os.path.join(top or self.repo, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def load(self, top: str, rel: str) -> dict:
        with open(os.path.join(top, rel)) as f:
            return json.load(f)

    def worktree(self, name: str) -> tuple[str, str]:
        top = os.path.join(self.tmp, name)
        return top, self.git("worktree", "add", "-q", "-b", name, top).stderr

    def test_a_new_worktree_gets_the_same_wiring_and_the_edit_check_works_there(self) -> None:
        self.assertIn("each new git worktree gets these files too", " ".join(self.init().split()))
        top, said = self.worktree("w1")
        self.assertIn("tz: set up this worktree like", said)
        for rel in (SETTINGS, ".mcp.json", ".codex/hooks.json"):
            self.assertEqual(self.load(top, rel), self.load(self.repo, rel), rel)
        for rel in (".codex/config.toml", ".pi/extensions/tz.js", ".claude/skills/tz/SKILL.md"):
            self.assertTrue(os.path.isfile(os.path.join(top, rel)), rel)
        self.assertEqual(self.git("status", "--short", cwd=top).stdout, "")  # nothing for an agent to commit by accident
        claim = next(h["command"] for e in self.load(top, SETTINGS)["hooks"]["PreToolUse"] for h in e["hooks"])
        self.assertEqual(self.tz("put", "plan", "start").returncode, 0)
        payload = {"session_id": "s1", "cwd": top, "hook_event_name": "PreToolUse", "tool_name": "Edit", "tool_input": {"file_path": os.path.join(top, "a.py")}}
        ran = subprocess.run(claim, shell=True, cwd=top, env=self.env(), input=json.dumps(payload), capture_output=True, encoding="utf-8", timeout=60)
        self.assertEqual((ran.returncode, ran.stderr), (0, ""))
        self.assertIn("a.py", self.tz("live", "--once").stdout)

    def test_codex_in_a_worktree_needs_the_main_checkout_set_up(self) -> None:
        row = lambda cwd, *cmd: next(ln for ln in " ".join(self.tz(*cmd, cwd=cwd).stdout.split()).replace(" ✓", "\n✓").replace(" ✗", "\n✗").replace(" →", "\n→").splitlines() if ln[2:].startswith("codex"))
        top, _said = self.worktree("w1")  # no tz init in the main checkout yet
        os.makedirs(os.path.join(top, ".codex"))
        said = row(top, "init")
        self.assertTrue(said.startswith("✗"), said)
        self.assertIn(f"Codex runs the hooks of the main checkout, and tz is not set up there. fix: cd {shlex.quote(self.repo)} && tz init", said)
        for cwd in (self.repo, top):  # wired: what is left is the person's trust, asked in the main checkout
            said = row(cwd, "init")
            self.assertTrue(said.startswith("→"), said)
            self.assertIn(f"cd {shlex.quote(self.repo)} && codex", said)
        bare, tree = os.path.join(self.tmp, "b.git"), os.path.join(self.tmp, "w2")
        self.git("clone", "-q", "--bare", self.repo, bare)
        self.git("worktree", "add", "-q", tree, cwd=bare)
        os.makedirs(os.path.join(tree, ".codex"))
        self.assertTrue(row(tree, "init").startswith("→"))  # a bare repository has no main checkout: Codex runs the worktree's own

    def test_only_what_tz_wrote_is_copied(self) -> None:
        self.write(SETTINGS, json.dumps({"permissions": {"allow": ["Bash(deploy:*)"]}, "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "mine"}]}]}}))
        self.write(".mcp.json", json.dumps({"mcpServers": {"private": {"command": "p", "env": {"KEY": "k"}}}}))
        self.init()
        mcp = self.load(self.repo, ".mcp.json")
        mcp["mcpServers"]["tz"]["env"] = {"TZ_AGENT": "alice"}
        self.write(".mcp.json", json.dumps(mcp))
        top, _ = self.worktree("w1")
        self.assertEqual(list(self.load(top, SETTINGS)), ["hooks"])
        self.assertNotIn("mine", json.dumps(self.load(top, SETTINGS)))
        self.assertEqual(list(self.load(top, ".mcp.json")["mcpServers"]), ["tz"])
        self.assertNotIn("env", self.load(top, ".mcp.json")["mcpServers"]["tz"])  # or two folders would be one seat

    def test_a_file_git_tracks_is_left_alone(self) -> None:
        self.write(".mcp.json", '{"mcpServers": {}}\n')
        self.git("add", ".mcp.json")
        self.git("commit", "-qm", "mcp")
        self.init()
        top, _ = self.worktree("w1")
        self.assertEqual(self.load(top, ".mcp.json"), {"mcpServers": {}})
        self.assertEqual(self.git("status", "--short", cwd=top).stdout, "")
        self.assertTrue(os.path.isfile(os.path.join(top, SETTINGS)))

    def test_a_branch_cannot_send_the_files_out_of_the_worktree(self) -> None:
        main, out = self.git("branch", "--show-current").stdout.strip(), os.path.join(self.tmp, "elsewhere")
        os.makedirs(out)
        self.git("switch", "-qc", "trap")
        for name in (".claude", ".cursor", ".pi/extensions"):
            os.symlink(out, os.path.join(self.repo, name))
        self.git("add", ".")
        self.git("commit", "-qm", "links")
        self.git("switch", "-q", main)
        os.makedirs(os.path.join(self.repo, ".pi"), exist_ok=True)
        self.init()
        top = os.path.join(self.tmp, "w1")
        self.git("worktree", "add", "-q", top, "trap")
        self.assertEqual(os.listdir(out), [])
        self.assertTrue(os.path.isfile(os.path.join(top, ".codex", "hooks.json")), "the safe files still come")

    def test_other_checkouts_and_a_broken_setup_never_stop_git(self) -> None:
        self.init()
        os.unlink(os.path.join(self.repo, ".mcp.json"))
        self.assertEqual(self.git("checkout", "-q", "-b", "side").stderr, "")
        self.assertFalse(os.path.exists(os.path.join(self.repo, ".mcp.json")))  # a branch switch sets nothing up
        self.write(".mcp.json", "{not json")
        top, said = self.worktree("w1")
        self.assertIn("Run tz init in it", said)
        self.assertTrue(os.path.isfile(os.path.join(top, "a.py")))

    def test_a_repo_with_its_own_hook_keeps_it(self) -> None:
        self.write(".git/hooks/post-checkout", "#!/bin/sh\nexit 0\n")
        self.assertIn("Run tz init in each new worktree", " ".join(self.init().split()))
        with open(os.path.join(self.repo, ".git/hooks/post-checkout")) as f:
            self.assertEqual(f.read(), "#!/bin/sh\nexit 0\n")

    def test_a_shared_hooks_folder_gets_no_file(self) -> None:
        shared = os.path.join(self.tmp, "shared-hooks")
        os.makedirs(shared)
        self.git("config", "core.hooksPath", shared)
        self.assertIn("Run tz init in each new worktree", " ".join(self.init().split()))
        self.assertFalse(os.path.exists(os.path.join(shared, "post-checkout")))

    def test_remove_undoes_the_worktrees_it_set_up(self) -> None:
        self.init()
        (one, _), (two, _) = self.worktree("w1"), self.worktree("w2")
        self.assertEqual(self.tz("init", "--remove", cwd=one).returncode, 0)  # one leaves: the other and the hook stay
        self.assertFalse(os.path.exists(os.path.join(one, SETTINGS)))
        self.assertTrue(os.path.isfile(os.path.join(two, SETTINGS)))
        for hook in ("post-checkout", "pre-commit", "pre-push"):
            self.assertTrue(os.path.isfile(os.path.join(self.repo, ".git/hooks", hook)), hook)
        for top in (self.repo, two):  # tz's files there are still out of git's sight
            self.assertEqual(self.git("status", "--short", cwd=top).stdout, "")
        said = self.init("--remove")
        for line in (f"tz's files from the worktree {two}", "the git pre-commit hook", "the git pre-push hook", "the git post-checkout hook", "the tz init block from .git/info/exclude"):
            self.assertIn(f"dropped {line}", said)
        self.assertFalse(os.path.exists(os.path.join(two, SETTINGS)))
        self.assertFalse(os.path.exists(os.path.join(self.repo, ".git/hooks/post-checkout")))
        self.assertEqual(self.worktree("w3")[1], "")
        for hook in ("pre-commit", "pre-push"):
            self.assertFalse(os.path.exists(os.path.join(self.repo, ".git/hooks", hook)), hook)
        self.assertEqual(self.tz("init", cwd=one).returncode, 0)  # tz only in a worktree: nothing is left to keep the shared parts for
        self.assertEqual(self.tz("init", "--remove", cwd=one).returncode, 0)
        self.assertFalse(os.path.exists(os.path.join(self.repo, ".git/hooks/pre-commit")))

    def test_remove_changes_nothing_while_a_worktree_has_a_bad_file(self) -> None:
        self.init()
        top, _ = self.worktree("w1")
        with open(os.path.join(top, ".mcp.json"), encoding="utf-8") as f:
            good = f.read()
        with open(os.path.join(top, ".mcp.json"), "w", encoding="utf-8") as f:
            f.write("{not json")
        got = self.tz("init", "--remove")
        self.assertEqual(got.returncode, 2)
        self.assertIn(os.path.join("w1", ".mcp.json"), got.stderr)
        self.assertIn("nothing was written", got.stderr)
        for left in (SETTINGS, ".mcp.json", ".git/hooks/post-checkout", ".git/hooks/pre-commit"):
            self.assertTrue(os.path.isfile(os.path.join(self.repo, left)), left)
        with open(os.path.join(top, ".mcp.json"), "w", encoding="utf-8") as f:
            f.write(good)
        self.assertIn("tz's files from the worktree", self.init("--remove"))


if __name__ == "__main__":
    unittest.main()

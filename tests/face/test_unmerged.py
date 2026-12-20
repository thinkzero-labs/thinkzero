"""A claim ends at tz done, but the branch lives until it merges. tz claim, the edit hook and tz brief name another seat's unmerged branch on the file."""
from __future__ import annotations

import json
import os
import subprocess
import sys

from tz.daemon.autostart import resolve_repo_fleet

from . import test_world_cli as base  # a class imported by name would run its tests twice


class UnmergedBranch(base.WorldTest):
    def test_claim_names_another_seats_unmerged_branch_until_it_merges(self) -> None:
        main, home = os.path.join(self.tmp, "main"), os.path.join(self.tmp, "home")
        os.makedirs(home)
        base.TestRepoFleet._commit_repo(self, main)  # type: ignore[arg-type]
        base._git(main, "branch", "-M", "main")
        with open(os.path.join(main, "SKILL.md"), "w", encoding="utf-8") as handle:
            handle.write("brief shows offers.\n")
        base._git(main, "add", "SKILL.md")
        base._git(main, "commit", "-qm", "skill")
        a, b = os.path.join(self.tmp, "wt-a"), os.path.join(self.tmp, "wt-b")
        base._git(main, "worktree", "add", "-q", "-b", "feat-a", a)
        base._git(main, "worktree", "add", "-q", "-b", "feat-b", b)

        def tz(seat: str, cwd: str, *args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, "-m", "tz", *args], cwd=cwd, env={**self._env(home, seat), "TZ_HOME": home},
                                  capture_output=True, text=True, encoding="utf-8", timeout=30)

        # ann claims and edits SKILL.md, and also edits notes.md, which she never claims
        self.assertEqual(tz("ann", a, "claim", "SKILL.md", "brief text").returncode, 0, "claim")
        self._track(resolve_repo_fleet(main)[0], home)
        with open(os.path.join(a, "SKILL.md"), "a", encoding="utf-8") as handle:
            handle.write("brief shows facts.\n")
        with open(os.path.join(a, "notes.md"), "w", encoding="utf-8") as handle:
            handle.write("why\n")
        base._git(a, "add", "SKILL.md", "notes.md")
        base._git(a, "commit", "-qm", "facts")
        done = tz("ann", a, "done", "brief shows facts")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

        # bob, on his own branch, claims both files after ann released hers
        claim = tz("bob", b, "claim", "SKILL.md", "notes.md", "offer text")
        self.assertEqual(claim.returncode, 0, claim.stdout + claim.stderr)
        warned = [line for line in claim.stdout.splitlines() if line.startswith("unmerged:")]
        self.assertEqual(len(warned), 1, claim.stdout)
        self.assertIn("ann changed SKILL.md, notes.md on branch feat-a", warned[0])
        self.assertIn("not in main here", warned[0])
        self.assertRegex(warned[0], r"\(\w{7}, \d+[smh] ago\)")

        # while bob holds the files, his brief says it too, and never as a raw branch/ fact
        brief = tz("bob", b, "brief")
        self.assertIn("unmerged: ann changed SKILL.md, notes.md on branch feat-a", brief.stdout)
        self.assertNotIn("fact branch/", brief.stdout)

        # bob's first edit of SKILL.md says it once; the next edit stays quiet
        def edit(path: str) -> str:
            payload = json.dumps({"session_id": "bob-unmerged", "tool_name": "Edit", "tool_input": {"file_path": path}, "cwd": b})
            run = subprocess.run([sys.executable, "-m", "tz", "hook", "--fleet", resolve_repo_fleet(main)[0], "--home", home], input=payload, cwd=b,
                                 env={**self._env(home, "bob"), "TZ_HOME": home}, capture_output=True, text=True, encoding="utf-8", timeout=30)
            self.assertEqual(run.returncode, 0, run.stderr)
            return json.loads(run.stdout)["hookSpecificOutput"]["additionalContext"] if run.stdout.strip() else ""

        first = edit(os.path.join(b, "SKILL.md"))
        self.assertIn("unmerged: ann changed SKILL.md on branch feat-a", first)
        self.assertNotIn("unmerged:", edit(os.path.join(b, "SKILL.md")))
        self.assertEqual(tz("bob", b, "done", "SKILL.md", "notes.md").returncode, 0)

        # ann's own claim does not warn her about her own branch
        mine = tz("ann", a, "claim", "SKILL.md", "more")
        self.assertNotIn("unmerged:", mine.stdout)
        self.assertEqual(tz("ann", a, "done", "SKILL.md").returncode, 0)

        # once feat-a is in main, the warning goes away
        base._git(main, "merge", "-q", "--no-edit", "feat-a")
        again = tz("bob", b, "claim", "SKILL.md", "offer text")
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertNotIn("unmerged:", again.stdout)

    def test_done_on_the_default_branch_writes_no_branch_record(self) -> None:
        main, home = os.path.join(self.tmp, "main"), os.path.join(self.tmp, "home")
        os.makedirs(home)
        base.TestRepoFleet._commit_repo(self, main)  # type: ignore[arg-type]
        base._git(main, "branch", "-M", "main")

        def tz(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, "-m", "tz", *args], cwd=main, env={**self._env(home, "ann"), "TZ_HOME": home},
                                  capture_output=True, text=True, encoding="utf-8", timeout=30)

        self.assertEqual(tz("claim", "a.txt", "edit").returncode, 0)
        self._track(resolve_repo_fleet(main)[0], home)
        with open(os.path.join(main, "a.txt"), "a", encoding="utf-8") as handle:
            handle.write("b\n")
        base._git(main, "commit", "-qam", "b")
        self.assertEqual(tz("done", "edit a").returncode, 0)
        self.assertEqual(tz("get", "branch/").returncode, 1)

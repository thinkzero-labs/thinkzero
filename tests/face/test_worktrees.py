"""tz wt against real git repos: list, sync to the latest main, retire merged and moved worktrees."""
import io
import os
import subprocess
import tempfile
import unittest
from unittest import mock
from unittest.mock import patch

from tz.cli import unmerged, worktrees

ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


class Worktrees(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, ENV))
        self.root = os.path.realpath(self.enterContext(tempfile.TemporaryDirectory()))
        self.origin, self.repo, self.other = (os.path.join(self.root, n) for n in ("origin.git", "repo", "other"))
        self.git(self.root, "init", "-q", "--bare", "-b", "main", self.origin)
        self.git(self.root, "clone", "-q", self.origin, self.repo)
        self.git(self.root, "clone", "-q", self.origin, self.other)
        self.commit(self.repo, "a.txt", "a\n")
        self.git(self.repo, "push", "-q", "origin", "main")
        self.wt = {n: os.path.join(self.root, "work trees", n) for n in ("done", "stale", "fresh", "old")}
        for n, path in self.wt.items():
            self.git(self.repo, "worktree", "add", "-q", "-b", n, path, "origin/main")
        self.commit(self.wt["done"], "d.txt", "d\n")
        self.commit(self.wt["stale"], "s.txt", "s\n")
        # main moves on: the done branch lands as a squash, and one more commit
        self.git(self.other, "pull", "-q", "origin", "main")
        self.commit(self.other, "d.txt", "d\n")
        self.commit(self.other, "z.txt", "z\n")
        self.git(self.other, "push", "-q", "origin", "main")
        self.git(self.repo, "fetch", "-q", "origin")
        os.makedirs(os.path.join(self.root, ".trash"))
        self.git(self.repo, "worktree", "move", self.wt["old"], os.path.join(self.root, ".trash", "old"))

    def git(self, cwd, *args):
        subprocess.run(["git", "-C", cwd, *args], check=True, capture_output=True)

    def commit(self, cwd, name, text):
        with open(os.path.join(cwd, name), "w") as f:
            f.write(text)
        self.git(cwd, "add", name)
        self.git(cwd, "commit", "-q", "-m", name)

    def actions(self):
        _, rows = worktrees.scan(self.repo)
        return {r["branch"] or os.path.basename(r["path"]): (r["action"], r["why"]) for r in rows}

    def test_list_names_what_each_worktree_needs(self):
        got = self.actions()
        self.assertEqual({k: v[0] for k, v in got.items()}, {"main": "sync", "done": "retire", "stale": "sync", "fresh": "sync", "old": "unregister"})
        self.assertIn("2 behind", got["main"][1])
        self.assertTrue(unmerged.merged(self.wt["done"], "HEAD", "origin/main"))  # squash merged counts, so no stale unmerged: line
        self.assertFalse(unmerged.merged(self.wt["stale"], "HEAD", "origin/main"))

    def test_a_squash_merge_still_counts_after_main_edits_the_same_lines(self):
        later = os.path.join(self.root, "wt", "later")
        self.git(self.repo, "worktree", "add", "-q", "-b", "later", later, "origin/main")
        self.commit(later, "a.txt", "a\nb\n")
        self.commit(later, "c.txt", "c\n")
        self.git(self.other, "pull", "-q", "origin", "main")
        for name, text in (("a.txt", "a\nb\n"), ("c.txt", "c\n")):  # both commits land as one squash
            with open(os.path.join(self.other, name), "w") as f:
                f.write(text)
        self.git(self.other, "add", "a.txt", "c.txt")
        self.git(self.other, "commit", "-q", "-m", "later (#9)")
        self.commit(self.other, "a.txt", "a\nB\n")  # then main rewrites the very line the branch added
        self.git(self.other, "push", "-q", "origin", "main")
        self.git(self.repo, "fetch", "-q", "origin")
        self.assertTrue(unmerged.merged(later, "HEAD", "origin/main"))  # no false "unmerged: ... Expect a merge conflict"
        self.commit(later, "a.txt", "a\nb\nmore\n")  # work on top of what merged is not merged
        self.assertFalse(unmerged.merged(later, "HEAD", "origin/main"))

    def test_sync_brings_everything_to_latest_main(self):
        self.assertEqual(worktrees.run_sync(self.repo, every=True, w=io.StringIO()), 0)
        got = self.actions()
        self.assertEqual(got["main"][0], "ok")
        self.assertEqual(got["stale"][0], "ok")  # rebased, still its own commit on top
        self.assertEqual(worktrees.out(self.wt["stale"], "rev-list", "--count", "origin/main..HEAD"), "1")

    def test_sync_leaves_a_pushed_or_conflicting_branch_alone(self):
        self.git(self.wt["stale"], "push", "-q", "-u", "origin", "stale")
        with open(os.path.join(self.wt["fresh"], "z.txt"), "w") as f:
            f.write("mine\n")
        self.git(self.wt["fresh"], "add", "z.txt")
        self.git(self.wt["fresh"], "commit", "-q", "-m", "conflict")
        w = io.StringIO()
        self.assertEqual(worktrees.run_sync(self.repo, every=True, w=w), 1)
        self.assertIn("conflicts. Left as it was", w.getvalue())
        self.assertIn("pushed: rebase it and push again", w.getvalue())
        self.assertEqual(worktrees.out(self.wt["fresh"], "status", "--porcelain"), "")  # the rebase was stopped cleanly
        by_hand = next(line for line in w.getvalue().splitlines() if "by hand: " in line).split("by hand: ")[1]
        ran = subprocess.run(by_hand, shell=True, cwd=self.root, capture_output=True, text=True)
        self.assertIn("CONFLICT", ran.stdout + ran.stderr)  # the printed command finds the folder, space and all

    def test_retire_removes_merged_keeps_branch_and_unregisters_moved(self):
        with open(os.path.join(self.wt["stale"], "wip.txt"), "w") as f:
            f.write("wip\n")
        w = io.StringIO()
        self.assertEqual(worktrees.run_retire(self.repo, [self.wt["stale"]], w=w), 1)  # not merged: kept
        self.assertTrue(os.path.isdir(self.wt["stale"]))
        self.assertEqual(worktrees.run_retire(self.repo, [self.wt["fresh"]], unmerged=True, w=w), 0)  # clean, so the folder can go: the branch keeps it
        self.assertTrue(worktrees.out(self.repo, "rev-parse", "--verify", "fresh"))
        self.assertEqual(worktrees.run_retire(self.repo, [], merged_only=True, moved=True, w=w), 0)
        self.assertFalse(os.path.exists(self.wt["done"]))
        self.assertTrue(worktrees.out(self.repo, "rev-parse", "--verify", "done"))  # the branch stays
        self.assertTrue(os.path.isfile(os.path.join(self.root, ".trash", "old", "a.txt")))  # its files stay
        back = next(line for line in w.getvalue().splitlines() if line.startswith(f"retired {self.wt['done']} ")).split("Bring it back: ")[1]
        subprocess.run(back, shell=True, cwd=self.root, check=True, capture_output=True)  # the printed command works as printed
        self.assertTrue(os.path.isfile(os.path.join(self.wt["done"], "d.txt")))
        self.assertEqual(set(self.actions()), {"main", "stale", "done"})

    def test_retire_removes_a_clean_detached_worktree_only_when_a_branch_holds_its_commit(self):
        held, alone, dirty, remote = (os.path.join(self.root, "work trees", n) for n in ("held", "alone", "dirty", "remote"))
        for path, at in ((held, "stale"), (alone, "stale"), (dirty, "stale"), (remote, "origin/main")):
            self.git(self.repo, "worktree", "add", "-q", "--detach", path, at)
        self.commit(alone, "only.txt", "only\n")
        with open(os.path.join(dirty, "wip.txt"), "w") as f:
            f.write("wip\n")
        w = io.StringIO()
        self.assertEqual(worktrees.run_retire(self.repo, [held], w=w), 1)  # not without --unmerged
        self.assertEqual(worktrees.run_retire(self.repo, [held, remote], unmerged=True, w=w), 0, w.getvalue())
        self.assertFalse(os.path.exists(held) or os.path.exists(remote))
        back = next(line for line in w.getvalue().splitlines() if line.startswith(f"retired {held} ")).split("Bring it back: ")[1]
        subprocess.run(back, shell=True, cwd=self.root, check=True, capture_output=True)
        self.assertTrue(os.path.isfile(os.path.join(held, "s.txt")))
        self.assertEqual(worktrees.run_retire(self.repo, [alone, dirty], unmerged=True, w=w), 1)
        self.assertTrue(os.path.isfile(os.path.join(alone, "only.txt")) and os.path.isfile(os.path.join(dirty, "wip.txt")))
        self.assertIn("no branch holds", w.getvalue())

    def test_retire_finds_a_named_folder_from_outside_its_repo(self):
        workspace, both = os.path.join(self.root, "workspace"), os.path.join(self.root, "work trees", "both")
        self.git(self.root, "init", "-q", "-b", "main", workspace)
        self.git(self.repo, "worktree", "add", "-q", "--detach", both, "origin/main")
        for cwd, folder in ((self.root, self.wt["fresh"]), (workspace, both)):  # in no repo, and in a repo of its own, as a workspace is
            w = io.StringIO()
            self.assertEqual(worktrees.run_retire(cwd, [folder], unmerged=True, w=w), 0, w.getvalue())  # was: not a worktree of this repo
            self.assertFalse(os.path.exists(folder))
        w = io.StringIO()
        self.assertEqual(worktrees.run_retire(workspace, [self.wt["stale"]], merged_only=True, moved=True, w=w), 1)
        self.assertTrue(os.path.isdir(self.wt["done"]), w.getvalue())  # merged, but --merged sweeps only the repo you are in
        self.assertNotIn("unregistered", w.getvalue())

    def test_sync_without_all_touches_only_main_and_this_worktree(self):
        worktrees.run_sync(self.wt["stale"], w=io.StringIO())
        got = self.actions()
        self.assertEqual((got["main"][0], got["stale"][0], got["fresh"][0]), ("ok", "ok", "sync"))

    def test_brief_line_is_quiet_when_nothing_to_do(self):
        worktrees.run_sync(self.repo, every=True, w=io.StringIO())
        worktrees.run_retire(self.repo, [], merged_only=True, moved=True, w=io.StringIO())
        self.assertIsNone(worktrees.brief_line(self.repo))

    def test_brief_line_is_about_the_main_checkout_and_this_worktree_only(self):
        asked, real = [], worktrees.inspect
        with mock.patch.object(worktrees, "inspect", lambda row, ref, main: asked.append(row["path"]) or real(row, ref, main)):
            line = worktrees.brief_line(self.wt["stale"])
        self.assertEqual({os.path.realpath(p) for p in asked}, {os.path.realpath(self.repo), os.path.realpath(self.wt["stale"])})  # a hundred others cost nothing
        self.assertRegex(line, r"^wt: main checkout \d+ behind: fast-forward\. this worktree \d+ behind: rebase\. Run: tz wt sync$")
        self.assertIn(f"this worktree merged. Run: tz wt sync and tz wt retire {os.path.realpath(self.wt['done'])}", worktrees.brief_line(self.wt["done"]))


if __name__ == "__main__":
    unittest.main()

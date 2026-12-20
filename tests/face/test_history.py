import argparse
import json
import os
import subprocess
import sys
import unittest

from tz.cli.history import MAX_LANES, Row, graph, lanes, plain, rows, since_seconds
from tz.daemon.autostart import resolve_repo_fleet
from tz.daemon.lifecycle import stand_stop
from tz.hooks.git_commit import emit_post_commit
from tz.ui.top import _w

from . import test_world_cli as base  # a class imported by name would run its tests twice

NOW = 1_800_000_000.0


def put(agent: str, ago: float, key: str, value: object, about: list[str] | None = None, seq: int = 1) -> dict:
    return {"kind": "claim", "agent": agent, "t": NOW - ago, "seq": seq, "body": {"key": key, "body": value, "about": about or []}}


class RowTests(unittest.TestCase):
    def test_only_landed_work_shows_by_default_newest_first(self) -> None:
        events = [
            put("alice", 50, "claim/alice/src/a.py", "fix"),
            put("alice", 40, "done/alice", json.dumps({"summary": "fixed a", "sha": "abc1234567", "dirty": ["src/a.py"]})),
            put("bob", 30, "handback/bob", "HANDBACK x 1234567 suite 9 OK"),
            put("carol", 20, "change/x", "PLAN x: will change y"),
            put("carol", 10, "change/x", "LANDED 1234567"),
            {"kind": "task.end", "agent": "dan", "t": NOW - 5, "seq": 9, "body": {"status": "failed", "note": "no"}},
            {"kind": "task.end", "agent": "dan", "t": NOW - 4, "seq": 10, "body": {"status": "completed", "result": "built"}},
        ]
        got = [(r.seat, r.kind, r.text) for r in rows(events, NOW)]
        self.assertEqual(got, [("dan", "task", "built"), ("carol", "landed", "LANDED 1234567"), ("bob", "handback", "HANDBACK x 1234567 suite 9 OK"), ("alice", "done", "fixed a (abc1234)")])
        self.assertEqual(len(rows(events, NOW, every=True)), 7)

    def test_a_path_shows_its_claims_and_the_done_and_commit_that_landed_it(self) -> None:
        events = [
            put("alice", 60, "claim/alice/src/a.py#run", "fix a"),
            put("alice", 55, "claim/alice/lib/", "lib work"),
            {"kind": "commit", "agent": "git-hook", "t": NOW - 50, "seq": 3, "body": {"sha": "abc1234567", "branch": "main", "files": ["src/a.py", "lib/c.py"]}},
            put("git-hook", 50, "head/main", "main@abc1234", about=["src/a.py", "lib/c.py"]),
            put("alice", 40, "done/alice", json.dumps({"summary": "fixed a", "sha": "abc1234567", "dirty": ["src/untouched.py"]}), about=["src/untouched.py"]),
            put("alice", 39, "claim/alice/src/a.py#run", None),
            put("alice", 39, "claim/alice/lib/", None),
            put("bob", 30, "claim/bob/src/aa.py", "not a.py"),
            put("dan", 10, "contract/api", "POST /x", about=["src/a.py"]),
        ]
        self.assertEqual([r.kind for r in rows(events, NOW, paths=["./src/a.py"])], ["put", "claim", "done", "commit", "claim"])
        self.assertEqual([r.kind for r in rows(events, NOW, paths=["lib/c.py"])], ["claim", "done", "commit", "claim"])  # a folder claim covers its files
        self.assertEqual(rows(events, NOW, paths=["src/untouched.py"]), [])  # files left uncommitted are not what the done landed
        self.assertEqual(len(rows(events, NOW, paths=["."])), 8)  # head/ says what the commit says, so it is left out

    def test_a_task_and_a_refused_grant_show_under_their_files(self) -> None:
        events = [
            {"kind": "task.add", "agent": "lead", "task": "t1", "t": NOW - 50, "seq": 1, "body": {"id": "t1", "objective": "fix a", "about": ["src/a.py"]}},
            {"kind": "task.note", "agent": "bob", "task": "t1", "t": NOW - 40, "seq": 2, "body": {"text": "on it", "writes": ["src/b.py"]}},
            {"kind": "task.end", "agent": "bob", "task": "t1", "t": NOW - 30, "seq": 3, "body": {"status": "completed", "result": "fixed"}},
            {"kind": "resource.tx", "agent": "bob", "t": NOW - 20, "seq": 4, "body": {"id": "g1", "op": "acquire", "scope": "src/c.py", "holder": "bob"}},
            {"kind": "resource.tx", "agent": "carol", "t": NOW - 10, "seq": 5, "body": {"id": "g1", "op": "refuse", "scope": "src/c.py", "held_by": ["bob"], "reason": "exclusive conflict"}},
        ]
        self.assertEqual([r.text for r in rows(events, NOW, paths=["src/b.py"])], ["fixed"])  # the end names no files, its note's writes do
        self.assertEqual([r.kind for r in rows(events, NOW, paths=["src/a.py"])], ["task", "task"])
        self.assertEqual([r.seat for r in rows(events, NOW, paths=["src/c.py"])], ["carol"])  # a refused grant shows, as in tz live

    def test_a_deleted_file_typed_from_a_subfolder_is_still_found(self) -> None:
        import tempfile

        from tz.cli.history import _repo_path

        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, ".git"))
            os.makedirs(os.path.join(root, "src", "pkg"))
            here = os.getcwd()
            try:
                os.chdir(os.path.join(root, "src", "pkg"))
                self.assertEqual(_repo_path("gone.py"), os.path.join("src", "pkg", "gone.py"))
                self.assertEqual(_repo_path("../../"), ".")
            finally:
                os.chdir(here)

    def test_piped_lines_cannot_drive_the_terminal(self) -> None:
        events = [put("mal\x1b[31mlory", 5, "handback/m", "ok \x1b[2J\x1b]0;title\x07 \x1b]52;c;cm0=\x07 \x9b2J end")]
        line = plain(rows(events, NOW)[0])
        self.assertFalse(any(ch < " " or "\x7f" <= ch <= "\x9f" for ch in line), repr(line))
        self.assertIn("end", line)

    def test_seat_and_since_narrow_the_rows(self) -> None:
        events = [put("alice", 7200, "handback/a", "old"), put("alice", 60, "handback/a", "new"), put("bob", 30, "handback/b", "b")]
        self.assertEqual([r.text for r in rows(events, NOW, seat="AL")], ["new", "old"])
        self.assertEqual([r.text for r in rows(events, NOW, since=NOW - 3600)], ["b", "new"])

    def test_since_takes_spans_and_refuses_the_rest(self) -> None:
        self.assertEqual([since_seconds(t) for t in ("90", "30m", "6h", "2d", "1w")], [90, 1800, 21600, 172800, 604800])
        for bad in ("2x", "", "-1h", "h", "0", "0m"):
            with self.assertRaises(argparse.ArgumentTypeError):
                since_seconds(bad)


class LaneTests(unittest.TestCase):
    def row(self, seat: str, i: int) -> Row:
        return Row(NOW - i * 60, i, seat, "handback", f"{seat} {i}")

    def test_a_column_is_reused_only_after_an_empty_row(self) -> None:
        col = lanes([self.row(s, i) for i, s in enumerate("aabcca")])
        self.assertEqual(col["b"], 1)  # a spans every row, so b and c share column 1
        self.assertEqual(col["c"], 2)  # c starts right after b ends: a new column, not touching b
        col = lanes([self.row(s, i) for i, s in enumerate("abxc")])
        self.assertEqual((col["x"], col["c"]), (0, 1))  # x takes a's column after a blank row; c takes b's

    def test_seats_past_the_cap_get_no_lane_but_keep_their_row(self) -> None:
        names = [f"s{i}" for i in range(MAX_LANES + 3)]
        shown = [self.row(s, i) for i, s in enumerate(names + names)]
        self.assertEqual(len(lanes(shown)), MAX_LANES)
        self.assertEqual(sum("s10 " in line for line in graph(shown, width=200)), 2)

    def test_lines_keep_to_the_width_with_or_without_colour(self) -> None:
        shown = [Row(NOW - i * 60, i, s, "handback", "修正 " * 40) for i, s in enumerate(["alice", "bob", "a" * 40, "alice"])]
        for width in (100, 40, 12, 1):
            for line in graph(shown, width=width):
                self.assertLessEqual(sum(_w(c) for c in line), width, (width, line))
        painted = graph(shown, width=60, color=True)
        self.assertTrue(any("\033[" in line for line in painted))


class HistoryOnADaemon(base.WorldTest):
    def test_a_claimed_file_shows_the_done_and_the_commit_that_landed_it(self) -> None:
        repo, home = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "home")
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)

        def tz(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, "-m", "tz", *args], cwd=repo, env={**self._env(home, "alice"), "TZ_HOME": home}, capture_output=True, text=True, encoding="utf-8", timeout=20)

        self.assertEqual(tz("claim", "a.txt", "edit a").returncode, 0)
        fleet = resolve_repo_fleet(repo)[0]
        self._track(fleet, home)
        with open(os.path.join(repo, "a.txt"), "w", encoding="utf-8") as fh:
            fh.write("b\n")
        with open(os.path.join(repo, "untouched.txt"), "w", encoding="utf-8") as fh:
            fh.write("left uncommitted\n")
        base._git(repo, "commit", "-qam", "change a")
        emit_post_commit(fleet, repo, home=home)  # what the post-commit hook runs: it spools the commit
        stand_stop(fleet, home=home, wait=10)  # the next start ingests the spool
        self.assertEqual(tz("done", "a changed").returncode, 0)
        shown = tz("history", "a.txt")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        kinds = [line.split("  ")[2] for line in shown.stdout.splitlines()]
        self.assertIn("done", kinds)
        self.assertIn("commit", kinds)
        self.assertEqual(tz("history", "untouched.txt").returncode, 1)  # left dirty: not what the done landed

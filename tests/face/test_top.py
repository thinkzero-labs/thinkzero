"""Fleet screen logic (bare `tz`): fold a log into rows, then fit them to a screen."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest

from tz.ui.top import build, cut, frame, supports_style

NOW = 1_800_000_000.0


def ev(seq: int, agent: str, key: str, value: object, ago: float, kind: str = "claim") -> dict:
    return {"seq": seq, "t": NOW - ago, "agent": agent, "kind": kind, "body": {"key": key, "body": value}}


def lease(seat: str, paths: list[str], ago: float, ttl: float = 120.0) -> dict:
    return {"seat": seat, "paths": paths, "status": "live", "updated_t": NOW - ago, "ttl": ttl, "pid": None, "intent": "x"}


EVENTS = [
    ev(1, "ada", "claim/ada/src/a.py", "fix the parser", 300),
    ev(2, "bob", "claim/bob/src/a.py", "rename helpers", 200),
    ev(3, "bob", "claim/bob/README.md", "docs", 900),
    ev(4, "cy", "claim/cy/src/b.py", "tests", 100),
    ev(5, "cy", "claim/cy/src/b.py", None, 90),
    ev(6, "cy", "done/cy", json.dumps({"summary": "tests added", "sha": "a3c807777571"}), 90),
    ev(7, "bob", "ask/ada/bob-1", "is the parser ready?", 60),
    ev(8, "ada", "ask/parser-shape", "what shape?", 50),
    ev(9, "ada", "ask/parser-shape", None, 40),
    ev(10, "cy", "handback/cy", "HANDBACK v5-x abc123 suite 9 OK", 30),
    {"seq": 11, "t": NOW - 20, "agent": "bob", "kind": "call", "body": {}},
]
LEASES = {"l1": lease("ada", ["src/a.py"], 10), "l2": lease("bob", ["src/a.py", "README.md"], 5), "old": lease("dan", ["x.py"], 500)}


class BuildTests(unittest.TestCase):
    def test_work_asks_done_log(self) -> None:
        snap = build("f", EVENTS, LEASES, NOW, daemon=True)
        rows = {(w.seat, w.target): w for w in snap.work}
        self.assertNotIn(("cy", "src/b.py"), rows)  # released
        self.assertTrue(rows[("ada", "src/a.py")].live)
        self.assertEqual(rows[("ada", "src/a.py")].overlaps, ["bob"])
        self.assertEqual(rows[("bob", "src/a.py")].overlaps, ["ada"])
        self.assertEqual(rows[("bob", "README.md")].overlaps, [])
        self.assertFalse(rows[("dan", "x.py")].live)  # lease past its TTL
        self.assertEqual([w.live for w in snap.work], sorted((w.live for w in snap.work), reverse=True))
        self.assertEqual(snap.asks, [("bob", "ada", "is the parser ready?", NOW - 60)])  # the closed topic ask is gone
        self.assertEqual([d[1] for d in snap.done], ["HANDBACK v5-x abc123 suite 9 OK", "tests added (a3c8077)"])
        self.assertEqual(snap.log[0][0], "cy put handback/cy: HANDBACK v5-x abc123 suite 9 OK")
        self.assertIn("cy released src/b.py", [w for w, _ in snap.log])
        self.assertEqual((snap.seq, snap.active), (11, 3))  # ada, bob, cy wrote in the last 120 s; dan only lapsed

    def test_a_seat_that_left_is_not_active_and_its_claims_are_not_lapsed(self) -> None:
        def left(seq: int, ago: float, by: str = "bob") -> dict:
            return {"seq": seq, "t": NOW - ago, "agent": "bob", "kind": "seat.gone", "body": {"seat": "s2", "agent": "bob", "why": "left", "closed": True, "by": by}}

        events = [ev(1, "ada", "claim/ada/a.py", "x", 30), ev(2, "bob", "claim/bob/b.py", "y", 20)]
        ada = {"l1": lease("ada", ["a.py"], 10)}
        for by in ("bob", "cap"):  # it left, or a captain closed it
            snap = build("f", [*events, left(3, 5, by)], ada, NOW)
            self.assertEqual((snap.active, [w.target for w in snap.work]), (1, ["a.py"]))
        by_daemon = build("f", [*events, left(3, 5, "_tz")], ada, NOW)  # quiet for an hour, so its claim did lapse
        self.assertEqual({w.target: w.live for w in by_daemon.work}, {"a.py": True, "b.py": False})
        self.assertEqual(build("f", [*events, left(3, 5), ev(4, "bob", "plan/x", "back", 1)], ada, NOW).active, 2)

    def test_a_claim_lapsed_two_days_ago_leaves_the_screen(self) -> None:
        day = 86400
        events = [ev(1, "ada", "claim/ada/old.py", "left days ago", 3 * day), ev(2, "bob", "claim/bob/kept.py", "renewed until an hour ago", 3 * day),
                  ev(3, "cy", "claim/cy/new.py", "lapsed an hour ago", 3600)]
        leases = {"a": lease("ada", ["old.py"], 3 * day), "b": lease("bob", ["kept.py"], 3600), "c": lease("cy", ["new.py"], 3600)}
        rows = {w.target: w.live for w in build("f", events, leases, NOW).work}
        self.assertEqual(rows, {"kept.py": False, "new.py": False})  # aged from its last renewal, not from when it was taken
        work = frame(build("f", events, leases, NOW), 100).split("\n\nLOG")[0]
        self.assertNotIn("old.py", work)
        self.assertIn("  bob   kept.py    1h  LAPSED", work)  # its age is since the last renewal too

    def test_another_worktrees_copy_is_no_overlap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for tree in ("wt-a", "wt-b"):
                os.makedirs(os.path.join(tmp, tree))
                open(os.path.join(tmp, tree, "a.py"), "w").close()

            def met(path: str, two: str, **more: object) -> list[str]:
                rows = {"a": {**lease("ada", [path], 10), "root": os.path.join(tmp, "wt-a"), **more}, "b": {**lease("bob", [path], 5), "root": os.path.join(tmp, two)}}
                return build("f", [], rows, NOW).work[0].overlaps

            self.assertEqual(met("a.py", "wt-b"), [])
            self.assertEqual(met("a.py", "wt-a"), ["ada"])
            self.assertEqual(met("a.py", "wt-b", exclusive=["a.py"]), ["ada"])  # exclusive holds in every worktree
            self.assertEqual(met("topic/release", "wt-b"), ["ada"])  # no file, so there is no copy to merge


class FrameTests(unittest.TestCase):
    def test_frame_reads_plainly(self) -> None:
        text = frame(build("f", EVENTS, LEASES, NOW, daemon=True), 100)
        self.assertNotIn("\033", text)
        self.assertTrue(text.startswith("tz  f  daemon up  3 agents active  11 events"))
        self.assertIn("  ada   src/a.py    10s  OVERLAP bob  fix the parser", text)
        self.assertIn("LAPSED", text)
        self.assertIn("bob -> ada  1m  is the parser ready?", text)
        for title in ("WORK", "ASKS", "DONE", "LOG  +2 more"):
            self.assertIn(f"\n{title}\n", text)

    def test_empty_sections_are_left_out(self) -> None:
        text = frame(build("f", [], {}, NOW), 80)
        self.assertNotIn("WORK", text)
        self.assertIn("daemon down", text)
        only_asks = frame(build("f", [EVENTS[6]], {}, NOW), 80)
        self.assertEqual([t for t in ("WORK", "ASKS", "DONE", "LOG") if f"\n{t}\n" in only_asks], ["ASKS", "LOG"])
        self.assertIn("daemon down  1 agent active", only_asks)

    def test_rows_fit_the_screen_with_a_count(self) -> None:
        many = [ev(i, f"s{i}", f"claim/s{i}/file{i}.py", "a long intent " * 9, i) for i in range(1, 41)]
        for cols, rows in ((80, 24), (120, 40), (40, 12)):
            text = frame(build("f", many, {}, NOW), cols - 1, rows, footer="q quit")
            lines = text.split("\n")
            self.assertEqual(len(lines), rows)
            self.assertTrue(all(len(line) <= cols - 1 for line in lines), cols)
            self.assertRegex(text, r"\nWORK  \+\d+ more\n  s1 ")
            self.assertEqual(lines[-1], "q quit")
        colored = frame(build("f", many, {}, NOW), 79, 24, color=True)
        self.assertIn("\033[1mWORK  +", colored)

    def test_cut_counts_cells_and_drops_controls(self) -> None:
        self.assertEqual(cut("abcdef", 4), "abc…")
        self.assertEqual(cut("日本語です", 5), "日本…")
        self.assertEqual(cut("a\033[2Jb\nc\x9b2J", 12), "a [2Jb c 2J")
        self.assertFalse(supports_style(io.StringIO(), environ={"TERM": "xterm"}))

        class Tty(io.StringIO):
            def isatty(self) -> bool:
                return True

        self.assertTrue(supports_style(Tty(), environ={"TERM": "xterm"}))
        self.assertFalse(supports_style(Tty(), environ={"TERM": "xterm", "NO_COLOR": "1"}))


if __name__ == "__main__":
    unittest.main()

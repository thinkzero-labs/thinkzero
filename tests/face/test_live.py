import argparse
import os
import tempfile
import unittest

from tz.cli.live import Tail, View, World, _key, log_rows, matches, screen, seconds, spark, trends
from tz.core.log import Log
from tz.ui.top import Snap, Work, _w

NOW = 1_800_000_000.0


def ev(kind: str, agent: str, ago: float, **body: object) -> dict:
    return {"kind": kind, "agent": agent, "t": NOW - ago, "seq": 1, "body": body}


def overlap(agent: str, other: str, path: str, ago: float) -> dict:
    return ev("claim", agent, ago, key=None, body={"observation": "claim.overlap", "warnings": [{"paths": [path], "seat": other}]})


class TrendTests(unittest.TestCase):
    def test_an_overlap_warning_counts_as_an_overlap_and_reads_as_words(self) -> None:
        events = [ev("claim", "bob", 40, key="claim/bob/src/x.py", body="rename"), overlap("bob", "alice", "src/x.py", 40)]
        t = trends(events, NOW)
        self.assertEqual((t["claims"][-1], t["overlaps"][-1]), (1, 1))
        self.assertEqual(log_rows(events, NOW)[0][2:], ("overlap", "overlapped alice on src/x.py"))

    def test_a_malformed_overlap_record_is_read_not_raised(self) -> None:
        for warnings in (5, [{"seat": "x", "paths": 5}], [{"holder": "y", "paths": ["a.py"]}], ["junk"]):
            events = [ev("claim", "mallory", 10, key=None, body={"observation": "claim.overlap", "warnings": warnings})]
            trends(events, NOW)
            self.assertTrue(log_rows(events, NOW)[0][3].startswith("overlapped"))
        self.assertEqual(log_rows([ev("claim", "m", 10, key=None, body={"observation": "claim.overlap", "warnings": [{"holder": "y", "paths": ["a.py"]}]})], NOW)[0][3], "overlapped y on a.py")

    def test_read_overlaps_are_left_out_and_task_overlaps_count(self) -> None:
        events = [overlap("bob", "alice", "read:src/x.py", 40), ev("task.note", "carol", 40, overlaps=["src/y.py"])]
        self.assertEqual(sum(trends(events, NOW)["overlaps"]), 1)

    def test_a_finished_task_lands_and_a_failed_one_does_not(self) -> None:
        events = [ev("task.end", "alice", 30, status="completed"), ev("task.end", "bob", 30, status="failed")]
        self.assertEqual(sum(trends(events, NOW)["landed"]), 1)

    def test_counts_fall_in_their_minute_and_old_events_are_left_out(self) -> None:
        events = [
            ev("claim", "alice", 30, key="claim/alice/a.py", body="fix"),
            ev("claim", "alice", 90, key="ask/bob/alice-1", body="why?"),
            ev("claim", "bob", 95, key="handback/x", body="done"),
            ev("claim", "bob", 7200, key="claim/bob/b.py", body="old"),
        ]
        t = trends(events, NOW)
        self.assertEqual(t["claims"][-1], 1)
        self.assertEqual((t["asks"][-2], t["landed"][-2]), (1, 1))
        self.assertEqual(sum(t["claims"]), 1)

    def test_spark_scales_to_the_largest_and_shows_zero_as_blank(self) -> None:
        self.assertEqual(spark([0, 1, 8]), " ▁█")
        self.assertEqual(spark([0, 0]), "  ")


class LogTests(unittest.TestCase):
    ROWS = log_rows(
        [ev("claim", "alice", 60, key="claim/alice/src/a.py", body="fix the parser"), ev("msg", "bob", 30, to="alice", body="ping")],
        NOW,
    )

    def test_rows_are_newest_first_with_seat_and_kind_split_out(self) -> None:
        self.assertEqual([(r[1], r[2], r[3]) for r in self.ROWS], [("bob", "msg", "told alice: ping"), ("alice", "claim", "claimed src/a.py: fix the parser")])

    def test_filter_by_seat_kind_and_words(self) -> None:
        pick = lambda text: [r[1] for r in self.ROWS if matches(r, text)]  # noqa: E731
        self.assertEqual(pick("seat=al"), ["alice"])
        self.assertEqual(pick("kind=msg,ask"), ["bob"])
        self.assertEqual(pick("PARSER"), ["alice"])
        self.assertEqual(pick("seat=bob parser"), [])


class ScreenTests(unittest.TestCase):
    def world(self) -> World:
        snap = Snap(fleet="f", now=NOW, seq=9, daemon=True)
        snap.work = [Work("alice", "src/a.py", "fix", NOW - 5, True, ["bob"]), Work("bob", "src/a.py", "also", NOW - 9, True, ["alice"])]
        seats = [{"seat": s, "acted_s": 5, "behind": 0, "unread": 0, "owes": 0, "holds": 1, "card": {}, "parent": None, "harness": None, "closed": None, "stale": False} for s in ("alice", "bob")]
        log = [(NOW - i, "alice", "claim", f"line {i}") for i in range(50)]
        return World(snap, seats, trends([], NOW), log)

    def test_a_terminal_frame_fills_the_height_and_keeps_to_the_width(self) -> None:
        world = self.world()
        world.snap.work[0].intent = "修正 the parser 🚀"  # wide characters count two cells
        for width, height in ((100, 40), (60, 20), (40, 12), (20, 10), (10, 5), (100, 2), (100, 1)):
            lines = screen(world, View(), NOW, width=width, height=height).split("\n")
            self.assertEqual(len(lines), height, (width, height))
            self.assertTrue(all(sum(_w(c) for c in line) <= width for line in lines), (width, height))
            self.assertTrue(lines[-1].startswith("q quit"))
        self.assertEqual(screen(world, View(), NOW, width=100, height=0), "")

    def test_a_long_typed_filter_shows_its_end(self) -> None:
        footer = screen(self.world(), View(typing="x" * 200 + "END"), NOW, width=60, height=20).split("\n")[-1]
        self.assertIn("END_", footer)

    def test_overlap_and_filter_show_in_the_frame(self) -> None:
        text = screen(self.world(), View(filter="line 42"), NOW)
        self.assertIn("OVERLAP bob", text)
        self.assertIn("filter: line 42  (1 of 50)", text)
        self.assertIn("nothing matches", screen(self.world(), View(filter="zzz"), NOW))

    def test_keys_type_a_filter_and_esc_cancels(self) -> None:
        view = View()
        for data in ("f", "seat=al", "\x7f", "\r"):
            self.assertTrue(_key(view, data))
        self.assertEqual((view.filter, view.typing), ("seat=a", None))
        _key(view, "f")
        _key(view, "\x1b")
        self.assertEqual((view.filter, view.typing), ("seat=a", None))
        _key(view, "ta")
        self.assertEqual((view.flat, view.every), (True, True))
        self.assertFalse(_key(view, "q"))

    def test_function_keys_holding_a_q_do_not_quit(self) -> None:
        for seq in ("\x1bOQ", "\x1b[1;5Q", "\x1bOR", "\x1bc", "\x1b[F"):
            view = View()
            self.assertTrue(_key(view, seq), repr(seq))
            self.assertEqual(view, View())

    def test_a_very_long_seat_name_keeps_the_columns_on_screen(self) -> None:
        world = self.world()
        world.seats[0]["seat"] = world.snap.work[0].seat = "s" * 300
        world.log[0] = (NOW, "s" * 300, "claim", "line 0")
        text = screen(world, View(), NOW, width=100)
        self.assertEqual(text.count("holds 1"), 2)
        self.assertIn("src/a.py", text.split("HOLDS")[1].split("\n")[1])
        self.assertIn("line 0", text.split("LOG")[1])


class InputTests(unittest.TestCase):
    def test_seconds_refuses_what_would_break_the_screen(self) -> None:
        self.assertEqual(seconds("0.5"), 0.5)
        for bad in ("0", "inf", "nan", "-1", "4000", "soon"):
            with self.assertRaises(argparse.ArgumentTypeError):
                seconds(bad)

    def test_tail_reads_only_what_was_added_and_rereads_a_replaced_log(self) -> None:
        path = os.path.join(tempfile.mkdtemp(), "f", "log.jsonl")
        log = Log(path)
        for i in range(2):
            log.append(log.make("f", "claim", {"key": f"claim/a/{i}.py", "body": "go"}, agent="a"))
        tail = Tail(path)
        self.assertTrue(tail.read())
        self.assertFalse(tail.read())
        log.append(log.make("f", "claim", {"key": "claim/a/2.py", "body": "go"}, agent="a"))
        self.assertTrue(tail.read())
        self.assertEqual([e["seq"] for e in tail.events], [1, 2, 3])
        log.close()
        with open(path, "rb") as f:
            first = f.readline()
        os.replace(path + ".lease", path + ".lease.old")
        with open(path + ".new", "wb") as f:
            f.write(first)
        os.replace(path + ".new", path)
        self.assertTrue(tail.read())
        self.assertEqual([e["seq"] for e in tail.events], [1])


if __name__ == "__main__":
    unittest.main()

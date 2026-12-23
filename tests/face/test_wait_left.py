import json
import os
import tempfile
import unittest

from tz.cli.wake import ACTIVE_S, Mail, seat_state


def line(seq: int, kind: str, **body: object) -> str:
    return json.dumps({"v": 1, "seq": seq, "t": "2026-12-20T00:00:00Z", "fleet": "fx", "kind": kind, "task": None, "agent": body.get("agent"), "trace": None, "body": body}, separators=(",", ":"))


class WaitLeft(unittest.TestCase):
    def mail(self, *lines: str) -> Mail:
        fd, path = tempfile.mkstemp()
        self.addCleanup(os.remove, path)
        with os.fdopen(fd, "w") as f:
            f.write("".join(x + "\n" for x in lines))
        m = Mail("alice", path)
        m.refresh()
        return m

    def test_only_a_closed_seat_counts_as_left(self) -> None:
        joins = (line(1, "seat.join", seat="c1", agent="alice"), line(2, "seat.join", seat="c2", agent="bob"))
        self.assertEqual(self.mail(*joins).left(), [])
        lost = line(3, "seat.gone", seat="c2", agent="bob", why="exit")  # a daemon restart that bob's connection did not survive
        self.assertEqual(self.mail(*joins, lost).left(), [])
        closed = line(3, "seat.gone", seat="c2", agent="bob", why="left: done", closed=True, by="bob")
        self.assertEqual(self.mail(*joins, closed).left(), ["bob"])
        self.assertEqual(self.mail(*joins, closed, line(4, "seat.join", seat="c3", agent="bob", reopen=True)).left(), [])

    def test_a_seat_that_left_is_gone_whatever_became_of_its_earlier_connections(self) -> None:
        for why in ("replaced", "exit"):
            m = self.mail(line(1, "seat.join", seat="c1", agent="alice"), line(2, "seat.join", seat="c2", agent="bob"),
                          line(3, "seat.join", seat="c3", agent="bob"), line(4, "seat.gone", seat="c2", agent="bob", why=why),
                          line(5, "seat.gone", seat="c3", agent="bob", why="left: done", closed=True, by="bob"))
            self.assertEqual(m.left(), ["bob"], why)

    def test_this_seat_closed_by_choice_not_by_the_idle_close(self) -> None:
        join = line(1, "seat.join", seat="c1", agent="alice")
        when = 1797724800.0  # line's time, 2026-12-20T00:00:00Z
        self.assertIsNone(self.mail(join).closed)
        self.assertIsNone(self.mail(join, line(2, "seat.gone", seat="c1", agent="alice", why="exit")).closed)  # a lost connection
        idle = line(2, "seat.gone", seat="c1", agent="alice", why="closed by _tz: quiet 1h with no live claim", closed=True, by="_tz")
        self.assertIsNone(self.mail(join, idle).closed)  # the daemon's guess: a waiter still running says the session is there
        self.assertIsNone(self.mail(join, line(2, "seat.gone", seat="c2", agent="bob", why="left: done", closed=True, by="bob")).closed)
        left = line(2, "seat.gone", seat="c1", agent="alice", why="left: session ended (other)", closed=True, by="alice")
        self.assertEqual(self.mail(join, left).closed, (when, "left: session ended (other)"))
        shut = line(2, "seat.gone", seat="c1", agent="alice", why="closed by lead: stuck", closed=True, by="lead")
        self.assertEqual(self.mail(join, shut).closed, (when, "closed by lead: stuck"))
        self.assertIsNone(self.mail(join, left, line(3, "seat.join", seat="c2", agent="alice", reopen=True)).closed)  # back: open again


class SeatState(unittest.TestCase):
    def test_closed_active_or_quiet(self) -> None:
        self.assertEqual(seat_state(None, 0.0), "closed")
        self.assertEqual(seat_state({"name": "bob", "idle": 5.0, "closed": "left: done"}, 0.0), "closed")
        self.assertEqual(seat_state({"name": "bob", "idle": 5.0}, 0.0), "active")
        self.assertEqual(seat_state({"name": "bob", "idle": ACTIVE_S + 1}, 0.0), "quiet")
        self.assertEqual(seat_state({"name": "bob", "idle": 86400.0}, 0.0), "quiet")  # silence alone never makes it closed
        self.assertEqual(seat_state({"name": "bob", "phase": "gone"}, 100.0, heard=50.0), "active")  # a gone connection is no sign
        self.assertEqual(seat_state({"name": "bob"}, 5000.0), "quiet")


if __name__ == "__main__":
    unittest.main()

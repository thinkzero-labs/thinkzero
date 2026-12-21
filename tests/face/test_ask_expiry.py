"""Ask expiry: the sweep closes an ask the log shows is moot, says why, and leaves a live ask alone."""
from __future__ import annotations

import tempfile
import time
import unittest

from tz.core import Caller, Fleet
from tz.daemon.asks import GONE_MS, STALE_MS, moot
from tz.daemon.leases import sweep


def _now() -> int:
    return int(time.time() * 1000)


class AskExpiry(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _ask(self, fl: Fleet, frm: str, to: str, q: str) -> str:
        return fl.send(to, q, ask=True, record_ask=True, _caller=Caller(frm))["key"]

    def _open(self, fl: Fleet, key: str) -> bool:
        return any(c["active"] and c["key"] == key for c in fl.state.claims.claims.values())

    def test_a_live_ask_stays_open(self) -> None:
        with Fleet("ax1", home=self.tmp.name) as fl:
            fl.join("ada"), fl.join("bob")
            key = self._ask(fl, "ada", "bob", "which port?")
            self.assertEqual(sweep(fl, _now())["asks"], [])
            self.assertTrue(self._open(fl, key))

    def test_a_done_that_names_the_ask_closes_it(self) -> None:
        with Fleet("ax2", home=self.tmp.name) as fl:
            fl.join("ada"), fl.join("sam")
            key = self._ask(fl, "ada", "sam", "add credit for the rerun?")
            fl.publish({"kind": "evidence", "body": f"Reran the seeds myself, {key} is moot"}, key="done/ada", _caller=Caller("ada"))
            self.assertEqual(sweep(fl, _now())["asks"], [key])
            self.assertFalse(self._open(fl, key))
            handled = fl.state.claims.claims[fl.state.claims.by_board_key[(None, "handled/" + key)]]
            self.assertIn("answered in done/ada", handled["body"])
            self.assertEqual(fl.state.messages.owed("sam"), [])  # the asked seat owes nothing now
            told = fl.recv(_caller=Caller("ada"))
            self.assertIn(f"tz closed your ask {key}", told["body"])

    def test_a_done_from_someone_else_does_not_close_it(self) -> None:
        with Fleet("ax3", home=self.tmp.name) as fl:
            fl.join("ada"), fl.join("sam"), fl.join("cy")
            key = self._ask(fl, "ada", "sam", "push?")
            fl.publish({"kind": "evidence", "body": f"saw {key}"}, key="done/cy", _caller=Caller("cy"))
            self.assertEqual(sweep(fl, _now())["asks"], [])

    def test_an_ask_from_a_seat_whose_sessions_all_ended_closes(self) -> None:
        with Fleet("ax4", home=self.tmp.name) as fl:
            fl.join("ada"), fl.join("bob")
            key = self._ask(fl, "ada", "bob", "which port?")
            for sid, s in list(fl.state.seats.seats.items()):  # the session ended without tz leave, as when a laptop sleeps
                if s["agent"] == "ada":
                    fl._append("seat.gone", {"seat": sid, "agent": "ada", "why": "connection lost"}, agent="ada")
            self.assertTrue(self._open(fl, key))
            self.assertEqual(sweep(fl, _now() + 60_000)["asks"], [])  # it may only be asleep
            later = _now() + GONE_MS + 60_000
            self.assertEqual(moot(fl.state, later)[0][1], "ada left, so nobody reads the answer")
            self.assertEqual(sweep(fl, later)["asks"], [key])
            self.assertFalse(self._open(fl, key))

    def test_an_ask_nobody_answered_for_two_days_closes(self) -> None:
        with Fleet("ax5", home=self.tmp.name) as fl:
            fl.join("ada"), fl.join("bob")
            key = self._ask(fl, "ada", "bob", "which port?")
            self.assertEqual(sweep(fl, _now() + STALE_MS - 60_000)["asks"], [])
            self.assertEqual(sweep(fl, _now() + STALE_MS + 60_000)["asks"], [key])
            handled = fl.state.claims.claims[fl.state.claims.by_board_key[(None, "handled/" + key)]]
            self.assertIn("no reply in 2 days", handled["body"])


if __name__ == "__main__":
    unittest.main()

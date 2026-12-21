"""Ask expiry: the sweep closes an ask the log shows is moot, says why, and leaves a live ask alone."""
from __future__ import annotations

import tempfile
import time
import unittest

from tz.core import Caller, Fleet
from tz.daemon.asks import STALE_MS, moot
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

    def _ask_full(self, fl: Fleet, frm: str, to: str, q: str) -> dict:
        return fl.send(to, q, ask=True, record_ask=True, _caller=Caller(frm))

    def test_a_done_that_cites_the_ask_closes_it(self) -> None:
        with Fleet("ax2", home=self.tmp.name) as fl:
            fl.join("ada"), fl.join("sam")
            got = self._ask_full(fl, "ada", "sam", "add credit for the rerun?")
            key = got["key"]
            fl.publish({"kind": "evidence", "body": "Reran the seeds myself", "cites": [got["claim"]]}, key="done/ada", _caller=Caller("ada"))
            self.assertEqual(sweep(fl, _now())["asks"], [key])
            self.assertFalse(self._open(fl, key))
            handled = fl.state.claims.claims[fl.state.claims.by_board_key[(None, "handled/" + key)]]
            self.assertIn("answered in done/ada", handled["body"])
            self.assertEqual(fl.state.messages.owed("sam"), [])  # the asked seat owes nothing now
            told = fl.recv(_caller=Caller("ada"))
            self.assertIn(f"tz closed your ask {key}", told["body"])

    def test_naming_the_key_is_not_an_answer(self) -> None:
        with Fleet("ax6", home=self.tmp.name) as fl:
            fl.join("ada"), fl.join("sam")
            keys = [self._ask(fl, "ada", "sam", f"question {n}?") for n in range(11)]
            self.assertEqual(keys[0], "ask/sam/ada-1")
            fl.publish({"kind": "evidence", "body": "Still waiting on ask/sam/ada-1 and ask/sam/ada-11"}, key="handback/ada", _caller=Caller("ada"))
            self.assertEqual(sweep(fl, _now())["asks"], [])

    def test_a_cite_of_ask_11_does_not_close_ask_1(self) -> None:
        with Fleet("ax7", home=self.tmp.name) as fl:
            fl.join("ada"), fl.join("sam")
            got = [self._ask_full(fl, "ada", "sam", f"question {n}?") for n in range(11)]
            fl.publish({"kind": "evidence", "body": "done", "cites": [got[10]["message"]]}, key="done/sam", _caller=Caller("sam"))
            self.assertEqual(sweep(fl, _now())["asks"], [got[10]["key"]])

    def test_a_handback_that_cites_the_key_closes_it(self) -> None:
        with Fleet("ax9", home=self.tmp.name) as fl:
            fl.join("ada"), fl.join("sam")
            key = self._ask(fl, "ada", "sam", "rerun?")
            fl.publish({"kind": "evidence", "body": "reran", "cites": [key]}, key="handback/sam-rerun", _caller=Caller("sam"))
            self.assertEqual(sweep(fl, _now())["asks"], [key])

    def test_a_done_from_someone_else_does_not_close_it(self) -> None:
        with Fleet("ax3", home=self.tmp.name) as fl:
            fl.join("ada"), fl.join("sam"), fl.join("cy")
            got = self._ask_full(fl, "ada", "sam", "push?")
            fl.publish({"kind": "evidence", "body": "saw it", "cites": [got["claim"]]}, key="done/cy", _caller=Caller("cy"))
            self.assertEqual(sweep(fl, _now())["asks"], [])

    def test_a_lost_connection_keeps_the_ask(self) -> None:
        with Fleet("ax4", home=self.tmp.name) as fl:
            fl.join("ada"), fl.join("bob")
            key = self._ask(fl, "ada", "bob", "which port?")
            for sid, s in list(fl.state.seats.seats.items()):  # the connection dropped: ada may still be running
                if s["agent"] == "ada":
                    fl._append("seat.gone", {"seat": sid, "agent": "ada", "why": "connection lost"}, agent="ada")
            self.assertEqual(sweep(fl, _now() + 3 * 3_600_000)["asks"], [])
            self.assertTrue(self._open(fl, key))

    def test_many_closes_send_one_message(self) -> None:
        with Fleet("ax8", home=self.tmp.name) as fl:
            fl.join("ada"), fl.join("bob")
            keys = [self._ask(fl, "ada", "bob", f"q{n}?") for n in range(7)]
            self.assertEqual(sorted(sweep(fl, _now() + STALE_MS + 60_000)["asks"]), sorted(keys))
            mail = fl.recv(all=True, limit=50, _caller=Caller("ada"))
            mail = mail if isinstance(mail, list) else [mail]
            closes = [m for m in mail if m and "tz closed" in str(m.get("body"))]
            self.assertEqual(len(closes), 1)
            self.assertIn("tz closed 7 of your asks", closes[0]["body"])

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

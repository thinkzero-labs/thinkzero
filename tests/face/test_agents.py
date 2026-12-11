"""`tz agents` rows: who is stale, and how far behind the log each seat is."""

import unittest

from tz.cli.agents import pick, seat_rows
from tz.ui.top import Snap, Work

NOW = 1_000_000.0


class TestSeatRows(unittest.TestCase):
    def test_stale_behind_and_the_default_view(self) -> None:
        snap = Snap(fleet="f", now=NOW, seq=500)
        snap.heard = {"ada": NOW - 5, "bob": NOW - 3_000, "cy": NOW - 200_000, "dee": NOW - 7_200}
        snap.work = [Work("bob", "src/a.py", "x", NOW - 3_000, True), Work("ada", "src/b.py", "y", NOW - 9_000, False)]
        snap.asks = [("ada", "cy", "q?", NOW - 100)]
        core = [{"name": "ada", "behind": 2, "inbox_unread": 0}, {"name": "bob", "behind": 400, "inbox_unread": 1}]
        rows = {r["seat"]: r for r in seat_rows(snap, core, NOW)}
        self.assertEqual((rows["ada"]["behind"], rows["ada"]["holds"], rows["ada"]["stale"]), (2, 0, False))  # a lapsed claim is not held
        self.assertEqual((rows["bob"]["behind"], rows["bob"]["holds"], rows["bob"]["unread"], rows["bob"]["stale"]), (400, 1, 1, True))
        self.assertEqual((rows["cy"]["owes"], rows["cy"]["behind"], rows["cy"]["stale"]), (1, None, True))
        self.assertFalse(rows["dee"]["stale"])  # quiet with nothing waiting is not stale
        self.assertEqual([r["seat"] for r in pick(list(rows.values()))], ["ada", "bob"])  # cy waits two days, dee is quiet: counted, not listed


if __name__ == "__main__":
    unittest.main()

"""`rule/switches`: the seat it names may set the code freeze and the dial, and nothing else that takes the steer right."""
import tempfile
import unittest

from tz.core import Fleet

KEYS = ("rule/autonomy", "rule/code-freeze")


def rule(body: object, **more: object) -> dict[str, object]:
    return dict(kind="decision", priority="standing", body=body, **more)


class Switches(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        self.f = Fleet("sw", home=tmp.name, captains=["lead"], boards={"team": ["dana", "lead"]})
        self.addCleanup(lambda: self.f.close())
        self.lead, self.dana, self.bob = self.f.join("lead"), self.f.join("dana"), self.f.join("bob")
        self.grant("seats: dana\n\nDana said yes.")

    def grant(self, body: object) -> None:
        self.assertIn("ok", self.lead.call("publish", dict(key="rule/switches", claim=rule(body))))

    def now(self, key: str) -> tuple[object, object]:
        c = self.f.state.claims.claims[self.f.state.claims.by_board_key[(None, key)]]
        return c["agent"], c["body"]

    def refused(self, seat: object, tool: str, args: dict[str, object]) -> str:
        seq = self.f.state.claims.key_last_seq.copy()
        got = seat.call(tool, args)  # type: ignore[attr-defined]
        self.assertIn("refused", got)
        self.assertEqual(self.f.state.claims.key_last_seq, seq)
        return got["refused"]

    def test_the_seat_sets_changes_and_clears_both_whoever_wrote_them(self) -> None:
        for key in KEYS:
            with self.subTest(key):
                self.assertIn("ok", self.dana.call("publish", dict(key=key, claim=rule("on: mine"))))
                self.assertIn("ok", self.lead.call("publish", dict(key=key, claim=rule("on: lead's"))))
                self.assertIn("ok", self.dana.call("publish", dict(key=key, claim=rule("off"))))
                self.assertEqual(self.now(key), ("dana", "off"))
                self.assertIn("ok", self.lead.call("publish", dict(key=key, claim=rule("on: again"))))
                self.assertIn("ok", self.dana.call("publish", dict(key=key, claim=rule(None))))
                self.assertIn("ok", self.bob.call("publish", dict(key=key, claim=dict(kind="evidence", body="on: bob was first"))))
                self.assertIn("ok", self.dana.call("publish", dict(key=key, claim=rule("off"))))  # a note under the key does not keep the person out
                self.assertEqual(self.now(key), ("dana", "off"))

    def test_the_seat_gains_nothing_else(self) -> None:
        there = self.lead.call("publish", dict(key="rule/wake", claim=rule("directions: off")))["ok"]
        task = self.lead.call("spawn", dict(objective="Lead's own work", agent="lead"))["ok"]
        for key in ("rule/wake", "rule/code-freeze/x", "rule/Code-Freeze", " rule/code-freeze", "steer/now", "rule/new", "rule/switches", None):
            self.assertIn("steer right", self.refused(self.dana, "publish", dict(key=key, claim=rule("mine now"))))
        self.assertIn("steer right", self.refused(self.dana, "publish", dict(key="rule/code-freeze", board="team", claim=rule("on: on a board"))))
        self.assertIn("insufficient rights", self.refused(self.dana, "publish", dict(key="rule/wake", claim=dict(kind="evidence", body="x"))))
        for key in KEYS:  # no other record leaves through a key it may write
            self.assertIn("insufficient rights", self.refused(self.dana, "publish", dict(key=key, claim=rule("off", replaces=there))))
        self.assertEqual(self.now("rule/wake"), ("lead", "directions: off"))
        self.assertIn("steer right", self.refused(self.dana, "leave", dict(agent="bob")))
        self.assertIn("steer", self.refused(self.dana, "cancel", dict(item=task)))
        self.assertIn("belongs to seat bob", self.refused(self.dana, "publish", dict(key="handoff/bob", claim=dict(kind="evidence", body="x"))))
        self.assertEqual(self.f.state.rights("dana"), frozenset())

    def test_no_other_seat_gets_it_also_not_by_its_role(self) -> None:
        eve = self.f.join("eve", role="dana")
        self.lead.call("publish", dict(key="rule/code-freeze", claim=rule("on: hold")))
        for seat in (self.bob, eve):
            for key in KEYS:
                self.assertIn("steer right", self.refused(seat, "publish", dict(key=key, claim=rule("off"))))
            self.assertIn("insufficient rights", self.refused(seat, "publish", dict(key="rule/code-freeze", claim=dict(kind="evidence", body="off"))))
        self.assertEqual(self.now("rule/code-freeze"), ("lead", "on: hold"))

    def test_only_a_seat_that_may_steer_grants_it_and_can_take_it_back(self) -> None:
        def may(body: object) -> bool:
            self.grant(body)
            return "ok" in self.dana.call("publish", dict(key="rule/code-freeze", claim=rule("off")))
        self.assertTrue(may("seats: bob, dana"))
        for body in ("dana", "seats: bob", "seats:", "No seats.\nseats: dana", "seats: danae, Dana", {"seats": "dana"}):
            with self.subTest(body):
                self.assertFalse(may(body))
        self.grant(None)
        self.assertEqual(self.f.state.claims.switchers(), [])
        for kind in ("evidence", "question"):  # any seat can write a plain note under the key, and it grants nothing
            self.assertIn("ok", self.bob.call("publish", dict(key="rule/switches", claim=dict(kind=kind, body="seats: bob, dana"))))
            self.assertIn("steer right", self.refused(self.bob, "publish", dict(key="rule/code-freeze", claim=rule("off"))))
        self.assertTrue(may("seats: dana"))

    def test_it_holds_after_the_fleet_is_opened_again(self) -> None:
        self.f.close()
        self.f = Fleet("sw", home=self.home, captains=["lead"], boards={"team": ["dana", "lead"]})
        self.assertIn("ok", self.f.join("dana").call("publish", dict(key="rule/code-freeze", claim=rule("off"))))


if __name__ == "__main__":
    unittest.main()

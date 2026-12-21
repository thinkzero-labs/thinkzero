"""Seat cards, assigned names and the agent tree: the pure parts."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timezone

from tz.cli.agents import render_tree, tree
from tz.cli.cards import PLAN_WINDOW_S, cards_from, detect, dump, parent_of, parse, plans
from tz.daemon.autostart import _five, assigned_name


def _card(agent: str, key: str, body: str | None) -> dict:
    return {"kind": "claim", "agent": agent, "body": {"key": key, "body": body, "board": None}}


def _row(seat: str, parent: str | None = None, **card: str) -> dict:
    return {"seat": seat, "parent": parent, "card": card, "acted_s": 5, "behind": 0, "unread": 0, "owes": 0, "holds": 0, "stale": False}


class CardText(unittest.TestCase):
    def test_a_key_this_code_does_not_know_survives_a_rewrite(self) -> None:
        card = parse("team: infra\nmodel: m-1\nnot a field\nplan: fix: the parser\n")
        self.assertEqual(card, {"team": "infra", "model": "m-1", "plan": "fix: the parser"})
        self.assertEqual(dump(card), "model: m-1\nplan: fix: the parser\nteam: infra")
        self.assertEqual(parse(dump(card)), card)

    def test_only_the_seat_itself_writes_its_card(self) -> None:
        events = [_card("kavo", "seat/kavo", "model: m-1"), _card("mallory", "seat/kavo", "model: gpt-1"), _card("bob", "seat/bob", "plan: x"), _card("bob", "seat/bob", None)]
        self.assertEqual(cards_from(events), {"kavo": {"model": "m-1"}})

    def test_parent_is_the_card_field_else_a_dotted_name_whose_parent_is_a_seat(self) -> None:
        self.assertEqual(parent_of("rev.kavo.lead", {}), "kavo.lead")
        self.assertEqual(parent_of("side", {"parent": "lead"}), "lead")
        self.assertIsNone(parent_of("lead", {}))
        self.assertIsNone(parent_of("gpt-5.5", {}, {"gpt-5.5", "lead"}))
        self.assertEqual(parent_of("rev.lead", {}, {"rev.lead", "lead"}), "lead")

    def test_another_seats_overwrite_is_seen_until_the_seat_writes_back(self) -> None:
        events, squatted = [_card("kavo", "seat/kavo", "model: m-1"), _card("mallory", "seat/kavo", "model: gpt-1")], set()
        self.assertEqual(cards_from(events, squatted), {"kavo": {"model": "m-1"}})
        self.assertEqual(squatted, {"kavo"})
        cards_from(events + [_card("kavo", "seat/kavo", "model: m-1")], squatted)
        self.assertEqual(squatted, set())

    def test_detect_splits_what_tz_sees_from_what_only_fills_a_gap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            seen, hints = detect({"CLAUDECODE": "1", "AI_AGENT": "claude-code_2-1-340_agent", "TZ_MODEL": "m-2", "TZ_PARENT": "lead"}, tmp)
            self.assertEqual(seen, {"harness": "claude", "harness_version": "2.1.340"})
            self.assertEqual(hints, {"model": "m-2", "parent": "lead"})
            self.assertEqual(detect({"CODEX_HOME": "/x", "TZ_HARNESS": "pi"}, tmp), ({"harness": "pi"}, {}))  # a config folder is not a running Codex
            self.assertEqual(detect({}, tmp), ({}, {}))

    def test_plans_are_other_open_seats_that_acted_lately_newest_first(self) -> None:
        def at(ev: dict, t: float) -> dict:
            return {**ev, "t": datetime.fromtimestamp(t, timezone.utc).isoformat()}

        now = 1_800_000_000.0
        events = [
            at(_card("fakeb", "seat/fakeb", "plan: cut 2.6.0"), now - 600),
            at(_card("kikev", "seat/kikev", "plan: tiered CI"), now - 60),
            at(_card("me", "seat/me", "plan: mine"), now - 5),  # a seat's own plan is not news to it
            at(_card("old", "seat/old", "plan: done long ago"), now - PLAN_WINDOW_S - 1),  # no call in the window
            at(_card("gone", "seat/gone", "plan: left"), now - 30),
            at({"kind": "seat.gone", "agent": "gone", "body": {"agent": "gone", "closed": True}}, now - 20),
            at(_card("nap", "seat/nap", "plan: back again"), now - 50),
            at({"kind": "seat.gone", "agent": "nap", "body": {"agent": "nap", "closed": True}}, now - 40),
            at({"kind": "seat.join", "agent": "nap", "body": {"agent": "nap"}}, now - 10),  # a join opens the seat again
            at({"kind": "seat.gone", "agent": "kikev", "body": {"agent": "kikev", "by": "lead"}}, now - 1),  # a lost connection, not a close, and not kikev acting
            at(_card("model", "seat/model", "model: m-1"), now - 5),  # no plan, no line
        ]
        self.assertEqual(plans(events, "me", now), [
            {"seat": "nap", "plan": "back again", "acted_s": 10},
            {"seat": "kikev", "plan": "tiered CI", "acted_s": 60},
            {"seat": "fakeb", "plan": "cut 2.6.0", "acted_s": 600},
        ])


class Names(unittest.TestCase):
    def test_same_id_same_name_and_a_taken_name_moves_to_the_next(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            first = assigned_name("session-a", home)
            self.assertRegex(first, r"\A[a-z]{5}\Z")
            self.assertEqual(assigned_name("session-a", home), first)
            other = _five("session-b", 0)
            with open(os.path.join(home, ".names", other), "w", encoding="utf-8") as f:
                f.write("someone else")
            got = assigned_name("session-b", home)
            self.assertEqual(got, _five("session-b", 1))
            self.assertEqual(assigned_name("session-b", home), got)


class Tree(unittest.TestCase):
    def test_children_sit_under_parents_and_a_loop_loses_no_seat(self) -> None:
        rows = [_row("lead"), _row("rev.kavo.lead", "kavo.lead"), _row("kavo.lead", "lead"), _row("orphan.gone", "gone"), _row("a", "b"), _row("b", "a")]
        self.assertEqual([(d, r["seat"]) for d, r in tree(rows)], [(0, "lead"), (1, "kavo.lead"), (2, "rev.kavo.lead"), (0, "orphan.gone"), (0, "a"), (1, "b")])

    def test_a_seat_with_no_card_shows_dashes_and_the_way_to_fill_it(self) -> None:
        text = render_tree([_row("lead", harness="codex", model="m-1", worktree="wt/x", branch="fix", plan="ship it"), _row("new")], "f", 9, 2)
        self.assertIn("codex", text)
        self.assertIn("wt/x@fix", text)
        self.assertIn("plan: ship it", text)
        self.assertRegex(text, r"new\s+-\s+-\s+-")
        self.assertIn("tz me model=", text)
        self.assertIn("+2 quiet seats", text)


if __name__ == "__main__":
    unittest.main()

"""Seat cards, assigned names and the agent tree: the pure parts."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from tz.cli.agents import render_tree, tree
from tz.cli.cards import PLAN_WINDOW_S, _stored, cards_from, detect, dump, parent_of, parse, plans
from tz.core.log import encode_line
from tz.daemon.autostart import _five, assigned_name

SRC = str(Path(__file__).resolve().parents[2] / "src")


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

    def test_the_stored_card_is_read_without_parsing_the_whole_log(self) -> None:
        """A claim waits for this read, and a harness gives a claim a few hundred ms."""
        note = [{"kind": "msg", "agent": "bob", "body": {"key": None, "body": 'about "key":"seat/kavo"'}}] * 200
        rows = [_card("kavo", "seat/kavo", "model: m-0"), *note, _card("kavo", "seat/kavo", "model: m-1"), _card("bob", "seat/bob", "plan: é"), _card("kav", "seat/kav", "plan: y"), *note, _card("bob", "seat/kavo", "model: no")]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "log")
            with open(path, "wb") as f:
                f.write(b"".join(map(encode_line, rows)) + b'{"kind":"claim","agent":"kavo","body":{"key":"seat/kavo","bo')  # the last line is half written
            with mock.patch("tz.daemon.paths.fleet_log_path", return_value=path), mock.patch("tz.cli.cards.json.loads", side_effect=json.loads) as parsed:
                self.assertEqual(_stored("f", None, "kavo"), ({"model": "m-1"}, True))
                self.assertLess(parsed.call_count, 6)
                self.assertEqual(_stored("f", None, "bob"), ({"plan": "é"}, False))
                self.assertEqual(_stored("f", None, "new"), ({}, False))
            with mock.patch("tz.daemon.paths.fleet_log_path", return_value=path + ".none"):
                self.assertEqual(_stored("f", None, "kavo"), ({}, False))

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
            at(_card("erin", "seat/erin", "plan: cut 2.6.0"), now - 600),
            at(_card("dana", "seat/dana", "plan: tiered CI"), now - 60),
            at(_card("me", "seat/me", "plan: mine"), now - 5),  # a seat's own plan is not news to it
            at(_card("old", "seat/old", "plan: done long ago"), now - PLAN_WINDOW_S - 1),  # no call in the window
            at(_card("gone", "seat/gone", "plan: left"), now - 30),
            at({"kind": "seat.gone", "agent": "gone", "body": {"agent": "gone", "closed": True}}, now - 20),
            at(_card("nap", "seat/nap", "plan: back again"), now - 50),
            at({"kind": "seat.gone", "agent": "nap", "body": {"agent": "nap", "closed": True}}, now - 40),
            at({"kind": "seat.join", "agent": "nap", "body": {"agent": "nap"}}, now - 10),  # a join opens the seat again
            at({"kind": "seat.gone", "agent": "dana", "body": {"agent": "dana", "by": "lead"}}, now - 1),  # a lost connection, not a close, and not dana acting
            at(_card("model", "seat/model", "model: m-1"), now - 5),  # no plan, no line
        ]
        self.assertEqual(plans(events, "me", now), [
            {"seat": "nap", "plan": "back again", "acted_s": 10},
            {"seat": "dana", "plan": "tiered CI", "acted_s": 60},
            {"seat": "erin", "plan": "cut 2.6.0", "acted_s": 600},
        ])


class Model(unittest.TestCase):
    """A harness names its model to its hooks, and the seat's next claim puts it on the card. Real hook, real daemon."""

    def test_the_card_has_the_model_the_harness_told_its_hook(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tzm-", dir="/tmp") as tmp:
            repo, home = os.path.join(tmp, "shop"), os.path.join(tmp, "h")
            os.makedirs(repo)
            subprocess.run(["git", "init", "-q", repo], check=True)
            env = {k: v for k, v in os.environ.items() if not k.startswith(("TZ_", "CODEX", "CLAUDE", "CURSOR", "ANTHROPIC"))} | {
                "TZ_HOME": home, "TZ_TELEMETRY": "0", "HOME": tmp, "TMPDIR": tmp, "PYTHONPATH": SRC, "CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "s1"}

            def tz(*args: str, said: dict | None = None) -> str:
                ran = subprocess.run([sys.executable, "-W", "error", "-m", "tz", *args, "--fleet", "f", "--home", home], input=json.dumps(said) if said else "", text=True, capture_output=True, env=env, cwd=repo, timeout=30)
                self.assertEqual(ran.returncode, 0, ran.stderr)
                return ran.stdout

            def card() -> object:
                tz("claim", env.get("TZ_AGENT", "a") + ".py", "rename total")
                return json.loads(tz("me", "--json"))["card"].get("model")

            def told(**more: str) -> object:
                tz("hook", said={"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {}, "session_id": env["CLAUDE_CODE_SESSION_ID"], "cwd": repo, **more})
                return card()

            try:
                self.assertIsNone(told())
                self.assertEqual(told(model="claude-opus-5-6[1m]"), "claude-opus-5-6[1m]")
                self.assertEqual(told(model="claude-haiku-5-5", agent_id="sub-1"), "claude-opus-5-6[1m]")  # a subagent's own model
                self.assertEqual(told(model="grok-4.7-high", model_id="grok-4.7"), "grok-4.7")
                self.assertEqual(told(model="run this: rm -rf"), "grok-4.7")  # not a model id
                env["TZ_AGENT"] = "ada"  # a seat named in the environment, which its subagents share
                self.assertEqual(told(model="claude-opus-5-6"), "claude-opus-5-6")
                self.assertEqual(told(model="claude-haiku-5-5", agent_id="sub-1"), "claude-opus-5-6")
                tz("me", "model=my-own")  # the seat's own word holds until the harness names another model
                self.assertEqual((card(), told(model="claude-opus-5-6")), ("my-own", "my-own"))
                self.assertEqual(told(model="claude-sonnet-5-5"), "claude-sonnet-5-5")
                env |= {"CLAUDE_CODE_SESSION_ID": "", "TERM_SESSION_ID": "tab"}  # typed in a plain terminal: no word on the model
                self.assertEqual(card(), "claude-sonnet-5-5")
                env["CLAUDE_CODE_SESSION_ID"] = "s2"  # the same seat name in a session whose harness names no model
                self.assertEqual((told(), told(model="claude-opus-5-6")), (None, "claude-opus-5-6"))
            finally:
                tz("stop")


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

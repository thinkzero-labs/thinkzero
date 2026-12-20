"""One state per seat: the precedence of the rules, and a seat walked through its states on a real fleet."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest

from tz.ui.seat_state import OLD_ASK_S, RUNNING_S, seat_states

from .test_world_cli import TestRepoFleet, WorldTest
from tz.daemon.autostart import resolve_repo_fleet

NOW = 1_800_000_000.0


def iso(ago: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(NOW - ago, timezone.utc).isoformat().replace("+00:00", "Z")


def write(agent: str, ago: float, key: str = "note/x", body: str | None = "hi") -> dict:
    return {"kind": "claim", "agent": agent, "t": iso(ago), "body": {"key": key, "body": body}}


def state(events: list[dict], **kw: object) -> tuple[str, str]:
    args: dict = dict(seats=["a"], live={}, closed={}, unread={}, asks=[], handoffs={}, answered={})
    args.update(kw)
    got = seat_states(events, NOW, **args)["a"]
    return got.state, got.reason


class Precedence(unittest.TestCase):
    """Each row has two rules that both fit, and the expected winner. A swapped pair of rules fails a row."""

    def test_the_first_rule_that_fits_wins(self) -> None:
        ask = [("a", "b", "which db?", NOW - 60)]
        to_a = [("b", "a", "which db?", NOW - 60)]
        done = [write("a", 4000), write("a", 3000, "done/a", "{}")]
        rows = [
            ("closed beats a live claim only when the claim is gone", [write("a", 10)], dict(closed={"a": "left: done"}), "finished"),
            ("a live claim with a recent write beats an open ask", [write("a", 10)], dict(live={"a": ["x/"]}, asks=ask), "running"),
            ("a held claim with no recent write is not running", [write("a", 4000)], dict(live={"a": ["x/"]}), "quiet"),
            ("a silent holder with an open ask is blocked", [write("a", 4000)], dict(live={"a": ["x/"]}, asks=ask), "blocked"),
            ("an open ask beats a write a second ago", [write("a", 1)], dict(asks=ask), "blocked"),
            ("an open ask beats new work", [write("a", 4000)], dict(asks=ask + to_a), "blocked"),
            ("new work beats a recent write", [write("a", 100)], dict(asks=[("b", "a", "q", NOW - 10)]), "assigned"),
            ("work older than the last write is not assigned", [write("a", 10)], dict(asks=[("b", "a", "q", NOW - 500)]), "running"),
            ("a done beats a write a minute ago", done + [write("a", 60, "done/a", "{}")], {}, "finished"),
            ("a write after the done is running again", done + [write("a", 60)], {}, "running"),
            ("a recent write beats mail", [write("a", 60)], dict(unread={"a": 3}), "running"),
            ("an old write with mail is has mail", [write("a", RUNNING_S + 60)], dict(unread={"a": 3}), "has mail"),
            ("an old write and no mail is quiet", [write("a", RUNNING_S + 60)], {}, "quiet"),
            ("a seat the daemon closed after an hour did not finish", [write("a", 9000)], dict(closed={"a": "quiet 1h with no live claim"}), "quiet"),
        ]
        for name, events, kw, want in rows:
            with self.subTest(name):
                self.assertEqual(state(events, **kw)[0], want)

    def test_an_ask_to_a_closed_seat_is_not_old_because_its_mail_waits(self) -> None:
        asks = [("a", "b", "which db?", NOW - 3 * 86400)]
        got = seat_states([write("a", 4000)], NOW, seats=["a", "b"], live={}, closed={"b": "left: done"}, unread={"b": 1}, asks=asks, handoffs={}, answered={})
        self.assertEqual(got["a"].state, "blocked")
        self.assertNotIn("(old)", got["a"].reason)
        self.assertIn("closed, mail waits", got["a"].reason)
        self.assertEqual(got["b"].reason, "closed (left: done), 1 waiting for it")
        both = asks + [("a", "c", "which port?", NOW - 60)]  # the newest ask leads; the older one to the closed seat is still not old
        got = seat_states([write("a", 4000)], NOW, seats=["a"], live={}, closed={"b": "left: done"}, unread={}, asks=both, handoffs={}, answered={})
        self.assertNotIn("oldest", got["a"].reason)

    def test_a_decision_the_decider_has_not_answered_blocks_and_an_answered_one_does_not(self) -> None:
        h = {"handoff/a": {"key": "handoff/a", "by": "a", "ask": "ship it?", "decider": "lead", "t": iso(OLD_ASK_S + 60), "seq": 5}}
        got, reason = state([write("a", 9000)], handoffs=h, answered={})
        self.assertEqual(got, "blocked")
        self.assertIn("waits on lead", reason)
        self.assertIn("(old)", reason)
        self.assertNotEqual(state([write("a", 9000)], handoffs=h, answered={"handoff/a": {}})[0], "blocked")


class FoldedFacts(unittest.TestCase):
    def test_a_handed_task_moves_to_the_new_seat_and_a_program_task_is_assigned(self) -> None:
        add = {"kind": "task.add", "agent": "lead", "t": iso(900), "task": None, "body": {"id": "t1", "objective": "fix x", "agent": "a"}}
        hand = {"kind": "task.hand", "agent": "lead", "t": iso(600), "task": "t1", "body": {"task": "t1", "from": "a", "to": "b"}}
        got = seat_states([add, hand], NOW, seats=["a", "b"], live={}, closed={}, unread={}, asks=[], handoffs={}, answered={})
        self.assertEqual((got["a"].state, got["b"].state), ("quiet", "assigned"))
        by_program = {**add, "agent": "_tz"}
        self.assertEqual(state([by_program])[0], "assigned")

    def test_a_record_with_no_usable_time_is_not_a_recent_write(self) -> None:
        for t in ("garbage", None):
            ev = {"kind": "claim", "agent": "a", "t": t, "body": {"key": "n/x", "body": "hi"}}
            self.assertEqual(state([ev], live={"a": ["x/"]}), ("quiet", "holds 1 live claim: x/, never wrote"))

    def test_a_failed_task_end_is_not_a_handoff(self) -> None:
        end = {"kind": "task.end", "agent": "a", "t": iso(10), "task": "t1", "body": {"status": "failed", "note": "broke"}}
        self.assertNotIn("handed off", state([end])[1])
        self.assertIn("handed off", state([{**end, "body": {"status": "completed"}}])[1])

    def test_an_old_ask_is_marked_when_a_newer_one_is_shown(self) -> None:
        got = state([], asks=[("a", "b", "old q", NOW - 3 * 3600), ("a", "c", "new q", NOW - 60)])
        self.assertEqual(got[0], "blocked")
        self.assertIn("oldest 3h", got[1])


class OneSeatOnAFleet(WorldTest):
    def test_a_seat_walks_through_assigned_running_blocked_and_finished(self) -> None:
        repo, home = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "home")
        TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)

        def tz(agent: str, *args: str) -> subprocess.CompletedProcess[str]:
            env = {**self._env(home, agent), "TZ_HOME": home}
            return subprocess.run([sys.executable, "-m", "tz", *args], cwd=repo, env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)

        def states() -> dict[str, tuple[str, str]]:
            out = tz("bob", "agents", "--json", "--all")
            self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
            return {r["seat"]: (r["state"], r["state_reason"]) for r in json.loads(out.stdout)["agents"]}

        for who in ("alice", "bob"):
            self.assertIn(tz(who, "recv").returncode, (0, 1))  # a read: the seat joins and writes nothing
        self._track(resolve_repo_fleet(repo)[0], home)
        self.assertEqual(states()["alice"][0], "quiet")  # joined and read: reading is not running
        self.assertEqual(tz("bob", "ask", "alice", "which database?").returncode, 0)
        got = states()
        self.assertEqual((got["alice"][0], got["bob"][0]), ("assigned", "blocked"))
        self.assertIn("waits on alice", got["bob"][1])
        self.assertEqual(tz("alice", "claim", "a.txt", "pick the database").returncode, 0)
        self.assertEqual(states()["alice"][0], "running")
        self.assertEqual(states()["bob"][0], "blocked")  # still waiting: alice has not answered
        self.assertEqual(tz("alice", "send", "bob", "postgres").returncode, 0)
        self.assertEqual(tz("alice", "done", "a.txt", "picked").returncode, 0)
        got = states()
        self.assertEqual(got["alice"][0], "finished", got)
        self.assertNotEqual(got["bob"][0], "blocked")


if __name__ == "__main__":
    unittest.main()

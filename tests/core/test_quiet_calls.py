"""A call that tells nothing and acks nothing writes no record. The log still replays to the live state, and news still arrives."""

from __future__ import annotations

import tempfile
import unittest
from unittest import mock

from tz.core import Fleet
from tz.core import fleet as fleet_mod
from tz.core.fleet import State
from tz.core.log import read_log


class QuietCalls(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.f = Fleet("qq", home=self.tmp.name)
        self.a, self.b = self.f.join("a"), self.f.join("b")

    def tearDown(self) -> None:
        self.f.close()
        self.tmp.cleanup()

    def calls(self) -> list[dict]:
        return [ev["body"] for ev in read_log(self.f.log.path)[0] if ev["kind"] == "call" and ev["agent"] == "a"]

    def test_reads_that_tell_nothing_leave_no_record_and_replay_matches(self) -> None:
        self.a.call("find", {"query": "x"})  # first call: always written
        before = len(self.calls())
        for _ in range(20):
            self.a.call("find", {"query": "x"})
        self.assertEqual(len(self.calls()), before)
        self.assertEqual(State.from_log("qq", self.f.log.path), self.f.state)

    def test_news_after_quiet_calls_is_told_once_and_written(self) -> None:
        self.a.call("find", {})
        for _ in range(5):
            self.a.call("find", {})
        self.b.call("publish", {"key": "contract/x", "claim": {"kind": "evidence", "priority": "high", "body": "x"}})
        got = self.a.call("find", {})
        self.assertEqual([n["kind"] for n in got.get("news", [])], ["claim"])
        self.assertTrue(self.calls()[-1]["told_state"])  # the call that told something is on the log
        again = self.a.call("find", {})  # acks it: written, and nothing told twice
        self.assertNotIn("news", again)
        self.assertEqual(self.calls()[-1]["told_state"], [])
        self.assertEqual(State.from_log("qq", self.f.log.path), self.f.state)

    def test_a_beat_writes_quiet_calls_in_order(self) -> None:
        self.a.call("find", {})
        for tool in ("find", "find", "resources", "find"):
            self.a.call(tool, {})
        with mock.patch.object(fleet_mod, "QUIET_BEAT_S", 0.0):
            self.a.call("tasks", {})
        self.assertEqual(self.calls()[-1].get("quiet"), [["find", 2], ["resources", 1], ["find", 1]])
        self.assertEqual(self.f.state.seats.agents["a"]["calls"], 6)
        self.assertEqual(State.from_log("qq", self.f.log.path).seats.agents["a"]["calls"], 6)

    def test_acts_are_always_written(self) -> None:
        self.a.call("find", {})
        before = len(self.calls())
        self.a.call("send", {"to": "b", "body": "hi"})
        self.assertEqual(len(self.calls()), before + 1)

    def test_trajectories_still_list_every_call(self) -> None:
        from tz.integrations.verifiers import export_grpo_trajectories

        self.a.call("find", {})
        for _ in range(3):
            self.a.call("find", {})
        with mock.patch.object(fleet_mod, "QUIET_BEAT_S", 0.0):
            self.a.call("tasks", {})
        self.f.close()
        (tr,) = [t for t in export_grpo_trajectories(self.f.log.path, reward=1.0, rho=0.0, budget=100_000) if t["agent"] == "a"]
        self.assertEqual([c["tool"] for c in tr["calls"]], ["find", "find", "find", "find", "tasks"])


if __name__ == "__main__":
    unittest.main()

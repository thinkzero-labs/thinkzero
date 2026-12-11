"""Decentralized coordination credit and frontier RL trace export."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

from tz.core.log import encode_line
from tz.integrations.verifiers import compute_decentralized_credits, export_frontier_traces


def _stamp(offset: int) -> str:
    hour, rem = divmod(offset, 3600)
    minute, second = divmod(rem, 60)
    return f"2026-12-07T{hour:02d}:{minute:02d}:{second:02d}.000Z"


def _ev(seq: int, fleet: str, kind: str, agent: str, body: dict, task: str | None = None, off: int | None = None) -> dict:
    return {
        "v": 2, "seq": seq, "t": _stamp(seq if off is None else off), "fleet": fleet, "kind": kind,
        "task": task, "agent": agent, "trace": None, "body": body,
    }


class _Log:
    def __init__(self, fleet: str) -> None:
        self.fleet, self.events = fleet, []

    def add(self, kind: str, agent: str, body: dict, task: str | None = None, off: int | None = None) -> int:
        seq = len(self.events) + 1
        self.events.append(_ev(seq, self.fleet, kind, agent, body, task=task, off=off))
        return seq

    def call(self, agent: str, seat: str, tool: str, told: list | None = None) -> int:
        return self.add("call", agent, {
            "seat": seat, "tool": tool, "ok": True, "state_receipt": 0, "inbox_receipt": 0,
            "told_state": [] if told is None else told, "told_inbox": [], "complete_state": True, "scanned_to": 0,
        })


def _dump(dirpath: str, events: list[dict]) -> str:
    path = os.path.join(dirpath, "log.jsonl")
    with open(path, "wb") as handle:
        for ev in events:
            handle.write(encode_line(ev))
    return path


def _join(log: _Log, agent: str, seat: str, off: int | None = None) -> None:
    log.add("seat.join", agent, {"seat": seat, "agent": agent, "role": "worker"}, off=off)


class TestDecentralizedCredits(unittest.TestCase):
    def test_failing_episode_cannot_farm_positive_reward(self) -> None:
        log = _Log("farm")
        log.add("fleet.open", "coach", {"salt": "x"})
        _join(log, "ada", "s1")
        _join(log, "bea", "s2")
        published = []
        for i in range(20):
            seq = log.add("claim", "ada", {
                "id": f"c{i}", "kind": "evidence", "priority": "low", "key": f"contract/c{i}",
                "about": ["src/shared.py"], "body": f"claim {i}",
            })
            published.append((seq, f"c{i}"))
        for _ in range(20):
            log.call("ada", "s1", "find")
        told = [[f"tz://farm/claim/{cid}", seq] for seq, cid in published]
        log.call("bea", "s2", "find", told)
        log.add("task.note", "bea", {"text": "using the contracts", "reads": ["src/shared.py"], "writes": ["src/shared.py"], "overlaps": []}, task="t2")
        log.add("task.end", "bea", {"status": "completed", "result": "ok"}, task="t2")

        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tz-farm-") as tmp:
            path = _dump(tmp, log.events)
            good = compute_decentralized_credits(path, global_pass=True, base_regressions=0, rho=0.0)
            bad = compute_decentralized_credits(path, global_pass=False, base_regressions=0, rho=0.0)
            gated = compute_decentralized_credits(path, global_pass=True, base_regressions=2, rho=0.0)

        ada, bea = good["agents"]["ada"], good["agents"]["bea"]
        self.assertAlmostEqual(ada["trace_credit"], 1.2, places=6)
        self.assertAlmostEqual(bea["query_credit"], 0.05, places=6)
        self.assertAlmostEqual(ada["reward"], 1.25, places=6)
        self.assertGreater(ada["reward"], 0.0)
        for scored in (bad, gated):
            for row in scored["agents"].values():
                self.assertLessEqual(row["reward"], 0.0)
                self.assertLessEqual(row["trace_credit"], 0.0)
                self.assertLessEqual(row["query_credit"], 0.0)
                self.assertLessEqual(row["conflict_credit"], 0.0)
                self.assertLessEqual(row["efficiency_credit"], 0.0)
            self.assertEqual(scored["agents"]["ada"]["trace_credit"], 0.0)
            self.assertLessEqual(scored["agents"]["bea"]["query_credit"], 0.0)

    def test_unread_claim_is_free_and_a_read_pays_both_sides(self) -> None:
        log = _Log("coord")
        log.add("fleet.open", "coach", {})
        _join(log, "sol", "s3")
        _join(log, "ada", "s1")
        _join(log, "bea", "s2")
        log.add("task.add", "coach", {"id": "t1", "objective": "api", "agent": "ada", "about": ["src/api.py"]}, task="t1")
        log.add("task.add", "coach", {"id": "t2", "objective": "api", "agent": "bea", "about": ["src/api.py"]}, task="t2")
        log.add("claim", "sol", {"id": "cs", "kind": "evidence", "priority": "low", "key": "dead-end/spam", "about": ["src/spam.py"], "body": "noise"})
        log.call("sol", "s3", "publish")
        ada_seq = log.add("claim", "ada", {
            "id": "ca", "kind": "evidence", "priority": "low", "key": "contract/api",
            "about": ["src/api.py"], "body": "wire v1",
        })
        log.call("ada", "s1", "publish")
        addr = "tz://coord/claim/ca"
        log.call("bea", "s2", "find", [[addr, ada_seq]])
        log.add("task.note", "bea", {"text": "adopt contract", "reads": ["src/api.py"], "writes": ["src/api.py"], "overlaps": []}, task="t2")
        log.call("bea", "s2", "note")
        log.add("task.end", "bea", {"status": "completed", "result": "synced"}, task="t2")
        log.call("bea", "s2", "finish")
        log.add("claim", "bea", {"id": "cf", "kind": "finding", "priority": "low", "cites": [addr], "body": "used ada"})
        log.add("task.end", "ada", {"status": "completed", "result": "done"}, task="t1")
        log.call("ada", "s1", "finish")
        log.add("task.end", "sol", {"status": "completed", "result": "unused"}, task="t3")
        log.call("sol", "s3", "finish")

        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tz-trace-") as tmp:
            path = _dump(tmp, log.events)
            scored = compute_decentralized_credits(path, global_pass=True, rho=0.0)

        sol, ada, bea = (scored["agents"][name] for name in ("sol", "ada", "bea"))
        self.assertEqual(sol["trace_credit"], 0.0)
        self.assertAlmostEqual(ada["trace_credit"], 0.06, places=6)
        self.assertAlmostEqual(bea["query_credit"], 0.05, places=6)
        self.assertEqual(ada["causal_graph"]["read_by_agents"], ["bea"])
        self.assertEqual(bea["causal_graph"]["read_from_agents"], ["ada"])
        self.assertEqual(ada["causal_graph"]["citations_out"], [addr])
        self.assertEqual(bea["causal_graph"]["citations_in"], [addr])
        self.assertAlmostEqual(ada["reward"], 1.06, places=6)
        self.assertAlmostEqual(bea["reward"], 1.05, places=6)

    def test_identical_empty_finds_penalize_only_after_two(self) -> None:
        log = _Log("poll")
        log.add("fleet.open", "coach", {})
        _join(log, "one", "s1")
        _join(log, "many", "s2")
        log.call("one", "s1", "find")
        log.call("one", "s1", "find")
        for _ in range(4):
            log.call("many", "s2", "find")

        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tz-poll-") as tmp:
            scored = compute_decentralized_credits(_dump(tmp, log.events), global_pass=True, rho=0.0)

        one, many = scored["agents"]["one"], scored["agents"]["many"]
        self.assertAlmostEqual(one["query_credit"], 0.0, places=6)
        self.assertAlmostEqual(one["reward"], 1.0, places=6)
        self.assertAlmostEqual(many["query_credit"], -0.04, places=6)
        self.assertAlmostEqual(many["reward"], 0.96, places=6)
        extras = [step for step in scored["step_credits"] if step["reason"] == "redundant_query"]
        self.assertEqual([step["agent"] for step in extras], ["many", "many"])
        for step in extras:
            self.assertAlmostEqual(step["delta"], -0.02, places=6)

    def test_written_behind_penalizes_only_the_offender(self) -> None:
        log = _Log("wb")
        log.add("fleet.open", "coach", {"salt": "x"}, off=1)
        _join(log, "alice", "s1", off=2)
        _join(log, "bob", "s2", off=3)
        log.add("task.add", "coach", {"id": "t1", "objective": "a", "agent": "alice", "key": "ka", "about": ["src/alice.py"]}, task="t1", off=4)
        log.add("task.add", "coach", {"id": "t2", "objective": "b", "agent": "bob", "key": "kb", "about": ["src/bob.py"]}, task="t2", off=5)
        log.add("task.take", "alice", {"agent": "alice", "seat": "s1"}, task="t1", off=6)
        log.add("task.take", "bob", {"agent": "bob", "seat": "s2"}, task="t2", off=7)
        log.add("claim", "coach", {"id": "c1", "kind": "decision", "priority": "standing", "key": "policy/x", "about": ["policy/x"], "body": "stop"}, off=8)
        log.add("call", "bob", {
            "seat": "s2", "tool": "find", "ok": True, "state_receipt": 0, "inbox_receipt": 0,
            "told_state": [["tz://wb/claim/c1", 8]], "told_inbox": [], "complete_state": True, "scanned_to": 9,
        }, off=9)
        log.add("task.end", "alice", {"status": "completed", "result": "done"}, task="t1", off=140)
        log.add("task.end", "bob", {"status": "completed", "result": "done"}, task="t2", off=141)

        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tz-wb-") as tmp:
            scored = compute_decentralized_credits(_dump(tmp, log.events), global_pass=True, rho=0.0)

        alice, bob = scored["agents"]["alice"], scored["agents"]["bob"]
        self.assertEqual(alice["written_behind"], 1)
        self.assertEqual(bob["written_behind"], 0)
        self.assertAlmostEqual(alice["conflict_credit"], -0.2, places=6)
        self.assertAlmostEqual(bob["conflict_credit"], 0.0, places=6)
        self.assertAlmostEqual(alice["reward"], 0.8, places=6)
        self.assertAlmostEqual(bob["reward"], 1.0, places=6)
        self.assertLess(alice["reward"], bob["reward"])

    def test_resolving_a_collision_pays_only_the_resolver(self) -> None:
        log = _Log("fix")
        log.add("fleet.open", "coach", {})
        _join(log, "alice", "s1")
        _join(log, "bob", "s2")
        log.add("task.add", "coach", {"id": "t1", "objective": "shared", "agent": "alice", "about": ["src/shared.py"]}, task="t1")
        log.add("task.add", "coach", {"id": "t2", "objective": "shared", "agent": "bob", "about": ["src/shared.py"]}, task="t2")
        log.add("task.take", "alice", {"agent": "alice", "seat": "s1"}, task="t1")
        log.add("task.take", "bob", {"agent": "bob", "seat": "s2"}, task="t2")
        log.add("task.note", "alice", {
            "text": "overlap", "writes": ["src/shared.py"],
            "overlaps": [{"task": "t1", "other_task": "t2", "agent": "alice", "other_agent": "bob", "scopes": ["src/shared.py"]}],
        }, task="t1")
        log.add("claim", "alice", {"id": "cf", "kind": "evidence", "priority": "low", "key": "contract/fix", "about": ["src/shared.py"], "body": "split the file"})

        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tz-fix-") as tmp:
            scored = compute_decentralized_credits(_dump(tmp, log.events), global_pass=True, rho=0.0)

        alice, bob = scored["agents"]["alice"], scored["agents"]["bob"]
        self.assertEqual(alice["causal_graph"]["overlaps"], 1)
        self.assertEqual(bob["causal_graph"]["overlaps"], 1)
        self.assertAlmostEqual(alice["conflict_credit"], 0.08, places=6)
        self.assertAlmostEqual(bob["conflict_credit"], 0.0, places=6)
        self.assertAlmostEqual(alice["reward"], 1.08, places=6)
        self.assertAlmostEqual(bob["reward"], 1.0, places=6)
        self.assertEqual(alice["trace_credit"], 0.0)


class TestFrontierTraces(unittest.TestCase):
    def test_openai_schema_loss_mask_and_jsonl_roundtrip(self) -> None:
        log = _Log("coord")
        log.add("fleet.open", "coach", {})
        _join(log, "ada", "s1")
        _join(log, "bea", "s2")
        ada_seq = log.add("claim", "ada", {
            "id": "ca", "kind": "evidence", "priority": "low", "key": "contract/api",
            "about": ["src/api.py"], "body": "wire v1",
        })
        log.call("ada", "s1", "publish")
        addr = "tz://coord/claim/ca"
        log.call("bea", "s2", "find", [[addr, ada_seq]])
        log.add("task.note", "bea", {"text": "adopt contract", "reads": ["src/api.py"], "writes": ["src/api.py"], "overlaps": []}, task="t2")
        log.call("bea", "s2", "note")
        log.add("task.end", "bea", {"status": "completed", "result": "synced"}, task="t2")
        log.call("bea", "s2", "finish")
        prompt = "Ship the API contract ρ=0"

        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tz-export-") as tmp:
            path = _dump(tmp, log.events)
            out = os.path.join(tmp, "traces.jsonl")
            rows = export_frontier_traces(
                path, prompt=prompt, global_pass=True, task_id="api-task", regime="coupled",
                rho=0.0, budget=100_000, out_jsonl=out,
            )
            with open(out, "rb") as handle:
                blob = handle.read()
            disk = [json.loads(line) for line in blob.decode("utf-8").splitlines() if line]

        self.assertNotIn("verl", sys.modules)
        self.assertNotIn("openrlhf", sys.modules)
        self.assertNotIn("openai", sys.modules)
        self.assertEqual(disk, rows)
        self.assertIn("ρ=0".encode(), blob)
        self.assertEqual({row["agent_id"] for row in rows}, {"ada", "bea"})
        self.assertEqual(len({row["group_id"] for row in rows}), 1)
        self.assertEqual(len({row["episode_id"] for row in rows}), 1)
        required = {
            "schema", "episode_id", "task_id", "regime", "group_id", "agent_id", "role", "seat_id",
            "messages", "reward", "global_pass", "outcome_reward", "shaping_breakdown",
            "step_rewards", "causal_graph", "usage",
        }
        for row in rows:
            self.assertEqual(row["schema"], "tz.frontier_trace.v1")
            self.assertEqual(set(row), required)
            self.assertEqual(row["task_id"], "api-task")
            self.assertEqual(row["regime"], "coupled")
            self.assertIs(type(row["global_pass"]), int)
            self.assertEqual(row["global_pass"], 1)
            self.assertEqual(set(row["shaping_breakdown"]), {"conflict_credit", "query_credit", "trace_credit", "efficiency_credit"})
            self.assertEqual(set(row["causal_graph"]), {"read_from_agents", "read_by_agents", "citations_in", "citations_out", "overlaps", "written_behind"})
            self.assertEqual(set(row["usage"]), {"input", "cache_read", "cache_write", "output", "tokens"})
            roles = [msg["role"] for msg in row["messages"]]
            self.assertEqual(roles[:2], ["system", "user"])
            self.assertEqual(row["messages"][1]["content"], prompt)
            body = roles[2:]
            self.assertEqual(body[0::2], ["assistant"] * (len(body) // 2))
            self.assertEqual(body[1::2], ["tool"] * (len(body) // 2))
            assistants = [msg for msg in row["messages"] if msg["role"] == "assistant"]
            self.assertEqual(len(row["step_rewards"]), len(assistants))
            self.assertAlmostEqual(sum(row["step_rewards"]), row["reward"] - row["outcome_reward"], places=6)
            for msg in row["messages"]:
                if msg["role"] == "assistant":
                    self.assertEqual(msg["loss_mask"], 1)
                    call = msg["tool_calls"][0]
                    self.assertEqual(call["type"], "function")
                    self.assertIsInstance(call["function"]["name"], str)
                    self.assertIsInstance(call["function"]["arguments"], str)
                else:
                    self.assertEqual(msg["loss_mask"], 0)
                if msg["role"] == "tool":
                    self.assertTrue(msg["tool_call_id"])
                    self.assertIsInstance(msg["content"], str)
            first = assistants[0]
            tool = next(msg for msg in row["messages"] if msg["role"] == "tool" and msg["tool_call_id"] == first["tool_calls"][0]["id"])
            self.assertEqual(tool["tool_call_id"], first["tool_calls"][0]["id"])

        by = {row["agent_id"]: row for row in rows}
        self.assertEqual(by["ada"]["role"], "worker")
        self.assertEqual(by["ada"]["seat_id"], "s1")
        self.assertAlmostEqual(by["ada"]["reward"], 1.06, places=6)
        self.assertAlmostEqual(by["ada"]["shaping_breakdown"]["trace_credit"], 0.06, places=6)
        self.assertAlmostEqual(by["ada"]["step_rewards"][0], 0.06, places=6)
        self.assertAlmostEqual(by["bea"]["reward"], 1.05, places=6)
        self.assertAlmostEqual(by["bea"]["shaping_breakdown"]["query_credit"], 0.05, places=6)
        self.assertAlmostEqual(by["bea"]["step_rewards"][0], 0.05, places=6)
        self.assertEqual(by["ada"]["causal_graph"]["read_by_agents"], ["bea"])
        self.assertEqual(by["bea"]["causal_graph"]["read_from_agents"], ["ada"])
        self.assertEqual(json.loads(by["ada"]["messages"][2]["tool_calls"][0]["function"]["arguments"])["key"], "contract/api")

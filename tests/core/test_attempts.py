"""Attempt fences, pinned inputs and request ids on tasks. Pure fold and writer logic."""
from __future__ import annotations

import tempfile
import unittest

from tz.core import Fleet
from tz.core.fleet import State
from tz.core.types import Caller


class AttemptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.f = Fleet("tt", home=self.tmp.name)
        self.addCleanup(self.f.close)
        self.a, self.b, self.sam = self.f.join("a"), self.f.join("b"), self.f.join("sam")

    def ok(self, r: dict) -> object:
        self.assertIn("ok", r, r)
        return r["ok"]

    def no(self, r: dict, word: str) -> None:
        self.assertIn(word, r.get("refused", ""), r)

    def put(self, key: str, value: str) -> int:
        self.ok(self.sam.call("publish", {"claim": {"kind": "evidence", "body": value}, "key": key}))
        return self.f.state.claims.key_last_seq[(None, key)][0]

    def task(self, addr: str) -> dict:
        return self.f.state.tasks.tasks[addr.rsplit("/", 1)[1]]

    def test_a_replaced_worker_under_the_same_seat_cannot_finish(self) -> None:
        t = self.ok(self.sam.call("spawn", {"objective": "Show customer ID", "protect": True}))
        first = self.ok(self.a.call("take"))["attempt"]
        self.assertIsNone(self.ok(self.b.call("take")))  # one take wins
        self.ok(self.a.call("note", {"text": "checkpoint", "attempt": first}))
        self.assertEqual(self.task(t)["attempt"], first)  # a checkpoint moves the revision, not the attempt
        self.no(self.a.call("finish", {"result": "x"}), "protected")
        self.ok(self.a.call("handoff", {"task": t, "agent": "b", "if_seq": self.task(t)["updated_seq"], "attempt": first}))
        mid = self.ok(self.b.call("take"))["attempt"]
        self.ok(self.b.call("handoff", {"task": t, "agent": "a", "if_seq": self.task(t)["updated_seq"], "attempt": mid}))
        again = self.ok(self.a.call("take"))["attempt"]
        self.assertNotEqual(again, first)
        self.no(self.a.call("finish", {"result": "x", "attempt": first}), "attempt_ended")
        self.ok(self.a.call("finish", {"result": "x", "attempt": again}))

    def test_a_seat_that_leaves_puts_its_task_back_and_its_restart_takes_it(self) -> None:
        pool = self.ok(self.sam.call("spawn", {"objective": "pool work", "protect": True}))
        old = self.ok(self.a.call("take"))["attempt"]
        named = self.ok(self.sam.call("spawn", {"objective": "for a", "agent": "a", "protect": True}))
        self.ok(self.a.call("take"))
        self.assertEqual(sorted(self.ok(self.a.call("leave"))["tasks_returned"]), sorted([pool, named]))
        self.assertEqual([(self.task(t)["status"], self.task(t)["agent"], self.task(t)["attempt"]) for t in (pool, named)], [("ready", None, None), ("ready", "a", None)])
        again = self.f.join("a")  # a restart under the same name, no captain involved
        self.assertNotEqual(self.ok(again.call("take", {"task": pool, "if_seq": self.task(pool)["updated_seq"]}))["attempt"], old)
        self.no(again.call("finish", {"task": pool, "result": "late", "attempt": old}), "attempt_ended")
        self.assertEqual(self.ok(self.b.call("take")), None)  # the named one stays for a
        self.assertEqual(State.from_log("tt", self.f.log.path), self.f.state)

    def test_a_moved_input_refuses_the_finish_and_shows_after_it(self) -> None:
        rev = self.put("contract/profile", "user_id")
        t = self.ok(self.sam.call("spawn", {"objective": "Show customer ID"}))
        took = self.ok(self.a.call("take", {"inputs": {"contract/profile": None}}))
        self.assertEqual(took["pins"], {"contract/profile": rev})
        self.no(self.a.call("finish", {"result": "x", "attempt": took["attempt"]}), "input_missing")
        new = self.put("contract/profile", "id")
        self.no(self.a.call("finish", {"result": "x", "attempt": took["attempt"], "inputs": {"contract/profile": rev}}), "input_changed")
        self.assertEqual(self.task(t)["status"], "running")  # the worker keeps it
        args = {"result": "Tested id", "attempt": took["attempt"], "inputs": {"contract/profile": new}, "request": "q1"}
        self.no(self.a.call("finish", args), "pin it with note")  # naming the new rev alone is not a check
        self.ok(self.a.call("note", {"text": "checked id", "attempt": took["attempt"], "inputs": {"contract/profile": None}}))
        done = self.ok(self.a.call("finish", args))
        self.assertEqual(self.ok(self.a.call("finish", args))["rev"], done["rev"])  # a lost reply gets the saved answer
        self.no(self.a.call("finish", {"result": "other", "request": "q1"}), "other content")
        self.ok(self.sam.call("spawn", {"objective": "another"}))
        other = self.ok(self.a.call("take"))
        self.no(self.a.call("finish", {**args, "attempt": other["attempt"]}), "Use a new request id")  # never a false retry on another task
        self.put("contract/profile", "id only")
        self.assertEqual([d["input"] for d in self.f.state.tasks.drift(self.f, Caller("sam", program=True), self.task(t))], ["contract/profile"])
        self.assertEqual(State.from_log("tt", self.f.log.path), self.f.state)  # replay rebuilds attempts, pins and request ids

    def test_a_withdrawn_input_is_missing(self) -> None:
        self.put("contract/profile", "user_id")
        self.ok(self.sam.call("spawn", {"objective": "x"}))
        took = self.ok(self.a.call("take", {"inputs": {"contract/profile": None}}))
        self.ok(self.sam.call("cancel", {"item": self.f.state.claims.claims[self.f.state.claims.by_board_key[(None, "contract/profile")]]["address"]}))
        self.no(self.a.call("finish", {"result": "x", "inputs": took["pins"], "attempt": took["attempt"]}), "input_missing")

    def test_a_parent_pinned_to_a_child_result_checks_the_child_inputs(self) -> None:
        self.put("contract/profile", "user_id")
        c = self.ok(self.sam.call("spawn", {"objective": "child"}))
        took = self.ok(self.b.call("take", {"inputs": {"contract/profile": None}}))
        self.ok(self.b.call("finish", {"result": "child", "inputs": took["pins"], "attempt": took["attempt"]}))
        self.ok(self.sam.call("spawn", {"objective": "parent"}))
        self.ok(self.b.call("take"))
        self.put("contract/profile", "id")
        self.no(self.b.call("finish", {"result": "p", "inputs": {c: self.task(c)["end_seq"]}}), "an input of")

    def test_two_children_of_one_seat_conflict_on_an_exclusive_path(self) -> None:
        got = [self.ok(self.a.call("acquire_resource", {"scope": "src/p.py", "mode": "exclusive", "sub": s}))["status"] for s in ("a/1", "a/2", "a/1")]
        self.assertEqual(got, ["granted", "busy", "granted"])

    def test_a_linked_message_keeps_its_audience_and_its_reply_joins_the_thread(self) -> None:
        t = self.ok(self.sam.call("spawn", {"objective": "x"}))
        m = self.ok(self.b.call("send", {"to": "sam", "body": "Keep user_id?", "ask": True, "thread": t}))
        r = self.ok(self.sam.call("send", {"to": "b", "body": "Keep both", "re": m}))
        msgs = self.f.state.messages.messages
        self.assertEqual((msgs[m.rsplit("/", 1)[1]]["thread"], msgs[r.rsplit("/", 1)[1]]["thread"]), ("t1", "t1"))
        self.assertFalse(self.f._sees(Caller("a"), m))  # linking to a task does not widen who reads it


if __name__ == "__main__":
    unittest.main()

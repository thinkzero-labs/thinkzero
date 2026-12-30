"""Core protocol tests: DAGs, wait modes, keyed CAS claims, collisions, split cursors, search, telemetry."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest

from tz.hooks.urgent import format_alert
from tz.core import (
    BatchPoolRules,
    CollisionRules,
    Fleet,
    Refused,
    StandingRules,
)


class TestCoreProtocol(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_strict_needs_vs_needs_any_and_key_deps_and_handover(self) -> None:
        with Fleet("dag", home=self.tmp.name, captains=("lead",)) as f:
            a = f.join("alice", role="coder")
            b = f.join("bob", role="coder")
            lead = f.join("lead")

            t1 = f.spawn("build step", agent="alice", key="build")
            t2 = f.spawn("deploy strict", needs=["build"], agent="bob")
            t3 = f.spawn("cleanup any", needs_any=[t1], agent="bob")

            self.assertEqual(f.read(t2)["status"], "blocked")
            self.assertEqual(f.read(t3)["status"], "blocked")

            # Alice takes and fails t1
            self.assertEqual(a.call("take")["ok"]["address"], t1)
            self.assertEqual(a.call("fail", {"note": "compile error"})["ok"]["status"], "failed")

            # Strict `needs` stays blocked with explicit upstream failure reason!
            r2 = f.read(t2)
            self.assertEqual(r2["status"], "blocked")
            self.assertIn("upstream failed", r2["why"])

            # `needs_any` unblocks cleanly!
            self.assertEqual(f.read(t3)["status"], "ready")
            self.assertEqual(b.call("take")["ok"]["address"], t3)
            self.assertEqual(b.call("finish", {"result": "cleaned"})["ok"]["status"], "completed")

            # Re-spawning a completed key returns existing address idempotently
            t_ok = f.spawn("ok step", agent="alice", key="done_key")
            a.call("take")
            a.call("finish", {"result": "passed"})
            self.assertEqual(f.spawn("ok step again", agent="bob", key="done_key"), t_ok)

            # Re-spawning an open key by steer/coach hands it over (task.hand)
            t_open = f.spawn("shared work", agent="alice", key="hand_key")
            handed = lead.call("spawn", {"objective": "shared work", "agent": "bob", "key": "hand_key"})["ok"]
            self.assertEqual(handed, t_open)
            self.assertEqual(f.read(t_open)["agent"], "bob")

            # Non-steer cannot hand over an open key
            ref = a.call("spawn", {"objective": "steal", "agent": "alice", "key": "hand_key"})
            self.assertIn("refused", ref)

    def test_role_pool_take_and_idempotent_finish_safety(self) -> None:
        with Fleet("pool", home=self.tmp.name) as f:
            w1 = f.join("w1", role="worker")
            w2 = f.join("w2", role="worker")

            t_pool = f.spawn("pool job", agent="worker")
            t_direct = f.spawn("direct job for w1", agent="w1")

            # w1 takes its own direct task before popping role pool
            self.assertEqual(w1.call("take")["ok"]["address"], t_direct)
            # w2 pops the role-pool task
            self.assertEqual(w2.call("take")["ok"]["address"], t_pool)
            self.assertEqual(f.state.seats.agents["w1"]["phase"], "working")

            # Spawn a second direct task for w1 before w1 finishes t_direct
            t_second = f.spawn("second job for w1", agent="w1")
            self.assertEqual(w1.call("finish", {"result": "first done"})["ok"]["status"], "completed")
            # Phase is idle since w1 holds 0 running tasks
            self.assertEqual(f.state.seats.agents["w1"]["phase"], "idle")

            # Retrying finish(task=None) MUST refuse on t_direct, NEVER finishing t_second!
            retry = w1.call("finish", {"result": "duplicate retry"})
            self.assertIn("refused", retry)
            self.assertIn("completed", retry["refused"])
            self.assertEqual(f.read(t_second)["status"], "ready")

            # Explicit take picks up t_second
            self.assertEqual(w1.call("take")["ok"]["address"], t_second)
            self.assertEqual(w1.call("finish", {"result": "second done"})["ok"]["status"], "completed")

    def test_wait_modes_all_any_first_pass_top_k_and_ask(self) -> None:
        with Fleet("waits", home=self.tmp.name) as f:
            s1, s2, s3 = f.join("a"), f.join("b"), f.join("c")
            l1 = f.spawn("lane 1", agent="a")
            l2 = f.spawn("lane 2", agent="b")
            l3 = f.spawn("lane 3", agent="c")

            def run_lanes() -> None:
                time.sleep(0.03)
                s1.call("take")
                s1.call("fail", {"note": "bad"})
                time.sleep(0.03)
                s2.call("take")
                s2.call("finish", {"result": "winner"})

            th = threading.Thread(target=run_lanes)
            th.start()
            res = f.wait([l1, l2, l3], mode="first_pass", k=1, timeout=2.0)
            th.join()
            self.assertTrue(res["done"])
            self.assertEqual(res["winners"], [l2])
            self.assertEqual(res["cancelled"], [l3])
            self.assertEqual(f.read(l3)["status"], "cancelled")
            # l3's agent sees cancelled=True in peek()
            self.assertTrue(s3.peek()["cancelled"])

            # top_k (k=2 of 3) cancels the 3rd loser
            k1, k2, k3 = f.spawn("k1", agent="a"), f.spawn("k2", agent="b"), f.spawn("k3", agent="c")
            s1.call("take")
            s1.call("finish", {"result": "r1"})
            s2.call("take")
            s2.call("finish", {"result": "r2"})
            tk = f.wait([k1, k2, k3], mode="top_k", k=2, timeout=1.0)
            self.assertTrue(tk["done"])
            self.assertEqual(set(tk["winners"]), {k1, k2})
            self.assertEqual(tk["cancelled"], [k3])
            self.assertEqual(f.read(k3)["status"], "cancelled")

            # mode="any" and mode="all" with ask message
            ask_m = f.send("a", "ready?", ask=True)
            t_wait = f.spawn("final", agent="a")

            def answer() -> None:
                time.sleep(0.03)
                s1.call("send", {"to": "_tz", "body": "yes", "re": ask_m})
                time.sleep(0.03)
                s1.call("take")
                s1.call("finish", {"result": "all good"})

            th2 = threading.Thread(target=answer)
            th2.start()
            r_any = f.wait([ask_m, t_wait], mode="any", timeout=2.0)
            self.assertTrue(r_any["done"])
            self.assertIn(ask_m, r_any["winners"])
            r_all = f.wait([ask_m, t_wait], mode="all", timeout=2.0)
            th2.join()
            self.assertTrue(r_all["done"])
            self.assertEqual(r_all["items"][t_wait], "completed")

    def test_publish_keyed_auto_replace_cas_if_seq_question_and_cites(self) -> None:
        with Fleet("claims", home=self.tmp.name, captains=("lead",)) as f:
            lead = f.join("lead")
            dev = f.join("dev")

            # finding without cites refused; question allowed by any seat
            self.assertIn("refused", dev.call("publish", {"claim": {"kind": "finding", "body": "no cite"}}))
            q_addr = dev.call("publish", {"claim": {"kind": "question", "body": "which port?"}})["ok"]
            self.assertEqual(f.read(q_addr)["kind"], "question")

            # finding WITH cites succeeds
            f_addr = dev.call("publish", {"claim": {"kind": "finding", "body": "uses 8080", "cites": [q_addr]}})["ok"]
            self.assertEqual(f.read(f_addr)["cites"], [q_addr])

            # non-steer cannot publish standing/decision
            self.assertIn("refused", dev.call("publish", {"claim": {"kind": "decision", "priority": "standing", "body": "nope"}}))

            # keyed singleton auto-replace
            c1 = lead.call("publish", {
                "claim": {"kind": "decision", "priority": "standing", "body": "API v1"},
                "key": "api-contract", "about": ["src/api.py"],
            })["ok"]
            seq1 = f.read(c1)["seq"]

            # non-steer cannot replace standing key
            self.assertIn("refused", dev.call("publish", {
                "claim": {"kind": "evidence", "body": "hijack"}, "key": "api-contract",
            }))

            # steer publishes same key with matching if_seq -> auto-replaces c1!
            c2 = lead.call("publish", {
                "claim": {"kind": "decision", "priority": "standing", "body": "API v2"},
                "key": "api-contract", "about": ["src/api.py"], "if_seq": seq1,
            })["ok"]
            seq2 = f.read(c2)["seq"]
            self.assertEqual(f.read(c2)["replaces"], c1)
            # Replaced claim returns stub on read() and disappears from find()
            stub = f.read(c1)
            self.assertTrue(stub["stub"])
            self.assertEqual(stub["replaced_by"], c2)
            self.assertEqual([x["address"] for x in f.find(key="api-contract")], [c2])

            # Stale if_seq CAS conflict on key -> Refused with winning address & seq
            cas_key = lead.call("publish", {
                "claim": {"kind": "decision", "priority": "standing", "body": "API v3 stale"},
                "key": "api-contract", "if_seq": seq1,
            })
            self.assertIn("refused", cas_key)
            self.assertIn(c2, cas_key["refused"])
            self.assertIn(str(seq2), cas_key["refused"])

            # Stale if_seq CAS conflict on overlapping `about` contract
            cas_about = dev.call("publish", {
                "claim": {"kind": "evidence", "body": "stale patch"},
                "about": ["src/api.py#auth"], "if_seq": seq1,
            })
            self.assertIn("refused", cas_about)
            self.assertIn(c2, cas_about["refused"])

            # Fresh if_seq succeeds
            ok_about = dev.call("publish", {
                "claim": {"kind": "evidence", "body": "fresh patch"},
                "about": ["src/api.py#auth"], "if_seq": seq2,
            })
            self.assertIn("ok", ok_about)

    def test_live_write_collision_and_collision_rules_silence(self) -> None:
        with Fleet("collide", home=self.tmp.name, rules=CollisionRules()) as f:
            a = f.join("alice")
            b = f.join("bob")
            f.spawn("edit auth", agent="alice")
            f.spawn("edit db", agent="bob")

            a.call("take")
            b.call("take")
            # Disjoint writes -> CollisionRules stays completely silent!
            ra1 = a.call("note", {"text": "touch auth", "writes": ["src/auth.py"]})
            rb1 = b.call("note", {"text": "touch db", "writes": ["src/db.py"]})
            self.assertNotIn("news", ra1)
            self.assertNotIn("news", rb1)
            self.assertFalse(a.peek()["urgent"])
            self.assertFalse(b.peek()["urgent"])

            # Now bob overlaps alice's file via symbol scope `src/auth.py#login`
            rb2 = b.call("note", {"text": "also patch login", "writes": ["src/auth.py#login"]})
            # Bob immediately receives collision news in his reply!
            self.assertTrue(any(n["kind"] == "collision" for n in rb2["news"]))
            # Alice immediately sees urgent collision in peek() WITHOUT appending a log line
            seq_before = f.log.seq
            pk = a.peek()
            self.assertEqual(f.log.seq, seq_before)
            self.assertTrue(pk["urgent"])
            self.assertEqual(len(pk["collisions"]), 1)
            # Alice also receives collision news on her next call()
            ra2 = a.call("note", {"text": "checking"})
            self.assertTrue(any(n["kind"] == "collision" for n in ra2["news"]))

            # Once bob finishes, active collision clears!
            b.call("finish", {"result": "merged"})
            self.assertEqual(a.peek()["collisions"], [])

    def test_a_new_agent_gets_the_newest_news_not_the_whole_backlog(self) -> None:
        with Fleet("backlog", home=self.tmp.name) as f:
            bob = f.join("bob")

            def fact(key: str, body: str) -> None:
                bob.call("publish", {"key": key, "claim": {"kind": "evidence", "priority": "high", "body": body}})

            for i in range(30):
                fact(f"contract/c{i}", f"fact {i}")
            alice = f.join("alice")
            first = alice.call("tasks")
            self.assertIn("brief", first)
            self.assertEqual([n["head"] for n in first["news"]], [f"fact {i}" for i in range(18, 30)])  # as text tz brief shows a new seat
            caught_up = alice.call("tasks", cursor=first["cursor"])
            self.assertNotIn("news", caught_up)  # the backlog stays in find
            fact("contract/late", "late")
            later = alice.call("tasks", cursor=caught_up["cursor"])
            self.assertEqual([n["head"] for n in later["news"]], ["late"])

    def test_split_cursors_never_consume_messages_in_passive_news(self) -> None:
        with Fleet("split", home=self.tmp.name, boards={"design": ["alice", "bob"]}) as f:
            # Pre-join message queued cleanly before alice joins!
            m1 = f.send("alice", "pre-join msg 1", ask=True)
            alice = f.join("alice")
            bob = f.join("bob")
            f.spawn("work", agent="alice")
            m2 = bob.call("send", {"to": "#design", "body": "design board msg 2"})["ok"]

            # First call includes brief + inbox_unread=2
            r1 = alice.call("take")
            self.assertIn("brief", r1)
            self.assertEqual(r1["inbox_unread"], 2)
            self.assertEqual(len(r1["inbox_preview"]), 2)

            # Passive tools (note, tasks, find) MUST NEVER consume messages!
            r2 = alice.call("note", {"text": "still working"})
            r3 = alice.call("tasks")
            r4 = alice.call("find", {"query": "work"})
            self.assertEqual(r2["inbox_unread"], 2)
            self.assertEqual(r3["inbox_unread"], 2)
            self.assertEqual(r4["inbox_unread"], 2)

            # Filtered recv(board="design") reads m2 without skipping earlier direct m1!
            rc_board = alice.call("recv", {"board": "design"}, cursor=r4["cursor"])
            self.assertEqual(rc_board["ok"]["address"], m2)
            # Replay with OLD cursor redelivers m2 (crash safety!)
            rc_replay = alice.call("recv", {"board": "design"}, cursor=r4["cursor"])
            self.assertEqual(rc_replay["ok"]["address"], m2)
            # Advance with rc_replay cursor -> m2 acked, now recv() returns earlier direct m1!
            rc_direct = alice.call("recv", {}, cursor=rc_replay["cursor"])
            self.assertEqual(rc_direct["ok"]["address"], m1)
            # Advance -> inbox now empty (empty inbox keys omitted)!
            rc_empty = alice.call("recv", {}, cursor=rc_direct["cursor"])
            self.assertIsNone(rc_empty["ok"])
            self.assertNotIn("inbox_unread", rc_empty)
            self.assertNotIn("inbox_preview", rc_empty)

            # Blocking recv(wait=1.0) wakes promptly on new message
            got: list = []

            def waiter() -> None:
                got.append(alice.call("recv", {"wait": 2.0}, cursor=rc_empty["cursor"])["ok"])

            th = threading.Thread(target=waiter)
            th.start()
            time.sleep(0.03)
            m3 = f.send("alice", "wake up!")
            th.join()
            self.assertEqual(got[0]["address"], m3)

    def test_search_bm25_stashed_value_telemetry_and_rules_presets(self) -> None:
        with Fleet("meta", home=self.tmp.name, rules=BatchPoolRules(), captains=("lead",)) as f:
            lead = f.join("lead")
            w = f.join("worker1", role="workers")
            # Stashed >32KB claim still searchable via its 4KB head!
            big_text = "hyperion quantum benchmark result " + ("x" * 40_000)
            c_big = lead.call("publish", {"claim": {"kind": "evidence", "priority": "high", "body": big_text}})["ok"]
            hits = w.call("find", {"query": "hyperion quantum benchmark"})["ok"]
            self.assertEqual([h["address"] for h in hits], [c_big])

            # Commit & check telemetry searchable + readable
            t = f.spawn("run tests", agent="worker1")
            w.call("take")
            cm = f.record_commit("v1/core", "abc123def456", ["src/tz/core/fleet.py"], agent="worker1", task="t1")
            ck = f.record_check("abc123def456", "unittest", False, passed=12, failed_ids=["test_cas"], seconds=0.4, agent="worker1", task="t1")
            self.assertEqual(f.find("test_cas", kind="check.run")[0]["address"], ck)
            self.assertEqual(f.find(about="src/tz/core/fleet.py", kind="commit")[0]["address"], cm)
            self.assertEqual(f.read(ck)["failed_ids"], ["test_cas"])

            # BatchPoolRules suppresses worker task.end floods to non-holder lead
            lead.call("tasks")  # advance lead's cursor
            w.call("finish", {"result": "done"})
            lead_r = lead.call("tasks")
            self.assertFalse(any(n["kind"] == "task.end" for n in lead_r.get("news", ())))

            # Usage, landed, transcript, room, guard, use, gone
            seen_events: list[str] = []
            unsub = f.guard(lambda fl, ev: seen_events.append(ev["kind"]))
            f.spent(w, 1500, input=1000, cache_read=300, cache_write=100, output=100, ctx_window=20000)
            f.landed(t, "mcp", seat=w)
            f.transcript(w, "/tmp/w1.jsonl")
            unsub()
            self.assertEqual(seen_events, ["usage", "landed", "transcript"])
            rm = f.room()
            self.assertEqual(rm["totals"]["tokens"], 1500)
            self.assertEqual(rm["agents"]["worker1"]["ways"]["mcp"], 1)

            f.use(StandingRules())
            f.gone(w, why="done")
            self.assertEqual(f.state.seats.seats[w.id]["phase"], "gone")
            with self.assertRaises(Refused):
                f.call(w.token, "tasks", {})

    def test_cancel_cascade_read_msg_consumption_seed_reopen_score_and_watch(self) -> None:
        # Seed + valid score evaluator + reopen option conflict check
        with Fleet(
            "extras",
            home=self.tmp.name,
            boards={"team": ["alice"]},
            captains=("lead",),
            evaluator=lambda r: {"done": len(r.tasks(all=True, status="completed"))},
            score=True,
            seed=[
                {"kind": "decision", "priority": "standing", "body": "use python 3.12", "key": "py"},
                {"objective": "parent task", "agent": "alice", "key": "parent"},
            ],
        ) as f:
            alice = f.join("alice")
            # Seeded standing claim + task exist
            self.assertEqual(len(f.find(key="py")), 1)
            p_task = alice.call("take")["ok"]["address"]
            # Valid score evaluator returns structured score
            self.assertEqual(alice.call("score")["ok"], {"done": 0})
            # Spawn child task while alice holds p_task -> cancel(p_task) cascades to child!
            c_task = alice.call("spawn", {"objective": "child step", "agent": "alice"})["ok"]
            canc = f.cancel(p_task)
            self.assertEqual(set(canc["cancelled"]), {p_task, c_task})
            self.assertEqual(f.read(c_task)["status"], "cancelled")

            # Cancel message + cancel claim (withdraws)
            m_canc = f.send("alice", "nevermind", ask=True)
            f.cancel(m_canc)
            self.assertTrue(f.read(m_canc)["cancelled"])
            q_addr = alice.call("publish", {"claim": {"kind": "question", "body": "temp?", "key": "q1"}})["ok"]
            wd = alice.call("cancel", {"item": q_addr})["ok"]
            self.assertEqual(wd["status"], "withdrawn")
            self.assertEqual(f.find(key="q1"), [])

            # read(msg_addr) consumes that message on next receipt (split cursors)
            m_read = f.send("alice", "read me directly")
            r_read = alice.call("read", {"address": m_read})
            self.assertEqual(r_read["ok"]["body"], "read me directly")
            r_next = alice.call("recv", {}, cursor=r_read["cursor"])
            self.assertIsNone(r_next["ok"])

            # wait(first_pass) when all lanes fail returns done=False immediately
            f1, f2 = f.spawn("fail 1", agent="alice"), f.spawn("fail 2", agent="alice")
            alice.call("take")
            alice.call("fail", {"note": "err1"})
            alice.call("take")
            alice.call("fail", {"note": "err2"})
            w_fail = f.wait([f1, f2], mode="first_pass", k=1, timeout=5.0)
            self.assertFalse(w_fail["done"])

            # watch() yields live events
            evs = list(f.watch(since=f.log.seq - 2, timeout=0.05, poll=0.01))
            self.assertEqual(len(evs), 2)

        # Reopen with conflicting boards refuses
        with self.assertRaises(Refused):
            Fleet("extras", home=self.tmp.name, boards={"team": ["bob"]})

    def test_downstream_fleet_and_state_contract(self) -> None:
        with Fleet(
            "contract",
            home=self.tmp.name,
            captains=("lead",),
            rights={"watcher": ["view"], "reviewer": ["view"]},
            boards={"ops": ["lead", "alice"]},
        ) as f:
            self.assertEqual(f.name, "contract")
            self.assertTrue(f.home_dir.endswith("/contract"))
            self.assertEqual(f.path, f.log.path)
            self.assertTrue(f.path.endswith("/contract/log.jsonl"))
            self.assertEqual(f.seq, f.state.seq)

            lead = f.join("lead")
            alice = f.join("alice", role="reviewer")
            self.assertTrue(lead.token)
            self.assertEqual((lead.id, lead.agent, lead.role), ("s1", "lead", None))
            self.assertEqual((alice.id, alice.agent, alice.role), ("s2", "alice", "reviewer"))

            # State methods expected by face/stand/runner
            self.assertEqual(f.state.rights("lead"), frozenset({"view", "steer"}))
            self.assertEqual(f.state.rights("watcher"), frozenset({"view"}))
            self.assertEqual(f.state.rights("alice"), frozenset({"view"}))
            self.assertEqual(f.state.rights("nobody"), frozenset())
            self.assertEqual(set(f.state.agents()), {"lead", "alice"})
            self.assertEqual(f.state.boards(), {"ops": frozenset({"lead", "alice"})})

            # tools(token) includes name, description, schema
            tools = f.tools(alice.token)
            by_name = {t["name"]: t for t in tools}
            self.assertIn("spawn", by_name)
            self.assertTrue(by_name["spawn"]["description"])
            self.assertEqual(by_name["spawn"]["schema"]["type"], "object")
            self.assertIn("objective", by_name["spawn"]["schema"]["properties"])

            # Callback mode watch(fn) used by Runner
            watched: list[str] = []
            unsub = f.watch(lambda ev: watched.append(ev["kind"]))
            c_val = f.publish({"kind": "evidence", "priority": "standing", "key": "head/main", "value": {"sha": "abc123"}})
            unsub()
            self.assertEqual(watched, ["claim"])
            self.assertEqual(f.read(c_val)["body"], {"sha": "abc123"})
            found = f.find(key="head/main")
            self.assertEqual(found[0]["priority"], "standing")

            # gone() defaults to why="exit" and is idempotent
            seq_before = f.seq
            self.assertTrue(f.gone(alice))
            self.assertEqual(f.state.seats.seats[alice.id]["gone_why"], "exit")
            self.assertEqual(f.seq, seq_before + 1)
            self.assertFalse(f.gone(alice))
            self.assertEqual(f.seq, seq_before + 1)

        # Closed fleet raises Refused on subsequent mutations or calls
        with self.assertRaises(Refused):
            f.spawn("after close")

    def test_the_asked_seat_may_close_its_ask_and_nobody_else_s_key(self) -> None:
        """In a fleet with admins a reply did not close the ask: only the asker could withdraw the key."""
        with Fleet("askclose", home=self.tmp.name, captains=("lead",)) as f:
            alice, bob, carol = f.join("alice"), f.join("bob"), f.join("carol")
            gone = {"claim": {"kind": "evidence", "priority": "low", "body": None}}
            for kind, key in (("question", "ask/bob/alice-1"), ("evidence", "ask/bob/not-a-question")):
                self.assertIn("ok", alice.call("publish", {"claim": {"kind": kind, "priority": "high", "body": "port?"}, "key": key}))
            self.assertIn("insufficient rights", carol.call("publish", {**gone, "key": "ask/bob/alice-1"})["refused"])
            self.assertIn("insufficient rights", bob.call("publish", {**gone, "key": "ask/bob/not-a-question"})["refused"])
            self.assertIn("insufficient rights", bob.call("publish", {"claim": {"kind": "question", "priority": "high", "body": "mine now"}, "key": "ask/bob/alice-1"})["refused"])
            self.assertIn("ok", bob.call("publish", {**gone, "key": "ask/bob/alice-1"}))
            self.assertEqual([c["key"] for c in alice.call("find", {"key": "ask/bob/*"})["ok"] if c.get("status") == "active"], ["ask/bob/not-a-question"])

    def test_a_message_key_sends_a_retry_once_and_refuses_another_message(self) -> None:
        long = "price in dollars " * 2500  # kept beside the log, not in it
        with Fleet("keys", home=self.tmp.name) as f:
            a, bob = f.join("alice"), f.join("bob")
            f.join("cy")
            for n, body in enumerate(("ship in dollars", {"b": 1, "a": [2]}, long)):
                first = {"to": "bob", "body": body, "key": f"k{n}"}
                addr = a.call("send", first)["ok"]
                self.assertEqual(a.call("send", dict(first))["ok"], addr)
                for change in ({"body": "ship in euros"}, {"body": long + "."}, {"to": "cy"}, {"ask": True}, {"wake": True}):
                    said = a.call("send", first | change).get("refused", "")
                    self.assertIn(addr, said, change)
                    self.assertIn("nothing was sent", said)
                a.call("cancel", {"item": addr})  # taken back, so the key is free again
                again = a.call("send", first | {"body": "ship in euros"})["ok"]
                self.assertNotEqual(again, addr)
            self.assertEqual([m["body"] for m in bob.call("recv", {"all": True})["ok"]], ["ship in euros"] * 3)

    def test_message_limit_counts_only_recent_sends(self) -> None:
        """The limit was a lifetime count: after 5,000 messages a seat could never send again."""
        with Fleet("msgwin", home=self.tmp.name, limits={"messages": 2, "wake_window_s": 0.3}) as f:
            alice = f.join("alice"); f.join("bob")
            say = lambda: alice.call("send", {"to": "bob", "body": "hi"})
            self.assertIn("ok", say()); self.assertIn("ok", say())
            self.assertIn("message limit (2 per 0.3 s)", say()["refused"])
            time.sleep(0.35)
            self.assertIn("ok", say())
        with Fleet("msgkeep", home=self.tmp.name, limits={"messages": 2}) as f:
            alice = f.join("alice"); f.join("bob")
            self.assertIn("ok", alice.call("send", {"to": "bob", "body": "1"})); self.assertIn("ok", alice.call("send", {"to": "bob", "body": "2"}))
        with Fleet("msgkeep", home=self.tmp.name) as f:  # reopened: the count is rebuilt from the log
            self.assertIn("message limit (2 per 3600 s)", f.join("alice").call("send", {"to": "bob", "body": "3"})["refused"])

    def test_plain_reply_answers_oldest_owed_ask(self) -> None:
        """A direct message with no `re` answers the oldest ask the sender owes that seat."""
        with Fleet("asks", home=self.tmp.name) as f:
            alice, bob, carol = f.join("alice"), f.join("bob"), f.join("carol")
            q1 = alice.call("send", {"to": "bob", "body": "port?", "ask": True})["ok"]
            q2 = alice.call("send", {"to": "bob", "body": "host?", "ask": True})["ok"]
            q3 = carol.call("send", {"to": "bob", "body": "ready?", "ask": True})["ok"]
            self.assertEqual(bob.peek()["owes"], 3)

            bob.call("send", {"to": "alice", "body": "8080"})
            self.assertIsNotNone(f.read(q1)["answered_by"])
            self.assertIsNone(f.read(q2)["answered_by"])
            self.assertIsNone(f.read(q3)["answered_by"])

            bob.call("send", {"to": "alice", "body": "localhost, and which db?", "ask": True})  # a reply can ask back
            self.assertIsNotNone(f.read(q2)["answered_by"])
            self.assertEqual((bob.peek()["owes"], alice.peek()["owes"]), (1, 1))

            q4 = alice.call("send", {"to": "bob", "body": "never mind?", "ask": True})["ok"]
            alice.call("cancel", {"item": q4})
            bob.call("send", {"to": "alice", "body": "ok"})  # nothing owed to alice: no effect
            self.assertIsNone(f.read(q4)["answered_by"])
            self.assertEqual(bob.peek()["owes"], 1)
            bob.call("send", {"to": "carol", "body": "yes"})
            self.assertEqual(bob.peek()["owes"], 0)

    def test_reply_to_a_follow_up_answers_the_owed_ask(self) -> None:
        """`re` on the asker's later plain message still answers the ask that seat is owed."""
        with Fleet("asks", home=self.tmp.name) as f:
            alice, bob, carol = f.join("alice"), f.join("bob"), f.join("carol")
            q1 = alice.call("send", {"to": "bob", "body": "port?", "ask": True})["ok"]
            note = alice.call("send", {"to": "bob", "body": "no rush", "wake": True})["ok"]
            q2 = carol.call("send", {"to": "bob", "body": "ready?", "ask": True})["ok"]

            bob.call("send", {"to": "alice", "body": "8080", "re": note})
            self.assertEqual([bool(f.read(a)["answered_by"]) for a in (q1, note, q2)], [True, True, False])  # the note is answered too, so its wake stops
            bob.call("send", {"to": "alice", "body": "yes", "re": q2})  # `re` on an ask means that ask, whoever gets the reply
            self.assertEqual(bob.peek()["owes"], 0)

    def test_peek_names_an_ask_that_was_read_but_not_answered(self) -> None:
        """`tz recv` does not show a read ask again, so the radar line names it. An ask on a held task counts and clears the same way."""
        with Fleet("asks", home=self.tmp.name) as f:
            alice, bob = f.join("alice"), f.join("bob")
            f.spawn("ship it", agent="bob")
            task = bob.call("take")["ok"]["address"]
            bob.call("send", {"to": task, "body": "anyone know the port?", "ask": True})  # its own question: nothing bob owes
            q1 = alice.call("send", {"to": task, "body": "which branch?", "ask": True})["ok"]
            q2 = alice.call("send", {"to": "bob", "body": "port?", "ask": True})["ok"]
            while bob.call("recv", {})["ok"]:
                pass
            peek = bob.peek()
            self.assertEqual((peek["inbox_unread"], peek["owes"], [m["address"] for m in peek["preview"]]), (0, 2, [q1, q2]))
            self.assertEqual(format_alert(peek), "tz alert: 2 asks owed (a reply to the asker clears it); alice: which branch?")

            bob.call("send", {"to": "alice", "body": "main"})
            note = alice.call("send", {"to": "bob", "body": "fyi"})["ok"]
            self.assertEqual((bob.peek()["owes"], [m["address"] for m in bob.peek()["preview"]]), (1, [note]))  # new mail leads, so the hook speaks up for it
            self.assertEqual(format_alert(bob.peek()), "tz alert: 1 ask owed (a reply to the asker clears it); 1 unread msg, read in full: tz recv --all; alice: fyi")
            bob.call("send", {"to": "alice", "body": "8080"})
            self.assertEqual((bob.peek()["owes"], [m["address"] for m in bob.peek()["preview"]]), (0, [note]))

    def test_an_answer_by_re_marks_that_message_read(self) -> None:
        """Naming a message in `re` proves the seat has it, so it leaves the unread count without a recv first. A plain reply does not."""
        with Fleet("asks", home=self.tmp.name) as f:
            alice, bob = f.join("alice"), f.join("bob")
            q1 = alice.call("send", {"to": "bob", "body": "port?", "ask": True})["ok"]
            q2 = alice.call("send", {"to": "bob", "body": "host?", "ask": True})["ok"]
            sent = bob.call("send", {"to": "alice", "body": "8080", "re": q1})
            self.assertEqual((sent.get("inbox_unread"), [m["address"] for m in sent.get("inbox_preview", [])]), (1, [q2]))  # the send's own reply already counts q1 read
            self.assertEqual((bob.peek()["inbox_unread"], bob.peek()["owes"]), (1, 1))
            self.assertEqual(bob.call("recv", {})["ok"]["address"], q2)
            bob.call("send", {"to": "alice", "body": "localhost"})  # a plain reply answers q2, which bob had read
            self.assertEqual((bob.peek()["inbox_unread"], bob.peek()["owes"]), (0, 0))

            q3 = alice.call("send", {"to": "bob", "body": "db?", "ask": True})["ok"]
            bob.call("send", {"to": "alice", "body": "unrelated news"})  # answers q3 by the oldest-owed rule, but proves nothing about reading it
            self.assertIsNotNone(f.read(q3)["answered_by"])
            self.assertEqual(bob.peek()["inbox_unread"], 1)

        with Fleet("asks", home=self.tmp.name) as f:  # reopened: the read mark is rebuilt from the log
            bob = f.join("bob")
            self.assertEqual([m["address"] for m in bob.peek()["preview"]], [q3])

    def test_cursor_cancel_safety_peek_cancel_clear_and_edge_cases(self) -> None:
        with Fleet("edges", home=self.tmp.name) as f:
            alice = f.join("alice")
            t1 = f.spawn("work", agent="alice")
            r0 = alice.call("take")
            m1 = f.send("alice", "critical steer", ask=True)

            # Peek includes preview for unread messages
            pk = alice.peek()
            self.assertTrue(pk["urgent"])
            self.assertEqual(pk["preview"][0]["address"], m1)
            self.assertIn("critical steer", pk["preview"][0]["head"])

            # Simulate cancelled/lost recv reply: client retains r0["cursor"] (inbox=0)
            r_lost = alice.call("recv", {}, cursor=r0["cursor"])
            self.assertEqual(r_lost["ok"]["address"], m1)
            # Client makes a passive call with OLD r0["cursor"] -> cursor.inbox MUST stay 0!
            r_passive = alice.call("tasks", {}, cursor=r0["cursor"])
            self.assertEqual(r_passive["cursor"]["inbox"], r0["cursor"]["inbox"])
            # Next recv with r_passive["cursor"] MUST still deliver m1!
            r_redeliv = alice.call("recv", {}, cursor=r_passive["cursor"])
            self.assertEqual(r_redeliv["ok"]["address"], m1)
            # After acking r_redeliv["cursor"], inbox is empty
            r_done = alice.call("recv", {}, cursor=r_redeliv["cursor"])
            self.assertIsNone(r_done["ok"])

            # Cancel t1 -> peek()["cancelled"] is True, then clears once acknowledged!
            f.cancel(t1)
            self.assertTrue(alice.peek()["cancelled"])
            r_ack1 = alice.call("tasks", {}, cursor=r_done["cursor"])
            self.assertTrue(any(n["kind"] == "task.cancel" for n in r_ack1["news"]))
            alice.call("tasks", {}, cursor=r_ack1["cursor"])
            self.assertFalse(alice.peek()["cancelled"])

            # Replying to a cancelled ask does not mark it answered
            m2 = f.send("alice", "cancelled question?", ask=True)
            f.cancel(m2)
            alice.call("send", {"to": "_tz", "body": "too late", "re": m2})
            self.assertIsNone(f.read(m2)["answered_by"])
            self.assertTrue(f.read(m2)["cancelled"])

            # Punctuation-only query returns [] and bare strings for list args are refused
            self.assertEqual(f.find("!!!"), [])
            self.assertIn("refused", alice.call("spawn", {"objective": "bad", "about": "not_a_list"}))
            self.assertIn("refused", alice.call("wait", {"items": t1}))

    def test_a_role_named_coach_is_not_the_program_and_a_plain_reply_answers_its_ask(self) -> None:
        with Fleet("rc", home=self.tmp.name, captains=("lead",)) as fleet:
            carl, dee = fleet.join("carl", role="coach"), fleet.join("dee")
            t1 = fleet.spawn("review", agent="coach")
            self.assertEqual(carl.call("take")["ok"]["address"], t1)  # the old program name is still a fine role name
            self.assertIn("reads only replies to its own asks", dee.call("send", {"to": "_tz", "body": "hi"})["refused"])
            fleet.send("dee", "ready?", ask=True)
            self.assertIn("ok", dee.call("send", {"to": "_tz", "body": "yes"}))  # no `re`: a reply to the asker clears the ask
            self.assertEqual(fleet.state.messages.owed("dee"), [])

    def test_a_refused_join_names_the_bad_field_and_says_when_a_name_is_reserved(self) -> None:
        with Fleet("names", home=self.tmp.name) as fleet:
            for args, said in (
                (("coach",), "agent name 'coach' is reserved. Set TZ_AGENT to another name"),
                (("_tz",), "agent name '_tz' is reserved. Set TZ_AGENT to another name"),
                (("a b", "local", "claude"), "invalid agent='a b'"),
                ((["coach"],), "invalid agent=['coach']"),
                (("alice", "a b", "claude"), "invalid role='a b'"),
                (("alice", "local", ""), "invalid harness=''"),
            ):
                with self.subTest(args=args), self.assertRaises(Refused) as no:
                    fleet.join(*args)
                self.assertEqual(str(no.exception), said)

    def test_captains_roundtrip_and_old_names_replay(self) -> None:
        import os

        from tz.core.fleet import State
        from tz.core.log import read_log

        with Fleet("neo", home=self.tmp.name, captains=("lead",)) as fleet:
            self.assertIn("steer", fleet.state.rights("lead"))
            self.assertNotIn("steer", fleet.state.rights("alice"))
        events, _ = read_log(os.path.join(self.tmp.name, "neo", "log.jsonl"))
        body = events[0]["body"]
        self.assertEqual((body["captains"], events[0]["agent"]), (["lead"], "_tz"))
        self.assertNotIn("admins", body)
        # A pre-2.1 log says "admins" and names the program "coach". Replay reads both as today's names.
        legacy = [dict(events[0], agent="coach", body={k: v for k, v in body.items() if k != "captains"} | {"admins": ["lead"]}),
                  {**events[0], "seq": 2, "kind": "task.add", "task": "t1", "agent": "coach", "body": {"id": "t1", "objective": "x", "key": "k1"}},
                  {**events[0], "seq": 3, "kind": "resource.tx", "agent": "coach", "body": {"id": "g1", "op": "acquire", "scope": "gpu://0", "mode": "exclusive", "holder": "coach", "expires_ms": 9 * 10**15}}]
        st = State.from_events("neo", legacy)
        self.assertEqual((st.captains, st.bad, st.tasks.tasks["t1"]["space"], st.resources.grants["g1"]["holder"]), (frozenset({"lead"}), 0, "_tz", "_tz"))
        self.assertIn("steer", st.rights("lead"))
        with Fleet("old", home=self.tmp.name, admins=("lead",)) as fleet:  # the old keyword still works
            self.assertIn("steer", fleet.state.rights("lead"))


if __name__ == "__main__":
    unittest.main()

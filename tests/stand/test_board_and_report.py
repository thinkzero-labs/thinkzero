"""Tests for tz.cli.status_table and tz.cli.log_report including 500-event realism and a speed limit for 10,000 events."""

from __future__ import annotations

import json
import os
import tempfile
import time
from collections.abc import Callable
import unittest
from typing import Any

from tz.core.log import encode_line, stamp
from tz.cli.status_table import (
    END_MARKER,
    START_MARKER,
    build_board,
    render_board_markdown,
    render_now_block,
    update_board_markers,
)
from tz.cli.log_report import analyze_log, format_report


class _LogBuilder:
    """Deterministic v2 JSONL builder for realistic multi-agent logs."""

    def __init__(self, fleet: str = "tz", base_ts: float = 1764882000.0) -> None:
        self.fleet = fleet
        self.base_ts = base_ts
        self.seq = 0
        self.lines: list[bytes] = []

    def add(
        self,
        kind: str,
        body: dict[str, Any],
        *,
        dt: float,
        agent: str | None = None,
        task: str | None = None,
        trace: str | None = None,
    ) -> int:
        self.seq += 1
        ev = {
            "v": 2,
            "seq": self.seq,
            "t": stamp(self.base_ts + dt),
            "fleet": self.fleet,
            "kind": kind,
            "task": task,
            "agent": agent,
            "trace": trace,
            "body": body,
        }
        self.lines.append(encode_line(ev))
        return self.seq

    def add_torn(self, raw: bytes) -> None:
        self.lines.append(raw)

    def write(self, path: str) -> str:
        with open(path, "wb") as f:
            f.write(b"".join(self.lines))
        return path


class TestBoardAndReport(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_realistic_500_event_log_board_and_report_metrics(self) -> None:
        b = _LogBuilder(fleet="tz")

        # 1. Clean open + seats join + pre-join message for dave
        b.add("fleet.open", {"boards": {}, "rights": {"lead": ["view", "steer"]}, "admins": ["lead"]}, dt=0.0, agent="coach")
        b.add("seat.join", {"seat": "s1", "role": "lead"}, dt=1.0, agent="lead")
        b.add("seat.join", {"seat": "s2", "role": "dev"}, dt=2.0, agent="alice")
        b.add("seat.join", {"seat": "s3", "role": "dev"}, dt=3.0, agent="bob")
        b.add("seat.join", {"seat": "s4", "role": "dev"}, dt=4.0, agent="carol")
        b.add("seat.gone", {"seat": "s4", "reason": "exit"}, dt=5.0, agent="carol")

        # Pre-join message for dave at dt=6; dave joins at dt=100; reads at dt=104 -> lag MUST be 4s (not 98s!)
        m_pre = b.add("msg", {"id": "m-pre", "to": "dave", "body": "Welcome brief"}, dt=6.0, agent="lead")
        b.add("seat.join", {"seat": "s5", "role": "dev"}, dt=100.0, agent="dave")
        b.add("call", {"tool": "recv", "told_state": [], "told_inbox": [m_pre]}, dt=104.0, agent="dave")

        # 2. Keyed standing claim replacement + split cursor check
        c_old = b.add(
            "claim",
            {"key": "head/main", "kind": "evidence", "priority": "standing", "head": "main@0000001 old"},
            dt=110.0,
            agent="lead",
        )
        # alice receives c_old at dt=115 (lag 5s)
        b.add("call", {"tool": "note", "told_state": [c_old], "told_inbox": []}, dt=115.0, agent="alice")

        # Supersede head/main with a newer standing claim at dt=120
        c_new = b.add(
            "claim",
            {
                "key": "head/main",
                "kind": "evidence",
                "priority": "standing",
                "head": "main@abc1234 " + ("very-long-commit-message " * 15),
            },
            dt=120.0,
            agent="lead",
        )
        # Low-priority feature head claim (should NOT appear in standing claims table)
        b.add(
            "claim",
            {"key": "head/v2/stand", "kind": "evidence", "priority": "low", "head": "v2/stand@def5678"},
            dt=121.0,
            agent="alice",
        )

        # Send direct message to alice at dt=122; alice calls `note` with told_state=[c_new] at dt=125
        # Split cursor invariant: told_state MUST NOT consume m_alice!
        m_alice = b.add("msg", {"id": "m-alice", "to": "alice", "body": "Check interface"}, dt=122.0, agent="lead")
        b.add("call", {"tool": "note", "told_state": [c_new], "told_inbox": []}, dt=125.0, agent="alice")

        # 3. Tasks: running collision pair + blocked on failed `needs` + completed written-behind tasks
        t1_add = b.add(
            "task.add",
            {
                "id": "t1",
                "key": "lane/core",
                "agent": "alice",
                "objective": "Implement core | with pipes\nand newlines " + ("x" * 240),
            },
            dt=130.0,
            agent="lead",
        )
        b.add("call", {"tool": "take", "told_state": [t1_add], "told_inbox": []}, dt=132.0, agent="alice")  # task lag = 2s
        b.add("task.take", {"id": "t1"}, dt=132.0, agent="alice")
        b.add("task.note", {"id": "t1", "text": "editing core", "writes": ["src/tz/core/fleet.py", "src/tz/core/log.py"]}, dt=133.0, agent="alice")

        t2_add = b.add("task.add", {"id": "t2", "key": "lane/sync", "agent": "bob", "objective": "Sync rules"}, dt=134.0, agent="lead")
        b.add("call", {"tool": "take", "told_state": [t2_add], "told_inbox": []}, dt=138.0, agent="bob")  # task lag = 4s
        b.add("task.take", {"id": "t2"}, dt=138.0, agent="bob")
        # Concurrent overlapping writes -> collision!
        col_seq = b.add(
            "task.note",
            {"id": "t2", "text": "touching fleet", "writes": ["src/tz/core/fleet.py#spawn", "src/tz/core/sync.py"]},
            dt=140.0,
            agent="bob",
        )
        # alice gets collision alert at dt=143 (lag 3s), bob gets it at dt=149 (lag 9s)
        b.add("call", {"tool": "peek", "told_state": [col_seq], "told_inbox": []}, dt=143.0, agent="alice")
        b.add("call", {"tool": "peek", "told_state": [col_seq], "told_inbox": []}, dt=149.0, agent="bob")

        # Task t3 fails -> t4 (needs: [t3]) MUST remain blocked
        b.add("task.add", {"id": "t3", "key": "lane/fail", "agent": "dave", "objective": "Flaky job"}, dt=150.0, agent="lead")
        b.add("task.take", {"id": "t3"}, dt=151.0, agent="dave")
        b.add("task.end", {"id": "t3", "status": "failed"}, dt=152.0, agent="dave")
        b.add("task.add", {"id": "t4", "key": "lane/dep", "agent": "dave", "needs": ["t3"], "objective": "Blocked on t3"}, dt=153.0, agent="lead")

        # Written-behind test 1: bob NEVER got told c_new (created dt=120).
        # bob finishes t5 at dt=200 -> age of untold standing claim = 80s (>60s) -> written behind #1!
        b.add("task.add", {"id": "t5", "key": "branch/b1", "agent": "bob", "objective": "Branch b1"}, dt=160.0, agent="lead")
        b.add("task.take", {"id": "t5"}, dt=161.0, agent="bob")
        b.add("task.end", {"id": "t5", "status": "completed", "merged": True, "sha": "1111111"}, dt=200.0, agent="bob")

        # Written-behind test 2: alice STILL has untold m_alice (created dt=122).
        # alice finishes t6 at dt=210 -> age of untold msg = 88s (>60s) -> written behind #2!
        b.add("task.add", {"id": "t6", "key": "branch/a1", "agent": "alice", "objective": "Branch a1"}, dt=165.0, agent="lead")
        b.add("task.take", {"id": "t6"}, dt=166.0, agent="alice")
        b.add("task.end", {"id": "t6", "status": "completed", "merged": True, "sha": "2222222"}, dt=210.0, agent="alice")

        # Clean finish test: dave gets c_new at dt=212 (lag 92s), has no unread msgs, finishes t7 at dt=215 -> NOT written behind!
        b.add("call", {"tool": "note", "told_state": [c_new], "told_inbox": []}, dt=212.0, agent="dave")
        b.add("task.add", {"id": "t7", "key": "branch/d1", "agent": "dave", "objective": "Clean branch"}, dt=213.0, agent="lead")
        b.add("task.take", {"id": "t7"}, dt=214.0, agent="dave")
        b.add("task.end", {"id": "t7", "status": "completed", "merged": True, "sha": "3333333"}, dt=215.0, agent="dave")

        # 4. Restart health: simulate crash (unclean reopen without fleet.close + torn line) and seat reattach
        b.add_torn(b'{"v":2,"seq":999,"broken":true\n')
        b.add("fleet.open", {"boards": {}, "rights": {"lead": ["view", "steer"]}, "admins": ["lead"], "torn": 1}, dt=220.0, agent="coach")
        b.add("seat.join", {"seat": "s2", "role": "dev", "reattached": True}, dt=221.0, agent="alice")

        # 5. Pad with realistic usage, messages, claims, and calls up to >= 500 events total
        # Track exact expected token totals!
        exp_in = exp_cr = exp_cw = exp_out = 0
        exp_peak_ctx = 0
        t_cur = 230.0
        for i in range(1, 120):
            inp = 100
            cr = 4000
            cw = 200
            out = 50
            ctx = 30_000 + i * 500
            exp_in += inp
            exp_cr += cr
            exp_cw += cw
            exp_out += out
            exp_peak_ctx = max(exp_peak_ctx, ctx)
            ag = ("alice", "bob", "dave", "lead")[i % 4]
            b.add(
                "usage",
                {"input": inp, "cache_read": cr, "cache_write": cw, "output": out, "ctx_window": ctx},
                dt=t_cur,
                agent=ag,
            )
            t_cur += 1.0
            # Alternating message + delivery (lag = 2s) and low claim + delivery (lag = 3s)
            ms = b.add("msg", {"to": "dave", "body": f"ping {i}"}, dt=t_cur, agent="lead")
            b.add("call", {"tool": "recv", "told_state": [], "told_inbox": [ms]}, dt=t_cur + 2.0, agent="dave")
            cs = b.add("claim", {"key": f"note/{i % 5}", "kind": "finding", "priority": "low", "head": f"f{i}"}, dt=t_cur + 1.0, agent="alice")
            b.add("call", {"tool": "find", "told_state": [cs], "told_inbox": []}, dt=t_cur + 4.0, agent="bob")
            t_cur += 5.0

        self.assertGreaterEqual(b.seq, 500)
        log_path = b.write(os.path.join(self.tmp.name, "log500.jsonl"))

        # ---- Verify board.py ----
        board = build_board(log_path)
        self.assertEqual(board["fleet"], "tz")
        self.assertEqual(board["seq"], b.seq)

        task_ids = {t["id"]: t for t in board["tasks"]}
        self.assertIn("t1", task_ids)
        self.assertIn("t2", task_ids)
        self.assertIn("t4", task_ids)
        self.assertEqual(task_ids["t4"]["status"], "blocked")  # t3 failed, so t4 stays blocked
        self.assertNotIn("t5", task_ids)  # completed tasks excluded from active/blocked board

        ag_map = {a["name"]: a for a in board["agents"]}
        self.assertNotIn("carol", ag_map)  # carol is gone
        self.assertEqual(ag_map["alice"]["inbox_unread"], 1)  # m_alice STILL unread despite told_state!
        self.assertGreater(ag_map["alice"]["tokens"], 0)
        self.assertGreater(ag_map["bob"]["behind"], 0)  # bob never saw c_new

        # Only active latest standing claim for head/main (not c_old, not low head/v2/stand)
        self.assertEqual(len(board["standing_claims"]), 1)
        self.assertEqual(board["standing_claims"][0]["key"], "head/main")
        self.assertEqual(board["standing_claims"][0]["seq"], c_new)

        # Active writes collision detected between t1 (alice) and t2 (bob)
        self.assertEqual(len(board["collisions"]), 1)
        self.assertEqual(set(board["collisions"][0]["tasks"]), {"t1", "t2"})
        self.assertIn("src/tz/core/fleet.py", board["collisions"][0]["scopes"])

        # Every markdown row MUST be strictly < 200 chars!
        md = render_board_markdown(board)
        self.assertIn("### Tasks", md)
        self.assertIn("### Agents", md)
        self.assertIn("### Standing Claims", md)
        self.assertIn("### Write Collisions", md)
        for line in md.splitlines():
            self.assertLess(len(line), 200, f"line >= 200 chars ({len(line)}): {line}")

        now_block = render_now_block(board)
        for line in now_block.splitlines():
            self.assertLess(len(line), 200, f"NOW line >= 200 chars ({len(line)}): {line}")

        # Atomic bounded marker update preserves surrounding prose byte-for-byte
        now_file = os.path.join(self.tmp.name, "NOW.md")
        prefix = "# Now\n\nIntro line.\n\n"
        suffix = "\n\n## Footer\nKeep me intact.\n"
        with open(now_file, "w", encoding="utf-8") as f:
            f.write(prefix + START_MARKER + "\nstale hand-edited junk\n" + END_MARKER + suffix)

        update_board_markers(now_file, now_block)
        with open(now_file, "r", encoding="utf-8") as f:
            updated = f.read()
        self.assertTrue(updated.startswith(prefix + START_MARKER + "\n"))
        self.assertTrue(updated.endswith("\n" + END_MARKER + suffix))
        self.assertNotIn("stale hand-edited junk", updated)
        self.assertIn("head/main", updated)

        # Malformed markers raise ValueError
        bad_file = os.path.join(self.tmp.name, "BAD.md")
        with open(bad_file, "w", encoding="utf-8") as f:
            f.write(END_MARKER + "\n" + START_MARKER)
        with self.assertRaises(ValueError):
            update_board_markers(bad_file, now_block)

        # ---- Verify report.py ----
        rep = analyze_log(log_path)
        self.assertEqual(rep["fleet"], "tz")
        self.assertEqual(rep["torn_lines"], 1)

        # Lag metrics split by claim, msg, task, collision
        self.assertEqual(rep["lag"]["task"]["count"], 2)
        self.assertEqual(rep["lag"]["task"]["p50"], 3.0)  # median of [2.0, 4.0]
        self.assertEqual(rep["lag"]["task"]["max"], 4.0)

        self.assertEqual(rep["lag"]["collision"]["count"], 2)
        self.assertEqual(rep["lag"]["collision"]["p50"], 6.0)  # median of [3.0, 9.0]
        self.assertEqual(rep["lag"]["collision"]["max"], 9.0)

        # Pre-join msg for dave was 4s + 119 pings at 2s -> p50 = 2.0, max = 4.0 (NOT 98s!)
        self.assertEqual(rep["lag"]["msg"]["count"], 120)
        self.assertEqual(rep["lag"]["msg"]["p50"], 2.0)
        self.assertEqual(rep["lag"]["msg"]["max"], 4.0)

        # Claims: 119 low claims (3s) + c_old->alice (5s) + c_new->alice (5s) + c_new->dave (92s)
        self.assertEqual(rep["lag"]["claim"]["count"], 122)
        self.assertEqual(rep["lag"]["claim"]["p50"], 3.0)
        self.assertEqual(rep["lag"]["claim"]["max"], 92.0)

        # Untold items must include m_alice (msg) and c_new for bob (claim)
        untold_keys = {(u["kind"], u["agent"], u["seq"]) for u in rep["untold"]}
        self.assertIn(("msg", "alice", m_alice), untold_keys)
        self.assertIn(("claim", "bob", c_new), untold_keys)

        # Collisions & written-behind exact counts
        self.assertEqual(rep["collisions"]["detected"], 1)
        self.assertEqual(rep["collisions"]["written_behind"], 2)
        wb_tasks = {x["task"] for x in rep["collisions"]["written_behind_tasks"]}
        self.assertEqual(wb_tasks, {"t5", "t6"})

        # Exact token sums, weighted w, peak ctx, cache hit ratio, w/task
        exp_total = exp_in + exp_cr + exp_cw + exp_out
        exp_w = exp_in * 1.0 + exp_cw * 1.25 + exp_cr * 0.1 + exp_out * 5.0
        exp_ratio = round(exp_cr / (exp_in + exp_cr + exp_cw), 4)
        tok = rep["tokens"]
        self.assertEqual(tok["tokens"], exp_total)
        self.assertEqual(tok["input"], exp_in)
        self.assertEqual(tok["cache_read"], exp_cr)
        self.assertEqual(tok["cache_write"], exp_cw)
        self.assertEqual(tok["output"], exp_out)
        self.assertAlmostEqual(tok["weighted_w"], exp_w, places=2)
        self.assertEqual(tok["peak_ctx_window"], exp_peak_ctx)
        self.assertEqual(tok["cache_hit_ratio"], exp_ratio)
        self.assertEqual(tok["completed_tasks"], 3)
        self.assertEqual(tok["merged_tasks"], 3)
        self.assertAlmostEqual(tok["w_per_completed_task"], round(exp_w / 3, 2), places=2)

        # Restarts & seats health
        rst = rep["restarts"]
        self.assertEqual(rst["opens"], 2)
        self.assertEqual(rst["clean_opens"], 1)
        self.assertEqual(rst["unclean_opens"], 1)
        self.assertEqual(rst["torn_lines"], 1)
        self.assertEqual(rst["seats_reattached"], 1)
        self.assertEqual(rst["seats_gone"], 1)

        # Windowed filtering check
        rep_early = analyze_log(log_path, from_ts=b.base_ts, to_ts=b.base_ts + 150.0)
        self.assertEqual(rep_early["tokens"]["tokens"], 0)
        self.assertEqual(rep_early["collisions"]["detected"], 1)
        self.assertEqual(rep_early["collisions"]["written_behind"], 0)

        # CLI text formatter sanity
        formatted = format_report(rep)
        self.assertIn("Delivery Lag (s):", formatted)
        self.assertIn("Collisions & Drift:", formatted)
        self.assertIn("Tokens & Context:", formatted)
        self.assertNotIn("means not known", formatted)
        self.assertIn("no seat reported its tokens, so 0 here means not known", format_report(rep_early))

    def test_each_act_counts_what_its_seat_had_not_been_told(self) -> None:
        b = _LogBuilder()
        for name in ("ann", "bob"):
            b.add("seat.join", {"seat": f"s-{name}", "agent": name}, dt=0.0, agent=name)
        told = [b.add("claim", {"id": f"c{n}", "key": f"contract/{n}", "priority": "standing", "body": "x"}, dt=1.0 + n, agent="lead") for n in range(3)]
        b.add("resource.tx", {"id": "g0", "op": "refuse", "scope": "b.py", "holder": "ann"}, dt=9.0, agent="ann")  # it took nothing
        b.add("resource.tx", {"id": "g1", "op": "acquire", "scope": "a.py", "holder": "ann"}, dt=71.0, agent="ann")
        b.add("claim", {"id": "k1", "key": "claim/ann/a.py", "body": "x"}, dt=71.1, agent="ann")  # tz's own line beside the claim
        b.add("call", {"tool": "recv", "told_state": told, "told_inbox": []}, dt=72.0, agent="bob")
        b.add("claim", {"id": "p1", "key": "note/x", "body": "x"}, dt=80.0, agent="bob")
        for gid in ("g1", "g2"):  # one done of two files
            b.add("resource.tx", {"id": gid, "op": "release", "scope": gid}, dt=81.0, agent="ann")
        rep = analyze_log(b.write(os.path.join(self.tmp.name, "acts.jsonl")))
        ann, bob = rep["acts"]["ann"], rep["acts"]["bob"]
        self.assertEqual((ann["acts"], ann["behind"], ann["late"], ann["max_not_told"], ann["last"]["what"], ann["last"]["not_told"], ann["last"]["age_s"]), (2, 2, 2, 3, "done", 3, 80.0))
        self.assertEqual((bob["acts"], bob["behind"], bob["last"]["what"], bob["last"]["not_told"]), (1, 0, "put", 0))
        text = format_report(rep)
        self.assertIn("Acts (claim, put, done): 3  with records not told=2  not told for over 60s=2", text)
        self.assertEqual((rep["collisions"]["claims_refused"], rep["collisions"]["detected"]), (1, 0))  # b.py was asked for and refused
        self.assertIn("Collisions & Drift: detected=0  written_behind=0  claims_refused=1", text)
        self.assertIn("late=2/2  most not told=3  at its last act=3 (oldest 80s)", text)
        self.assertNotIn("ignored", text)

    def test_board_duck_typed_fleet_fallback(self) -> None:
        class MemFleet:
            name = "mem"
            seq = 42

            def tasks(self, all: bool = False) -> list[dict[str, Any]]:
                return [
                    {"id": "t1", "key": "k1", "holder": "alice", "status": "running", "writes": ["a.py"], "head": "doing A"},
                    {"id": "t2", "key": "k2", "holder": "bob", "status": "running", "writes": ["a.py"], "head": "doing B"},
                ]

            def agents(self) -> list[dict[str, Any]]:
                return [{"name": "alice", "phase": "working", "holds": ["t1"], "inbox_unread": 2, "behind": 1, "tokens": 500, "ctx_window": 12000}]

            def find(self, kind: str = "claim", limit: int = 200) -> list[dict[str, Any]]:
                return [{"key": "head/main", "kind": "evidence", "priority": "standing", "by": "lead", "seq": 10, "head": "main@1234567"}]

        data = build_board(MemFleet())
        self.assertEqual(data["fleet"], "mem")
        self.assertEqual(len(data["collisions"]), 1)
        md = render_board_markdown(data)
        self.assertIn("head/main", md)
        self.assertIn("Write Collisions", md)

    def test_report_of_10000_events_costs_little_more_than_reading_them(self) -> None:
        b = _LogBuilder(fleet="perf")
        b.add("fleet.open", {"boards": {}, "rights": {}, "admins": ["lead"]}, dt=0.0, agent="coach")
        for idx in range(8):
            b.add("seat.join", {"seat": f"s{idx}", "role": "dev"}, dt=float(idx + 1), agent=f"a{idx}")

        # Build exactly 10,000 events with realistic mix of usage, call, claim, msg, task.note
        t = 10.0
        last_claim = 1
        last_msg_by_agent: dict[str, int] = {}
        while b.seq < 10_000:
            rem = 10_000 - b.seq
            ag = f"a{b.seq % 8}"
            mod = b.seq % 5
            if mod == 0:
                b.add(
                    "usage",
                    {"input": 120, "cache_read": 6000, "cache_write": 250, "output": 90, "ctx_window": 48000},
                    dt=t,
                    agent=ag,
                )
            elif mod == 1:
                last_claim = b.add(
                    "claim",
                    {"key": f"k{b.seq % 20}", "kind": "finding", "priority": "low", "head": "status ok"},
                    dt=t,
                    agent=ag,
                )
            elif mod == 2:
                mseq = b.add("msg", {"to": ag, "body": "sync"}, dt=t, agent="a0")
                last_msg_by_agent[ag] = mseq
            elif mod == 3:
                ms = last_msg_by_agent.pop(ag, None)
                b.add(
                    "call",
                    {"tool": "note", "told_state": [last_claim], "told_inbox": [ms] if ms else []},
                    dt=t,
                    agent=ag,
                )
            else:
                b.add("task.note", {"id": f"t{(b.seq % 8) + 1}", "text": "progress"}, dt=t, agent=ag)
            t += 0.1
            if rem == 1:
                break

        self.assertEqual(b.seq, 10_000)
        log_path = b.write(os.path.join(self.tmp.name, "log10k.jsonl"))

        # Timed against a plain read of the same file, turn by turn, in processor time, so the limit holds on a slow or busy computer too
        rep = analyze_log(log_path)
        self.assertEqual(rep["events"], 10_000)
        self.assertEqual(rep["torn_lines"], 0)

        def plain_read() -> None:
            with open(log_path, encoding="utf-8") as fh:
                for line in fh:
                    json.loads(line)

        def ms(work: Callable[[], object]) -> float:
            t0 = time.process_time()
            work()
            return (time.process_time() - t0) * 1000.0

        pairs = [(ms(lambda: analyze_log(log_path)), ms(plain_read)) for _ in range(9)]
        report_ms, read_ms = (min(side) for side in zip(*pairs))
        self.assertLess(report_ms, 3 * read_ms, f"report {report_ms:.2f} ms, plain read {read_ms:.2f} ms (runs={pairs})")
        self.assertGreater(rep["tokens"]["tokens"], 0)

    def test_watermark_receipts_msg_lifecycle_and_cli_smoke(self) -> None:
        b = _LogBuilder(fleet="wm")
        b.add("fleet.open", {"boards": {}, "rights": {}, "admins": ["lead"]}, dt=0.0, agent="coach")
        b.add("seat.join", {"seat": "s1"}, dt=1.0, agent="alice")
        b.add("seat.join", {"seat": "s2"}, dt=1.0, agent="bob")

        c1 = b.add("claim", {"id": "c1", "key": "rule/1", "kind": "decision", "priority": "standing", "head": "Rule 1"}, dt=10.0, agent="alice")
        m1 = b.add("msg", {"id": "m1", "to": "bob", "body": "Direct 1"}, dt=12.0, agent="alice")
        m2 = b.add("msg", {"id": "m2", "to": "bob", "body": "Direct 2 (cancelled)"}, dt=13.0, agent="alice")
        b.add("msg.cancel", {"id": "m2"}, dt=14.0, agent="alice")

        # bob advances ONLY state_receipt past c1 and m1 -> MUST consume c1 (lag 5s) but NOT m1!
        b.add("call", {"tool": "note", "state_receipt": m2}, dt=15.0, agent="bob")
        # bob reads m1 via msg.read at dt=20 -> msg lag = 8s
        b.add("msg.read", {"id": "m1"}, dt=20.0, agent="bob")

        # Another msg consumed via inbox_receipt watermark
        m3 = b.add("msg", {"id": "m3", "to": "bob", "body": "Direct 3"}, dt=30.0, agent="alice")
        b.add("call", {"tool": "recv", "inbox_receipt": m3}, dt=36.0, agent="bob")  # lag 6s

        # Withdraw c1 -> should disappear from standing claims on board
        b.add("claim", {"key": "rule/1", "priority": "standing", "withdrawn": True}, dt=40.0, agent="alice")
        b.add("fleet.close", {}, dt=41.0, agent="coach")

        log_path = b.write(os.path.join(self.tmp.name, "wm.jsonl"))

        board = build_board(log_path)
        self.assertEqual(board["standing_claims"], [])
        bob_row = next(a for a in board["agents"] if a["name"] == "bob")
        self.assertEqual(bob_row["inbox_unread"], 0)
        self.assertEqual(bob_row["behind"], 0)

        rep = analyze_log(log_path)
        self.assertEqual(rep["lag"]["claim"]["count"], 1)
        self.assertEqual(rep["lag"]["claim"]["p50"], 5.0)
        self.assertEqual(rep["lag"]["msg"]["count"], 2)
        self.assertEqual(rep["lag"]["msg"]["p50"], 7.0)  # median of [6.0, 8.0]
        self.assertEqual(rep["untold"], [])
        self.assertEqual(rep["restarts"]["clean_opens"], 1)
        self.assertEqual(rep["restarts"]["closes"], 1)

        # CLI smoke check for board.main and report.main
        import io
        from contextlib import redirect_stdout
        from tz.cli import log_report as report_mod, status_table as board_mod

        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(board_mod.main([log_path, "--now"]), 0)
        self.assertIn("Fleet `wm`", buf.getvalue())

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            self.assertEqual(report_mod.main([log_path]), 0)
        self.assertIn("Fleet: wm", buf2.getvalue())


if __name__ == "__main__":
    unittest.main()

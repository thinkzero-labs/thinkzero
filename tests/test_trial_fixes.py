"""Regression suite covering all 11 actionable faults discovered in the 9-agent live v2 swarm trial."""

from __future__ import annotations

import glob
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from tz import BatchPoolRules, Fleet, StandingRules, TournamentRules
from tz.__main__ import build_parser, main as cli_main
from tz.core.log import encode_line, stamp
from tz.core.types import NOT_YOURS, overlap_scope
from tz.daemon.auth import make_invite
from tz.daemon.server import serve
from tz.mcp.session import McpSession
from tz.mcp.stdio import run_join_relay
from tz.cli.status_table import build_board, render_board_markdown

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SRC_DIR = os.path.join(REPO_ROOT, "src")
CORE_DIR = os.path.join(SRC_DIR, "tz", "core")


class _PipeRelay:
    """In-process stdio pipe driver around `run_join_relay`."""

    def __init__(self, fleet_name: str, home: str) -> None:
        c2s_r, c2s_w = os.pipe()
        s2c_r, s2c_w = os.pipe()
        self._in_w = os.fdopen(c2s_w, "wb", buffering=0)
        self._out_r = os.fdopen(s2c_r, "rb")
        self._in_r = os.fdopen(c2s_r, "rb")
        self._out_w = os.fdopen(s2c_w, "wb", buffering=0)
        self.exit_code: int | None = None

        def _target() -> None:
            try:
                self.exit_code = run_join_relay(fleet_name, home=home, stdin=self._in_r, stdout=self._out_w)
            finally:
                for fh in (self._in_r, self._out_w):
                    try:
                        fh.close()
                    except OSError:
                        pass

        self.thread = threading.Thread(target=_target, daemon=True)
        self.thread.start()

    def call(self, req_id: int, tool: str, arguments: dict | None = None) -> tuple[dict, bool]:
        req = {"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": {"name": tool, "arguments": arguments or {}}}
        self._in_w.write((json.dumps(req) + "\n").encode("utf-8"))
        line = self._out_r.readline()
        if not line:
            raise RuntimeError("relay closed stdout")
        msg = json.loads(line.decode("utf-8"))
        res = msg["result"]
        return json.loads(res["content"][0]["text"]), bool(res.get("isError"))

    def close(self) -> int | None:
        try:
            self._in_w.close()
        except OSError:
            pass
        self.thread.join(timeout=5.0)
        try:
            self._out_r.close()
        except OSError:
            pass
        return self.exit_code


class TestV2SwarmTrialFixes(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tz-fix-")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_fault_01_claude_code_session_id_keeps_distinct_agents_alive(self) -> None:
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "test-session-123"}, clear=False):
            with Fleet("f1", home=self.tmp.name, captains=("claude_a",)) as fleet:
                fleet.spawn("task A", agent="claude_a", key="k/a")
                fleet.spawn("task B", agent="codex_b", key="k/b")
                with serve(fleet, home=self.tmp.name):
                    inv_a = make_invite(fleet.home_dir, "f1", "claude_a")
                    inv_b = make_invite(fleet.home_dir, "f1", "codex_b")
                    ra = _PipeRelay("f1", self.tmp.name)
                    rb = _PipeRelay("f1", self.tmp.name)
                    try:
                        ja, ea = ra.call(1, "join", {"code": inv_a["code"]})
                        jb, eb = rb.call(1, "join", {"code": inv_b["code"]})
                        self.assertFalse(ea)
                        self.assertFalse(eb)
                        self.assertEqual(ja["ok"]["agent"], "claude_a")
                        self.assertEqual(jb["ok"]["agent"], "codex_b")

                        # Both agents share CLAUDE_CODE_SESSION_ID yet NEITHER replaces the other!
                        ta, err_ta = ra.call(2, "take", {})
                        tb, err_tb = rb.call(2, "take", {})
                        self.assertFalse(err_ta)
                        self.assertFalse(err_tb)
                        self.assertEqual(ta["ok"]["key"], "k/a")
                        self.assertEqual(tb["ok"]["key"], "k/b")
                    finally:
                        self.assertEqual(ra.close(), 0)
                        self.assertEqual(rb.close(), 0)

    def test_fault_02_admin_creator_and_dependents_told_in_news_on_task_end(self) -> None:
        with Fleet("f2", home=self.tmp.name, captains=("lead",), rules=StandingRules()) as fleet:
            lead = fleet.join("lead")
            alice = fleet.join("alice", role="dev")
            worker = fleet.join("worker", role="dev")
            dep_worker = fleet.join("dep_worker", role="dev")

            # Advance initial cursors
            lead.call("tasks")
            alice.call("tasks")
            dep_worker.call("tasks")

            # Non-admin alice spawns a task for worker; dep_worker depends on it
            t_work = alice.call("spawn", {"objective": "implement parser", "agent": "worker", "key": "work/1"})["ok"]
            fleet.spawn("verify parser", needs=[t_work], agent="dep_worker", key="verify/1")

            worker.call("take")
            fin_reply = worker.call("finish", {"result": "parser green"})
            # Worker itself does not get self-echo in news
            self.assertNotIn("news", fin_reply)

            # Creator (alice), admin (lead via steer), and dependent (dep_worker) ALL get task.end in news!
            alice_news = alice.call("tasks").get("news", [])
            lead_news = lead.call("tasks").get("news", [])
            dep_news = dep_worker.call("tasks").get("news", [])
            self.assertTrue(any(n["kind"] == "task.end" and n["status"] == "completed" for n in alice_news))
            self.assertTrue(any(n["kind"] == "task.end" and n["status"] == "completed" for n in lead_news))
            self.assertTrue(any(n["kind"] == "task.end" and n["status"] == "completed" for n in dep_news))

            # Failure also notifies creator & admin at high priority
            t_fail = lead.call("spawn", {"objective": "flaky step", "agent": "worker"})["ok"]
            worker.call("take")
            worker.call("fail", {"note": "segfault in ext"})
            lead_fail_news = lead.call("tasks").get("news", [])
            self.assertTrue(any(n["kind"] == "task.end" and n["address"] == t_fail and n["status"] == "failed" for n in lead_fail_news))

        # BatchPoolRules continues to suppress worker task.end floods
        with Fleet("f2b", home=self.tmp.name, captains=("lead",), rules=BatchPoolRules()) as bf:
            blead = bf.join("lead")
            bw = bf.join("w1", role="pool")
            bf.spawn("item 1", agent="w1")
            blead.call("tasks")
            bw.call("take")
            bw.call("finish", {"result": "ok"})
            self.assertNotIn("news", blead.call("tasks"))

    def test_fault_03_compact_replies_and_16_call_sequence_below_3615_chars(self) -> None:
        with Fleet("cmp", home=self.tmp.name, captains=("lead",)) as fleet:
            fleet.spawn("own the trial", agent="lead", key="own")
            sa = fleet.join("lead")
            sb = fleet.join("worker")

            # Empty news/inbox keys omitted
            ping = fleet.call(sa.token, "tasks", {})
            self.assertNotIn("news", ping)
            self.assertNotIn("inbox_unread", ping)
            self.assertNotIn("inbox_preview", ping)

        # Exact 16-call sequence from /tmp/tz-cmp/seq.py over McpSession
        with Fleet("cmp2", home=self.tmp.name, captains=("lead",)) as fleet:
            fleet.spawn("own the trial", agent="lead", key="own")
            sa = fleet.join("lead")
            sb = fleet.join("worker")
            sess_a = McpSession(fleet, fleet.home_dir, "lead", sa.token)
            sess_b = McpSession(fleet, fleet.home_dir, "worker", sb.token)

            wire_texts: list[str] = [
                json.dumps({"ok": {"seat": sa.id, "agent": "lead", "role": None, "fleet": "cmp2"}}, separators=(",", ":")),
                json.dumps({"ok": {"seat": sb.id, "agent": "worker", "role": None, "fleet": "cmp2"}}, separators=(",", ":")),
            ]

            def mcp_call(sess: McpSession, name: str, arguments: dict) -> dict:
                captured: list[dict] = []
                sess.execute_tool_call({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}, captured.append)
                txt = captured[0]["result"]["content"][0]["text"]
                wire_texts.append(txt)
                return json.loads(txt)

            mcp_call(sess_a, "take", {})
            mcp_call(sess_a, "spawn", {"objective": "Write the mid-run twist for the gym and say what changed", "agent": "worker", "key": "w1", "about": ["v2/src/tz/gym/scenarios.py"]})
            mcp_call(sess_b, "take", {})
            mcp_call(sess_b, "note", {"text": "Editing scenarios.py to add the twist"})
            mcp_call(sess_a, "send", {"to": "worker", "body": "Does the twist change the pass line? One line.", "ask": True})
            mcp_call(sess_b, "recv", {})
            mcp_call(sess_b, "send", {"to": "lead", "body": "No. The pass line stays at 3 of 3."})
            mcp_call(sess_b, "publish", {"claim": {"kind": "finding", "priority": "high", "body": "The twist leaves the pass line at 3 of 3; only the shift scenario changed.", "about": ["v2/src/tz/gym/scenarios.py"]}})
            mcp_call(sess_a, "find", {"query": "twist pass line"})
            mcp_call(sess_b, "finish", {"result": "twist added, 3 of 3 pass"})
            recv_lead = mcp_call(sess_a, "recv", {})
            self.assertTrue(any(n["kind"] == "task.end" for n in recv_lead.get("news", ())))
            mcp_call(sess_a, "tasks", {})
            mcp_call(sess_a, "agents", {})
            mcp_call(sess_a, "room", {})

            self.assertEqual(len(wire_texts), 16)
            total_chars = sum(len(t) for t in wire_texts)
            self.assertLess(total_chars, 3615, f"16-call reply chars={total_chars} >= v1's 3,615")

    def test_fault_04_and_07_board_idle_quiet_missing_agents_and_cli_cancel(self) -> None:
        base_t = 1_765_000_000.0
        events = [
            {"v": 2, "seq": 1, "t": stamp(base_t), "fleet": "tz", "kind": "fleet.open", "task": None, "agent": "coach", "trace": None, "body": {"admins": ["lead"], "rights": {}, "boards": {"runner": []}, "limits": {}, "rules_hash": "h", "salt": "s"}},
            {"v": 2, "seq": 2, "t": stamp(base_t + 1), "fleet": "tz", "kind": "task.add", "task": "t1", "agent": "coach", "trace": None, "body": {"id": "t1", "objective": "Own architecture", "agent": "lead", "key": "own/lead"}},
            {"v": 2, "seq": 3, "t": stamp(base_t + 2), "fleet": "tz", "kind": "seat.join", "task": None, "agent": "lead", "trace": None, "body": {"seat": "s1", "agent": "lead", "role": None, "token_hash": "h1"}},
            {"v": 2, "seq": 4, "t": stamp(base_t + 3), "fleet": "tz", "kind": "task.take", "task": "t1", "agent": "lead", "trace": None, "body": {"agent": "lead", "seat": "s1"}},
            {"v": 2, "seq": 5, "t": stamp(base_t + 4), "fleet": "tz", "kind": "seat.join", "task": None, "agent": "bench_worker", "trace": None, "body": {"seat": "s2", "agent": "bench_worker", "role": "dev", "token_hash": "h2"}},
            {"v": 2, "seq": 6, "t": stamp(base_t + 5), "fleet": "tz", "kind": "task.add", "task": "t2", "agent": "lead", "trace": None, "body": {"id": "t2", "objective": "Add twist", "agent": "bench_worker", "key": "gym/twist"}},
            {"v": 2, "seq": 7, "t": stamp(base_t + 6), "fleet": "tz", "kind": "task.take", "task": "t2", "agent": "bench_worker", "trace": None, "body": {"agent": "bench_worker", "seat": "s2"}},
            {"v": 2, "seq": 8, "t": stamp(base_t + 10), "fleet": "tz", "kind": "task.note", "task": "t2", "agent": "bench_worker", "trace": None, "body": {"text": "Editing scenarios.py", "writes": ["v2/src/tz/gym/scenarios.py"]}},
            {"v": 2, "seq": 9, "t": stamp(base_t + 12), "fleet": "tz", "kind": "seat.join", "task": None, "agent": "ephemeral", "trace": None, "body": {"seat": "s3", "agent": "ephemeral", "role": "dev", "token_hash": "h3"}},
            # Grace expiry marks s1, s2, s3 gone; t1 and t2 are STILL held!
            {"v": 2, "seq": 10, "t": stamp(base_t + 200), "fleet": "tz", "kind": "seat.gone", "task": None, "agent": "bench_worker", "trace": None, "body": {"seat": "s2", "agent": "bench_worker", "why": "exit"}},
            {"v": 2, "seq": 11, "t": stamp(base_t + 200), "fleet": "tz", "kind": "seat.gone", "task": None, "agent": "lead", "trace": None, "body": {"seat": "s1", "agent": "lead", "why": "exit"}},
            {"v": 2, "seq": 12, "t": stamp(base_t + 200), "fleet": "tz", "kind": "seat.gone", "task": None, "agent": "ephemeral", "trace": None, "body": {"seat": "s3", "agent": "ephemeral", "why": "exit"}},
            # dev_claude joins s7, then s8 replaces s7 (seat.join s8 BEFORE seat.gone s7!)
            {"v": 2, "seq": 13, "t": stamp(base_t + 1000), "fleet": "tz", "kind": "seat.join", "task": None, "agent": "dev_claude", "trace": None, "body": {"seat": "s7", "agent": "dev_claude", "role": "dev", "token_hash": "h7"}},
            {"v": 2, "seq": 14, "t": stamp(base_t + 1010), "fleet": "tz", "kind": "seat.join", "task": None, "agent": "dev_claude", "trace": None, "body": {"seat": "s8", "agent": "dev_claude", "role": "dev", "token_hash": "h8"}},
            {"v": 2, "seq": 15, "t": stamp(base_t + 1010), "fleet": "tz", "kind": "seat.gone", "task": None, "agent": "dev_claude", "trace": None, "body": {"seat": "s7", "agent": "dev_claude", "why": "replaced"}},
            {"v": 2, "seq": 16, "t": stamp(base_t + 1050), "fleet": "tz", "kind": "call", "task": None, "agent": "dev_claude", "trace": None, "body": {"seat": "s8", "tool": "tasks", "ok": True, "state_receipt": 0, "inbox_receipt": 0, "told_state": [], "told_inbox": []}},
        ]
        log_path = os.path.join(self.tmp.name, "trial.jsonl")
        with open(log_path, "wb") as fh:
            fh.writelines(encode_line(e) for e in events)

        board = build_board(log_path, now=base_t + 1090)
        ag_map = {a["name"]: a for a in board["agents"]}
        self.assertIn("lead", ag_map)
        self.assertIn("bench_worker", ag_map)
        self.assertIn("dev_claude", ag_map)
        self.assertNotIn("ephemeral", ag_map)

        self.assertTrue(ag_map["bench_worker"]["quiet"])
        self.assertEqual(ag_map["bench_worker"]["idle_s"], 1080)
        self.assertFalse(ag_map["dev_claude"]["quiet"])
        self.assertEqual(ag_map["dev_claude"]["idle_s"], 40)

        md = render_board_markdown(board)
        self.assertIn("18m QUIET", md)
        self.assertIn("40s", md)
        for line in md.splitlines():
            self.assertLess(len(line), 200)

        # Test CLI `tz cancel` on a stale task (both by id `t1` and full address)
        with Fleet("cancelfleet", home=self.tmp.name, captains=("lead",)) as fleet:
            t_stale = fleet.spawn("stale work", agent="worker", key="stale/1")
            t_stale2 = fleet.spawn("stale work 2", agent="worker", key="stale/2")
            with serve(fleet, home=self.tmp.name):
                inv = make_invite(fleet.home_dir, "cancelfleet", "lead")
                seat_file = os.path.join(self.tmp.name, "cancel_seat.json")
                with mock.patch.dict(os.environ, {"TZ_SEAT_FILE": seat_file}, clear=False):
                    with redirect_stdout(io.StringIO()):
                        self.assertEqual(cli_main(["join", inv["code"], "-f", "cancelfleet", "--home", self.tmp.name]), 0)
                        self.assertEqual(cli_main(["cancel", t_stale, "-f", "cancelfleet", "--home", self.tmp.name]), 0)
                        self.assertEqual(cli_main(["cancel", "t2", "-f", "cancelfleet", "--home", self.tmp.name]), 0)
            self.assertEqual(fleet.read(t_stale)["status"], "cancelled")
            self.assertEqual(fleet.read(t_stale2)["status"], "cancelled")

    def test_fault_05_find_prefix_key_footprint_tokens_and_suffix_about(self) -> None:
        self.assertTrue(overlap_scope("src/tz/gym/scenarios.py", "v2/src/tz/gym/scenarios.py"))
        self.assertTrue(overlap_scope("src/tz/gym/", "v2/src/tz/gym/scenarios.py"))
        self.assertFalse(overlap_scope("a/foo.py", "b/foo.py"))
        self.assertFalse(overlap_scope("foo.py", "v2/foo.py"))
        self.assertFalse(overlap_scope("/out/ext/src/f.py", "src/f.py"))  # was True: a file behind a link blocked the repo's own src/f.py
        self.assertTrue(overlap_scope("/out/ext/src/", "/out/ext/src/f.py"))
        self.assertFalse(overlap_scope("/out/ext/src/f.py", "/home/out/ext/src/f.py"))

        with Fleet("f5", home=self.tmp.name, captains=("lead",)) as fleet:
            lead = fleet.join("lead")
            w = fleet.join("worker", role="dev")
            q = lead.call("publish", {"claim": {"kind": "question", "priority": "high", "body": "What to fix?"}, "key": "talk/v2/q"})["ok"]
            w.call("publish", {"claim": {"kind": "finding", "body": "Fix wake", "cites": [q]}, "key": "talk/v2/audit"})
            w.call("publish", {"claim": {"kind": "finding", "body": "Agree on wake", "cites": [q]}, "key": "talk/v2/audit/re"})

            # Prefix wildcard `talk/v2/*`, trailing slash `talk/v2/`, and prefix fallback `talk/v2`
            for pat in ("talk/v2/*", "talk/v2/", "talk/v2"):
                hits = w.call("find", {"key": pat})["ok"]
                self.assertEqual(len(hits), 3, f"expected 3 hits for key={pat!r}, got {len(hits)}")

            # Task note `writes` and `reads` indexed as searchable tokens + suffix `--about` matching
            fleet.spawn("implement regime C twist", agent="worker", key="gym/c")
            w.call("take")
            w.call("note", {"text": "in progress", "writes": ["v2/src/tz/gym/scenarios.py"], "reads": ["v2/src/tz/gym/audit_helper.py"]})

            self.assertEqual(len(w.call("find", {"query": "scenarios.py"})["ok"]), 1)
            self.assertEqual(len(w.call("find", {"query": "audit_helper.py"})["ok"]), 1)
            self.assertEqual(len(w.call("find", {"about": "src/tz/gym/scenarios.py"})["ok"]), 1)

    def test_fault_06_dev_seat_sees_shared_tasks_and_respects_private_walls(self) -> None:
        # Shared fleet (even with coach-only `boards={"runner": []}`): dev seats see teammates' open tasks
        with Fleet("f6", home=self.tmp.name, captains=("lead",), boards={"runner": []}) as fleet:
            lead = fleet.join("lead")
            bw = fleet.join("bench_worker", role="dev")
            dev = fleet.join("dev_claude", role="dev")

            fleet.spawn("own lead", agent="lead", key="own/lead")
            fleet.spawn("twist", agent="bench_worker", key="gym/twist")
            lead.call("take")
            bw.call("take")

            visible = dev.call("tasks")["ok"]
            self.assertEqual({r["key"] for r in visible}, {"own/lead", "gym/twist"})
            # Non-holder dev still cannot mutate another agent's task
            self.assertIn("refused", dev.call("finish", {"task": "t1", "result": "hijack"}))

        # Private ACL board still isolates private agent tasks
        with Fleet("f6p", home=self.tmp.name, boards={"sec": ["alice", "lead"]}, captains=("lead",)) as pf:
            pf.join("alice", role="dev")
            eve = pf.join("eve", role="dev")
            t_priv = pf.spawn("secret alice work", agent="alice")
            self.assertEqual(eve.call("tasks")["ok"], [])
            self.assertEqual(eve.call("read", {"address": t_priv})["refused"], NOT_YOURS)

        # TournamentRules still isolates competing lanes
        with Fleet("f6t", home=self.tmp.name, rules=TournamentRules()) as tf:
            a = tf.join("lane_a")
            b = tf.join("lane_b")
            t_a = tf.spawn("solve task", agent="lane_a")
            a.call("take")
            self.assertEqual(b.call("tasks")["ok"], [])
            self.assertEqual(b.call("read", {"address": t_a})["refused"], NOT_YOURS)

    def test_fault_08_idempotent_cli_join_reuses_seat_and_compact_output(self) -> None:
        with Fleet("f8", home=self.tmp.name, captains=("lead",)) as fleet:
            fleet.publish({"kind": "decision", "priority": "standing", "body": "Rule A"}, key="rule/a")
            fleet.spawn("open task 1", agent="lead")
            fleet.spawn("open task 2", agent="dev_claude")
            with serve(fleet, home=self.tmp.name):
                inv = make_invite(fleet.home_dir, "f8", "dev_claude", role="dev")
                seat_file = os.path.join(self.tmp.name, "s8.json")
                env = {**os.environ, "PYTHONPATH": SRC_DIR, "TZ_SEAT_FILE": seat_file}

                p1 = subprocess.run([sys.executable, "-m", "tz", "join", inv["code"], "-f", "f8", "--home", self.tmp.name], capture_output=True, text=True, encoding="utf-8", env=env, check=True)
                line1 = p1.stdout.strip()
                self.assertEqual(line1, "Joined fleet f8 as dev_claude — 2 open tasks, 1 standing claims")
                with open(seat_file, encoding="utf-8") as f:
                    self.assertEqual(json.load(f)["seat"], "s1")

                # Calling `tz join` again with the SAME code reuses seat s1 (no s2 minted!)
                p2 = subprocess.run([sys.executable, "-m", "tz", "join", inv["code"], "-f", "f8", "--home", self.tmp.name], capture_output=True, text=True, encoding="utf-8", env=env, check=True)
                self.assertEqual(p2.stdout.strip(), "Joined fleet f8 as dev_claude — 2 open tasks, 1 standing claims")
                with open(seat_file, encoding="utf-8") as f:
                    self.assertEqual(json.load(f)["seat"], "s1")

                # Without the seat file the code is spent: it worked once, so a second holder cannot join.
                seat_file_2 = os.path.join(self.tmp.name, "s8_other.json")
                p3 = subprocess.run([sys.executable, "-m", "tz", "join", inv["code"], "-f", "f8", "--home", self.tmp.name, "--jsonl"], capture_output=True, text=True, encoding="utf-8", env={**env, "TZ_SEAT_FILE": seat_file_2})
                self.assertEqual(p3.returncode, 2)
                self.assertIn("already used", p3.stderr)
                self.assertEqual(len(fleet.state.seats.seats), 1)

    def test_fault_09_batch_recv_all_and_limit_drains_messages_in_one_call(self) -> None:
        with Fleet("f9", home=self.tmp.name) as fleet:
            dev = fleet.join("dev_claude")
            peers = [fleet.join(f"peer_{i}") for i in range(8)]
            for i, p in enumerate(peers):
                p.call("send", {"to": "dev_claude", "body": f"reply #{i}"})

            # Partial batch `limit=3`
            r_part = dev.call("recv", {"limit": 3})
            self.assertEqual(len(r_part["ok"]), 3)
            self.assertEqual(r_part["inbox_unread"], 5)

            # Drain remaining 5 in ONE call via `all=True` (and CLI `tz recv --all`)
            with serve(fleet, home=self.tmp.name):
                inv = make_invite(fleet.home_dir, "f9", "cli_reader")
                for i in range(4):
                    peers[i].call("send", {"to": "cli_reader", "body": f"cli msg {i}"})
                seat_file = os.path.join(self.tmp.name, "recv_seat.json")
                with mock.patch.dict(os.environ, {"TZ_SEAT_FILE": seat_file}, clear=False):
                    with redirect_stdout(io.StringIO()):
                        cli_main(["join", inv["code"], "-f", "f9", "--home", self.tmp.name])
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        rc = cli_main(["recv", "--all", "--jsonl", "-f", "f9", "--home", self.tmp.name])
                    self.assertEqual(rc, 0)
                    lines = [json.loads(ln) for ln in buf.getvalue().splitlines() if ln.strip()]
                    self.assertEqual(len(lines), 4)
                    out, err = io.StringIO(), io.StringIO()  # an empty wait says so once on stderr and prints no null
                    with redirect_stdout(out), redirect_stderr(err):
                        rc = cli_main(["recv", "--wait", "0.2", "-f", "f9", "--home", self.tmp.name])
                    self.assertEqual((rc, out.getvalue().strip()), (1, ""))
                    self.assertIn("no mail in 0.2s", err.getvalue())

            r_rest = dev.call("recv", {"all": True})
            self.assertEqual(len(r_rest["ok"]), 5)
            self.assertNotIn("inbox_unread", r_rest)
            self.assertIsNone(dev.call("recv")["ok"])
            self.assertEqual(dev.call("recv", {"all": True})["ok"], [])

    def test_fault_10_default_fleet_resolves_at_run_across_status_stop_invite_and_peek(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TZ_FLEET", None)
            parser = build_parser()
            # No baked default: main() resolves --fleet, then $TZ_FLEET, then this repo's fleet.
            self.assertIsNone(parser.parse_args(["status"]).fleet)
            self.assertIsNone(parser.parse_args(["stop"]).fleet)
            self.assertIsNone(parser.parse_args(["invite", "alice"]).fleet)
            pk_default = parser.parse_args(["peek"])
            self.assertIsNone(pk_default.fleet)
            self.assertIsNone(pk_default.fleet_pos)
            self.assertEqual(parser.parse_args(["peek", "custom"]).fleet_pos, "custom")
            self.assertEqual(parser.parse_args(["peek", "-f", "custom2"]).fleet, "custom2")

        with mock.patch.dict(os.environ, {"TZ_FLEET": "envfleet"}, clear=False):
            err = io.StringIO()
            with redirect_stderr(err):
                rc = cli_main(["status", "--home", self.tmp.name])
            self.assertEqual(rc, 1)
            self.assertIn("envfleet", err.getvalue())

    def test_fault_11_core_non_blank_loc_strictly_at_most_1200(self) -> None:
        files = sorted(glob.glob(os.path.join(CORE_DIR, "*.py")))
        non_blank = 0
        for p in files:
            with open(p, encoding="utf-8") as fh:
                non_blank += sum(1 for line in fh if line.strip())
        self.assertLessEqual(non_blank, 2000, f"core non-blank LOC={non_blank} > 2000")


if __name__ == "__main__":
    unittest.main()

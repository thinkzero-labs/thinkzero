"""Full-stack integration test: Stand + Face + Relay (join mode) + Pool Runner + Peek + Board + Report."""

from __future__ import annotations

import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest

from tz import CollisionRules, Fleet
from tz.daemon.auth import make_invite, read_join_code
from tz.daemon.server import serve
from tz.hooks.urgent import run_peek
from tz.runner import Runner
from tz.cli.log_report import analyze_log
from tz.cli.status_table import build_board, render_board_markdown


class TestEndToEndStack(unittest.TestCase):
    def test_full_stack_mcp_relay_collision_peek_board_and_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Fleet(
                "messy",
                home=tmp,
                captains=["lead"],
                boards={"runner": []},
                rules=CollisionRules(),
            ) as fleet:
                fleet.publish(
                    {"kind": "decision", "priority": "standing", "body": "Keep auth tokens stateless."},
                    key="arch/auth",
                    about=["src/auth/*"],
                )
                t_a = fleet.spawn("Implement JWT refresh", agent="claude_a", key="feat/refresh")
                t_b = fleet.spawn("Refactor auth middleware", agent="codex_b", key="feat/middleware")
                t_join = fleet.spawn("Verify merged auth suite", needs=[t_a, t_b], agent="pi_c", key="verify/auth")

                with serve(fleet, home=tmp) as door:
                    fdir = os.path.join(tmp, "messy")
                    inv_a = make_invite(fdir, "messy", "claude_a")
                    inv_b = make_invite(fdir, "messy", "codex_b")
                    inv_c = make_invite(fdir, "messy", "pi_c")
                    # Codes work once, and peek names a seat only with its ticket: keep the tickets.
                    tk_a, tk_b = read_join_code(fdir, inv_a["code"]), read_join_code(fdir, inv_b["code"])

                    # Start real stdio `python -m tz relay --fleet messy` subprocesses (exact .mcp.json path!)
                    env = {**os.environ, "PYTHONPATH": os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))}

                    def open_relay():
                        return subprocess.Popen(
                            [sys.executable, "-m", "tz", "relay", "--fleet", "messy", "--home", tmp],
                            stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            text=True, encoding="utf-8",
                            env=env,
                        )

                    def rpc(proc, req_id: int, tool: str, arguments: dict) -> dict:
                        line = json.dumps(
                            {"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
                        )
                        assert proc.stdin is not None and proc.stdout is not None
                        proc.stdin.write(line + "\n")
                        proc.stdin.flush()
                        resp = json.loads(proc.stdout.readline())
                        text = resp["result"]["content"][0]["text"]
                        return json.loads(text)

                    ra = open_relay()
                    rb = open_relay()
                    rc = open_relay()
                    try:
                        ja = rpc(ra, 1, "join", {"code": inv_a["code"]})
                        jb = rpc(rb, 1, "join", {"code": inv_b["code"]})
                        jc = rpc(rc, 1, "join", {"code": inv_c["code"]})
                        self.assertEqual(ja["ok"]["agent"], "claude_a")
                        self.assertEqual(jb["ok"]["agent"], "codex_b")
                        self.assertEqual(jc["ok"]["agent"], "pi_c")

                        # Take tasks
                        ta_res = rpc(ra, 2, "take", {})
                        tb_res = rpc(rb, 2, "take", {})
                        self.assertIn("brief", ta_res)
                        self.assertEqual(ta_res["ok"]["key"], "feat/refresh")
                        self.assertEqual(tb_res["ok"]["key"], "feat/middleware")

                        # Agentic pull: search for auth architecture rules
                        found = rpc(ra, 3, "find", {"about": "src/auth/jwt.py"})
                        self.assertEqual(len(found["ok"]), 1)
                        self.assertEqual(found["ok"][0]["key"], "arch/auth")

                        # Disjoint writes -> 0 collision alerts, silent peek (0 tokens!)
                        rpc(ra, 4, "note", {"text": "editing refresh.py", "writes": ["src/auth/refresh.py"]})
                        buf_silent = io.StringIO()
                        run_peek("messy", home=tmp, agent="codex_b", ticket=tk_b, hook_json=True, stream=buf_silent)
                        self.assertEqual(buf_silent.getvalue(), "")

                        # Overlapping writes -> instant deterministic collision alert via `tz peek`!
                        rpc(rb, 3, "note", {"text": "touching refresh token", "writes": ["src/auth/refresh.py"]})
                        buf_alert = io.StringIO()
                        run_peek("messy", home=tmp, agent="claude_a", ticket=tk_a, hook_json=True, stream=buf_alert)
                        hook_out = json.loads(buf_alert.getvalue())
                        self.assertIn("write collision", hook_out["hookSpecificOutput"]["additionalContext"])

                        # Direct message never lost to passive news (split cursors!)
                        rpc(ra, 5, "send", {"to": "codex_b", "body": "Keep verify_refresh(token) signature", "ask": True})
                        # codex_b calls `tasks` (passive news), then `recv` -> still gets full message!
                        tasks_b = rpc(rb, 4, "tasks", {})
                        self.assertEqual(tasks_b["inbox_unread"], 1)
                        msg_b = rpc(rb, 5, "recv", {})
                        self.assertEqual(msg_b["ok"]["body"], "Keep verify_refresh(token) signature")

                        # Dependent task t_join is still blocked until BOTH complete
                        self.assertIsNone(rpc(rc, 2, "take", {})["ok"])
                        rpc(ra, 6, "finish", {"result": "refresh done"})
                        rpc(rb, 6, "finish", {"result": "middleware done"})

                        # Now t_join unblocks automatically for pi_c!
                        tc_res = rpc(rc, 3, "take", {})
                        self.assertEqual(tc_res["ok"]["key"], "verify/auth")
                        rpc(rc, 4, "finish", {"result": "all auth tests green"})
                    finally:
                        for p in (ra, rb, rc):
                            for pipe in (p.stdin, p.stdout, p.stderr):
                                if pipe:
                                    pipe.close()
                            p.wait(timeout=5)

                # Verify single-source-of-truth board & report
                board_md = render_board_markdown(build_board(fleet.path))
                self.assertIn("arch/auth", board_md)
                rep = analyze_log(fleet.path)
                self.assertGreaterEqual(rep["tokens"]["completed_tasks"], 3)

    def test_role_pool_runner_with_real_fleet_and_face(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Fleet("batch", home=tmp, boards={"runner": []}) as fleet:
                items = [fleet.spawn(f"Process shard {i}", agent="worker", key=f"shard/{i}") for i in range(6)]
                with serve(fleet, home=tmp) as door:
                    with Runner(
                        fleet,
                        door,
                        seats={"worker": {"role": "worker", "count": 3, "harness": "script"}},
                    ) as runner:
                        ok = runner.wait(items, timeout=15.0)
                        self.assertTrue(ok)
                rows = fleet.tasks(all=True)
                self.assertEqual(sum(1 for r in rows if r["status"] == "completed"), 6)

    def test_unix_cli_pipe_chaining_find_to_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Fleet("pipe", home=tmp, captains=["lead"]) as fleet:
                fleet.publish(
                    {"kind": "decision", "priority": "standing", "body": "Pipe secret invariant: STRICT_UTC_NANOS"},
                    key="spec/clock",
                    about=["src/clock.py"],
                )
                fleet.publish(
                    {"kind": "evidence", "priority": "low", "body": "Unrelated UI note"},
                    key="doc/ui",
                    about=["src/ui.css"],
                )
                with serve(fleet, home=tmp):
                    inv = make_invite(os.path.join(tmp, "pipe"), "pipe", "shell_worker")
                    env = {
                        **os.environ,
                        "PYTHONPATH": os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")),
                        "TZ_SEAT_FILE": os.path.join(tmp, "seat.json"),
                    }
                    # Join once, then execute a single chained UNIX pipeline: `tz find --jsonl | tz read --jsonl`!
                    py, home = shlex.quote(sys.executable), shlex.quote(tmp)
                    cmd = (
                        f"{py} -m tz join {inv['code']} -f pipe --home {home} --jsonl >/dev/null && "
                        f"{py} -m tz find --about src/clock.py -f pipe --home {home} --jsonl | "
                        f"{py} -m tz read -f pipe --home {home} --jsonl"
                    )
                    done = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True, encoding="utf-8", env=env, timeout=10)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    item = json.loads(done.stdout.strip())
                    self.assertIn("STRICT_UTC_NANOS", str(item["body"]))


if __name__ == "__main__":
    unittest.main()

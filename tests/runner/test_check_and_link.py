"""Tests for src/tz/runner/check.py: injection rejection, git archive checks, link drop exactly-once, perf fix, link."""

from __future__ import annotations

import json
import os
import socket
import stat
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from typing import Any

from tz.runner.check import (
    BAD,
    REFUSED,
    SSH_OPTIONS,
    BadCheck,
    CheckSeat,
    Link,
    argv_for,
    load_check_list,
    parse_objective,
    round_argv,
    run_check_seat,
    run_link,
    task_id,
)

# Standalone stdio MCP relay speaking to our local test Unix socket server (zero dep on face/relay.py).
_TEST_RELAY_CODE = """
import json, socket, sys

sock_path = sys.argv[1]
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.connect(sock_path)
sf = s.makefile("rwb")

for raw in sys.stdin.buffer:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line.decode("utf-8"))
    if "id" not in msg:
        continue
    sf.write((json.dumps(msg) + "\\n").encode("utf-8"))
    sf.flush()
    reply = sf.readline()
    if not reply:
        sys.exit(1)
    sys.stdout.buffer.write(reply)
    sys.stdout.buffer.flush()
"""


class FakeCheckServer:
    """In-process Unix-socket MCP JSON-RPC server for end-to-end CheckSeat tests."""

    def __init__(self, sock_path: str) -> None:
        self.path = sock_path
        self._lock = threading.Lock()
        self._cv = threading.Condition(self._lock)
        self._stop = threading.Event()
        self._tasks: dict[str, dict[str, Any]] = {}
        self._seq = 0
        self._news: list[dict[str, Any]] = []
        self._conns: list[socket.socket] = []

        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.completions: list[tuple[str, Any]] = []
        self.drop_after_finish_commit: set[str] = set()
        self.park_on_disconnect = False
        self.finish_idempotent = False

        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(self.path)
        self._srv.listen(16)
        self._srv.settimeout(0.1)
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def spawn(self, objective: str) -> str:
        with self._cv:
            self._seq += 1
            addr = f"tz://demo/task/t{self._seq}"
            self._tasks[addr] = {
                "address": addr,
                "objective": objective,
                "status": "ready",
                "result": None,
                "fail_note": None,
            }
            self._news.append({"kind": "task.add", "task": addr})
            self._cv.notify_all()
            return addr

    def cancel(self, addr: str) -> None:
        with self._cv:
            self._tasks[addr]["status"] = "cancelled"
            self._cv.notify_all()

    def task(self, addr: str) -> dict[str, Any]:
        with self._lock:
            return dict(self._tasks[addr])

    def drop_all_connections(self) -> None:
        with self._cv:
            for c in list(self._conns):
                try:
                    c.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    c.close()
                except OSError:
                    pass
            if self.park_on_disconnect:
                for t in self._tasks.values():
                    if t["status"] == "running":
                        t["status"] = "ready"
            self._cv.notify_all()

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self._lock:
                self._conns.append(conn)
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        try:
            with conn, conn.makefile("rwb") as fh:
                for raw in fh:
                    req = json.loads(raw.decode("utf-8"))
                    rid = req["id"]
                    method = req["method"]
                    if method == "initialize":
                        res: dict[str, Any] = {"protocolVersion": "2025-06-18", "capabilities": {}}
                    elif method == "tools/call":
                        name = req["params"]["name"]
                        args = req["params"].get("arguments") or {}
                        payload, drop_now = self._tool(name, args)
                        if drop_now:
                            # Simulate SSH drop right AFTER server committed `finish` and BEFORE reply returned!
                            return
                        res = {"content": [{"type": "text", "text": json.dumps(payload)}]}
                    else:
                        res = {}
                    fh.write((json.dumps({"jsonrpc": "2.0", "id": rid, "result": res}) + "\n").encode("utf-8"))
                    fh.flush()
        except OSError:
            pass
        finally:
            with self._lock:
                if conn in self._conns:
                    self._conns.remove(conn)

    def _tool(self, name: str, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        with self._cv:
            self.calls.append((name, dict(args)))
            if name == "take":
                self._news.clear()
                for t in self._tasks.values():
                    if t["status"] == "ready":
                        t["status"] = "running"
                        return {"ok": dict(t), "news": []}, False
                return {"ok": None, "news": []}, False

            if name == "recv":
                wait = float(args.get("wait") or 0)
                if wait > 0 and not self._news:
                    deadline = time.monotonic() + wait
                    while not self._news and not self._stop.is_set():
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            break
                        self._cv.wait(rem)
                news = list(self._news)
                self._news.clear()
                return {"ok": None, "news": news}, False

            if name == "note":
                return {"ok": True, "news": []}, False

            if name == "read":
                addr = args.get("address")
                if addr in self._tasks:
                    return {"ok": dict(self._tasks[addr]), "news": []}, False
                return {"refused": "not found"}, False

            if name == "fail":
                addr = args["task"]
                self._tasks[addr]["status"] = "failed"
                self._tasks[addr]["fail_note"] = args.get("note")
                return {"ok": True, "news": []}, False

            if name == "finish":
                addr = args["task"]
                t = self._tasks[addr]
                if t["status"] == "cancelled":
                    return {"refused": f"finish: {addr} is cancelled"}, False
                if t["status"] == "completed":
                    if self.finish_idempotent:
                        return {"ok": True, "news": []}, False
                    return {"refused": f"finish: {addr} is completed"}, False
                if t["status"] != "running":
                    return {"refused": f"finish: seat does not hold {addr} (status={t['status']})"}, False
                t["status"] = "completed"
                t["result"] = args["result"]
                self.completions.append((addr, args["result"]))
                drop_now = addr in self.drop_after_finish_commit
                self.drop_after_finish_commit.discard(addr)
                return {"ok": True, "news": []}, drop_now

            return {"refused": f"unknown tool {name}"}, False

    def close(self) -> None:
        with self._cv:
            self._stop.set()
            self._cv.notify_all()
        self.drop_all_connections()
        try:
            self._srv.close()
        except OSError:
            pass
        self._thread.join(2.0)


def _git(cwd: str, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    p = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8", check=True)
    return p.stdout.strip()


def _until(pred: Any, timeout: float = 10.0, msg: str = "condition timed out") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(0.02)
    raise AssertionError(msg)


class TestObjectiveValidation(unittest.TestCase):
    def setUp(self) -> None:
        self.checks = {"unit": ["python3.12", "-m", "unittest"], "rl": ["python3.12", "eval.py", "{commit}", "{inputs}"]}
        self.good_sha = "a" * 40

    def test_valid_objectives_with_and_without_inputs(self) -> None:
        name, sha, inputs = parse_objective(json.dumps({"check": "unit", "commit": self.good_sha}), self.checks)
        self.assertEqual((name, sha, inputs), ("unit", self.good_sha, None))

        name2, sha2, inputs2 = parse_objective(
            json.dumps({"check": "rl", "commit": self.good_sha, "inputs": {"seed": 7, "env": "two-input", "strict": True}}),
            self.checks,
        )
        self.assertEqual(name2, "rl")
        self.assertEqual(sha2, self.good_sha)
        self.assertEqual(inputs2, {"seed": 7, "env": "two-input", "strict": True})

    def test_rejects_shell_injection_bad_sha_and_branch_names(self) -> None:
        bad_objectives = [
            "not json",
            json.dumps({"check": "unit; touch /tmp/pwn", "commit": self.good_sha}),
            json.dumps({"check": "$(whoami)", "commit": self.good_sha}),
            json.dumps({"check": "unknown", "commit": self.good_sha}),
            json.dumps({"check": "unit", "commit": "main"}),
            json.dumps({"check": "unit", "commit": "HEAD"}),
            json.dumps({"check": "unit", "commit": "refs/heads/main"}),
            json.dumps({"check": "unit", "commit": "--upload-pack=evil"}),
            json.dumps({"check": "unit", "commit": "A" * 40}),          # uppercase rejected
            json.dumps({"check": "unit", "commit": "a" * 39}),          # short SHA rejected
            json.dumps({"check": "unit", "commit": "a" * 41}),          # overlong SHA rejected
            json.dumps({"check": "unit", "commit": self.good_sha, "extra": 1}),
            json.dumps({"check": "unit", "commit": self.good_sha, "inputs": ["not", "a", "dict"]}),
            json.dumps({"check": "unit", "commit": self.good_sha, "inputs": {"bad key": "x"}}),
            json.dumps({"check": "unit", "commit": self.good_sha, "inputs": {"k": {"nested": 1}}}),
            json.dumps({"check": "unit", "commit": self.good_sha, "inputs": {"k": "bad\x00nul"}}),
            '{"check":"unit","check":"unit","commit":"' + self.good_sha + '"}',  # duplicate key
        ]
        for obj in bad_objectives:
            with self.subTest(obj=obj):
                with self.assertRaises(BadCheck):
                    parse_objective(obj, self.checks)

    def test_argv_for_nice_and_taskset_and_slots(self) -> None:
        argv = argv_for(self.checks, "rl", self.good_sha, cores="0-3", nice=12, inputs_file="/tmp/in.json")
        self.assertEqual(argv, ["taskset", "-c", "0-3", "nice", "-n", "12", "python3.12", "eval.py", self.good_sha, "/tmp/in.json"])


@unittest.skipUnless(shutil.which("git"), "git is not on PATH")
class TestCheckSeatEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

        # Build a real local git repository with 2 commits and a bare mirror.
        work_repo = os.path.join(self.tmp.name, "src_repo")
        os.makedirs(work_repo)
        _git(work_repo, "init", "-b", "main")
        self.marker_dir = os.path.join(self.tmp.name, "markers")
        os.makedirs(self.marker_dir)

        check_script = textwrap.dedent(
            """
            import json, os, sys, time
            marker_dir = sys.argv[1]
            delay = float(sys.argv[2])
            commit = sys.argv[3]
            with open("VERSION", encoding="utf-8") as fh:
                ver = fh.read().strip()
            with open(os.path.join(marker_dir, f"{os.getpid()}.{time.time_ns()}"), "w") as fh:
                fh.write(f"{ver}:{commit}\\n")
            if delay > 0:
                time.sleep(delay)
            inputs_data = None
            inp_path = os.environ.get("TZ_CHECK_INPUTS")
            if inp_path and os.path.isfile(inp_path):
                with open(inp_path, encoding="utf-8") as fh:
                    inputs_data = json.load(fh)
            print(f"VERSION {ver}")
            print(f"HOME {os.environ['HOME']}")
            print(f"TMPDIR {os.environ['TMPDIR']}")
            print(f"INPUTS {json.dumps(inputs_data, sort_keys=True)}")
            print("Ran 1 test in 0.001s")
            print("OK")
            """
        )
        with open(os.path.join(work_repo, "run_check.py"), "w", encoding="utf-8") as fh:
            fh.write(check_script)
        with open(os.path.join(work_repo, "VERSION"), "w", encoding="utf-8") as fh:
            fh.write("v1\n")
        _git(work_repo, "add", ".")
        _git(work_repo, "commit", "-m", "v1")
        self.sha1 = _git(work_repo, "rev-parse", "HEAD")

        with open(os.path.join(work_repo, "VERSION"), "w", encoding="utf-8") as fh:
            fh.write("v2\n")
        _git(work_repo, "add", "VERSION")
        _git(work_repo, "commit", "-m", "v2")
        self.sha2 = _git(work_repo, "rev-parse", "HEAD")

        self.bare_repo = os.path.join(self.tmp.name, "bare.git")
        _git(self.tmp.name, "clone", "--bare", work_repo, self.bare_repo)

        self.relay_script = os.path.join(self.tmp.name, "relay.py")
        with open(self.relay_script, "w", encoding="utf-8") as fh:
            fh.write(_TEST_RELAY_CODE)

        self.ticket_file = os.path.join(self.tmp.name, "ticket")
        with open(self.ticket_file, "w", encoding="utf-8") as fh:
            fh.write("fake.ticket\n")

        self.sock_path = os.path.join(self.tmp.name, "srv.sock")
        self.server = FakeCheckServer(self.sock_path)
        self.addCleanup(self.server.close)

        self.seat_home = os.path.join(self.tmp.name, "check_home")
        self.list_file = os.path.join(self.tmp.name, "checks.json")
        self.checks = {
            "fast": [sys.executable, "run_check.py", self.marker_dir, "0", "{commit}"],
            "slow": [sys.executable, "run_check.py", self.marker_dir, "0.6", "{commit}"],
        }
        with open(self.list_file, "w", encoding="utf-8") as fh:
            json.dump(self.checks, fh)

    def _start_seat(self, *, idle: float = 60.0, timeout: float = 3600.0) -> tuple[CheckSeat, threading.Thread]:
        seat = CheckSeat(
            checks=load_check_list(self.list_file),
            socket_path=self.sock_path,
            ticket_file=self.ticket_file,
            home=self.seat_home,
            repo=self.bare_repo,
            idle=idle,
            timeout=timeout,
            relay_cmd=[sys.executable, self.relay_script, self.sock_path],
            install_signals=False,
        )
        t = threading.Thread(target=seat.run, daemon=True)
        t.start()

        def cleanup() -> None:
            seat.stop.set()
            self.server.drop_all_connections()
            t.join(5.0)

        self.addCleanup(cleanup)
        return seat, t

    def _result_json(self, addr: str) -> dict[str, Any]:
        tid = task_id(addr)
        assert tid is not None
        with open(os.path.join(self.seat_home, "results", f"{tid}.json"), encoding="utf-8") as fh:
            return json.load(fh)

    def test_real_git_archive_check_inputs_isolation_and_bad_objective_zero_procs(self) -> None:
        self._start_seat()

        # 1. Bad objectives (injection, branch name, non-existent SHA) start 0 check processes!
        b1 = self.server.spawn(json.dumps({"check": "fast; echo pwn", "commit": self.sha1}))
        b2 = self.server.spawn(json.dumps({"check": "fast", "commit": "main"}))
        b3 = self.server.spawn(json.dumps({"check": "fast", "commit": "0" * 40}))
        _until(lambda: all(self.server.task(a)["status"] == "failed" for a in (b1, b2, b3)))
        self.assertEqual(os.listdir(self.marker_dir), [])

        # 2. Good objective on commit v2 with optional `inputs` executes in clean archived tree & isolated HOME/TMPDIR.
        g1 = self.server.spawn(
            json.dumps({"check": "fast", "commit": self.sha2, "inputs": {"seed": 42, "env": "rl-dual"}})
        )
        _until(lambda: self.server.task(g1)["status"] == "completed")
        res = self.server.task(g1)["result"]
        self.assertTrue(res["ok"])
        self.assertEqual(res["code"], 0)
        self.assertEqual(res["line"], "Ran 1 test in 0.001s OK")
        self.assertIn("VERSION v2", res["tail"])
        self.assertIn('INPUTS {"env": "rl-dual", "seed": 42}', res["tail"])
        runs_prefix = os.path.join(self.seat_home, "runs") + os.sep
        for line in res["tail"].splitlines():
            if line.startswith("HOME "):
                self.assertTrue(line.split(" ", 1)[1].startswith(runs_prefix))
            elif line.startswith("TMPDIR "):
                self.assertTrue(line.split(" ", 1)[1].startswith(runs_prefix))

        _until(lambda: self._result_json(g1)["state"] == "delivered")  # the file says `done` until the finish reply lands
        rec = self._result_json(g1)
        self.assertEqual(stat.S_IMODE(os.stat(rec["file"]).st_mode), 0o600)
        self.assertTrue(os.path.isdir(os.path.join(self.seat_home, "trees", self.sha2)))
        self.assertEqual(len(os.listdir(self.marker_dir)), 1)

    def test_mid_check_link_drop_and_finish_reply_drop_deliver_exactly_once(self) -> None:
        self._start_seat()

        # Case A: Drop link WHILE slow check is running -> executes once, persists done -> reconnect delivers!
        a = self.server.spawn(json.dumps({"check": "slow", "commit": self.sha1}))
        _until(lambda: len(os.listdir(self.marker_dir)) == 1)
        self.assertEqual(self._result_json(a)["state"], "running")
        self.server.drop_all_connections()
        _until(lambda: self.server.task(a)["status"] == "completed")
        _until(lambda: self._result_json(a)["state"] == "delivered")
        self.assertEqual(len(os.listdir(self.marker_dir)), 1)
        self.assertEqual(len([c for c in self.server.completions if c[0] == a]), 1)

        # Case B: Drop link right AFTER server commits `finish` and BEFORE reply returns (done vs delivered race!).
        b = self.server.spawn(json.dumps({"check": "fast", "commit": self.sha2}))
        self.server.drop_after_finish_commit.add(b)
        _until(lambda: self.server.task(b)["status"] == "completed")
        _until(lambda: self._result_json(b)["state"] == "delivered")
        rec_b = self._result_json(b)
        self.assertEqual(rec_b["state"], "delivered")
        self.assertEqual(len(os.listdir(self.marker_dir)), 2)  # ran once for a, once for b
        self.assertEqual(len([c for c in self.server.completions if c[0] == b]), 1)

        # Case C: Link drop parks running task back to `ready` -> reconnect reclaims & finishes without re-running!
        self.server.park_on_disconnect = True
        c = self.server.spawn(json.dumps({"check": "slow", "commit": self.sha1}))
        _until(lambda: len(os.listdir(self.marker_dir)) == 3)
        self.server.drop_all_connections()
        _until(lambda: self.server.task(c)["status"] == "completed")
        _until(lambda: self._result_json(c)["state"] == "delivered")
        self.assertEqual(len(os.listdir(self.marker_dir)), 3)  # STILL ran once!
        self.assertEqual(len([x for x in self.server.completions if x[0] == c]), 1)

        # Case D: Cancelled while running -> result file stays `kept`.
        self.server.park_on_disconnect = False
        d = self.server.spawn(json.dumps({"check": "slow", "commit": self.sha2}))
        _until(lambda: len(os.listdir(self.marker_dir)) == 4)
        self.server.cancel(d)
        _until(lambda: self._result_json(d)["state"] == "kept")

    def test_idle_waits_on_recv_without_take_spam_and_starts_under_1s(self) -> None:
        self._start_seat(idle=60.0)
        # Wait until seat enters idle recv loop.
        _until(lambda: any(name == "recv" for name, _ in self.server.calls))
        time.sleep(0.35)
        takes_while_idle = [c for c in self.server.calls if c[0] == "take"]
        # Only 1 initial take on connect — zero take spam while idle!
        self.assertEqual(len(takes_while_idle), 1)

        # Now spawn a check task -> must wake and complete in < 1s (not 300s!).
        t0 = time.monotonic()
        a = self.server.spawn(json.dumps({"check": "fast", "commit": self.sha1}))
        _until(lambda: self.server.task(a)["status"] == "completed", timeout=2.0)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 1.0, f"check took {elapsed:.2f}s to start/finish from idle")

    def test_timeout_kills_process_group_and_records_timeout(self) -> None:
        self._start_seat(timeout=0.2)
        a = self.server.spawn(json.dumps({"check": "slow", "commit": self.sha1}))
        _until(lambda: self.server.task(a)["status"] == "completed", timeout=5.0)
        res = self.server.task(a)["result"]
        self.assertFalse(res["ok"])
        self.assertEqual(res["timeout"], 0.2)
        _until(lambda: self._result_json(a)["state"] == "delivered")  # the file says `done` until the finish reply lands

    def test_check_seat_cli_rejects_bad_args_and_expired_ticket(self) -> None:
        import base64

        self.assertEqual(
            run_check_seat(["--list", self.list_file, "--ticket-file", self.ticket_file, "--socket", self.sock_path, "--nice", "99"]),
            BAD,
        )
        self.assertEqual(
            run_check_seat(["--list", self.list_file, "--ticket-file", self.ticket_file, "--socket", self.sock_path, "--cores", "bad;sh"]),
            BAD,
        )
        exp_ticket = os.path.join(self.tmp.name, "expired.ticket")
        payload = base64.urlsafe_b64encode(json.dumps({"agent": "check", "exp": 1000}).encode()).decode().rstrip("=")
        with open(exp_ticket, "w", encoding="utf-8") as fh:
            fh.write(f"{payload}.sig\n")
        self.assertEqual(
            run_check_seat([
                "--list", self.list_file,
                "--ticket-file", exp_ticket,
                "--socket", self.sock_path,
                "--home", os.path.join(self.tmp.name, "exp_home"),
                "--repo", self.bare_repo,
            ]),
            REFUSED,
        )


class TestSSHLink(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_round_argv_flags_and_atomic_symlink_swap(self) -> None:
        argv = round_argv(["ssh"], "u@box", "/home/u/tz", "/tmp/local.sock", ["tz", "check-seat"], "s.1234abcd")
        for opt in SSH_OPTIONS:
            idx = argv.index(opt)
            self.assertEqual(argv[idx - 1], "-o")
        self.assertIn("-R", argv)
        self.assertEqual(argv[argv.index("-R") + 1], "/home/u/tz/s.1234abcd:/tmp/local.sock")
        self.assertIn("mv -f sock.tmp.$$ sock", argv[-1])

    def _make_fake_ssh(self, exit_codes: list[int]) -> tuple[str, str]:
        state_file = os.path.join(self.tmp.name, f"ssh_state_{time.time_ns()}.json")
        with open(state_file, "w", encoding="utf-8") as fh:
            json.dump({"codes": exit_codes, "calls": []}, fh)
        script = os.path.join(self.tmp.name, f"fake_ssh_{time.time_ns()}.py")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write(
                "#!" + sys.executable + "\n"
                + textwrap.dedent(
                    f"""
                    import json, sys
                    path = {state_file!r}
                    with open(path, encoding="utf-8") as fh:
                        data = json.load(fh)
                    data["calls"].append(sys.argv[1:])
                    code = data["codes"].pop(0) if data["codes"] else 0
                    with open(path, "w", encoding="utf-8") as fh:
                        json.dump(data, fh)
                    sys.exit(code)
                    """
                )
            )
        os.chmod(script, 0o700)
        return script, state_file

    def test_exponential_retry_and_clean_stop_on_0_2_3(self) -> None:
        # Retries on 255 and 1 with exponential backoff, then stops cleanly on 0.
        fake_ssh, state = self._make_fake_ssh([255, 1, 255, 0])
        lnk = Link([fake_ssh], "u@box", "/remote/tz", "/tmp/sock", ["echo", "ok"], retry=(0.02, 1.0), install_signals=False)
        rc = lnk.run()
        self.assertEqual(rc, 0)
        self.assertEqual(lnk.rounds, 4)
        self.assertEqual(lnk.waits, [0.02, 0.04, 0.08])
        with open(state, encoding="utf-8") as fh:
            calls = json.load(fh)["calls"]
        self.assertEqual(len(calls), 4)
        self.assertIn("BatchMode=yes", calls[0])
        self.assertIn("StreamLocalBindMask=0177", calls[0])

        # Exit code 2 and 3 stop immediately on round 1 without retrying!
        for terminal in (2, 3):
            fake_ssh2, _ = self._make_fake_ssh([terminal, 255])
            lnk2 = Link([fake_ssh2], "u@box", "/remote/tz", "/tmp/sock", ["echo", "ok"], retry=(0.02, 0.08), install_signals=False)
            self.assertEqual(lnk2.run(), terminal)
            self.assertEqual(lnk2.rounds, 1)

    def test_run_link_cli_validation_and_invocation(self) -> None:
        self.assertEqual(run_link(["--host", "u@box", "--remote-dir", "relative/dir", "--socket", "/tmp/s", "--", "echo"]), BAD)
        self.assertEqual(run_link(["--host", "-evil", "--remote-dir", "/abs", "--socket", "/tmp/s", "--", "echo"]), BAD)
        self.assertEqual(run_link(["--host", "u@box", "--remote-dir", "/abs:bad", "--socket", "/tmp/s", "--", "echo"]), BAD)
        self.assertEqual(run_link(["--host", "u@box", "--remote-dir", "/abs", "--socket", "/tmp/s"]), BAD)

        fake_ssh, _ = self._make_fake_ssh([255, 3])
        rc = run_link([
            "--host", "u@box",
            "--remote-dir", "/remote/tz",
            "--socket", "/tmp/s",  # never opened: the fake ssh ends first
            "--ssh", shlex.quote(fake_ssh),
            "--retry", "0.02,0.05",
            "--",
            "tz", "check-seat",
        ])
        self.assertEqual(rc, 3)


if __name__ == "__main__":
    unittest.main()

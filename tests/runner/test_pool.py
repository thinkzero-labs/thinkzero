"""Tests for src/tz/runner/pool.py: demand-driven role pools, crash restart once, spent(), wake, link tamper."""

from __future__ import annotations

import json
import os
import socket
import stat
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from typing import Any

from tz.core.types import make_address
from tz.runner.harnesses import make_scratch_home
from tz.runner.pool import RUNNER_BOARD, Runner


class FakeFleet:
    """Thread-safe minimal v2-compatible in-memory Fleet for runner pool integration tests."""

    def __init__(self, folder: str, name: str = "demo") -> None:
        self.folder = folder
        self.name = name
        self._lock = threading.Lock()
        self._watchers: list[Any] = []
        self._tasks: dict[str, dict[str, Any]] = {}
        self._task_seq = 0
        self._seat_seq = 0
        self._msg_seq = 0
        self._msgs: dict[str, dict[str, Any]] = {}
        self.spent_calls: list[tuple[str, dict[str, Any]]] = []
        self.published: list[tuple[str | None, dict[str, Any]]] = []
        self.gone_calls: list[tuple[str, str]] = []
        self.landed_calls: list[tuple[str, str, str | None]] = []
        self.completions: list[str] = []
        self.active_now = 0
        self.peak_active = 0

    def watch(self, fn: Any) -> None:
        self._watchers.append(fn)

    def _emit(self, event: dict[str, Any]) -> None:
        for fn in list(self._watchers):
            fn(event)

    def address(self, kind: str, item_id: str) -> str:
        return make_address(self.name, kind, item_id)

    def spawn(self, objective: str, *, agent: str, role: str | None = None) -> str:
        with self._lock:
            self._task_seq += 1
            tid = f"t{self._task_seq}"
            addr = self.address("task", tid)
            self._tasks[addr] = {
                "address": addr,
                "id": tid,
                "objective": objective,
                "agent": agent,
                "role": role,
                "holder": None,
                "status": "ready",
                "result": None,
            }
        self._emit({"kind": "task.add", "task": addr, "body": {"agent": agent}})
        return addr

    def send_wake(self, to: str, body: str) -> str:
        with self._lock:
            self._msg_seq += 1
            mid = f"m{self._msg_seq}"
            addr = self.address("msg", mid)
            self._msgs[addr] = {
                "address": addr,
                "id": mid,
                "to": to,
                "from": "coach",
                "body": body,
                "ask": True,
                "wake": True,
                "answered": False,
                "withdrawn": False,
                "read": False,
            }
        self._emit({"kind": "msg", "body": {"id": mid, "to": to, "wake": True}})
        return addr

    def tasks(self, all: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            rows = [dict(t) for t in self._tasks.values()]
        if all:
            return rows
        return [r for r in rows if r["status"] not in ("completed", "failed", "cancelled")]

    def read(self, address: str) -> dict[str, Any]:
        with self._lock:
            if address in self._tasks:
                return dict(self._tasks[address])
            if address in self._msgs:
                return dict(self._msgs[address])
        return {}

    def join_seat(self, agent: str, role: str | None = None) -> str:
        with self._lock:
            self._seat_seq += 1
            seat = f"s{self._seat_seq}"
        self._emit({"kind": "seat.join", "agent": agent, "body": {"seat": seat, "role": role}})
        return seat

    def take_for(self, agent: str, role: str | None) -> dict[str, Any] | None:
        with self._lock:
            # First return any task already held by this agent (restart resume!).
            for t in self._tasks.values():
                if t["status"] == "running" and t["holder"] == agent:
                    return dict(t)
            # Then take next ready task for this agent or its role.
            for t in self._tasks.values():
                if t["status"] != "ready":
                    continue
                if t["agent"] == agent or (role and (t["agent"] == role or t["role"] == role)):
                    t["status"] = "running"
                    t["holder"] = agent
                    self.active_now += 1
                    if self.active_now > self.peak_active:
                        self.peak_active = self.active_now
                    return dict(t)
        return None

    def finish_for(self, agent: str, address: str, result: Any) -> dict[str, Any]:
        with self._lock:
            t = self._tasks[address]
            if t["status"] == "running":
                self.active_now = max(0, self.active_now - 1)
            t["status"] = "completed"
            t["result"] = result
            self.completions.append(address)
        self._emit({"kind": "task.end", "task": address, "agent": agent, "body": {"status": "completed"}})
        return {"address": address, "status": "completed"}

    def recv_for(self, agent: str) -> dict[str, Any] | None:
        with self._lock:
            for m in self._msgs.values():
                if m["to"] == agent and not m["read"]:
                    m["read"] = True
                    m["answered"] = True
                    return dict(m)
        return None

    def spent(self, seat: str, **facts: Any) -> None:
        with self._lock:
            self.spent_calls.append((seat, dict(facts)))

    def publish(self, claim: dict[str, Any], board: str | None = None) -> str:
        with self._lock:
            self.published.append((board, dict(claim)))
            return self.address("claim", f"c{len(self.published)}")

    def gone(self, seat: str, why: str) -> None:
        with self._lock:
            self.gone_calls.append((seat, why))

    def landed(self, item: str, way: str, seat: str | None = None) -> None:
        with self._lock:
            self.landed_calls.append((item, way, seat))


class FakeDoor:
    """Minimal local Unix-socket server accepting JSON lines from fake CLI worker scripts."""

    def __init__(self, fleet: FakeFleet, sock_path: str) -> None:
        self.fleet = fleet
        self.path = sock_path
        self.on_join: Any = None
        self.on_drop: Any = None
        self.minted: list[tuple[str, str | None]] = []
        self._stop = threading.Event()
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(self.path)
        self._srv.listen(32)
        self._srv.settimeout(0.1)
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def ticket(self, name: str, role: str | None = None) -> str:
        self.minted.append((name, role))
        return json.dumps({"agent": name, "role": role})

    def relay_cmd(self, ticket_path: str) -> list[str]:
        return [self.path, ticket_path]

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        seat = None
        agent = None
        role = None
        try:
            with conn, conn.makefile("rwb") as fh:
                for raw in fh:
                    req = json.loads(raw.decode("utf-8"))
                    op = req["op"]
                    if op == "join":
                        agent = req["agent"]
                        role = req.get("role")
                        seat = self.fleet.join_seat(agent, role=role)
                        if self.on_join:
                            self.on_join(seat, agent)
                        resp: dict[str, Any] = {"ok": {"seat": seat, "agent": agent, "role": role}}
                    elif op == "take":
                        resp = {"ok": self.fleet.take_for(agent or "", role)}
                    elif op == "finish":
                        resp = {"ok": self.fleet.finish_for(agent or "", req["task"], req["result"])}
                    elif op == "recv":
                        resp = {"ok": self.fleet.recv_for(agent or "")}
                    else:
                        resp = {"refused": f"unknown op {op}"}
                    fh.write((json.dumps(resp) + "\n").encode("utf-8"))
                    fh.flush()
        except OSError:
            pass
        finally:
            if seat and agent and self.on_drop:
                self.on_drop(seat, agent)

    def close(self) -> None:
        self._stop.set()
        try:
            self._srv.close()
        except OSError:
            pass
        self._thread.join(2.0)


def _write_fake_worker(folder: str, name: str, code: str) -> str:
    path = os.path.join(folder, name)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("#!" + sys.executable + "\n" + textwrap.dedent(code))
    os.chmod(path, 0o700)
    return path


_WORKER_SCRIPT = """
import json, os, socket, sys, time

cut = sys.argv.index("--")
sock_path, ticket_path = sys.argv[cut + 1], sys.argv[cut + 2]
with open(ticket_path, encoding="utf-8") as fh:
    tok = json.load(fh)

delay = float(os.environ.get("TEST_DELAY", "0"))
crash_file = os.environ.get("TEST_CRASH_STATE")
crash_times = int(os.environ.get("TEST_CRASH_TIMES", "0"))
usage_json = os.environ.get("TEST_USAGE")
cwd_marker = os.environ.get("TEST_CWD_MARKER")
if cwd_marker:
    with open(cwd_marker, "w", encoding="utf-8") as mf:
        mf.write(os.getcwd())

s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.connect(sock_path)
fh = s.makefile("rwb")

def rpc(payload):
    fh.write((json.dumps(payload) + "\\n").encode("utf-8"))
    fh.flush()
    return json.loads(fh.readline().decode("utf-8"))

rpc({"op": "join", "agent": tok["agent"], "role": tok.get("role")})

while True:
    task = rpc({"op": "take"}).get("ok")
    if not task:
        break
    if crash_file and crash_times > 0:
        count = 0
        if os.path.exists(crash_file):
            with open(crash_file, encoding="utf-8") as cf:
                count = int(cf.read().strip() or "0")
        with open(crash_file, "w", encoding="utf-8") as cf:
            cf.write(str(count + 1))
        if count < crash_times:
            fh.close()
            s.close()
            sys.exit(1)
    if delay > 0:
        time.sleep(delay)
    rpc({"op": "finish", "task": task["address"], "result": {"by": tok["agent"], "obj": task["objective"]}})

rpc({"op": "recv"})
fh.close()
s.close()
if usage_json:
    print(json.dumps({"usage": json.loads(usage_json)}), flush=True)
"""


class TestRunnerPools(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fleet = FakeFleet(os.path.join(self.tmp.name, "fleet"))
        os.makedirs(self.fleet.folder, exist_ok=True)
        self.door = FakeDoor(self.fleet, os.path.join(self.tmp.name, "door.sock"))
        self.addCleanup(self.door.close)
        self.worker_bin = _write_fake_worker(self.tmp.name, "worker.py", _WORKER_SCRIPT)

    def test_demand_driven_pool_scaling_and_zero_duplicates(self) -> None:
        seats = {
            "worker": {
                "role": "worker",
                "count": 4,
                "harness": "script",
                "bin": self.worker_bin,
                "env": {"TEST_DELAY": "0.18"},
            }
        }
        with Runner(self.fleet, self.door, seats, poll=0.02) as runner:
            # 1. Verify worker-1..worker-4 tickets minted with role="worker" and 0600 perms.
            self.assertEqual(
                self.door.minted,
                [("worker-1", "worker"), ("worker-2", "worker"), ("worker-3", "worker"), ("worker-4", "worker")],
            )
            for i in range(1, 5):
                tpath = runner.tickets[f"worker-{i}"]
                self.assertEqual(stat.S_IMODE(os.stat(tpath).st_mode), 0o600)

            # 2. Idle pool burns 0 processes!
            time.sleep(0.1)
            self.assertEqual(len(runner.sessions), 0)

            # 3. 2 ready tasks -> spawns ONLY 2 processes (never 3 or 4!).
            t1 = self.fleet.spawn("job-1", agent="worker", role="worker")
            t2 = self.fleet.spawn("job-2", agent="worker", role="worker")
            self.assertTrue(runner.wait([t1, t2], timeout=10.0), runner.errors)
            self.assertEqual(len(runner.sessions), 2)
            self.assertEqual(len(self.fleet.completions), 2)
            self.assertEqual(set(self.fleet.completions), {t1, t2})

            # Wait for the 2 sessions to exit cleanly before next wave.
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and any(not s.ended for s in runner.sessions):
                time.sleep(0.02)

            # 4. 10 ready tasks -> scales to 4 concurrent processes (never > 4), completes all 10 with 0 duplicates!
            runner._done.clear()
            batch = [self.fleet.spawn(f"batch-{i}", agent="worker", role="worker") for i in range(10)]
            self.assertTrue(runner.wait(batch, timeout=15.0), runner.errors)
            self.assertLessEqual(self.fleet.peak_active, 4)
            self.assertGreaterEqual(self.fleet.peak_active, 3)
            batch_done = [c for c in self.fleet.completions if c in batch]
            self.assertEqual(len(batch_done), 10)
            self.assertEqual(set(batch_done), set(batch))
            self.assertFalse(runner.failed)

    def test_crash_and_restart_once_succeeds_on_second_try(self) -> None:
        crash_state = os.path.join(self.tmp.name, "crash1.txt")
        seats = {
            "worker": {
                "role": "worker",
                "count": 1,
                "harness": "script",
                "bin": self.worker_bin,
                "env": {"TEST_CRASH_STATE": crash_state, "TEST_CRASH_TIMES": "1"},
            }
        }
        with Runner(self.fleet, self.door, seats, poll=0.02) as runner:
            t1 = self.fleet.spawn("retry-me", agent="worker", role="worker")
            self.assertTrue(runner.wait([t1], timeout=10.0), runner.errors)
            self.assertFalse(runner.failed)
            self.assertEqual([s.why for s in runner.sessions], ["task", "restart"])
            self.assertEqual(self.fleet.completions, [t1])

    def test_crash_twice_gives_up_after_one_restart(self) -> None:
        crash_state = os.path.join(self.tmp.name, "crash2.txt")
        seats = {
            "lead": {
                "harness": "script",
                "bin": self.worker_bin,
                "env": {"TEST_CRASH_STATE": crash_state, "TEST_CRASH_TIMES": "5"},
            }
        }
        with Runner(self.fleet, self.door, seats, poll=0.02) as runner:
            t1 = self.fleet.spawn("doomed", agent="lead")
            ok = runner.wait([t1], timeout=10.0)
            self.assertFalse(ok)
            self.assertTrue(runner.failed)
            self.assertEqual(len(runner.sessions), 2)
            self.assertEqual([s.why for s in runner.sessions], ["task", "restart"])
            self.assertTrue(self.fleet.gone_calls)

    def test_kill_switch_stops_one_named_worker_for_good_and_the_run_goes_on(self) -> None:
        seats = {
            "victim": {"harness": "script", "bin": self.worker_bin, "env": {"TEST_DELAY": "30"}},
            "peer": {"harness": "script", "bin": self.worker_bin, "env": {"TEST_DELAY": "0.8"}},
        }
        with Runner(self.fleet, self.door, seats, poll=0.02, kill=("victim", 0.4)) as runner:
            t_victim = self.fleet.spawn("never-done", agent="victim")
            t_peer = self.fleet.spawn("done-after-the-kill", agent="peer")
            self.assertTrue(runner.wait([t_victim, t_peer], timeout=10.0), runner.errors)
            self.assertFalse(runner.failed)
            self.assertEqual(runner.killed["agent"], "victim")
            self.assertGreaterEqual(runner.killed["seconds"], 0.4)
            self.assertEqual(runner.orphaned, [t_victim])  # still held by the dead worker, and nobody is told
            self.assertEqual(self.fleet.completions, [t_peer])
            self.assertEqual([s.why for s in runner.sessions if s.agent == "victim"], ["task"])  # no restart
            self.assertEqual(self.fleet.gone_calls, [])  # the fleet hears nothing about the kill
        row = next(r for r in runner.rows if r["event"] == "exit" and r["agent"] == "victim")
        self.assertEqual(row["code"], -9)
        self.assertIn("killed by the run at 0.4s", row["why"])
        with self.assertRaises(ValueError):
            Runner(self.fleet, self.door, seats, kill=("nobody", 1.0))

    def test_spent_token_reporting_and_runner_rows(self) -> None:
        usage = {"input": 120, "cache_read": 340, "cache_write": 50, "output": 85}
        seats = {
            "lead": {
                "harness": "script",
                "model": "haiku",
                "tools": ["Read", "Grep"],
                "bin": self.worker_bin,
                "env": {"TEST_USAGE": json.dumps(usage)},
            }
        }
        with Runner(self.fleet, self.door, seats, poll=0.02) as runner:
            t1 = self.fleet.spawn("count-tokens", agent="lead")
            self.assertTrue(runner.wait([t1], timeout=10.0), runner.errors)
        # Runner.stop() drained exit events: check spent() and runner board rows!
        self.assertEqual(len(self.fleet.spent_calls), 1)
        _, facts = self.fleet.spent_calls[0]
        self.assertEqual(facts["input"], 120)
        self.assertEqual(facts["cache_read"], 340)
        self.assertEqual(facts["cache_write"], 50)
        self.assertEqual(facts["output"], 85)
        self.assertEqual(facts["tokens"], 595)

        runner_rows = [c["body"] for b, c in self.fleet.published if b == RUNNER_BOARD]
        events = [r["event"] for r in runner_rows]
        self.assertEqual(events, ["start", "exit"])
        self.assertEqual(runner_rows[1]["tokens"], usage)
        self.assertTrue(runner_rows[1]["joined"])

    def test_wake_message_starts_idle_named_seat_and_lands(self) -> None:
        seats = {"lead": {"harness": "script", "bin": self.worker_bin}}
        with Runner(self.fleet, self.door, seats, poll=0.02) as runner:
            msg_addr = self.fleet.send_wake("lead", "wake up now")
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not runner.landed:
                time.sleep(0.02)
            self.assertEqual(runner.landed, [(msg_addr, "wake", "lead")])
            self.assertEqual(runner.sessions[0].why, "wake")

    def test_scratch_home_tamper_detected_on_tick(self) -> None:
        # Fake codex binary that replaces its own auth.json symlink with a regular file and sleeps.
        real_codex = os.path.join(self.tmp.name, "real_codex")
        os.makedirs(real_codex, mode=0o700)
        with open(os.path.join(real_codex, "auth.json"), "w", encoding="utf-8") as fh:
            fh.write('{"tok":"ok"}\n')
        tamper_bin = _write_fake_worker(
            self.tmp.name,
            "fake_codex.py",
            """
            import os, sys, time
            home = os.environ["CODEX_HOME"]
            link = os.path.join(home, "auth.json")
            os.unlink(link)
            with open(link, "w", encoding="utf-8") as fh:
                fh.write('{"tampered":true}')
            time.sleep(10)
            """,
        )
        seats = {
            "coder": {
                "harness": "codex",
                "bin": tamper_bin,
                "home": real_codex,
                "model": "gpt-5.4",
                "tools": ["Read", "Edit"],
            }
        }
        with Runner(self.fleet, self.door, seats, poll=0.02) as runner:
            t1 = self.fleet.spawn("tamper-check", agent="coder")
            ok = runner.wait([t1], timeout=5.0)
            self.assertFalse(ok)
            self.assertTrue(runner.failed)
            self.assertTrue(runner.moved)
            self.assertTrue(any("moved or replaced" in m for m in runner.moved), runner.moved)

    def test_shorthand_seat_and_explicit_workdir_preserved(self) -> None:
        repo_dir = os.path.join(self.tmp.name, "my_repo")
        os.makedirs(repo_dir)
        marker = os.path.join(self.tmp.name, "cwd.txt")
        with Runner(
            self.fleet,
            self.door,
            {"lead": "script"},
            harnesses={"script": {"bin": self.worker_bin, "env": {"TEST_CWD_MARKER": marker}}},
            workdir=repo_dir,
            poll=0.02,
        ) as runner:
            t1 = self.fleet.spawn("check-workdir", agent="lead")
            self.assertTrue(runner.wait([t1], timeout=10.0), runner.errors)
        with open(marker, encoding="utf-8") as fh:
            self.assertEqual(os.path.realpath(fh.read().strip()), os.path.realpath(repo_dir))
        self.assertTrue(os.path.isdir(repo_dir))


if __name__ == "__main__":
    unittest.main()

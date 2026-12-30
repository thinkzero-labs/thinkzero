"""Tests for tz.daemon.lifecycle (program loader, lock, signals, backup, config guard, grace) and tz.stand.git_hook."""

from __future__ import annotations

import os
import signal
import stat
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from typing import Any

from tz.core.log import Log, read_log
from tz.hooks.git_commit import emit_post_commit, extract_commit_info, install_post_commit_hook
from tz.daemon.lifecycle import (
    ConfigMismatchError,
    Stand,
    StandBusyError,
    StandError,
    check_pinned_config,
    load_program,
    not_back,
    stand_status,
    stand_stop,
    start_daemon,
)


class FakeFleet:
    """Minimal Log-backed Fleet stand-in for testing Stand lifecycle without touching core/."""

    def __init__(self, name: str, home: str, **options: Any) -> None:
        self.name = name
        self.home = home
        self.options = dict(options)
        self.log_path = os.path.join(home, name, "log.jsonl")
        self.log = Log(self.log_path)
        self._tasks: list[dict[str, Any]] = []
        self._attached: dict[str, str] = {}
        self.gone_calls: list[tuple[str, str]] = []
        self.closed = False

        # Rehydrate prior tasks and seats from existing log lines before appending fleet.open
        for ev in self.log.lines:
            kind = ev["kind"]
            body = ev["body"]
            if kind == "task.add":
                self._tasks.append(
                    {
                        "id": ev["task"] or body.get("id"),
                        "key": body.get("key"),
                        "parent": body.get("parent"),
                        "objective": body.get("objective", ""),
                        "status": "ready",
                    }
                )
            elif kind == "seat.join":
                ag = ev["agent"] or body.get("agent")
                st = body.get("seat")
                if ag and st:
                    self._attached[ag] = st
            elif kind == "seat.gone":
                ag = ev["agent"] or body.get("agent")
                if ag:
                    self._attached.pop(ag, None)

        open_body = {
            "boards": options.get("boards", {}),
            "rights": options.get("rights", {}),
            "admins": options.get("admins", []),
        }
        self.log.append(self.log.make(name, "fleet.open", open_body, agent="coach"))

    @property
    def seq(self) -> int:
        return self.log.seq

    def spawn(self, objective: str, **kwargs: Any) -> dict[str, Any]:
        tid = f"t{len(self._tasks) + 1}"
        body = {"id": tid, "objective": objective, **kwargs}
        self.log.append(self.log.make(self.name, "task.add", body, task=tid, agent="coach"))
        row = {"id": tid, "key": kwargs.get("key"), "parent": kwargs.get("parent"), "objective": objective, "status": "ready"}
        self._tasks.append(row)
        return row

    def tasks(self, all: bool = False) -> list[dict[str, Any]]:
        return list(self._tasks)

    def agents(self) -> list[dict[str, Any]]:
        return [
            {"name": ag, "seat": seat, "phase": "idle"}
            for ag, seat in sorted(self._attached.items())
        ]

    def gone(self, seat: str, reason: str = "exit") -> bool:
        self.gone_calls.append((seat, reason))
        agent = next((a for a, s in self._attached.items() if s == seat), None)
        if agent is None:
            return False
        self._attached.pop(agent, None)
        self.log.append(self.log.make(self.name, "seat.gone", {"seat": seat, "reason": reason}, agent=agent))
        return True

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.log.append(self.log.make(self.name, "fleet.close", {}, agent="coach"))
        self.log.close()


class FakeDoor:
    """Minimal stand-in for `face.server.serve`."""

    def __init__(self, fleet: Any, socket_path: str, connected: set[str] | None = None, back: set[str] | None = None) -> None:
        self.fleet = fleet
        self.socket_path = socket_path
        self._lock = threading.Lock()
        self._connected = set(connected or ())
        self.back = set(back or ())
        self.closed = False
        with open(socket_path, "wb") as f:
            f.write(b"fake-sock")

    def seats(self) -> list[dict[str, str]]:
        return [{"seat": s} for s in sorted(self._connected)]

    def close(self) -> None:
        self.closed = True


class TestStandLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = os.path.join(self.tmp.name, "fleets")
        os.makedirs(self.home, exist_ok=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_program(self, filename: str, source: str) -> str:
        path = os.path.join(self.tmp.name, filename)
        with open(path, "w", encoding="utf-8") as f:
            f.write(source)
        return path

    def test_load_program_and_tasks_once_only_plus_start_and_seats(self) -> None:
        marker_file = os.path.join(self.tmp.name, "start_order.txt")
        prog_path = self._write_program(
            "prog.py",
            f"""
NAME = "demo"
FLEET = {{"boards": {{"eng": ["alice", "bob"]}}, "rights": {{"lead": ["view", "steer"]}}, "admins": ["lead"]}}
TASKS = [
    {{"key": "watch/ci", "objective": "Watch CI pipeline", "agent": "alice"}},
    {{"key": "watch/docs", "objective": "Keep docs clean", "agent": "bob"}},
]
SEATS = {{"worker": {{"harness": "claude", "count": 2}}}}

def START(fleet):
    with open({marker_file!r}, "a", encoding="utf-8") as f:
        f.write(f"start:{{len(fleet.tasks(all=True))}}\\n")
""",
        )
        prog = load_program(prog_path)
        self.assertEqual(prog.name, "demo")
        self.assertEqual(prog.seats, {"worker": {"harness": "claude", "count": 2}})
        self.assertEqual(len(prog.tasks), 2)

        # First start: adds both TASKS, then calls START(fleet) seeing 2 tasks
        s1 = Stand(
            prog,
            home=self.home,
            grace=120,
            fleet_factory=FakeFleet,
            serve_factory=FakeDoor,
            say=lambda _: None,
        )
        s1.start()
        self.assertEqual(s1.added_tasks, ["watch/ci", "watch/docs"])
        self.assertEqual(s1.seats, {"worker": {"harness": "claude", "count": 2}})
        backup1 = s1.stop(backup=True)
        self.assertIsNotNone(backup1)
        assert backup1 is not None
        self.assertTrue(os.path.isfile(backup1))

        # Second start: TASKS already existed at root -> NOT re-added; START STILL runs once
        s2 = Stand(
            prog,
            home=self.home,
            grace=120,
            fleet_factory=FakeFleet,
            serve_factory=FakeDoor,
            say=lambda _: None,
        )
        s2.start()
        self.assertEqual(s2.added_tasks, [])
        s2.stop(backup=True)

        with open(marker_file, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
        self.assertEqual(lines, ["start:2", "start:2"])

        events, torn = read_log(os.path.join(self.home, "demo", "log.jsonl"))
        self.assertEqual(torn, 0)
        task_adds = [e for e in events if e["kind"] == "task.add"]
        self.assertEqual(len(task_adds), 2)

    def test_load_program_validation_errors(self) -> None:
        bad_name = self._write_program("bad1.py", "NAME = 'bad name!'\n")
        with self.assertRaises(StandError):
            load_program(bad_name)

        bad_task = self._write_program("bad2.py", "NAME = 'ok'\nTASKS = [{'objective': 'no key'}]\n")
        with self.assertRaises(StandError):
            load_program(bad_task)

        bad_job = self._write_program("bad3.py", "NAME = 'ok'\nJOBS = [{'name': 'j', 'every': 0, 'run': lambda f: None}]\n")
        with self.assertRaises(StandError):
            load_program(bad_job)

    def test_single_instance_lock_and_stale_pid_ignored(self) -> None:
        prog_path = self._write_program("lock_prog.py", "NAME = 'locktest'\n")
        prog = load_program(prog_path)

        # Plant a stale stand.pid containing OUR OWN live PID without holding flock
        folder = os.path.join(self.home, "locktest")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "stand.pid"), "w", encoding="ascii") as f:
            f.write(f"{os.getpid()}\n")

        st_before = stand_status("locktest", home=self.home)
        self.assertFalse(st_before["running"])
        self.assertIsNone(st_before["pid"])

        # stand_stop on unlocked stale PID must NOT kill os.getpid()!
        stop_res = stand_stop("locktest", home=self.home)
        self.assertFalse(stop_res["was_running"])

        # Acquire lock with s1
        s1 = Stand(prog, home=self.home, fleet_factory=FakeFleet, serve_factory=FakeDoor, say=lambda _: None)
        s1.start()
        try:
            st_live = stand_status("locktest", home=self.home)
            self.assertTrue(st_live["running"])
            self.assertEqual(st_live["pid"], os.getpid())

            # Second Stand must refuse immediately with StandBusyError
            s2 = Stand(prog, home=self.home, fleet_factory=FakeFleet, serve_factory=FakeDoor, say=lambda _: None)
            with self.assertRaises(StandBusyError):
                s2.start()
        finally:
            s1.stop(backup=True)

        st_after = stand_status("locktest", home=self.home)
        self.assertFalse(st_after["running"])
        self.assertIsNone(st_after["pid"])

    def test_lock_holder_pid_works_on_readonly_pid_file(self) -> None:
        prog_path = self._write_program("ro_lock_prog.py", "NAME = 'rolock'\n")
        prog = load_program(prog_path)
        s1 = Stand(prog, home=self.home, fleet_factory=FakeFleet, serve_factory=FakeDoor, say=lambda _: None)
        s1.start()
        pid_path = os.path.join(self.home, "rolock", "stand.pid")
        try:
            os.chmod(pid_path, 0o444)
            st_live = stand_status("rolock", home=self.home)
            self.assertTrue(st_live["running"])
            self.assertEqual(st_live["pid"], os.getpid())
        finally:
            os.chmod(pid_path, 0o600)
            s1.stop(backup=True)
        os.chmod(pid_path, 0o444)
        try:
            st_after = stand_status("rolock", home=self.home)
            self.assertFalse(st_after["running"])
            self.assertIsNone(st_after["pid"])
        finally:
            os.chmod(pid_path, 0o600)

    def test_pinned_config_reads_admins_as_captains(self) -> None:
        from tz.daemon.lifecycle import _extract_pinned

        old, new = _extract_pinned({"captains": ["lead"]}), _extract_pinned({"admins": ["lead"]})
        self.assertEqual(old, new)
        self.assertNotEqual(old, _extract_pinned({"admins": ["other"]}))
        self.assertNotEqual(_extract_pinned({"captains": ["lead"]}), _extract_pinned({}))

    def test_pinned_config_guard_refuses_mismatch_and_allows_explicit_migration(self) -> None:
        prog1_path = self._write_program(
            "cfg1.py",
            """
NAME = "guarded"
FLEET = {
    "boards": {"sec": ["alice", "bob"]},
    "rights": {"lead": ["view", "steer"]},
    "admins": ["lead", "owner"],
}
""",
        )
        s1 = Stand(load_program(prog1_path), home=self.home, fleet_factory=FakeFleet, serve_factory=FakeDoor, say=lambda _: None)
        s1.start()
        s1.stop(backup=True)

        log_file = os.path.join(self.home, "guarded", "log.jsonl")
        seq_before = read_log(log_file)[0][-1]["seq"]

        # Same options in different ordering/container types -> MUST succeed
        same_prog_path = self._write_program(
            "cfg_same.py",
            """
NAME = "guarded"
FLEET = {
    "boards": {"sec": ("bob", "alice")},
    "rights": {"lead": {"steer", "view"}},
    "admins": ("owner", "lead"),
}
""",
        )
        self.assertEqual(check_pinned_config(log_file, load_program(same_prog_path).fleet), [])

        # Changed boards/rights/admins -> MUST refuse with clear diff and leave log untouched
        bad_prog_path = self._write_program(
            "cfg_bad.py",
            """
NAME = "guarded"
FLEET = {
    "boards": {"sec": ["alice", "mallory"]},
    "rights": {"lead": ["view"]},
    "admins": ["lead"],
}
""",
        )
        bad_prog = load_program(bad_prog_path)
        s_bad = Stand(bad_prog, home=self.home, fleet_factory=FakeFleet, serve_factory=FakeDoor, say=lambda _: None)
        with self.assertRaises(ConfigMismatchError) as ctx:
            s_bad.start()
        msg = str(ctx.exception)
        self.assertIn("boards", msg)
        self.assertIn("rights", msg)
        self.assertIn("captains", msg)
        self.assertEqual(len(ctx.exception.diffs), 3)
        # Log was NOT modified and lock was released
        self.assertEqual(read_log(log_file)[0][-1]["seq"], seq_before)
        self.assertFalse(stand_status("guarded", home=self.home)["running"])

        # Explicit allow_config_change=True -> succeeds
        s_ok = Stand(
            bad_prog,
            home=self.home,
            allow_config_change=True,
            fleet_factory=FakeFleet,
            serve_factory=FakeDoor,
            say=lambda _: None,
        )
        s_ok.start()
        s_ok.stop(backup=True)
        self.assertGreater(read_log(log_file)[0][-1]["seq"], seq_before)

    def test_real_fleet_refuses_unverified_operator_and_replays_original_acl(self) -> None:
        from pathlib import Path

        from tz.core import Refused

        # Unlike FakeFleet, the real factory replays the existing fleet.open.
        original = {"boards": {"private": ["member"]}, "captains": ["chief"]}

        def daemon(options: dict[str, Any], allow: bool = False) -> Stand:
            path = self._write_program("policy.py", f'NAME = "policy"\nFLEET = {options!r}\n')
            return Stand(load_program(path), home=self.home, grace=-1, allow_config_change=allow,
                         serve_factory=FakeDoor, say=lambda _: None)

        first = daemon(original).start()
        note = {"claim": {"kind": "evidence", "body": "original"}, "key": "contract/test"}
        try:
            writer = first.fleet.join("member")
            public = writer.call("publish", note)["ok"]
            private = writer.call("publish", dict(note, board="private"))["ok"]
            self.assertIn("ok", writer.call("leave"))
        finally:
            first.stop(backup=False)

        log = Path(first.log_file)
        before = log.read_bytes()
        requested = dict(original, rights={"operator": ["steer"]})
        with self.assertRaises(ConfigMismatchError):
            daemon(requested).start().stop(backup=False)
        self.assertEqual(log.read_bytes(), before)
        with self.assertRaisesRegex(Refused, "reopen options conflict with fleet.open"):
            daemon(requested, allow=True).start().stop(backup=False)
        self.assertEqual(log.read_bytes(), before)

        # Restoring the program must suffice: no log repair or replacement fleet.
        restored = daemon(original).start()
        try:
            fleet = restored.fleet
            operator = fleet.join("operator", role="local")
            self.assertIn("refused", operator.call("fleet.config", requested))
            self.assertIn("insufficient rights", operator.call("publish", note)["refused"])
            self.assertIn("refused", operator.call("read", {"address": private}))
            peer = fleet.join("peer", role="chief")
            self.assertIn("insufficient rights", peer.call("publish", note)["refused"])
            member = fleet.join("member")
            self.assertEqual(member.call("read", {"address": private})["ok"]["body"], "original")
            chief = fleet.join("chief")
            self.assertIn("refused", chief.call("read", {"address": private}))
            replacement = chief.call("publish", note)["ok"]
            self.assertEqual(fleet.read(replacement)["replaces"], public)
        finally:
            restored.stop(backup=False)

    def test_recorded_program_tracks_last_start_not_original_owner(self) -> None:
        from tz.daemon.lifecycle import recorded_program

        for filename in ("first.py", "alternate.py"):
            path = self._write_program(filename, 'NAME = "same"\n')
            daemon = Stand(load_program(path), home=self.home, serve_factory=FakeDoor, say=lambda _: None)
            daemon.start()
            try:
                self.assertEqual(recorded_program(daemon.folder), path)
            finally:
                daemon.stop(backup=False)

    def test_rights_key_is_not_an_agent_only_grant(self) -> None:
        from tz.core import Fleet

        with Fleet("roles", home=self.home, rights={"operator": ["steer"]}) as fleet:
            self.assertIn("steer", fleet.state.rights("operator", "local"))
            self.assertIn("steer", fleet.state.rights("peer", "operator"))
            self.assertNotIn("steer", fleet.state.rights("peer", "local"))

    def test_auto_stand_exits_when_idle_or_orphaned_and_a_named_one_stays(self) -> None:
        """An auto-started stand never exited, and one whose folder was thrown out could not be reached or stopped."""
        prog = load_program(self._write_program("idle.py", 'NAME = "idle"\nFLEET = {}\nTASKS = []\nJOBS = []\n'))

        def why(stand: Stand) -> str:
            stand._next_check = 0.0
            return stand._should_exit()

        s = Stand(prog, home=self.home, idle=5.0, auto=True, fleet_factory=FakeFleet, serve_factory=FakeDoor, say=lambda _: None)
        s.start()
        try:
            s.door.last_activity = time.monotonic()
            self.assertEqual(why(s), "")
            s.door.last_activity = time.monotonic() - 6
            s.door._connected = {"s1"}
            self.assertEqual(why(s), "")  # a linked seat keeps it up
            s.door._connected = set()
            self.assertTrue(why(s).startswith("idle"))
            s.auto = False
            self.assertEqual(why(s), "")  # a stand started from a program never idles out
            pid_file = os.path.join(self.home, "idle", "stand.pid")
            os.rename(pid_file, pid_file + ".moved")
            self.assertTrue(why(s).startswith("orphan"))
            os.rename(pid_file + ".moved", pid_file)
            self.assertEqual(why(s), "")
        finally:
            s.stop(backup=False)

    def test_jobs_daemon_and_grace_timer(self) -> None:
        # Seed a log with 3 pre-existing attached seats before restart
        folder = os.path.join(self.home, "graceful")
        log_file = os.path.join(folder, "log.jsonl")
        log = Log(log_file)
        log.append(log.make("graceful", "fleet.open", {"boards": {}, "rights": {}, "admins": []}, agent="coach"))
        log.append(log.make("graceful", "seat.join", {"seat": "s-alice"}, agent="alice"))
        log.append(log.make("graceful", "seat.join", {"seat": "s-bob"}, agent="bob"))
        log.append(log.make("graceful", "seat.join", {"seat": "s-carol"}, agent="carol"))
        log.append(log.make("graceful", "fleet.close", {}, agent="coach"))
        log.close()

        # Verify pure not_back helper first
        self.assertEqual(
            not_back(
                {"alice": "s-alice", "bob": "s-bob", "carol": "s-carol"},
                {"alice": "s-alice", "bob": "s-bob", "carol": "s-carol"},
                connected={"s-alice"},
                back={"s-bob"},
            ),
            ["s-carol"],
        )

        ticks: list[int] = []
        prog_path = self._write_program(
            "grace_prog.py",
            """
NAME = "graceful"
""",
        )
        prog = load_program(prog_path)
        # Attach a fast job programmatically
        from dataclasses import replace

        job_done = threading.Event()

        def tick(fleet: Any) -> None:
            ticks.append(1)
            if len(ticks) >= 2:
                job_done.set()

        prog = replace(prog, jobs=[{"name": "heartbeat", "every": 0.02, "run": tick}])

        created_fleet: list[FakeFleet] = []

        def mk_fleet(name: str, home: str, **kw: Any) -> FakeFleet:
            fl = FakeFleet(name, home, **kw)
            created_fleet.append(fl)
            return fl

        def mk_door(fleet: Any, sock: str) -> FakeDoor:
            # alice connected live, bob came back on door.back, carol never returned
            return FakeDoor(fleet, sock, connected={"s-alice"}, back={"s-bob"})

        stand = Stand(
            prog,
            home=self.home,
            grace=0.05,
            fleet_factory=mk_fleet,
            serve_factory=mk_door,
            say=lambda _: None,
        )
        stand.start()
        try:
            self.assertTrue(job_done.wait(timeout=2.0))
            deadline = time.monotonic() + 2.0
            while not stand.reported_gone and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(stand.reported_gone, ["s-carol"])
            self.assertEqual(created_fleet[0].gone_calls, [("s-carol", "exit")])
        finally:
            stand.stop(backup=True)

    def test_job_exception_resilience_and_backup_non_overwrite(self) -> None:
        prog_path = self._write_program("resilient.py", "NAME = 'resilient'\n")
        prog = load_program(prog_path)
        from dataclasses import replace

        saw_error = threading.Event()
        calls = 0

        def flaky(fleet: Any) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("transient glitch")
            saw_error.set()

        prog = replace(prog, jobs=[{"name": "flaky", "every": 0.02, "run": flaky}])
        stand = Stand(prog, home=self.home, grace=60, fleet_factory=FakeFleet, serve_factory=FakeDoor, say=lambda _: None)
        stand.start()
        try:
            self.assertTrue(saw_error.wait(timeout=2.0))
            self.assertEqual(len(stand.job_errors), 1)
            self.assertIn("transient glitch", stand.job_errors[0][1])
        finally:
            b1 = stand.stop(backup=True)
        self.assertIsNotNone(b1)
        assert b1 is not None

        # Atomic backup at same seq must NEVER clobber existing backup (uses -2 suffix)
        from tz.daemon.lifecycle import atomic_backup

        folder = os.path.join(self.home, "resilient")
        log_file = os.path.join(folder, "log.jsonl")
        seq = read_log(log_file)[0][-1]["seq"]
        b2 = atomic_backup(log_file, folder, seq)
        self.assertIsNotNone(b2)
        assert b2 is not None
        self.assertNotEqual(b1, b2)
        self.assertTrue(b2.endswith(f"log.{seq}-2.jsonl"))
        self.assertTrue(os.path.isfile(b1))
        self.assertTrue(os.path.isfile(b2))

        # Only the newest BACKUPS_KEEP survive: each is a whole copy of an append-only log
        from tz.daemon.lifecycle import BACKUPS_KEEP

        made = [atomic_backup(log_file, folder, seq) for _ in range(BACKUPS_KEEP + 2)]
        left = sorted(os.listdir(os.path.join(folder, "backups")))
        self.assertEqual(len([n for n in left if n.startswith("log.")]), BACKUPS_KEEP)
        self.assertTrue(all(os.path.isfile(p) for p in made[-BACKUPS_KEEP:] if p))
        self.assertEqual(len(set(made[-BACKUPS_KEEP:])), BACKUPS_KEEP)  # the newest five, by write time

    def test_subprocess_sighup_survival_and_clean_sigterm_stop_with_backup(self) -> None:
        prog_path = self._write_program(
            "daemon_prog.py",
            """
NAME = "daemon1"
TASKS = [{"key": "root/one", "objective": "Keep running"}]
""",
        )
        ready_file = os.path.join(self.tmp.name, "ready.txt")
        runner_script = os.path.join(self.tmp.name, "run_daemon.py")
        with open(runner_script, "w", encoding="utf-8") as f:
            f.write(
                f"""
import os, sys, threading
from tz.core.log import Log
from tz.daemon.lifecycle import Stand, load_program

class SubFleet:
    def __init__(self, name, home, **opts):
        self.name = name
        self.log = Log(os.path.join(home, name, "log.jsonl"))
        self.log.append(self.log.make(name, "fleet.open", {{"boards": {{}}, "rights": {{}}, "admins": []}}, agent="coach"))
    @property
    def seq(self):
        return self.log.seq
    def spawn(self, objective, **kw):
        self.log.append(self.log.make(self.name, "task.add", {{"id": "t1", "objective": objective, **kw}}, task="t1", agent="coach"))
    def tasks(self, all=False):
        return []
    def agents(self):
        return []
    def close(self):
        self.log.append(self.log.make(self.name, "fleet.close", {{}}, agent="coach"))
        self.log.close()

class SubDoor:
    def __init__(self, fleet, sock):
        self.back = set()
        self._lock = threading.Lock()
        with open(sock, "wb") as fh:
            fh.write(b"ok")
        with open({ready_file!r}, "w") as rf:
            rf.write(str(os.getpid()))
    def seats(self):
        return []
    def close(self):
        pass

prog = load_program({prog_path!r})
stand = Stand(prog, home={self.home!r}, grace=60, fleet_factory=SubFleet, serve_factory=SubDoor, say=lambda _: None)
stand.run()
"""
            )

        env = dict(os.environ)
        src_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))
        env["PYTHONPATH"] = src_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")

        proc = subprocess.Popen(
            [sys.executable, runner_script],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 5.0
            while not os.path.exists(ready_file) and time.monotonic() < deadline:
                if proc.poll() is not None:
                    out, err = proc.communicate()
                    self.fail(f"daemon exited early ({proc.returncode}): {err.decode()}")
                time.sleep(0.02)
            self.assertTrue(os.path.exists(ready_file), "daemon never became ready")

            # 1. Status reports live PID while flock held
            st = stand_status("daemon1", home=self.home)
            self.assertTrue(st["running"])
            self.assertEqual(st["pid"], proc.pid)

            # 2. Second stand refuses while child holds lock
            s2 = Stand(load_program(prog_path), home=self.home, fleet_factory=FakeFleet, serve_factory=FakeDoor, say=lambda _: None)
            with self.assertRaises(StandBusyError):
                s2.start()

            # 3. Send SIGHUP -> daemon MUST survive!
            os.kill(proc.pid, signal.SIGHUP)
            time.sleep(0.2)
            self.assertIsNone(proc.poll(), "stand died on SIGHUP!")
            self.assertTrue(stand_status("daemon1", home=self.home)["running"])

            # 4. Clean SIGTERM stop via stand_stop()
            res = stand_stop("daemon1", home=self.home, wait=10.0)
            self.assertTrue(res["was_running"])
            self.assertTrue(res["stopped"])
            self.assertEqual(res["pid"], proc.pid)

            rc = proc.wait(timeout=5.0)
            self.assertEqual(rc, 0)

            # 5. Lock released and atomic backup created matching log.jsonl
            self.assertFalse(stand_status("daemon1", home=self.home)["running"])
            log_file = os.path.join(self.home, "daemon1", "log.jsonl")
            events, torn = read_log(log_file)
            self.assertEqual(torn, 0)
            self.assertEqual(events[-1]["kind"], "fleet.close")
            last_seq = events[-1]["seq"]

            backup_file = os.path.join(self.home, "daemon1", "backups", f"log.{last_seq}.jsonl")
            self.assertTrue(os.path.isfile(backup_file), f"missing backup {backup_file}")
            with open(log_file, "rb") as f1, open(backup_file, "rb") as f2:
                self.assertEqual(f1.read(), f2.read())
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()

    def test_failed_background_start_says_why(self) -> None:
        log_file = os.path.join(self.tmp.name, "up.log")

        def up(source: str) -> str:
            with self.assertRaises(StandError) as caught:
                start_daemon(self._write_program("why.py", source), home=self.home, log_file=log_file, wait=30.0)
            return str(caught.exception)

        # A refusal of several lines comes whole: its first line names the fault, its last only the way out
        log = Log(os.path.join(self.home, "why", "log.jsonl"))
        log.append(log.make("why", "fleet.open", {"captains": ["lead"]}, agent="coach"))
        log.close()
        said = up("NAME = 'why'\nFLEET = {'captains': ['boss']}\n")
        self.assertIn(f"(see {log_file})", said)
        self.assertIn("refusing to reopen", said)
        self.assertIn("captains: existing=['lead'] != requested=['boss']", said)
        self.assertIn("--allow-config-change", said)

        # A crash gives its last line, and nothing an older start left in the same log
        said = up("NAME = 'why'\nFLEET = {'captains': ['lead']}\ndef START(fleet):\n    raise RuntimeError('no disk today')\n")
        self.assertIn("no disk today", said)
        self.assertNotIn("Traceback", said)
        self.assertNotIn("refusing to reopen", said)


@unittest.skipUnless(shutil.which("git"), "git is not on PATH")
class TestGitHook(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = os.path.join(self.tmp.name, "fleets")
        self.repo = os.path.join(self.tmp.name, "repo")
        os.makedirs(self.repo, exist_ok=True)
        self._git(self.repo, "init", "-b", "main")
        self._git(self.repo, "config", "user.name", "Test User")
        self._git(self.repo, "config", "user.email", "test@example.com")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _git(self, cwd: str, *args: str) -> str:
        proc = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, encoding="utf-8", check=True)
        return proc.stdout

    def test_emit_post_commit_main_standing_vs_feature_low_and_worktree_install(self) -> None:
        # Commit 1 on main (root commit: parent_sha is None)
        with open(os.path.join(self.repo, "a.py"), "w", encoding="utf-8") as f:
            f.write("x = 1\n")
        self._git(self.repo, "add", "a.py")
        self._git(self.repo, "commit", "-m", "initial commit")

        info1 = extract_commit_info(self.repo)
        self.assertEqual(info1["branch"], "main")
        self.assertIsNone(info1["parent_sha"])
        self.assertEqual(info1["files_changed"], ["a.py"])

        res_main = emit_post_commit("tz", self.repo, home=self.home)
        self.assertEqual(res_main["key"], "head/main")
        self.assertEqual(res_main["priority"], "standing")
        self.assertEqual(res_main["recorded"], "spool")

        # Commit 2 on feature branch -> priority MUST be "low" (not standing!)
        self._git(self.repo, "checkout", "-b", "v2/feature-x")
        with open(os.path.join(self.repo, "b.py"), "w", encoding="utf-8") as f:
            f.write("y = 2\n")
        self._git(self.repo, "add", "b.py")
        self._git(self.repo, "commit", "-m", "feat work")

        res_feat = emit_post_commit("tz", self.repo, home=self.home)
        self.assertEqual(res_feat["branch"], "v2/feature-x")
        self.assertEqual(res_feat["key"], "head/v2/feature-x")
        self.assertEqual(res_feat["priority"], "low")
        self.assertEqual(res_feat["parent_sha"], info1["sha"])
        self.assertEqual(res_feat["files_changed"], ["b.py"])

        # The hook never writes the log. The daemon ingests the spool through publish, oldest first.
        log_path = os.path.join(self.home, "tz", "log.jsonl")
        self.assertFalse(os.path.exists(log_path))
        spool_dir = os.path.join(self.home, "tz", "spool")
        self.assertEqual(len(os.listdir(spool_dir)), 2)
        from tz.core.fleet import Fleet
        from tz.hooks.git_commit import ingest_spool

        with Fleet("tz", home=self.home) as fleet:
            self.assertEqual(ingest_spool(fleet, fleet.folder), 2)
        self.assertEqual([n for n in os.listdir(spool_dir) if n.endswith(".json")], [])
        events, torn = read_log(log_path)
        self.assertEqual(torn, 0)
        claims = [e for e in events if e["kind"] == "claim"]
        self.assertEqual(len(claims), 2)
        self.assertEqual([c["agent"] for c in claims], ["git-hook", "git-hook"])
        self.assertEqual(claims[0]["body"]["key"], "head/main")
        self.assertEqual(claims[0]["body"]["priority"], "standing")
        self.assertEqual(claims[1]["body"]["key"], "head/v2/feature-x")
        self.assertEqual(claims[1]["body"]["priority"], "low")

        # Install 5-line post-commit hook in a worktree and verify executable & refusal on foreign hook
        wt_path = os.path.join(self.tmp.name, "wt-branch")
        self._git(self.repo, "worktree", "add", "-b", "v2/wt-test", wt_path)
        hook_path = install_post_commit_hook(wt_path, "tz", home=self.home)
        self.assertTrue(os.path.isfile(hook_path))
        self.assertTrue(os.stat(hook_path).st_mode & stat.S_IXUSR)
        with open(hook_path, "r", encoding="utf-8") as f:
            hook_lines = f.read().splitlines()
        self.assertEqual(len(hook_lines), 5)
        self.assertEqual(hook_lines[0], "#!/bin/sh")
        # a real commit, with no python3.12 on PATH: the hook must still reach the Python that has tz
        with open(os.path.join(wt_path, "c.py"), "w", encoding="utf-8") as f:
            f.write("z = 3\n")
        before = len(os.listdir(spool_dir))
        import tz

        src = os.path.dirname(os.path.dirname(os.path.abspath(tz.__file__)))  # the suite may run with a relative PYTHONPATH, the hook runs in another folder
        lean = {**os.environ, "PYTHONPATH": src, "PATH": os.pathsep.join([os.path.dirname(shutil.which("git") or "/usr/bin/git"), "/usr/bin", "/bin"])}
        for cmd in (["add", "c.py"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "from the hook"]):
            subprocess.run(["git", *cmd], cwd=wt_path, env=lean, check=True, capture_output=True)
        self.assertEqual(len(os.listdir(spool_dir)), before + 1)

        # Overwriting an unknown foreign hook without force=True must fail
        with open(hook_path, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\necho custom\n")
        with self.assertRaises(FileExistsError):
            install_post_commit_hook(wt_path, "tz", home=self.home, force=False)
        # With force=True it succeeds
        install_post_commit_hook(wt_path, "tz", home=self.home, force=True)


if __name__ == "__main__":
    unittest.main()

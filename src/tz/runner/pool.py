"""Demand-driven role-pool and named-seat process supervisor for Thinkzero v2."""

from __future__ import annotations

import inspect
import os
import queue
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from ..core.types import FINAL_STATUSES, Refused, make_address, valid_name
from .harnesses import (
    HARNESSES, HarnessSpec, allowed_tools, build_command, get_harness,
    make_scratch_home, normalize_tools, parse_tokens, total_tokens, verify_scratch_home,
)

RUNNER_BOARD = "runner"
ROW_FORMAT = 2
GRACE = 10.0
METERED_GRACE = 60.0
STOP_WAIT = 3.0
RESTARTS = 1
WAKE_TRIES = 2
LINE_MAX = 8 * 1024 * 1024
RUN_ENDED_LINK = "stopped: scratch-home login link tampered"

PROMPT = (
    "You are an agent in a Thinkzero fleet. Work in a loop: call take to claim a task; "
    "complete the objective using your allowed tools; call finish with the result; then call take again. "
    "When take returns no task, call recv and answer any asks with send (re set to the ask address), then exit. "
    "Do not ask for permission and do not stop while ready work remains."
)

_GUARD_CODE = (
    "import os,shutil,signal,sys,time\n"
    "signal.signal(signal.SIGINT,signal.SIG_IGN)\n"
    "g,f=set(),set()\n"
    "for raw in sys.stdin:\n"
    " w,_,r=raw.rstrip('\\n').partition(' ')\n"
    " if w=='bye': sys.exit(0)\n"
    " try:\n"
    "  if w=='pg': g.add(int(r))\n"
    "  elif w=='done': g.discard(int(r))\n"
    "  elif w=='rm': f.add(r)\n"
    "  elif w=='kept': f.discard(r)\n"
    " except ValueError: pass\n"
    "for pg in sorted(g):\n"
    " try: os.killpg(pg,signal.SIGTERM)\n"
    " except OSError: pass\n"
    "end=time.monotonic()+2.0\n"
    "while time.monotonic()<end and g:\n"
    " alive=0\n"
    " for pg in list(g):\n"
    "  try: os.killpg(pg,0); alive+=1\n"
    "  except OSError: pass\n"
    " if not alive: break\n"
    " time.sleep(0.05)\n"
    "for pg in sorted(g):\n"
    " try: os.killpg(pg,signal.SIGKILL)\n"
    " except OSError: pass\n"
    "for d in sorted(f): shutil.rmtree(d,True)\n"
)


def _killpg(pid: int, sig: int) -> bool:
    try:
        os.killpg(pid, sig)
        return True
    except OSError:
        return False


@dataclass(frozen=True, slots=True)
class SeatSpec:
    agent: str
    harness: str
    role: str | None = None
    pool: str | None = None
    opts: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PoolSpec:
    name: str
    role: str
    count: int
    harness: str
    members: tuple[str, ...]
    opts: dict[str, Any] = field(default_factory=dict)


@dataclass
class Session:
    sid: str
    agent: str
    harness: str
    why: str
    started: float
    role: str | None = None
    pool: str | None = None
    proc: subprocess.Popen[bytes] | None = None
    out: str = ""
    err: str = ""
    session_dir: str = ""
    cwd: str = ""
    temp_cwd: bool = False
    home: str | None = None
    real_home: str | None = None
    links: dict[str, str] = field(default_factory=dict)
    faults: list[str] = field(default_factory=list)
    argv: list[str] | None = None
    env: dict[str, str] | None = None
    seat: str | None = None
    ended: bool = False
    stopped: str | None = None
    killed: bool = False
    tools_reported: list[str] | None = None
    usage: dict[str, int] | None = None
    reader: threading.Thread | None = None
    waiter: threading.Thread | None = None


def _parse_seats(
    seats: dict[str, str | dict[str, Any]],
    harnesses: dict[str, dict[str, Any]] | None,
) -> tuple[dict[str, SeatSpec], dict[str, PoolSpec]]:
    if not isinstance(seats, dict) or not seats:
        raise ValueError("SEATS must be a non-empty mapping of agents")
    global_opts = harnesses or {}
    agent_map: dict[str, SeatSpec] = {}
    pools: dict[str, PoolSpec] = {}

    for key, raw in seats.items():
        if not valid_name(key):
            raise ValueError(f"invalid agent/pool name: {key!r}")
        cfg = {"harness": raw} if isinstance(raw, str) else dict(raw) if isinstance(raw, dict) else None
        if cfg is None:
            raise ValueError(f"agent {key!r} spec must be a harness name or dict")
        harness = cfg.get("harness")
        if not isinstance(harness, str) or harness not in HARNESSES:
            raise KeyError(f"agent {key!r}: unknown harness {harness!r}")

        opts = {**(global_opts.get(harness) or {}), **{k: v for k, v in cfg.items() if k not in ("harness", "role", "count")}}
        if "tools" in opts:
            opts["tools"] = normalize_tools(opts["tools"])
        role = cfg.get("role")
        if role is not None and not valid_name(role):
            raise ValueError(f"agent {key!r}: invalid role {role!r}")

        if "count" in cfg:
            count = cfg["count"]
            if type(count) is not int or count < 1:
                raise ValueError(f"pool {key!r}: count must be an int >= 1, got {count!r}")
            pool_role = role or key
            members = tuple(f"{key}-{i}" for i in range(1, count + 1))
            pools[key] = PoolSpec(key, pool_role, count, harness, members, opts)
            for m in members:
                if m in agent_map:
                    raise ValueError(f"duplicate agent name {m!r}")
                agent_map[m] = SeatSpec(m, harness, role=pool_role, pool=key, opts=opts)
        else:
            if key in agent_map:
                raise ValueError(f"duplicate agent name {key!r}")
            agent_map[key] = SeatSpec(key, harness, role=role, pool=None, opts=opts)
    return agent_map, pools


def _record_spent(fleet: Any, seat: str, usage: dict[str, int]) -> None:
    fn = getattr(fleet, "spent", None)
    if fn is None:
        return
    tot = total_tokens(usage) or 0
    payload = {
        "input": usage.get("input", 0), "cache_read": usage.get("cache_read", 0),
        "cache_write": usage.get("cache_write", 0), "output": usage.get("output", 0), "tokens": tot,
    }
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        fn(seat, **payload)
        return
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        fn(seat, **payload)
    else:
        accepted = {k: v for k, v in payload.items() if k in params}
        fn(seat, **accepted) if accepted else fn(seat, tot)


def _publish_row(fleet: Any, body: dict[str, Any]) -> None:
    fn = getattr(fleet, "publish", None)
    if fn is not None:
        try:
            fn({"kind": "row", "priority": "low", "body": body}, board=RUNNER_BOARD)
        except Refused:
            pass


class Runner:
    """Supervises named seats and demand-driven role pools against a Thinkzero v2 Fleet and Door."""

    def __init__(
        self,
        fleet: Any,
        door: Any,
        seats: dict[str, str | dict[str, Any]],
        *,
        harnesses: dict[str, dict[str, Any]] | None = None,
        workdir: str | None = None,
        poll: float = 0.05,
        prompt: str = PROMPT,
        environ: dict[str, str] | None = None,
        kill: tuple[str, float] | None = None,
    ) -> None:
        """`kill` is `(agent, second)`: at that second of the run the named worker gets SIGKILL, with no warning,
        no restart and no `gone`. The fleet is told nothing, so the worker's grants run out by their own TTL."""
        if poll <= 0:
            raise ValueError("poll must be > 0")
        self.fleet, self.door, self.poll = fleet, door, float(poll)
        self.workdir = os.path.abspath(workdir) if workdir else None
        self.prompt = prompt
        self.environ = dict(os.environ if environ is None else environ)
        self.agents, self.pools = _parse_seats(seats, harnesses)
        self._pool_by_role = {p.role: p for p in self.pools.values()}
        if kill is not None and (kill[0] not in self.agents or type(kill[1]) not in (int, float) or kill[1] < 0):
            raise ValueError(f"kill must be (agent, second >= 0) for an agent in SEATS, got {kill!r}")
        self._kill = None if kill is None else (kill[0], float(kill[1]))
        self.killed: dict[str, Any] | None = None  # what the kill switch did, once it has fired
        self.orphaned: list[str] = []  # tasks the killed worker held. `wait` does not wait for them
        self._t0 = time.monotonic()

        folder = getattr(fleet, "folder", None)
        self.dir = os.path.join(os.path.abspath(folder), "runner") if folder else tempfile.mkdtemp(prefix="tz-runner-")
        for sub in ("", "tickets", "sessions", "homes"):
            os.makedirs(os.path.join(self.dir, sub), mode=0o700, exist_ok=True)

        self.errors: list[str] = []
        self.sessions: list[Session] = []
        self.rows: list[dict[str, Any]] = []
        self.landed: list[tuple[str, str, str]] = []
        self.moved: list[str] = []
        self.tickets: dict[str, str] = {}
        self.failed = False

        self._q: queue.Queue[tuple[Any, ...]] = queue.Queue()
        self._seq_n: dict[str, int] = {}
        self._versions: dict[str, str | None] = {}
        self._tried_named: set[tuple[str, str]] = set()
        self._restarts: dict[str, int] = {}
        self._crash_streak: dict[str, int] = {}
        self._pool_nojoin: dict[str, int] = {}
        self._pending_wake: dict[str, list[str]] = {}
        self._owed: dict[str, dict[str, int]] = {}
        self._await: dict[str, Session] = {}
        self._done_items: set[str] = set()
        self._watch_items: list[str] | None = None
        self._done = threading.Event()
        self._stopping = False
        self._stopped = False
        self._guard: subprocess.Popen[bytes] | None = None
        self._glock = threading.Lock()

        for spec in self.agents.values():
            self._ensure_ticket(spec)
        if hasattr(door, "on_join"):
            door.on_join = lambda seat, agent: self._q.put(("join", seat, agent))
        if hasattr(door, "on_drop"):
            door.on_drop = lambda seat, agent: self._q.put(("drop", seat, agent))
        if hasattr(fleet, "watch"):
            fleet.watch(self._watch)
        self._thread = threading.Thread(target=self._loop, daemon=True, name="tz-runner")

    def __enter__(self) -> Runner:
        self._start_guard()
        self._t0 = time.monotonic()
        self._thread.start()
        self._q.put(("check",))
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    def wait(self, items: list[str] | tuple[str, ...], timeout: float | None = None) -> bool:
        self._watch_items = list(items)
        self._q.put(("check",))
        self._done.wait(timeout)
        return self._done.is_set() and not self.failed

    def stop(self, grace: float | None = None) -> None:
        if self._stopped:
            return
        self._stopped = True
        if grace is None:
            if self._done.is_set() and not self.failed:
                metered = any(spec.opts.get("pilot_meter") is not None for spec in self.agents.values())
                grace = METERED_GRACE if metered else GRACE
            else:
                grace = 0.0
        deadline = time.monotonic() + max(0.0, grace)

        if self._thread.is_alive():
            halted = threading.Event()
            self._q.put(("halt", halted))
            halted.wait(10.0)

        started = [s for s in list(self.sessions) if s.proc is not None]
        for s in started:
            assert s.proc is not None
            try:
                s.proc.wait(max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                s.stopped = s.stopped or "stopped at the end of the run"
                if _killpg(s.proc.pid, signal.SIGTERM):
                    sibling = self.agents[s.agent].opts.get("pilot_meter")
                    if sibling:
                        for peer in started:
                            cause = self.agents[peer.agent].opts.get("pilot_meter")
                            if (peer.agent != s.agent and cause and cause.cap_stop_signaled
                                    and peer.sid == cause.cap_crossed_session):
                                sibling.record_cap_cancel(peer.agent)
                                break
        for s in started:
            assert s.proc is not None
            try:
                s.proc.wait(STOP_WAIT)
            except subprocess.TimeoutExpired:
                _killpg(s.proc.pid, signal.SIGKILL)
                s.proc.wait()
        for s in started:
            if s.waiter is not None:
                s.waiter.join(10.0)
        if self._thread.is_alive():
            done = threading.Event()
            self._q.put(("stop", done))
            done.wait(15.0)
            self._thread.join(5.0)
        self._stop_guard()

    # ---- orphan guard ----

    def _start_guard(self) -> None:
        try:
            self._guard = subprocess.Popen(
                [sys.executable, "-I", "-c", _GUARD_CODE],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
            )
        except OSError:
            self._guard = None

    def _say_guard(self, line: str) -> None:
        with self._glock:
            if self._guard and self._guard.stdin:
                try:
                    self._guard.stdin.write((line + "\n").encode("utf-8"))
                    self._guard.stdin.flush()
                except (OSError, ValueError):
                    pass

    def _stop_guard(self) -> None:
        self._say_guard("bye")
        with self._glock:
            g, self._guard = self._guard, None
        if g is not None:
            try:
                if g.stdin:
                    g.stdin.close()
            except OSError:
                pass
            try:
                g.wait(5.0)
            except subprocess.TimeoutExpired:
                g.kill()
                g.wait()

    # ---- fleet watcher & supervisor loop ----

    def _watch(self, ev: dict[str, Any]) -> None:
        kind, body = ev.get("kind"), ev.get("body") or {}
        if kind in ("task.add", "task.end", "task.take", "task.cancel", "task.wait", "task.hand"):
            self._q.put(("check",))
        elif kind == "seat.join":
            seat, agent = body.get("seat"), ev.get("agent") or body.get("agent")
            if isinstance(seat, str) and isinstance(agent, str):
                self._q.put(("join", seat, agent))
        elif kind == "msg" and body.get("wake"):
            self._q.put(("wake", body.get("id"), body.get("to")))
        elif kind == "call":
            told = [t[0] for t in (body.get("told") or []) if isinstance(t, (list, tuple)) and t and isinstance(t[0], str) and "/msg/" in t[0]]
            if told:
                self._q.put(("told", body.get("seat"), ev.get("agent"), told))

    def _loop(self) -> None:
        while True:
            try:
                ev = self._q.get(timeout=self.poll)
            except queue.Empty:
                ev = ("check",)
            try:
                self._check_links()
            except Exception as err:
                self.errors.append(f"links: {type(err).__name__}: {err}")
            if self._kill is not None and self.killed is None:
                self._check_kill()
            if ev[0] == "stop":
                self._drain()
                ev[1].set()
                return
            try:
                getattr(self, "_on_" + ev[0])(*ev[1:])
            except Exception as err:
                self.errors.append(f"{ev[0]}: {type(err).__name__}: {err}")

    def _drain(self) -> None:
        while True:
            try:
                ev = self._q.get_nowait()
            except queue.Empty:
                return
            if ev[0] in ("exit", "join", "told"):
                try:
                    getattr(self, "_on_" + ev[0])(*ev[1:])
                except Exception as err:
                    self.errors.append(f"{ev[0]}: {type(err).__name__}: {err}")

    def _all_tasks(self) -> list[dict[str, Any]]:
        fn = getattr(self.fleet, "tasks", None)
        if fn is None:
            return []
        try:
            return list(fn(all=True))
        except TypeError:
            return list(fn())

    def _live(self, agent: str) -> Session | None:
        return next((s for s in reversed(self.sessions) if s.agent == agent and not s.ended), None)

    def _end(self, why: str) -> None:
        self.errors.append(why)
        self.failed = True
        self._done.set()

    def _check_kill(self) -> None:
        """The kill switch. A worker that is not running at the set second is killed when it next runs."""
        assert self._kill is not None
        agent, at = self._kill
        s = self._live(agent)
        if self._stopping or time.monotonic() - self._t0 < at or s is None or s.proc is None or s.proc.poll() is not None:
            return
        s.killed = True
        self.killed = {"agent": agent, "session": s.sid, "at": at, "seconds": round(time.monotonic() - self._t0, 3)}
        _killpg(s.proc.pid, signal.SIGKILL)

    def _held_by(self, agent: str, tasks: list[dict[str, Any]]) -> list[str]:
        return [
            t["address"] for t in tasks
            if (t.get("status") in ("running", "waiting") and t.get("holder") == agent)
            or (t.get("status") == "ready" and (t.get("holder") == agent or (t.get("holder") is None and t.get("agent") == agent)))
        ]

    # ---- scratch-home link checks ----

    def _check_links(self) -> None:
        for s in list(self.sessions):
            if s.links and s.home and not s.ended and not s.faults:
                found = verify_scratch_home(s.home, s.links, real_home=s.real_home)
                if found:
                    self._link_fault(s, found)

    def _link_fault(self, s: Session, found: list[str]) -> None:
        s.faults = list(found)
        for item in found:
            if item not in self.moved:
                self.moved.append(item)
        self._end(f"{s.sid}: scratch-home fault ({'; '.join(found)}); stopping run and keeping homes")
        for x in list(self.sessions):
            if x.proc is not None and not x.ended and x.proc.poll() is None:
                x.stopped = x.stopped or RUN_ENDED_LINK
                _killpg(x.proc.pid, signal.SIGTERM)
                threading.Timer(STOP_WAIT, _killpg, (x.proc.pid, signal.SIGKILL)).start()

    # ---- scheduling & demand-driven role pool scaling ----

    def _on_check(self) -> None:
        tasks = self._all_tasks()
        if not self._stopping and not self.failed:
            for t in tasks:
                if t.get("status") != "ready":
                    continue
                target, tid = t.get("holder") or t.get("agent"), t["address"]
                spec = self.agents.get(target)
                if spec is not None and spec.pool is None and (target, tid) not in self._tried_named and self._live(target) is None:
                    self._tried_named.add((target, tid))
                    self._start(spec, "task")

            active_holders = {t.get("holder") for t in tasks if t.get("status") in ("running", "waiting") and t.get("holder")}
            for pool in self.pools.values():
                for t in tasks:
                    if t.get("status") == "ready":
                        who = t.get("holder") or t.get("agent")
                        if who in pool.members and self._live(who) is None:
                            self._start(self.agents[who], "task")
                ready_pool = [
                    t for t in tasks
                    if t.get("status") == "ready" and not t.get("holder")
                    and (t.get("agent") in (pool.role, pool.name) or t.get("role") == pool.role)
                ]
                if not ready_pool:
                    continue
                live_members = [m for m in pool.members if self._live(m) is not None]
                busy_live = sum(1 for m in live_members if m in active_holders)
                to_start = min(pool.count, len(ready_pool) + busy_live) - len(live_members)
                if to_start > 0:
                    idle_members = [m for m in pool.members if self._live(m) is None]
                    for member in idle_members[:to_start]:
                        self._start(self.agents[member], "task")

        if self._watch_items is not None:
            statuses = {t["address"]: t.get("status") for t in tasks}
            if all(statuses.get(a) in FINAL_STATUSES or a in self.orphaned for a in self._watch_items):
                self._done.set()

    # ---- wake handling ----

    def _msg_address(self, mid: str) -> str:
        if mid.startswith("tz://"):
            return mid
        fn = getattr(self.fleet, "address", None)
        return fn("msg", mid) if fn else make_address(getattr(self.fleet, "name", "tz"), "msg", mid)

    def _resolve_wake_target(self, target: Any) -> SeatSpec | None:
        if not isinstance(target, str):
            return None
        if target in self.agents:
            return self.agents[target]
        pool = self.pools.get(target) or self._pool_by_role.get(target)
        if pool is None:
            return None
        return next((self.agents[m] for m in pool.members if self._live(m) is not None), self.agents[pool.members[0]])

    def _on_wake(self, mid: Any, target: Any) -> None:
        spec = self._resolve_wake_target(target)
        if spec is None or not isinstance(mid, str):
            return
        item = self._msg_address(mid)
        self._owed.setdefault(spec.agent, {})[item] = 0
        live = self._live(spec.agent)
        if live is None:
            self._wake_agent(spec, item)
        else:
            self._await[item] = live

    def _wake_agent(self, spec: SeatSpec, item: str) -> None:
        self._owed.setdefault(spec.agent, {})[item] = self._owed.get(spec.agent, {}).get(item, 0) + 1
        if self._live(spec.agent) is None and self._start(spec, "wake") is None:
            return
        self._pending_wake.setdefault(spec.agent, []).append(item)

    def _on_told(self, seat: str | None, agent: str | None, items: list[str]) -> None:
        for item in items:
            s = self._await.get(item)
            if s is not None and s.agent == agent and not s.ended:
                del self._await[item]
                self._land(item, "news", seat, s.agent)

    def _land(self, item: str, way: str, seat: str | None, agent: str) -> None:
        if item in self._done_items:
            return
        self._done_items.add(item)
        if hasattr(self.fleet, "landed"):
            self.fleet.landed(item, way, seat=seat)
        self.landed.append((item, way, agent))

    def _on_join(self, seat: str, agent: str) -> None:
        s = next((x for x in reversed(self.sessions) if x.agent == agent and x.seat is None and not x.ended), None)
        if s is None:
            return
        s.seat = seat
        for item in self._pending_wake.pop(agent, []):
            self._land(item, "wake", seat, agent)

    def _on_drop(self, seat: str, agent: str) -> None:
        pass

    def _on_halt(self, done: threading.Event) -> None:
        self._stopping = True
        done.set()

    # ---- tickets, session start, stream guard, and exit ----

    def _ensure_ticket(self, spec: SeatSpec) -> str:
        if spec.agent in self.tickets:
            return self.tickets[spec.agent]
        path = os.path.join(self.dir, "tickets", spec.agent)
        token = self.door.ticket(spec.agent, role=spec.role) if spec.role is not None else self.door.ticket(spec.agent)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(token)
        self.tickets[spec.agent] = path
        return path

    def _relay_argv(self, ticket_path: str) -> list[str]:
        custom = getattr(self.door, "relay_cmd", None)
        if callable(custom):
            return list(custom(ticket_path))
        if isinstance(custom, (list, tuple)):
            return [*custom, "--socket", self.door.path, "--ticket-file", ticket_path]
        return [sys.executable, "-m", "tz", "relay", "--socket", self.door.path, "--ticket-file", ticket_path]

    def _version(self, spec: SeatSpec, h: HarnessSpec) -> str | None:
        if spec.harness not in self._versions:
            scratch = os.path.join(self.dir, "version", spec.harness)
            os.makedirs(scratch, mode=0o700, exist_ok=True)
            self._versions[spec.harness] = h.version(spec.opts, scratch=scratch)
        return self._versions[spec.harness]

    def _emit_row(self, event: str, s: Session, version: str | None, why: str, **extra: Any) -> None:
        body: dict[str, Any] = {
            "runner": ROW_FORMAT, "event": event, "session": s.sid, "agent": s.agent,
            "role": s.role, "pool": s.pool, "harness": s.harness,
            "model": self.agents[s.agent].opts.get("model") or get_harness(s.harness).default_model,
            "version": version, "why": why,
        }
        if event == "exit":
            body.update(extra)
        self.rows.append(body)
        _publish_row(self.fleet, body)

    def _start(self, spec: SeatSpec, why: str) -> Session | None:
        if self._stopping or self.failed or (self.killed is not None and self.killed["agent"] == spec.agent):
            return None  # a killed worker stays dead
        h = get_harness(spec.harness)
        n = self._seq_n[spec.agent] = self._seq_n.get(spec.agent, 0) + 1
        s = Session(f"{spec.agent}-{n}", spec.agent, spec.harness, why, time.monotonic(), role=spec.role, pool=spec.pool)
        if meter := spec.opts.get("pilot_meter"):
            if meter.sessions and (meter.receipt()["fault"] or meter.total >= meter.limit):
                self._end(f"{spec.agent}: no metered budget for another session")
                return None
            meter.observe(s.sid, b"")
        version = self._version(spec, h)
        self._emit_row("start", s, version, why)

        base = os.path.join(self.dir, "sessions", s.sid)
        s.out, s.err, s.session_dir = base + ".out", base + ".err", base
        cfg_cwd = spec.opts.get("workdir") or spec.opts.get("cwd") or self.workdir
        s.cwd = os.path.abspath(cfg_cwd) if cfg_cwd else tempfile.mkdtemp(prefix="tzs-", dir="/tmp" if os.path.isdir("/tmp") else None)
        s.temp_cwd = not bool(cfg_cwd)

        try:
            os.makedirs(s.session_dir, mode=0o700, exist_ok=True)
            if h.login_files:
                s.real_home = h.real_home(spec.opts, self.environ)
                if not s.real_home:
                    raise ValueError(f"{h.name}: no real home configured")
                s.home = os.path.join(self.dir, "homes", s.sid)
                s.links = make_scratch_home(s.real_home, s.home, h.login_files)
            s.argv, s.env = build_command(
                spec.harness, self._relay_argv(self._ensure_ticket(spec)), spec.opts,
                session_dir=s.session_dir, prompt=self.prompt, scratch_home=s.home, environ=self.environ,
            )
            with open(s.err, "wb") as fe:
                s.proc = subprocess.Popen(
                    s.argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=fe,
                    cwd=s.cwd, env=s.env, start_new_session=True,
                )
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as err:
            if s.temp_cwd:
                shutil.rmtree(s.cwd, True)
            s.ended = True
            self.sessions.append(s)
            fail_why = f"never started: {type(err).__name__}: {err}"
            self._emit_row("exit", s, version, fail_why, code=None, seat=None, joined=False, tokens=None, seconds=round(time.monotonic() - s.started, 3))
            self._end(f"{s.sid}: {fail_why}")
            return None

        self._say_guard(f"pg {s.proc.pid}")
        if s.temp_cwd:
            self._say_guard(f"rm {s.cwd}")
        self.sessions.append(s)
        s.reader = threading.Thread(target=self._read_stdout, args=(s, spec, h), daemon=True, name=f"tz-out-{s.sid}")
        s.waiter = threading.Thread(target=self._reap, args=(s,), daemon=True, name=f"tz-wait-{s.sid}")
        s.reader.start()
        s.waiter.start()
        return s

    def _read_stdout(self, s: Session, spec: SeatSpec, h: HarnessSpec) -> None:
        assert s.proc is not None and s.proc.stdout is not None
        allowed = allowed_tools(spec.opts.get("tools"))
        with open(s.out, "wb") as fo:
            while (raw := s.proc.stdout.readline(LINE_MAX + 1)):
                if len(raw) > LINE_MAX:
                    if not s.stopped:
                        s.stopped = f"stopped: stdout line exceeded {LINE_MAX} bytes"
                        _killpg(s.proc.pid, signal.SIGTERM)
                        threading.Timer(STOP_WAIT, _killpg, (s.proc.pid, signal.SIGKILL)).start()
                    continue
                fo.write(raw)
                fo.flush()
                meter = spec.opts.get("pilot_meter")
                if meter and (fault := meter.observe(s.sid, raw)) and not s.stopped:
                    s.stopped = fault
                    if fault == "worker token cap exceeded" and _killpg(s.proc.pid, signal.SIGKILL):
                        meter.record_cap_stop()
                    elif fault != "worker token cap exceeded":
                        _killpg(s.proc.pid, signal.SIGKILL)
                if s.stopped or (h.extract_tools is None and h.refuse_line is None):
                    continue
                line, why = raw.decode("utf-8", "replace"), None
                try:
                    if h.extract_tools and (names := h.extract_tools(line)) is not None:
                        s.tools_reported = list(names)
                    if h.refuse_line:
                        why = h.refuse_line(line, allowed)
                except Exception:
                    why = None
                if why:
                    s.stopped = why
                    _killpg(s.proc.pid, signal.SIGTERM)
                    threading.Timer(STOP_WAIT, _killpg, (s.proc.pid, signal.SIGKILL)).start()
        s.proc.stdout.close()

    def _reap(self, s: Session) -> None:
        assert s.proc is not None
        s.proc.wait()
        _killpg(s.proc.pid, signal.SIGKILL)
        if s.reader is not None:
            s.reader.join(10.0)
        self._say_guard(f"done {s.proc.pid}")
        self._q.put(("exit", s))

    def _gone(self, seat: str | None) -> None:
        if seat is not None and hasattr(self.fleet, "gone"):
            self.fleet.gone(seat, "exit")

    def _on_exit(self, s: Session) -> None:
        s.ended = True
        assert s.proc is not None
        code, seconds = s.proc.returncode, round(time.monotonic() - s.started, 3)
        if s.temp_cwd:
            shutil.rmtree(s.cwd, True)
            self._say_guard(f"kept {s.cwd}")

        spec, h = self.agents[s.agent], get_harness(s.harness)
        try:
            with open(s.out, encoding="utf-8", errors="replace") as fh:
                s.usage = parse_tokens(s.harness, fh.read())
        except (OSError, ValueError):
            s.usage = None

        if s.seat is not None:
            if s.usage is not None:
                _record_spent(self.fleet, s.seat, s.usage)
            if hasattr(self.fleet, "transcript"):
                self.fleet.transcript(s.seat, s.out)

        if s.links and s.home and not s.faults:
            found = verify_scratch_home(s.home, s.links, real_home=s.real_home)
            if found:
                self._link_fault(s, found)

        why = ("never joined, " if s.seat is None else "") + (f"signal {-code}" if code < 0 else f"exit {code}")
        if s.stopped:
            why += f", {s.stopped}"
        if s.killed:
            why += f", killed by the run at {self._kill[1]:g}s"  # type: ignore[index]
        if s.faults:
            why += f", scratch-home fault ({'; '.join(s.faults)})"

        tasks = self._all_tasks()
        held = self._held_by(s.agent, tasks) if self._live(s.agent) is None else []
        again: str | None = None

        if s.killed:  # no restart and no `gone`: to the fleet this worker just went quiet
            self.orphaned.extend(t for t in held if t not in self.orphaned)
        elif s.faults or s.stopped == RUN_ENDED_LINK:
            self._gone(s.seat)
        elif s.stopped and not s.stopped.startswith("stopped at the end"):
            self._gone(s.seat)
            self._end(f"{s.sid}: {s.stopped}")
        elif held and not self._stopping:
            exhausted = [t for t in held if self._restarts.get(t, 0) >= RESTARTS]
            if exhausted:
                self._gone(s.seat)
                self._end(f"{s.sid}: ended holding {', '.join(exhausted)} after {RESTARTS} restart")
            else:
                for t in held:
                    self._restarts[t] = self._restarts.get(t, 0) + 1
                    self._tried_named.add((s.agent, t))
                again = "restart"
        elif code != 0 and not self._stopping:
            self._gone(s.seat)
            streak = self._crash_streak.get(s.agent, 0)
            if streak >= RESTARTS:
                self._end(f"{s.sid}: crashed ({why}) after {RESTARTS} restart")
            else:
                self._crash_streak[s.agent] = streak + 1
                again = "restart"
        else:
            self._crash_streak.pop(s.agent, None)
            self._gone(s.seat)
            if s.pool is not None and s.seat is None and not self._stopping:
                pool = self.pools[s.pool]
                if any(t.get("status") == "ready" and not t.get("holder") and (t.get("agent") in (pool.role, pool.name) or t.get("role") == pool.role) for t in tasks):
                    self._pool_nojoin[s.pool] = self._pool_nojoin.get(s.pool, 0) + 1
                    if self._pool_nojoin[s.pool] > pool.count + RESTARTS:
                        self._end(f"{s.sid}: pool {s.pool!r} exited without joining while tasks remain ready")
            elif s.pool is not None:
                self._pool_nojoin.pop(s.pool, None)

        self._emit_row("exit", s, self._version(spec, h), why, code=code, seat=s.seat, joined=s.seat is not None, tokens=s.usage, seconds=seconds)

        restarted = self._start(spec, again) if again else None
        if again and restarted is None:
            self._gone(s.seat)
        if self._live(s.agent) is None:
            self._pending_wake.pop(s.agent, None)
        for item in [i for i, sess in self._await.items() if sess is s]:
            if restarted is not None:
                self._await[item] = restarted
            else:
                del self._await[item]
        self._rewake(spec)
        self._q.put(("check",))

    def _rewake(self, spec: SeatSpec) -> None:
        if self._live(spec.agent) is not None or not hasattr(self.fleet, "read"):
            return
        for item, tries in list(self._owed.get(spec.agent, {}).items()):
            if item in self._await or tries >= WAKE_TRIES:
                continue
            try:
                m = self.fleet.read(item)
            except Refused:
                continue
            if isinstance(m, dict) and (m.get("answered") or m.get("withdrawn")):
                continue
            self._wake_agent(spec, item)

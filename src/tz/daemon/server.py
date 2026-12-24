"""Unix-socket MCP server with HMAC tickets, kept seats, fast peek, and usage reporting."""

from __future__ import annotations

import contextlib
import errno
import inspect
import json
import os
import queue
import secrets
import selectors
import socket
import stat
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Iterator

from .. import __version__
from ..core.fleet import writing
from ..core.types import head_line, overlap_scope
from ..mcp.detect_harness import clean_harness
from ..mcp.session import McpSession, encode_message, jsonrpc_error
from .auth import (
    WIRE,
    DEFAULT_TTL,
    TicketError,
    consume_join_code,
    MAX_SUN_PATH,
    ensure_face_dir,
    ensure_sock_dir,
    ensure_key,
    issue_ticket,
    read_secret_file,
    resolve_fleet_dir,
    sock_path,
    verify_ticket,
    write_all_fsync,
)

from .paths import clean_trace

MEMBER_DOOR = "an invited machine reaches the hub only through the member protocol"
HELLO_TIMEOUT = 5.0
MAX_HELLO_BYTES = 65_536
MAX_LINE_BYTES = 4 * 1024 * 1024


def _quiet(fn: Callable, *args, **kwargs) -> None:
    try:
        fn(*args, **kwargs)
    except Exception:
        pass


def _fire_hook(fn: Callable | None, payload: dict) -> None:
    if fn is None:
        return
    try:
        fn(payload)
    except TypeError:
        _quiet(fn, payload.get("seat", ""), payload.get("agent", ""))
    except Exception:
        pass


def _join_fleet(fleet: object, agent: str, role: str | None, harness: str | None = None) -> tuple[str, str]:
    if hasattr(fleet, "join"):
        takes = harness and "harness" in inspect.signature(fleet.join).parameters  # older fleets join(name, role)
        seat = fleet.join(agent, role, harness=harness) if takes else fleet.join(agent, role)
        if hasattr(seat, "token") and hasattr(seat, "id"):
            return str(seat.token), str(seat.id)
        if isinstance(seat, tuple) and len(seat) == 2:
            return str(seat[0]), str(seat[1])
    if hasattr(fleet, "_join_token"):
        tok, sid = fleet._join_token(agent, role)
        return str(tok), str(sid)
    raise RuntimeError("fleet must implement join(name, role) or _join_token(name, role)")


def _reaped(state_seats: object, sid: str) -> bool:
    """True for a connection that is gone for good. One closed on purpose (tz leave, tz close) may attach again: its next call reopens it."""
    rec = getattr(state_seats, "seats", {}).get(sid, {}) if state_seats is not None else {}
    return rec.get("phase") == "gone" and not rec.get("closed")


def _nonneg_int(val: object, default: int = 0) -> int | None:
    if val is None:
        return default
    return val if (not isinstance(val, bool) and isinstance(val, int) and val >= 0) else None


def _save_seats_atomic(path: str, data: dict[str, dict]) -> None:
    """Persist `seats.json` atomically (`O_EXCL` tmp + `fsync` + `os.replace`, `0o600`)."""
    parent = os.path.dirname(path)
    raw = (json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
    for _ in range(16):
        tmp = os.path.join(parent, f".seats.{os.getpid()}.{secrets.token_hex(6)}.tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            break
        except FileExistsError:
            continue
    else:
        raise OSError("failed to allocate temp file for seats.json")
    try:
        write_all_fsync(fd, raw)
    except BaseException:
        os.close(fd)
        _quiet(os.unlink, tmp)
        raise
    os.close(fd)
    os.replace(tmp, path)


def _load_seats(path: str) -> dict[str, dict]:
    try:
        text = read_secret_file(path, max_bytes=1024 * 1024)
        obj = json.loads(text) if text else {}
    except (FileNotFoundError, TicketError, ValueError):
        return {}
    if not isinstance(obj, dict):
        return {}
    return {k: dict(v) for k, v in obj.items() if isinstance(k, str) and isinstance(v, dict) and isinstance(v.get("agent"), str)}


@dataclass(slots=True)
class _PendingHello:
    conn: socket.socket
    deadline: float
    buf: bytearray = field(default_factory=bytearray)


@dataclass(slots=True)
class _LiveSeat:
    seat_id: str
    agent: str
    role: str | None
    token: str
    session: str | None
    conn: socket.socket
    kept: bool


class Server:
    """Unix-socket MCP + peek + spent server for a Thinkzero v2 `Fleet`."""

    footprint_ttl = 120.0  # write footprints of an agent with no live link and no call this long are ignored

    def __init__(
        self,
        fleet: object,
        home: str | os.PathLike[str] | None = None,
        path: str | os.PathLike[str] | None = None,
        on_join: Callable[[dict], None] | None = None,
        on_drop: Callable[[dict], None] | None = None,
    ) -> None:
        self.fleet = fleet
        self.fleet_dir = resolve_fleet_dir(fleet, home)
        self.face_dir = ensure_face_dir(self.fleet_dir)
        self.key = ensure_key(self.fleet_dir)
        from .members import Guard

        self.guard = Guard(self.fleet_dir, fleet)  # a member machine's seats: the same rules on every call, whatever socket it came in on
        if hasattr(fleet, "member_check"):
            fleet.member_check = self.guard
        from .member_ops import Budget

        self._member_tokens: dict[str, str] = {}  # an invited machine's seat -> its connection's token, held here only
        self._member_budget = Budget()
        self.seats_path = os.path.join(self.face_dir, "seats.json")
        self.socket_path = os.path.abspath(os.fspath(path)) if path is not None else sock_path(self.fleet_dir)
        if len(self.socket_path.encode("utf-8")) >= MAX_SUN_PATH:
            raise ValueError(f"Unix socket path too long ({len(self.socket_path)} >= {MAX_SUN_PATH}): {self.socket_path}")
        self._on_join, self._on_drop = on_join, on_drop

        self._lock = threading.Lock()
        self._kept: dict[str, dict] = _load_seats(self.seats_path)
        self._live: dict[str, _LiveSeat] = {}
        self._side: dict[socket.socket, _LiveSeat] = {}  # a seat's earlier connections that are still being served
        self._reattached: set[str] = set()
        self._handing: dict[str, threading.Lock] = {}  # seat -> held from a reply being written until its read mark is kept
        self._seen: dict[str, float] = {}
        self._born = time.monotonic()
        self.last_activity = self._born  # any hello or call; the stand's idle exit reads it
        self._threads: set[threading.Thread] = set()
        self._worker_world = None
        self._worker_slots = threading.BoundedSemaphore(64)
        self._wait_slots = threading.BoundedSemaphore(48)
        self._closed = False
        self._listen_sock: socket.socket | None = None
        self._sock_stat: tuple[int, int] | None = None
        self._wake_r, self._wake_w = os.pipe()
        os.set_blocking(self._wake_r, False)
        os.set_blocking(self._wake_w, False)
        self._accept_thread: threading.Thread | None = None

    @property
    def path(self) -> str:
        return self.socket_path

    def _mark_seen(self, agent: str | None) -> None:
        self.last_activity = time.monotonic()
        if agent:
            self._seen[agent] = self.last_activity

    def _fresh(self, agent: str) -> bool:
        """An agent holds its footprints while linked, or within `footprint_ttl` of its last call."""
        if any(live.agent == agent for live in list(self._live.values())):
            return True
        return time.monotonic() - self._seen.get(agent, self._born) <= self.footprint_ttl

    @property
    def on_join(self) -> Callable | None:
        return self._on_join

    @on_join.setter
    def on_join(self, fn: Callable | None) -> None:
        self._on_join = fn

    @property
    def on_drop(self) -> Callable | None:
        return self._on_drop

    @on_drop.setter
    def on_drop(self, fn: Callable | None) -> None:
        self._on_drop = fn

    def ticket(self, agent: str, role: str | None = None, ttl: float = DEFAULT_TTL) -> str:
        """Issue an HMAC-SHA256 ticket for `agent` (and optional `role`)."""
        return issue_ticket(self.key, self.fleet.name, agent, role=role, ttl=ttl)

    def seats(self) -> list[dict[str, str]]:
        """Return currently attached live seats."""
        with self._lock:
            return [{"seat": s.seat_id, "agent": s.agent} for s in self._live.values()]

    @property
    def back(self) -> set[str]:
        with self._lock:
            return set(self._reattached)

    def start(self) -> None:
        parent = os.path.dirname(self.socket_path)
        if parent and parent != self.face_dir:
            if self.socket_path == sock_path(self.fleet_dir):
                ensure_sock_dir(self.socket_path)
            else:
                os.makedirs(parent, mode=0o700, exist_ok=True)
        self._remove_stale_socket()
        lsock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            lsock.bind(self.socket_path)
            os.chmod(self.socket_path, 0o600)
            st = os.lstat(self.socket_path)
            self._sock_stat = (st.st_dev, st.st_ino)
            lsock.listen(128)
            lsock.setblocking(False)
        except BaseException:
            lsock.close()
            raise
        self._listen_sock = lsock
        self._accept_thread = threading.Thread(target=self._accept_loop, name="tz-face-accept", daemon=True)
        self._accept_thread.start()
        from .sessions import Puller

        # Cloud sessions' traces wait at a door while this computer sleeps; this pulls them in, outbound, once a door is set.
        self._door_puller = Puller(self.fleet, self.fleet_dir, self._member_tokens, self._member_budget).start()

    def _remove_stale_socket(self) -> None:
        if not os.path.lexists(self.socket_path):
            return
        if not stat.S_ISSOCK(os.lstat(self.socket_path).st_mode):
            raise OSError(errno.EEXIST, f"non-socket exists at {self.socket_path}")
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(0.05)
        try:
            probe.connect(self.socket_path)
        except OSError:
            os.unlink(self.socket_path)
        else:
            raise OSError(errno.EADDRINUSE, f"socket already active: {self.socket_path}")
        finally:
            probe.close()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            live_conns = [s.conn for s in self._live.values()] + list(self._side)
        if self._worker_world is not None:
            self._worker_world.close()
        if getattr(self, "_door_puller", None) is not None:
            self._door_puller.stopped.set()
        _quiet(os.write, self._wake_w, b"x")
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=5.0)
        if self._listen_sock is not None:
            _quiet(self._listen_sock.close)
            self._listen_sock = None
        if self._sock_stat is not None:
            try:
                st = os.lstat(self.socket_path)
                if (st.st_dev, st.st_ino) == self._sock_stat:
                    os.unlink(self.socket_path)
            except OSError:
                pass
            self._sock_stat = None
        for conn in live_conns:
            self._close_conn(conn)
        with self._lock:
            threads = list(self._threads)
        for t in threads:
            if t is not threading.current_thread():
                t.join(timeout=2.0)
        for fd in (self._wake_r, self._wake_w):
            _quiet(os.close, fd)

    @staticmethod
    def _close_conn(conn: socket.socket) -> None:
        _quiet(conn.shutdown, socket.SHUT_RDWR)
        _quiet(conn.close)

    def _accept_loop(self) -> None:
        assert self._listen_sock is not None
        sel = selectors.DefaultSelector()
        sel.register(self._listen_sock, selectors.EVENT_READ, data="listen")
        sel.register(self._wake_r, selectors.EVENT_READ, data="wake")
        pending: list[_PendingHello] = []

        def drop(ph: _PendingHello, *, close: bool = True) -> None:
            if ph in pending:
                pending.remove(ph)
            _quiet(sel.unregister, ph.conn)
            if close:
                self._close_conn(ph.conn)

        try:
            while not self._closed:
                events = sel.select(timeout=0.25)
                now = time.monotonic()
                for key, _ in events:
                    tag = key.data
                    if tag == "wake":
                        _quiet(os.read, self._wake_r, 64)
                        break
                    if tag == "listen":
                        while True:
                            try:
                                conn, _ = self._listen_sock.accept()
                            except OSError:
                                break
                            conn.setblocking(False)
                            ph = _PendingHello(conn, now + HELLO_TIMEOUT)
                            pending.append(ph)
                            sel.register(conn, selectors.EVENT_READ, data=ph)
                        continue

                    ph = tag
                    try:
                        chunk = ph.conn.recv(65_536)
                    except BlockingIOError:
                        continue
                    except OSError:
                        chunk = b""
                    if not chunk:
                        drop(ph)
                        continue
                    ph.buf.extend(chunk)
                    nl = ph.buf.find(b"\n")
                    if nl != -1:
                        line, rest = bytes(ph.buf[:nl]), bytes(ph.buf[nl + 1 :])
                        drop(ph, close=False)
                        ph.conn.setblocking(True)
                        try:
                            self._dispatch_hello(ph.conn, line, rest)
                        except Exception:  # one bad hello must never kill the accept thread
                            self._close_conn(ph.conn)
                    elif len(ph.buf) > MAX_HELLO_BYTES:
                        drop(ph)

                if pending:
                    now = time.monotonic()
                    for ph in [p for p in pending if p.deadline <= now]:
                        drop(ph)
        finally:
            for ph in list(pending):
                drop(ph)
            sel.close()

    def _dispatch_hello(self, conn: socket.socket, line: bytes, rest: bytes) -> None:
        self.last_activity = time.monotonic()
        try:
            hello = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            self._reply_and_close(conn, {"ok": False, "error": "invalid hello JSON"})
            return
        if not isinstance(hello, dict) or hello.get("tz") != 2:
            self._reply_and_close(conn, {"ok": False, "error": "unsupported protocol version"})
            return
        if hello.get("leases_changed") is True:
            if self._worker_world is not None:
                with self._worker_world.leases_changed:
                    self._worker_world.leases_changed.notify_all()
            self._close_conn(conn)
            return
        if isinstance(hello.get("lease"), dict):
            from .leases import apply

            try:
                reply = {"ok": True, "lease": True, "result": apply(self.fleet, hello["lease"], key=self.key, far=self._member_lease(hello["lease"]))}
            except Exception as err:  # a refused lease is an answer, not a daemon fault
                reply = {"ok": False, "lease": True, "error": str(err) or type(err).__name__}
            self._reply_and_close(conn, reply)
            return
        if isinstance(hello.get("worker"), dict):
            if not self._worker_slots.acquire(blocking=False):
                self._reply_and_close(conn, jsonrpc_error(hello["worker"].get("id"), -32000, "too many worker calls"))
                return
            t = threading.Thread(target=self._worker_call, args=(conn, hello), daemon=True)
            with self._lock:
                self._threads.add(t)
            t.start()
            return
        if isinstance(hello.get("member"), dict):
            self._handle_member(conn, hello["member"])
            return
        if hello.get("peek") is True:
            self._handle_peek(conn, hello)
            return
        if hello.get("radar") is True:
            self._handle_radar(conn, hello)
            return
        if isinstance(hello.get("spent"), dict):
            self._handle_spent(conn, hello)
            return

        t = threading.Thread(target=self._run_mcp_connection, args=(conn, hello, rest), name="tz-face-seat", daemon=True)
        with self._lock:
            if self._closed:
                self._close_conn(conn)
                return
            self._threads.add(t)
        t.start()

    def _reply_and_close(self, conn: socket.socket, payload: dict) -> None:
        try:
            conn.settimeout(0.5)
            conn.sendall(encode_message(payload))
        except OSError:
            pass
        finally:
            self._close_conn(conn)

    def _is_member(self, agent: object) -> bool:
        """A seat of an invited machine: marked so in the log, or listed in members.json."""
        return isinstance(agent, str) and (agent in getattr(self.fleet.state, "members", {}) or self.guard.owner(agent) is not None)

    def _member_lease(self, lease: dict) -> bool:
        """The hub runs file claims for its own seats only. An invited machine claims through the member protocol."""
        if lease.get("op") in ("leases", "drop"):
            return False
        if lease.get("ticket") is not None and (why := self._member_refusal(verify_ticket(self.key, lease["ticket"], self.fleet.name, check_exp=True))):
            raise ValueError(why)
        if self._is_member(lease.get("seat")):
            raise ValueError(f"seat {lease.get('seat')} is an invited machine's: {MEMBER_DOOR}")
        return False

    def _member_refusal(self, payload: dict) -> str | None:
        """Why a verified ticket may not act here, else None. A ticket minted for a member machine (v3), or any ticket for an
        invited machine's seat, never acts on the hub's own doors: those machines have the member protocol."""
        if payload.get("machine") is not None or self._is_member(payload.get("agent")):
            return MEMBER_DOOR
        return None

    def _handle_member(self, conn: socket.socket, req: dict) -> None:
        """One member protocol operation, sent by the listener for a machine it verified. The reply is one line."""
        from . import member_ops
        from ..core.types import Refused as CoreRefused
        from .members import Refused as MemberRefused, strict_members

        rid = req.get("op", {}).get("id") if isinstance(req.get("op"), dict) else None
        try:
            machine = req.get("machine")
            ms = strict_members(self.fleet_dir)
            if not isinstance(machine, str) or machine not in ms:
                raise member_ops.Refused("no such machine in this fleet")
            rec = ms[machine]
            kind = (rec.get("rights") or {}).get("kind", member_ops.DEFAULT_KIND) if isinstance(rec.get("rights"), dict) else None
            parsed = member_ops.parse(kind if isinstance(kind, str) else "", req.get("op"))
            rid = parsed["id"]
            reply = {"ok": True, "id": rid, "result": member_ops.run(self.fleet, machine, rec, parsed, self._member_tokens, self._member_budget)}
        except (member_ops.Refused, MemberRefused, CoreRefused) as err:
            reply = {"ok": False, "refused": True, "id": rid, "error": str(err)}
        except Exception as err:  # a fault is still one answer, and says nothing of the hub's insides
            reply = {"ok": False, "id": rid, "error": f"the hub could not run that: {type(err).__name__}"}
        self._reply_and_close(conn, reply)

    def _worker_call(self, conn, hello):
        parked = False
        try:
            payload = verify_ticket(self.key, hello.get("ticket"), self.fleet.name)
            if why := self._member_refusal(payload):
                raise ValueError(f"refused: {why}")
            with self._lock:
                if self._closed:
                    return
                if self._worker_world is None:
                    from .worker import WorkerWorld
                    self._worker_world = WorkerWorld(self.fleet, self.key)
                world = self._worker_world
            request = hello["worker"]
            params = request.get("params", {})
            method = request.get("method")
            slow = method in ("tz/subscribe", "tz/driver.next") or (
                method in ("tz/worker", "tools/call") and isinstance(params, dict)
                and isinstance(params.get("arguments"), dict) and params["arguments"].get("wait_ms"))
            disconnected = threading.Event()
            if slow:
                parked = self._wait_slots.acquire(blocking=False)
                if not parked:
                    self._reply_and_close(conn, jsonrpc_error(request.get("id"), -32000, "too many subscriptions"))
                    return
                def watch_disconnect():
                    try:
                        conn.recv(1)
                    except OSError:
                        pass
                    world.interrupt(disconnected)
                threading.Thread(target=watch_disconnect, daemon=True).start()
            reply = world.dispatch(hello["ticket"], request, disconnected=disconnected)
            self._reply_and_close(conn, reply)
        except (ValueError, OSError) as exc:
            self._reply_and_close(conn, jsonrpc_error(hello["worker"].get("id"), -32001, str(exc)))
        finally:
            self._close_conn(conn)
            if parked:
                self._wait_slots.release()
            self._worker_slots.release()
            with self._lock:
                self._threads.discard(threading.current_thread())

    def _lookup_seat_token(
        self, *, seat_id: str | None = None, agent: str | None = None, session: str | None = None, required_agent: str | None = None
    ) -> tuple[str, str, str] | None:
        with self._lock:
            candidates: list[tuple[str, str, str, str | None]] = [
                (s.seat_id, s.agent, s.token, s.session) for s in reversed(list(self._live.values()))
            ] + [
                (sid, e["agent"], e["token"], e.get("session"))
                for sid, e in reversed(list(self._kept.items()))
                if not e.get("replaced") and isinstance(e.get("token"), str)
            ]
        for sid, ag, tok, sess in candidates:
            if required_agent and ag != required_agent:
                continue
            if seat_id:
                if sid == seat_id:
                    return sid, ag, tok
            elif session:
                if sess == session and (not agent or ag == agent):
                    return sid, ag, tok
            elif (agent or required_agent) and ag == (agent or required_agent):
                return sid, ag, tok
        return None

    def _named_ticket_agent(self, conn: socket.socket, hello: dict, agent: str | None) -> str | None:
        """Peek and radar name a seat only with a live ticket for its agent. Replies and returns None on refusal."""
        try:
            payload = verify_ticket(self.key, hello.get("ticket"), self.fleet.name, check_exp=True)
        except TicketError as err:
            self._reply_and_close(conn, {"ok": False, "error": f"ticket required: {err}" if hello.get("ticket") is None else str(err)})
            return None
        if why := self._member_refusal(payload):
            self._reply_and_close(conn, {"ok": False, "error": why})
            return None
        ticket_agent = payload["agent"]
        if agent is not None and agent != ticket_agent:
            self._reply_and_close(conn, {"ok": False, "error": "agent mismatch"})
            return None
        return ticket_agent

    def _handle_peek(self, conn: socket.socket, hello: dict) -> None:
        seat_id = hello.get("seat") if isinstance(hello.get("seat"), str) else None
        agent = hello.get("agent") if isinstance(hello.get("agent"), str) else None
        session = hello.get("session") if isinstance(hello.get("session"), str) else None
        ticket_agent = self._named_ticket_agent(conn, hello, agent)
        if ticket_agent is None:
            return
        found = self._lookup_seat_token(seat_id=seat_id, agent=agent, session=session, required_agent=ticket_agent)
        if found is None:
            self._reply_and_close(conn, {"ok": False, "error": "connection not found"})
            return
        sid, found_agent, token = found
        try:
            info = self.fleet.peek(token)
        except Exception as err:
            self._reply_and_close(conn, {"ok": False, "error": str(err)})
            return
        reply = {"ok": True, "seat": sid, "agent": found_agent}
        if isinstance(info, dict):
            reply.update({k: v for k, v in info.items() if k not in ("ok", "token", "cursor")})
        self._reply_and_close(conn, reply)

    def _handle_radar(self, conn: socket.socket, hello: dict) -> None:
        seat_id = hello.get("seat") if isinstance(hello.get("seat"), str) else None
        agent = hello.get("agent") if isinstance(hello.get("agent"), str) else None
        session = hello.get("session") if isinstance(hello.get("session"), str) else None
        raw_path = hello.get("path")
        rel_path = raw_path.strip() if isinstance(raw_path, str) and raw_path.strip() else None
        is_write = hello.get("write") is True

        ticket_agent: str | None = None
        if any((seat_id, agent, session)) or hello.get("ticket") is not None:
            if (ticket_agent := self._named_ticket_agent(conn, hello, agent)) is None:
                return

        found = (
            self._lookup_seat_token(seat_id=seat_id, agent=agent, session=session, required_agent=ticket_agent)
            if ticket_agent
            else None
        )
        sid, found_agent, token = found if found is not None else (None, None, None)
        self._mark_seen(found_agent)

        writers: list[dict] = []
        claims: list[dict] = []
        branches: list[dict] = []  # a write: other seats' branch/ records about this file, for the hook's unmerged line
        defs_after = hello["defs_after"] if type(hello.get("defs_after")) is int else None
        defs_seq, defs = 0, []  # the newest record of a branch that changed a definition, and when asked, each one after a seq: for the uses: line
        updated_writes = False
        peek_info: dict | None = None
        holds: list[dict] | None = []  # None in an isolated fleet: no key, so a hook reads the lease log itself
        holding = 0

        state = getattr(self.fleet, "state", None)
        tasks_store = getattr(state, "tasks", None)
        claims_store = getattr(state, "claims", None)
        resources_store = getattr(state, "resources", None)
        lock = getattr(self.fleet, "_lock", None) or contextlib.nullcontext()
        rules = getattr(self.fleet, "_rules", None)
        isolated = getattr(rules, "want_buckets", None) == ()
        if isolated:
            holds = None

        with lock:
            caller = None
            seat_rec = None
            if token is not None and hasattr(self.fleet, "_resolve_seat"):
                try:
                    seat_rec, caller = self.fleet._resolve_seat(token)
                except Exception:
                    seat_rec, caller = None, None

            if is_write and rel_path and seat_rec is not None and caller is not None and tasks_store is not None:
                tid = seat_rec.get("last_task")
                t = tasks_store.tasks.get(tid) if tid else None
                if (
                    t is not None
                    and t.get("status") == "running"
                    and caller.agent in (t.get("holder"), t.get("agent"))
                    and rel_path not in t.get("writes", ())
                ):
                    try:
                        tasks_store.note(self.fleet, caller, f"hook: {rel_path}", task=tid, writes=[rel_path])
                        updated_writes = True
                    except Exception:
                        pass

            if rel_path and tasks_store is not None and not isolated:
                for tid, writes in tasks_store.active_writes.items():
                    t = tasks_store.tasks.get(tid)
                    if t is None or t.get("status") != "running":
                        continue
                    holder = t.get("holder") or t.get("agent") or ""
                    if (found_agent and holder == found_agent) or not self._fresh(holder):
                        continue
                    if matched := [w for w in writes if overlap_scope(rel_path, w)]:
                        writers.append(
                            {
                                "agent": holder or "unknown",
                                "task": tid,
                                "key": t.get("key") or "",
                                "scopes": matched[:3],
                                "seq": int(t.get("updated_seq") or t.get("seq") or 0),
                            }
                        )

            space = hello["space"] if isinstance(hello.get("space"), str) and hello["space"] else None  # a tz from before 2.6.3 works it out itself
            if resources_store is not None and hello.get("repo") is not None:
                from .leases import _repo_of, space_of

                space = space_of(resources_store, _repo_of(hello))
            if rel_path and not is_write and resources_store is not None and not isolated:
                self_names = {x for x in (found_agent, hello.get("self_agent")) if isinstance(x, str) and x}
                seen_holders = {w["agent"] for w in writers}
                for g in resources_store.active(rel_path, space=space):
                    holder = str(g.get("holder") or "")
                    scope = str(g.get("scope") or "")
                    if not holder or holder in seen_holders or holder in self_names or scope.startswith("read:"):
                        continue
                    seen_holders.add(holder)
                    writers.append(
                        {
                            "agent": holder,
                            "task": str(g.get("id") or ""),
                            "key": str(g.get("note") or ""),
                            "scopes": [scope],
                            "seq": int(g.get("fence") or 0),
                        }
                    )

            if resources_store is not None and not isolated:
                names = {x for x in (found_agent, hello.get("self_agent")) if isinstance(x, str) and x}
                if rel_path and is_write:  # a write learns who holds this file, so a passive hook can warn or deny without taking a lease
                    ms = getattr(state, "members", {})  # across machines a claim is a note, never a stop: an exclusive one too
                    holds = [{"holder": str(g.get("holder") or ""), "scope": str(g.get("scope") or ""), "mode": g.get("mode"), "note": str(g.get("note") or ""),
                              **({"apart": True} if ms.get(g.get("holder")) != ms.get(found_agent) else {})}
                             for g in resources_store.active(rel_path, space=space)
                             if g.get("holder") and g["holder"] not in names and not str(g.get("scope") or "").startswith("read:")][:5]
            if resources_store is not None and found_agent:  # the seat's own count, so an isolated fleet renews its claims too
                holding = sum(1 for g in resources_store.active() if g.get("holder") == found_agent)

            if rel_path and claims_store is not None:
                last_seen_seq = int(seat_rec.get("last_state_out") or 0) if seat_rec is not None else None
                for c in claims_store.claims.values():
                    if not c.get("active"):
                        continue
                    key_name = str(c.get("key") or "")
                    is_fresh_sync = (
                        last_seen_seq is not None
                        and int(c.get("seq") or 0) > last_seen_seq
                        and c.get("agent") != found_agent
                        and (key_name == "head/main" or key_name.startswith("change/"))
                    )
                    if not is_fresh_sync and not c.get("about"):
                        continue
                    if key_name.startswith("branch/"):
                        if (is_write and c.get("agent") not in (found_agent, hello.get("self_agent")) and c.get("board") is None
                                and (caller is None or not hasattr(self.fleet, "_sees") or self.fleet._sees(caller, c["address"]))):
                            row = {"seq": int(c["seq"]), "key": key_name, "agent": c.get("agent") or "", "t": c.get("t"),
                                   "body": c.get("body") if isinstance(c.get("body"), str) and len(c["body"]) <= 16_384 else None}
                            if any(overlap_scope(rel_path, a) for a in c["about"]):
                                branches.append(row)
                            if row["body"] and '"defs":' in row["body"]:
                                defs_seq = max(defs_seq, row["seq"])
                                if defs_after is not None and row["seq"] > defs_after:
                                    defs.append(row)
                        continue
                    prio, kind = c.get("priority"), c.get("kind")
                    if not is_fresh_sync and prio not in ("standing", "high") and kind not in ("decision", "question"):
                        continue
                    if caller is not None and hasattr(self.fleet, "_sees"):
                        if not self.fleet._sees(caller, c["address"]):
                            continue
                    elif c.get("board") is not None:
                        continue
                    if is_fresh_sync or any(overlap_scope(rel_path, a) for a in c["about"]):
                        claims.append(
                            {
                                "seq": int(c["seq"]),
                                "kind": kind,
                                "priority": prio,
                                "key": key_name,
                                "agent": c.get("agent") or "",
                                "head": head_line(c.get("body"), 140),
                            }
                        )
                claims.sort(
                    key=lambda c: (
                        3 if c["priority"] == "standing" else (2 if c["kind"] in ("decision", "question") else 1),
                        c["seq"],
                    ),
                    reverse=True,
                )
                claims = claims[:5]

        if token is not None:
            try:
                raw_peek = self.fleet.peek(token)
            except Exception:
                raw_peek = None
            if isinstance(raw_peek, dict):
                peek_info = {k: v for k, v in raw_peek.items() if k not in ("ok", "token", "cursor")}

        if holding:  # a seat that holds a claim keeps it live with every tool call, as before. A quarter TTL apart, so it rarely writes
            try:
                from .leases import apply as _lease_apply

                _lease_apply(self.fleet, {"op": "renew", "seat": found_agent})
            except Exception:
                pass
        self._reply_and_close(
            conn,
            {
                "ok": True,
                "joined": token is not None,
                "seat": sid,
                "agent": found_agent,
                "updated_writes": updated_writes,
                "writers": writers,
                "claims": claims,
                **({"branches": sorted(branches, key=lambda b: b["seq"])[-5:]} if branches else {}),
                **({"defs_seq": defs_seq} if defs_seq else {}),
                **({"defs": sorted(defs, key=lambda b: b["seq"])[-40:]} if defs else {}),
                "peek": peek_info,
                **({"holds": holds} if holds is not None else {}),
                "holding": holding,
            },
        )

    def _handle_spent(self, conn: socket.socket, hello: dict) -> None:
        seat_id, spent = hello.get("seat"), hello.get("spent")
        if not isinstance(seat_id, str) or not seat_id or not isinstance(spent, dict):
            self._reply_and_close(conn, {"ok": False, "error": "missing connection or spent payload"})
            return
        try:
            payload = verify_ticket(self.key, hello.get("ticket"), self.fleet.name, check_exp=False)
        except TicketError as err:
            self._reply_and_close(conn, {"ok": False, "error": str(err)})
            return
        if why := self._member_refusal(payload):
            self._reply_and_close(conn, {"ok": False, "error": why})
            return
        agent = payload["agent"]
        if self._lookup_seat_token(seat_id=seat_id, required_agent=agent) is None:
            self._reply_and_close(conn, {"ok": False, "error": "connection not active"})
            return
        vals = [_nonneg_int(spent.get(k), 0) for k in ("input", "cache_read", "cache_write", "output", "ctx_window")]
        if any(v is None for v in vals):
            self._reply_and_close(conn, {"ok": False, "error": "invalid token counts"})
            return
        inp, cr, cw, out, ctx = (int(v) for v in vals)  # type: ignore[arg-type]
        tokens = _nonneg_int(spent.get("tokens"), inp + cr + cw + out)
        if tokens is None:
            self._reply_and_close(conn, {"ok": False, "error": "invalid total tokens"})
            return
        try:
            self.fleet.spent(seat_id, tokens, input=inp, cache_read=cr, cache_write=cw, output=out, ctx_window=ctx)
        except Exception as err:
            self._reply_and_close(conn, {"ok": False, "error": str(err)})
            return
        self._reply_and_close(conn, {"ok": True})

    def _persist_cursor(self, seat_id: str, cursor: dict) -> None:
        with self._lock:
            entry = self._kept.get(seat_id)
            if entry is None or entry.get("replaced"):
                return
            entry["cursor"] = dict(cursor)
            _save_seats_atomic(self.seats_path, self._kept)

    def _hand_lock(self, seat_id: str) -> threading.Lock:
        with self._lock:
            return self._handing.setdefault(seat_id, threading.Lock())

    @contextlib.contextmanager
    def _handed(self, seat_id: str) -> Iterator[None]:
        """Wait until the seat's last reply and its read mark are both out. A seat's next command is a new connection, and it
        can come between the two: it then starts from the old mark, and the mail that reply carried is handed over again.
        A reply a slow reader has not taken holds the next command back for two seconds at most."""
        lock = self._hand_lock(seat_id)
        held = lock.acquire(timeout=2.0)
        try:
            yield
        finally:
            if held:
                lock.release()

    def _run_mcp_connection(self, conn: socket.socket, hello: dict, rest: bytes) -> None:
        # What this connection writes names the harness session that opened it. It is not `session`, which picks the seat
        trace = clean_trace(hello.get("trace"))
        seat_id: str | None = None
        agent, kept = "", False
        try:
            auth = self._authenticate_seat(conn, hello)
            if auth is None:
                return
            seat_id, agent, role, token, saved_cursor, kept, reconnected = auth
            self._mark_seen(agent)
            reply = {"ok": True, "seat": seat_id, "agent": agent, "role": role, "version": __version__, "wire": WIRE, **({"reconnected": True} if reconnected else {})}
            try:
                conn.sendall(encode_message(reply))
            except OSError:
                return
            self._serve_mcp_loop(conn, seat_id, agent, token, saved_cursor, kept, rest, trace)
        finally:
            self._mark_seen(agent)
            if seat_id is not None:
                with self._lock:
                    self._side.pop(conn, None)
                    if (cur := self._live.get(seat_id)) is not None and cur.conn is conn:
                        self._live.pop(seat_id, None)
                        if earlier := [s for s in self._side.values() if s.seat_id == seat_id]:  # the seat is still linked through it
                            self._live[seat_id] = self._side.pop(earlier[-1].conn)
            self._close_conn(conn)
            if seat_id is not None and not kept:
                _quiet(self.fleet.gone, seat_id, why="exit")
                if self._on_drop is not None:
                    _fire_hook(self._on_drop, {"seat": seat_id, "agent": agent, "why": "exit"})
            with self._lock:
                self._threads.discard(threading.current_thread())

    def _authenticate_seat(self, conn: socket.socket, hello: dict) -> tuple[str, str, str | None, str, dict | None, bool, bool] | None:
        ticket = hello.get("ticket")
        req_seat = hello.get("seat")
        session = hello.get("session") if isinstance(hello.get("session"), str) and hello.get("session") else None
        transcript = hello.get("transcript") if isinstance(hello.get("transcript"), str) and hello.get("transcript") else None
        code = hello.get("code") if isinstance(hello.get("code"), str) and hello.get("code") else None
        harness = clean_harness(hello.get("harness")) if hello.get("harness") is not None else None
        trace = clean_trace(hello.get("trace"))

        if isinstance(req_seat, str) and req_seat:
            if req_seat not in self._kept:  # refused there, and an unknown name leaves no lock behind
                return self._attach_reconnect(conn, ticket, req_seat, session, transcript)
            with self._handed(req_seat):
                return self._attach_reconnect(conn, ticket, req_seat, session, transcript)
        try:
            payload = verify_ticket(self.key, ticket, self.fleet.name, check_exp=True)
        except TicketError as err:
            self._reply_and_close(conn, {"ok": False, "error": str(err)})
            return None
        if why := self._member_refusal(payload):
            self._reply_and_close(conn, {"ok": False, "error": why})
            return None
        agent, role = payload["agent"], payload["role"]
        if hello.get("keep"):
            return self._attach_keep(conn, agent, role, session, transcript, code=code, ticket=ticket, harness=harness, trace=trace)
        return self._attach_ticket(conn, agent, role, session, harness=harness, trace=trace)

    def _attach_reconnect(
        self, conn: socket.socket, ticket: object, req_seat: str, session: str | None, transcript: str | None
    ) -> tuple[str, str, str | None, str, dict | None, bool, bool] | None:
        try:
            payload = verify_ticket(self.key, ticket, self.fleet.name, check_exp=True)
        except TicketError as err:
            self._reply_and_close(conn, {"ok": False, "end": "denied", "error": str(err)})
            return None
        if why := self._member_refusal(payload):
            self._reply_and_close(conn, {"ok": False, "end": "denied", "error": why})
            return None
        agent = payload["agent"]
        with self._lock:
            state_seats = getattr(getattr(self.fleet, "state", None), "seats", None)
            if _reaped(state_seats, req_seat):
                self._kept.pop(req_seat, None)
                self._reply_and_close(conn, {"ok": False, "end": "gone", "error": "connection gone"})
                return None
            entry = self._kept.get(req_seat)
            if entry is None:
                end = "replaced" if any(not e.get("replaced") and e.get("agent") == agent for e in self._kept.values()) else "gone"
                self._reply_and_close(conn, {"ok": False, "end": end, "error": f"connection {end}"})
                return None
            if entry.get("replaced"):
                self._reply_and_close(conn, {"ok": False, "end": "replaced", "error": "connection replaced"})
                return None
            if entry.get("agent") != agent:
                self._reply_and_close(conn, {"ok": False, "end": "denied", "error": "agent mismatch"})
                return None
            token, role = str(entry["token"]), entry.get("role")
            saved_cursor = dict(entry["cursor"]) if isinstance(entry.get("cursor"), dict) else None
            if (old := self._live.get(req_seat)) is not None:
                # Two tz calls from one seat can run at once (a hook in the background, the agent in front).
                # Closing the earlier one cut its call mid-way, so it stays open and ends by itself.
                self._side[old.conn] = old
            self._live[req_seat] = _LiveSeat(req_seat, agent, role, token, entry.get("session") or session, conn, True)
            self._reattached.add(req_seat)
        if transcript and hasattr(self.fleet, "transcript"):
            _quiet(self.fleet.transcript, req_seat, transcript)
        return req_seat, agent, role, token, saved_cursor, True, True

    def _attach_keep(
        self,
        conn: socket.socket,
        agent: str,
        role: str | None,
        session: str | None,
        transcript: str | None,
        *,
        code: str | None = None,
        ticket: object = None,
        harness: str | None = None,
        trace: str | None = None,
    ) -> tuple[str, str, str | None, str, dict | None, bool, bool] | None:
        replaced: list[tuple[str, str, socket.socket | None]] = []
        with self._lock:
            state_seats = getattr(getattr(self.fleet, "state", None), "seats", None)
            if code:
                for ex_sid, entry in reversed(list(self._kept.items())):
                    if entry.get("replaced") or entry.get("agent") != agent or entry.get("code") != code or ex_sid in self._live:
                        continue
                    if _reaped(state_seats, ex_sid):
                        continue
                    if isinstance(entry.get("token"), str):
                        tok = str(entry["token"])
                        cur = dict(entry["cursor"]) if isinstance(entry.get("cursor"), dict) else None
                        self._live[ex_sid] = _LiveSeat(ex_sid, agent, role, tok, entry.get("session") or session, conn, True)
                        self._reattached.add(ex_sid)
                        return ex_sid, agent, role, tok, cur, True, True
            try:
                with writing(agent, trace):
                    token, seat_id = _join_fleet(self.fleet, agent, role, harness)
            except Exception as err:
                self._reply_and_close(conn, {"ok": False, "error": str(err)})
                return None
            for old_sid, entry in list(self._kept.items()):
                if old_sid == seat_id or entry.get("replaced"):
                    continue
                if entry.get("agent") == agent:
                    entry["replaced"] = True
                    entry.pop("token", None)
                    old_live = self._live.pop(old_sid, None)
                    replaced.append((old_sid, entry["agent"], old_live.conn if old_live else None))
            self._kept[seat_id] = {"agent": agent, "role": role, "token": token, "cursor": None, "session": session, "code": code}
            _save_seats_atomic(self.seats_path, self._kept)
            self._live[seat_id] = _LiveSeat(seat_id, agent, role, token, session, conn, True)
            if isinstance(ticket, str):
                _quiet(consume_join_code, self.fleet_dir, ticket)  # a join code works once

        if transcript and hasattr(self.fleet, "transcript"):
            _quiet(self.fleet.transcript, seat_id, transcript)
        for old_sid, old_agent, old_conn in replaced:
            if old_conn is not None:
                self._close_conn(old_conn)
            _quiet(self.fleet.gone, old_sid, why="replaced")
            if self._on_drop is not None:
                _fire_hook(self._on_drop, {"seat": old_sid, "agent": old_agent, "why": "replaced"})
        if self._on_join is not None:
            _fire_hook(self._on_join, {"seat": seat_id, "agent": agent, "role": role, "keep": True, "session": session})
        return seat_id, agent, role, token, None, True, False

    def _attach_ticket(
        self, conn: socket.socket, agent: str, role: str | None, session: str | None, *, harness: str | None = None, trace: str | None = None
    ) -> tuple[str, str, str | None, str, dict | None, bool, bool] | None:
        try:
            with writing(agent, trace):
                token, seat_id = _join_fleet(self.fleet, agent, role, harness)
        except Exception as err:
            self._reply_and_close(conn, {"ok": False, "error": str(err)})
            return None
        with self._lock:
            self._live[seat_id] = _LiveSeat(seat_id, agent, role, token, session, conn, False)
        if self._on_join is not None:
            _fire_hook(self._on_join, {"seat": seat_id, "agent": agent, "role": role, "keep": False})
        return seat_id, agent, role, token, None, False, False

    def _serve_mcp_loop(
        self, conn: socket.socket, seat_id: str, agent: str, token: str, saved_cursor: dict | None, kept: bool, rest: bytes, trace: str | None = None
    ) -> None:
        write_lock = threading.Lock()
        dead = threading.Event()

        def write_reply(msg: dict) -> None:
            if dead.is_set():
                raise OSError(errno.EPIPE, "connection closed")
            raw = encode_message(msg)
            with write_lock:
                if dead.is_set():
                    raise OSError(errno.EPIPE, "connection closed")
                conn.sendall(raw)

        on_cursor = (lambda cur: self._persist_cursor(seat_id, cur)) if kept else None
        session = McpSession(self.fleet, self.fleet_dir, agent, token, cursor=saved_cursor, on_cursor=on_cursor, handing=self._hand_lock(seat_id) if kept else None)
        tool_q: queue.Queue[dict | None] = queue.Queue()

        def worker() -> None:
            while (item := tool_q.get()) is not None:
                try:
                    with writing(agent, trace):
                        session.execute_tool_call(item, write_reply)
                except OSError:
                    dead.set()
                    return

        wt = threading.Thread(target=worker, name=f"tz-face-work-{seat_id}", daemon=True)
        wt.start()
        buf = bytearray(rest)
        try:
            while not dead.is_set():
                while (nl := buf.find(b"\n")) != -1:
                    line = bytes(buf[:nl]).strip()
                    del buf[: nl + 1]
                    if not line:
                        continue
                    try:
                        msg = json.loads(line.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError, RecursionError):
                        write_reply(jsonrpc_error(None, -32700, "parse error"))
                        continue
                    if not isinstance(msg, dict):
                        write_reply(jsonrpc_error(None, -32600, "invalid request"))
                        continue
                    if msg.get("method") == "tools/call":
                        if "id" in msg:
                            session.mark_active(msg["id"])
                        tool_q.put(msg)
                    elif (resp := session.handle_control(msg)) is not None:
                        write_reply(resp)
                if len(buf) > MAX_LINE_BYTES or not (chunk := conn.recv(65_536)):
                    break
                buf.extend(chunk)
        except OSError:
            pass
        finally:
            dead.set()
            tool_q.put(None)
            wt.join(timeout=5.0)


@contextlib.contextmanager
def serve(
    fleet: object,
    home: str | os.PathLike[str] | None = None,
    path: str | os.PathLike[str] | None = None,
    on_join: Callable[[dict], None] | None = None,
    on_drop: Callable[[dict], None] | None = None,
) -> Iterator[Server]:
    """Context manager serving MCP, fast peek, and usage reporting on `<fleet_dir>/face/sock`."""
    server = Server(fleet, home=home, path=path, on_join=on_join, on_drop=on_drop)
    server.start()
    try:
        yield server
    finally:
        server.close()


# Old names, kept so code written for 2.0 still imports.
FaceServer = Server

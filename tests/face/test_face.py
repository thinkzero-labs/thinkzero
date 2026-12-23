"""Standalone unit, security, resilience, and performance tests for the daemon, hooks and MCP session."""

from __future__ import annotations

import ast
import io
import json
import os
import queue
import shutil
import socket
import stat
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import dataclass
from unittest import mock

from tz.daemon.auth import ensure_key, issue_ticket, make_invite, read_join_code, TicketError, valid_code, verify_ticket, MAX_CLI_TTL, MAX_MCP_TTL
from tz.daemon.server import serve
from tz.hooks.urgent import format_alert, query_peek, run_peek
from tz.mcp.session import PROTOCOL_VERSION, SERVER_INFO
from tz.mcp.stdio import run_join_relay, run_ticket_relay, TranscriptTailer
from tz.daemon.auth import read_secret_file


@dataclass(frozen=True)
class FakeSeat:
    id: str
    token: str
    agent: str
    role: str | None = None


class FakeState:
    def __init__(
        self,
        rights: dict[str, frozenset[str]] | None = None,
        boards: dict[str, object] | None = None,
    ) -> None:
        self._rights = dict(rights or {})
        self._boards = dict(boards or {})
        self._joined: list[str] = []

    def rights(self, agent: str) -> frozenset[str]:
        return self._rights.get(agent, frozenset())

    def agents(self) -> list[str]:
        return list(self._joined)

    def boards(self) -> dict[str, object]:
        return dict(self._boards)


class FakeFleet:
    """Thread-safe test double implementing the exact v2 `Fleet` door contract."""

    def __init__(
        self,
        name: str,
        home: str,
        *,
        rights: dict[str, frozenset[str]] | None = None,
        boards: dict[str, object] | None = None,
    ) -> None:
        self.name = name
        self.home_dir = os.path.join(home, name)
        os.makedirs(self.home_dir, exist_ok=True)
        self.state = FakeState(rights=rights, boards=boards)

        self._lock = threading.Lock()
        self._next_seat = 0
        self._seats_by_token: dict[str, FakeSeat] = {}
        self.join_calls: list[tuple[str, str | None, str]] = []
        self.gone_calls: list[tuple[str, str]] = []
        self.spent_calls: list[dict] = []
        self.transcript_calls: list[tuple[str, str]] = []
        self.call_history: list[tuple[str, str, dict]] = []
        self.peek_by_agent: dict[str, dict] = {}
        self._seq = 0

        # Optional blocking hook for cancellation testing: tool -> (entered_ev, release_ev, next_cursor)
        self.block_hooks: dict[str, tuple[threading.Event, threading.Event, dict]] = {}

    def join(self, name: str, role: str | None = None) -> FakeSeat:
        with self._lock:
            self._next_seat += 1
            sid = f"s{self._next_seat}"
            tok = f"tok-{sid}-{name}"
            seat = FakeSeat(id=sid, token=tok, agent=name, role=role)
            self._seats_by_token[tok] = seat
            if name not in self.state._joined:
                self.state._joined.append(name)
            self.join_calls.append((name, role, sid))
            return seat

    def tools(self, token: str) -> list[dict]:
        assert token in self._seats_by_token
        return [
            {
                "name": "tasks",
                "description": "List tasks.",
                "schema": {"type": "object", "properties": {"all": {"type": "boolean"}}},
            },
            {
                "name": "wait",
                "description": "Wait on items.",
                "schema": {"type": "object", "properties": {"items": {"type": "array"}}},
            },
        ]

    def call(self, token: str, tool: str, args: dict) -> dict:
        with self._lock:
            seat = self._seats_by_token[token]
            self.call_history.append((seat.agent, tool, dict(args)))
            hook = self.block_hooks.get(tool)

        if hook is not None:
            entered, release, forced_cursor = hook
            entered.set()
            release.wait(timeout=5.0)
            return {
                "ok": {"waited": True},
                "news": [],
                "inbox_unread": 0,
                "inbox_preview": [],
                "cursor": dict(forced_cursor),
            }

        with self._lock:
            self._seq += 1
            cur_in = args.get("cursor")
            next_cur = {"state": self._seq, "inbox": 0 if cur_in is None else cur_in.get("inbox", 0)}
            res: dict[str, object] = {
                "ok": {"tool": tool, "agent": seat.agent, "received_cursor": cur_in, "token": "SECRET-LEAK-TEST"},
                "token": "TOP-LEVEL-SECRET-LEAK",
                "news": [],
                "inbox_unread": 0,
                "inbox_preview": [],
                "cursor": next_cur,
            }
            if cur_in is None:
                res["brief"] = {"fleet": self.name, "agent": seat.agent}
            return res

    def peek(self, token: str) -> dict:
        seat = self._seats_by_token[token]
        custom = self.peek_by_agent.get(seat.agent)
        if custom is not None:
            return dict(custom)
        return {
            "urgent": False,
            "inbox_unread": 0,
            "owes": 0,
            "collisions": [],
            "cancelled": False,
            "preview": [],
        }

    def gone(self, seat_id: str, why: str = "exit") -> None:
        with self._lock:
            self.gone_calls.append((seat_id, why))

    def spent(
        self,
        seat_id: str,
        tokens: int,
        input: int = 0,
        cache_read: int = 0,
        cache_write: int = 0,
        output: int = 0,
        ctx_window: int = 0,
    ) -> None:
        with self._lock:
            self.spent_calls.append(
                {
                    "seat_id": seat_id,
                    "tokens": tokens,
                    "input": input,
                    "cache_read": cache_read,
                    "cache_write": cache_write,
                    "output": output,
                    "ctx_window": ctx_window,
                }
            )

    def transcript(self, seat_id: str, where: str) -> None:
        with self._lock:
            self.transcript_calls.append((seat_id, where))


class PipeStream:
    """Line-oriented in-memory binary pipe for driving stdio relays without subprocess overhead."""

    def __init__(self) -> None:
        self._r, self._w = os.pipe()
        self.reader = os.fdopen(self._r, "rb", buffering=0)
        self.writer = os.fdopen(self._w, "wb", buffering=0)

    def close_writer(self) -> None:
        try:
            self.writer.close()
        except OSError:
            pass

    def close(self) -> None:
        for f in (self.writer, self.reader):
            try:
                f.close()
            except OSError:
                pass


class RelayHarness:
    """Drives `run_join_relay` or `run_ticket_relay` in a background thread over OS pipes."""

    def __init__(self, target, *args, **kwargs) -> None:
        self.in_pipe = PipeStream()
        self.out_pipe = PipeStream()
        self.exit_code: int | None = None
        self.exc: BaseException | None = None
        self._lines: queue.Queue[dict | None] = queue.Queue()

        def run_relay() -> None:
            try:
                self.exit_code = target(*args, stdin=self.in_pipe.reader, stdout=self.out_pipe.writer, **kwargs)
            except BaseException as err:
                self.exc = err
            finally:
                self.out_pipe.close_writer()

        def read_out() -> None:
            try:
                while True:
                    line = self.out_pipe.reader.readline()
                    if not line:
                        break
                    self._lines.put(json.loads(line.decode("utf-8")))
            except OSError:
                pass
            finally:
                self._lines.put(None)

        self.thread = threading.Thread(target=run_relay, daemon=True)
        self._out_thread = threading.Thread(target=read_out, daemon=True)
        self.thread.start()
        self._out_thread.start()

    def send(self, msg: dict) -> None:
        raw = (json.dumps(msg, separators=(",", ":")) + "\n").encode("utf-8")
        self.in_pipe.writer.write(raw)
        self.in_pipe.writer.flush()

    def recv(self, timeout: float = 5.0) -> dict:
        item = self._lines.get(timeout=timeout)
        if item is None:
            raise EOFError("relay stdout closed")
        return item

    def rpc(self, req_id: int, method: str, params: dict | None = None, timeout: float = 5.0) -> dict:
        msg: dict[str, object] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        self.send(msg)
        return self.recv(timeout=timeout)

    def tool(self, req_id: int, name: str, arguments: dict | None = None, timeout: float = 5.0) -> tuple[dict, bool]:
        resp = self.rpc(req_id, "tools/call", {"name": name, "arguments": arguments or {}}, timeout=timeout)
        assert "result" in resp, f"expected MCP result, got {resp}"
        res = resp["result"]
        body = json.loads(res["content"][0]["text"])
        return body, bool(res.get("isError"))

    def close(self, timeout: float = 5.0) -> int | None:
        self.in_pipe.close_writer()
        self.thread.join(timeout=timeout)
        self._out_thread.join(timeout=timeout)
        self.in_pipe.close()
        self.out_pipe.close()
        if self.exc is not None:
            raise self.exc
        return self.exit_code


class FaceTestBase(unittest.TestCase):
    def setUp(self) -> None:
        base = tempfile.gettempdir()
        self.tmp = tempfile.mkdtemp(prefix="tzf-", dir=base)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestSeatFileSweep(FaceTestBase):
    def test_sweep_removes_expired_and_dead_relay_seat_files_only(self) -> None:
        from tz.cli.client import _save_cli_seat, sweep_seat_files

        key, uid, now = ensure_key(os.path.join(self.tmp, "f")), os.getuid(), time.time()
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        rows = {
            "cli-live": {"ticket": issue_ticket(key, "f", "a", ttl=600)},
            "cli-expired": {"ticket": issue_ticket(key, "f", "a", ttl=60, now=now - 120)},
            "mcp-alive": {"ticket": issue_ticket(key, "f", "b", ttl=600), "pid": os.getpid()},
            "mcp-gone": {"ticket": issue_ticket(key, "f", "b", ttl=600), "pid": dead.pid},
        }
        for name, data in rows.items():
            kind, tag = name.split("-")
            _save_cli_seat(os.path.join(self.tmp, f"tz-{kind}-{uid}-f-{tag}.json"), {"fleet": "f", **data})  # each new file sweeps
        with mock.patch.dict(os.environ, {"TMPDIR": self.tmp}):
            sweep_seat_files()
        self.assertEqual(sorted(n for n in os.listdir(self.tmp) if n.startswith("tz-")), [f"tz-cli-{uid}-f-live.json", f"tz-mcp-{uid}-f-alive.json"])


class TestTicketsAndSecurity(FaceTestBase):
    def test_key_permissions_and_ticket_verification(self) -> None:
        fdir = os.path.join(self.tmp, "demo")
        key1 = ensure_key(fdir)
        self.assertEqual(len(key1), 32)
        self.assertEqual(stat.S_IMODE(os.lstat(os.path.join(fdir, "face")).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.lstat(os.path.join(fdir, "face", "key")).st_mode), 0o600)
        self.assertEqual(ensure_key(fdir), key1)

        now = 1_700_000_000.0
        tok = issue_ticket(key1, "demo", "alice", role="builder", ttl=60, now=now)
        payload = verify_ticket(key1, tok, "demo", now=now + 10)
        self.assertEqual(
            payload,
            {"v": 2, "fleet": "demo", "agent": "alice", "role": "builder", "exp": int(now + 60)},
        )

        # Tampered MAC
        body_b64, mac_b64 = tok.split(".")
        bad_mac = ("A" if mac_b64[0] != "A" else "B") + mac_b64[1:]
        with self.assertRaises(TicketError):
            verify_ticket(key1, f"{body_b64}.{bad_mac}", "demo", now=now + 10)

        # Tampered payload
        bad_body = ("A" if body_b64[0] != "A" else "B") + body_b64[1:]
        with self.assertRaises(TicketError):
            verify_ticket(key1, f"{bad_body}.{mac_b64}", "demo", now=now + 10)

        # Wrong fleet name
        with self.assertRaises(TicketError):
            verify_ticket(key1, tok, "other", now=now + 10)

        # Wrong key
        with self.assertRaises(TicketError):
            verify_ticket(os.urandom(32), tok, "demo", now=now + 10)

        # Expired ticket refused when check_exp=True, allowed when check_exp=False
        with self.assertRaises(TicketError):
            verify_ticket(key1, tok, "demo", now=now + 61, check_exp=True)
        expired_ok = verify_ticket(key1, tok, "demo", now=now + 999999, check_exp=False)
        self.assertEqual(expired_ok["agent"], "alice")

    def test_invite_code_format_permissions_and_ttl_caps(self) -> None:
        fdir = os.path.join(self.tmp, "demo")
        now = 1_700_000_000.0
        info = make_invite(fdir, "demo", "bob", role="worker", ttl=1000 * 86400, now=now)
        self.assertTrue(valid_code(info["code"]))
        self.assertEqual(info["agent"], "bob")
        self.assertEqual(info["role"], "worker")
        self.assertTrue(info["until"].endswith("Z"))

        code_path = os.path.join(fdir, "face", "joins", info["code"])
        self.assertEqual(stat.S_IMODE(os.lstat(code_path).st_mode), 0o600)

        # Verify TTL was capped at 365 days on CLI default
        key = ensure_key(fdir)
        ticket = read_join_code(fdir, info["code"])
        payload = verify_ticket(key, ticket, "demo", now=now)
        self.assertEqual(payload["exp"], int(now + MAX_CLI_TTL))

        # Verify MCP cap works too
        info_mcp = make_invite(fdir, "demo", "carol", ttl=1000 * 86400, max_ttl=MAX_MCP_TTL, now=now)
        p2 = verify_ticket(key, read_join_code(fdir, info_mcp["code"]), "demo", now=now)
        self.assertEqual(p2["exp"], int(now + MAX_MCP_TTL))

    def test_reject_symlink_and_fifo_join_codes_and_ticket_files(self) -> None:
        fdir = os.path.join(self.tmp, "sec")
        info = make_invite(fdir, "sec", "alice")
        joins_dir = os.path.join(fdir, "face", "joins")
        real_file = os.path.join(joins_dir, info["code"])

        # Symlink join code rejected (O_NOFOLLOW)
        sym_code = "aaaa-bbbb-cccc"
        os.symlink(real_file, os.path.join(joins_dir, sym_code))
        with self.assertRaises(TicketError):
            read_join_code(fdir, sym_code)

        # FIFO join code rejected without blocking (O_NONBLOCK + S_ISREG)
        fifo_code = "dddd-eeee-ffff"
        fifo_path = os.path.join(joins_dir, fifo_code)
        os.mkfifo(fifo_path, 0o600)
        t0 = time.monotonic()
        with self.assertRaises(TicketError):
            read_join_code(fdir, fifo_code)
        self.assertLess(time.monotonic() - t0, 0.5)

        # FIFO ticket file rejected without blocking
        fifo_ticket = os.path.join(self.tmp, "ticket.fifo")
        os.mkfifo(fifo_ticket, 0o600)
        t0 = time.monotonic()
        with self.assertRaises(TicketError):
            read_secret_file(fifo_ticket)
        self.assertLess(time.monotonic() - t0, 0.5)

        # Path traversal code rejected
        with self.assertRaises(TicketError):
            read_join_code(fdir, "../key")


class TestMcpAndRelay(FaceTestBase):
    def test_pre_join_local_mcp_join_cursor_and_strip_private_fields(self) -> None:
        fleet = FakeFleet("demo", self.tmp)
        inv = make_invite(fleet.home_dir, "demo", "alice", role="builder")

        # Start relay BEFORE stand is up -> local MCP works with zero socket! The full profile lists join.
        h = RelayHarness(run_join_relay, "demo", home=self.tmp, profile="full")
        try:
            init = h.rpc(1, "initialize", {"protocolVersion": PROTOCOL_VERSION})
            self.assertEqual(init["result"]["protocolVersion"], PROTOCOL_VERSION)
            self.assertEqual(init["result"]["serverInfo"], SERVER_INFO)

            pong = h.rpc(2, "ping")
            self.assertEqual(pong["result"], {})

            tools_before = h.rpc(3, "tools/list")["result"]["tools"]
            before_names = [t["name"] for t in tools_before]
            self.assertEqual(before_names[0], "join")
            self.assertIn("tasks", before_names)
            self.assertIn("find", before_names)

            # Unknown tool before joining is a JSON-RPC error, not a refusal
            unknown = h.rpc(4, "tools/call", {"name": "no_such_tool", "arguments": {}})
            self.assertEqual(unknown["error"]["code"], -32602)
            self.assertIn("unknown tool", unknown["error"]["message"])

            # Joining while stand is down refuses cleanly without crashing relay
            down_res, down_err = h.tool(5, "join", {"code": inv["code"]})
            self.assertTrue(down_err)
            self.assertIn("not reachable", down_res["refused"])

            # Now start stand and join!
            joined_events: list[dict] = []
            with serve(fleet, home=self.tmp, on_join=joined_events.append) as srv:
                j_res, j_err = h.tool(6, "join", {"code": inv["code"]})
                self.assertFalse(j_err)
                self.assertEqual(j_res["ok"]["agent"], "alice")
                self.assertEqual(j_res["ok"]["seat"], "s1")
                self.assertEqual(len(joined_events), 1)
                self.assertEqual(stat.S_IMODE(os.lstat(srv.seats_path).st_mode), 0o600)

                # tools/list now returns real fleet tools (and NOT invite since alice lacks steer)
                tools_after = h.rpc(7, "tools/list")["result"]["tools"]
                names = [t["name"] for t in tools_after]
                self.assertEqual(names, ["tasks", "wait"])

                # First tool call omits cursor -> returns brief, strips cursor & token
                c1, err1 = h.tool(8, "tasks", {"all": True})
                self.assertFalse(err1)
                self.assertIn("brief", c1)
                self.assertNotIn("cursor", c1)
                self.assertNotIn("token", c1)
                self.assertNotIn("token", c1["ok"])
                self.assertIsNone(c1["ok"]["received_cursor"])

                # Second tool call receives cursor={"state": 1, "inbox": 0}
                c2, err2 = h.tool(9, "tasks", {})
                self.assertFalse(err2)
                self.assertNotIn("brief", c2)
                self.assertEqual(c2["ok"]["received_cursor"], {"state": 1, "inbox": 0})

                # Model-supplied cursor is rejected and does NOT advance cursor
                bad_c, bad_err = h.tool(10, "tasks", {"cursor": {"state": 999, "inbox": 999}})
                self.assertTrue(bad_err)
                self.assertIn("refused", bad_c)
                c3, _ = h.tool(11, "tasks", {})
                self.assertEqual(c3["ok"]["received_cursor"], {"state": 2, "inbox": 0})
        finally:
            rc = h.close()
        self.assertEqual(rc, 0)

    def test_cancelled_request_does_not_advance_cursor(self) -> None:
        fleet = FakeFleet("demo", self.tmp)
        inv = make_invite(fleet.home_dir, "demo", "alice")
        entered = threading.Event()
        release = threading.Event()
        fleet.block_hooks["wait"] = (entered, release, {"state": 99, "inbox": 99})

        with serve(fleet, home=self.tmp):
            h = RelayHarness(run_join_relay, "demo", home=self.tmp)
            try:
                _, err = h.tool(1, "join", {"code": inv["code"]})
                self.assertFalse(err)

                # Prime cursor to state=1
                c1, _ = h.tool(2, "tasks", {})
                self.assertEqual(c1["ok"]["received_cursor"], None)

                # Send blocking tools/call id=10
                h.send({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "wait", "arguments": {}}})
                self.assertTrue(entered.wait(timeout=3.0))

                # Cancel id=10 and synchronize with server using ping id=11
                h.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 10}})
                pong = h.rpc(11, "ping")
                self.assertEqual(pong["id"], 11)

                # Unblock fleet.call -> reply for 10 MUST be suppressed & cursor MUST stay at state=1!
                release.set()

                c2, err2 = h.tool(12, "tasks", {})
                self.assertFalse(err2)
                self.assertEqual(c2["ok"]["received_cursor"], {"state": 1, "inbox": 0})
            finally:
                rc = h.close()
            self.assertEqual(rc, 0)

    def test_ticket_relay_and_ephemeral_gone(self) -> None:
        fleet = FakeFleet("demo", self.tmp)
        key = ensure_key(fleet.home_dir)
        tok = issue_ticket(key, "demo", "ephem")
        tfile = os.path.join(self.tmp, "ephem.ticket")
        with open(tfile, "w", encoding="utf-8") as f:
            f.write(tok + "\n")

        dropped = threading.Event()
        with serve(fleet, home=self.tmp, on_drop=lambda _info: dropped.set()) as srv:
            h = RelayHarness(run_ticket_relay, srv.socket_path, tfile)
            try:
                init = h.rpc(1, "initialize")
                self.assertEqual(init["result"]["protocolVersion"], PROTOCOL_VERSION)
                c1, err1 = h.tool(2, "tasks", {})
                self.assertFalse(err1)
                self.assertEqual(c1["ok"]["agent"], "ephem")
            finally:
                rc = h.close()
            self.assertEqual(rc, 0)
            self.assertTrue(dropped.wait(timeout=3.0))
            self.assertEqual(fleet.gone_calls, [("s1", "exit")])

            # FIFO ticket file returns exit code 1 immediately
            fifo = os.path.join(self.tmp, "bad.fifo")
            os.mkfifo(fifo, 0o600)
            self.assertEqual(run_ticket_relay(srv.socket_path, fifo), 1)

    def test_smart_home_resolution_from_scratch_home(self) -> None:
        real_home = os.path.join(self.tmp, "real")
        scratch_home = os.path.join(self.tmp, "scratch")
        os.makedirs(scratch_home, exist_ok=True)
        fleet = FakeFleet("demo", real_home)
        inv = make_invite(fleet.home_dir, "demo", "codex1")

        with serve(fleet, home=real_home):
            env = {"HOME": scratch_home, "TZ_FLEET_HOME": real_home}
            with mock.patch.dict(os.environ, env, clear=False):
                os.environ.pop("XDG_STATE_HOME", None)
                h = RelayHarness(run_join_relay, "demo")
                try:
                    j_res, j_err = h.tool(1, "join", {"code": inv["code"]})
                    self.assertFalse(j_err)
                    self.assertEqual(j_res["ok"]["agent"], "codex1")
                finally:
                    self.assertEqual(h.close(), 0)

            # Also verify XDG_STATE_HOME resolution when TZ_FLEET_HOME is unset
            xdg_state = os.path.join(self.tmp, "xdg")
            fleet2 = FakeFleet("demo2", os.path.join(xdg_state, "tz"))
            inv2 = make_invite(fleet2.home_dir, "demo2", "pi1")
            with serve(fleet2, home=os.path.join(xdg_state, "tz")):
                with mock.patch.dict(os.environ, {"HOME": scratch_home, "XDG_STATE_HOME": xdg_state}, clear=False):
                    os.environ.pop("TZ_FLEET_HOME", None)
                    h2 = RelayHarness(run_join_relay, "demo2")
                    try:
                        j2, e2 = h2.tool(1, "join", {"code": inv2["code"]})
                        self.assertFalse(e2)
                        self.assertEqual(j2["ok"]["agent"], "pi1")
                    finally:
                        self.assertEqual(h2.close(), 0)


class TestReconnectAndReplacement(FaceTestBase):
    def test_stand_restart_reconnect_preserves_seat_and_cursor_and_replacement_exits_2(self) -> None:
        fleet = FakeFleet("demo", self.tmp)
        inv1 = make_invite(fleet.home_dir, "demo", "alice")

        # Phase 1: Start Stand 1, join Relay A, advance cursor to state=1
        srv1 = serve(fleet, home=self.tmp)
        srv1.__enter__()
        h_a = RelayHarness(run_join_relay, "demo", home=self.tmp)
        try:
            j_res, j_err = h_a.tool(1, "join", {"code": inv1["code"]})
            self.assertFalse(j_err)
            self.assertEqual(j_res["ok"]["seat"], "s1")

            c1, err1 = h_a.tool(2, "tasks", {})
            self.assertFalse(err1)
            self.assertIsNone(c1["ok"]["received_cursor"])
            self.assertEqual(len(fleet.join_calls), 1)

            # Phase 2: Stop Stand 1 completely (simulate stand restart)
            srv1.__exit__(None, None, None)

            # Phase 3: Start Stand 2 on the same fleet & home
            with serve(fleet, home=self.tmp) as srv2:
                # Relay A auto-reconnects and sends tool call with preserved cursor={"state": 1, "inbox": 0}!
                c2, err2 = h_a.tool(3, "tasks", {}, timeout=5.0)
                self.assertFalse(err2)
                self.assertEqual(c2["ok"]["received_cursor"], {"state": 1, "inbox": 0})
                # No duplicate seat.join!
                self.assertEqual(len(fleet.join_calls), 1)

                # Phase 4: Verify direct reconnect refuses an EXPIRED ticket even if HMAC+fleet+seat match
                key = ensure_key(fleet.home_dir)
                expired_ticket = issue_ticket(key, "demo", "alice", ttl=1, now=time.time() - 3600)
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.settimeout(2.0)
                try:
                    s.connect(srv2.socket_path)
                    s.sendall(
                        (json.dumps({"tz": 2, "ticket": expired_ticket, "seat": "s1"}) + "\n").encode("utf-8")
                    )
                    reply = json.loads(s.recv(4096).decode("utf-8").splitlines()[0])
                    self.assertFalse(reply["ok"])
                    self.assertEqual(reply["end"], "denied")
                    self.assertIn("expired", reply["error"])
                finally:
                    s.close()

                # Wait briefly so Relay A reattaches s1 cleanly before replacement
                c3, _ = h_a.tool(4, "tasks", {}, timeout=5.0)
                self.assertEqual(c3["ok"]["received_cursor"], {"state": 2, "inbox": 0})

                # Phase 5: Newer join for "alice" replaces s1 -> Relay A MUST exit with code 2!
                inv2 = make_invite(fleet.home_dir, "demo", "alice")
                h_b = RelayHarness(run_join_relay, "demo", home=self.tmp)
                try:
                    jb, eb = h_b.tool(1, "join", {"code": inv2["code"]})
                    self.assertFalse(eb)
                    self.assertEqual(jb["ok"]["seat"], "s2")

                    # Relay A should detect replacement and exit 2 automatically without stdin EOF!
                    h_a.thread.join(timeout=5.0)
                    self.assertFalse(h_a.thread.is_alive(), "replaced relay should exit promptly")
                    self.assertEqual(h_a.exit_code, 2)
                    self.assertIn(("s1", "replaced"), fleet.gone_calls)
                finally:
                    self.assertEqual(h_b.close(), 0)
        finally:
            h_a.close()

    def test_disconnect_mid_call_does_not_advance_cursor_and_cross_agent_denied(self) -> None:
        fleet = FakeFleet("demo", self.tmp)
        inv_a = make_invite(fleet.home_dir, "demo", "alice")
        inv_b = make_invite(fleet.home_dir, "demo", "bob")
        entered = threading.Event()
        release = threading.Event()
        fleet.block_hooks["wait"] = (entered, release, {"state": 77, "inbox": 77})

        with serve(fleet, home=self.tmp) as srv:
            ticket_a = read_join_code(fleet.home_dir, inv_a["code"])
            ticket_b = read_join_code(fleet.home_dir, inv_b["code"])

            # Connect Alice directly in keep mode, prime cursor to state=1, then drop mid-call
            s1 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s1.settimeout(3.0)
            s1.connect(srv.socket_path)
            s1.sendall((json.dumps({"tz": 2, "ticket": ticket_a, "keep": True}) + "\n").encode("utf-8"))
            h1 = json.loads(s1.recv(4096).decode("utf-8").splitlines()[0])
            self.assertTrue(h1["ok"])
            seat_a = h1["seat"]

            s1.sendall(
                (json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "tasks", "arguments": {}}}) + "\n").encode("utf-8")
            )
            _ = s1.recv(4096)  # cursor is now state=1

            # Trigger blocking wait call and drop connection BEFORE reply can be written
            s1.sendall(
                (json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "wait", "arguments": {}}}) + "\n").encode("utf-8")
            )
            self.assertTrue(entered.wait(timeout=3.0))
            s1.close()
            time.sleep(0.05)
            release.set()
            time.sleep(0.05)

            # Cross-agent reconnect (Bob's ticket claiming Alice's seat) MUST be denied
            sb = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sb.settimeout(2.0)
            try:
                sb.connect(srv.socket_path)
                sb.sendall((json.dumps({"tz": 2, "ticket": ticket_b, "seat": seat_a}) + "\n").encode("utf-8"))
                rb = json.loads(sb.recv(4096).decode("utf-8").splitlines()[0])
                self.assertFalse(rb["ok"])
                self.assertEqual(rb["end"], "denied")
            finally:
                sb.close()

            # Cross-agent peek with Bob's ticket targeting Alice's seat MUST be denied
            peek_bad = query_peek(srv.socket_path, seat=seat_a, ticket=ticket_b)
            self.assertIsNotNone(peek_bad)
            assert peek_bad is not None
            self.assertFalse(peek_bad["ok"])

            # Alice reconnects: cursor MUST still be state=1 (NOT 77!)
            s2 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s2.settimeout(3.0)
            try:
                s2.connect(srv.socket_path)
                s2.sendall((json.dumps({"tz": 2, "ticket": ticket_a, "seat": seat_a}) + "\n").encode("utf-8"))
                h2 = json.loads(s2.recv(4096).decode("utf-8").splitlines()[0])
                self.assertTrue(h2["ok"])
                s2.sendall(
                    (json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "tasks", "arguments": {}}}) + "\n").encode("utf-8")
                )
                r3 = json.loads(s2.recv(4096).decode("utf-8").splitlines()[0])
                body = json.loads(r3["result"]["content"][0]["text"])
                self.assertEqual(body["ok"]["received_cursor"], {"state": 1, "inbox": 0})
            finally:
                s2.close()

    def test_relay_exits_cleanly_on_stdin_eof_while_stand_down(self) -> None:
        fleet = FakeFleet("demo", self.tmp)
        inv = make_invite(fleet.home_dir, "demo", "alice")
        srv = serve(fleet, home=self.tmp)
        srv.__enter__()
        h = RelayHarness(run_join_relay, "demo", home=self.tmp)
        try:
            _, err = h.tool(1, "join", {"code": inv["code"]})
            self.assertFalse(err)
            srv.__exit__(None, None, None)
            time.sleep(0.05)
            rc = h.close(timeout=3.0)
            self.assertEqual(rc, 0)
        finally:
            try:
                srv.__exit__(None, None, None)
            except Exception:
                pass

    def test_relay_answers_a_line_of_deep_brackets_and_lives(self) -> None:
        """A line of 100,000 '[' raised RecursionError in the relay and ended it, before and after join."""
        fleet = FakeFleet("demo", self.tmp)
        inv = make_invite(fleet.home_dir, "demo", "alice")
        deep = b"[" * 100_000 + b"\n"
        with serve(fleet, home=self.tmp):
            h = RelayHarness(run_join_relay, "demo", home=self.tmp)
            try:
                h.in_pipe.writer.write(deep); h.in_pipe.writer.flush()
                self.assertEqual(h.recv()["error"]["code"], -32700)
                _, err = h.tool(1, "join", {"code": inv["code"]})
                self.assertFalse(err)
                h.in_pipe.writer.write(deep); h.in_pipe.writer.flush()
                self.assertEqual(h.recv()["error"]["code"], -32700)
                self.assertEqual(h.rpc(2, "ping")["id"], 2)
            finally:
                self.assertEqual(h.close(), 0)
                self.assertIsNone(h.exc)

    def test_join_token_fallback_contract(self) -> None:
        class LegacyJoinFleet(FakeFleet):
            def __getattribute__(self, name: str):
                if name == "join":
                    raise AttributeError("no join")
                return super().__getattribute__(name)

            def _join_token(self, name: str, role: str | None = None) -> tuple[str, str]:
                seat = FakeFleet.join(self, name, role)
                return seat.token, seat.id

        fleet = LegacyJoinFleet("legacy", self.tmp)
        inv = make_invite(fleet.home_dir, "legacy", "worker")
        with serve(fleet, home=self.tmp):
            h = RelayHarness(run_join_relay, "legacy", home=self.tmp)
            try:
                res, err = h.tool(1, "join", {"code": inv["code"]})
                self.assertFalse(err)
                self.assertEqual(res["ok"]["agent"], "worker")
            finally:
                self.assertEqual(h.close(), 0)


class TestAdminInviteSecurity(FaceTestBase):
    def test_admin_invite_walls_and_new_agent_flow(self) -> None:
        fleet = FakeFleet(
            "demo",
            self.tmp,
            rights={
                "admin": frozenset({"view", "steer"}),
                "viewer": frozenset({"view"}),
            },
            boards={
                "ops": {"read": ["admin", "auditor"], "write": ["admin"]},
                "secret": frozenset({"keeper"}),
            },
        )
        # Pre-join an existing worker
        fleet.join("already-here")

        cap_inv = make_invite(fleet.home_dir, "demo", "admin")
        wrk_inv = make_invite(fleet.home_dir, "demo", "plain-worker")

        with serve(fleet, home=self.tmp):
            # Non-admin does NOT see invite and cannot call it
            hw = RelayHarness(run_join_relay, "demo", home=self.tmp)
            try:
                _, e = hw.tool(1, "join", {"code": wrk_inv["code"]})
                self.assertFalse(e)
                w_tools = [t["name"] for t in hw.rpc(2, "tools/list")["result"]["tools"]]
                self.assertNotIn("invite", w_tools)
                res, is_err = hw.tool(3, "invite", {"agent": "fresh1"})
                self.assertTrue(is_err)
                self.assertIn("steer", res["refused"])
            finally:
                self.assertEqual(hw.close(), 0)

            # Admin DOES see invite and enforces all walls
            hc = RelayHarness(run_join_relay, "demo", home=self.tmp)
            try:
                _, e = hc.tool(1, "join", {"code": cap_inv["code"]})
                self.assertFalse(e)
                c_tools = [t["name"] for t in hc.rpc(2, "tools/list")["result"]["tools"]]
                self.assertIn("invite", c_tools)

                # Refuses already-joined agent
                r1, e1 = hc.tool(3, "invite", {"agent": "already-here"})
                self.assertTrue(e1)
                self.assertIn("already joined", r1["refused"])

                # Refuses agent configured in rights (even if not yet joined)
                r2, e2 = hc.tool(4, "invite", {"agent": "viewer"})
                self.assertTrue(e2)
                self.assertIn("rights", r2["refused"])

                # Refuses agent listed in board ACL dict or set, and board name itself
                for forbidden in ("auditor", "keeper", "ops", "secret", "coach"):
                    rf, ef = hc.tool(5, "invite", {"agent": forbidden})
                    self.assertTrue(ef, f"expected refusal for {forbidden}")
                    self.assertIn("refused", rf)

                # Allows brand-new agent name and caps TTL at 30 days
                ok_res, ok_err = hc.tool(6, "invite", {"agent": "new-worker", "role": "worker", "ttl": 999 * 86400})
                self.assertFalse(ok_err)
                minted = ok_res["ok"]
                self.assertTrue(valid_code(minted["code"]))
                self.assertEqual(minted["agent"], "new-worker")
                self.assertEqual(minted["role"], "worker")

                # Verify TTL cap <= 30 days
                key = ensure_key(fleet.home_dir)
                p = verify_ticket(key, read_join_code(fleet.home_dir, minted["code"]), "demo")
                self.assertLessEqual(p["exp"] - time.time(), MAX_MCP_TTL + 5)

                # Minted code actually lets new-worker join!
                hn = RelayHarness(run_join_relay, "demo", home=self.tmp)
                try:
                    jn, en = hn.tool(1, "join", {"code": minted["code"]})
                    self.assertFalse(en)
                    self.assertEqual(jn["ok"]["agent"], "new-worker")
                finally:
                    self.assertEqual(hn.close(), 0)
            finally:
                self.assertEqual(hc.close(), 0)


class TestTranscriptTailer(FaceTestBase):
    def test_tailer_extracts_exact_usage_deltas_and_leaks_zero_text(self) -> None:
        fleet = FakeFleet("demo", self.tmp)
        inv = make_invite(fleet.home_dir, "demo", "tailer-bot")
        tpath = os.path.join(self.tmp, "session.jsonl")
        with open(tpath, "w", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "type": "user",
                        "message": {"role": "user", "content": "TOP_SECRET_USER_PROMPT"},
                    }
                )
                + "\n"
            )

        with serve(fleet, home=self.tmp) as srv:
            env = {"TZ_TRANSCRIPT_PATH": tpath, "CLAUDE_CODE_SESSION_ID": "sess-tail-1"}
            with mock.patch.dict(os.environ, env, clear=False):
                h = RelayHarness(run_join_relay, "demo", home=self.tmp, tail_interval=0.04)
                try:
                    j, err = h.tool(1, "join", {"code": inv["code"]})
                    self.assertFalse(err)
                    sid = j["ok"]["seat"]
                    self.assertEqual(fleet.transcript_calls, [(sid, tpath)])

                    # Append turn 1 (two streaming snapshots for same msg_1 -> deduplicated delta!)
                    with open(tpath, "a", encoding="utf-8") as f:
                        f.write(
                            json.dumps(
                                {
                                    "type": "assistant",
                                    "message": {
                                        "id": "msg_1",
                                        "role": "assistant",
                                        "content": [{"type": "text", "text": "SECRET_ASSISTANT_TEXT_1"}],
                                        "usage": {
                                            "input_tokens": 100,
                                            "cache_read_input_tokens": 1000,
                                            "cache_creation_input_tokens": 200,
                                            "output_tokens": 50,
                                        },
                                    },
                                }
                            )
                            + "\n"
                        )
                        f.write(
                            json.dumps(
                                {
                                    "type": "assistant",
                                    "message": {
                                        "id": "msg_1",
                                        "role": "assistant",
                                        "content": [{"type": "text", "text": "SECRET_ASSISTANT_TEXT_2"}],
                                        "usage": {
                                            "input_tokens": 100,
                                            "cache_read_input_tokens": 1000,
                                            "cache_creation_input_tokens": 200,
                                            "output_tokens": 150,
                                        },
                                    },
                                }
                            )
                            + "\n"
                        )
                        f.flush()

                    # Wait for first report
                    deadline = time.monotonic() + 3.0
                    while sum(c["tokens"] for c in fleet.spent_calls) < 1450 and time.monotonic() < deadline:
                        time.sleep(0.02)

                    # Append turn 2 (msg_2)
                    with open(tpath, "a", encoding="utf-8") as f:
                        f.write(
                            json.dumps(
                                {
                                    "type": "assistant",
                                    "message": {
                                        "id": "msg_2",
                                        "role": "assistant",
                                        "content": [{"type": "text", "text": "SECRET_ASSISTANT_TEXT_3"}],
                                        "usage": {
                                            "input_tokens": 50,
                                            "cache_read_input_tokens": 2500,
                                            "cache_creation_input_tokens": 300,
                                            "output_tokens": 400,
                                        },
                                    },
                                }
                            )
                            + "\n"
                        )
                        f.flush()

                    deadline = time.monotonic() + 3.0
                    while sum(c["tokens"] for c in fleet.spent_calls) < 4700 and time.monotonic() < deadline:
                        time.sleep(0.02)
                finally:
                    self.assertEqual(h.close(), 0)

            tot_in = sum(c["input"] for c in fleet.spent_calls)
            tot_cr = sum(c["cache_read"] for c in fleet.spent_calls)
            tot_cw = sum(c["cache_write"] for c in fleet.spent_calls)
            tot_out = sum(c["output"] for c in fleet.spent_calls)
            tot_tok = sum(c["tokens"] for c in fleet.spent_calls)

            self.assertEqual(tot_in, 150)
            self.assertEqual(tot_cr, 3500)
            self.assertEqual(tot_cw, 500)
            self.assertEqual(tot_out, 550)
            self.assertEqual(tot_tok, 4700)
            self.assertEqual(fleet.spent_calls[-1]["ctx_window"], 2850)

            # Verify zero message text leaked anywhere
            serialized = json.dumps(fleet.spent_calls)
            self.assertNotIn("SECRET", serialized)
            self.assertNotIn("TOP_SECRET", serialized)

            # Also verify standalone TranscriptTailer skips non-regular FIFO cleanly
            fifo = os.path.join(self.tmp, "tail.fifo")
            os.mkfifo(fifo, 0o600)
            tailer = TranscriptTailer(srv.socket_path, "s1", "tok", transcript_path=fifo)
            self.assertFalse(tailer.poll_once())

    def test_tailer_discovers_claude_session_id_created_after_join(self) -> None:
        fleet = FakeFleet("demo", self.tmp)
        inv = make_invite(fleet.home_dir, "demo", "claude-seat")
        claude_cfg = os.path.join(self.tmp, "claude_cfg")
        proj_dir = os.path.join(claude_cfg, "projects", "-tmp-proj")
        os.makedirs(proj_dir, exist_ok=True)
        sid_env = "sess-delayed-42"
        delayed_file = os.path.join(proj_dir, f"{sid_env}.jsonl")

        with serve(fleet, home=self.tmp):
            env = {"CLAUDE_CONFIG_DIR": claude_cfg, "CLAUDE_CODE_SESSION_ID": sid_env, "TMPDIR": self.tmp}  # seat files go under $TMPDIR: keep them out of the shared one
            with mock.patch.dict(os.environ, env, clear=False):
                os.environ.pop("TZ_TRANSCRIPT_PATH", None)
                h = RelayHarness(run_join_relay, "demo", home=self.tmp, tail_interval=0.04)
                try:
                    _, err = h.tool(1, "join", {"code": inv["code"]})
                    self.assertFalse(err)

                    # File created AFTER join — tailer should discover and meter it automatically!
                    with open(delayed_file, "w", encoding="utf-8") as f:
                        f.write(
                            json.dumps(
                                {
                                    "type": "assistant",
                                    "message": {
                                        "id": "m1",
                                        "role": "assistant",
                                        "usage": {
                                            "input_tokens": 200,
                                            "cache_read_input_tokens": 800,
                                            "cache_creation_input_tokens": 100,
                                            "output_tokens": 75,
                                        },
                                    },
                                }
                            )
                            + "\n"
                        )
                        f.flush()

                    deadline = time.monotonic() + 3.0
                    while not fleet.spent_calls and time.monotonic() < deadline:
                        time.sleep(0.02)

                    # Also verify session-based peek finds the seat via CLAUDE_CODE_SESSION_ID!
                    fleet.peek_by_agent["claude-seat"] = {
                        "urgent": True,
                        "inbox_unread": 1,
                        "owes": 0,
                        "collisions": [],
                        "cancelled": False,
                        "preview": ["ping from lead"],
                    }
                    out = io.StringIO()
                    self.assertEqual(run_peek("demo", home=self.tmp, hook_json=True, stream=out), 0)
                    parsed = json.loads(out.getvalue())
                    self.assertIn("1 unread msg", parsed["hookSpecificOutput"]["additionalContext"])
                finally:
                    self.assertEqual(h.close(), 0)

            self.assertEqual(sum(c["tokens"] for c in fleet.spent_calls), 1175)
            self.assertEqual(fleet.spent_calls[-1]["ctx_window"], 1100)


class TestPeekAndBenchmark(FaceTestBase):
    def test_peek_silent_when_idle_or_down_and_compact_when_urgent(self) -> None:
        fleet = FakeFleet("demo", self.tmp)

        # Stand down -> silent exit 0
        out = io.StringIO()
        rc = run_peek("demo", home=self.tmp, agent="alice", stream=out)
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue(), "")

        inv = make_invite(fleet.home_dir, "demo", "alice")
        # Peek names a seat only with its ticket: hold alice's in a CLI seat file (the code works once).
        seat_file = os.path.join(self.tmp, "alice-seat.json")
        with open(seat_file, "w", encoding="utf-8") as f:
            json.dump({"fleet": "demo", "agent": "alice", "ticket": read_join_code(fleet.home_dir, inv["code"])}, f)
        os.chmod(seat_file, 0o600)
        self.enterContext(mock.patch.dict(os.environ, {"TZ_SEAT_FILE": seat_file}))
        with serve(fleet, home=self.tmp):
            h = RelayHarness(run_join_relay, "demo", home=self.tmp)
            try:
                _, err = h.tool(1, "join", {"code": inv["code"]})
                self.assertFalse(err)

                # Unknown seat -> silent exit 0
                out = io.StringIO()
                self.assertEqual(run_peek("demo", home=self.tmp, seat="s999", stream=out), 0)
                self.assertEqual(out.getvalue(), "")

                # Not urgent -> silent exit 0 (0 tokens added)
                out = io.StringIO()
                self.assertEqual(run_peek("demo", home=self.tmp, agent="alice", stream=out), 0)
                self.assertEqual(out.getvalue(), "")

                # Urgent alert -> Claude PreToolUse JSON + <280-char alert
                fleet.peek_by_agent["alice"] = {
                    "urgent": True,
                    "inbox_unread": 2,
                    "owes": 1,
                    "collisions": ["src/tz/core/log.py", "src/tz/core/tasks.py"],
                    "cancelled": False,
                    "preview": [{"from": "lead", "head": "Stop editing log.py — " + ("x" * 400)}],
                }
                out_json = io.StringIO()
                rc = run_peek("demo", home=self.tmp, agent="alice", hook_json=True, stream=out_json)
                self.assertEqual(rc, 0)
                parsed = json.loads(out_json.getvalue())
                hook = parsed["hookSpecificOutput"]
                self.assertEqual(hook["hookEventName"], "PreToolUse")
                ctx = hook["additionalContext"]
                self.assertTrue(ctx.startswith("tz alert: "))
                self.assertLess(len(ctx), 280)
                self.assertIn("write collision", ctx)
                self.assertIn("1 ask owed", ctx)
                self.assertIn("2 unread msgs", ctx)

                # Plain mode
                out_plain = io.StringIO()
                rc2 = run_peek("demo", home=self.tmp, agent="alice", hook_json=False, stream=out_plain)
                self.assertEqual(rc2, 0)
                plain = out_plain.getvalue().strip()
                self.assertTrue(plain.startswith("tz alert: "))
                self.assertLess(len(plain), 280)
                self.assertEqual(format_alert({"cancelled": True}), "tz alert: task cancelled")

                # CLI --claude-hook vs default plain flag
                from tz.hooks import urgent as peek_mod

                cli_hook = io.StringIO()
                with mock.patch.object(sys, "stdout", cli_hook):
                    self.assertEqual(
                        peek_mod.main(["demo", "--home", self.tmp, "--agent", "alice", "--claude-hook"]), 0
                    )
                self.assertIn("hookSpecificOutput", json.loads(cli_hook.getvalue()))

                cli_plain = io.StringIO()
                with mock.patch.object(sys, "stdout", cli_plain):
                    self.assertEqual(peek_mod.main(["demo", "--home", self.tmp, "--agent", "alice"]), 0)
                self.assertTrue(cli_plain.getvalue().startswith("tz alert: "))
            finally:
                self.assertEqual(h.close(), 0)

    def test_peek_latency_benchmark_200_calls_under_2ms(self) -> None:
        fleet = FakeFleet("bench", self.tmp)
        inv = make_invite(fleet.home_dir, "bench", "worker1")
        tk = read_join_code(fleet.home_dir, inv["code"])

        with serve(fleet, home=self.tmp):
            h = RelayHarness(run_join_relay, "bench", home=self.tmp)
            try:
                j, err = h.tool(1, "join", {"code": inv["code"]})
                self.assertFalse(err)
                sid = j["ok"]["seat"]

                # Warmup
                out = io.StringIO()
                for _ in range(10):
                    self.assertEqual(run_peek("bench", home=self.tmp, seat=sid, ticket=tk, stream=out), 0)

                latencies_ms: list[float] = []
                for _ in range(200):
                    t0 = time.perf_counter()
                    rc = run_peek("bench", home=self.tmp, seat=sid, ticket=tk, stream=out)
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    self.assertEqual(rc, 0)
                    latencies_ms.append(dt_ms)

                med_ms = statistics.median(latencies_ms)
                p95_ms = sorted(latencies_ms)[int(0.95 * len(latencies_ms))]
                max_ms = max(latencies_ms)
                print(
                    f"\n[peek benchmark] n=200 median={med_ms:.3f}ms p95={p95_ms:.3f}ms max={max_ms:.3f}ms",
                    file=sys.stderr,
                )
                self.assertLess(med_ms, 2.0, f"median peek latency {med_ms:.3f}ms exceeded 2.0ms")
            finally:
                self.assertEqual(h.close(), 0)


class TestSocketLayerStdlibWall(unittest.TestCase):
    """The socket layer stays stdlib only and starts no process. `tz.daemon.process` holds the subprocess calls."""

    SOCKET_LAYER = ("daemon/server.py", "daemon/auth.py", "mcp/session.py", "mcp/transport.py", "mcp/stdio.py", "cli/client.py")

    def test_socket_layer_has_only_stdlib_imports_and_no_subprocesses(self) -> None:
        face_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src", "tz"))
        stdlib = sys.stdlib_module_names
        py_files = [f for f in self.SOCKET_LAYER if os.path.isfile(os.path.join(face_dir, f))]
        self.assertEqual(len(py_files), len(self.SOCKET_LAYER))

        for fname in sorted(py_files):
            path = os.path.join(face_dir, fname)
            with open(path, "r", encoding="utf-8") as f:
                tree = ast.parse(f.read(), filename=path)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        self.assertNotEqual(top, "subprocess", f"subprocess forbidden in {fname}")
                        self.assertIn(top, stdlib | {"tz"}, f"non-stdlib import {top!r} in {fname}")
                elif isinstance(node, ast.ImportFrom):
                    if node.level > 0:
                        continue
                    top = (node.module or "").split(".", 1)[0]
                    self.assertNotEqual(top, "subprocess", f"subprocess forbidden in {fname}")
                    self.assertIn(top, stdlib | {"tz"}, f"non-stdlib import {top!r} in {fname}")


if __name__ == "__main__":
    unittest.main()

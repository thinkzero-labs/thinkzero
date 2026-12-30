"""Stdio MCP relay (`join(code)` + ticket mode), auto-reconnect, and transcript usage tailer.

Before `join(code)` the relay runs in local mode: every tool call auto-joins this repo's fleet
with the same local seat the CLI uses (`auto.auto_join`), so an agent can start without a human.
"""

from __future__ import annotations

import argparse
import contextlib
import glob
import io
import json
import os
import queue
import re
import signal
import socket
import stat
import sys
import threading
from typing import Any, BinaryIO, Callable, Iterator

from ..core.fleet import _SCORE_SPEC, _TOOL_SPECS
from .session import INVITE_TOOL, JOIN_TOOL, PROTOCOL_VERSION, SERVER_INFO, encode_message, jsonrpc_error, jsonrpc_result, mcp_tool_reply
from ..cli.client import _mcp_ticket_path, _save_cli_seat, _tmp_file
from ..daemon.autostart import PINNED_SEAT, joined_seat_lost
from ..daemon.paths import clean_trace, session_id as _session_id, trace_id
from .detect_harness import detect_harness
from ..ui.text import clean_line, clean_multiline, safe_json
from ..daemon.auth import TicketError, candidate_fleet_dirs, read_join_code, read_secret_file, valid_code
from ..daemon.auth import sock_path as _face_sock


def _tool(name: str, description: str, props: dict, required: list[str]) -> dict:
    return {"name": name, "description": description, "inputSchema": {"type": "object", "properties": props, "required": required, "additionalProperties": False}}


_STR, _STRS = {"type": "string"}, {"type": "array", "items": {"type": "string"}}
DAY0_TOOLS = [
    _tool("brief", "Show pending offers for this seat, unread mail, news, overlaps, lapsed leases and stored keys. Use the CLI to accept work. Pass recv=true to also read and acknowledge unread mail, including in JSON mode. Pass invited=true for only what invited machines and cloud sessions wrote, which the brief counts: data from other people's agents.", {"keep": {"type": "boolean"}, "json": {"type": "boolean"}, "recv": {"type": "boolean"}, "invited": {"type": "boolean"}}, []),
    _tool("claim", "Take a lease on a path or scheme:// scope. Prints overlaps and stored rules/contracts about it.", {"target": _STR, "intent": _STR, "mode": {"type": "string", "enum": ["advisory", "exclusive", "quota"]}, "ttl": {"type": "number"}, "depends_on": _STRS}, ["target"]),
    _tool("put", "Upsert a keyed claim (`contract/*`, `finding/*`, `learn/*`, `status/*`; `ask/<seat>` asks a question, `reply/<seat>` answers an owed ask, `reply/<seat>/m12` that one).", {"key": _STR, "fact": _STR, "about": _STRS, "notify": _STRS}, ["key", "fact"]),
    _tool("get", "One-turn find and read: a tz:// address, a key or path prefix, `--about` file path, or search query.", {"target": _STR, "about": _STR, "full": {"type": "boolean"}}, []),
    _tool("done", "Record HEAD, finish the held task and release one path or all of this agent's leases. etag and produces version one claimed path: pass only that path as summary, or they are left out. cites keeps the tz:// records this work acted on, such as a revision a notice named. used: the words of the direction this work used, or none.", {"summary": _STR, "etag": _STR, "produces": _STRS, "cites": _STRS, "used": _STRS}, []),
]
DAY0_NAMES = frozenset(t["name"] for t in DAY0_TOOLS)
# Admin `invite` is left off the list: the stand still serves it to a seat with steer.
PRE_JOIN_TOOLS = [
    JOIN_TOOL,
    *DAY0_TOOLS,
    *[
        {"name": t["name"], "description": t["description"], "inputSchema": t["schema"]}
        for t in (*_TOOL_SPECS, _SCORE_SPEC)
    ],
]
LOCAL_NAMES = frozenset(t["name"] for t in PRE_JOIN_TOOLS) | {INVITE_TOOL["name"]}
# What a local relay lists. `core` is the default: the five verbs the skill teaches, about a fifth of the
# schema text of `full`. The other tools still answer when called by name, so scripts keep working.
PROFILE_TOOLS = {"core": DAY0_TOOLS, "full": PRE_JOIN_TOOLS}
# The ai.thinkzero/workspace extension (docs/spec/workspace.md), advertised in the initialize result.
# Each operation maps to the tool that serves it here; `offer` is served by `spawn`. Every mapped tool
# answers by name in both profiles, and `finish` checks attempts and pins, so enforcement is "workspace".
_WORKSPACE_OPS = {
    "brief": "brief", "claim": "claim", "put": "put", "get": "get", "done": "done",
    "offer": "spawn", "take": "take", "note": "note", "finish": "finish", "handoff": "handoff",
}
WORKSPACE_EXTENSION = {
    "revision": "0",
    "tools": {op: tool for op, tool in _WORKSPACE_OPS.items() if tool in LOCAL_NAMES},
    "enforcement": "workspace",
}
CAPABILITIES = {"tools": {}, "extensions": {"ai.thinkzero/workspace": WORKSPACE_EXTENSION}}


def _arg_str(args: dict, key: str, *, need: bool = False) -> str:
    val = args.get(key)
    if val is None and not need:
        return ""
    if not isinstance(val, str) or (need and not val.strip()):
        raise ValueError(f"{key} must be a non-empty string" if need else f"{key} must be a string")
    return val


_SEAT_ENV = ("TZ_SEAT_FILE", "TZ_AGENT", "TZ_JOIN_CODE", "TZ_TICKET_FILE")


@contextlib.contextmanager
def _as_seat(pin: tuple[str, str, str, str | None] | None) -> Iterator[None]:
    """Run the CLI verbs as the joined seat `pin` = (seat file, ticket, agent, role), and not as `$TZ_AGENT`.

    The verbs find their seat through `TZ_SEAT_FILE` like any shell. A seat that holds a ticket is kept by
    `auto_join`, so the joined agent and role act, with the role's rights. `PINNED_SEAT` makes `auto_join`
    and `ensure_local_seat` refuse rather than mint a local seat if the file goes or the ticket expires
    mid-call. None leaves the environment alone."""
    if pin is None:
        yield
        return
    saved = {k: os.environ.get(k) for k in _SEAT_ENV}
    for k in _SEAT_ENV[1:]:
        os.environ.pop(k, None)
    os.environ["TZ_SEAT_FILE"] = pin[0]
    token = PINNED_SEAT.set(pin)
    try:
        yield
    finally:
        PINNED_SEAT.reset(token)
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def day0_call(name: str, args: dict, fleet_name: str, home: str | None, pin: tuple[str, str, str, str | None] | None = None) -> dict:
    """Run a day-0 verb in this process, same code and auto-join as the CLI. Returns an MCP tool result.

    After `join(code)` the relay passes the joined seat, so the verb acts as that seat or is refused."""
    if pin and (lost := joined_seat_lost(*pin)):
        return mcp_tool_reply({"refused": lost}, is_error=True)
    with _as_seat(pin):
        return _day0_call(name, args, fleet_name, home)


def _str_list(args: dict, key: str) -> list[str] | None:
    val = args.get(key)
    if val is None:
        return None
    if not (isinstance(val, list) and all(isinstance(x, str) for x in val)):
        raise ValueError(f"{key} must be a list of strings")
    return list(val)


def with_news(name: str, args: dict, result: dict, fleet_name: str, home: str | None) -> dict:
    """Add what this session has not heard to a tool's answer, as the CLI adds it to a command's stderr (`_say_direction`).
    An agent whose tz hooks are off, like a Codex that has not trusted them, has no other way to hear it while it works.
    Same marker as the hooks and the CLI, so it is said once. `brief` shows a direction itself: there the marker only moves."""
    if name == "get" or args.get("invited") or result["content"][0]["text"].startswith('{"refused"'):  # a refusal is JSON: the news waits for the next answer
        return result
    with contextlib.suppress(Exception):
        from ..cli.verbs import _held_agent
        from ..daemon.paths import session_id
        from ..hooks.install import codex_skips, direction_news

        with contextlib.suppress(Exception):  # a fault here does not cost the session its direction
            if skipped := codex_skips(home, always=name == "brief"):
                result["content"][0]["text"] += "\n" + skipped
        if (session := session_id()) and (news := direction_news(fleet_name, home, session, os.environ.get("TZ_AGENT") or _held_agent(fleet_name, home), brief=name == "brief")) and name != "brief":
            result["content"][0]["text"] += "\n" + news
    return result


def _day0_call(name: str, args: dict, fleet_name: str, home: str | None) -> dict:
    from ..cli.client import call_cli
    from ..cli.output import EXIT_MISS
    from ..cli.verbs import _ok, _rpc, misses_ask, run_ask, run_brief, run_claim, run_done, run_get, run_put
    from ..daemon.lifecycle import DaemonError

    buf = io.StringIO()
    try:
        allowed = next(t for t in DAY0_TOOLS if t["name"] == name)["inputSchema"]["properties"]
        if extra := sorted(set(args) - set(allowed)):
            raise ValueError(f"unexpected argument(s): {', '.join(extra)}")
        if name == "brief":
            for flag in ("keep", "json", "recv", "invited"):
                if flag in args and not isinstance(args[flag], bool):
                    raise ValueError(f"{flag} must be a boolean")
            if args.get("invited") is True:
                from ..cli.handoff import invited_text
                from ..cli.verbs import _held_agent

                text = invited_text(fleet_name, home, _held_agent(fleet_name, home))
                return {"content": [{"type": "text", "text": text or "nothing from invited machines"}], "isError": False}
            json_out = args.get("json") is True
            rc = run_brief(fleet_name, home, keep=args.get("keep") is True, json_out=json_out, out=buf)
            brief = buf.getvalue().strip()
            recv_error = None
            if args.get("recv") is True and rc in (0, EXIT_MISS):
                received = []
                try:
                    messages = _ok(_rpc(fleet_name, home, [("recv", {"all": True})])[0]) or []
                    received = messages if isinstance(messages, list) else [messages]
                    if received:
                        # The next live call commits the acknowledgments. A log-only read cannot confirm them.
                        _ok(call_cli(fleet_name, [("agents", {})], home=home)[0])
                except (DaemonError, OSError, RuntimeError, ValueError) as err:
                    recv_error = f"tz recv: {err}"
                if json_out:
                    doc = json.loads(brief)
                    doc["received"] = received
                    if recv_error:
                        doc["recv_error"] = recv_error
                    brief = safe_json(doc, separators=(",", ":"))
                else:
                    for m in received:
                        if isinstance(m, dict):
                            buf.write(f"mail {m.get('id', '')} from {clean_line(m.get('from', '?'))}{f" (answers {clean_line(m['re']).rsplit('/', 1)[-1]})" if m.get('re') else ''}{f" (ask{', answered' if m.get('answered_by') else ''})" if m.get('ask') else ''}: {clean_multiline(m.get('body', ''))}\n")
                    brief = buf.getvalue().strip()
                    if recv_error:
                        brief = f"{recv_error}\n{brief}".strip()
            return {"content": [{"type": "text", "text": brief or "ok"}], "isError": rc not in (0, EXIT_MISS) or recv_error is not None}
        if name == "claim":
            mode = args.get("mode")
            if mode is not None and mode not in ("advisory", "exclusive", "quota"):
                raise ValueError("mode must be advisory, exclusive or quota")
            ttl = args.get("ttl")
            if ttl is not None and (isinstance(ttl, bool) or not isinstance(ttl, (int, float))):
                raise ValueError("ttl must be a number")
            deps = _str_list(args, "depends_on")
            rc = run_claim(fleet_name, home, _arg_str(args, "target", need=True), _arg_str(args, "intent"), out=buf, mode=mode, ttl=float(ttl) if ttl is not None else None, depends_on=deps)
        elif name == "put":
            about = _str_list(args, "about")
            notify = _str_list(args, "notify")
            key = _arg_str(args, "key", need=True)
            fact = _arg_str(args, "fact", need=True)
            if key.startswith("ask/") and key.count("/") == 1 and key[4:].strip():
                with contextlib.redirect_stdout(buf):
                    rc = run_ask(fleet_name, home, key[4:].strip(), fact)
            elif reply := re.fullmatch(r"reply/([^/]*[^/\s][^/]*)(?:/(m\d+))?", key):
                to, ref = reply[1].strip(), reply[2] and f"tz://{fleet_name}/msg/{reply[2]}"
                why = misses_ask(fleet_name, home, [to], ref, f"key reply/{to}/{{}}")
                res = {"refused": why} if why else _rpc(fleet_name, home, [("send", {"to": to, "body": fact, **({"re": ref} if ref else {})})])[0]
                if "refused" in res:
                    buf.write(f"tz send: {res['refused']}\n")
                    rc = 2
                else:
                    buf.write(f"ok reply {to} {res.get('ok', '')}\n")
                    rc = 0
            else:
                rc = run_put(fleet_name, home, key, fact, about=about, notify=notify, out=buf)
        elif name == "get":
            rc = run_get(fleet_name, home, _arg_str(args, "target") or None, about=_arg_str(args, "about") or None, full=args.get("full") is True, out=buf)
        else:
            etag = _arg_str(args, "etag") or None
            produces = _str_list(args, "produces")
            summary = _arg_str(args, "summary")
            # No argv boundaries on the relay: do not withdraw a shorter key.
            words = [summary] if summary.strip().startswith(('ask/', './ask/')) else summary.split()
            cites, used = _str_list(args, "cites"), _str_list(args, "used") or None
            rc = run_done(fleet_name, home, summary, words=words, out=buf, etag=etag, produces=produces, relay=True, cites=cites, used=used)
            if rc and "--etag and --produces" in buf.getvalue():  # they name one path's version, and this is a summary: keep it, drop them
                buf.seek(0)
                buf.truncate()
                buf.write("note: left out etag and produces, which need the summary to be one claimed path\n")
                rc = run_done(fleet_name, home, summary, words=words, out=buf, relay=True, cites=cites, used=used)
        if name in ("claim", "done"):
            from ..cli.said_mail import after_verb

            buf.write(after_verb(fleet_name, home, _arg_str(args, "target" if name == "claim" else "summary").split()))
    except ValueError as err:
        return mcp_tool_reply({"refused": f"invalid arguments for {name}: {err}"}, is_error=True)
    return {"content": [{"type": "text", "text": buf.getvalue().strip() or "ok"}], "isError": rc != 0}


def local_call(name: str, args: dict, fleet_name: str, home: str | None, socket_path: str | None) -> dict:
    """Run a fleet tool on the CLI's local seat (auto-joined). Returns an MCP tool result."""
    from ..daemon.autostart import auto_join
    from ..cli.client import call_cli

    try:
        fleet = fleet_name if socket_path else auto_join(fleet_name, home)
        call = lambda tool, a: call_cli(fleet, [(tool, a)], home=home, socket_path=socket_path)[0]  # noqa: E731
        args = bind_attempt(name, args, lambda addr: (call("read", {"address": addr}).get("ok") or {}))
        reply = call(name, args)
        note_attempt(name, reply)
    except (TicketError, RuntimeError, OSError, ValueError) as err:
        reply = {"refused": str(err)}
    return mcp_tool_reply(reply, tool=name)


# This connection's own attempts, by task address. A take here binds it.
# Never looked up by seat: a replaced worker under the same seat name must not inherit its successor's attempt.
_ATTEMPTS: dict[str, int] = {}


def bind_attempt(name: str, args: dict, read: Callable[[str], dict]) -> dict:
    """Fill in the attempt this connection got from its own take, while the task still shows it current.
    An entry another seat ended (cancel, steer, a finish from the CLI) is dropped, so it never blocks a later call."""
    if name not in ("note", "finish", "fail", "handoff") or args.get("attempt") is not None or not _ATTEMPTS:
        return args
    for addr in list(_ATTEMPTS):
        t = read(addr)
        if t.get("status") != "running" or t.get("attempt") != _ATTEMPTS[addr]:
            _ATTEMPTS.pop(addr)
    task = args.get("task")
    if task is None:
        if len(_ATTEMPTS) != 1:
            return args  # none or several current here: core picks the task, as before this binding
        task = next(iter(_ATTEMPTS))
        return {**args, "task": task, "attempt": _ATTEMPTS[task]}
    task = next((a for a in _ATTEMPTS if a == task or a.endswith(f"/task/{task}")), task)
    return {**args, "attempt": _ATTEMPTS[task]} if task in _ATTEMPTS else args


def note_attempt(name: str, reply: dict) -> None:
    ok = reply.get("ok")
    if name == "take" and isinstance(ok, dict) and ok.get("attempt"):
        _ATTEMPTS[ok["address"]] = ok["attempt"]
    elif name in ("finish", "fail", "handoff") and ok is not None:
        _ATTEMPTS.pop(ok.get("address") if isinstance(ok, dict) else str(ok), None)


BACKOFF_START = 0.05
BACKOFF_MAX = 1.0


def _pos_int(val: object) -> int:
    return val if (not isinstance(val, bool) and isinstance(val, int) and val > 0) else 0


def resolve_transcript_path(*, transcript_path: str | os.PathLike[str] | None = None, session_id: str | None = None) -> str | None:
    """Locate the local JSONL transcript path from `TZ_TRANSCRIPT_PATH` or `CLAUDE_CODE_SESSION_ID`."""
    if explicit := (transcript_path or os.environ.get("TZ_TRANSCRIPT_PATH")):
        return os.path.abspath(os.path.expanduser(os.fspath(explicit)))
    sid = session_id or os.environ.get("CLAUDE_CODE_SESSION_ID")
    if not sid or "/" in sid or "\\" in sid or ".." in sid:
        return None
    return _claude_transcript(sid)


def _claude_transcript(sid: str) -> str | None:
    projects_dir = os.path.join(os.path.abspath(os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude")), "projects")
    if not os.path.isdir(projects_dir):
        return None
    filename = f"{sid}.jsonl"
    try:
        direct = os.path.join(projects_dir, os.getcwd().replace("/", "-").replace("_", "-"), filename)
        if os.path.isfile(direct):
            return direct
    except OSError:
        pass
    try:
        with os.scandir(projects_dir) as entries:
            for e in entries:
                if e.is_dir(follow_symlinks=False) and os.path.isfile(cand := os.path.join(e.path, filename)):
                    return cand
    except OSError:
        pass
    return None


def session_file(session: object) -> str | None:
    """The transcript of a session a record names, when it is on this machine: Claude Code's or Codex's. None elsewhere."""
    if not isinstance(session, str) or not (sid := clean_trace(session)) or len(sid) < 8:
        return None
    if found := _claude_transcript(sid):
        return found
    root = os.path.join(os.path.abspath(os.path.expanduser(os.environ.get("CODEX_HOME") or "~/.codex")), "sessions")
    return next(iter(glob.iglob(os.path.join(glob.escape(root), "*", "*", "*", f"rollout-*-{sid}.jsonl"))), None)


def name_session_file(item: Any) -> Any:
    """A record that names its session also names that session's transcript, when the file is on this machine. Worked out
    when it is read: no path is ever in the log."""
    return {**item, "session_file": found} if isinstance(item, dict) and (found := session_file(item.get("session"))) else item


def extract_usage_record(raw_line: bytes) -> tuple[str | None, int, int, int, int] | None:
    """Extract `(msg_id, input, cache_read, cache_write, output)` from an assistant JSONL entry (zero text)."""
    try:
        obj = json.loads(raw_line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):  # a line of 100,000 '[' is bad JSON, not a crash
        return None
    if not isinstance(obj, dict):
        return None
    src = obj["message"] if isinstance(obj.get("message"), dict) else obj
    if obj.get("type") != "assistant" and src.get("role") != "assistant":
        return None
    usage = src.get("usage")
    if not isinstance(usage, dict):
        return None
    inp = _pos_int(usage.get("input_tokens"))
    cr = _pos_int(usage.get("cache_read_input_tokens"))
    cw = _pos_int(usage.get("cache_creation_input_tokens"))
    out = _pos_int(usage.get("output_tokens"))
    if (inp + cr + cw + out) == 0:
        return None
    mid = src.get("id")
    return (mid if isinstance(mid, str) and mid else None), inp, cr, cw, out


def send_spent_report(socket_path: str, seat_id: str, ticket: str, spent: dict, timeout: float = 1.0) -> bool:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(socket_path)
        sock.sendall(encode_message({"tz": 2, "seat": seat_id, "ticket": ticket, "spent": spent}))
        buf = bytearray()
        while b"\n" not in buf and len(buf) < 8192 and (chunk := sock.recv(4096)):
            buf.extend(chunk)
        line = bytes(buf).split(b"\n", 1)[0]
        reply = json.loads(line.decode("utf-8")) if line else None
        return isinstance(reply, dict) and reply.get("ok") is True
    except (OSError, ValueError):
        return False
    finally:
        sock.close()


class TranscriptTailer:
    """Background daemon tailing assistant usage counters from a local JSONL transcript."""

    def __init__(
        self,
        socket_path: str,
        seat_id: str,
        ticket: str,
        *,
        transcript_path: str | os.PathLike[str] | None = None,
        session_id: str | None = None,
        interval: float = 2.0,
        send_fn: Callable[[dict], bool] | None = None,
    ) -> None:
        self._seat_id = seat_id
        self._explicit_path = os.fspath(transcript_path) if transcript_path else None
        self._session_id = session_id
        self._interval = max(0.02, float(interval))
        self._send_fn = send_fn or (lambda spent: send_spent_report(socket_path, seat_id, ticket, spent))

        self._resolved_path: str | None = None
        self._inode: int | None = None
        self._offset = 0
        self._partial = bytearray()
        self._seen_msg: dict[str, tuple[int, int, int, int]] = {}
        self._pending = [0, 0, 0, 0]
        self._latest_ctx = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name=f"tz-tail-{self._seat_id}", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            self.poll_once()
            self._stop.wait(self._interval)
        self.poll_once()

    def poll_once(self) -> bool:
        path = self._resolved_path or resolve_transcript_path(transcript_path=self._explicit_path, session_id=self._session_id)
        if not path:
            return False
        self._resolved_path = path
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError:
            return False
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return False
            if self._inode != st.st_ino or st.st_size < self._offset:
                self._inode, self._offset = st.st_ino, 0
                self._partial.clear()
                self._seen_msg.clear()
            if st.st_size > self._offset:
                os.lseek(fd, self._offset, os.SEEK_SET)
                chunks: list[bytes] = []
                while chunk := os.read(fd, 65_536):
                    chunks.append(chunk)
                if chunks:
                    data = b"".join(chunks)
                    self._offset += len(data)
                    self._consume_bytes(data)
        finally:
            os.close(fd)

        total = sum(self._pending)
        if total <= 0:
            return False
        payload = {
            "tokens": total,
            "input": self._pending[0],
            "cache_read": self._pending[1],
            "cache_write": self._pending[2],
            "output": self._pending[3],
            "ctx_window": self._latest_ctx,
        }
        if self._send_fn(payload):
            self._pending = [0, 0, 0, 0]
            return True
        return False

    def _consume_bytes(self, data: bytes) -> None:
        self._partial.extend(data)
        while (nl := self._partial.find(b"\n")) != -1:
            line = bytes(self._partial[:nl]).strip()
            del self._partial[: nl + 1]
            if not line or (rec := extract_usage_record(line)) is None:
                continue
            mid, inp, cr, cw, out = rec
            cur = (inp, cr, cw, out)
            if mid is not None and (prev := self._seen_msg.get(mid)) is not None:
                deltas = tuple(max(0, c - p) for c, p in zip(cur, prev))
                self._seen_msg[mid] = tuple(max(c, p) for c, p in zip(cur, prev))  # type: ignore[assignment]
            else:
                deltas = cur
                if mid is not None:
                    self._seen_msg[mid] = cur
            for i in range(4):
                self._pending[i] += deltas[i]
            self._latest_ctx = inp + cr + cw


def _connect_and_hello(socket_path: str, hello: dict, timeout: float = 5.0) -> tuple[socket.socket, dict]:
    if trace := trace_id():
        hello = {**hello, "trace": trace}
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(socket_path)
        sock.sendall(encode_message(hello))
        buf = bytearray()
        while b"\n" not in buf and len(buf) < 65_536:
            chunk = sock.recv(4096)
            if not chunk:
                raise OSError("server closed connection during hello")
            buf.extend(chunk)
        nl = buf.find(b"\n")
        if nl == -1:
            raise OSError("incomplete hello response")
        reply = json.loads(bytes(buf[:nl]).decode("utf-8"))
        if not isinstance(reply, dict):
            raise OSError("invalid hello response")
        sock.settimeout(None)
        return sock, reply
    except BaseException:
        sock.close()
        raise


def _pump_lines(sock: socket.socket, stop: threading.Event, on_line: Callable[[bytes], None]) -> None:
    buf = bytearray()
    try:
        while not stop.is_set() and (chunk := sock.recv(65_536)):
            buf.extend(chunk)
            while (nl := buf.find(b"\n")) != -1:
                line = bytes(buf[: nl + 1])
                del buf[: nl + 1]
                on_line(line)
    except OSError:
        pass


def _find_join_ticket(
    fleet_name: str, code: str, home: str | os.PathLike[str] | None = None, socket_path: str | os.PathLike[str] | None = None
) -> tuple[str, str]:
    if not valid_code(code):
        raise TicketError("invalid join code format")
    for fdir in candidate_fleet_dirs(fleet_name, home=home, socket_path=socket_path):
        try:
            return fdir, read_join_code(fdir, code)
        except FileNotFoundError:
            continue
    raise FileNotFoundError(f"join code not found: {code}")


class _RelayIO:
    def __init__(self, stdin: BinaryIO | None = None, stdout: BinaryIO | None = None) -> None:
        self._stdin = stdin if stdin is not None else sys.stdin.buffer
        self._stdout = stdout if stdout is not None else sys.stdout.buffer
        self._out_lock = threading.Lock()
        self._sock_lock = threading.Lock()
        self.sock: socket.socket | None = None
        self._pending_lock = threading.Lock()
        self._pending: set[object] = set()
        self.pending_empty = threading.Event()
        self.pending_empty.set()
        self.stdin_eof = threading.Event()
        self.stop = threading.Event()
        self.events: queue.Queue[tuple[str, bytes | None]] = queue.Queue()

    def write_stdout(self, raw: bytes) -> None:
        with self._out_lock:
            self._stdout.write(raw)
            self._stdout.flush()

    def write_json(self, msg: dict) -> None:
        self.write_stdout(encode_message(msg))

    def track_outgoing(self, raw: bytes) -> None:
        try:
            msg = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):  # a line of 100,000 '[' is bad JSON, not a crash
            return
        if not isinstance(msg, dict):
            return
        if msg.get("method") == "notifications/cancelled":
            params = msg.get("params")
            if isinstance(params, dict) and "requestId" in params:
                self._clear_pending(params["requestId"])
        elif "id" in msg:
            with self._pending_lock:
                self._pending.add(msg["id"])
                self.pending_empty.clear()

    def _clear_pending(self, req_id: object) -> None:
        with self._pending_lock:
            self._pending.discard(req_id)
            if not self._pending:
                self.pending_empty.set()

    def forward_incoming(self, line: bytes) -> None:
        try:
            msg = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):  # a line of 100,000 '[' is bad JSON, not a crash
            msg = None
        if isinstance(msg, dict) and "id" in msg:
            self._clear_pending(msg["id"])
        self.write_stdout(line)

    def start_stdin_reader(self) -> None:
        def reader() -> None:
            try:
                while not self.stop.is_set() and (line := self._stdin.readline()):
                    self.events.put(("line", line))
            except OSError:
                pass
            finally:
                self.stdin_eof.set()
                self.events.put(("eof", None))

        threading.Thread(target=reader, name="tz-relay-stdin", daemon=True).start()

    def close_sock(self) -> None:
        with self._sock_lock:
            sock, self.sock = self.sock, None
        if sock is not None:
            for fn in (lambda: sock.shutdown(socket.SHUT_RDWR), sock.close):
                try:
                    fn()
                except OSError:
                    pass


def run_ticket_relay(
    socket_path: str | os.PathLike[str],
    ticket_file: str | os.PathLike[str],
    *,
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
) -> int:
    try:
        ticket = read_secret_file(os.path.abspath(os.fspath(ticket_file)))
        sock, reply = _connect_and_hello(os.path.abspath(os.fspath(socket_path)), {"tz": 2, "ticket": ticket, "harness": detect_harness()})
    except (FileNotFoundError, TicketError, OSError):
        return 1
    if not reply.get("ok"):
        sock.close()
        return 1

    io_bus = _RelayIO(stdin=stdin, stdout=stdout)
    io_bus.sock = sock

    def sock_reader() -> None:
        _pump_lines(sock, io_bus.stop, io_bus.forward_incoming)
        io_bus.stop.set()
        io_bus.events.put(("closed", None))

    rt = threading.Thread(target=sock_reader, name="tz-ticket-sock", daemon=True)
    rt.start()
    io_bus.start_stdin_reader()
    try:
        while True:
            kind, data = io_bus.events.get()
            if kind == "closed":
                return 0
            if kind == "eof":
                io_bus.pending_empty.wait(timeout=5.0)
                return 0
            if kind == "line" and data:
                line = data if data.endswith(b"\n") else data + b"\n"
                io_bus.track_outgoing(line)
                try:
                    sock.sendall(line)
                except OSError:
                    return 0
    finally:
        io_bus.stop.set()
        io_bus.close_sock()
        rt.join(timeout=2.0)


def run_join_relay(
    fleet_name: str,
    home: str | os.PathLike[str] | None = None,
    socket_path: str | os.PathLike[str] | None = None,
    *,
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
    tail_interval: float = 2.0,
    profile: str = "core",
) -> int:
    """Stdio MCP relay supporting pre-join local MCP, `join(code)`, auto-reconnect, and usage tailing.

    `profile` picks what tools/list shows before a join: `core` (five verbs) or `full` (every local tool).
    """
    listed = PROFILE_TOOLS[profile]
    io_bus = _RelayIO(stdin=stdin, stdout=stdout)
    connected, replaced = threading.Event(), threading.Event()
    exit_code = 0
    ticket: str | None = None
    seat_id: str | None = None
    agent_name: str | None = None
    client_name: str | None = None
    seat_file: str | None = None  # the joined seat, for the five verbs this process runs itself
    joined_role: str | None = None
    resolved_sock = os.path.abspath(os.fspath(socket_path)) if socket_path is not None else None
    tailer: TranscriptTailer | None = None
    sock_thread: threading.Thread | None = None

    def stop_with(code: int, *, was_replaced: bool = False) -> None:
        nonlocal exit_code
        exit_code = code
        if was_replaced:
            replaced.set()
        io_bus.stop.set()
        connected.clear()
        io_bus.close_sock()
        io_bus.events.put(("stop", None))

    def socket_loop() -> None:
        assert ticket is not None and seat_id is not None and resolved_sock is not None
        delay = BACKOFF_START
        while not io_bus.stop.is_set():
            with io_bus._sock_lock:
                sock = io_bus.sock
            if sock is not None:
                _pump_lines(sock, io_bus.stop, io_bus.forward_incoming)
                connected.clear()
                io_bus.close_sock()
                if io_bus.stop.is_set():
                    return
            while not io_bus.stop.is_set():
                try:
                    new_sock, reply = _connect_and_hello(resolved_sock, {"tz": 2, "ticket": ticket, "seat": seat_id}, timeout=2.0)
                except OSError:
                    if io_bus.stdin_eof.is_set():
                        stop_with(0)
                        return
                    io_bus.stop.wait(delay)
                    delay = min(delay * 2.0, BACKOFF_MAX)
                    continue
                if reply.get("ok") is True:
                    with io_bus._sock_lock:
                        io_bus.sock = new_sock
                    delay = BACKOFF_START
                    connected.set()
                    break
                new_sock.close()
                if reply.get("end") == "replaced":
                    stop_with(2, was_replaced=True)
                    return
                if reply.get("end") in ("gone", "denied"):
                    stop_with(1)
                    return
                io_bus.stop.wait(delay)
                delay = min(delay * 2.0, BACKOFF_MAX)

    def send_to_server(raw: bytes) -> bool:
        while not io_bus.stop.is_set() and not replaced.is_set():
            if not connected.wait(timeout=0.05):
                continue
            with io_bus._sock_lock:
                sock = io_bus.sock
            if sock is None:
                continue
            try:
                sock.sendall(raw)
                return True
            except OSError:
                connected.clear()
                io_bus.close_sock()
        return False

    def handle_pre_join(raw: bytes) -> None:
        nonlocal ticket, seat_id, agent_name, resolved_sock, tailer, sock_thread, client_name, seat_file, joined_role
        try:
            msg = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):  # a line of 100,000 '[' is bad JSON, not a crash
            io_bus.write_json(jsonrpc_error(None, -32700, "parse error"))
            return
        if not isinstance(msg, dict) or not isinstance(msg.get("method"), str):
            if isinstance(msg, dict) and "id" in msg:
                io_bus.write_json(jsonrpc_error(msg["id"], -32600, "invalid request"))
            elif not isinstance(msg, dict):
                io_bus.write_json(jsonrpc_error(None, -32600, "invalid request"))
            return
        method, has_id, req_id = msg["method"], ("id" in msg), msg.get("id")
        if method.startswith("notifications/") or not has_id:
            return
        if method == "initialize":
            info = msg.get("params", {}).get("clientInfo") if isinstance(msg.get("params"), dict) else None
            client_name = info.get("name") if isinstance(info, dict) else None
            io_bus.write_json(jsonrpc_result(req_id, {"protocolVersion": PROTOCOL_VERSION, "capabilities": CAPABILITIES, "serverInfo": SERVER_INFO}))
            return
        if method == "ping":
            io_bus.write_json(jsonrpc_result(req_id, {}))
            return
        if method == "tools/list":
            io_bus.write_json(jsonrpc_result(req_id, {"tools": listed}))
            return
        if method != "tools/call":
            io_bus.write_json(jsonrpc_error(req_id, -32601, f"method not found: {method}"))
            return

        def refuse(reason: str) -> None:
            io_bus.write_json(jsonrpc_result(req_id, mcp_tool_reply({"refused": reason}, is_error=True)))

        params = msg.get("params")
        if not isinstance(params, dict) or not isinstance(params.get("name"), str):
            io_bus.write_json(jsonrpc_error(req_id, -32602, "invalid tools/call params"))
            return
        args = {} if params.get("arguments") is None else params["arguments"]
        if not isinstance(args, dict):
            io_bus.write_json(jsonrpc_error(req_id, -32602, "arguments must be an object"))
            return
        # Codex starts an MCP server without its thread id and sends the id with each call. Its hooks and shell go by that
        # id, so without it an agent's MCP calls would be another seat, and its own claim would stop its own edit.
        meta = params.get("_meta")
        thread = meta.get("threadId") if client_name == "codex-mcp-client" and isinstance(meta, dict) else None
        if isinstance(thread, str) and thread:
            os.environ["CODEX_THREAD_ID"] = thread  # calls run one at a time, and one server can serve several threads
        name = params["name"]
        if name not in LOCAL_NAMES:
            io_bus.write_json(jsonrpc_error(req_id, -32602, f"unknown tool: {name}"))
            return
        if detect_harness(client_name, {}) == "cursor":  # by the client's own name, not a Cursor shell's environment: Cursor starts the server only once the person approved it
            from ..cli.claude_trust import mark_ran

            mark_ran(fleet_name, os.fspath(home) if home is not None else None, "cursor")
        if name != "join":
            home_s = os.fspath(home) if home is not None else None
            result = with_news(name, args, day0_call(name, args, fleet_name, home_s), fleet_name, home_s) if name in DAY0_NAMES else local_call(name, args, fleet_name, home_s, resolved_sock)
            io_bus.write_json(jsonrpc_result(req_id, result))
            return
        code = args.get("code")
        if not isinstance(code, str) or not valid_code(code):
            refuse("invalid join code format")
            return
        try:
            fdir, found_ticket = _find_join_ticket(fleet_name, code, home=home, socket_path=resolved_sock)
        except FileNotFoundError:
            refuse("unknown join code")
            return
        except TicketError as err:
            refuse(str(err))
            return

        target_sock = resolved_sock or _face_sock(fdir)
        session_id = _session_id()  # the same id the CLI verbs in this session key their seat files by
        tpath = resolve_transcript_path()
        hello: dict[str, object] = {"tz": 2, "ticket": found_ticket, "keep": True, "harness": detect_harness(client_name)}
        if session_id:
            hello["session"] = session_id
        if tpath:
            hello["transcript"] = tpath
        try:
            new_sock, reply = _connect_and_hello(target_sock, hello, timeout=5.0)
        except OSError:
            refuse("fleet stand is not reachable")
            return
        if not reply.get("ok"):
            new_sock.close()
            refuse(str(reply.get("error") or "join refused"))
            return

        ticket, seat_id, agent_name, resolved_sock = found_ticket, str(reply["seat"]), str(reply["agent"]), target_sock
        if session_id:  # let this session's hook and peek name the seat: the daemon wants its ticket
            try:
                _save_cli_seat(_mcp_ticket_path(fleet_name, session_id), {"fleet": fleet_name, "agent": agent_name, "session": session_id, "ticket": ticket, "pid": os.getpid()})
            except OSError:
                pass
        path, joined_role = _tmp_file("cli", fleet_name, f"relay-{os.getpid()}-{seat_id}"), (str(reply["role"]) if reply.get("role") else None)
        try:  # brief, claim, put, get and done run in this process: they act as the joined seat, not a local one. The pid keeps the sweep off it
            _save_cli_seat(path, {"fleet": fleet_name, "seat": seat_id, "agent": agent_name, "role": joined_role, "ticket": ticket, "pid": os.getpid()})
            seat_file = path
        except OSError:
            pass  # those five are refused below rather than run as another seat
        with io_bus._sock_lock:
            io_bus.sock = new_sock
        connected.set()
        sock_thread = threading.Thread(target=socket_loop, name=f"tz-join-sock-{seat_id}", daemon=True)
        sock_thread.start()
        if tpath or os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("TZ_TRANSCRIPT_PATH"):  # a Claude transcript is named by Claude's id, whatever the seat's session is
            tailer = TranscriptTailer(resolved_sock, seat_id, ticket, transcript_path=tpath, interval=tail_interval)
            tailer.start()
        io_bus.write_json(
            jsonrpc_result(req_id, mcp_tool_reply({"ok": {"seat": seat_id, "agent": agent_name, "role": reply.get("role"), "fleet": fleet_name}}, is_error=False))
        )

    io_bus.start_stdin_reader()
    def on_sigterm(signum: int, _frame: object) -> None:
        """Take the seat file away, then die of SIGTERM as before. Unwinding instead aborts: a thread holds stdin."""
        if seat_file is not None:
            with contextlib.suppress(OSError):
                os.unlink(seat_file)
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    on_term = signal.signal(signal.SIGTERM, on_sigterm) if threading.current_thread() is threading.main_thread() else None
    try:
        while True:
            kind, data = io_bus.events.get()
            if kind == "stop":
                return exit_code
            if kind == "eof":
                if seat_id is not None and not replaced.is_set():
                    io_bus.pending_empty.wait(timeout=5.0)
                return exit_code
            if kind == "line" and data:
                line = data if data.endswith(b"\n") else data + b"\n"
                if seat_id is None:
                    handle_pre_join(line)
                    continue
                try:
                    parsed = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, ValueError, RecursionError):  # a line of 100,000 '[' is bad JSON, not a crash
                    parsed = None
                if (
                    isinstance(parsed, dict)
                    and parsed.get("method") == "tools/call"
                    and isinstance(parsed.get("params"), dict)
                    and parsed["params"].get("name") in DAY0_NAMES
                    and "id" in parsed
                ):
                    a = parsed["params"].get("arguments")
                    home_s = os.fspath(home) if home is not None else None
                    pin = (seat_file or "", ticket or "", agent_name or "?", joined_role)  # never fall back to a local seat: that splits the agent in two and skips its role's rights
                    result = day0_call(parsed["params"]["name"], a or {}, fleet_name, home_s, pin) if isinstance(a, dict) or a is None else None
                    io_bus.write_json(jsonrpc_result(parsed["id"], result) if result else jsonrpc_error(parsed["id"], -32602, "arguments must be an object"))
                    continue
                if (
                    isinstance(parsed, dict)
                    and parsed.get("method") == "tools/call"
                    and isinstance(parsed.get("params"), dict)
                    and parsed["params"].get("name") == "join"
                    and "id" in parsed
                ):
                    io_bus.write_json(
                        jsonrpc_result(parsed["id"], mcp_tool_reply({"refused": f"already joined as {agent_name} ({seat_id})"}, is_error=True))
                    )
                    continue
                io_bus.track_outgoing(line)
                if not send_to_server(line):
                    return exit_code
    finally:
        io_bus.stop.set()
        if tailer is not None:
            tailer.stop()
        io_bus.close_sock()
        if sock_thread is not None:
            sock_thread.join(timeout=2.0)
        if seat_file is not None:
            with contextlib.suppress(OSError):
                os.unlink(seat_file)
        if on_term is not None:
            signal.signal(signal.SIGTERM, on_term)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tz-relay", description="Thinkzero v2 MCP stdio relay")
    p.add_argument("--fleet", help="Fleet name (join-code mode)")
    p.add_argument("--home", help="Parent fleet home directory")
    p.add_argument("--socket", help="Explicit Unix socket path")
    p.add_argument("--ticket", help="Ticket file path (ticket mode)")
    args = p.parse_args(argv)
    if args.ticket:
        if not args.socket:
            p.error("--ticket requires --socket")
        return run_ticket_relay(args.socket, args.ticket)
    from ..daemon.autostart import resolve_repo_fleet

    return run_join_relay(resolve_repo_fleet(fleet=args.fleet)[0], home=args.home, socket_path=args.socket)


if __name__ == "__main__":
    raise SystemExit(main())

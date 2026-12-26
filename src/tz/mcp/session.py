"""Ultra-fast JSON-RPC 2.0 MCP session (`2025-06-18`) for Thinkzero v2."""

from __future__ import annotations

import json
import threading
from typing import Callable

from .. import __version__
from ..core.types import SYSTEM_NAMES, valid_name
from ..daemon.auth import MAX_MCP_TTL, TicketError, make_invite
from ..ui.text import safe_json

PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "tz", "version": __version__}

INVITE_TOOL = {
    "name": "invite",
    "description": "Mint a join code for a new agent name to join this fleet (captain only).",
    "inputSchema": {
        "type": "object",
        "properties": {
            "agent": {"type": "string", "description": "New agent name (not joined or preconfigured)."},
            "role": {"type": ["string", "null"], "description": "Optional role name."},
            "ttl": {"type": ["integer", "number", "null"], "description": "Lifetime in seconds (capped at 30d)."},
        },
        "required": ["agent"],
        "additionalProperties": False,
    },
}

JOIN_TOOL = {
    "name": "join",
    "description": "Join the fleet using a join code minted by `tz invite`.",
    "inputSchema": {
        "type": "object",
        "properties": {"code": {"type": "string", "description": "Join code (xxxx-xxxx-xxxx)."}},
        "required": ["code"],
        "additionalProperties": False,
    },
}


def jsonrpc_result(req_id: object, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def jsonrpc_error(req_id: object, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def encode_message(msg: dict) -> bytes:
    return (json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


VIEW_TOOLS = frozenset({"find", "read", "tasks", "agents", "room", "resources"})  # replies that show shared state keep their `at` stamp


def strip_private_fields(payload: dict, tool: str | None = None) -> dict:
    """Drop what the host must not see or pay for. `at` ("seq:head") stays only on a view, so every other reply stays small."""
    out = {k: v for k, v in payload.items() if k not in ("cursor", "token") and (k != "at" or tool in VIEW_TOOLS)}
    if isinstance(out.get("ok"), dict) and ("token" in out["ok"] or "cursor" in out["ok"]):
        out["ok"] = {k: v for k, v in out["ok"].items() if k not in ("cursor", "token")}
    return out


def mcp_tool_reply(payload: dict, *, is_error: bool | None = None, tool: str | None = None) -> dict:
    visible = strip_private_fields(payload, tool)
    err = ("refused" in visible) if is_error is None else is_error
    return {
        "content": [{"type": "text", "text": safe_json(visible, separators=(",", ":"))}],
        "isError": err,
    }


def _collect_strings(obj: object, out: set[str]) -> None:
    if isinstance(obj, str):
        out.add(obj)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str):
                out.add(k)
            _collect_strings(v, out)
    elif isinstance(obj, (list, tuple, set, frozenset)):
        for item in obj:
            _collect_strings(item, out)


def _invite_blocked_reason(state: object, agent: str) -> str | None:
    if state is None:
        return None
    agents_fn = getattr(state, "agents", None)
    if callable(agents_fn):
        joined = {a if isinstance(a, str) else a.get("name") for a in agents_fn() if isinstance(a, (str, dict))}
        if agent in joined:
            return f"agent {agent!r} has already joined"
    rights_fn = getattr(state, "rights", None)
    if callable(rights_fn) and rights_fn(agent):
        return f"agent {agent!r} is configured in rights"
    for attr in ("_rights", "rights_map", "configured_rights"):
        raw = getattr(state, attr, None)
        if isinstance(raw, dict) and agent in raw:
            return f"agent {agent!r} is configured in rights"
    boards_fn = getattr(state, "boards", None)
    if callable(boards_fn):
        names: set[str] = set()
        _collect_strings(boards_fn(), names)
        if agent in names:
            return f"agent {agent!r} is configured in boards"
    return None


class McpSession:
    """Per-connection MCP JSON-RPC 2.0 session with cancel-safe cursor advancement."""

    def __init__(
        self,
        fleet: object,
        fleet_dir: str,
        agent: str,
        token: str,
        *,
        cursor: dict | None = None,
        on_cursor: Callable[[dict], None] | None = None,
        handing: threading.Lock | None = None,
    ) -> None:
        self.fleet = fleet
        self.fleet_dir = fleet_dir
        self.agent = agent
        self.token = token
        self.cursor: dict | None = dict(cursor) if isinstance(cursor, dict) else None
        self._on_cursor = on_cursor
        self._handing = handing if handing is not None else threading.Lock()  # the seat's next connection waits on it (Server._handed)
        self._lock = threading.Lock()
        self._active: set[object] = set()
        self._cancelled: set[object] = set()

    def _has_steer(self) -> bool:
        rights_fn = getattr(getattr(self.fleet, "state", None), "rights", None)
        return callable(rights_fn) and ("steer" in rights_fn(self.agent))

    def mark_active(self, req_id: object) -> None:
        with self._lock:
            self._active.add(req_id)

    def cancel(self, req_id: object) -> None:
        with self._lock:
            if req_id in self._active:
                self._cancelled.add(req_id)

    def handle_control(self, msg: dict) -> dict | None:
        method = msg.get("method")
        has_id, req_id = ("id" in msg), msg.get("id")
        if not isinstance(method, str):
            return jsonrpc_error(req_id, -32600, "invalid request") if has_id else None
        if method == "notifications/cancelled":
            params = msg.get("params")
            if isinstance(params, dict) and "requestId" in params:
                self.cancel(params["requestId"])
            return None
        if method.startswith("notifications/") or not has_id:
            return None
        if method == "initialize":
            return jsonrpc_result(req_id, {"protocolVersion": PROTOCOL_VERSION, "capabilities": {"tools": {}}, "serverInfo": SERVER_INFO})
        if method == "ping":
            return jsonrpc_result(req_id, {})
        if method == "tools/list":
            try:
                return jsonrpc_result(req_id, {"tools": self._list_tools()})
            except Exception:
                return jsonrpc_error(req_id, -32603, "internal error listing tools")
        return jsonrpc_error(req_id, -32601, f"method not found: {method}")

    def _list_tools(self) -> list[dict]:
        tools = [
            {"name": t["name"], "description": t.get("description", ""), "inputSchema": t.get("schema", {"type": "object", "properties": {}})}
            for t in self.fleet.tools(self.token)
        ]
        if self._has_steer() and all(t["name"] != "invite" for t in tools):
            tools.append(INVITE_TOOL)
        return tools

    def _handle_invite(self, arguments: dict) -> dict:
        if (check := getattr(self.fleet, "member_check", None)) is not None and (why := check(self.agent, "invite", arguments)):
            return {"refused": why}  # a member machine's seat mints no join code: its invite says what it may do
        if not self._has_steer():
            return {"refused": "invite requires steer right"}
        if unknown := set(arguments.keys()) - {"agent", "role", "ttl"}:
            return {"refused": f"unexpected invite argument(s): {', '.join(sorted(unknown))}"}
        agent, role, ttl = arguments.get("agent"), arguments.get("role"), arguments.get("ttl")
        if not valid_name(agent) or agent in SYSTEM_NAMES:
            return {"refused": f"invalid agent name: {agent!r}"}
        if role is not None and not valid_name(role):
            return {"refused": f"invalid role name: {role!r}"}
        if reason := _invite_blocked_reason(getattr(self.fleet, "state", None), agent):
            return {"refused": reason}
        try:
            info = make_invite(self.fleet_dir, self.fleet.name, agent, role=role, ttl=MAX_MCP_TTL if ttl is None else ttl, max_ttl=MAX_MCP_TTL)
        except TicketError as err:
            return {"refused": str(err)}
        return {"ok": info}

    def execute_tool_call(self, msg: dict, write_reply: Callable[[dict], None]) -> None:
        if "id" not in msg:
            return
        req_id = msg["id"]
        with self._lock:
            if req_id in self._cancelled:
                self._cancelled.discard(req_id)
                self._active.discard(req_id)
                return

        reply, next_cur = self._dispatch_tool(req_id, msg.get("params"))
        with self._handing:
            with self._lock:
                if req_id in self._cancelled:
                    self._cancelled.discard(req_id)
                    self._active.discard(req_id)
                    return
                try:
                    write_reply(reply)
                finally:
                    self._active.discard(req_id)
                if next_cur is not None:
                    self.cursor = next_cur
                    cb = self._on_cursor
                else:
                    cb = None
            if cb is not None and next_cur is not None:
                cb(next_cur)

    def _dispatch_tool(self, req_id: object, params: object) -> tuple[dict, dict | None]:
        if not isinstance(params, dict) or not isinstance(params.get("name"), str):
            return jsonrpc_error(req_id, -32602, "invalid tools/call params"), None
        arguments = {} if params.get("arguments") is None else params["arguments"]
        if not isinstance(arguments, dict):
            return jsonrpc_error(req_id, -32602, "arguments must be an object"), None
        if "cursor" in arguments:
            return jsonrpc_result(req_id, mcp_tool_reply({"refused": "cursor is managed by the server"}, is_error=True)), None

        tool_name = params["name"]
        try:
            known = {t["name"] for t in self.fleet.tools(self.token)} | {INVITE_TOOL["name"]}
        except Exception:
            known = None
        if known is not None and tool_name not in known:
            return jsonrpc_error(req_id, -32602, f"unknown tool: {tool_name}"), None
        if tool_name == "invite":
            return jsonrpc_result(req_id, mcp_tool_reply(self._handle_invite(arguments))), None

        with self._lock:
            cur = dict(self.cursor) if self.cursor is not None else None
        call_args = dict(arguments)
        if cur is not None:
            call_args["cursor"] = cur
        try:
            result = self.fleet.call(self.token, tool_name, call_args)
        except Exception as err:
            if type(err).__name__ == "Refused":
                return jsonrpc_result(req_id, mcp_tool_reply({"refused": str(err)}, is_error=True)), None
            return jsonrpc_error(req_id, -32603, "internal tool error"), None
        if not isinstance(result, dict):
            return jsonrpc_error(req_id, -32603, "invalid tool result"), None
        nc = result.get("cursor")
        return jsonrpc_result(req_id, mcp_tool_reply(result, tool=tool_name)), (dict(nc) if isinstance(nc, dict) else None)

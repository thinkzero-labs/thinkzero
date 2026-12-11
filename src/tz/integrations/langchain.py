"""1-line LangChain / LangGraph / CrewAI / AutoGen / OpenAI / Anthropic toolkit for Thinkzero v2."""

from __future__ import annotations

import copy
import json
import os
import tempfile
from typing import Any, Callable, Iterable

from ..core import Fleet, Seat
from ..cli.client import call_cli
from ..daemon.auth import find_fleet_dir, make_invite

try:
    from langchain_core.tools import StructuredTool as _StructuredTool  # type: ignore[import-not-found]

    HAS_LANGCHAIN = True
except ImportError:
    _StructuredTool = None
    HAS_LANGCHAIN = False

DEFAULT_TOOLS: tuple[str, ...] = ("take", "find", "read", "note", "publish", "send", "recv", "finish", "tasks")

_S, _I, _N, _B, _SL = {"type": "string"}, {"type": "integer"}, {"type": "number"}, {"type": "boolean"}, {"type": "array", "items": {"type": "string"}}


def _spec(desc: str, props: dict[str, Any] | None = None, req: tuple[str, ...] = ()) -> dict[str, Any]:
    return {"description": desc, "schema": {"type": "object", "properties": props or {}, "required": list(req)}}


_TOOL_DEFS: dict[str, dict[str, Any]] = {
    "take": _spec("Claim the next ready task for this agent or role pool."),
    "find": _spec("Search claims, tasks, messages, commits, and checks.", {"query": _S, "kind": _S, "key": _S, "about": _S, "agent": _S, "status": _S, "since": _I, "limit": _I}),
    "read": _spec("Read a fleet item or slice a stashed value blob by `tz://` address.", {"address": _S, "offset": _I, "limit": _I}, ("address",)),
    "note": _spec("Update task status and declare live read/write file footprints.", {"text": _S, "task": _S, "reads": _SL, "writes": _SL, "sha": _S}, ("text",)),
    "publish": _spec("Publish or replace a keyed/CAS claim on the shared world state.", {"claim": {"type": "object"}, "board": _S, "key": _S, "about": _SL, "if_seq": _I}, ("claim",)),
    "send": _spec("Send a message to an agent, role, task, or #board.", {"to": _S, "body": _S, "re": _S, "ask": _B, "wake": _B, "key": _S, "expires": _N}, ("to", "body")),
    "recv": _spec("Receive the next unread message.", {"board": _S, "wait": _N}),
    "finish": _spec("Complete the current or specified task.", {"result": _S, "task": _S, "artifacts": _SL, "sha": _S}, ("result",)),
    "tasks": _spec("List compact task rows.", {"all": _B, "agent": _S, "status": _S}),
}


def _clean_args(tool_name: str, raw: dict[str, Any]) -> dict[str, Any]:
    req = set(_TOOL_DEFS.get(tool_name, {}).get("schema", {}).get("required", ()))
    return {k: v for k, v in raw.items() if v is not None or k in req}


def _openai_schema(name: str, desc: str, schema: dict[str, Any]) -> dict[str, Any]:
    return {"type": "function", "function": {"name": name, "description": desc, "parameters": copy.deepcopy(schema)}}


def _anthropic_schema(name: str, desc: str, schema: dict[str, Any]) -> dict[str, Any]:
    return {"name": name, "description": desc, "input_schema": copy.deepcopy(schema)}


class TzTool:
    """Zero-dependency callable tool compatible with LangGraph, OpenAI, Anthropic, CrewAI, and AutoGen."""

    def __init__(self, name: str, description: str, args_schema: dict[str, Any], func: Callable[..., dict[str, Any]]) -> None:
        self.name, self.description, self.args_schema, self._func = name, description, copy.deepcopy(args_schema), func

    def invoke(self, input: dict[str, Any] | str | None = None, config: Any = None, **kwargs: Any) -> dict[str, Any]:
        del config
        payload: dict[str, Any] = {}
        if isinstance(input, str):
            parsed = json.loads(input) if input.strip() else {}
            if not isinstance(parsed, dict):
                raise ValueError(f"tool {self.name!r} expects a JSON object input")
            payload.update(parsed)
        elif isinstance(input, dict):
            payload.update(input)
        elif input is not None:
            raise TypeError(f"tool {self.name!r} input must be a dict, JSON string, or None")
        payload.update(kwargs)
        return self._func(**payload)

    def __call__(self, **kwargs: Any) -> dict[str, Any]:
        return self._func(**kwargs)

    def to_openai_tool(self) -> dict[str, Any]:
        return _openai_schema(self.name, self.description, self.args_schema)

    def to_anthropic_tool(self) -> dict[str, Any]:
        return _anthropic_schema(self.name, self.description, self.args_schema)

    def __repr__(self) -> str:
        return f"TzTool(name={self.name!r})"


def _make_typed_fn(tool_name: str, dispatch: Callable[[str, dict[str, Any]], dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """Build a typed callable so `langchain_core.tools.StructuredTool.from_function` infers clean schemas."""
    def take() -> dict[str, Any]: return dispatch("take", {})
    def find(query: str | None = None, kind: str | None = None, key: str | None = None, about: Any = None, agent: str | None = None, status: str | None = None, since: int | None = None, limit: int | None = None) -> dict[str, Any]:
        return dispatch("find", {"query": query, "kind": kind, "key": key, "about": about, "agent": agent, "status": status, "since": since, "limit": limit})
    def read(address: str, offset: int | None = None, limit: int | None = None) -> dict[str, Any]:
        return dispatch("read", {"address": address, "offset": offset, "limit": limit})
    def note(text: Any, task: str | None = None, reads: list[str] | None = None, writes: list[str] | None = None, sha: str | None = None) -> dict[str, Any]:
        return dispatch("note", {"text": text, "task": task, "reads": reads, "writes": writes, "sha": sha})
    def publish(claim: dict[str, Any], board: str | None = None, key: str | None = None, about: list[str] | None = None, if_seq: int | None = None) -> dict[str, Any]:
        return dispatch("publish", {"claim": claim, "board": board, "key": key, "about": about, "if_seq": if_seq})
    def send(to: str, body: Any, re: str | None = None, ask: bool | None = None, wake: bool | None = None, key: str | None = None, expires: float | None = None) -> dict[str, Any]:
        return dispatch("send", {"to": to, "body": body, "re": re, "ask": ask, "wake": wake, "key": key, "expires": expires})
    def recv(board: str | None = None, wait: float | None = None) -> dict[str, Any]:
        return dispatch("recv", {"board": board, "wait": wait})
    def finish(result: Any, task: str | None = None, artifacts: list[str] | None = None, sha: str | None = None) -> dict[str, Any]:
        return dispatch("finish", {"result": result, "task": task, "artifacts": artifacts, "sha": sha})
    def tasks(all: bool | None = None, agent: str | None = None, status: str | None = None) -> dict[str, Any]:
        return dispatch("tasks", {"all": all, "agent": agent, "status": status})

    table = {"take": take, "find": find, "read": read, "note": note, "publish": publish, "send": send, "recv": recv, "finish": finish, "tasks": tasks}
    if tool_name in table:
        return table[tool_name]
    def generic(**kwargs: Any) -> dict[str, Any]:
        return dispatch(tool_name, kwargs)
    generic.__name__ = tool_name
    return generic


def _wrap_structured_tool(st_cls: Any, name: str, desc: str, schema: dict[str, Any], func: Callable[..., dict[str, Any]]) -> Any:
    tool = st_cls.from_function(func=func, name=name, description=desc)
    for attr, fn in (("to_openai_tool", lambda: _openai_schema(name, desc, schema)), ("to_anthropic_tool", lambda: _anthropic_schema(name, desc, schema))):
        if not hasattr(tool, attr):
            try:
                object.__setattr__(tool, attr, fn)
            except Exception:
                pass
    return tool


class TzToolkit:
    """1-line toolkit attaching to either an in-process `Fleet` or a running local `tz` daemon."""

    def __init__(
        self, fleet: Fleet | str, agent: str, *, role: str | None = None, home: str | None = None,
        tools: Iterable[str] | None = None, code: str | None = None, ticket_file: str | None = None,
        socket_path: str | None = None, seat_file: str | None = None, timeout: float = 30.0, prefix: str = "",
    ) -> None:
        self.agent, self.role, self.home, self.prefix = agent, role, home, prefix
        self._timeout, self._tool_names = float(timeout), tuple(DEFAULT_TOOLS if tools is None else tools)
        self._fleet_obj: Fleet | None = None
        self._seat: Seat | None = None
        self._socket_path, self._ticket_file, self._pending_code, self._seat_file = socket_path, ticket_file, code, seat_file
        self._own_seat_tmp: tempfile.TemporaryDirectory[str] | None = None

        if isinstance(fleet, str):
            self._fleet_name = fleet
            if self._seat_file is None:
                self._own_seat_tmp = tempfile.TemporaryDirectory(dir="/tmp" if os.path.isdir("/tmp") else None, prefix="tztk-")
                self._seat_file = os.path.join(self._own_seat_tmp.name, f"{agent}.json")
            if not any((self._pending_code, self._ticket_file, os.environ.get("TZ_TICKET_FILE"), os.environ.get("TZ_JOIN_CODE"))) and not (self._seat_file and os.path.isfile(self._seat_file)):
                fdir = find_fleet_dir(fleet, home=home, socket_path=socket_path, prefer=("sock", "joins"))
                if os.path.isfile(os.path.join(fdir, "face", "key")):
                    self._pending_code = make_invite(fdir, fleet, agent, role=role)["code"]
        else:
            self._fleet_obj, self._fleet_name = fleet, fleet.name
            self._seat = fleet.join(agent, role=role)

    def __enter__(self) -> TzToolkit:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._fleet_obj is not None and self._seat is not None:
            try:
                self._fleet_obj.gone(self._seat.id, "exit")
            except Exception:
                pass
            self._seat = None
        if self._own_seat_tmp is not None:
            self._own_seat_tmp.cleanup()
            self._own_seat_tmp = None

    def _call(self, tool_name: str, raw_args: dict[str, Any]) -> dict[str, Any]:
        args = _clean_args(tool_name, raw_args)
        if self._fleet_obj is not None:
            if self._seat is None:
                self._seat = self._fleet_obj.join(self.agent, role=self.role)
            return self._fleet_obj.call(self._seat.token, tool_name, args)
        out = call_cli(
            self._fleet_name, [(tool_name, args)], home=self.home, socket_path=self._socket_path,
            code=self._pending_code, ticket_file=self._ticket_file, seat_file=self._seat_file, timeout=self._timeout,
        )
        self._pending_code = None
        return out[0]

    def get_tools(self) -> list[Any]:
        """Return `StructuredTool` instances if `langchain_core` is installed, else `TzTool` objects."""
        out: list[Any] = []
        for tname in self._tool_names:
            meta = _TOOL_DEFS.get(tname)
            if meta is None:
                raise KeyError(f"unknown tz tool {tname!r}")
            pub, desc, schema = f"{self.prefix}{tname}", meta["description"], meta["schema"]
            fn = _make_typed_fn(tname, self._call)
            out.append(_wrap_structured_tool(_StructuredTool, pub, desc, schema, fn) if _StructuredTool is not None else TzTool(pub, desc, schema, fn))
        return out

    def tool(self, name: str) -> Any:
        want = f"{self.prefix}{name}" if self.prefix and not name.startswith(self.prefix) else name
        for t in self.get_tools():
            if t.name == want:
                return t
        raise KeyError(f"tool {name!r} not in toolkit")

    def to_openai_tools(self) -> list[dict[str, Any]]:
        return [t.to_openai_tool() for t in self.get_tools()]

    def to_anthropic_tools(self) -> list[dict[str, Any]]:
        return [t.to_anthropic_tool() for t in self.get_tools()]

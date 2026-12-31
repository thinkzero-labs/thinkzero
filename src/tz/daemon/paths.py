"""Where fleets live on disk."""
from __future__ import annotations

import contextlib
import os
import re
from collections.abc import Iterator, Mapping
from contextvars import ContextVar

from .._home import user_home
from ..core.types import valid_name

LINK_FILE = "link.json"  # in the folder of a fleet joined with an invite. Named here so that asking whether a fleet is one loads no link code


def default_home() -> str:
    """Default directory holding fleet subdirectories (`TZ_FLEET_HOME`, `TZ_HOME`, or `$XDG_STATE_HOME/thinkzero/fleets`)."""
    env = os.environ.get("TZ_FLEET_HOME") or os.environ.get("TZ_HOME")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(user_home(), ".local", "state")
    return os.path.join(base, "thinkzero", "fleets")


def fleet_dir(fleet_name: str, home: str | None = None) -> str:
    """Resolve and validate `<home>/<fleet_name>`."""
    if not valid_name(fleet_name):
        raise ValueError(f"invalid fleet name: {fleet_name!r}")
    root = os.path.abspath(home if home is not None else default_home())
    return os.path.join(root, fleet_name)


def fleet_log_path(fleet_name: str, home: str | None = None) -> str:
    """Resolve `<home>/<fleet_name>/log.jsonl`."""
    return os.path.join(fleet_dir(fleet_name, home), "log.jsonl")


SESSION_VARS = ("TZ_SESSION", "CLAUDE_CODE_SESSION_ID", "CURSOR_CONVERSATION_ID", "HERMES_SESSION_ID", "OPENCODE_SESSION_ID", "QWEN_CODE_SESSION_ID",
                "CRUSH_SESSION_ID", "CODEX_THREAD_ID", "TERM_SESSION_ID")


def session_id(env: Mapping[str, str] | None = None) -> str | None:
    """The id of the harness session this process runs in, or None.

    `TZ_SESSION` lets any harness or adapter name its session. Every harness's own id is ahead of the terminal's: its
    edit hooks are given only that id, so a shell that went by the terminal was another seat than the hook that claimed
    its edits, and two chats of one Cursor window share a terminal id. A harness started inside another one shares the outer id:
    give it `TZ_AGENT` or `TZ_SESSION`.
    """
    env = os.environ if env is None else env
    return next((v.strip() for k in SESSION_VARS if (v := env.get(k)) and v.strip()), None)


_TRACE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*")
_TOLD: ContextVar[str | None] = ContextVar("tz_told_session", default=None)


def clean_trace(value: object) -> str | None:
    """A session id as a record may carry it: plain characters, cut to 120. A path or anything else is left out."""
    return value[:120] if isinstance(value, str) and _TRACE.fullmatch(value) else None


def trace_id(env: Mapping[str, str] | None = None) -> str | None:
    """The harness session that what this process writes comes from, or None. A record keeps it, so whoever reads the
    record can find the conversation behind it. A terminal tab is not a session, so its id is never sent. Pi gives its
    seat's own name as the session, and that points to no conversation either."""
    env = os.environ if env is None else env
    found = clean_trace(_TOLD.get() or session_id({k: v for k, v in env.items() if k != "TERM_SESSION_ID"}))
    return None if found == env.get("TZ_AGENT") else found


def tell_session(value: object) -> None:
    """From here to the end of `own_session`, records name this session: a harness tells its hook the session on stdin,
    and not always in the environment."""
    _TOLD.set(value.strip() if isinstance(value, str) and value.strip() else None)


@contextlib.contextmanager
def own_session() -> Iterator[None]:
    """What `tell_session` says inside is forgotten after."""
    mark = _TOLD.set(None)
    try:
        yield
    finally:
        _TOLD.reset(mark)

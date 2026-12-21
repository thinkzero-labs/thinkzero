"""Where fleets live on disk."""
from __future__ import annotations

import os
from collections.abc import Mapping

from .._home import user_home
from ..core.types import valid_name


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
                "CRUSH_SESSION_ID", "TERM_SESSION_ID", "CODEX_THREAD_ID")


def session_id(env: Mapping[str, str] | None = None) -> str | None:
    """The id of the harness session this process runs in, or None.

    `TZ_SESSION` lets any harness or adapter name its session. The terminal's id stays ahead of the
    Codex thread id, as before 2.1, so a Codex session running in a terminal keeps its seat on upgrade.
    A Cursor chat's id is ahead of the terminal's: two chats of one Cursor window share a terminal id, and
    with no id of their own they were one seat. The ids Hermes, OpenCode, Qwen Code and Crush give their shells are
    ahead of it for the same reason, and so the shell is the seat their edit hooks claim as. A harness started inside another one shares the outer id:
    give it `TZ_AGENT` or `TZ_SESSION`.
    """
    env = os.environ if env is None else env
    return next((v.strip() for k in SESSION_VARS if (v := env.get(k)) and v.strip()), None)

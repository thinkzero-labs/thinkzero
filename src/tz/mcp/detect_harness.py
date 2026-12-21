"""Name the agent harness a seat runs in (claude, codex, pi, cursor or unknown), for the `seat.join` record."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping

_SAFE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,31}")
# Env markers each harness sets in the shells it runs (checked live: Claude Code sets CLAUDECODE=1;
# Codex 0.172 sets CODEX_THREAD_ID and CODEX_SESSION_ID; Codex in the ChatGPT desktop app sets only
# CODEX_SHELL; Pi sets PI_CODING_AGENT=true in setupCli). Cursor's names are read from its CLI bundle
# (2026.07.23), not seen live. Hermes was checked live; OpenCode, Qwen Code, Crush and OpenClaw are read from their source. The older markers come first, so a seat that matched before still does.
_ENV_MARKERS = (("CLAUDECODE", "claude"), ("CODEX_THREAD_ID", "codex"), ("CODEX_SESSION_ID", "codex"), ("CURSOR_AGENT", "cursor"), ("CURSOR_CONVERSATION_ID", "cursor"), ("CODEX_SHELL", "codex"), ("PI_CODING_AGENT", "pi"),
                ("HERMES_SESSION_ID", "hermes"), ("OPENCODE", "opencode"), ("QWEN_CODE", "qwen"), ("CRUSH", "crush"), ("OPENCLAW_SHELL", "openclaw"))


def harness_from_client(name: object) -> str | None:
    """Map an MCP `clientInfo.name` (e.g. `claude-code`, `codex-mcp-client`) to a harness."""
    n = name.strip().lower() if isinstance(name, str) else ""
    if "claude" in n:
        return "claude"
    if "codex" in n:
        return "codex"
    if n == "pi" or n.startswith(("pi-", "pi_")):
        return "pi"
    if "cursor" in n:
        return "cursor"
    return None


def clean_harness(raw: object) -> str:
    """A safe harness label: a known harness by its short name, any other short lowercase token, else `unknown`."""
    s = raw.strip().lower() if isinstance(raw, str) else ""
    return harness_from_client(s) or (s if _SAFE.fullmatch(s) else "unknown")


def detect_harness(client_name: object = None, environ: Mapping[str, str] | None = None) -> str:
    """A usable `TZ_HARNESS` wins, then the MCP client name, then harness env markers, else `unknown`.

    Markers are inherited by child shells, so a harness started inside another one reports the outer
    one unless `TZ_HARNESS` names it."""
    env = os.environ if environ is None else environ
    if (named := clean_harness(env.get("TZ_HARNESS"))) != "unknown":
        return named
    if found := harness_from_client(client_name):
        return found
    for var, harness in _ENV_MARKERS:
        if env.get(var):
            return harness
    return "unknown"

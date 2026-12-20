"""What each harness's sandbox must allow for tz, as `tz doctor` prints it.

Reads need nothing: a read that cannot reach the daemon socket replays the fleet log (`cli/logview.py`).
Writes (claim, put, ask, done) need the daemon socket and the fleet folder. Hooks and the MCP relay run
outside Claude Code's sandbox, so only `tz` typed in a sandboxed shell needs these.
"""

from __future__ import annotations

import json
import os

from ..daemon.auth import sock_path
from ..daemon.paths import fleet_dir


def sandbox_rows(fleet: str, home: str | None = None) -> list[tuple[str, str]]:
    """One `(harness, what to allow)` row each for Claude Code, Codex and Pi."""
    folder = fleet_dir(fleet, home)
    sock, root = sock_path(folder), os.path.dirname(folder)
    claude = json.dumps({"sandbox": {"network": {"allowUnixSockets": [sock]}, "filesystem": {"allowWrite": [root]}}})
    return [
        ("claude", f"hooks and the tz MCP server run outside the sandbox. For tz in Bash, add to .claude/settings.local.json: {claude} "
                   '(or run tz unsandboxed: "sandbox": {"excludedCommands": ["tz *"]}). Reads work without it, from the log'),
        ("codex", f'workspace-write blocks the socket and the fleet folder. In ~/.codex/config.toml: [sandbox_workspace_write] writable_roots = ["{root}"] '
                  "and network_access = true (its seatbelt treats a Unix socket as network). Reads work without it, from the log"),
        ("pi", f"Pi runs tools with no sandbox, so tz needs nothing. In a container, mount {root} read-write and keep {sock} reachable"),
    ]

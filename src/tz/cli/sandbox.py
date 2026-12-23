"""What each harness's sandbox must allow for tz, as `tz doctor` prints it.

Reads need nothing: a read that cannot reach the daemon socket replays the fleet log (`cli/logview.py`).
Writes (claim, put, ask, done) need the daemon socket and the fleet folder. Hooks and the MCP relay run
outside Claude Code's sandbox, so only `tz` typed in a sandboxed shell needs these.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

from ..daemon.auth import sock_path
from ..daemon.paths import fleet_dir


def _git_folders() -> list[str]:
    """The folders a commit here writes: the repo's `.git`, and in a linked worktree that worktree's own folder in it too."""
    try:
        out = subprocess.run(["git", "rev-parse", "--git-common-dir", "--git-dir"], capture_output=True, text=True, check=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return list(dict.fromkeys(os.path.realpath(line) for line in out.splitlines() if line))


def claude_fix(sock: str) -> str:
    """What the person does so tz in Claude Code's sandboxed Bash reaches the daemon. On Linux that sandbox cannot let one
    socket through, only every one, Docker's too, so there tz runs outside it."""
    return f"adds {sock} to sandbox.network.allowUnixSockets" if sys.platform == "darwin" else 'adds "tz *" to sandbox.excludedCommands'


def sandbox_rows(fleet: str, home: str | None = None) -> list[tuple[str, str]]:
    """One `(harness, what to allow)` row each for Claude Code, Codex and Pi."""
    folder = fleet_dir(fleet, home)
    sock, root = sock_path(folder), os.path.dirname(folder)
    out = json.dumps({"sandbox": {"excludedCommands": ["tz *"]}})
    if sys.platform == "darwin":
        claude = json.dumps({"sandbox": {"network": {"allowUnixSockets": [sock]}, "filesystem": {"allowWrite": [root]}}}) + f" (or run tz unsandboxed: {out})"
    else:
        claude = f"{out}, which runs tz outside the sandbox"
    git = _git_folders()
    commit = (f". To let it commit without asking you, add {', '.join(json.dumps(g) for g in git)} to writable_roots too: Codex keeps git's folder read-only"
              + (", and a worktree's own one apart from it" if len(git) > 1 else "") + ". The price: it can then write git hooks, which run outside the sandbox") if git else ""
    return [
        ("claude", f"hooks and the tz MCP server run outside the sandbox. For tz in Bash, add to .claude/settings.local.json: {claude}. "
                   'Reads work without it, from the log'),
        ("codex", f'workspace-write blocks the socket and the fleet folder. In ~/.codex/config.toml: [sandbox_workspace_write] writable_roots = ["{root}"] '
                  f"and network_access = true (its seatbelt treats a Unix socket as network). Reads work without it, from the log{commit}"),
        ("pi", f"Pi runs tools with no sandbox, so tz needs nothing. In a container, mount {root} read-write and keep {sock} reachable"),
    ]

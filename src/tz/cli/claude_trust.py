"""Whether the person has done the steps `tz init` leaves to them: trusting a folder or its hooks, approving a server.

Claude Code asks once whether you trust a folder, before hooks, the MCP server or a background session run. A session
waiting on that question has not started, so it holds no seat, hears no mail and cannot say so itself. Claude Code
saves the answer in the file that also holds the login, so tz never opens it: this goes by the fleet's own log.
"""

from __future__ import annotations

import contextlib
import json
import os

from ..daemon.autostart import git_top
from ..daemon.paths import fleet_dir, fleet_log_path
from ..daemon.process import _common_dir_from_files

RAN = ("codex", "grok", "pi", "cursor")  # each asks the person once before it runs what tz init wrote


def mark_ran(fleet: str, home: str | None, harness: str) -> None:
    """Called from tz's own hook, extension or server when `harness` runs it: the person has said yes to it there.
    One empty file per harness in the fleet's folder, written once."""
    if harness not in RAN:
        return
    folder = os.path.join(fleet_dir(fleet, home), "face", "ran")
    path = os.path.join(folder, harness)
    if not os.path.exists(path) and os.path.isdir(os.path.dirname(folder)):  # never makes a fleet's folder
        with contextlib.suppress(OSError):
            os.makedirs(folder, mode=0o700, exist_ok=True)
            os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))


def ran(fleet: str, home: str | None) -> set[str]:
    """The harnesses that have run what tz init wrote, in any folder of this fleet."""
    folder = os.path.join(fleet_dir(fleet, home), "face", "ran")
    return {h for h in RAN if os.path.exists(os.path.join(folder, h))}


def trust_folder(directory: str) -> str:
    """The folder Claude Code asks about: a repository's main checkout, which covers its worktrees, or a plain folder."""
    here = os.path.realpath(directory)
    if not (top := git_top(here)):
        return here
    common = _common_dir_from_files(top) or ""
    return os.path.dirname(common) if os.path.basename(common) == ".git" else top  # a submodule stands for itself


def claude_joined(fleet: str, home: str | None) -> bool:
    """Whether a Claude Code session ever joined this fleet."""
    try:
        with open(fleet_log_path(fleet, home), encoding="utf-8") as f:
            for line in f:
                if '"seat.join"' not in line:
                    continue
                with contextlib.suppress(ValueError, AttributeError):  # one bad line does not hide a later join
                    if (e := json.loads(line)).get("kind") == "seat.join" and (e.get("body") or {}).get("harness") == "claude":
                        return True
    except (OSError, ValueError):
        pass
    return False


def trust_note(directory: str, fleet: str, home: str | None) -> str:
    """Empty once a Claude Code session has joined."""
    if claude_joined(fleet, home):
        return ""
    return f"no session has joined yet. If one is open and quiet, it may be waiting for you to trust the folder: run claude in {trust_folder(directory)} once and accept"

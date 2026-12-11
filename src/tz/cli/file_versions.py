"""Git blob pins are captured and compared in the caller's checkout."""
from __future__ import annotations

import os
import stat
from pathlib import Path

from ..daemon.process import git_text
from ..daemon.autostart import git_top


def blob(root: Path, name: str) -> str | None:
    path = root / name
    try:
        if path.resolve(strict=False) != path or not path.is_relative_to(root) or ".git" in Path(name).parts:
            return None
        mode = path.stat().st_mode
    except FileNotFoundError:
        return "missing" if git_text(str(root), ["rev-parse", "--git-dir"]) else None
    except (OSError, RuntimeError):
        return None
    if not stat.S_ISREG(mode) or not git_text(str(root), ["--literal-pathspecs", "ls-files", "--error-unmatch", "--", name]):
        return None
    return git_text(str(root), ["hash-object", "--no-filters", "--", name], timeout=10).strip() or None


def repo_scope(scope: str, cwd: str) -> str:
    """A full path inside this repo, spelled the way records carry it: relative to the repo root. Outside git it stays as typed."""
    if os.path.isabs(scope) and (top := git_top(cwd)):
        root = os.path.realpath(top)
        spot = os.path.normpath(os.path.join(os.path.realpath(os.path.dirname(scope.rstrip("/"))), os.path.basename(scope.rstrip("/"))))  # the folder under any spelling, the name as typed
        if spot.startswith(root + os.sep):
            return os.path.relpath(spot, root) + ("/" if scope.endswith("/") else "")
    return scope


def pin_scopes(claim, scopes, cwd):
    top = git_top(cwd)
    root = Path(top) if top else None
    pins, normalized = {}, []
    for typed in scopes:
        scope = repo_scope(typed, cwd)  # `tz find --about` reads a full path the same way, so the two meet
        path = Path(os.path.abspath(os.path.join(str(root) if root and scope != typed else os.path.realpath(cwd), scope)))
        if root and path.is_relative_to(root):
            name = path.relative_to(root).as_posix()
            value = blob(root, name)
            if value and value != "missing":
                pins[name] = value
                scope = name
        normalized.append(scope)
    if pins:
        claim["pins"] = pins
    return normalized


def freshness(row, cwd):
    if not isinstance(row, dict) or not row.get("pins"):
        return row
    root = git_top(cwd)
    states = {}
    for name, pinned in row["pins"].items():
        current = blob(Path(root), name) if root and not Path(name).is_absolute() and ".." not in Path(name).parts else None
        if current is None:
            states[name] = "unknown"
        else:
            states[name] = "current" if current == pinned else "stale"
    return {**row, "pin_status": states}

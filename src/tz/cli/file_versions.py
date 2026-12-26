"""Git blob pins are captured and compared in the caller's checkout."""
from __future__ import annotations

import os
import stat
from pathlib import Path

from ..daemon.process import git_text
from ..daemon.autostart import git_top


def blob(root: Path, name: str) -> str | None:
    return blobs(root, [name]).get(name)


def blobs(root: Path, names: list[str]) -> dict[str, str]:
    """The blob of each tracked regular file, or "missing" for one that is gone. A name git cannot speak for is left out.
    Two git calls for any number of names: `tz done` pins every changed file, and at two calls a file it took 3 s for 60."""
    found: dict[str, str] = {}
    files: list[str] = []
    for name in dict.fromkeys(names):
        path = root / name
        try:
            if path.resolve(strict=False) != path or not path.is_relative_to(root) or ".git" in Path(name).parts:
                continue
            if stat.S_ISREG(path.stat().st_mode):
                files.append(name)
        except FileNotFoundError:
            found[name] = "missing"
        except (OSError, RuntimeError):
            continue
    if len(found) and not git_text(str(root), ["rev-parse", "--git-dir"]):
        found = {}
    tracked = set(git_text(str(root), ["--literal-pathspecs", "ls-files", "-z", "--", *files]).split("\0")) if files else set()
    files = [name for name in files if name in tracked]
    if files:
        hashes = git_text(str(root), ["hash-object", "--no-filters", "--", *files], timeout=10).split()
        if len(hashes) == len(files):
            found.update(zip(files, hashes))
        elif len(files) > 1:  # git stops at the first file it cannot read, so one deleted just now must not cost the others their pin
            for name in files:
                found.update(blobs(root, [name]))
    return found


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
    spots: list[tuple[str, str | None]] = []
    for typed in scopes:
        scope = repo_scope(typed, cwd)  # `tz find --about` reads a full path the same way, so the two meet
        path = Path(os.path.abspath(os.path.join(str(root) if root and scope != typed else os.path.realpath(cwd), scope)))
        spots.append((scope, path.relative_to(root).as_posix() if root and path.is_relative_to(root) else None))
    found = blobs(root, [name for _, name in spots if name]) if root else {}
    if pins := {name: value for name, value in found.items() if value != "missing"}:
        claim["pins"] = pins
    return [name if name in pins else scope for scope, name in spots]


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

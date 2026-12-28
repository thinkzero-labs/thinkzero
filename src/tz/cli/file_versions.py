"""Pins on the files a record is about: git blob hashes, captured and compared in the caller's folder."""
from __future__ import annotations

import os
import stat
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

from ..daemon.process import git_text
from ..daemon.autostart import git_top


MAX_BYTES = 64 << 20  # a larger file (a checkpoint, a dataset) gets no pin: every read of the record would hash it again


def blob(root: Path, name: str) -> str | None:
    """The git blob hash of a file as it is on disk, "missing" when it is not here, None when no pin can say."""
    return blobs(root, [name]).get(name)


def blobs(root: Path, names: list[str]) -> dict[str, str]:
    """The blob of each regular file, or "missing" for a name that is not here. Anything else, a folder or a link, is left out.
    The files need not be added to git, and the folder need not be a repo: `git hash-object` works on any file. One git call for
    any number of files that are here: `tz done` pins every changed file, and at two calls a file it took 3 s for 60."""
    found: dict[str, str] = {}
    files: list[str] = []
    for name in dict.fromkeys(names):
        path = root / name
        try:
            if path.resolve(strict=False) != path or not path.is_relative_to(root) or ".git" in Path(name).parts:
                continue
            info = path.stat()
            if stat.S_ISREG(info.st_mode) and info.st_size <= MAX_BYTES:
                files.append(name)
        except FileNotFoundError:
            found[name] = "missing"
        except (OSError, RuntimeError):
            continue
    if files:
        try:  # not git_text: it answers "" with no repo above, and this command needs none
            done = subprocess.run(["git", "-C", str(root), "hash-object", "--no-filters", "--", *files], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
            hashes = done.stdout.split() if done.returncode == 0 else []
        except (OSError, subprocess.TimeoutExpired):
            hashes = []
        if len(hashes) == len(files):
            found.update(zip(files, hashes))
        elif len(files) > 1:  # git stops at the first file it cannot read, so one deleted just now must not cost the others their pin
            for name in files:
                found.update(blobs(root, [name]))
    return found


def _had(root: Path, gone: list[str], written: object) -> set[str]:
    """Which of these missing files this checkout had. A file never committed is in its maker's worktree only: elsewhere it is not
    here, which is not a change. Two git calls for any number of names, and history only from a month before the record was
    `written`: the whole of it took 1.7 s at 60,000 commits. A month, since a merge can bring in a removal older than the record."""
    had = set(git_text(str(root), ["--literal-pathspecs", "ls-files", "-z", "--", *gone]).split("\0"))
    if rest := [name for name in gone if name not in had]:
        try:
            since = [f"--since={(datetime.fromisoformat(str(written)) - timedelta(days=30)).isoformat()}"]
        except (ValueError, OverflowError):
            since = []
        had |= set(git_text(str(root), ["--literal-pathspecs", "log", *since, "--format=", "--name-only", "--no-renames", "--relative", "-z", "--", *rest]).split("\0"))
    return had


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
    root = Path(top or os.path.realpath(cwd))
    spots: list[tuple[str, Path, str | None]] = []
    for typed in scopes:
        scope = repo_scope(typed, cwd)  # `tz find --about` reads a full path the same way, so the two meet
        path = Path(os.path.abspath(os.path.join(str(root) if scope != typed else os.path.realpath(cwd), scope)))
        spots.append((scope, path, path.relative_to(root).as_posix() if path.is_relative_to(root) else None))
    found = blobs(root, [name for _, _, name in spots if name])
    pins, normalized = {}, []
    for scope, path, name in spots:
        value = found.get(name) if name else None
        if value and value != "missing":
            pins[name if top else str(path)] = value  # outside git the full path: another folder's file of the same name is another file
            if not top and scope != str(path):
                normalized.append(str(path))  # a pin is on something the record is about
            scope = name if top else scope
        normalized.append(scope)
    if pins:
        claim["pins"] = pins
    return normalized


def pin_again(claim, last, cwd):
    """What the version before was about, pinned as the files are now, and which of them changed since. A file that is not in
    this checkout keeps its old pin: whoever has the file still sees whether it moved."""
    about, old = list(last.get("about") or ()), dict(last.get("pins") or {})
    if top := git_top(cwd):  # named from the repo root, not from cwd
        about = pin_scopes(claim, about, top)
    else:  # outside git the full path is the file, and the short name may be another folder's
        now = {s: value for s in about if os.path.isabs(s) and (value := blob(Path(s).parent, Path(s).name)) and value != "missing"}
        if now:
            claim["pins"] = now
    pins = claim.get("pins", {})
    moved = [name for name, was in old.items() if pins.get(name, was) != was]
    if kept := {name: was for name, was in old.items() if name in about} | pins:
        claim["pins"] = kept
    return about, moved


def freshness(row, cwd):
    if not isinstance(row, dict) or not row.get("pins"):
        return row
    root = git_top(cwd)
    states = dict.fromkeys(row["pins"], "unknown")
    folders: dict[Path, dict[str, str]] = {}  # each folder's files are read together: one at a time, a record of 12 files took 11 s
    for name in row["pins"]:
        at = Path(name)
        if ".." not in at.parts and (at.is_absolute() or root):
            folders.setdefault(at.parent if at.is_absolute() else Path(str(root)), {})[at.name if at.is_absolute() else name] = name
    for folder, names in folders.items():
        now = blobs(folder, list(names))
        gone = [short for short, value in now.items() if value == "missing"]
        had = _had(folder, gone, row.get("t")) if gone else set()
        for short, value in now.items():
            if value != "missing" or short in had:
                states[names[short]] = "current" if value == row["pins"][names[short]] else "stale"
    return {**row, "pin_status": states}

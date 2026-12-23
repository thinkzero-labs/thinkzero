"""Keep the files `tz init` writes out of git, in `.git/info/exclude`, so a first commit never sweeps them in.

The paths are machine-local (absolute paths to this tz, this fleet's home). They go in one marked block in the
repo's own exclude file, which every worktree shares and nobody commits. A path git already tracks is left out:
excluding it would change nothing and hide that the repo chose to commit it. `tz init --remove` takes the block out.
"""

from __future__ import annotations

import os
import subprocess

BEGIN = "# tz init: machine-local files, written by tz init. tz init --remove takes this block out"
END = "# /tz init"


def _git(directory: str, *args: str) -> str:
    return subprocess.run(["git", "-C", directory, *args], capture_output=True, text=True, encoding="utf-8", errors="replace", check=True, timeout=10).stdout


def exclude_path(directory: str) -> str | None:
    """The exclude file git reads for this checkout (a worktree's is the main repo's), or None outside git."""
    try:
        rel = _git(directory, "rev-parse", "--git-path", "info/exclude").strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return rel if os.path.isabs(rel) else os.path.normpath(os.path.join(directory, rel))


def _split(text: str) -> tuple[list[str], list[str]]:
    """The file's own lines and the entries of tz's block."""
    own: list[str] = []
    ours: list[str] = []
    inside = False
    for line in text.splitlines():
        if line == BEGIN:
            inside = True
        elif inside and line == END:
            inside = False
        elif inside:
            if line.strip():
                ours.append(line.strip())
        else:
            own.append(line)
    while own and not own[-1].strip():
        own.pop()
    return own, ours


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except FileNotFoundError:
        return ""


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def _tracked(directory: str, rels: list[str]) -> set[str]:
    """Which of `rels` (relative to `directory`) git tracks, a folder counting when any file under it is tracked."""
    if not rels:
        return set()
    try:
        out = _git(directory, "-c", "core.quotePath=false", "ls-files", "-z", "--", *rels)
    except (OSError, subprocess.SubprocessError):
        return set(rels)  # git could not say: leave every path alone
    files = [f for f in out.split("\0") if f]
    return {r for r in rels if any(f == r.rstrip("/") or f.startswith(r.rstrip("/") + "/") for f in files)}


def add(directory: str, rels: list[str]) -> list[str] | None:
    """Put `rels` (paths under `directory` that tz wrote; a folder ends in `/`) in tz's block. Returns the paths the
    block now keeps out of git, or None outside git. Idempotent: a second run with the same paths writes nothing."""
    path = exclude_path(directory)
    if path is None:
        return None
    try:
        prefix = _git(directory, "rev-parse", "--show-prefix").strip()  # init may run in a subfolder of the checkout
    except (OSError, subprocess.SubprocessError):
        return None
    text = _read(path)
    own, old = _split(text)
    tracked = _tracked(directory, rels)
    new = ["/" + prefix + r.replace(os.sep, "/") for r in rels if r not in tracked]
    entries = list(dict.fromkeys([*old, *new]))
    if not entries:
        return []
    body = "\n".join([*own, *([""] if own else []), BEGIN, *entries, END]) + "\n"
    if body != text:
        _write(path, body)
    return new


def drop(directory: str, rels: list[str]) -> bool:
    """Take `rels` out of tz's block, for a file that is no longer only tz's. True when the block changed."""
    path = exclude_path(directory)
    if path is None:
        return False
    try:
        prefix = _git(directory, "rev-parse", "--show-prefix").strip()
    except (OSError, subprocess.SubprocessError):
        return False
    text = _read(path)
    own, old = _split(text)
    gone = {"/" + prefix + r.replace(os.sep, "/") for r in rels}
    entries = [e for e in old if e not in gone]
    if entries == old:
        return False
    _write(path, "\n".join([*own, *([""] if own and entries else []), *([BEGIN, *entries, END] if entries else [])]) + "\n" if own or entries else "")
    return True


def remove(directory: str) -> bool:
    """Take tz's block out of the exclude file, keeping every other line. True when there was one."""
    path = exclude_path(directory)
    if path is None:
        return False
    text = _read(path)
    if BEGIN not in text.splitlines():
        return False
    own, _ = _split(text)
    _write(path, "\n".join(own) + "\n" if own else "")
    return True

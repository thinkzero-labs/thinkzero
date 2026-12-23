"""Detached-process and git helpers. Kept out of `tz.daemon.server` so the socket layer stays subprocess-free."""

from __future__ import annotations

import os
import subprocess
from typing import Any


def git_text(cwd: str, args: list[str], *, timeout: float = 2.0) -> str:
    """Stdout of `git <args>` in `cwd`, or "" when it fails. For questions about a repo only.

    With no repo above `cwd` every such question fails, so it is answered "" with no spawn:
    `tz put` in a plain folder spent 12 of its 13 ms on a `git status` that could not succeed.
    Do not use it for a command that works outside a repo.
    """
    if not (os.environ.get("GIT_DIR") or os.environ.get("GIT_COMMON_DIR")) and _no_repo_above(cwd):
        return ""
    try:
        proc = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout if proc.returncode == 0 else ""


def _common_dir_from_files(cwd: str) -> str | None:
    """The git common dir by stat and read only, the way git itself resolves it.

    A `.git` folder is the common dir. A `.git` file names a gitdir, whose `commondir`
    file points at the shared one; a submodule's gitdir has none and is its own.
    """
    here = os.path.realpath(cwd)
    while True:
        dot = os.path.join(here, ".git")
        if os.path.lexists(dot):
            break
        up = os.path.dirname(here)
        if up == here:
            return None
        here = up
    try:
        if os.path.isdir(dot):
            return os.path.realpath(dot)
        with open(dot, encoding="utf-8") as handle:
            line = handle.read(4096).strip()
        if not line.startswith("gitdir:"):
            return None
        gitdir = os.path.join(here, line.removeprefix("gitdir:").strip())
        if not os.path.isdir(gitdir):
            return None
        try:
            with open(os.path.join(gitdir, "commondir"), encoding="utf-8") as handle:
                return os.path.realpath(os.path.join(gitdir, handle.read(4096).strip()))
        except FileNotFoundError:
            return os.path.realpath(gitdir)
    except (OSError, UnicodeDecodeError):
        return None


def _no_repo_above(cwd: str) -> bool:
    """True when no folder from `cwd` up holds `.git` or `HEAD`. Git finds no repo there either."""
    here = os.path.realpath(cwd)
    while True:
        if os.path.lexists(os.path.join(here, ".git")) or os.path.lexists(os.path.join(here, "HEAD")):
            return False
        up = os.path.dirname(here)
        if up == here:
            return True
        here = up


def git_common_dir(cwd: str) -> str | None:
    """Absolute realpath of the git common dir, or None outside a repo.

    Read from `.git` files first, so a slow or missing git cannot move a checkout to
    another fleet (one seat timing out once split two seats across two daemons).
    Git is asked only when `GIT_DIR` is set, a `HEAD` is found with no `.git` (a bare
    repo), or the files do not parse. A plain folder is answered from the files alone:
    asking git there cost two failed spawns on every call a verb made.
    """
    if not (os.environ.get("GIT_DIR") or os.environ.get("GIT_COMMON_DIR")):
        if common := _common_dir_from_files(cwd):
            return common
        if _no_repo_above(cwd):
            return None
    for args in (
        ["rev-parse", "--path-format=absolute", "--git-common-dir"],
        ["rev-parse", "--git-common-dir"],
    ):
        try:
            proc = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            return None
        raw = proc.stdout.strip()
        if proc.returncode != 0 or not raw:
            continue
        if os.path.isabs(raw):
            return os.path.realpath(raw)
        top = git_text(cwd, ["rev-parse", "--show-toplevel"]).strip()
        return os.path.realpath(os.path.join(top or cwd, raw))
    return None


def git_dirty_or_none(cwd: str, *, timeout: float = 2.0) -> list[str] | None:
    """Paths with uncommitted changes, or None when git could not say (failed, timed out, missing)."""
    try:
        proc = subprocess.run(["git", "-C", cwd, "-c", "core.quotePath=false", "status", "--porcelain", "-z"], capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    paths: list[str] = []
    skip = False
    for entry in proc.stdout.decode("utf-8", "surrogateescape").split("\0"):
        if skip or len(entry) < 4:
            skip = False
            continue
        paths.append(entry[3:])
        skip = entry[0] in "RC" or entry[1] in "RC"  # a rename or copy is followed by its old path
    return paths


def git_dirty_paths(cwd: str) -> list[str]:
    paths: list[str] = []
    for line in git_text(cwd, ["status", "--porcelain"]).splitlines():
        if len(line) < 4:
            continue
        path = line[3:].strip()
        if " -> " in path:
            path = path.split(" -> ", 1)[1].strip()
        if path.startswith('"') and path.endswith('"'):
            path = path[1:-1]
        if path:
            paths.append(path)
    return paths


def popen_detached(cmd: list[str], log_path: str, env: dict[str, str]) -> Any:
    """Start `cmd` in a new session with stdout/stderr appended to `log_path`."""
    with open(log_path, "ab") as logf:
        return subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=logf,
            stderr=logf,
            env=env,
            start_new_session=True,
            close_fds=True,
        )

"""Git post-checkout hook: a new worktree gets the tz files its main checkout has.

`tz init` keeps those files out of git, because they hold paths on this machine, so `git worktree add` makes a folder
without them. An agent opened there had no edit check, no brief and no mail. Git runs this hook in each new worktree.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys

from . import pre_commit

NAME = "post-checkout"
MARKER = "# tz worktree setup"
SETTINGS = os.path.join(".claude", "settings.local.json")


def _git(repo: str, *args: str) -> str:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, encoding="utf-8", errors="replace", check=True, timeout=10).stdout


def script(hook_cmd: str) -> str:
    """The hook file. Git passes an all-zero old commit for a new worktree; any other checkout stops at the first line.
    Git also returns this hook's exit code as its own, so nothing here may fail the checkout."""
    prog = shlex.quote(shlex.split(hook_cmd)[0])
    return (f"#!/bin/sh\n{MARKER}. Written by tz init; tz init --remove takes it out\n"
            f'case "$1" in *[!0]*) exit 0;; esac\n[ -x {prog} ] || exit 0\n{hook_cmd} --git-post-checkout || true\n')


def install(directory: str, hook_cmd: str) -> str | None:
    """'wrote', 'kept' (the repo has its own post-checkout hook or `core.hooksPath`), or None outside git."""
    try:
        if _git(directory, "config", "--default", "", "--get", "core.hooksPath").strip():
            return "kept"  # that folder may serve every repo on the machine
    except (OSError, subprocess.SubprocessError):
        return None
    return pre_commit.install(directory, hook_cmd, NAME, MARKER, script(hook_cmd))


def remove(directory: str) -> str | None:
    return pre_commit.remove(directory, NAME, MARKER)


def linked(directory: str) -> bool:
    """True in a worktree made by `git worktree add`, False in the main checkout."""
    try:
        own, shared = (os.path.join(directory, p) for p in _git(directory, "rev-parse", "--git-dir", "--git-common-dir").splitlines())
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    return os.path.realpath(own) != os.path.realpath(shared)


def checkouts(directory: str) -> list[str]:
    """Every checkout of this repo, the main one first."""
    try:
        out = _git(directory, "worktree", "list", "--porcelain")
    except (OSError, subprocess.SubprocessError):
        return []
    return [line[len("worktree "):] for line in out.splitlines() if line.startswith("worktree ")]


def wired_worktrees(directory: str) -> list[str]:
    """Those that have tz's Claude Code hooks."""
    from .install import _hooks_wired

    return [t for t in checkouts(directory) if _hooks_wired(os.path.join(t, SETTINGS))]


def copy_wiring(src: str, dst: str) -> list[str]:
    """Give `dst` what tz wrote in `src`, and only that: a person's own permissions and servers stay where they are.
    A file already in `dst` is left alone, one git tracks included. Returns the paths written."""
    from . import install as i

    wrote: list[str] = []

    inside = os.path.join(os.path.realpath(dst), "")

    def new(rel: str) -> bool:
        """Not there yet, and not outside: a branch can hold `.claude` as a symlink to any folder on this machine."""
        path = os.path.join(dst, rel)
        return not os.path.lexists(path) and os.path.realpath(path).startswith(inside)

    def put(rel: str, text: str) -> None:
        i._write_kept(os.path.join(dst, rel), text)
        wrote.append(rel)

    for rel in (".mcp.json", i.CURSOR_MCP):
        spec = (i._load_json_dict(os.path.join(src, rel)).get("mcpServers") or {}).get("tz")
        if new(rel) and i._is_tz_server(spec):  # without `env`: a TZ_AGENT there would give two folders one seat
            put(rel, json.dumps({"mcpServers": {"tz": {"command": spec["command"], "args": spec.get("args") or []}}}, indent=2, ensure_ascii=False) + "\n")
    for rel in (SETTINGS, i.CODEX_HOOKS, i.GROK_HOOKS):
        theirs = i._load_json_dict(os.path.join(src, rel)).get("hooks")
        ours = {event: kept for event, entries in (theirs if isinstance(theirs, dict) else {}).items() if isinstance(entries, list)
                and (kept := [{**e, "hooks": [h for h in e["hooks"] if isinstance(h, dict) and i._tz_hook_parts(h.get("command")) is not None]}
                              for e in entries if i._is_tz_hook_entry(e)])}
        if new(rel) and ours:
            put(rel, json.dumps({"hooks": ours}, indent=2, ensure_ascii=False) + "\n")
    try:
        cursor = {event: ours for event in (*i.CURSOR_EVENTS, i.CURSOR_PROMPT) if (ours := i._cursor_tz_entries(os.path.join(src, i.CURSOR_HOOKS), event)[0])}
    except ValueError:
        cursor = {}
    if new(i.CURSOR_HOOKS) and cursor:  # or Cursor gets its brief and mail, and saves what the person types, in the first folder only
        put(i.CURSOR_HOOKS, json.dumps({"version": 1, "hooks": cursor}, indent=2, ensure_ascii=False) + "\n")
    for rel, mark in ((i.CODEX_CONFIG, i.CODEX_MARK), (i.PI_EXTENSION, i.PI_MARK)):
        path = os.path.join(src, rel)
        if new(rel) and os.path.isfile(path) and i._ours(path, mark):
            with open(path, encoding="utf-8") as fh:
                put(rel, fh.read())
    for rel, is_ours, write in ((i.SKILL_REL, i._is_tz_skill, i._write_skill_copy), (i.CURSOR_RULE, i._is_tz_cursor_rule, i._write_cursor_rule)):
        path = os.path.join(src, rel)
        if new(rel) and os.path.isfile(path) and is_ours(path) and write(dst):
            wrote.append(rel)
    return wrote


def run(repo: str | None = None) -> int:
    """`tz hook --git-post-checkout`: always 0. A worktree tz could not set up still works, and `tz doctor` there says what is missing."""
    try:
        top = _git(repo or os.getcwd(), "rev-parse", "--show-toplevel").strip()
        src = next((t for t in wired_worktrees(top) if os.path.realpath(t) != os.path.realpath(top)), None) if linked(top) else None
        if src and copy_wiring(src, top):
            print(f"tz: set up this worktree like {src}", file=sys.stderr)
    except Exception as err:
        print(f"tz: could not set up this worktree ({err}). Run tz init in it", file=sys.stderr)
    return 0

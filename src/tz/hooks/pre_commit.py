"""Git pre-commit claim check: a commit that touches a file another seat holds is refused, naming the holder.

Claude Code claims each file as it is edited (`tz hook --claim`). Codex, Pi and a person at a shell have no such
hook in every setup, so the commit is the last place two seats' work on one file can be caught before it lands.
"""

from __future__ import annotations

import contextlib
import os
import shlex
import subprocess
import sys

MARKER = "# tz pre-commit claim check"


def _git(repo: str, *args: str) -> str:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, encoding="utf-8", errors="replace", check=True, timeout=10).stdout


def hook_path(directory: str, name: str = "pre-commit") -> str | None:
    """Where git runs this repo's `name` hook (`core.hooksPath` and worktrees included), or None outside git."""
    try:
        rel = _git(directory, "rev-parse", "--git-path", f"hooks/{name}").strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return rel if os.path.isabs(rel) else os.path.normpath(os.path.join(directory, rel))


def script(hook_cmd: str) -> str:
    """The hook file. A missing tz lets the commit through: the check guards work, it must never stop it cold."""
    prog = shlex.split(hook_cmd)[0]
    return (f"#!/bin/sh\n{MARKER}. Written by tz init; tz init --remove takes it out. Skip once: git commit --no-verify\n"
            f'[ -x {shlex.quote(prog)} ] || exit 0\nexec {hook_cmd} --git-pre-commit\n')


def install(directory: str, hook_cmd: str, name: str = "pre-commit", marker: str = MARKER, text: str | None = None) -> str | None:
    """Write the hook unless the repo has its own. 'wrote', 'kept' (another hook is there), or None outside git."""
    path = hook_path(directory, name)
    if path is None:
        return None
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            if marker not in fh.read():
                return "kept"
    except FileNotFoundError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text or script(hook_cmd))
    os.chmod(tmp, 0o755)
    os.replace(tmp, path)
    return "wrote"


def remove(directory: str, name: str = "pre-commit", marker: str = MARKER) -> str | None:
    """Take out tz's hook (never another one). The path removed, or None."""
    path = hook_path(directory, name)
    try:
        with open(path or "", encoding="utf-8", errors="replace") as fh:
            ours = marker in fh.read()
    except OSError:
        return None
    if not ours:
        return None
    os.unlink(path)  # type: ignore[arg-type]
    return path


def run(fleet: str | None, home: str | None = None, repo: str | None = None) -> int:
    """`tz hook --git-pre-commit`: exit 1 naming each holder when another seat held a staged file first, else 0. On a
    machine that joined by invite it only names them and exits 0: across machines a claim only warns. Any failure to read git or the fleet lets the commit through."""
    try:
        root = _git(repo or os.getcwd(), "rev-parse", "--show-toplevel").strip()
        staged = [p for p in _git(root, "diff", "--cached", "--name-only", "-z", "--diff-filter=ACDMR").split("\0") if p]
    except (OSError, subprocess.SubprocessError):
        return 0
    if not staged:
        return 0
    from ..cli import member
    from ..daemon.autostart import hook_holders, resolve_repo_fleet
    from .install import codex_skips

    with contextlib.suppress(Exception):
        if skipped := codex_skips(home, always=True):  # a Codex run that never called tz hears it here, or not at all
            print(skipped, file=sys.stderr)
    try:
        name = resolve_repo_fleet(root, fleet=fleet)[0]
        if link := member.guest_link(name, home):  # joined with an invite
            if not (link["net"].get("rights") or {}).get("claim"):
                return 0
            if theirs := member.held_by(name, home, member.bare_seat(name, home), staged, root):  # across machines a claim only warns
                print("tz: note, this commit touches files others in the fleet also hold:\n" + "\n".join(f"  {p} is held by {', '.join(who)}" for p, who in theirs.items())
                      + '\nAcross machines a claim never stops you. To tell them: tz put note/<topic> "..." (their next tz brief shows it)', file=sys.stderr)
            return 0
        held = hook_holders(name, staged, home=home, cwd=root, agent=os.environ.get("TZ_AGENT") or None, ahead=True)
    except Exception:
        return 0
    if not held:
        return 0
    lines = sorted({f"  {h['path']} is held by {h['seat']}" + (f" ({h['intent'][:80]})" if h.get("intent") not in (None, "", "edit") else "") for h in held})
    first = held[0]
    print("tz: this commit touches files another seat holds:\n" + "\n".join(lines)
          + f"\nAsk them first: tz ask {first['seat']} \"may I commit {first['path']}?\" If they agree: git commit --no-verify", file=sys.stderr)
    return 1

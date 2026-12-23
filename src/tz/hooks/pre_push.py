"""Git pre-push record: every push from this clone is written to the fleet log by tz, with who sent it.

A push is the moment work leaves the machine, and until now the log only had it when the seat chose to say so. Git runs
this hook for any program that pushes: a harness, a script, a person at a shell. It records and never refuses.
"""

from __future__ import annotations

import contextlib
import os
import shlex
import signal
import subprocess
from collections.abc import Iterator

from . import pre_commit

NAME = "pre-push"
MARKER = "# tz pre-push record"
WAIT_S = 5  # the longest a push waits for its record


def script(hook_cmd: str) -> str:
    """The hook file. Git gives the remote's name and address as arguments and the refs on stdin. It always exits 0."""
    prog = shlex.quote(shlex.split(hook_cmd)[0])
    return (f"#!/bin/sh\n{MARKER}. Written by tz init; tz init --remove takes it out\n"
            f'[ -x {prog} ] || exit 0\nTZ_PUSH_REMOTE="$1" TZ_PUSH_URL="$2" {hook_cmd} --git-pre-push || true\nexit 0\n')


def install(directory: str, hook_cmd: str) -> str | None:
    """'wrote', 'kept' (the repo has its own pre-push hook), or None outside git."""
    return pre_commit.install(directory, hook_cmd, NAME, MARKER, script(hook_cmd))


def remove(directory: str) -> str | None:
    return pre_commit.remove(directory, NAME, MARKER)


@contextlib.contextmanager
def _at_most(seconds: int) -> Iterator[None]:
    """Give up after `seconds`, where the platform can interrupt a call."""
    if not hasattr(signal, "SIGALRM"):
        yield
        return

    def late(*_: object) -> None:
        raise TimeoutError

    old = signal.signal(signal.SIGALRM, late)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def run(fleet: str | None, home: str | None, repo: str | None, lines: str) -> int:
    """`tz hook --git-pre-push`: write one record of what this push sends, then let it go. Always 0.

    Quiet in a repo whose fleet has no log yet, as the other hooks are: recording there would start a fleet nobody asked for."""
    try:
        with _at_most(WAIT_S):
            from ..cli.outbound import clean_url, push_fields, push_line, pushed, record, short
            from ..daemon.autostart import resolve_repo_fleet
            from ..daemon.paths import fleet_log_path

            sent = pushed(lines)
            if not sent:
                return 0
            root = subprocess.run(["git", "-C", repo or os.getcwd(), "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=True, timeout=WAIT_S).stdout.strip()
            name = resolve_repo_fleet(root, fleet=fleet)[0]
            if not os.path.isfile(fleet_log_path(name, home)):
                return 0
            remote = clean_url(os.environ.get("TZ_PUSH_URL") or "") or (os.environ.get("TZ_PUSH_REMOTE") or "")[:120]
            record(name, home, "push", about=[short(r["ref"]) for r in sent], did=push_line(sent, remote), where=root, remote=remote, **push_fields(sent))
    except Exception:  # a late record, a missing git, a daemon that is down: the push goes either way
        pass
    return 0

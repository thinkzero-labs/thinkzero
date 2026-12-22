"""`tz scratch`: a throwaway fleet home with its own HOME, TMPDIR and TZ_HOME. It never connects to a fleet."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import tempfile
from typing import TextIO

from ..cli.output import fail
from ..core.types import valid_name

PARTS = ("home", "tmp", "state")
# Each of these points tz at the live fleet or a live seat, and each beats TZ_HOME or TMPDIR, so a scratch env drops them.
DROP = ("TZ_FLEET_HOME", "TZ_AGENT", "TZ_HOLDER", "TZ_SEAT_FILE", "TZ_TICKET_FILE", "TZ_JOIN_CODE")


def scratch_env(base: str, fleet: str) -> dict[str, str]:
    """The variables a scratch fleet in `base` sets. Every value is an absolute path or a name, never `$VAR`."""
    home = os.path.join(base, "home")
    return {
        "HOME": home,
        "TMPDIR": os.path.join(base, "tmp"),
        "TZ_HOME": os.path.join(base, "state"),
        "XDG_STATE_HOME": os.path.join(home, ".local", "state"),
        "TZ_FLEET": fleet,
        "TZ_NO_OPEN": "1",  # a throwaway fleet opens no browser
    }


def make_scratch(path: str | None) -> str:
    """Make `path` (default: a new temp folder) and its home, tmp and state folders. Refuse a folder holding anything else."""
    if path is None:
        try:  # /tmp first: a socket path stops at 104 bytes on macOS, and its own temp folder is long
            base = os.path.realpath(tempfile.mkdtemp(prefix="tz-scratch-", dir="/tmp"))
        except OSError:  # a sandbox may only allow $TMPDIR
            base = os.path.realpath(tempfile.mkdtemp(prefix="tz-scratch-"))
    else:
        base = os.path.realpath(os.path.expanduser(path))
        if os.path.exists(base) and not os.path.isdir(base):
            raise ValueError(f"{base} is a file, not a folder")
        if os.path.isdir(base) and (extra := sorted(set(os.listdir(base)) - set(PARTS))):
            raise ValueError(f"{base} holds {', '.join(extra[:3])}, so it is not a scratch fleet. Name an empty or new folder")
    for part in PARTS:
        os.makedirs(os.path.join(base, part), mode=0o700, exist_ok=True)
    os.makedirs(os.path.join(base, "home", ".local", "state"), mode=0o700, exist_ok=True)
    return base


def split_rest(rest: list[str], fleet: str) -> tuple[str | None, str, list[str]]:
    """`[DIR] [--fleet NAME] [-- CMD...]` from the words after `tz scratch` (argparse hands them over whole)."""
    cut = rest.index("--") if "--" in rest else len(rest)
    words, cmd, path = rest[:cut], rest[cut + 1:], None
    while words:
        word = words.pop(0)
        if word in ("--fleet", "-f") and words:
            fleet = words.pop(0)
        elif word.startswith("--fleet="):
            fleet = word.partition("=")[2]
        elif word.startswith("-") or path is not None:
            raise ValueError(f"unexpected {word!r}. Put the command after --")
        else:
            path = word
    return path, fleet, cmd


def stop_stands(base: str) -> None:
    """Stop every fleet daemon whose folder is under `base`: the command's own, and those of tests it ran."""
    from ..daemon.lifecycle import PID_FILE, DaemonError, daemon_stop

    for folder, _dirs, files in os.walk(base):
        if PID_FILE in files and not os.path.islink(os.path.join(folder, PID_FILE)):  # a link could name a fleet elsewhere
            try:
                daemon_stop(os.path.basename(folder), os.path.dirname(folder), wait=5.0)
            except (DaemonError, OSError, ValueError):  # it did not stop in time, or this is no fleet folder
                pass


def run_scratch(rest: list[str], fleet: str = "scratch", *, out: TextIO | None = None, err: TextIO | None = None) -> int:
    """With no command, print `export` lines for `eval`. With `-- CMD`, run it in the scratch env and return its exit code.
    With no DIR nobody comes back to the folder, so its daemons stop with the command. The next call there starts them again."""
    w, e = out or sys.stdout, err or sys.stderr
    try:
        path, fleet, cmd = split_rest(rest, fleet)
    except ValueError as error:
        return fail("scratch", error, "tz scratch [DIR] [--fleet NAME] [-- CMD...]", out=e)
    if not valid_name(fleet):
        return fail("scratch", f"{fleet!r} is not a fleet name", "tz scratch --fleet scratch", out=e)
    try:
        base = make_scratch(path)
    except (OSError, ValueError) as error:
        return fail("scratch", error, "tz scratch", out=e)
    env = scratch_env(base, fleet)
    if cmd:
        full = {k: v for k, v in os.environ.items() if k not in DROP} | env
        print(f"tz scratch: fleet {fleet} in {base}", file=e, flush=True)
        try:
            return subprocess.run(cmd, env=full).returncode
        except OSError as error:
            return fail("scratch", f"cannot run {cmd[0]}: {error.strerror or error}", "tz scratch -- <command>", out=e)
        finally:
            if path is None:
                stop_stands(base)
    for key, value in env.items():
        print(f"export {key}={shlex.quote(value)}", file=w)
    print(f"unset {' '.join(DROP)}", file=w)
    again = f"tz scratch {shlex.quote(base)}" + ("" if fleet == "scratch" else f" --fleet {fleet}")
    load = f" Load it: eval \"$({again})\"." if w.isatty() else ""
    print(f"tz scratch: fleet {fleet} in {base}.{load} Stop it: {again} -- tz stop", file=e)
    return 0

"""Post to a fleet as a named agent by running `tz put` or `tz cancel` in a child process.

Who you are in tz comes from the environment (`TZ_AGENT`, seat files), so a child process with its own
environment is the clean way for a long-running process like the narrator to speak as someone.
It runs from a temp folder, so `tz put` attaches no git paths from wherever the caller started.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile

import tz


class Conflict(RuntimeError):
    """The key changed after the seq the caller last saw (`tz put --if-seq`)."""


def put(fleet: str, key: str, text: str, *, agent: str, home: str | None = None, notify: list[str] | tuple[str, ...] = ("none",),
        if_seq: int | None = None, timeout: float = 60.0) -> str:
    """Store `text` under `key` as `agent`. Returns what `tz put` printed, or raises RuntimeError (Conflict when `if_seq` is stale)."""
    argv = ["put", key, "-"] + [arg for name in (notify or ("none",)) for arg in ("--notify", name)]
    if if_seq is not None:
        argv += ["--if-seq", str(if_seq)]
    return _tz(fleet, argv, text, agent=agent, home=home, timeout=timeout)


def cancel(fleet: str, key: str, *, agent: str, home: str | None = None, timeout: float = 60.0) -> str:
    """Withdraw the newest value of `key` as `agent`."""
    return _tz(fleet, ["cancel", key], "", agent=agent, home=home, timeout=timeout)


def _tz(fleet: str, argv: list[str], text: str, *, agent: str, home: str | None, timeout: float) -> str:
    src = os.path.dirname(os.path.dirname(os.path.abspath(tz.__file__)))  # this checkout's code, wherever the child starts
    env = {**os.environ, "TZ_FLEET": fleet, "TZ_AGENT": agent, "PYTHONPATH": src}
    argv = [sys.executable, "-m", "tz", *argv] + (["--home", home] if home else [])
    what = " ".join(argv[3:5])
    try:
        p = subprocess.run(argv, input=text, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=timeout, cwd=tempfile.gettempdir())
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"tz {what} gave no answer in {int(timeout)} s") from None
    if p.returncode != 0:
        said = (p.stderr or p.stdout).strip()
        raise (Conflict if "if_seq" in said else RuntimeError)(f"tz {what} failed: {said[:300]}")
    return p.stdout

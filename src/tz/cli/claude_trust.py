"""Whether the person has done the steps `tz init` leaves to them: trusting a folder or its hooks, approving a server.

Claude Code asks once whether you trust a folder, before hooks, the MCP server or a background session run. A session
waiting on that question has not started, so it holds no seat, hears no mail and cannot say so itself. Claude Code
saves the answer in the file that also holds the login, so tz never opens it: this goes by the fleet's own log.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from collections.abc import Collection, Mapping

from ..daemon.autostart import git_top
from ..daemon.paths import fleet_dir, fleet_log_path
from ..daemon.process import _common_dir_from_files

RAN = ("claude", "codex", "grok", "pi", "cursor")  # the tools tz init wires. All but Claude Code ask before they run its hooks
NAMES = {"claude": "Claude Code", "codex": "Codex", "grok": "Grok Build", "pi": "Pi", "cursor": "Cursor"}
FRESH_S = 60.0  # a mark this young is not touched again


def mark_ran(fleet: str, home: str | None, harness: str, guard: str = "") -> None:
    """Called from tz's own hook, extension or server when `harness` runs it: the person has said yes to it there.
    One empty file per harness in the fleet's folder, its time moved once a minute. `guard` marks a checked edit
    too: `stops` when the hook refuses a held file, `warns` when it only says who holds it."""
    if harness not in RAN:
        return
    folder = os.path.join(fleet_dir(fleet, home), "face", "ran")
    names = [harness] if harness != "cursor" or not guard else []  # Cursor's own mark means its MCP server was approved
    for name in names + [f"{harness}.{guard}"] * bool(guard):
        path = os.path.join(folder, name)
        with contextlib.suppress(OSError):
            try:
                if time.time() - os.stat(path).st_mtime > FRESH_S:
                    os.utime(path)
            except FileNotFoundError:
                if os.path.isdir(os.path.dirname(folder)):  # never makes a fleet's folder
                    os.makedirs(folder, mode=0o700, exist_ok=True)
                    os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))


def forget_ran(fleet: str, home: str | None, harness: str) -> None:
    """tz wrote this harness's edit hook anew, and it asks the person again before it runs a changed hook."""
    folder = os.path.join(fleet_dir(fleet, home), "face", "ran")
    for name in (harness, f"{harness}.stops", f"{harness}.warns"):
        with contextlib.suppress(OSError):
            os.unlink(os.path.join(folder, name))


def ran(fleet: str, home: str | None) -> dict[str, float]:
    """When each harness last ran what tz init wrote, in any folder of this fleet. `<harness>.stops` and `<harness>.warns` say when an edit was last checked."""
    folder = os.path.join(fleet_dir(fleet, home), "face", "ran")
    out: dict[str, float] = {}
    for h in RAN:
        for name in (h, f"{h}.stops", f"{h}.warns"):
            with contextlib.suppress(OSError):
                out[name] = os.stat(os.path.join(folder, name)).st_mtime
    return out


def guard_rows(used: Collection[str], marks: Mapping[str, float], now: float) -> list[tuple[str, str, str]]:
    """Whether tz checks edits in each harness in `used`: (harness, state, detail). It goes by what ran, never by what is
    in a config file, because a harness that skips its hooks says nothing. on: a held file is refused. warns: the agent is
    told who holds it. ready: tz's hooks run there and no edit came yet. OFF: agents use tz there and its hooks never ran."""
    rows = []
    for h in (h for h in RAN if h in used):
        checked = max((marks[k], k) for k in marks if k.startswith(h + ".")) if any(k.startswith(h + ".") for k in marks) else None
        if checked:
            on = checked[1].endswith(".stops") and h != "cursor"  # nobody has seen Cursor obey tz's no, so it never says on
            what = "stops an edit to a file another agent holds" if on else "tells the agent who holds a file, and lets the edit through"
            if h == "cursor":
                what = "says no to an edit of a held file, but Cursor may still let it through"
            rows.append((h, "on" if on else "warns", f"{what}. Last check {_ago(now - checked[0])}"))
        elif h == "pi" and h in marks:  # its extension claims each file itself, and shares it
            rows.append((h, "warns", f"tells the agent who holds a file, and lets the edit through. Last ran {_ago(now - marks[h])}"))
        elif h in marks and h != "cursor":
            rows.append((h, "ready", "tz's hooks run here. No edit checked yet"))
        elif h == "cursor":
            rows.append((h, "OFF", "no edit checked here. Cursor agents see who holds a file only when they run tz claim"))
        else:
            rows.append((h, "OFF", f"{NAMES[h]} agents use tz here, but its hooks have never run, so no edit is checked. {_FIX[h]}"))
    return rows


def guard_now(fleet: str, home: str | None, working: Collection[str], now: float) -> list[tuple[str, str, str]]:
    """The guard rows of the harnesses at work: those of `working` seats, and those whose hooks ran in the last hour."""
    marks = ran(fleet, home)
    return guard_rows({*working, *(h.partition(".")[0] for h, t in marks.items() if now - t < 3600)}, marks, now)


_FIX = {
    "claude": "fix: tz init, then restart that session",
    "codex": "fix: tz init, check that every command in .codex/hooks.json runs tz, then run codex here once and pick Trust all and continue",
    "grok": "fix: tz init, then /hooks-trust in Grok",
    "pi": "fix: tz init, then trust the folder when Pi asks",
}


def _ago(s: float) -> str:
    from ..ui.top import age

    return "just now" if s < 60 else f"{age(s)} ago"


def joined(fleet: str, home: str | None) -> set[str]:
    """The harnesses whose agents ever joined this fleet."""
    out: set[str] = set()
    try:
        with open(fleet_log_path(fleet, home), encoding="utf-8") as f:
            for line in f:
                if '"seat.join"' not in line:
                    continue
                with contextlib.suppress(ValueError, AttributeError):  # one bad line does not hide a later join
                    if (e := json.loads(line)).get("kind") == "seat.join":
                        out.add(str((e.get("body") or {}).get("harness")))
    except (OSError, ValueError):
        pass
    return out


def trust_folder(directory: str) -> str:
    """The folder Claude Code asks about, and whose hooks Codex runs: a repository's main checkout, which covers its
    worktrees, or a plain folder."""
    here = os.path.realpath(directory)
    if not (top := git_top(here)):
        return here
    common = _common_dir_from_files(top) or ""
    return os.path.dirname(common) if os.path.basename(common) == ".git" else top  # a submodule stands for itself


def claude_joined(fleet: str, home: str | None) -> bool:
    """Whether a Claude Code session ever joined this fleet."""
    return "claude" in joined(fleet, home)


def trust_note(directory: str, fleet: str, home: str | None) -> str:
    """Empty once a Claude Code session has joined."""
    if claude_joined(fleet, home):
        return ""
    return f"no session has joined yet. If one is open and quiet, it may be waiting for you to trust the folder: run claude in {trust_folder(directory)} once and accept"

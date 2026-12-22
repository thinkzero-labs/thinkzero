"""`tz launch`: a single view of recent seats and work waiting for a worker."""

from __future__ import annotations

import os
import shutil
import sys
import time
from collections import defaultdict

from ..core.fleet import State
from ..core.log import read_log
from ..core.sync import build_agents
from ..core.types import PROGRAM_CALLER
from ..ui.top import _col, age, build, cut, short
from .agents import RECENT_S, seat_rows
from .cards import cards_from


def _running(pid: object) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except (OSError, OverflowError):
        return False
    return True


def render(fleet: str, events: list[dict], now: float, width: int = 100) -> str:
    state = State.from_events(fleet, events)
    if state.bad:
        raise ValueError("invalid log")
    snap = build(fleet, events, {}, now)
    core = build_agents(state, PROGRAM_CALLER, include_gone=True)
    # A grant can outlive its worker. Count unexpired paths independently of PID and task holds.
    paths = defaultdict(set)
    running, notes = set(), {}
    for g in state.resources.active(now_ms=int(now * 1000)):
        if g["board"] is not None:
            continue
        seat = g["holder"]
        if "://" not in g["scope"]:
            paths[seat].add((g["space"], g["scope"]))
        if seat not in running and _running(g["meta"].get("pid")):
            running.add(seat)
        if g["note"]:
            notes[seat] = g["note"]
    rows = [r for r in seat_rows(snap, core, now, cards_from(events))
            if not r["closed"] and (r["owes"] or paths[r["seat"]] or
                                    (r["acted_s"] is not None and r["acted_s"] <= RECENT_S))]
    w = min(max(8, width - 60), max([8] + [len(short(r["seat"])) for r in rows]))
    lines = [f"tz launch  {fleet}  seq {snap.seq}  PID hints cannot confirm worker identity", f"{'SEAT':<{w}}  PID HINT  PATHS  OWES  ACTED  NEXT          PURPOSE"]
    for r in rows:
        seat, owes = r["seat"], r["owes"]
        presence = "pid-seen" if seat in running else "unknown"
        holds = len(paths[seat])
        action = "verify seat" if holds or owes else "-"
        purpose = r["card"].get("plan") or notes.get(seat) or "-"
        from ..ui.text import clean_line

        prefix = f"{_col(short(seat), w)}  {presence:<8}  {holds:>5}  {owes:>4}  {(age(r['acted_s']) if r['acted_s'] is not None else '?'):>5}  {action:<12}  "
        purpose = clean_line(purpose)
        lines.append(prefix + cut(purpose, max(12, width - len(prefix))))
    if not rows:
        lines.append("no recent open seats or pending path claims or asks")
    return "\n".join(lines)


def run_launch(fleet: str | None, home: str | None) -> int:
    from ..daemon.autostart import resolve_repo_fleet
    from ..daemon.paths import fleet_dir

    name = fleet or resolve_repo_fleet()[0]
    try:
        events, torn = read_log(os.path.join(fleet_dir(name, home), "log.jsonl"))
        if not events or torn or any(e['fleet'] != name for e in events):
            raise ValueError("missing or incomplete log")
        text = render(name, events, time.time(), shutil.get_terminal_size((100, 30)).columns - 1)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        print("tz launch: fleet log unavailable or incomplete. Check tz doctor.", file=sys.stderr)
        return 1
    print(text)
    return 0

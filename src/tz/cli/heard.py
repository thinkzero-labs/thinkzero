"""`tz heard`: who has been told the current direction, who has moved on it, and who is still at work without it.

    tz steer "..."  ─► direction ─► each seat's next edit hook, shell call, tz command, wait or brief says it
                                          └─► seat/<seat>/heard = {"direction": <address>, "seq": n}   (the seat's own record)
    tz heard        ─► the log   ─► moved | told | behind | idle, one state for each seat at work
    tz heard --wait ─► until no seat holds a file without having been told
    tz heard --wait --settled ─► and until every file claimed under the old direction was finished or claimed again
    tz heard --finished ─► the files finished under an earlier direction, until each is claimed and finished again (cli/finished.py)

The record is what makes the answer hold on every machine and in every harness: a marker file says it on one computer only.
Being told is not the same as agreeing, so a seat counts as moved only when it claims or finishes something after it was told.
"""
from __future__ import annotations

import json
import os
import time
from collections.abc import Mapping
from typing import Any, TextIO

from ..ui.text import clean_line, safe_json
from .output import ago
from .receipt import LIVE_S, _t, told_seats
from .receipt import fold as fold_mail

SUFFIX = "/heard"
STATES = ("behind", "told", "moved", "idle")
_NAMES = 6


def note(fleet: str, home: str | None, seat: str | None, direction: Mapping[str, Any] | None = None, *, at: int = 0, joined: bool = True, late: bool = False) -> None:
    """Record once that `seat` was told `direction`, when the log was at seq `at` (0: now). A seat that has not `joined` yet
    only read a brief, and a read makes no seat: the note waits on this computer for the next call here with no `direction`,
    after its first claim. `late`: it was said around the command that finishes the work, so that work does not follow it. It never raises and never starts a daemon: the news it stands for was said whatever happens here."""
    try:
        if not seat:
            return
        from .inbox import load_seen, save_seen

        mark = f"heard.{seat}"
        had = load_seen(fleet, home, mark)
        direction = direction or had.get("owed")
        if not isinstance(direction, Mapping):
            return
        address, seq = direction.get("address"), direction.get("seq")
        if not isinstance(address, str) or not address or direction.get("by") == seat or had.get("direction") == address:
            return
        from ..ui.top import daemon_up  # past here there is news to record, which is rare: every hook gets as far as the line above
        from .cards import PREFIX
        from .wake import _calls

        if not joined or not daemon_up(fleet, home):
            save_seen(fleet, home, mark, owed={"address": address, "seq": seq, "at": at})
            return
        at = at or int(direction.get("at") or 0)
        body = json.dumps({"direction": address, "seq": seq, **({"at": at} if at else {}), **({"late": True} if late else {})}, separators=(",", ":"))
        if (_calls(fleet, home, seat, [("publish", {"claim": {"kind": "evidence", "priority": "low", "body": body}, "key": f"{PREFIX}{seat}{SUFFIX}"})], timeout=2.0) or [None])[0]:
            save_seen(fleet, home, mark, direction=address, owed=None)
    except Exception:
        return


def standing(events: list[dict[str, Any]], direction: Mapping[str, Any] | None, leases: Mapping[str, Mapping[str, Any]], now: float,
             briefed: Mapping[str, int] | None = None, gone: Mapping[str, int] | None = None) -> dict[str, Any] | None:
    """Pure. Where each seat at work stands on `direction`, or None when there is none. At work: open, and it holds a file or
    made a tz call in the last half hour. `leases` are the open claims, `gone` the seats whose window has ended.

    A row: {seat, state, told_s, files: [{path, since_s, old}]}. `old` marks a claim made before its holder was told, and not
    made again since with `tz claim`: work that may still follow the old direction. An edit hook that keeps a claim alive says
    nothing about which direction the edit follows, so it does not count."""
    address = (direction or {}).get("address")
    if not isinstance(address, str) or not address:
        return None
    since, by = int((direction or {}).get("seq") or 0), str((direction or {}).get("by") or "")
    told = told_seats(events, address, since, briefed)
    fresh: set[tuple[str, str]] = set()  # (seat, path) claimed since that seat was told
    moved: set[str] = set()
    for ev in events:
        seq, who = int(ev.get("seq") or 0), str(ev.get("agent") or "")
        if seq <= since or who not in told or seq <= told[who][0]:
            continue
        body = ev.get("body") if isinstance(ev.get("body"), dict) else {}
        kind, key = ev.get("kind"), str(body.get("key") or "")
        if kind == "resource.tx" and body.get("op") == "acquire":
            fresh.add((str(body.get("holder") or who), str(body.get("scope"))))
            moved.add(who)
        elif kind == "claim" and key.startswith(f"claim/{who}/") and body.get("body") is not None:
            fresh.add((who, key[len(f"claim/{who}/"):]))
            moved.add(who)
        elif (kind == "resource.tx" and body.get("op") == "release") or kind == "task.end" or (kind == "claim" and key == f"done/{who}"):
            moved.add(who)
    files: dict[str, list[dict[str, Any]]] = {}
    for rec in leases.values():
        seat = str(rec.get("seat") or "")
        if rec.get("status") != "live" or not seat:
            continue
        for path in rec.get("paths") or []:
            if isinstance(path, str) and not path.startswith("read:"):
                files.setdefault(seat, []).append({"path": path, "since_s": max(0, round(now - float(rec.get("since_t") or now))),
                                                       "old": seat != by and not {(seat, path), (seat, str((rec.get("labels") or {}).get(path)))} & fresh})
    _mail, seats = fold_mail(events)
    rows = []
    for seat in sorted(set(seats) | set(files)):
        s, held = seats.get(seat, {"last": 0.0, "closed": "", "joined": False}), sorted(files.get(seat, []), key=lambda f: f["path"])
        if seat == by or s["closed"] or seat in (gone or {}) or not (held or (s["joined"] and now - s["last"] <= LIVE_S)):
            continue
        state = "moved" if seat in moved else "told" if seat in told else "behind" if held else "idle"
        rows.append({"seat": seat, "state": state, "told_s": max(0, round(now - told[seat][1])) if seat in told else None, "files": held})
    return {"direction": {k: (direction or {}).get(k) for k in ("address", "seq", "by", "t", "text")}, "seats": rows,
            "counts": {state: sum(r["state"] == state for r in rows) for state in STATES},
            "told": all(r["state"] != "behind" for r in rows), "settled": not any(f["old"] for r in rows for f in r["files"])}


def _named(rows: list[dict[str, Any]], old_only: bool = False) -> str:
    said = []
    for r in rows[:_NAMES]:
        held = [f for f in r["files"] if f["old"] or not old_only]
        said.append(clean_line(r["seat"], 40) + (f" ({clean_line(held[0]['path'], 80)}, {ago(held[0]['since_s'])}" + (f", +{len(held) - 1}" if len(held) > 1 else "") + ")" if held else ""))
    return ", ".join(said) + (f" +{len(rows) - _NAMES}" if len(rows) > _NAMES else "")


def render(view: dict[str, Any], now: float) -> str:
    d, rows, n = view["direction"], view["seats"], view["counts"]
    by = {state: [r for r in rows if r["state"] == state] for state in STATES}
    left = [r for r in rows if r["state"] != "behind" and any(f["old"] for f in r["files"])]
    lines = [f"direction seq={d['seq']} from {clean_line(d['by'], 40)} {ago(max(0.0, now - _t(d['t'])))} ago: \"{clean_line(d['text'], 120)}\""]
    if not rows:
        return lines[0] + "\nno other agent is at work"
    if n["behind"]:
        lines.append(f"behind  {n['behind']:>4}  at work and not told: {_named(by['behind'])}")
    if n["told"]:
        lines.append(f"told    {n['told']:>4}  no claim or done since: {_named(by['told'])}")
    if n["moved"]:
        lines.append(f"moved   {n['moved']:>4}  claimed or finished something since they were told")
    if n["idle"]:
        lines.append(f"idle    {n['idle']:>4}  not told, and hold no file. They are told at their next turn")
    if left:
        lines.append(f"open from before they were told: {_named(left, True)}")
    if view["settled"]:
        lines.append("settled: no file is still held from before its holder was told")
    return "\n".join(lines)


def run_heard(fleet: str | None, home: str | None, *, wait: float | None = None, settled: bool = False, done: bool = False, json_out: bool = False, out: TextIO | None = None) -> int:
    """Exit 0 when no seat holds a file without having been told (with `settled`, when no such work is left; with `done`, when no file finished under an earlier direction is), else 1. With `wait`
    it looks until that is so or the seconds are over."""
    import sys

    from ..daemon.autostart import resolve_repo_fleet
    from ..daemon.leases import rows_from_events
    from ..daemon.paths import fleet_dir
    from . import handoff
    from .agents import gone_windows
    from .finished import finished, line
    from .inbox import load_seen
    from .live import Tail

    name, w = fleet or resolve_repo_fleet()[0], out or sys.stdout
    folder = fleet_dir(name, home)
    tail, end = Tail(os.path.join(folder, "log.jsonl")), time.monotonic() + (wait or 0.0)
    load, view, looked = handoff._loader(folder), None, 0.0
    while True:
        if tail.read() or time.monotonic() - looked > 5.0:  # a claim also ends by the clock, with no new record
            now, looked = time.time(), time.monotonic()
            seats = fold_mail(tail.events)[1]
            view = standing(tail.events, handoff.fold(tail.events, load)["direction"], rows_from_events(name, tail.events, now, home), now,
                            {s: int(load_seen(name, home, s).get("seq") or 0) for s in seats}, gone_windows(name, home, tail.events, now, {s: r["last"] for s, r in seats.items()}))
        if view is None:
            print(f"tz heard: fleet {name} has no direction yet. Set one: tz steer \"...\"", file=sys.stderr)
            return 1
        if done:
            view["finished"] = finished(tail.events, load)
        ok = (view["settled"] if settled else view["told"]) and not view.get("finished")
        if ok or time.monotonic() >= end:
            break
        time.sleep(min(0.5, max(0.0, end - time.monotonic())))
    print(safe_json({"fleet": name, **view}) if json_out else render(view, time.time()), file=w)
    if done and not json_out:
        print(f"finished under an earlier direction, so check: {line(view['finished'])}" if view["finished"] else "nothing finished under an earlier direction is left", file=w)
    return 0 if ok else 1

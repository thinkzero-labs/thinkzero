"""Threads the fleet cannot see run: a cloud session, or a project thread with no tz.

Any seat that starts or learns of one registers it, so other seats see its work before they overlap it:
`tz thread add <name> title="..." branch=... touches=src/area/ pr=<url>`. The note is `thread/<name>`, one
`key: value` per line like a seat card, plus who registered it. `tz agents` and `tz live` list each one as a
seat on harness `cloud`, and the fleet page shows it. `tz thread done <name>` takes it off when it ends.

A project coordinator on a machine with tz registers each cloud thread it starts, so no person has to.
The note works through any client: `tz put thread/<name> "title: ...\\nbranch: ..."` does the same.

`tz claim` warns when a claimed path is one a thread says it touches. Nobody can see such a thread end, so a note that
nobody renewed for `FRESH_S` stops warning: `tz thread add <name>` alone renews it.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime
from typing import Any, TextIO

from ..core.types import overlap_scope
from ..ui.text import clean_line, safe_json
from .cards import KEY_RE, MAX_VALUE, dump, parse

PREFIX = "thread/"
FRESH_S = 3 * 86_400.0
NAME_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789-_.")


def threads_from(events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Pure. The latest note of each registered thread: its fields, who wrote it and when. A withdrawn note drops it."""
    out: dict[str, dict[str, Any]] = {}
    for ev in events:
        body = ev.get("body") if isinstance(ev.get("body"), dict) else {}
        key = body.get("key")
        if ev.get("kind") != "claim" or not isinstance(key, str) or not key.startswith(PREFIX) or body.get("board") is not None:
            continue
        name = key[len(PREFIX):]
        if body.get("body") is None:
            out.pop(name, None)
        elif name:
            out[name] = {"card": parse(body.get("body")), "by": ev.get("agent"), "t": ev.get("t")}
    return out


def fresh(t: object, now: float) -> bool:
    """Whether a note written at `t` still counts as news of a running thread."""
    try:
        return now - datetime.fromisoformat(str(t).replace("Z", "+00:00")).timestamp() <= FRESH_S
    except ValueError:
        return False


def touching(threads: dict[str, dict[str, Any]], paths: list[str], now: float) -> list[str]:
    """Pure. One line for each registered thread that says it touches one of these paths, spelled from the repo root."""
    out = []
    for name, th in sorted(threads.items()):
        card = th["card"]
        says = [p.removeprefix("./") for p in re.split(r"[,\s]+", str(card.get("touches") or "")) if p]
        if not fresh(th.get("t"), now) or not (hit := next((s for s in says if any(overlap_scope(s, p, tails=False) for p in paths)), None)):
            continue
        by, branch = clean_line(th.get("by") or "?", 40), clean_line(card.get("branch") or "", 80)
        out.append(f"note: thread {clean_line(name, 63)} ({clean_line(card.get('where') or 'cloud', 20)}) says it touches {clean_line(hit, 120)}. tz cannot see it run or stop it. "
                   + (f"Look at its branch {branch}, or ask" if branch else "Ask") + f" {by}, who registered it")
    return out[:3] + ([f"note: {len(out) - 3} more threads say so: tz thread"] if len(out) > 3 else [])


def _fields(words: list[str]) -> dict[str, str] | str:
    got: dict[str, str] = {}
    for word in words:
        key, sep, value = word.partition("=")
        if not sep or not KEY_RE.fullmatch(key):
            return word
        got[key] = clean_line(value)[:MAX_VALUE]
    return got


def run_thread(fleet: str | None, home: str | None, action: str, name: str | None, sets: list[str], *, json_out: bool = False, out: TextIO | None = None) -> int:
    """`tz thread [list]`, `tz thread add NAME key=value...` and `tz thread done NAME`."""
    from ..core.log import read_log
    from ..daemon.autostart import auto_join, resolve_repo_fleet
    from ..daemon.paths import fleet_log_path
    from .output import fail, next_step
    from .verbs import _held_agent, _ok, _rpc

    w = out or sys.stdout
    fname = fleet or resolve_repo_fleet()[0]
    path = fleet_log_path(fname, home)
    known = threads_from(read_log(path)[0]) if os.path.isfile(path) else {}
    if action == "list":
        if json_out:
            print(safe_json({"fleet": fname, "threads": known}), file=w)
            return 0
        if not known:
            print("No registered threads. Add one: tz thread add <name> title=\"...\" branch=<branch> touches=<path>", file=w)
            return 1
        for n, th in sorted(known.items()):
            c = th["card"]
            where = clean_line(c.get("where") or "cloud") or "cloud"
            title = clean_line(c.get("title") or "")
            by = clean_line(th.get("by") or "?")
            print(f"{clean_line(n)}  {where}  {title}  (registered by {by})".rstrip(), file=w)
            for k in ("branch", "touches", "pr", "plan"):
                if c.get(k):
                    print(f"  {k}: {clean_line(c[k])}", file=w)
            if c.get("touches") and not fresh(th.get("t"), time.time()):
                print(f"  quiet for 3 days, so tz claim no longer warns about it. Still running: tz thread add {clean_line(n)}. Ended: tz thread done {clean_line(n)}", file=w)
        return 0
    if not name or not set(name) <= NAME_CHARS or len(name) > 63 or not name[0].isalnum():
        return fail("thread", f"{name!r} is not a thread name: lower case letters, digits, - _ and .", "tz thread add homepage title=\"Rewrite the homepage\"", out)
    try:
        fname = auto_join(fleet, home)
        if action == "done":
            if name not in known:
                return fail("thread", f"no registered thread {name}", "tz thread", out)
            _ok(_rpc(fname, home, [("publish", {"claim": {"kind": "evidence", "body": None}, "key": PREFIX + name})])[0])
            print(f"ok {PREFIX}{name} removed", file=w)
            return 0
        got = _fields(sets)
        if isinstance(got, str):
            return fail("thread", f"{got!r} is not key=value", 'tz thread add homepage title="Rewrite the homepage" branch=homepage touches=site/', out)
        card = {"where": "cloud", **(known.get(name, {}).get("card") or {}), **got, "registered_by": _held_agent(fname, home)}
        card = {k: v for k, v in card.items() if v}
        _ok(_rpc(fname, home, [("publish", {"claim": {"kind": "evidence", "priority": "low", "body": dump(card)}, "key": PREFIX + name})])[0])
    except Exception as err:
        return fail("thread", err, "tz doctor", out)
    print(f"ok {PREFIX}{name}\n{dump(card)}", file=w)
    if "touches" not in card:
        next_step(f"tz thread add {name} touches=<path>, so other seats see what it may change")
    return 0

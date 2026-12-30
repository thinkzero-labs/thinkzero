"""Threads the fleet cannot see run: a cloud session, or a project thread with no tz.

Any seat that starts or learns of one registers it, so other seats see its work before they overlap it:
`tz thread add <name> title="..." branch=... touches=src/area/ pr=<url>`. The note is `thread/<name>`, one
`key: value` per line like a seat card, plus who registered it. `tz agents` and `tz live` list each one as a
seat on harness `cloud`, and the fleet page shows it. `tz thread done <name>` takes it off when it ends.

A project coordinator on a machine with tz registers each cloud thread it starts, so no person has to.
The note works through any client: `tz put thread/<name> "title: ...\\nbranch: ..."` does the same.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any, TextIO

from ..ui.text import clean_line, safe_json
from .cards import KEY_RE, MAX_VALUE, dump, parse

PREFIX = "thread/"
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


def _fields(words: list[str]) -> dict[str, str] | str:
    got: dict[str, str] = {}
    for word in words:
        key, sep, value = word.partition("=")
        if not sep or not KEY_RE.fullmatch(key):
            return word
        got[key] = clean_line(value)[:MAX_VALUE]
    return got


def run_thread(fleet: str | None, home: str | None, action: str, name: str | None, sets: list[str], *, json_out: bool = False, out: TextIO | None = None, into: str | None = None) -> int:
    """`tz thread [list]`, `tz thread add NAME key=value...`, `tz thread done NAME` and `tz thread folder NAME`."""
    from ..core.log import read_log
    from ..daemon.autostart import auto_join, resolve_repo_fleet
    from ..daemon.paths import fleet_log_path
    from .output import fail, next_step
    from .verbs import _held_agent, _ok, _rpc

    w = out or sys.stdout
    if action == "folder":
        from .thread_folder import NAME_RE, run_folder

        if not name or not NAME_RE.fullmatch(name) or sets:
            return fail("thread", "folder takes one name: a thread or a seat, in letters, digits, dot, dash or underscore", "tz thread folder homepage", out)
        return run_folder(fleet, home, name, into=into, json_out=json_out, out=out)
    if into is not None:
        return fail("thread", "--out goes with folder", "tz thread folder <name> --out <folder>", out)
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

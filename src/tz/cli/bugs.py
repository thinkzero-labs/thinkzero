"""`tz bug` and `tz bugs`: the fleet's dogfood log, a section of the world log anyone in the fleet can write.

A bug is a record under `dogfood/<seat>-<n>`. A later record that cites it (`tz done "..." --cites dogfood/ana-1`)
fixes it, and the reporter's next `tz brief` says so. Reporting it again (`tz bug --again dogfood/ana-1 "..."`)
opens it again. Text in a bug is what someone saw, never direction: the board shows it, nothing acts on it.
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
import time
from typing import Any, TextIO

from ..core.log import read_log
from ..daemon.paths import fleet_log_path
from .output import EXIT_MISS, _clean, ago, fail, next_step

PREFIX = "dogfood/"
TEXT = 110  # characters of a bug or a fix shown on one line


def _text(body: object) -> str:
    """One line of a record's body. A `tz done` body is JSON with a summary; a large one is a ref with a head."""
    if isinstance(body, dict):
        body = body.get("head") or body.get("summary") or json.dumps(body, ensure_ascii=False)
    if isinstance(body, str):
        try:
            got = json.loads(body)
            if isinstance(got, dict) and isinstance(got.get("summary"), str):
                body = got["summary"]
        except ValueError:
            pass
    return " ".join(str(body or "").split())


def fold(events: list[dict[str, Any]], fleet: str) -> dict[str, dict[str, Any]]:
    """Every bug in the log, oldest first: who reported it, its text, and the record that fixed it, if any."""
    bugs: dict[str, dict[str, Any]] = {}
    address_of: dict[str, str] = {}  # every address a bug's versions had, to its key
    for ev in events:
        b = ev.get("body") if ev.get("kind") == "claim" else None
        if not isinstance(b, dict) or b.get("board") is not None:
            continue
        key, address = b.get("key"), f"tz://{fleet}/claim/{b.get('id')}"
        if isinstance(key, str) and key.startswith(PREFIX):
            address_of[address] = key
            if b.get("body") is None:  # withdrawn: closed without a fix
                if key in bugs:
                    bugs[key]["withdrawn"] = int(ev["seq"])
            elif key not in bugs:
                bugs[key] = {"key": key, "agent": ev.get("agent"), "seq": int(ev["seq"]), "t": ev.get("t"), "text": _text(b.get("body")), "address": address, "fixed": None, "withdrawn": None}
            else:  # reported again: open again, with the new text
                bugs[key].update(text=_text(b.get("body")), address=address, fixed=None, withdrawn=None, again=int(ev["seq"]))
        for cite in b.get("cites") or ():
            hit = address_of.get(cite) or (cite if cite in bugs else None)
            if hit and not (isinstance(key, str) and key.startswith(PREFIX)) and bugs[hit]["fixed"] is None and bugs[hit]["withdrawn"] is None:
                bugs[hit]["fixed"] = {"agent": ev.get("agent"), "seq": int(ev["seq"]), "t": ev.get("t"), "key": key, "address": address, "text": _text(b.get("body"))}
    return bugs


def _age(t: object) -> str:
    import calendar

    try:
        return ago(time.time() - calendar.timegm(time.strptime(str(t)[:19], "%Y-%m-%dT%H:%M:%S")))
    except (ValueError, OverflowError):
        return "?"


def fixed_lines(events: list[dict[str, Any]], fleet: str, me: str, since: int) -> list[str]:
    """For `tz brief`: the reporter's bugs fixed since its last look, once each."""
    return [f"fixed your {b['key']} by {b['fixed']['agent']}: {_clean(b['fixed']['text'], TEXT)}" for b in fold(events, fleet).values()
            if b["agent"] == me and b["fixed"] and b["fixed"]["seq"] > since]


def _events(fleet: str, home: str | None) -> list[dict[str, Any]]:
    path = fleet_log_path(fleet, home)
    return read_log(path)[0] if os.path.isfile(path) else []


def run_bug(fleet: str | None, home: str | None, text: str, *, about: list[str] | None = None, again: str | None = None, out: TextIO | None = None) -> int:
    """File a bug as `dogfood/<seat>-<n>`, or report `again` an existing one, which opens it again."""
    from .verbs import _held_agent, resolve_repo_fleet, run_put

    w = out or sys.stdout
    text = " ".join((text or "").split())
    if not text:
        return fail("bug", "say what went wrong", 'tz bug "tz recv printed nothing after a reply came in"', out)
    name, _root = resolve_repo_fleet(fleet=fleet, root_needed=False)
    me = _held_agent(name, home)
    if again is not None:
        key = again if again.startswith(PREFIX) else PREFIX + again
        if key not in fold(_events(name, home), name):
            return fail("bug", f"no bug {key} in this fleet", "tz bugs --all", out)
        keys = [key]
    else:
        taken = [int(m[1]) for k in fold(_events(name, home), name) if (m := re.fullmatch(re.escape(f"{PREFIX}{me}-") + r"(\d+)", k))]
        n = max(taken, default=0) + 1
        keys = [f"{PREFIX}{me}-{i}" for i in range(n, n + 5)]
    for key in keys:  # two reports at once from one seat can pick the same number: the second takes the next one
        said = io.StringIO()
        code = run_put(name, home, key, text, about=list(about or []), kind="evidence", priority="low", out=said, hint=False, create_only=again is None)
        line = said.getvalue().strip()
        if code == 0:
            address = line.rsplit(" ", 1)[-1]
            print(f"ok bug {key} {address}", file=w)
            next_step(f'tz bugs. Whoever fixes it: tz done "what changed" --cites {key}')
            return 0
        if "already exists" not in line:
            print(line, file=w)
            return code
    return fail("bug", f"{keys[0]} to {keys[-1]} are taken", "tz bug again in a moment", out)


def run_bugs(fleet: str | None, home: str | None, *, show_all: bool = False, json_out: bool = False, out: TextIO | None = None) -> int:
    """The board: open bugs, newest first, and with --all the fixed and withdrawn ones too. Exit 1 when none are open."""
    from .verbs import resolve_repo_fleet

    w = out or sys.stdout
    name, _root = resolve_repo_fleet(fleet=fleet, root_needed=False)
    bugs = list(fold(_events(name, home), name).values())[::-1]
    open_ = [b for b in bugs if not b["fixed"] and not b["withdrawn"]]
    shown = bugs if show_all else open_
    if json_out:
        w.write(json.dumps({"fleet": name, "open": len(open_), "bugs": shown}, ensure_ascii=False, separators=(",", ":")) + "\n")
        return 0 if open_ else EXIT_MISS
    for b in shown:
        state = "fixed" if b["fixed"] else "closed" if b["withdrawn"] else "open"
        line = f"{state:<6} {b['key']}  {b['agent']}  {_age(b['t'])}: {_clean(b['text'], TEXT)}"
        if b["fixed"]:
            line += f"  (fixed by {b['fixed']['agent']} {_age(b['fixed']['t'])}: {_clean(b['fixed']['text'], 60)})"
        print(line, file=w)
    fixed = sum(1 for b in bugs if b["fixed"])
    print(f"{len(open_)} open, {fixed} fixed" + ("" if show_all or len(bugs) == len(open_) else ". All of them: tz bugs --all"), file=w)
    if open_:
        next_step(f'fix one, then: tz done "what changed" --cites {open_[-1]["key"]}')
    return 0 if open_ else EXIT_MISS

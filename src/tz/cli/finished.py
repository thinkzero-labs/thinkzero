"""Work that was finished under a direction the person has since changed.

    bob: told "prices in USD" ─► claims a.txt ─► tz done
    ann: tz steer "prices in EUR"          a.txt is finished, so nobody holds it and `tz heard` has nothing to show
    tz heard --finished     ─► a.txt (bob)  exit 1 until somebody claims a.txt and finishes it again
    tz find --about a.txt   ─► the same, for one file
    tz done --used "prices in USD" ─► a.txt is listed only when that sentence of the direction changes. --used none: never
    tz steer "..." --redo   ─► each listed file is offered as a task, once for that direction. Off unless it is given

Read from the log alone: who claimed and finished each file, and the last direction that seat had been told. So it also covers
work finished before this existed. Unless the work said what it used, tz cannot tell whether that is the part that changed, so
it says check, not wrong.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable
from typing import Any

from ..ui.text import clean_line
from .handoff import STEER_KEY, _record

_NAMES = 6
REDO_MOST = 20  # tasks one direction offers at once


def finished(events: Iterable[dict[str, Any]], load: Callable[[Any], Any] = lambda b: b) -> list[dict[str, Any]]:
    """Pure. Each file last finished under a direction that no longer stands, oldest first:
    {path, seat, seq, t, under: {address, seq, by, text}}, and `used`, its sentences of `under`, when the work named them.

    Finished: the seat let go of the file, or a `tz done` of its own names it, even when the claim lapsed first. A direction
    counts as the one the work rests on when the seat had been told it before that, set it, or cites it. One said by the hook
    around `tz done` itself came too late, unless the file was claimed after it. The same words set again are the same direction.
    Work that named what it used stands as long as each of those sentences does, word for word."""
    told: dict[str, list[tuple[int, str, bool]]] = {}  # seat -> (seq, address, late) of each direction it was told
    steers: dict[str, dict[str, Any]] = {}
    grants: dict[str, dict[str, Any]] = {}  # by grant id. One let go of has `over`, and stays for the record `tz done <path>` writes next
    mine: dict[str, set[str]] = {}  # seat -> its grants
    done: dict[tuple[Any, str], dict[str, Any]] = {}
    now: dict[str, Any] | None = None

    def finish(g: dict[str, Any], ev: dict[str, Any], cites: Iterable[str] = (), said: list[str] | None = None) -> None:
        at_end = int(ev["seq"])
        knew = [*(a for at, a, late in told.get(g["seat"], ()) if at < (g["seq"] if late else at_end)), *cites]
        under = max((steers[a] for a in knew if a in steers), key=lambda r: r["seq"], default=None)
        used = None
        if said is not None:  # the ones it had been told first: words that fit an older and a newer direction mean the one it knew
            known = sorted((steers[a] for a in set(knew) if a in steers), key=lambda r: r["seq"]) or [under]
            found = [_find(part, [*reversed([r for r in known if r]), *reversed(steers.values())]) for text in said for part in _sentences(text)]
            if all(found):
                used, under = [s for _, some in found for s in some], found[0][0] if found else under
        done.pop(spot := (g["space"], g["path"]), None)  # last again
        done[spot] = {"path": g["path"], "seat": g["seat"], "seq": at_end, "t": ev.get("t"),
                      "under": under and {k: under[k] for k in ("address", "seq", "by", "text")}, **({"used": used} if used is not None else {})}

    last: dict[str, Any] | None = None  # what stands in steer/now: the direction, or an answer to one handoff
    for ev in events:
        body, kind, who = ev.get("body"), ev.get("kind"), str(ev.get("agent") or "")
        if not isinstance(body, dict):
            continue
        seq, key = int(ev.get("seq") or 0), body.get("key")
        if kind == "claim" and body.get("board") is None and isinstance(key, str):
            if key == STEER_KEY:
                if body.get("body") is None:
                    now, last = None if last is now else now, None
                elif body.get("kind") == "decision" and (rec := _record(ev, load)):
                    last = rec
                    if not rec["answers"] and rec["address"]:
                        now = steers[rec["address"]] = rec
                        told.setdefault(who, []).append((seq, rec["address"], False))
            elif key == f"seat/{who}/heard":
                if (rec := _json(load(body.get("body")))) and isinstance(rec.get("direction"), str):  # cli/heard.py wrote it
                    at = rec.get("at")
                    told.setdefault(who, []).append((min(seq, at) if type(at) is int and at > 0 else seq, rec["direction"], rec.get("late") is True))
            elif key == f"done/{who}" and body.get("body") is not None:
                about = set(_strings(body.get("about")))  # its files, and any other that git shows as changed
                rec = _json(load(body["body"])) or {}
                paths = set(_strings(rec.get("paths")))  # the ones `tz done <path>` was given
                said = _strings(rec["used"]) if isinstance(rec.get("used"), list) else None
                for gid in [i for i in mine.get(who, ()) if grants[i]["path"] in (paths if grants[i].get("over") else about)]:
                    finish(grants.pop(gid), ev, _strings(body.get("cites")), said)
                    mine[who].discard(gid)
        elif kind == "resource.tx" and body.get("board") is None:
            gid = str(body.get("id"))
            if body.get("op") == "acquire" and isinstance(path := body.get("scope"), str) and not path.startswith("read:"):
                grants[gid] = {"path": path, "space": body.get("space"), "seat": str(body.get("holder") or who), "seq": seq}
                mine.setdefault(grants[gid]["seat"], set()).add(gid)
            elif body.get("op") == "release" and (g := grants.get(gid)) and not g.get("over"):
                g["over"] = True
                finish(g, ev)
    if now is None:
        return []
    stands = _sentences(now["text"])
    return [f for f in done.values() if (any(s not in stands for s in f["used"]) if "used" in f else f["under"] and _words(f["under"]["text"]) != _words(now["text"]))]


def _words(text: str) -> str:
    return " ".join(text.split())


def _sentences(text: str) -> list[str]:
    """The sentences of a direction, in a form that compares: one case, single spaces, no closing mark."""
    return [s for part in re.split(r"(?<=[.;!?])\s+|\n+", text) if (s := _words(part).casefold().rstrip(".;!? "))]


def _find(part: str, steers: Iterable[dict[str, Any]]) -> tuple[dict[str, Any], list[str]] | None:
    """The first of `steers` that holds these words, and its sentences that do."""
    whole = re.compile(rf"(?<!\w){re.escape(part)}(?!\w)")
    return next(((rec, hit) for rec in steers if (hit := [s for s in _sentences(rec["text"]) if whole.search(s)])), None)


def _strings(value: Any) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _json(text: Any) -> dict[str, Any] | None:
    try:
        rec = json.loads(text)
    except (ValueError, TypeError, RecursionError):
        return None
    return rec if isinstance(rec, dict) else None


def line(rows: list[dict[str, Any]]) -> str:
    """One line a person or an agent can act on."""
    said = ", ".join(f"{clean_line(f['path'], 80)} ({clean_line(f['seat'], 40)})" for f in rows[:_NAMES])
    return said + (f" +{len(rows) - _NAMES}" if len(rows) > _NAMES else "")


def _read(fleet: str, home: str | None) -> tuple[list[dict[str, Any]], Callable[[Any], Any]]:
    import os

    from ..core.log import read_log
    from ..daemon.paths import fleet_dir, fleet_log_path
    from .handoff import _loader

    log = fleet_log_path(fleet, home)
    return (read_log(log)[0] if os.path.isfile(log) else []), _loader(fleet_dir(fleet, home))


def about(fleet: str, home: str | None, path: str) -> str | None:
    """What `tz find --about <path>` says when that file's finished work is stale, else None."""
    from ..core.types import scopes_intersect

    rows = [f for f in finished(*_read(fleet, home)) if scopes_intersect([f["path"]], [path])]
    if not rows:
        return None
    old = rows[-1]["under"]
    return f"stale: {line(rows)} finished under an earlier direction, seq={old['seq']} \"{clean_line(old['text'], 120)}\". Check it against the one in tz brief"


def unsaid(fleet: str, home: str | None, used: list[str]) -> str | None:
    """Why `tz done --used` cannot take these words, or None. Asked before anything is released."""
    events, load = _read(fleet, home)
    if not events:  # a machine that keeps no copy of the log cannot check them
        return None
    steers = [rec for ev in events if ev.get("kind") == "claim" and isinstance(ev.get("body"), dict) and ev["body"].get("key") == STEER_KEY
              and ev["body"].get("kind") == "decision" and ev["body"].get("body") is not None and (rec := _record(ev, load)) and not rec["answers"]]
    lost = [u for u in used if not (parts := _sentences(u)) or not all(_find(p, steers) for p in parts)]
    if not lost:
        return None
    return f"no direction says \"{clean_line(lost[0], 80)}\"" + (f". The direction is: \"{clean_line(steers[-1]['text'], 300)}\"" if steers else ". This fleet has none yet")


def redo(fleet: str, home: str | None, since: int = 0) -> tuple[list[str], int]:
    """Offer a task for each listed file that was finished after seq `since`, when the direction was set with --redo: the paths
    offered, and how many were left out. The task's key names the file and the direction, so a file is offered once for each
    direction, whoever asks and however its redo ends. That and the cap bound what a fleet of paid agents can spend on it."""
    from .handoff import fold
    from .verbs import _rpc

    events, load = _read(fleet, home)
    now = fold(events, load)["direction"]
    if not now or not now.get("redo") or not now.get("address"):
        return [], 0
    rows = [f for f in finished(events, load) if f["seq"] > (now["seq"] if since < 0 else since)][::-1]
    calls = []
    for f in rows[:REDO_MOST]:
        spot = f["path"] if len(f["path"]) <= 160 else hashlib.sha256(f["path"].encode()).hexdigest()
        text = (f"{clean_line(f['path'], 300)}: check it against the direction, which is now \"{clean_line(now['text'], 400)}\". {clean_line(f['seat'], 40)} finished it under "
                f"\"{clean_line(f['under']['text'], 400)}\". Claim it, change what no longer fits, and finish it again even when nothing had to change: "
                "tz done \"what you did\" --used \"<the words of the direction it used>\"")
        calls.append(("spawn", {"objective": text, "agent": None, "key": f"redo/{now['address'].rsplit('/', 1)[-1]}/{spot}", "named": False}))
    said = _rpc(fleet, home, calls) if calls else []
    return [f["path"] for f, res in zip(rows, said) if "ok" in res], len(rows) - len(calls)


def redo_late(fleet: str, home: str | None) -> list[str]:
    """After a `tz done`: the work it finished too late to be offered with the direction itself. One short question to the daemon
    unless the direction was set with --redo."""
    from .verbs import _rpc

    [res] = _rpc(fleet, home, [("find", {"key": STEER_KEY, "limit": 1})])
    head = str(((res.get("ok") or [{}])[0]).get("head") or "")
    return redo(fleet, home, since=-1)[0] if '"redo": true' in head or '"answers": "' in head else []

"""Whether mail was opened, and whether the agents at work have the current direction. Both are read from the log on the
caller's side: a `call` record lists the mail its seat was handed in full (`told_inbox`) and the records it was shown
(`told_state`). Nothing here is a rule. It answers a seat that asks.

    tz get tz://<fleet>/msg/<id>  ─► receipt()  ─► "read: ben opened it 2m after it was sent" | "unread: sent 40m ago, ..."
    tz brief                      ─► waiting()  ─► "sent m12 ben 40m unread: ben is closed (...)" for the reader's own mail
    tz agents                     ─► in_sync()  ─► "in sync: 16 of 17 agents active in the last 30m were shown the direction"

Opened means `tz recv` handed it over in full, or the seat answered it. The one-line preview in `tz brief` does not count.
"""
from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from datetime import datetime
from typing import Any

from ..ui.text import clean_line
from .output import ago

WAIT_S = 15 * 60.0  # own mail unopened for this long is said in the sender's brief
DAY_S = 86_400.0
LIVE_S = 30 * 60.0  # an agent with a tz call this recent is at work
NO_READER = 25  # this many unopened and still acting: nothing reads that mailbox
_SHOWN = 3


def _t(raw: object) -> float:
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def fold(events: list[dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Every direct message by id, and what the log says of each agent: {last, calls, closed, joined}.
    A message row: {id, from, to, t, ask, notice, state: read|unread|cancelled, read_t, answered, calls_at}."""
    mail: dict[str, dict[str, Any]] = {}
    seats: dict[str, dict[str, Any]] = {}

    def seat(name: str) -> dict[str, Any]:
        return seats.setdefault(name, {"last": 0.0, "calls": 0, "closed": "", "joined": False})

    def opened(mid: str, who: str, t: float, answered: bool = False) -> None:
        row = mail.get(mid)
        if row is not None and row["to"] == who and row["state"] == "unread":
            row.update(state="read", read_t=t, answered=answered)

    for ev in events:
        body = ev.get("body") if isinstance(ev.get("body"), dict) else {}
        kind, who = ev.get("kind"), str(ev.get("agent") or "")
        t = _t(ev.get("t"))
        if who:
            s = seat(who)
            s["last"] = max(s["last"], t)
            if kind == "call":
                s["calls"] += 1
            elif kind == "seat.join":
                s.update(joined=True, closed="")
            elif kind == "seat.gone" and body.get("closed"):
                s["closed"] = str(body.get("why") or "closed")
        if kind == "call":
            for told in body.get("told_inbox") or []:
                if isinstance(told, list) and told:
                    opened(str(told[0]).rsplit("/", 1)[-1], who, t)
        elif kind == "msg":
            if isinstance(body.get("re"), str):  # naming it in `re` proves the seat has it
                opened(body["re"].rsplit("/", 1)[-1], who, t, True)
            to = body.get("target")
            if body.get("target_kind") in ("agent", "name") and isinstance(to, str) and to != who and body.get("id"):
                mail[str(body["id"])] = {"id": str(body["id"]), "from": who, "to": to, "t": t, "ask": bool(body.get("ask")), "notice": bool(body.get("notice")),
                                         "state": "unread", "read_t": None, "answered": False, "calls_at": seat(to)["calls"]}
        elif kind == "msg.cancel" and (row := mail.get(str(body.get("id")))) is not None and row["state"] == "unread":
            row["state"] = "cancelled"
    return mail, seats


def why_unread(row: dict[str, Any], mail: dict[str, dict[str, Any]], seats: dict[str, dict[str, Any]], now: float, waiting: Collection[str] = ()) -> str:
    """One sentence on why `row` sits unopened, from what the log says of the seat it went to."""
    to = row["to"]
    name = clean_line(to)
    s = seats.get(to)
    if s is None or not (s["joined"] or s["last"]):
        return f"no agent named {name} has joined this fleet"
    if s["closed"]:
        return f"{name} is closed ({clean_line(s['closed'], 60)}). It reads it when it is back"
    since = s["calls"] - row["calls_at"]
    pile = [m for m in mail.values() if m["to"] == to and m["state"] == "unread"]
    if since and len(pile) >= NO_READER:
        return f"{name} keeps working and has {len(pile)} unopened, the oldest from {ago(now - min(m['t'] for m in pile))} ago. Nothing reads that mailbox"
    last = f"last tz call {ago(now - s['last'])} ago"
    if to in waiting:
        return f"{name} is between turns ({last}). Its hook wakes it for an ask or a message, not for a notice about a record"
    if since:
        return f"{name} made {since} tz call{'s' * (since != 1)} since ({last}) and has not opened its mail"
    return f"{name} has made no tz call since ({last}). Nothing wakes it"


def receipt(events: list[dict[str, Any]], mid: str, now: float, waiting: Collection[str] = ()) -> dict[str, Any] | None:
    """{state, to, sent_s, read_s?, why?, line} for one direct message, or None for an id that is no direct message."""
    mail, seats = fold(events)
    row = mail.get(mid)
    if row is None:
        return None
    to = clean_line(row["to"])
    out: dict[str, Any] = {"state": row["state"], "to": row["to"], "sent_s": round(max(0.0, now - row["t"]))}
    if row["state"] == "read":
        out["read_s"] = round(max(0.0, row["read_t"] - row["t"]))
        out["line"] = f"read: {to} {'answered' if row['answered'] else 'opened'} it {ago(out['read_s'])} after it was sent"
    elif row["state"] == "cancelled":
        out["line"] = "cancelled: its sender took it back before it was opened"
    else:
        out["why"] = why_unread(row, mail, seats, now, waiting)
        out["line"] = f"unread: sent {ago(out['sent_s'])} ago, not opened by {to}. {out['why']}"
    return out


def waiting(events: list[dict[str, Any]], me: str, now: float, hooked: Collection[str] = (), said: Collection[str] = ()) -> list[dict[str, Any]]:
    """`tz brief`: the reader's own words that sit unopened after 15 minutes, one row per seat: {to, ids, sent_s, why, line}.
    A message in `said` was listed by an earlier brief and is not said twice. A notice tz wrote for a record is left out:
    the record is on the log whether the mail is opened or not."""
    mail, seats = fold(events)
    late: dict[str, list[dict[str, Any]]] = {}
    for row in mail.values():
        if row["from"] == me and row["state"] == "unread" and not row["notice"] and row["id"] not in said and WAIT_S <= now - row["t"] <= DAY_S:
            late.setdefault(row["to"], []).append(row)
    out = []
    for to, rows in sorted(late.items(), key=lambda kv: -max(r["t"] for r in kv[1]))[:_SHOWN]:
        first = min(rows, key=lambda r: r["t"])
        why = why_unread(first, mail, seats, now, hooked)
        ids = " ".join(clean_line(r["id"]) for r in rows[:4]) + (f" +{len(rows) - 4}" if len(rows) > 4 else "")
        out.append({"to": to, "ids": [r["id"] for r in rows], "sent_s": round(now - first["t"]), "why": why,
                    "line": f"sent {ids} {clean_line(to)} {ago(now - first['t'])} unread: {why}"})
    return out


def told_seats(events: list[dict[str, Any]], address: str, since: int, briefed: Mapping[str, int] | None = None) -> dict[str, tuple[int, float]]:
    """{seat: (seq, time)} of the first sign that each seat was told the direction at `address`, written at seq `since`: its own
    `seat/<seat>/heard` record (cli/heard.py), which may name the seq it was told `at`, a tz reply that carried it, or a record
    that cites it. A seat known only by `briefed`, the log seq its last brief on this computer read to, counts as told when the
    direction was written."""
    out: dict[str, tuple[int, float]] = {}
    at = 0.0
    for ev in events:
        seq = int(ev.get("seq") or 0)
        if seq < since:
            continue
        at = at or _t(ev.get("t"))
        body, who, kind = ev.get("body") if isinstance(ev.get("body"), dict) else {}, str(ev.get("agent") or ""), ev.get("kind")
        if who in out or kind not in ("call", "claim"):
            continue
        if kind == "claim" and body.get("key") == f"seat/{who}/heard":
            try:
                told = json.loads(body.get("body") or "")
                if told["direction"] == address:
                    out[who] = (min(seq, max(since, int(told.get("at") or seq))), _t(ev.get("t")))
            except (ValueError, TypeError, KeyError, RecursionError):
                pass  # not one tz wrote
        elif (any(isinstance(told, list) and told and told[0] == address for told in body.get("told_state") or []) if kind == "call" else address in (body.get("cites") or [])):
            out[who] = (seq, _t(ev.get("t")))
    for seat, seq in (briefed or {}).items():
        if seq >= since > 0:
            out.setdefault(seat, (since, at))
    return out


def in_sync(events: list[dict[str, Any]], direction: dict[str, Any] | None, rows: list[dict[str, Any]], briefed: Mapping[str, int] | None = None) -> dict[str, Any] | None:
    """How many of the agents at work were shown the current direction, and how many cited it. Sets `direction` on each
    row of `rows` (tz agents) to cited, shown or unseen. None when there is no direction.
    Shown: the seat ran `tz brief` after that revision was written (`briefed`: the log seq its last brief read to), or its
    hook, a tz command, a wait or a reply from tz said it. Cited: the seat named it on a record it wrote, as `tz done --cites` does."""
    address = (direction or {}).get("address")
    if not isinstance(address, str) or not address:
        return None
    since = int((direction or {}).get("seq") or 0)
    shown = {str((direction or {}).get("by") or "")} | set(told_seats(events, address, since, briefed))
    cited = {str(ev.get("agent")) for ev in events if int(ev.get("seq") or 0) >= since and ev.get("kind") == "claim"
             and isinstance(ev.get("body"), dict) and address in (ev["body"].get("cites") or [])}
    live = []
    for r in rows:
        r["direction"] = "cited" if r["seat"] in cited else "shown" if r["seat"] in shown else "unseen"
        if r.get("joined", True) and not r.get("closed") and not r.get("thread") and r.get("state") != "gone" and r.get("acted_s") is not None and r["acted_s"] <= LIVE_S:
            live.append(r)
    return {"direction": address, "live": len(live), "shown": sum(1 for r in live if r["direction"] != "unseen"), "cited": sum(1 for r in live if r["direction"] == "cited"),
            "unseen": [r["seat"] for r in live if r["direction"] == "unseen"]}


def sync_line(sync: dict[str, Any] | None) -> str:
    if not sync or not sync["live"]:
        return ""
    unseen = sync["unseen"]
    names = ", ".join(clean_line(s) for s in unseen[:6]) + (f" +{len(unseen) - 6}" if len(unseen) > 6 else "")
    return (f"in sync: {sync['shown']} of {sync['live']} agents active in the last {ago(LIVE_S)} were shown the current direction, {sync['cited']} cited it"
            + (f". Not shown: {names}" if unseen else ""))

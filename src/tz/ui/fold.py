"""The log folded into plain words: seats, work threads and a readable event feed. The narrator reads it.

Pure functions over events and leases, no clock, plus `Reader`, which loads the log and the leases of one fleet.
It never joins the daemon.
"""

from __future__ import annotations

import os
import re
import time
from typing import Any

from ..core.types import SYSTEM_NAMES, head_line
from . import top

WORK_PREFIXES = ("handback/", "contract/", "finding/", "rule/")
DIGEST_KEY = "status/digest"
DEFAULT_WINDOW = 6 * 3600.0
THREAD_PREFIXES = ("knowledge/", "contract/", "handback/", "finding/", "status/", "proposal/", "frontier/", "dead-end/", "handover/")


def public(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop what sits behind a board wall: claims put on a board and messages sent to one."""
    out = []
    for ev in events:
        body = ev.get("body") if isinstance(ev, dict) else None
        if isinstance(body, dict) and (body.get("board") is not None or body.get("target_kind") == "board"):
            continue
        out.append(ev)
    return out


def _feed_words(ev: dict[str, Any], body: dict[str, Any], kind: str) -> str | None:
    who = top.short(ev.get("agent") or "?")
    if kind == "refused":
        return f"{who} was refused {body.get('tool') or '?'}: {head_line(body.get('reason') or '', 100)}"
    if kind == "seat.join":
        return f"{who} joined"
    if kind == "seat.gone":
        return f"{who} left"
    if kind == "fleet.open":
        return "daemon opened the fleet"
    if kind == "fleet.close":
        return "daemon closed the fleet"
    return None if kind in top._QUIET else top._words(ev, body, kind)


_NOTICE = re.compile(r"^(\S+/\S+) from \S+: (.*)$", re.S)


def _thread_slug(key: str) -> str:
    """`handback/daemon-reopen` and `contract/daemon-reopen` are one thread: `daemon-reopen`."""
    return key.split("/", 1)[1] if key.startswith(THREAD_PREFIXES) and "/" in key else ""


def fold(fleet: str, events: list[dict], leases: dict[str, dict], now: float, *, daemon: bool = False, keep: set[str] | None = None) -> dict[str, Any]:
    """Seats, their threads and open work, from the log and leases. No files, no clock.

    Each agent's `thread` is the work slug it last posted on: `contract/x`, `handback/x` and
    `status/x` share thread `x`, and a claim that cites one of them counts for its thread.
    """
    snap = top.build(fleet, events, leases, now, daemon=daemon, keep=1)
    seats: dict[str, dict[str, Any]] = {}
    keyed: dict[str, dict[str, Any]] = {}
    ids: dict[str, str] = {}  # claim id -> the key it holds, so `replaces` and `cites` can find it
    for ev in events:
        if not isinstance(ev, dict):
            continue
        kind = str(ev.get("kind") or "")
        body = ev.get("body") if isinstance(ev.get("body"), dict) else {}
        when = top._ts(ev.get("t"), now)
        seq = ev.get("seq") if isinstance(ev.get("seq"), int) else 0
        agent = ev.get("agent")
        if kind in ("fleet.open", "fleet.close"):  # a restart drops every connection
            for row in seats.values():
                if row["open"] or row.get("cut") is not None:
                    row["cut"] = when  # the restart closed this seat, not the agent
                row["open"] = set()
        row = None
        if isinstance(agent, str) and agent and agent not in SYSTEM_NAMES:
            row = seats.setdefault(agent, {"seen": 0.0, "did": "", "open": set(), "role": "", "harness": "", "thread": "", "status": ""})
            if kind != "seat.gone":  # the daemon writes this for a seat it reaps, so it is not the seat's own act
                row["seen"] = max(row["seen"], when)
            seat = body.get("seat") if isinstance(body.get("seat"), str) else None  # a bad seat field must not break the page
            if kind == "seat.join":
                row["open"].add(seat)
                row.pop("cut", None)
                row["role"] = str(body.get("role") or "")
                row["harness"] = str(body.get("harness") or row["harness"])
            elif kind == "seat.gone":
                row["open"].discard(seat)
                row.pop("cut", None)
        if kind != "claim" or body.get("board") is not None:
            if row is not None and kind != "claim" and not kind.startswith(("seat.", "fleet.")) and (words := _feed_words(ev, body, kind)):
                row["did"] = words
            continue  # a board is a wall: only the public board is folded
        key = body.get("key") if isinstance(body.get("key"), str) else ""
        live_value = body.get("body") is not None
        if (old := _claim_id(body.get("replaces"))) and (gone := ids.pop(old, None)):
            keyed.pop(gone, None)  # a claim retired by `replaces` leaves too, whatever its key
        thread = _thread_slug(key)
        if not thread:
            thread = next((_thread_slug(ids[c]) for c in map(_claim_id, body.get("cites") if isinstance(body.get("cites"), list) else []) if c in ids and _thread_slug(ids[c])), "")
        if key and not live_value:
            keyed.pop(key, None)
        elif key.startswith(WORK_PREFIXES):
            keyed[key] = {"key": key, "who": top.short(agent or "?"), "t": when, "seq": seq, "body": body.get("body")}
        if key and live_value:
            ids[str(body.get("id"))] = key
        if row is not None:
            if thread and not key.startswith(("claim/", "ask/", "done/")) and key != DIGEST_KEY:
                row["thread"] = thread
            if key.startswith("status/") and key != DIGEST_KEY and live_value:
                row["status"] = head_line(body.get("body"), 120)
            if words := _feed_words(ev, body, kind):
                row["did"] = words
    live = [w for w in snap.work if w.live and (keep is None or w.seat in keep)]  # keep: the agents the filter lets through
    for w in live:  # a renewed lease is a sign of life too
        for name, row in seats.items():
            if top.short(name) == w.seat:
                row["seen"] = max(row["seen"], w.ts)
    return {
        "fleet": fleet,
        "now": now,
        "seq": snap.seq,
        "seats": sorted(
            (
                {
                    "name": top.short(name),
                    "role": row["role"],
                    "harness": row["harness"] or "unknown",
                    "seen": row["seen"],
                    "online": bool(daemon and (row["open"] or (row.get("cut") is not None and row["seen"] > row["cut"] and now - row["seen"] <= top.ACTIVE_S))),  # a seat cut by a restart that still writes has not left
                    "active": now - row["seen"] <= top.ACTIVE_S,
                    "did": row["did"],
                    "thread": row["thread"],
                    "status": row["status"],
                    "files": [w.target for w in live if w.seat == top.short(name)],
                    "intent": next((w.intent for w in live if w.seat == top.short(name)), ""),
                }
                for name, row in seats.items()
            ),
            key=lambda s: -s["seen"],
        ),
        "leases": [{"seat": w.seat, "target": w.target, "intent": w.intent, "t": w.ts, "overlaps": w.overlaps} for w in live],
        "asks": [{"asker": a, "target": b, "text": c, "t": d} for a, b, c, d in snap.asks],
        "work": sorted(
            ({"key": v["key"], "kind": v["key"].split("/", 1)[0], "who": v["who"], "t": v["t"], "seq": v["seq"], "head": head_line(v["body"], 160)} for v in keyed.values()),
            key=lambda v: -v["seq"],
        ),
    }


def _claim_id(address: object) -> str:
    """`tz://<fleet>/claim/<id>` -> `<id>`, else ""."""
    parts = address.split("/") if isinstance(address, str) else []
    return parts[-1] if len(parts) >= 2 and parts[-2] == "claim" else ""


PAIR_S = 2.0  # `tz claim` writes its grants and its `claim/<agent>/<path>` posts in one command, this close together


def grant_table(events: list[dict], now: float) -> tuple[dict[int, str], dict[str, dict[str, Any]]]:
    """Every resource grant in the log, in the order taken. Pure.

    First: seq -> text for a grant taken with no `claim/<agent>/<path>` post beside it (`acquire_resource` over MCP).
    `tz claim` writes both, and its post is the row. Second: grant id -> {who, scope, note, t, ends, open, closed}.
    `open` is False once the grant is released or taken again by its holder, and `closed` is when. A grant still
    `open` whose `ends` has passed ran out: the log has no line for that.
    """
    posts: dict[str, list[float]] = {}  # agent -> when it posted a `claim/<agent>/...`
    for ev in events:
        body = ev.get("body") if isinstance(ev.get("body"), dict) else {}
        if ev.get("kind") == "claim" and str(body.get("key") or "").startswith("claim/") and body.get("body") is not None:
            posts.setdefault(str(ev.get("agent") or ""), []).append(top._ts(ev.get("t"), now))
    taken: dict[int, str] = {}
    grants: dict[str, dict[str, Any]] = {}
    for ev in events:
        body = ev.get("body") if isinstance(ev.get("body"), dict) else {}
        if ev.get("kind") != "resource.tx":
            continue
        op, gid, t = body.get("op"), str(body.get("id") or ""), top._ts(ev.get("t"), now)
        if op == "acquire":
            who, scope = str(body.get("holder") or ev.get("agent") or "?"), str(body.get("scope") or "?")
            for old in grants.values():  # the same agent took the same scope again: the old grant is replaced, not lost
                if old["open"] and (old["who"], old["scope"]) == (who, scope):
                    old.update(open=False, closed=t)
            grants[gid] = {"who": who, "scope": scope, "note": head_line(body.get("note") or "", 80), "t": t,
                           "ends": top._num(body.get("expires_ms")) / 1000.0, "open": True, "closed": None}
            if isinstance(ev.get("seq"), int) and not any(abs(t - x) <= PAIR_S for x in posts.get(who, ())):
                taken[ev["seq"]] = f"claimed {scope}: {grants[gid]['note']}".rstrip(": ")
        elif op == "renew":
            for g in filter(None, map(grants.get, [gid, *(body.get("also") if isinstance(body.get("also"), list) else [])])):
                g["ends"] = max(g["ends"], top._num(body.get("expires_ms")) / 1000.0)
        elif op == "expire" and gid in grants:
            grants[gid]["ends"] = min(grants[gid]["ends"], top._num(body.get("expires_ms")) / 1000.0)
        elif op == "release" and gid in grants:
            grants[gid].update(open=False, closed=t)
    return taken, grants


def ran_out(grant: dict[str, Any], now: float) -> bool:
    """The grant's time passed with no release."""
    return bool(grant["open"] and 0 < grant["ends"] <= now)


def _grant_rows(events: list[dict], now: float) -> tuple[dict[int, str], list[tuple[float, str, str]]]:
    """What the claim rows miss about resource grants: `grant_table`'s first value, and (when, holder, text) for each
    grant that ran out with no release. The row is placed at the grant's own last expiry time."""
    taken, grants = grant_table(events, now)
    return taken, sorted((g["ends"], top.short(g["who"]), f"claim on {g['scope']} ran out: not renewed, not released") for g in grants.values() if ran_out(g, now))


def log_rows(events: list[dict], start: float, now: float, *, calls: bool = False, width: int = 200) -> list[dict[str, Any]]:
    """The log since `start` in plain words, oldest first. One message to many agents within a minute is one broadcast row."""
    rows: list[dict[str, Any]] = []
    talk: dict[tuple[str, str], dict[str, Any]] = {}  # (sender, text) -> its row, to fold a broadcast
    taken, ran_out = _grant_rows(events, now)
    for ev in events:
        t = top._ts(ev.get("t"), now)
        while ran_out and ran_out[0][0] <= t:  # a claim that ran out goes where its expiry falls, before what came after
            at, who, text = ran_out.pop(0)
            if at >= start:
                rows.append({"seq": None, "t": at, "who": who, "kind": "blocked", "to": [], "text": text})
        if t < start:
            continue
        kind = str(ev.get("kind") or "")
        body = ev.get("body") if isinstance(ev.get("body"), dict) else {}
        agent = top.short(str(ev.get("agent") or "fleet"))
        if ev.get("seq") in taken:
            rows.append({"seq": ev["seq"], "t": t, "who": agent, "kind": "edit", "to": [], "text": head_line(taken[ev["seq"]], width)})
            continue
        if kind == "msg":
            to, said = top.short(str(body.get("to") or "?")), head_line(body.get("body"), width)
            seen = talk.get((agent, said))
            if seen and t - seen["t"] <= 60:
                seen["to"].append(to)
                continue
            note = _NOTICE.match(said)  # a post's wake notice: "<key> from <agent>: <text>"
            rows.append({"seq": ev.get("seq"), "t": t, "who": agent, "kind": "talk", "to": [to], "text": f"{note.group(1)}  {note.group(2)}" if note else said})
            talk[(agent, said)] = rows[-1]
            continue
        if kind == "call" and not calls:
            continue
        if kind == "call":
            text, group = f"called {body.get('tool') or '?'}", "call"
        else:
            words = _feed_words(ev, body, kind)
            if not words:
                continue
            key = str(body.get("key") or "")
            group = ("edit" if key.startswith("claim/") else "ask" if key.startswith("ask/") else "post") if kind == "claim" else \
                "blocked" if kind == "refused" or body.get("op") == "refuse" else "join" if kind in ("seat.join", "seat.gone") else "other"
            text = words[len(agent) + 1:] if words.startswith(agent + " ") else words
        rows.append({"seq": ev.get("seq"), "t": t, "who": agent, "kind": group, "to": [], "text": head_line(text, width)})
    rows += [{"seq": None, "t": at, "who": who, "kind": "blocked", "to": [], "text": text} for at, who, text in ran_out if at >= start]
    for row in rows:
        row["broadcast"] = len(row["to"]) > 1
    return rows



class Reader:
    """Holds the parsed log and leases of one fleet, and reads them again only when a file moves."""

    def __init__(self, fleet: str, home: str | None = None) -> None:
        self.fleet, self.home = fleet, home
        self._at: tuple | None = None
        self._events: list[dict] = []
        self._leases: dict[str, dict] = {}

    def _load(self) -> tuple[list[dict], dict[str, dict]]:
        from ..core.log import read_log
        from ..daemon.leases import rows_from_events
        from ..daemon.paths import fleet_dir

        at = top.sources(self.fleet, self.home)
        if at != self._at:
            path = os.path.join(fleet_dir(self.fleet, self.home), "log.jsonl")
            raw = read_log(path)[0] if os.path.isfile(path) else []
            self._events = public(raw)
            self._leases = rows_from_events(self.fleet, raw, home=self.home)
            self._at = at
        return self._events, self._leases

    def state(self, now: float | None = None) -> dict[str, Any]:
        events, leases = self._load()
        return fold(self.fleet, events, leases, time.time() if now is None else now)

    def log(self, window: float = DEFAULT_WINDOW, now: float | None = None, calls: bool = False, limit: int = 1000, width: int = 200) -> dict[str, Any]:
        """The log in plain words, newest first, at most `limit` rows. `total` counts every row in the window."""
        now = time.time() if now is None else now
        rows = log_rows(self._load()[0], now - window, now, calls=calls, width=width)
        return {"rows": rows[-limit:][::-1], "total": len(rows), "now": now, "window": window}

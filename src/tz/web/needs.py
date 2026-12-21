"""The Fleet view: what needs the person, what tz handled alone, and how each send landed.

Pure: everything here reads one folded State plus a Pulse of recent acts. Sending is page.py's.
Every button names a seat. Work that needs a new owner goes to the fixed seat `coordinator` as a recorded ask, which a
configured driver may start a worker for once that seat is closed. A quiet seat keeps its work: quiet means unknown.
Nothing here wakes anyone or costs money. A row's id seals the exact recipients and text the person previewed, so a send
whose row changed since is refused, never redirected.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Callable

from tz.cli.wake import ACTIVE_S, seat_state
from tz.core.types import SYSTEM_NAMES
from tz.ui.top import _ts

from .reader import DAY, KEY, safe

QUIET_S = 15 * 60  # a seat's state is wake.seat_state's. This only says when a quiet seat holding work becomes a row for the person
SPAN_S = 2 * 3600  # how far back the agent timeline goes
COORDINATOR = "coordinator"  # the fixed seat that takes work a quiet seat may have dropped
PREFIX = "fleet:"
SENT = "sent:"  # this machine's note of which message each sealed row sent: sent:<row id>:<message id>


class Pulse:
    """Per seat: the seq and time of its last act, its passed and failed checks, and recent act times."""

    def __init__(self) -> None:
        self.last: dict[str, int] = {}
        self.checks: dict[str, list[tuple[int, bool, float]]] = {}
        self.ticks: dict[str, list[tuple[float, str]]] = {}

    def fold(self, ev: dict[str, Any]) -> None:
        who, kind = ev.get("agent"), ev["kind"]
        if not isinstance(who, str) or who in SYSTEM_NAMES or kind in ("msg.read", "seat.gone", "worker.lost", "worker.offer"):
            return
        self.last[who] = ev["seq"]
        at = _ts(ev["t"], 0)
        if kind == "check.run" and isinstance(ev.get("body"), dict):
            log = self.checks.setdefault(who, [])
            log.append((ev["seq"], bool(ev["body"].get("ok")), at))
            del log[:-40]
        if kind in ("claim", "resource.tx", "check.run", "commit") or kind.startswith("task."):
            mark = "check" if kind == "check.run" and ev["body"].get("ok") else "work"
            log2 = self.ticks.setdefault(who, [])
            log2.append((at, mark))
            del log2[:-200]


def hid(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()[:12]


def same_question(a: str, b: str) -> bool:
    """Two asks are one question only when their text matches, ignoring case, spacing and end punctuation. Near misses
    stay apart: two asks to push different commits read alike and must not share one answer."""
    def norm(t: str) -> str:
        return " ".join(t.lower().split()).rstrip(" .?!")
    return bool(norm(a)) and norm(a) == norm(b)


def seal(row: dict[str, Any], extra: str = "") -> dict[str, Any]:
    """Give a row the id that names exactly what its buttons send: each recipient, text and reply address."""
    what = [[o["id"], [[m["to"]["seat"], m.get("text", ""), m.get("re") or "", bool(m.get("ask"))] for m in o["messages"]]] for o in row["options"]]
    row["id"] = hid(row["kind"] + ":" + extra + ":" + json.dumps(what, sort_keys=True))
    return row


def ago(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s}s" if s < 60 else f"{s // 60} min" if s < 3600 else f"{s // 3600}h" if s < DAY else f"{s // DAY}d"


class Fleet:
    """One read of the fleet for the Fleet view. Build it, then call view() or find()."""

    def __init__(self, state: Any, pulse: Pulse, me: str, now: float, aside: frozenset[str] = frozenset()) -> None:
        self.s, self.p, self.me, self.now, self.aside = state, pulse, me, now, aside
        self.agents = state.seats.agents
        self.status: dict[str, str] = {}
        self.notes: list[dict[str, Any]] = []
        self.done: list[dict[str, Any]] = []
        for r in state.claims.claims.values():  # one pass: the claim table is the biggest thing in State
            key = r["key"]
            if r["board"] is not None or not isinstance(key, str) or not isinstance(r["body"], str):
                continue
            recent = now - _ts(r["t"], 0) <= DAY
            if key.startswith("handled/") and recent:
                self.done.append(r)
            if not r["active"]:
                continue
            if key.startswith("status/"):
                self.status[key[7:]] = safe(r["body"], 160)
            elif key.startswith(("change/", "contract/")) and r["about"] and recent:
                self.notes.append(r)
        self.grants: dict[str, list[str]] = {}
        for g in state.resources.active(now_ms=int(now * 1000)):
            if g.get("board") is None and isinstance(g.get("holder"), str):
                self.grants.setdefault(g["holder"], []).append(g["scope"])

    # who is who

    def heard(self, seat: str) -> float:
        t = self.s.heard.get(seat)
        return _ts(t, 0) if t else 0

    def closed(self, seat: str) -> bool:
        return bool(self.agents.get(seat, {}).get("closed"))

    def state(self, seat: str) -> str:
        """closed, active or quiet, as wake.seat_state says; absent when it never joined. Quiet is unknown, not gone."""
        if seat not in self.agents:
            return "absent"
        return seat_state(dict(closed=self.agents[seat].get("closed")), self.now, self.heard(seat) or None)

    def target(self, seat: str) -> dict[str, Any]:
        st = self.state(seat)
        why = {"active": "active now", "quiet": "open, no reply yet", "closed": "closed: a configured driver may start it",
               "absent": "not here yet: a configured driver may start it"}[st]
        return dict(seat=seat, label=seat, state=st, why=why)

    def working(self, seat: str) -> bool:
        return not self.closed(seat) and (self.now - self.heard(seat) <= QUIET_S)

    def plan_of(self, seat: str) -> str:
        if seat in self.status:
            return self.status[seat].rstrip(".")
        for tid in self.s.tasks.open_held.get(seat, ()):
            t = self.s.tasks.tasks.get(tid) or {}
            if t.get("objective"):
                return safe(t["objective"], 160).rstrip(".")
        return ""

    def sent(self) -> dict[str, list[dict[str, Any]]]:
        """Messages the person sent from this view, by row id, as this machine noted them. A row id whose messages are
        not in the log yet counts as sent, with no messages, so a second click cannot repeat it."""
        out: dict[str, list[dict[str, Any]]] = {}
        for k in self.aside:
            if k.startswith(SENT) and k.count(":") == 2:
                _, rid, mid = k.split(":")
                m = self.s.messages.messages.get(mid)
                got = out.setdefault(rid, [])
                if m is not None and m["from"] == self.me and self.now - _ts(m["t"], 0) <= DAY:
                    got.append(m)
        return out

    def live(self) -> set[str]:
        """Row ids sent and not all taken back."""
        known = set(self.s.messages.messages)
        live = set()
        for k in self.aside:
            if k.startswith(SENT) and k.count(":") == 2:
                _, rid, mid = k.split(":")
                if mid not in known or not self.s.messages.messages[mid]["cancelled"]:
                    live.add(rid)
        return live

    # what needs the person

    def needs(self) -> list[dict[str, Any]]:
        rows = [*self.clashes(), *self.handoffs(), *self.asks(), *self.syncs()]
        done = self.live()
        return [r for r in rows if r["id"] not in done and PREFIX + r["id"] not in self.aside]

    def clashes(self) -> list[dict[str, Any]]:
        by_scope: dict[str, list[str]] = {}
        for seat, scopes in self.grants.items():
            for sc in scopes:
                if seat not in by_scope.setdefault(sc, []):
                    by_scope[sc].append(seat)
        rows = []
        for sc, seats in sorted(by_scope.items()):
            if len(seats) < 2:
                continue
            a, b = sorted(seats[:2], key=lambda x: -self.heard(x))
            options = []
            for first, then in ((a, b), (b, a)):
                tf, tt = self.target(first), self.target(then)
                options.append(dict(id=first, label=f"{first} first", messages=[
                    dict(to=tt, text=f"Pause on {sc}. {first} goes first. Run tz wait {sc}, then carry on."),
                    dict(to=tf, text=f"You go first on {sc}. {then} waits for you. Run tz done {sc} when you finish.")]))
            rows.append(seal(dict(kind="clash", title=f"{a} and {b} edit {sc}", files=[sc], seats=[a, b],
                                  sub="Both hold it now. Pick who goes first.", options=options)))
        return rows

    def handoffs(self) -> list[dict[str, Any]]:
        rows = []
        for seat, info in self.agents.items():
            if seat == self.me or seat in SYSTEM_NAMES or info.get("closed") or not KEY.fullmatch(seat):
                continue
            files = self.grants.get(seat, [])
            tasks = list(self.s.tasks.open_held.get(seat, ()))
            quiet = self.now - self.heard(seat)
            if not (files or tasks) or quiet < QUIET_S or quiet > 7 * DAY:
                continue
            what = self.plan_of(seat) or (f"work on {files[0]}" if files else "its task")
            held = ", ".join(files[:3]) + (f" and {len(files) - 3} more" if len(files) > 3 else "")
            rows.append(seal(dict(kind="handoff", title=f"{seat} is quiet holding work", seats=[seat], files=files[:6],
                                  sub=f"No reply for {ago(quiet)}. {what}. It keeps the work until it answers or closes.",
                                  options=self.resume(seat, what, held)), str(int(self.heard(seat)))))
        return rows

    def resume(self, seat: str, what: str, held: str) -> list[dict[str, Any]]:
        """Ask the coordinator to resume a quiet seat's work, or ask the seat itself. Both are recorded asks: a driver
        sees them, and the coordinator checks before anything moves."""
        options = []
        if seat != COORDINATOR:
            options.append(dict(id="handoff", label="Ask coordinator to resume", key="h", messages=[
                dict(to=self.target(COORDINATOR), ask=True, text=f"{seat} is quiet and holds {held or 'a task'}: {what}. It keeps that work until it answers "
                     f"or closes. Ask it first: tz ask {seat}. Resume the work only once {seat} has closed, and tell me what you did.")]))
        options.append(dict(id="wait", label=f"Ask {seat}", messages=[
            dict(to=self.target(seat), ask=True, text=f"Are you still on {what}? You hold {held or 'a task'}. Say where you are: tz put status/{seat}.")]))
        return options

    def asks(self) -> list[dict[str, Any]]:
        open_ = [m for mid in self.s.messages.open_asks.get(self.me, ()) if (m := self.s.messages.messages.get(mid))
                 and not m["cancelled"] and m["answered_by"] is None and m["from"] not in SYSTEM_NAMES and isinstance(m["body"], str)]
        open_.sort(key=lambda m: m["seq"])
        groups: list[list[dict[str, Any]]] = []
        for m in open_:
            g = next((g for g in groups if m["from"] not in {x["from"] for x in g} and same_question(g[0]["body"], m["body"])), None)
            (g.append(m) if g else groups.append([m]))
        rows = []
        for g in groups:
            who = [m["from"] for m in g]
            both = len(g) > 1
            rows.append(seal(dict(kind="answer", seats=who, files=[],
                                  title=f"{' and '.join(who)} ask the same thing" if both else f"{who[0]} asks you",
                                  sub=safe(g[0]["body"], 220), answer=True,
                                  options=[dict(id="answer", label="Answer both" if both else "Answer", messages=[
                                      dict(to=self.target(m["from"]), re=m["address"], text="") for m in g])])))
        return rows

    def syncs(self) -> list[dict[str, Any]]:
        rows = []
        notes = self.notes
        for seat, files in self.grants.items():
            if seat == self.me or self.closed(seat):
                continue
            last = self.p.last.get(seat, 0)
            for r in notes:
                if r["agent"] == seat or r["seq"] <= last:
                    continue
                hit = next((f for f in files for a in r["about"] if f == a or f.startswith(a.rstrip("/") + "/") or a.startswith(f.rstrip("/") + "/")), None)
                if not hit:
                    continue
                head = safe(r["body"], 140)
                rows.append(seal(dict(kind="sync", seats=[seat, r["agent"]], files=[hit],
                                      title=f"{seat} has not seen {r['key']}", sub=f"{r['agent']} changed it after {seat} took {hit}. {head}",
                                      options=[dict(id="sync", label=f"Sync {seat}", messages=[
                                          dict(to=self.target(seat), text=f"{r['key']} changed under {hit}: {head} Read it before your next edit: tz get {r['key']}")]),
                                          dict(id="skip", label="It does not matter", messages=[])]), str(r["seq"])))
                break
        return rows

    # what tz did without the person, and how each send landed

    def handled(self) -> list[dict[str, Any]]:
        out = []
        for r in self.done:
            out.append(dict(at=int(_ts(r["t"], 0)), what=safe(r["body"], 200), who="tz" if r["agent"] in SYSTEM_NAMES else r["agent"], seq=r["seq"]))
        for seat, info in self.agents.items():
            why = info.get("closed") or ""
            if isinstance(why, str) and "closed by _tz" in why and info.get("last_t") and self.now - _ts(info["last_t"], 0) <= DAY:
                out.append(dict(at=int(_ts(info["last_t"], 0)), what=f"Closed {seat}: {safe(why, 140)}", who="tz", seq=0))
        out.sort(key=lambda h: -h["at"])
        return out[:40]

    def read(self, seat: str, m: dict[str, Any]) -> bool:
        a = self.agents.get(seat) or {}
        return a.get("inbox_mark", 0) >= m["seq"] or m["address"] in (a.get("inbox_ahead") or {})

    def progress(self, m: dict[str, Any]) -> dict[str, Any]:
        """How one sent message landed, from the log alone: seen (the recipient read it), replied (a message from the
        recipient that answers it), acted (a later record by the recipient that cites it). Other work is not progress."""
        to = m["target"]
        replied = m["answered_by"] is not None or any(x["from"] == to and x["re"] == m["address"] and not x["cancelled"]
                                                       for x in self.s.messages.messages.values() if x["seq"] > m["seq"])
        acted = any(r["agent"] == to and r["seq"] > m["seq"] and m["address"] in (r.get("cites") or ())
                    for r in self.s.claims.claims.values())
        return dict(seat=to, mid=m["id"], sent=True, seen=self.read(to, m) or replied, replied=replied, acted=acted,
                    ask=bool(m["ask"]), queued=bool(m["ask"]) and not replied, answer=m["re"] is not None)

    def tracker(self) -> list[dict[str, Any]]:
        out = []
        for rid, ms in self.sent().items():
            ms = sorted((m for m in ms if not m["cancelled"]), key=lambda m: m["seq"])
            if not ms:
                continue
            people = [self.progress(m) for m in ms]
            first = ms[0]
            out.append(dict(id=rid, at=int(_ts(first["t"], 0)), title=safe(first["body"], 120), people=people,
                            undo=not any(p["seen"] for p in people) and not any(m["re"] for m in ms)))
        out.sort(key=lambda r: -r["at"])
        return out[:30]

    def seats(self) -> list[dict[str, Any]]:
        out = []
        clash = {s for r in self.clashes() for s in r["seats"]}
        for seat, info in self.agents.items():
            if seat in SYSTEM_NAMES or not KEY.fullmatch(seat) or seat == self.me:
                continue
            heard = self.heard(seat)
            if self.now - heard > DAY and not self.grants.get(seat):
                continue
            state = self.state(seat)
            ticks = [dict(at=int(t), mark=k) for t, k in self.p.ticks.get(seat, ()) if self.now - t <= SPAN_S]
            out.append(dict(seat=seat, state=state, acted=int(heard), plan=self.plan_of(seat),
                            files=self.grants.get(seat, [])[:8], clash=seat in clash, harness=self.s.seats.seats.get(info.get("seat") or "", {}).get("harness") or "", ticks=ticks,
                            row=self.agent_row(seat, state)))
        out.sort(key=lambda a: (a["state"] != "active", a["state"] == "closed", -a["acted"]))
        return out

    def agent_row(self, seat: str, state: str) -> dict[str, Any]:
        """Sync one agent, and for a quiet one, ask about its work. Its id moves on each act, so the same button works again later."""
        options = [dict(id="sync", label="Sync", key="s", messages=[
            dict(to=self.target(seat), text="Check in: say what you are doing now and what changed since you started. tz brief shows what you missed.")])]
        if state == "quiet" and self.now - self.heard(seat) > QUIET_S:
            files = self.grants.get(seat, [])
            held = ", ".join(files[:3]) + (f" and {len(files) - 3} more" if len(files) > 3 else "")
            options += [o for o in self.resume(seat, self.plan_of(seat) or "its open work", held) if o["id"] == "handoff"]
        return seal(dict(kind="agent", title=seat, sub=self.plan_of(seat), seats=[seat], files=[], options=options), f"{seat}:{self.p.last.get(seat, 0)}")

    def view(self) -> dict[str, Any]:
        coord = self.target(COORDINATOR)
        return dict(me=self.me, time=int(self.now), coordinator=coord, needs=self.needs(), handled=self.handled(), tracker=self.tracker(),
                    agents=self.seats(), active_s=ACTIVE_S, quiet_s=QUIET_S, span_s=SPAN_S)

    def find(self, rid: str, option: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
        for r in [*self.needs(), *(a["row"] for a in self.seats())]:
            if r["id"] == rid:
                o = next((o for o in r["options"] if o["id"] == option), None)
                return (r, o) if o else None
        return None


Say = Callable[[list[tuple[str, dict[str, Any]]]], list[dict[str, Any]]]


def act(data: object, fleet: Fleet, say: Say, aside: Callable[[str], None]) -> dict[str, Any]:
    """Send one reviewed choice, or take back the unread part of one. `say(calls)` makes daemon calls as the person.
    A choice with no message, like "It does not matter", only sets the row aside on this machine."""
    from .page import Refused

    if not isinstance(data, dict) or not {"op", "id"} <= set(data) <= {"op", "id", "option", "text"} or not all(type(v) is str for v in data.values()):
        raise Refused("invalid")
    rid = data["id"]
    if not re.fullmatch(r"[0-9a-f]{12}", rid):
        raise Refused("invalid")
    if data["op"] == "undo":
        ms = [m for m in fleet.sent().get(rid) or [] if not m["cancelled"]]
        if not ms or any(fleet.read(m["target"], m) or m["re"] or m["answered_by"] for m in ms):  # an answer already closed its ask: a correction undoes it, a cancel would not
            raise Refused("read")  # one of them saw it: taking it back now would not undo anything
        res = say([("cancel", {"item": m["address"]}) for m in ms])
        if any("refused" in r for r in res):
            raise RuntimeError("Unconfirmed")
        return dict(ok=True, cancelled=[m["id"] for m in ms])
    if data["op"] != "send":
        raise Refused("invalid")
    got = fleet.find(rid, data.get("option", ""))
    if not got:
        raise Refused("moved")  # the row changed or went since the person looked: show the new state
    row, option = got
    text = " ".join(data.get("text", "").split())
    if row.get("answer") and not (1 <= len(text) <= 2000):
        raise Refused("empty")
    if not option["messages"]:
        aside(PREFIX + rid)
        return dict(ok=True, sent=[])
    calls = []
    for n, msg in enumerate(option["messages"]):  # the row was just rebuilt from the log and its id still matches: these are the previewed sends
        to, body = msg["to"]["seat"], text if row.get("answer") else msg["text"]
        if msg.get("ask"):  # a recorded ask: ask/<to>/<me>-<n> stays open until answered, so a driver and the coordinator see it
            calls.append(("send", dict(to=to, body=body, ask=True, record_ask=True)))
        elif msg.get("re"):  # an answer closes the ask it names
            calls.append(("send", dict(to=to, body=body, re=msg["re"], key=f"{PREFIX}{rid}:{option['id']}:{n}")))
        else:  # anything else is a notice, which answers nothing
            calls.append(("send", dict(to=to, body=body, notice=True, key=f"{PREFIX}{rid}:{option['id']}:{n}")))
    res = say(calls)
    sent = []
    for r in res:
        ok = r.get("ok") if isinstance(r, dict) else None
        addr = ok.get("message") if isinstance(ok, dict) else ok
        sent.append(addr.rsplit("/", 1)[-1] if isinstance(addr, str) else "")
    for mid in sent:
        if mid:
            aside(f"{SENT}{rid}:{mid}")
    if not all(sent):
        raise RuntimeError("Unconfirmed")
    return dict(ok=True, sent=sent)

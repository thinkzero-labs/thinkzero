"""The Fleet view: what needs the person, what tz handled alone, and how each send landed.

Pure: everything here reads one folded State plus a Pulse of recent acts. Sending is page.py's.
Every button names a role when the seat has one, and resolves it to a seat only when it sends.
Each send is a plain message from the person's seat with a `fleet:` key: no wake, no cost.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Callable

from tz.core.types import SYSTEM_NAMES
from tz.ui.top import _ts

from .reader import DAY, KEY, safe

ACTIVE_S = 120  # a call this recent is "active now", as tz ask role:NAME reads it
QUIET_S = 15 * 60  # quiet this long while holding work: offer a handoff, as tz alive does
SPAN_S = 2 * 3600  # how far back the agent timeline goes
PREFIX = "fleet:"
WORDS = re.compile(r"[a-z0-9]+")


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


def words(text: str) -> set[str]:
    return set(WORDS.findall(text.lower()))


def same_question(a: str, b: str) -> bool:
    """Two asks read as one question when most of their words match."""
    x, y = words(a), words(b)
    return bool(x and y) and len(x & y) / len(x | y) >= 0.6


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
        roles: dict[str, list[str]] = {}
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
            elif key.startswith("role/") and KEY.fullmatch(key[5:]):
                holders = [h for h in re.split(r"[\s,]+", r["body"].strip()) if KEY.fullmatch(h)]
                if holders:
                    roles[key[5:]] = holders
            elif key.startswith(("change/", "contract/")) and r["about"] and recent:
                self.notes.append(r)
        self.roles = dict(sorted(roles.items()))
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

    def role_of(self, seat: str) -> str | None:
        return next((r for r, hs in self.roles.items() if seat in hs), None)

    def pick(self, role: str, skip: str = "") -> tuple[str, str] | None:
        """The seat a send to this role reaches now, and why: the rule tz ask role:NAME uses."""
        hs = [h for h in self.roles.get(role, []) if h != skip]
        for h in hs:
            if not self.closed(h) and self.now - self.heard(h) <= ACTIVE_S:
                return h, "active now"
        for h in hs:
            if h in self.agents and not self.closed(h):
                return h, "idle, seat open"
        return (hs[0], "no holder live") if hs else None

    def target(self, seat: str, role: str | None, why: str = "") -> dict[str, Any]:
        return dict(seat=seat, role=role, label=f"{role} role" if role else seat, why=why)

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
        """Messages the person sent from this view in the last day, grouped by row id."""
        out: dict[str, list[dict[str, Any]]] = {}
        for m in self.s.messages.messages.values():
            k = m.get("key") or ""
            if m["from"] == self.me and k.startswith(PREFIX) and not m["cancelled"] and self.now - _ts(m["t"], 0) <= DAY:
                out.setdefault(k.split(":")[1], []).append(m)
        return out

    # what needs the person

    def needs(self) -> list[dict[str, Any]]:
        rows = [*self.clashes(), *self.handoffs(), *self.asks(), *self.syncs()]
        done = self.sent()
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
                tf, tt = self.target(first, self.role_of(first)), self.target(then, self.role_of(then))
                options.append(dict(id=first, label=f"{tf['label'] if tf['role'] else first} first", messages=[
                    dict(to=tt, text=f"Pause on {sc}. {first} goes first. Run tz wait {sc}, then carry on."),
                    dict(to=tf, text=f"You go first on {sc}. {then} waits for you. Run tz done {sc} when you finish.")]))
            rows.append(dict(id=hid("clash:" + sc), kind="clash", title=f"{a} and {b} edit {sc}", files=[sc], seats=[a, b],
                             sub=f"Both hold it now. Pick who goes first.", options=options))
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
            role = self.role_of(seat)
            to_role = role if role and self.pick(role, skip=seat) else ("coordinator" if self.pick("coordinator", skip=seat) else None)
            what = self.plan_of(seat) or (f"work on {files[0]}" if files else "its task")
            held = ", ".join(files[:3]) + (f" and {len(files) - 3} more" if len(files) > 3 else "")
            options = []
            got = self.pick(to_role, skip=seat) if to_role else None
            if to_role and got:
                new = self.target(got[0], to_role, got[1])
                options.append(dict(id="handoff", label=f"Hand off to {to_role} role", messages=[
                    dict(to=new, text=f"Take over {seat}'s work: {what}." + (f" It holds {held}." if held else "") +
                         f" It has been quiet {ago(quiet)}. Check first: tz alive {seat}."),
                    dict(to=self.target(seat, None), text=f"Your work went to {got[0]} ({to_role} role). If you are back, ask before you edit: tz ask {got[0]}.")]))
            options.append(dict(id="wait", label="Wait for it", messages=[
                dict(to=self.target(seat, role), text=f"Still on it? You have been quiet {ago(quiet)} and hold {held or 'a task'}. Say where you are: tz put status/{seat}.")]))
            rows.append(dict(id=hid(f"handoff:{seat}:{int(self.heard(seat))}"), kind="handoff", title=f"{seat} went quiet holding work",
                             sub=f"Quiet {ago(quiet)}. {what}" + ("" if to_role else ". No role to hand it to: tz put role/<name> <seats>"),
                             seats=[seat], files=files[:6], options=options))
        return rows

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
            rows.append(dict(id=hid("ask:" + ",".join(m["id"] for m in g)), kind="answer", seats=who, files=[],
                             title=f"{' and '.join(who)} ask the same thing" if both else f"{who[0]} asks you",
                             sub=safe(g[0]["body"], 220), answer=True,
                             options=[dict(id="answer", label="Answer both" if both else "Answer", messages=[
                                 dict(to=self.target(m["from"], self.role_of(m["from"])), re=m["address"], text="") for m in g])]))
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
                role = self.role_of(seat)
                head = safe(r["body"], 140)
                rows.append(dict(id=hid(f"sync:{seat}:{r['key']}:{r['seq']}"), kind="sync", seats=[seat, r["agent"]], files=[hit],
                                 title=f"{seat} has not seen {r['key']}", sub=f"{r['agent']} changed it after {seat} took {hit}. {head}",
                                 options=[dict(id="sync", label=f"Sync {role + ' role' if role else seat}", messages=[
                                     dict(to=self.target(seat, role), text=f"{r['key']} changed under {hit}: {head} Read it before your next edit: tz get {r['key']}")]),
                                     dict(id="skip", label="It does not matter", messages=[])]))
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

    def tracker(self) -> list[dict[str, Any]]:
        out = []
        for rid, ms in self.sent().items():
            ms.sort(key=lambda m: m["seq"])
            people = []
            for m in ms:
                to = m["target"]
                read = self.read(to, m) or self.p.last.get(to, 0) > m["seq"] and m["re"] is not None
                changed = self.p.last.get(to, 0) > m["seq"]
                checked = any(seq > m["seq"] and ok for seq, ok, _ in self.p.checks.get(to, ()))
                people.append(dict(seat=to, mid=m["id"], role=self.role_of(to), sent=True, read=bool(read), changed=changed, checked=checked))
            first = ms[0]
            out.append(dict(id=rid, at=int(_ts(first["t"], 0)), title=safe(first["body"], 120), option=(first["key"] or "").split(":")[2] if (first["key"] or "").count(":") >= 2 else "",
                            people=people, undo=not any(p["read"] for p in people) and not any(m["re"] for m in ms)))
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
            state = "closed" if info.get("closed") else "working" if self.now - heard <= QUIET_S else "idle"
            ticks = [dict(at=int(t), mark=k) for t, k in self.p.ticks.get(seat, ()) if self.now - t <= SPAN_S]
            out.append(dict(seat=seat, role=self.role_of(seat), state=state, acted=int(heard), plan=self.plan_of(seat),
                            files=self.grants.get(seat, [])[:8], clash=seat in clash, harness=info.get("harness") or "", ticks=ticks,
                            row=self.agent_row(seat, state)))
        out.sort(key=lambda a: (a["state"] != "working", -a["acted"]))
        return out

    def agent_row(self, seat: str, state: str) -> dict[str, Any]:
        """Sync and hand off for one agent. Its id moves on each act, so the same button works again later."""
        role = self.role_of(seat)
        me = self.target(seat, role)
        options = [dict(id="sync", label="Sync", key="s", messages=[
            dict(to=me, text="Check in: say what you are doing now and what changed since you started. tz brief shows what you missed.")])]
        if state != "working" and state != "closed":
            to_role = role if role and self.pick(role, skip=seat) else "coordinator"
            got = self.pick(to_role, skip=seat)
            if got:
                what = self.plan_of(seat) or "its open work"
                options.append(dict(id="handoff", label=f"Hand off to {to_role} role", key="h", messages=[
                    dict(to=self.target(got[0], to_role, got[1]), text=f"Take over {seat}'s work: {what}. Check first: tz alive {seat}."),
                    dict(to=self.target(seat, None), text=f"Your work went to {got[0]} ({to_role} role). If you are back, ask before you edit: tz ask {got[0]}.")]))
        return dict(id=hid(f"agent:{seat}:{self.p.last.get(seat, 0)}"), kind="agent", title=seat, sub=self.plan_of(seat), seats=[seat], files=[], options=options)

    def view(self) -> dict[str, Any]:
        roles = []
        for name, hs in self.roles.items():
            got = self.pick(name)
            roles.append(dict(name=name, holders=hs, live=got[0] if got else "", why=got[1] if got else ""))
        return dict(me=self.me, time=int(self.now), roles=roles, needs=self.needs(), handled=self.handled(), tracker=self.tracker(), agents=self.seats(),
                    active_s=ACTIVE_S, quiet_s=QUIET_S, span_s=SPAN_S)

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
        ms = fleet.sent().get(rid) or []
        if not ms or any(fleet.read(m["target"], m) or m["re"] for m in ms):  # an answer already closed its ask: a correction undoes it, a cancel would not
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
    for n, msg in enumerate(option["messages"]):  # the row was just rebuilt, so each role already names the seat it reaches now
        p = dict(to=msg["to"]["seat"], body=text if row.get("answer") else msg["text"], key=f"{PREFIX}{rid}:{option['id']}:{n}")
        calls.append(("send", dict(p, re=msg["re"]) if msg.get("re") else dict(p, notice=True)))  # an answer closes the ask it names. Anything else is a notice, which closes none
    res = say(calls)
    sent = [str(r["ok"]).rsplit("/", 1)[-1] if isinstance(r.get("ok"), str) else "" for r in res]
    if not all(sent):
        raise RuntimeError("Unconfirmed")
    return dict(ok=True, sent=sent)

"""What needs the person, what tz handled alone, and how each send landed.

This is the only place that decides what needs the person. Every row has one shape, and two sources that rest on the
same record make one row. Pure: it reads one folded State, a Pulse of recent acts, and the page's threads and records.
Every button names a seat. Work that needs a new owner goes to the fixed seat `coordinator` as a recorded ask, which a
configured driver may start a worker for once that seat is closed. A quiet seat keeps its work: quiet means unknown.
Nothing here wakes anyone or costs money. A row's id seals the exact recipients and text the person previewed, so a send
whose row changed since is refused, never redirected.
"""

from __future__ import annotations

import hashlib
import json
import re
from itertools import combinations
from typing import Any, Callable, Collection, Iterable, Sequence

from tz.cli import cards
from tz.cli.asks import fields
from tz.cli.wake import seat_state
from tz.core.types import SYSTEM_NAMES
from tz.ui.top import _ts

from .reader import DAY, KEY, clean, safe, secret

QUIET_S = 15 * 60  # a seat's state is wake.seat_state's. This only says when a quiet seat holding work becomes a row for the person
SPAN_S = 2 * 3600  # how far back the agent timeline goes
COORDINATOR = "coordinator"  # the fixed seat that takes work a quiet seat may have dropped
PREFIX = "fleet:"
KINDS = ("clash", "answer", "record", "thread", "turn", "handoff", "sync", "mention", "reply")  # what the list shows first
ADDRESSED = re.compile(r"(?:ask|needs|request|task|handoff)/")
SKIP = dict(id="skip", label="Set aside", messages=[])  # sends nothing: the row goes aside on this machine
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
    """Give a row its one shape, and the id that names exactly what its buttons send: each recipient, text and reply address.
    `refs` are the records it rests on, `href` where it opens on the page, `record` what the evidence drawer shows,
    `was` the id an older page set it aside under."""
    row = dict(at=0, project="", href="", record=None, refs=[], files=[], was="") | row
    what = [[o["id"], [[m["to"]["seat"], m.get("text", ""), m.get("re") or "", bool(m.get("ask"))] for m in o["messages"]], *([o["record"]] if o.get("record") else [])] for o in row["options"]]
    row["id"] = hid(row["kind"] + ":" + extra + ":" + json.dumps(what, sort_keys=True))
    return row


def ago(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s}s" if s < 60 else f"{s // 60} min" if s < 3600 else f"{s // 3600}h" if s < DAY else f"{s // DAY}d"


class Fleet:
    """One read of the fleet for the page. `threads` are page.rows, `records` what reader found addressed to the person or
    naming them, `caught` the seq they caught up to. Build it, then call view() or find()."""

    def __init__(self, state: Any, pulse: Pulse, me: str, now: float, aside: frozenset[str] = frozenset(), threads: Iterable[dict[str, Any]] = (),
                 records: Iterable[dict[str, Any]] = (), caught: int = 0, label: Callable[[str], str] = str, called: str = "", ears: Collection[str] | None = None) -> None:
        self.s, self.p, self.me, self.now, self.aside, self.called = state, pulse, me, now, aside, called or me.lower()
        self.ears = ears  # the seats something on this computer waits for mail as. None: nobody looked
        self.threads, self.records, self.caught, self.label = list(threads), list(records), caught, label
        self.owed = re.compile(rf"\b{re.escape(me)}(?:'s|’s)?\b|\bwaits? (?:for|on)\b|\byour (?:go|word|call|approval|merge)\b", re.I)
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
        self.held: dict[str, dict[str, set[tuple[str, str]]]] = {}  # file -> seat -> the (checkout, repo) of each claim, empty when it named none
        for g in state.resources.active(now_ms=int(now * 1000)):
            if g.get("board") is None and isinstance(g.get("holder"), str):
                self.grants.setdefault(g["holder"], []).append(g["scope"])
                meta = g.get("meta") if isinstance(g.get("meta"), dict) else {}
                if g.get("mode") != "quota":  # several may hold a place in a quota: that is no clash
                    self.held.setdefault(g["scope"], {}).setdefault(g["holder"], set()).add((str(meta.get("root") or ""), str(g.get("space") or "")))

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
        c = self.s.claims.claims.get(self.s.claims.by_board_key.get((None, cards.PREFIX + seat)) or "") or {}
        if c.get("agent") == seat and (plan := cards.parse(c["body"]).get("plan")):  # what tz me plan="..." wrote
            return safe(str(plan), 160).rstrip(".")
        for tid in self.s.tasks.open_held.get(seat, ()):
            t = self.s.tasks.tasks.get(tid) or {}
            if t.get("objective"):
                return safe(t["objective"], 160).rstrip(".")
        return ""

    def sent(self) -> dict[str, list[dict[str, Any]]]:
        """What the person sent from this view in the last day and did not take back, by row id. A message's own key names its row, so one whose reply got
        lost is here too. A recorded question has no key, so this machine's note of it counts."""
        rows = {m["id"]: m["key"].split(":")[1] for m in self.s.messages.messages.values() if m["from"] == self.me and (m["key"] or "").startswith(PREFIX)}
        rows |= {k.split(":")[2]: k.split(":")[1] for k in self.aside if k.startswith(SENT) and k.count(":") == 2}
        out: dict[str, list[dict[str, Any]]] = {}
        for mid, rid in rows.items():
            m = self.s.messages.messages.get(mid)
            if m is not None and m["from"] == self.me:
                out.setdefault(rid, []).append(m)
        return {rid: now for rid, ms in out.items() if (now := self.fresh(ms))}

    def fresh(self, ms: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """What still stands of one row's messages, while its last one is under a day old. A choice that went out in two halves ages as one.
        A message taken back does not count, nor does one from a day before the last: the row had asked again by then."""
        live = [m for m in ms if not m["cancelled"]]
        last = max((_ts(m["t"], 0) for m in live), default=0)
        return [m for m in live if last - _ts(m["t"], 0) <= DAY] if self.now - last <= DAY else []

    def waiting(self, to: str) -> list[dict[str, Any]]:
        """The person's own questions to a seat that have had no answer yet, for a day. After that they may be asked again."""
        ms = self.s.messages
        return [m for mid in ms.open_asks.get(to, ()) if (m := ms.messages.get(mid)) and m["from"] == self.me and self.now - _ts(m["t"], 0) <= DAY]

    def there(self, call: dict[str, Any]) -> str:
        """Where the log already has this message, so a retry never sends it twice. A recorded question takes no key: one with these words is the same one."""
        ms = self.s.messages
        had = self.waiting(call["to"]) if call.get("ask") else [ms.messages.get(ms.by_key.get((self.me, call["key"])))]
        return next((m["address"] for m in had if m and m["body"] == call["body"] and not m["cancelled"]), "")

    # what needs the person

    def rows(self) -> list[dict[str, Any]]:
        """Every open row, most pressing kind first. A later row about a record an earlier row already has only fills in
        where that one opens. So an ask with a message, a record and a thread shows once, as the row that can answer it."""
        out: list[dict[str, Any]] = []
        for r in sorted([*self.clashes(), *self.asks(), *self.told(), *self.handoffs(), *self.syncs()], key=lambda r: KINDS.index(r["kind"])):
            twin = next((o for o in out if set(o["refs"]) & set(r["refs"])), None)
            if twin is None:
                out.append(r)
            else:
                twin.update({k: r[k] for k in ("href", "record", "project") if not twin[k]})
                if r["kind"] == "record" and not twin["was"] and len(twin["seats"]) == 1:
                    twin["was"] = r["was"]  # the ask itself, set aside on the old page. That never hides a second seat's question
        return out

    def needs(self) -> list[dict[str, Any]]:
        """Rows not set aside and not dealt with. A choice is dealt with once every agent it goes to has its message. While only
        part of it went, the row stays with that choice alone: the other one would tell the same agents the opposite."""
        sent, out = self.sent(), []
        for r in self.rows():
            went = [(m["target"], m["body"]) for m in sent.get(r["id"], ())]
            has = {o["id"]: [any(to == m["to"]["seat"] and body.startswith(m["text"]) for to, body in went) for m in o["messages"]] for o in r["options"]}
            if self.hidden(r) or any(h and all(h) for h in has.values()):
                continue
            part = [o for o in r["options"] if any(has[o["id"]])]
            out.append(r | dict(options=part, sub="Only part of your choice went out. Send the rest.") if part else r)
        return out

    def hidden(self, r: dict[str, Any]) -> list[str]:
        """The set-aside ids that hide this row, so Restore can take back each one."""
        return [k for k in (PREFIX + r["id"], r["was"]) if k in self.aside]

    def told(self) -> list[dict[str, Any]]:
        """Threads that stopped or got a reply, and records addressed to the person or naming them. A record that asks takes an
        answer. For the rest there is nothing to send from here: each opens where it can be dealt with, or goes aside."""
        rows = []
        forked = {t["source"] for t in self.threads}
        for t in self.threads:
            who, q, st, wake = self.label(t["seat"]), f"“{t['title']}”", t["state"], t["wake"]
            last, end = next(i for i in reversed(t["items"]) if i["kind"] == "request"), t["items"][-1]
            fresh = st == "replied" and t["seq"] > self.caught
            if st == "undelivered" and t["latest"] not in forked:
                why, title, sub = "closed", f"{who}’s seat closed before answering {q}", "Read, then closed" if last["read"] else "Unread. It waits for the seat"
            elif st == "unmatched":
                why, title, sub = "unmatched", f"Check {who}’s answer on {q}", "A message came back that names no request"
            elif wake == "failed":
                why, title, sub = "failed", f"{who} could not be resumed for {q}", "Resume failed 3 times. Follow up to try again"
            elif wake == "lost":
                why, title = "lost", f"{who}’s wake driver was lost on {q}"
                sub = ("Acknowledged, no result yet" if st == "replied" else "No answer yet") + ". On that seat: tz wake-driver --release"
            elif fresh and wake == "released":
                why, title, sub = "released", f"{who}’s wake failed after its reply on {q}", "Check the reply. A follow-up tries again"
            elif t["stale"]:
                why, title, sub, end = "stale", f"{who} has not answered {q}", "Read, no answer" if st == "read" else "Not read", last
            elif fresh and wake != "working":
                why, title, sub = "replied", f"{who} replied on {q}", "Not verified yet"
            else:
                continue
            rows.append(seal(dict(kind="reply" if why == "replied" else "thread", title=title, sub=sub, at=end["at"], seats=[t["seat"]], project=t["project"], href="#/t/" + t["id"], was=f"t:{t['id']}:{t['latest']}",
                                  refs=[f"tz://{self.s.fleet_name}/msg/{i['mid']}" for i in (last, end)], options=[SKIP]), f"{t['id']}:{t['latest']}:{why}"))
        for it in self.records:
            key, asked = it["key"], ADDRESSED.match(it["key"])  # a status that only names the person is a guess
            if (turn := it.get("turn")) and it["seq"] <= self.caught:
                continue  # read from text, so a Catch up after it settles it. A real ask stays until it is answered
            r = self.s.claims.claims.get(self.s.claims.by_board_key.get((None, key)) or "") or {}
            # The record tz ask wrote beside its message is that ask. Any other record that cites an ask is its own thing.
            asks = [a for a in r.get("cites") or () if key.startswith("ask/") and (m := self.s.messages.messages.get(a.rsplit("/", 1)[-1])) and m["ask"] and m["from"] == r["agent"] and m["target"] in (self.me, "human")]
            answer = self.back(it, r["address"]) if (turn or asked) and it["seat"] != self.me and r.get("address") else None
            told = (f"Asked by {it['name']}" if asked else f"Read from {key}, not a sent ask") + (f". {it['seat']} has closed, so your answer goes to {COORDINATOR}" if answer and self.closed(it["seat"]) else "")
            said = turn or asked or next((p for p in re.split(r"(?<=[.!?])\s+", it["body"]) if self.owed.search(p)), "")
            rows.append(seal(dict(kind="turn" if turn else "record" if asked else "mention", title=it["title"] if asked or not said else safe(said, 119), at=it["at"], seats=[it["seat"]], project=it["channel"],
                                  sub=told if turn or asked else f"{it['name']} names you. That is a guess from its words", record=it,
                                  href="#/r/" + key[5:] if key.startswith("task/") else "", refs=[r.get("address") or key, key, *asks], was=f"n:{it['seq']}", options=[answer, SKIP] if answer else [SKIP]), f"{key}:{it['seq']}"))
        return sorted(rows, key=lambda r: -r["at"])

    def back(self, it: dict[str, Any], address: str) -> dict[str, Any]:
        """Answer a record that asks the person or says they act next. The words go to the seat that wrote it, or as a question to the coordinator
        when that seat has closed. The same words are filed as the person's decision, citing the record, which ends the row for everyone."""
        seat, on = it["seat"], f"On {it['key']}: "
        topic = re.sub(r"[^\w.-]", "-", it["key"].split("/", 1)[-1])[:60]
        gone = self.closed(seat)
        msg = dict(to=self.target(COORDINATOR), ask=True, text=on if seat == COORDINATOR else f"{seat} has closed, so this comes to you. {on}") if gone else dict(to=self.target(seat), text=on)
        return dict(id="answer", write=True, label="Answer", messages=[msg], record=dict(key=f"proposal/{self.called}-{topic}-{it['seq']}", cites=address, text=on))

    def meets(self, scope: str, a: str, b: str) -> str:
        """How two holders of one path meet: `same` checkout, `apart` in two checkouts of one repo, or not at all.
        A claim that names no checkout could be in any of them, so it counts as the same."""
        pairs = [(x, y) for x, rx in self.held[scope][a] for y, ry in self.held[scope][b] if not rx or not ry or rx == ry]
        return "" if not pairs else "same" if any(not x or not y or x == y for x, y in pairs) else "apart"

    def apart(self) -> dict[str, set[str]]:
        """Who edits a file that another seat edits in its own checkout. They meet at the merge, so nobody has to choose now."""
        out: dict[str, set[str]] = {}
        for sc, seats in self.held.items():
            for a, b in combinations(sorted(seats), 2):
                if self.meets(sc, a, b) == "apart":
                    out.setdefault(a, set()).add(b)
                    out.setdefault(b, set()).add(a)
        return out

    def clashes(self) -> list[dict[str, Any]]:
        rows = []
        for sc, seats in sorted(self.held.items()):
            pair = next((p for p in combinations(sorted(seats), 2) if self.meets(sc, *p) == "same"), None)
            if not pair:
                continue
            a, b = pair  # by name, so the row keeps its id when one of them acts
            options = []
            for first, then in ((a, b), (b, a)):
                tf, tt = self.target(first), self.target(then)
                options.append(dict(id=first, label=f"{first} first", messages=[
                    dict(to=tt, text=f"Pause on {sc}. {first} goes first. Run tz wait {sc}, then carry on."),
                    dict(to=tf, text=f"You go first on {sc}. {then} waits for you. Run tz done {sc} when you finish.")]))
            texts = {m["text"] for o in options for m in o["messages"]}  # when they meet again a day later, that is a new choice
            went: dict[str, list[dict[str, Any]]] = {}
            for m in self.s.messages.messages.values():
                if m["from"] == self.me and m["body"] in texts and not m["cancelled"]:
                    went.setdefault(m["key"].split(":")[1] if (m["key"] or "").startswith(PREFIX) else m["id"], []).append(m)
            before = max((m["seq"] for ms in went.values() if not self.fresh(ms) for m in ms), default="")
            rows.append(seal(dict(kind="clash", title=f"{a} and {b} edit {sc}", files=[sc], seats=[a, b],
                                  sub="Both hold it now. Pick who goes first.", options=options), str(before)))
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
            options = self.resume(seat, what, held)
            if len(options) < 1 + (seat != COORDINATOR):
                continue  # one of them was asked today and has not answered
            rows.append(seal(dict(kind="handoff", title=f"{seat} is quiet holding work", seats=[seat], files=files[:6], at=int(self.heard(seat)),
                                  sub=f"No reply for {ago(quiet)}. {what}. It keeps the work until it answers or closes.",
                                  options=options), str(int(self.heard(seat)))))
        return rows

    def resume(self, seat: str, what: str, held: str) -> list[dict[str, Any]]:
        """Ask the coordinator to resume a quiet seat's work, or ask the seat itself. Both are recorded asks: a driver
        sees them, and the coordinator checks before anything moves. One that was asked today and has not answered is not offered again."""
        options = [dict(id="wait", label=f"Ask {seat}", messages=[
            dict(to=self.target(seat), ask=True, text=f"Are you still on {what}? You hold {held or 'a task'}. Say where you are: tz put status/{seat}.")])]
        if seat != COORDINATOR:
            text = (f"{seat} is quiet and holds {held or 'a task'}: {what}. It keeps that work until it answers "
                    f"or closes. Ask it first: tz ask {seat}. Resume the work only once {seat} has closed, and tell me what you did.")
            options.insert(0, dict(id="handoff", label="Ask coordinator to resume", key="h", messages=[dict(to=self.target(COORDINATOR), ask=True, text=text)]))
        asked = dict(handoff=[m for m in self.waiting(COORDINATOR) if m["body"].startswith(f"{seat} is quiet and holds ")],  # what it holds may have lapsed since
                     wait=[m for m in self.waiting(seat) if m["body"].startswith("Are you still on ")])
        return [o for o in options if not asked[o["id"]]]

    def asks(self) -> list[dict[str, Any]]:
        open_ = [m for who in {self.me, "human"} for mid in self.s.messages.open_asks.get(who, ()) if (m := self.s.messages.messages.get(mid))
                 and not m["cancelled"] and m["answered_by"] is None and m["from"] not in SYSTEM_NAMES and isinstance(m["body"], str)]
        open_.sort(key=lambda m: m["seq"])
        groups: list[list[dict[str, Any]]] = []
        rows = []
        for m in open_:
            if m["target"] != self.me and m["target_kind"] in ("agent", "name"):  # only that seat may answer it, so an Answer here would be refused
                rows.append(seal(dict(kind="record", title=safe(m["body"], 119), sub=f"Asked by {m['from']}, sent to {m['target']}, so only that seat can answer", at=int(_ts(m["t"], 0)),
                                      seats=[m["from"]], refs=[m["address"]], options=[SKIP]), m["id"]))
                continue
            g = next((g for g in groups if m["from"] not in {x["from"] for x in g} and same_question(g[0]["body"], m["body"])), None)
            (g.append(m) if g else groups.append([m]))
        for g in groups:
            who = [m["from"] for m in g]
            both = len(g) > 1
            task = g[0].get("thread")
            text, said = fields(g[0]["body"])  # what the asker says about the step: its kind, what it would do, and how to undo it
            said = {k: safe(v, 240) for k, v in said.items()}
            to = [dict(to=self.target(m["from"]), re=m["address"]) for m in g]
            yes = [dict(id="yes", key="y", label="Yes to both" if both else "Yes", messages=[t | dict(text=f"Yes: {said['recommend']}") for t in to])] if "recommend" in said else []
            rows.append(seal(dict(kind="answer", seats=who, at=int(_ts(g[-1]["t"], 0)), href=f"#/r/{task}" if task else "", refs=[m["address"] for m in g],
                                  title=f"{' and '.join(who)} ask the same thing" if both else f"{who[0]} asks you",
                                  sub=safe(text, 220), asks=dict(text=clean(text, 2000)) | said,
                                  options=[*yes, dict(id="answer", write=True, label="Answer both" if both else "Answer", messages=[t | dict(text="") for t in to]), SKIP])))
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
                rows.append(seal(dict(kind="sync", seats=[seat, r["agent"]], files=[hit], at=int(_ts(r["t"], 0)),
                                      title=f"{seat} has not seen {r['key']}", sub=f"{r['agent']} changed it after {seat} took {hit}. {head}",
                                      options=[dict(id="sync", label=f"Sync {seat}", messages=[
                                          dict(to=self.target(seat), text=f"{r['key']} changed under {hit}: {head} Read it before your next edit: tz get {r['key']}")]),
                                          SKIP]), str(r["seq"])))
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
        return dict(seat=to, mid=m["id"], seq=m["seq"], body=m["body"], sent=True, seen=self.read(to, m) or replied, replied=replied, acted=acted,
                    ask=bool(m["ask"]), queued=bool(m["ask"]) and not replied, answer=m["re"] is not None)

    def filed(self, sent: str) -> bool:
        """Is this message on record as the person's decision? The ask record that a question writes beside itself is not one."""
        return any(r["agent"] == self.me and r["active"] and not (r["key"] or "").startswith("ask/") and sent in (r.get("cites") or ()) for r in self.s.claims.claims.values())

    def tracker(self) -> list[dict[str, Any]]:
        out = []
        for rid, ms in self.sent().items():
            ms.sort(key=lambda m: m["seq"])
            people = [self.progress(m) for m in ms]
            first, filed = ms[0], any(self.filed(m["address"]) for m in ms)
            out.append(dict(id=rid, at=int(_ts(first["t"], 0)), title=safe(first["body"], 120), people=people, filed=filed,
                            undo=not filed and not any(p["seen"] for p in people) and not any(m["re"] for m in ms)))
        out.sort(key=lambda r: -r["at"])
        return out[:30]

    def seats(self, rows: Sequence[dict[str, Any]] = ()) -> list[dict[str, Any]]:
        """Agents that acted within a day, that hold something, that `rows` asks the person about, or that they wrote to from here. One that waits for the person to drive it stays a week."""
        out, asked = [], {s for r in rows for s in r["seats"]} | {m["target"] for ms in self.sent().values() for m in ms}
        clash, apart = {s for r in self.clashes() for s in r["seats"]}, self.apart()
        went: dict[str, int] = {}
        for m in self.s.messages.messages.values():
            if m["from"] == self.me:
                went[m["target"]] = max(went.get(m["target"], 0), m["seq"])
        for seat, info in self.agents.items():
            if seat in SYSTEM_NAMES or not KEY.fullmatch(seat) or seat == self.me:
                continue
            heard = self.heard(seat)
            state, task = self.state(seat), bool(self.s.tasks.open_held.get(seat))
            drive, old = self.drive(seat, state), self.now - heard
            if old > DAY and not (self.grants.get(seat) or task or seat in asked or drive and old <= 7 * DAY):
                continue
            ticks = [dict(at=int(t), mark=k) for t, k in self.p.ticks.get(seat, ()) if self.now - t <= SPAN_S]
            out.append(dict(seat=seat, state=state, acted=int(heard), plan=self.plan_of(seat),
                            files=self.grants.get(seat, [])[:8], clash=seat in clash, apart=sorted(apart.get(seat, ())), harness=self.s.seats.seats.get(info.get("seat") or "", {}).get("harness") or "", ticks=ticks, drive=drive, task=task,
                            row=self.agent_row(seat, state, went.get(seat, 0))))
        out.sort(key=lambda a: (a["state"] != "active", a["state"] == "closed", -a["acted"]))
        return out

    def drive(self, seat: str, state: str) -> str:
        """Why a quiet seat moves only when the person drives it: an ask it has not read for a while, and nothing on this
        computer that waits for its mail. Plain notes do not count, since nobody waits on them. The log does not say which
        computer a seat is on, so this says only what was looked at."""
        if self.ears is None or state != "quiet" or seat in self.ears or self.now - self.heard(seat) <= QUIET_S:
            return ""
        ms = self.s.messages
        old = [t for mid in ms.open_asks.get(seat, ()) if (m := ms.messages.get(mid)) and not m["cancelled"] and not self.read(seat, m)
               and self.now - (t := _ts(m["t"], 0)) > QUIET_S]
        if not old:
            return ""
        harness = self.s.seats.seats.get(self.agents[seat].get("seat") or "", {}).get("harness") or ""
        asks = f"{len(old)} ask{'s' * (len(old) > 1)} unread, {'the oldest ' * (len(old) > 1)}for {ago(self.now - min(old))}. "
        return asks + ("Its session is not listening. Resume it, or hand its work on." if re.search("claude|codex", harness, re.I) else
                       "Nothing on this computer can wake it. Open its window and send it any message, or hand its work on.")

    def agent_row(self, seat: str, state: str, went: int) -> dict[str, Any]:
        """Write to one agent, sync it, and for a quiet one, ask about its work. Its id moves with `went`, the last message the
        person sent there, so the same button works again. An agent's own acts leave it alone, unless they end its being quiet."""
        options = [] if state == "closed" else [dict(id="write", write=True, label="Write", key="w", messages=[dict(to=self.target(seat), text="")])]
        options += [dict(id="sync", label="Sync", key="s", messages=[
            dict(to=self.target(seat), text="Check in: say what you are doing now and what changed since you started. tz brief shows what you missed.")])]
        if state == "quiet" and self.now - self.heard(seat) > QUIET_S:
            files = self.grants.get(seat, [])
            held = ", ".join(files[:3]) + (f" and {len(files) - 3} more" if len(files) > 3 else "")
            options += [o for o in self.resume(seat, self.plan_of(seat) or "its open work", held) if o["id"] == "handoff"]
        return seal(dict(kind="agent", title=seat, sub=self.plan_of(seat), seats=[seat], files=[], refs=[f"seat/{seat}"], options=options), f"{seat}:{went}")

    def view(self) -> dict[str, Any]:
        crew = self.target(COORDINATOR) if COORDINATOR in self.agents or f"{COORDINATOR}-driver" in self.status else None
        rows = self.needs()
        return dict(coordinator=crew, needs=rows, aside=[k for r in self.rows() for k in self.hidden(r)], handled=self.handled(), tracker=self.tracker(),
                    agents=self.seats(rows), span_s=SPAN_S)

    def find(self, rid: str, option: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
        rows = self.needs()
        for r in [*rows, *(a["row"] for a in self.seats(rows))]:
            if r["id"] == rid:
                o = next((o for o in r["options"] if o["id"] == option), None)
                return (r, o) if o else None
        return None


Say = Callable[[list[tuple[str, dict[str, Any]]]], list[dict[str, Any]]]


def act(data: object, read: Callable[[], Fleet], say: Say, aside: Callable[[str], None]) -> dict[str, Any]:
    """Send one reviewed choice, or take back the unread part of one. `say(calls)` makes daemon calls as the person. When one
    fails, its reply may be all that got lost, so `read()` the log again: what is there did go.
    A choice with no message, Set aside, only sets the row aside on this machine."""
    from .page import Refused

    if not isinstance(data, dict) or not {"op", "id"} <= set(data) <= {"op", "id", "option", "text"} or not all(type(v) is str for v in data.values()):
        raise Refused("invalid")
    rid = data["id"]
    if not re.fullmatch(r"[0-9a-f]{12}", rid):
        raise Refused("invalid")
    fleet = read()
    if data["op"] == "undo":
        ms = fleet.sent().get(rid) or []
        if any(m["re"] or fleet.filed(m["address"]) for m in ms):
            raise Refused("stands")  # an answer closed its ask or is on record: a correction undoes it, a cancel would not
        if not ms or not any(t["id"] == rid and t["undo"] for t in fleet.tracker()):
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
    if not option["messages"]:
        aside(row["was"] if any(o.get("record") for o in row["options"]) else PREFIX + rid)  # that row's id moves when the seat it answers closes
        return dict(ok=True, sent=[])
    write, record = option.get("write"), option.get("record")
    if write and not 1 <= len(text) <= 2000:
        raise Refused("long" if text else "empty")
    if write and secret(text):
        raise Refused("secret")
    calls = []
    for n, msg in enumerate(option["messages"]):  # the row was just rebuilt from the log and its id still matches: these are the previewed sends
        to, body = msg["to"]["seat"], msg["text"] + text if write else msg["text"]
        key = f"{PREFIX}{rid}:{option['id']}:{n}" + (":" + hid(text) if write else "")  # a retry sends once. Other words are another message
        if msg.get("ask"):  # a recorded ask: ask/<to>/<me>-<n> stays open until answered, so a driver and the coordinator see it
            calls.append(("send", dict(to=to, body=body, ask=True, record_ask=True)))
        elif msg.get("re"):  # an answer closes the ask it names
            calls.append(("send", dict(to=to, body=body, re=msg["re"], key=key)))
        else:  # anything else is a notice, which answers nothing
            calls.append(("send", dict(to=to, body=body, notice=True, key=key)))
    sent = [fleet.there(call) for _, call in calls]
    if left := [c for c, was in zip(calls, sent) if not was]:
        try:
            res = iter(say(left))
            sent = [was or address(next(res)) for was in sent]
        except Exception:
            fleet = read()
            sent = [fleet.there(call) for _, call in calls]
    for a in filter(None, sent):
        aside(f"{SENT}{rid}:{a.rsplit('/', 1)[-1]}")
    if not all(sent):
        raise RuntimeError("Unconfirmed")
    filed = None
    if record:  # the words are out, so a record that fails is said, never a reason to send again
        try:
            filed = bool(address(say([("publish", dict(key=record["key"], claim=dict(kind="evidence", body=record["text"] + text, cites=[record["cites"], sent[0]])))])[0]))
        except Exception:
            filed = read().filed(sent[0])
    return dict(ok=True, sent=[a.rsplit("/", 1)[-1] for a in sent], filed=filed)


def address(r: object) -> str:
    """Where a daemon call put what it wrote, or nothing when it was refused."""
    ok = r.get("ok") if isinstance(r, dict) else None
    addr = ok.get("message") if isinstance(ok, dict) else ok
    return addr if isinstance(addr, str) else ""

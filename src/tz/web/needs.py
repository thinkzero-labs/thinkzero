"""What needs the person, what tz handled alone, and how each send landed.

This is the only place that decides what needs the person. Every row has one shape, and two sources that rest on the
same record make one row. Pure: it reads one folded State, a Pulse of recent acts, and the page's threads and records.
Every button names a seat. Work that needs a new owner goes to the fixed seat `coordinator` as a recorded ask, which a
configured driver may start a worker for once that seat is closed. A quiet seat keeps its work: quiet means unknown.
Nothing here wakes anyone or costs money. A row's id seals the exact recipients and text the person previewed, so a send
whose row changed since is refused, never redirected.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import re
from functools import cached_property
from itertools import combinations
from typing import Any, Callable, Collection, Iterable, Mapping, Sequence

from tz.cli.asks import AUTO, DIAL, LEVELS, auto_read, ends, fields, level, names
from tz.cli.handoff import _SWITCH
from tz.cli.wake import seat_state
from tz.core.types import SYSTEM_NAMES
from tz.ui.top import _ts

from . import plain, tools
from .reader import DAY, KEY, KINDS as REPORTS, clean, safe, secret

QUIET_S = 15 * 60  # a seat's state is wake.seat_state's. This only says when a quiet seat holding work becomes a row for the person
SPAN_S = 2 * 3600  # how far back the agent timeline goes
COORDINATOR = "coordinator"  # the fixed seat that takes work a quiet seat may have dropped
PREFIX = "fleet:"
KINDS = ("answer", "record", "thread", "turn", "yours", "handoff", "sync", "mention", "maybe", "reply")  # what the list shows first
ADDRESSED = re.compile(r"(?:ask|needs|request|task|handoff)/")
NOTE = re.compile(rf"(?!finding/(?:drift|stuck)-)(?:{'|'.join(REPORTS)})/\S+ from \S+: ")  # how tz tells a seat of a new record. The page shows no drift or stuck finding as a report, so those notes stay messages
TALK = 60  # messages kept per agent
NOBODY = "It waits on a yes and does not say whose."
PASSING = "It says that it waits on you, now or after another step."
SKIP = dict(id="skip", label="Set aside", messages=[])  # sends nothing: the row goes aside on this machine
AWAY = 7  # days that an answer the dial gave stays on the page
FREEZE = "rule/code-freeze"  # the one switch the page sets, as tz reads it: "on: <the rule>" or "off" (docs/operations.md)
FROZEN = "Push, merge, release and deploy nothing until this rule is off."
STILL = "Push, merge, deploy, release, spending, keys, accounts, public posts, emptying .trash and this setting always wait for you."
RULE = "This is a rule that agents follow, not a lock. Each coding tool still asks for its own permissions."
CHOICES = "An agent takes the option it recommends when it can undo it: steps on this computer, and choices between options. Each one is listed here, and you can undo it."
SET = (  # what the person can set the dial to: id, button, level, hours, what it means, what the page says once it is set
    ("ask", "Ask me", "ask", 0, "Every question comes to you.", "Autopilot is off. Every question comes to you."),
    ("review", "Review", "review", 0, "An agent takes the option it recommends for a step on this computer that it can undo. Choices between options still come to you.", "Set to Review."),
    ("auto4", "Autopilot for 4 hours", "autopilot", 4, CHOICES + " After 4 hours every question comes to you again.", "Autopilot is on for 4 hours."),
    ("auto12", "Autopilot for 12 hours", "autopilot", 12, CHOICES + " After 12 hours every question comes to you again.", "Autopilot is on for 12 hours."),
    ("auto", "Autopilot, no end", "autopilot", 0, CHOICES + " It stays on until you turn it off.", "Autopilot is on until you turn it off."))
UNDO = re.compile(rf"\bUndo {AUTO}[\w.-]*\w \(number (\d+) in the log\)\. ")  # how an undo names the answer it takes back. A key can be used again, a log number cannot
ON = re.compile(r"(?:.* closed, so this comes to you\. )?On (\S+/\S+(?: and \S+/\S+)*): ")  # how back() opens an answer to a handback
SENT = "sent:"  # this machine's note of which message each sealed row sent: sent:<row id>:<message id>


class Pulse:
    """Per seat: the seq and time of its last act, its passed and failed checks, and recent act times."""

    def __init__(self) -> None:
        self.last: dict[str, int] = {}
        self.at: dict[str, float] = {}
        self.checks: dict[str, list[tuple[int, bool, float]]] = {}
        self.ticks: dict[str, list[tuple[float, str]]] = {}

    def fold(self, ev: dict[str, Any]) -> None:
        who, kind = ev.get("agent"), ev["kind"]
        if not isinstance(who, str) or who in SYSTEM_NAMES or kind in ("msg.read", "seat.gone", "worker.lost", "worker.offer"):
            return
        self.last[who] = ev["seq"]
        at = self.at[who] = _ts(ev["t"], 0)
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
    `was` the id an older page set it aside under. For what an agent wrote: `what` it asks of the person, how long it takes, what `waits` on it,
    and `unclear`, why the page could not say it plainly. An unclear row is not counted as needing the person."""
    row = dict(at=0, project="", href="", record=None, refs=[], files=[], was="", what="", mins="", waits="", unclear="", suggest={}, also=[]) | row
    what = [[o["id"], [[m["to"]["seat"], m.get("text", ""), m.get("re") or "", bool(m.get("ask"))] for m in o["messages"]], *(o[k] for k in ("record", "rule", "set") if o.get(k))] for o in row["options"]]
    row["id"] = hid(row["kind"] + ":" + extra + ":" + json.dumps(what, sort_keys=True))
    return row


def ago(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s}s" if s < 60 else f"{s // 60} min" if s < 3600 else f"{s // 3600}h" if s < DAY else f"{s // DAY}d"


class Fleet:
    """One read of the fleet for the page. `threads` are page.rows, `records` what reader found addressed to the person or
    naming them, `caught` the seq they caught up to. Build it, then call view() or find()."""

    def __init__(self, state: Any, pulse: Pulse, me: str, now: float, aside: frozenset[str] = frozenset(), threads: Iterable[dict[str, Any]] = (),
                 records: Iterable[dict[str, Any]] = (), caught: int = 0, label: Callable[[str], str] = str, called: str = "", ears: Collection[str] | None = None,
                 hint: str = "", persons: Collection[str] = (), driven: bool = False, role: str = "", hosts: Mapping[str, dict[str, Any]] | None = None) -> None:
        self.s, self.p, self.me, self.now, self.aside, self.called = state, pulse, me, now, aside, called or me.lower()
        self.persons = persons or (me,)  # the seats the person at this computer writes as: only their dial may name others
        self.mine = {me, self.called, *([hint] if hint else ())}  # `hint` is a name that may be the person's, until they said
        self.ears = ears  # the seats something on this computer waits for mail as. None: nobody looked
        self.hosts = hosts or {}  # what tz host on this computer says of its sessions, by seat
        self.driven = driven  # a driver on this computer is running that starts the coordinator when a question waits for it
        self.threads, self.records, self.caught, self.label = list(threads), list(records), caught, label
        self.owed = re.compile(rf"\b(?:{re.escape(me)}|{re.escape(self.called)})(?:'s|’s)?\b|\bwaits? (?:for|on)\b|\byour (?:go|word|call|approval|merge)\b", re.I)
        self.agents = state.seats.agents
        self.may = me in state.claims.switchers() or "steer" in state.rights(me, None if me in self.agents else role or None)  # may the page's seat write the two switches? One that has not joined yet joins as `role`
        self.status: dict[str, str] = {}
        self.notes: list[dict[str, Any]] = []
        self.done: list[dict[str, Any]] = []
        self.dials: dict[str, dict[str, Any]] = {}  # every dial that was ever set, by address
        self.autos: list[tuple[dict[str, Any], dict[str, str]]] = []  # what the dial answered for the person, with what each record says
        for r in state.claims.claims.values():  # one pass: the claim table is the biggest thing in State
            key = r["key"]
            if r["board"] is not None or not isinstance(key, str) or not isinstance(r["body"], str):
                continue
            recent = now - _ts(r["t"], 0) <= DAY
            if key.startswith("handled/") and recent:
                self.done.append(r)
            if key == DIAL:
                self.dials[r["address"]] = r
            if key.startswith(AUTO) and now - _ts(r["t"], 0) <= AWAY * DAY and (said := auto_read(r["body"])):
                self.autos.append((r, said))  # one that its agent withdrew or wrote over stays: the step was taken all the same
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
                if g.get("mode") != "quota":  # several may hold a place in a quota, and nobody goes first
                    self.held.setdefault(g["scope"], {}).setdefault(g["holder"], set()).add((str(meta.get("root") or ""), str(g.get("space") or "")))

    def next(self, r: dict[str, Any]) -> dict[str, Any]:
        """The record that replaced this one. Its body is None when this one was withdrawn."""
        return self.s.claims.claims.get(str(r["replaced_by"]).rsplit("/", 1)[-1]) or dict(seq=float("inf"), body="")

    # who is who

    def heard(self, seat: str) -> float:
        if self.ended(seat):  # the end of its session is not something it did
            return self.p.at.get(seat, 0)
        t = self.s.heard.get(seat)
        return _ts(t, 0) if t else 0

    def ended(self, seat: str) -> bool:
        """Its session is over and it has done nothing since, but nobody closed its seat, so it may come back."""
        a = self.agents.get(seat, {})
        return a.get("phase") == "gone" and not a.get("closed") and self.p.last.get(seat, 0) <= self.s.seats.seats.get(a.get("seat") or "", {}).get("last_seq", 0)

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
        if plan := tools.card(self.s, seat).get("plan"):  # what tz me plan="..." wrote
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
        for r in sorted([*self.asks(), *self.told(), *self.yours(), *self.handoffs(), *self.syncs()], key=lambda r: KINDS.index(r["kind"])):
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
        part of it went, the row stays with that choice alone: another one could tell the same agents something else."""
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
        return [k for k in (PREFIX + r["id"], *r["was"].split()) if k in self.aside]

    def told(self) -> list[dict[str, Any]]:
        """Threads that stopped or got a reply, and records addressed to the person or naming them. A record that asks takes an
        answer. For the rest there is nothing to send from here: each opens where it can be dealt with, or goes aside."""
        rows: list[dict[str, Any]] = []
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
            if ((turn := it.get("turn")) or it.get("maybe")) and it["seq"] <= self.caught:
                continue  # read from text, so a Catch up after it settles it. A real ask stays until it is answered
            r = self.s.claims.claims.get(self.s.claims.by_board_key.get((None, key)) or "") or {}
            # The record tz ask wrote beside its message is that ask. Any other record that cites an ask is its own thing.
            asks = [a for a in r.get("cites") or () if key.startswith("ask/") and (m := self.s.messages.messages.get(a.rsplit("/", 1)[-1])) and m["ask"] and m["from"] == r["agent"] and m["target"] in (self.me, "human")]
            there = bool(r.get("address")) and it["seat"] != self.me
            answers = self.back([(it, r["address"])]) if (turn or asked) and there else []
            told = (f"Asked by {it['name']}" if asked else f"From {it['name']}’s report") + (f". {it['seat']} has closed, so your answer goes to {COORDINATOR}" if answers and self.closed(it["seat"]) else "")
            says = self.reads(r.get("body") or it["body"], turn or "", bool(turn or asked))
            if answers and (yes := says.pop("recommend")):
                answers.insert(0, answers[0] | dict(id="yes", label="Yes", key="y", write=False, messages=[m | dict(text=f"{m['text']}Yes: {yes}") for m in answers[0]["messages"]], record=answers[0]["record"] | dict(text=f"{answers[0]['record']['text']}Yes: {yes}")))
            if turn or not asked:
                says |= dict(unclear=says["unclear"] or ("" if turn else (PASSING if it["named"] else NOBODY) if it.get("maybe") else "It only names you."))
                if says["unclear"] and there:
                    answers.append(self.unclear(it))
            said = turn or asked or it.get("maybe") or next((p for p in re.split(r"(?<=[.!?])\s+", it["body"]) if self.owed.search(p)), "")
            rows.append(seal(dict(kind="turn" if turn else "record" if asked else "maybe" if it.get("maybe") else "mention", title=(says.pop("title") if turn or asked else "") or (it["title"] if asked or not said else safe(said, 119)), at=it["at"], seats=[it["seat"]], project=it["channel"],
                                  sub=told if turn or asked or it.get("maybe") else f"{it['name']} names you. That is a guess from its words", record=it, **{k: v for k, v in says.items() if k not in ("title", "recommend")},
                                  href="#/r/" + key[5:] if key.startswith("task/") else "", refs=[r.get("address") or key, key, *asks], was=f"n:{it['seq']}", options=[*answers, SKIP]), f"{key}:{it['seq']}"))
        return self.one_go(sorted(rows, key=lambda r: -r["at"]))

    @cached_property
    def seat_names(self) -> re.Pattern[str] | None:
        return plain.names([s for s in self.agents if s not in (self.me, self.called, COORDINATOR) and s not in SYSTEM_NAMES and KEY.fullmatch(s) and self.now - self.heard(s) <= 2 * DAY])

    def reads(self, body: str, turn: str, mine: bool) -> dict[str, Any]:
        """What an agent wrote for the person, as a row: its title, what it asks, the minutes and what waits. The agent's own `title:` and `waits:`
        come first. Without them the title is its next step for the person, or the one question it asks. With neither, `unclear` says why."""
        text, said = fields(body)
        said = {k: safe(v, 240) for k, v in said.items()}
        about = turn or text
        title = said.get("title") or (plain.step(turn, {self.me, self.called}, self.seat_names) if turn else plain.question(text, self.seat_names) if mine else "")
        several = not said.get("title") and plain.many(about)
        why = "" if title and not several else "It holds several questions." if several else "It does not say plainly what it needs."
        return dict(title="" if several else safe(title, 119), what=plain.kind(title, said.get("kind", "")) if title and not several else "", mins=plain.minutes(about) if turn or plain.kind(title) == "Read" else "", waits=said.get("waits", ""), recommend=said.get("recommend", ""), suggest={k: said[k] for k in ("kind", "recommend", "undo") if k in said}, unclear=why if turn else "")

    def back(self, on: list[tuple[dict[str, Any], str]]) -> list[dict[str, Any]]:
        """Answer records that ask the person or say they act next: one record, or several that wait on the same go. The words go to each seat that wrote
        one, or as a question to the coordinator for the ones that have closed. The same words are filed as the person's decision, citing each record,
        which ends the row for everyone."""
        listed = lambda its: "On " + " and ".join(it["key"] for it in its) + ": "
        to: dict[str, list[dict[str, Any]]] = {}
        gone = [it for it, _ in on if self.closed(it["seat"])]
        for it, _ in on:
            if it not in gone:
                to.setdefault(it["seat"], []).append(it)
        msgs = [dict(to=self.target(seat), text=listed(its)) for seat, its in to.items()]
        if gone:
            shut = list(dict.fromkeys(it["seat"] for it in gone if it["seat"] != COORDINATOR))
            msgs.append(dict(to=self.target(COORDINATOR), ask=True, text=(f"{' and '.join(shut)} {'have' if len(shut) > 1 else 'has'} closed, so this comes to you. " if shut else "") + listed(gone)))
        first, text = on[0][0], listed([it for it, _ in on])
        topic = re.sub(r"[^\w.-]", "-", first["key"].split("/", 1)[-1])[:60]
        record = dict(key=f"proposal/{self.called}-{topic}-{first['seq']}", cites=[a for _, a in on], text=text)
        return [dict(id="answer", write=True, label="Answer", messages=msgs, record=record)]

    def unclear(self, it: dict[str, Any]) -> dict[str, Any]:
        """Send it back: the seat that wrote it, or the coordinator when that one has closed, puts it plainly, or says that it is not the person's."""
        words = (f"{it['key']} waits on a yes and does not say whose. If it is mine, ask me one question at a time, in words that someone outside the work understands: "
                 f"tz ask {self.called} \"...\" --title \"...\" --waits \"...\". If it is not, file it again and name who acts next.") if it.get("maybe") and not it["named"] else (
                 f"{it['key']} names me, but I can't tell what you need from me. If something still waits on me, ask me one question at a time, in words that someone outside the work understands: "
                 f"tz ask {self.called} \"...\" --title \"...\" --waits \"...\". If nothing does, file it again without my name.")
        gone = self.closed(it["seat"]) and it["seat"] != COORDINATOR
        return dict(id="plain", label="Ask for a plain question", messages=[dict(to=self.target(COORDINATOR), ask=True, text=f"{it['seat']} has closed, so this comes to you. {words}") if gone else dict(to=self.target(it["seat"]), text=words)])

    def one_go(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Reports that wait on the same freeze or hold are one row with a count. They join only when the whole step says so in the same words, with
        nothing left out of the title no suggestion of its own and no sentence after it, which could be a limit: "Lift the site freeze" and "Lift the freeze" are two decisions, and so are two that only say "Say go"."""
        sent, by = self.sent(), {}
        for r in rows:
            if r["kind"] == "turn" and not r["unclear"] and not r["suggest"] and not r["record"]["more"] and "(" not in r["record"]["turn"] and plain.HOLD.match(r["title"]) and not self.hidden(r):
                by.setdefault(" ".join(re.findall(r"\w+", f"{r['title']} {r['record']['turn']}".lower())), []).append(r)
        for same in by.values():
            if len(same) > 1 and (both := self.joined(same))["id"] in sent:  # part of this one went out, so it stays as it was
                rows = [both if r is same[0] else r for r in rows if r is same[0] or r not in same]
                continue
            left = [r for r in same if not self.answered(r)]
            if len(left) > 1:
                both = self.joined(left)
                rows = [both if r is left[0] else r for r in rows if r is left[0] or r not in left]
        return [r for r in rows if r["kind"] != "turn" or r["id"] in sent or not self.answered(r)]

    @cached_property
    def replied(self) -> list[tuple[int, list[str], bool]]:
        """The records that the person's messages of the last day answer, by the message's number in the log. Only what back() sent counts, which its key
        says, or a recorded question to the coordinator, which has no key. That one says that the writer has closed, or its writer is the coordinator, and the
        last value is True. "On handback/x: ..." typed to an agent answers nothing."""
        back = lambda m: m["ask"] and m["target"] == COORDINATOR if not m["key"] else m["key"].startswith(PREFIX) and m["key"].split(":")[2:3] in (["answer"], ["yes"]) and not m["re"]
        ms = (m for m in self.s.messages.messages.values() if m["from"] == self.me and not m["cancelled"] and isinstance(m["body"], str) and back(m) and self.now - _ts(m["t"], 0) <= DAY)
        return [(m["seq"], on[1].split(" and "), not m["key"] and m["body"].startswith("On ")) for m in ms if (on := ON.match(m["body"]))]

    def answered(self, r: dict[str, Any]) -> bool:
        """Did an answer to this handback go out in the last day, alone or with others? One that went out and could not be filed is not asked again."""
        return any(seq > it["seq"] and it["key"] in keys and (it["seat"] == COORDINATOR or not own) for it in [r["record"], *r["also"]] for seq, keys, own in self.replied)

    def joined(self, same: list[dict[str, Any]]) -> dict[str, Any]:
        first = same[0]
        on = [(r["record"], r["refs"][0]) for r in same]
        waits = [r["waits"] for r in same if r["waits"]]
        return seal(dict(kind="turn", title=first["title"], at=first["at"], seats=list(dict.fromkeys(s for r in same for s in r["seats"])), project=first["project"], sub=f"{len(same)} reports wait on it", what=first["what"],
                           mins=first["mins"], waits=" ".join(w.rstrip(".") + "." for w in waits), record=first["record"], also=[r["record"] for r in same[1:]], refs=[x for r in same for x in r["refs"]], was=" ".join(r["was"] for r in same),
                           options=[*self.back(on), SKIP]), " ".join(f"{r['record']['key']}:{r['record']['seq']}" for r in same))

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

    def order(self) -> dict[str, dict[str, list[tuple[str, str]]]]:
        return self._order  # worked out once for a read: the rows and every agent's line ask for it

    @cached_property
    def _order(self) -> dict[str, dict[str, list[tuple[str, str]]]]:
        """Who goes before whom on a file that several hold in one checkout, by seat. tz settles it: whoever held the file first goes first, and
        the later seat is told so when it claims or edits. So this is shown on the agents and is never a question to the person.
        The place in line is the daemon's own, read as it reads it: a folder that a seat claimed before it claimed the file counts from the folder, and only
        claims in the same repository count. A file that only one seat names is not here, also when another seat holds its folder. So the page never names another seat than tz told."""
        from tz.daemon.leases import _since  # here, so that reading the page's rows does not load the daemon

        found: dict[tuple[str, str, str], tuple[int, int]] = {}  # (file, first, later) -> the log lines their holds began on
        now = int(self.now * 1000)
        for sc, seats in sorted(self.held.items()):
            for space in sorted({sp for places in seats.values() for _, sp in places}) if len(seats) > 1 else ():
                held = self.s.resources.active(sc, now_ms=now, space=space or None)
                line = sorted(((at, x) for x in seats if (at := _since(held, x, sc)) is not None))
                for (at, a), (bt, b) in combinations(line, 2):  # a held it before b
                    if at < bt and any((sa or sb) == space and (not sa or not sb or sa == sb) and (not ra or not rb or ra == rb) for ra, sa in seats[a] for rb, sb in seats[b]):
                        found.setdefault((sc, a, b), (at, bt))
        out: dict[str, dict[str, list[tuple[str, str]]]] = {}
        for (sc, a, b), (at, bt) in sorted(found.items(), key=lambda kv: (kv[0][0], kv[1])):  # each agent's list in the order of the line
            out.setdefault(b, {}).setdefault("after", []).append((sc, a))
            out.setdefault(a, {}).setdefault("before", []).append((sc, b))
        return out

    def yours(self) -> list[dict[str, Any]]:
        """An agent that goes after the person on a file: the person holds it and only they can let go of it. Nothing to send, so it opens the agent."""
        rows = []
        for seat, by in sorted(self.order().items()):
            files = [sc for sc, first in by.get("after", ()) if first in self.mine]
            if files and seat not in self.mine:
                more = f" and {len(files) - 1} more" if len(files) > 1 else ""
                rows.append(seal(dict(kind="yours", title=f"{seat} waits for a file you hold", sub=f"You hold {files[0]}{more}. {seat} goes on when you run tz done.", seats=[seat], files=files[:6],
                                      href=f"#/a/{seat}", options=[SKIP]), f"{seat}:{' '.join(files)}"))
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
            asked = f"{' and '.join(who)} ask the same thing" if both else f"{who[0]} asks you"
            says = self.reads(g[0]["body"], "", True)
            rows.append(seal(dict(kind="answer", seats=who, at=int(_ts(g[-1]["t"], 0)), href=f"#/r/{task}" if task else "", refs=[m["address"] for m in g],
                                  title=says["title"] or asked, sub=asked if says["title"] else safe(text, 220), what=says["what"], mins=says["mins"], waits=says["waits"], asks=dict(text=clean(text, 2000)) | said,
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
        replied = m["answered_by"] is not None or (to, m["address"]) in self.replies
        acted = (to, m["address"]) in self.cited
        return dict(seat=to, mid=m["id"], seq=m["seq"], body=m["body"], sent=True, seen=self.read(to, m) or replied, replied=replied, acted=acted,
                    ask=bool(m["ask"]), queued=bool(m["ask"]) and not replied, answer=m["re"] is not None,
                    back=(to, m["address"]) in self.backs or self.to_me(m["answered_by"]), passed=self.passes.get((to, m["address"]), []))

    def to_me(self, address: str | None) -> bool:
        """Did this message go to the person? An ask also counts as answered by a message that passes it on, and that is no answer to them."""
        m = self.s.messages.messages.get(str(address or "").rsplit("/", 1)[-1])
        return bool(m) and m["target"] in (self.me, "human")

    @cached_property
    def backs(self) -> set[tuple[str, str]]:
        """The answers that came to the person: who wrote one, and to which message."""
        return {(m["from"], m["re"]) for m in self.s.messages.messages.values() if m["re"] and not m["cancelled"] and m["target"] in (self.me, "human")}

    @cached_property
    def passes(self) -> dict[tuple[str, str], list[str]]:
        """Who a recipient passed a message on to: the agents, a role or a #board it wrote to in a message that names the first as what it answers.
        Only the log says so. A recipient that told someone in other words passed nothing on, as far as the page knows."""
        out: dict[tuple[str, str], list[str]] = {}
        for m in sorted(self.s.messages.messages.values(), key=lambda m: m["seq"]):
            if m["re"] and not m["cancelled"] and m["target"] and m["target"] not in (self.me, "human", m["from"]):
                seats, to = out.setdefault((m["from"], m["re"]), []), {"board": "#", "task": "task "}.get(m["target_kind"], "") + str(m["target"])
                if to not in seats:
                    seats.append(to)
        return out

    def owes(self) -> dict[str, Any]:
        """The questions one agent asked another in the last week that have no answer, and the three agents that owe the most of them."""
        n: dict[str, int] = {}
        for m in self.s.messages.messages.values():
            if m["ask"] and not m["cancelled"] and m["answered_by"] is None and m["target_kind"] in ("agent", "name") and m["target"] in self.agents \
                    and not {m["from"], m["target"]} & {self.me, "human"} and m["from"] != m["target"] and self.now - _ts(m["t"], 0) <= 7 * DAY:
                n[m["target"]] = n.get(m["target"], 0) + 1
        return dict(total=sum(n.values()), top=[[seat, c] for seat, c in sorted(n.items(), key=lambda x: (-x[1], x[0]))[:3]])

    @cached_property
    def freeze(self) -> dict[str, Any]:
        """The code freeze as tz reads it: the record `rule/code-freeze`, on while it says `on`. `may`: this page's seat may write it, so `row` offers
        the other state. A rule tells agents, it locks nothing. A note under the key that is no decision is not the switch, as in tz's own reading."""
        r = self.s.claims.claims.get(self.s.claims.by_board_key.get((None, FREEZE)) or "") or {}
        said = _SWITCH.fullmatch(r["body"].strip()) if r.get("active") and r.get("kind") == "decision" and isinstance(r.get("body"), str) else None
        on, may = bool(said) and said[1].lower() == "on", self.may
        options = [dict(id="off" if on else "on", label="Turn it off" if on else "Turn it on", messages=[], about="Agents read this at their next tz call and in every brief. It is a rule they are told, not a lock.",
                        done=f"Code freeze is {'off' if on else 'on'}. Agents read it at their next tz call.", set=dict(key=FREEZE, text="off" if on else f"on: {FROZEN}"))] if may else []
        row = seal(dict(kind="switch", title="Code freeze", sub=clean(said[2] or "", 300) if on else "Nothing is frozen by rule.", seats=[COORDINATOR], refs=[FREEZE], options=options), r.get("address") or "")
        return dict(on=on, text=clean(said[2] or "", 300) if on else "", by=r["agent"] if said else "", at=int(_ts(r["t"], 0)) if said else 0, may=may, row=row)

    @cached_property
    def replies(self) -> set[tuple[str, str]]:
        return {(m["from"], m["re"]) for m in self.s.messages.messages.values() if m["re"] and not m["cancelled"]}

    @cached_property
    def cited(self) -> set[tuple[str, str]]:
        return {(r["agent"], c) for r in self.s.claims.claims.values() for c in r.get("cites") or () if isinstance(c, str)}

    def talk(self) -> dict[str, list[dict[str, Any]]]:
        """What the person and each agent wrote to each other in the last week, oldest first, and how the person's own landed. The note tz sends
        beside a report is left out, since the page shows the report itself."""
        out: dict[str, list[dict[str, Any]]] = {}
        for m in self.s.messages.messages.values():
            mine = m["from"] == self.me
            seat = m["target"] if mine else m["from"]
            if m["cancelled"] or m["target_kind"] not in ("agent", "name") or not mine and m["target"] not in (self.me, "human") or seat not in self.agents and seat != COORDINATOR or seat == self.me \
                    or not isinstance(m["body"], str) or self.now - _ts(m["t"], 0) > 7 * DAY or not mine and NOTE.match(m["body"]):
                continue
            land = self.progress(m) if mine else {}
            out.setdefault(seat, []).append(land | dict(mid=m["id"], seq=m["seq"], at=int(_ts(m["t"], 0)), mine=mine, body=clean(m["body"], 2000), ask=bool(m["ask"]), re=bool(m["re"]), of=str(m["re"] or "").rsplit("/", 1)[-1]))
        return {seat: sorted(ms, key=lambda x: x["seq"])[-TALK:] for seat, ms in out.items()}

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
        """Agents that acted within a day, that hold something, that `rows` asks the person about, or that they wrote to from here. One that waits for the person to drive it stays a week, and
        one whose session tz host keeps open stays as long as that is."""
        out, asked = [], {s for r in rows for s in r["seats"]} | {m["target"] for ms in self.sent().values() for m in ms}
        order, apart = self.order(), self.apart()
        went: dict[str, int] = {}
        for m in self.s.messages.messages.values():
            if m["from"] == self.me:
                went[m["target"]] = max(went.get(m["target"], 0), m["seq"])
        for seat, info in (self.agents | ({COORDINATOR: self.agents.get(COORDINATOR, {})} if self.starts else {})).items():
            if seat in SYSTEM_NAMES or not KEY.fullmatch(seat) or seat == self.me:
                continue
            heard = self.heard(seat)
            state, task = self.state(seat), bool(self.s.tasks.open_held.get(seat))
            drive, old = self.drive(seat, state), self.now - heard
            if old > DAY and not (self.grants.get(seat) or task or seat in asked or seat == COORDINATOR and self.starts or drive and old <= 7 * DAY or self.hosts.get(seat, {}).get("open")):
                continue
            ticks = [dict(at=int(t), mark=k) for t, k in self.p.ticks.get(seat, ()) if self.now - t <= SPAN_S]
            harness = tools.harness(self.s, seat, self.s.seats.seats.get(info.get("seat") or "", {}).get("harness"))
            out.append(dict(seat=seat, kind=tools.kind(harness, tools.card(self.s, seat).get("model")), ended=self.ended(seat), state=state, acted=int(heard), began=int(_ts(self.s.seats.seats.get(info.get("seat") or "", {}).get("joined_t"), 0)), plan=self.plan_of(seat),
                            files=self.grants.get(seat, [])[:8], after=order.get(seat, {}).get("after", [])[:8], before=order.get(seat, {}).get("before", [])[:8], apart=sorted(apart.get(seat, ())), harness=harness, ticks=ticks, drive=drive, task=task, host=self.hosts.get(seat),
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
        harness = tools.harness(self.s, seat, self.s.seats.seats.get(self.agents[seat].get("seat") or "", {}).get("harness"))
        asks = f"{len(old)} ask{'s' * (len(old) > 1)} unread, {'the oldest ' * (len(old) > 1)}for {ago(self.now - min(old))}. "
        return asks + ("Nothing here is waiting for its mail. It may be in one long turn. If it has stopped, resume it or hand its work on." if re.search("claude|codex", harness, re.I) else
                       "Nothing on this computer can wake it. Open its window and send it any message, or hand its work on.")

    def agent_row(self, seat: str, state: str, went: int) -> dict[str, Any]:
        """Write to one agent, sync it, and for a quiet one, ask about its work. Its id moves with `went`, the last message the
        person sent there, so the same button works again. An agent's own acts leave it alone, unless they end its being quiet."""
        starts = seat == COORDINATOR and self.starts
        options = [] if state == "closed" and not starts else [dict(id="write", write=True, label="Write", key="w", messages=[dict(to=self.target(seat), text="") | (dict(ask=True) if starts else {})])]
        options += [dict(id="sync", label="Sync", key="s", messages=[
            dict(to=self.target(seat), text="Check in: say what you are doing now and what changed since you started. tz brief shows what you missed.")])]
        if state == "quiet" and self.now - self.heard(seat) > QUIET_S:
            files = self.grants.get(seat, [])
            held = ", ".join(files[:3]) + (f" and {len(files) - 3} more" if len(files) > 3 else "")
            options += [o for o in self.resume(seat, self.plan_of(seat) or "its open work", held) if o["id"] == "handoff"]
        return seal(dict(kind="agent", title=seat, sub=self.plan_of(seat), seats=[seat], files=[], refs=[f"seat/{seat}"], options=options), f"{seat}:{went}")

    # the dial: what agents may settle without the person, and what they settled

    def reach(self, r: dict[str, Any]) -> set[str]:
        """The names whose questions this dial answers, as asks.covered decides it: its writer's, and the ones it names when the person at this computer wrote it."""
        return {r["agent"], *(names(r["body"]) if r["agent"] in self.persons else ())}

    @cached_property
    def dial(self) -> dict[str, Any]:
        """The one record that says how much agents settle alone, as a row whose choices set it. `level` is what holds now for questions to any of the
        person's names: a dial that ran out says ask, and so does one that answers for none of them, with who wrote it in `by`. `gap` is a name of theirs
        that it leaves out, and `fix` says that setting it from this page would take that name in. `on` is the name it answers for when the person has
        not said yet that the name is theirs."""
        r = next((r for r in self.dials.values() if r["active"]), None)
        body, reach = (r["body"], self.reach(r)) if r else ("", set())
        holds = level(body, self.now) if reach & self.mine else "ask"
        until = (ends(body) or 0) if holds != "ask" else 0
        gap = next((n for n in (self.called, self.me) if n not in reach and n.lower() not in {m.lower() for m in reach}), "") if holds != "ask" else ""
        fix = self.me in self.persons
        also = [self.called] if self.called != self.me and fix else []
        # every setting is always there, in one order, so a key on the page never means another one. `same`: it is set to this now, and setting it again would change nothing
        options = [dict(id=i, label=label, messages=[], about=f"{about} {STILL} {RULE}", done=done, same=not (to != holds or gap and fix or to == "autopilot" and bool(hours or until)),
                        rule=dict(level=to, hours=hours, names=also, text=f"level: {to}" + (f", until {hours} hours after you press" if hours else "") + (f", for {also[0]} too" if also else "")))
                   for i, label, to, hours, about, done in SET] if self.may else []
        row = seal(dict(kind="dial", title="Autopilot", sub=f"What agents may settle without you. {STILL} {RULE}", seats=[COORDINATOR], refs=[DIAL], options=options), r["address"] if r else "")
        return dict(level=holds, until=int(until), at=int(_ts(r["t"], 0)) if r else 0, by=r["agent"] if r and not reach & self.mine else "", gap=gap, fix=fix, on=next(iter(reach & self.mine - {self.me, self.called}), "") if holds != "ask" else "",
                    seq=r["seq"] if r else 0, row=row)

    @cached_property
    def undone(self) -> set[str]:
        """The answers that the person took back: they filed so, or their message about it is out and only the filing failed."""
        out = {c for r in self.s.claims.claims.values() if r["agent"] == self.me and r["active"] and str(r["key"] or "").startswith(f"proposal/{self.called}-undo-") for c in r.get("cites") or ()}
        at = {str(r["seq"]): r["address"] for r, _ in self.autos}
        for m in self.s.messages.messages.values() if at else ():
            if m["from"] == self.me and not m["cancelled"] and isinstance(m["body"], str) and (named := UNDO.search(m["body"])) and named[1] in at:
                out.add(at[named[1]])
        return out

    @cached_property
    def settled(self) -> list[tuple[dict[str, Any], dict[str, str], dict[str, Any] | None]]:
        """What agents settled on the person's behalf in the last week, oldest first, each with the dial it cites. An agent can write over its own
        answer, so the first text stays, and a later one with the same question and the same option is not a second answer."""
        out, again = [], set()
        for r, said in sorted(self.autos, key=lambda x: x[0]["seq"]):
            after = self.next(r)
            then = auto_read(after["body"])
            if then and all(then[k] == said[k] for k in ("for", "question", "recommend")):
                again.add(after["seq"])
            under = next((d for c in r.get("cites") or () if (d := self.dials.get(c)) and self.reach(d) & self.mine), None)
            if r["seq"] not in again and said["for"] in self.mine | (self.reach(under) if under else set()):
                out.append((r, said, under))
        return out

    @cached_property
    def away(self) -> list[dict[str, Any]]:
        """The newest of what agents settled, newest first. Each can be undone: the words go to the seat that did it, or to the coordinator when that
        seat has closed. Two in a row undone under one dial also set the dial back to ask."""
        runs: dict[str, list[str]] = {}  # dial -> the answers given under it, in order
        for r, _, under in self.settled:
            if under:
                runs.setdefault(under["address"], []).append(r["address"])
        spot = {a: (run, i) for run in runs.values() for i, a in enumerate(run)}
        out = []
        for r, said, under in self.settled[:-TALK - 1:-1]:
            run, i = spot.get(r["address"], ([], 0))
            second = self.dial["level"] != "ask" and under is not None and under["active"] and any(a in self.undone for a in (*run[max(0, i - 1):i], *run[i + 1:i + 2]))
            covered = under is not None and r["seq"] < self.next(under)["seq"] and said["for"] in self.reach(under) and said["kind"] in LEVELS[level(under["body"], _ts(r["t"], 0))]
            said = {k: safe(v, 400) for k, v in said.items()}
            it = dict(key=r["key"], seq=r["seq"], at=int(_ts(r["t"], 0)), seat=r["agent"], undone=r["address"] in self.undone, covered=covered, row=None, **{k: said[k] for k in ("question", "kind", "recommend", "undo", "level")})
            it["title"] = it["recommend"][:1].upper() + it["recommend"][1:]  # an agent writes its option as the end of a sentence. Here it is a line of its own
            if not it["undone"]:
                it["row"] = self.reverse(it, r["address"], second)
            out.append(it)
        return out

    def reverse(self, it: dict[str, Any], address: str, second: bool) -> dict[str, Any]:
        seat, gone = it["seat"], self.closed(it["seat"]) or self.state(it["seat"]) == "absent"
        words = f"Undo {it['key']} (number {it['seq']} in the log). The answer is no to: {it['recommend']}. To undo it: {it['undo']}. Tell me when it is done."
        msg = dict(to=self.target(COORDINATOR), ask=True, text=f"{seat} has closed, so this comes to you. {words}") if gone and seat != COORDINATOR else dict(to=self.target(seat), text=words)
        option = dict(id="undo", label="Undo it", messages=[msg], record=dict(key=f"proposal/{self.called}-undo-{it['key'].split('/', 1)[1]}-{it['seq']}", cites=[address], text=words),
                      about="tz changes nothing itself. It tells the agent to undo this and files that you said no.", done=f"Told {msg['to']['seat']} to undo it")
        if second:
            option |= dict(rule=dict(level="ask", hours=0, names=[], text="level: ask"), about=option["about"] + " This is the second undo in a row, so it also turns autopilot off.", done=option["done"] + ", and autopilot is off")
        return seal(dict(kind="auto", title=it["title"], sub=f"{seat} asked: {it['question']}", at=it["at"], seats=[seat, COORDINATOR], refs=[address, it["key"]], options=[option]), address)

    def capped(self) -> bool:
        """Does the last word of the coordinator's driver today leave doubt that it starts one for the next question? Its record driver/coordinator says
        "started coordinator: ... (2 of 3 today)" after a start with starts left. Anything else from today leaves doubt: the cap reached, the last start used, or a worker that failed, which says no count."""
        r = self.s.claims.claims.get(self.s.claims.by_board_key.get((None, f"driver/{COORDINATOR}")) or "") or {}
        day = lambda t: datetime.date.fromtimestamp(t)
        left = re.match(r"started .*\((\d+) of (\d+) today\)\s*$", str(r.get("body") or ""), re.S)
        return bool(r.get("active")) and day(_ts(r.get("t"), 0)) == day(self.now) and not (left and int(left[1]) < int(left[2]))

    @cached_property
    def starts(self) -> bool:
        """Nobody runs the coordinator now, and a driver on this computer would start it for a question. So a message to it goes as one: a plain note starts nothing."""
        return bool(self.driven) and self.state(COORDINATOR) in ("closed", "absent") and not self.capped()

    def view(self) -> dict[str, Any]:
        crew = self.target(COORDINATOR) if COORDINATOR in self.agents or self.driven or f"{COORDINATOR}-driver" in self.status else None
        if crew and self.starts:
            crew |= dict(driver=True, why="not running: a driver on this computer starts it when a question waits for it")
        rows = self.needs()
        return dict(coordinator=crew, needs=rows, aside=[k for r in self.rows() for k in self.hidden(r)], handled=self.handled(), tracker=self.tracker(), talk=self.talk(), dial=self.dial, freeze=self.freeze, owes=self.owes(), away=self.away, away_n=len(self.settled), away_new=sum(r["seq"] > self.caught and r["address"] not in self.undone for r, _, _ in self.settled),
                    agents=self.seats(rows), span_s=SPAN_S)

    def find(self, rid: str, option: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
        rows = self.needs()
        for r in [*rows, self.dial["row"], self.freeze["row"], *(a["row"] for a in self.away if a["row"]), *(a["row"] for a in self.seats(rows))]:
            if r["id"] == rid:
                o = next((o for o in r["options"] if o["id"] == option and not o.get("same")), None)  # setting what is set already writes nothing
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
    if rule := option.get("rule"):  # first, so that a press that also stops the dial never leaves it on
        res = say([("publish", dict(key=DIAL, if_seq=fleet.s.seq, claim=dict(kind="decision", priority="standing", body=dial_text(rule, fleet.now))))])[0]
        if not address(res):
            raise Refused("moved" if "CAS conflict" in str(res.get("refused")) else "rights")
        if not option["messages"]:
            return dict(ok=True, sent=[])
    if switch := option.get("set"):  # a rule agents are told, written as the person: tz refuses it for a seat that has no steer right and is not in rule/switches
        res = say([("publish", dict(key=switch["key"], if_seq=fleet.s.seq, claim=dict(kind="decision", priority="standing", body=switch["text"])))])[0]
        if not address(res):
            raise Refused("moved" if "CAS conflict" in str(res.get("refused")) else "rights")
        return dict(ok=True, sent=[])
    if not option["messages"]:
        for key in row["was"].split() if any(o.get("record") for o in row["options"]) else [PREFIX + rid]:  # that row's id moves when the seat it answers closes
            aside(key)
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
            filed = bool(address(say([("publish", dict(key=record["key"], claim=dict(kind="evidence", body=record["text"] + (text if write else ""), cites=[*record["cites"], *sent])))])[0]))
        except Exception:
            filed = read().filed(sent[0])
    return dict(ok=True, sent=[a.rsplit("/", 1)[-1] for a in sent], filed=filed)


def dial_text(rule: dict[str, Any], now: float) -> str:
    """The dial as agents read it: the lines tz reads, then what they mean."""
    end = datetime.datetime.fromtimestamp(now + rule["hours"] * 3600, datetime.timezone.utc)
    lines = [f"level: {rule['level']}", *([f"until: {end:%Y-%m-%dT%H:%M:%SZ}"] if rule["hours"] else []), *([f"names: {', '.join(rule['names'])}"] if rule["names"] else [])]
    means = dict(ask="Every question waits for me.", review="Take the option you recommend for a step on this computer that you can undo.",
                 autopilot="Take the option you recommend when you can undo it, for steps on this computer and for choices.")[rule["level"]]
    return "\n".join(lines) + f"\n\n{means} Ask with tz ask and its kind, recommend and undo, so that it is on record. {STILL.replace('this setting', 'this record').replace('wait for you', 'wait for me')}"


def address(r: object) -> str:
    """Where a daemon call put what it wrote, or nothing when it was refused."""
    ok = r.get("ok") if isinstance(r, dict) else None
    addr = ok.get("message") if isinstance(ok, dict) else ok
    return addr if isinstance(addr, str) else ""

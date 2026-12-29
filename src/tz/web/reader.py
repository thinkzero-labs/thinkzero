"""Reads a fleet log into what the page shows: who needs the person, what changed, which seats are open.

Nothing here writes. State comes from fleet writes only, so a quiet seat may still be working.
"""

from __future__ import annotations

import json
import re
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

from tz.cli.handoff import fold as handoff_state
from tz.core.fleet import State
from tz.core.log import scan_bytes
from tz.core.types import SYSTEM_NAMES
from tz.ui.seat_state import _WORK_KINDS, seat_states
from tz.ui.top import _ask_parts, _ts

from . import plain

DAY = 86400
KEY = re.compile(r"^[\w./-]{1,145}$", re.ASCII)
DONE = re.compile(r"^(?:closed|resolved|settled|withdrawn|cancelled|superseded|fixed)\b", re.I)
WAITING = ("handback/", "plan/", "proposal/", "finding/", "note/", "spec/")  # the records in which an agent says in passing that it waits on a yes
KINDS = {"finding": "Finding", "handback": "Report", "change": "Change", "run": "Run", "handoff": "Handoff", "steer": "Direction"}
# The words after a secret-sounding word go, assigned or not. The lead-in is bounded so one long word cannot stall the page.
_SECRET = re.compile(
    r"(?i)(?:(?<!\S)\S{0,80}?)?(?:password|passwd|secret|authorization|api[_-]?key|access[_-]?token|cookie|bearer|private[_-]?key)\S*\s*[:=]?\s*\S+(?:\s+\S+)?"
    r"|-----BEGIN [A-Z ]{0,30}PRIVATE KEY-----.{0,6000}?(?:-----END [A-Z ]{0,30}PRIVATE KEY-----|$)"
    r"|(?<![\w-])-u\s+[^\s:]{1,80}:\S+|://[^\s/:@]{1,80}:[^\s/@]{1,200}@"
    # A value set with pwd, token or key. Token and key need a digit before any slash, so "key: we ship" and key=ask/ada/x-1 stay.
    r"|(?<![A-Za-z0-9])pwd\s*[:=]\s*\S+|(?<![A-Za-z0-9])(?:token|key)\s*[:=]\s*(?=[^\s/]{0,80}\d)[^\s/]{6,}\S*")
# A key prefix counts only at the start of a word, so "task-runner" and "desk-bound" are left alone.
_TOKEN = re.compile(r"(?i)(?<![A-Za-z0-9])(?:sk-|gh[pousr]_|github_pat_|glpat-|hf_|npm_|xox[baprs]-)[\w./+=-]+|\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"
                    r"|[A-Za-z0-9_+=]{32,}|[A-Za-z0-9_+=-]{64,}")
# A link with ? or @ goes from its scheme on. Tried once per word, so a long run of schemes costs one pass.
_LINK = re.compile(r"(?<!\S)(\S*?)\bhttps?://(\S+)")


def _link(m: re.Match[str]) -> str:
    return m[1] + "[redacted]" if re.search(r"[@?]", m[2][1:-1]) else m[0]


def _hide(text: str) -> str:
    return _TOKEN.sub("[redacted]", _LINK.sub(_link, _SECRET.sub("[redacted]", text)))


def _head(value: str, cap: int = 12000) -> str:
    """The start of a text, up to its first `cap` characters in words. Blank runs do not count, so padding cannot push a report's words out of reach."""
    if len(value) <= cap:
        return value
    n = 0
    for word in re.finditer(r"\S+", value):
        if n + len(word[0]) >= cap:
            return value[:word.start() + cap - n]
        n += len(word[0]) + 1
    return value


def safe(value: object, cap: int = 1200) -> str:
    """One line of text with anything that looks like a key, a token or a signed link taken out."""
    if not isinstance(value, str):
        return ""
    text = " ".join(_head(value).split())
    text = _hide(text)
    text = text.replace(str(Path.home()) + "/", "~/")
    return text[:cap].rstrip() + ("…" if len(text) > cap else "")


def clean(value: object, cap: int) -> str:
    """Redact like reader.safe, but keep line breaks when nothing was redacted."""
    flat = safe(value, cap)
    if not isinstance(value, str) or "[redacted]" in flat:
        return flat
    lines = [safe(line, cap) for line in _head(value).splitlines() if line.strip()]
    text = "\n".join(line for line in lines if line)
    if "[redacted]" in text:
        return flat
    return text[:cap].rstrip() + ("…" if len(text) > cap else "")


def secret(value: str) -> bool:
    """True when the page would hide part of this text. A request must read the same sent as shown, so such text is not sent."""
    text = " ".join(_head(value).split())
    return _hide(text) != text


def coded(name: str) -> bool:
    """True when a record key or a seat name is shaped like a key or a token. A word like password in a name is not a secret."""
    return bool(_TOKEN.search(name))


def compact(text: str, n: int = 115) -> str:
    text = re.sub(r"\s*\((?:handback|proposal|finding|change|contract)/[^)]*\)", "", text)
    text = re.sub(r"\b(?:handback|proposal|finding|contract)/[\w./-]+", "", text)
    text = re.sub(r"\s+", " ", text).strip(" ,")
    if len(text) > n:
        return text[:n].rsplit(" ", 1)[0].rstrip(".,:") + "…"
    return text


def headline(text: str) -> str:
    """The first sentence of a record, without the routine lead-in."""
    text = re.sub(r"^Answer to [^.]+\. ", "", text)
    text = re.sub(r"^(?:Closed|Done|Update|Verified|Resolved)\s*(?:on )?(?:\d+ \w+)?[.: ]+", "", text, flags=re.I)
    text = re.sub(r"^Resumed [^.]{1,220}\. ", "", text)
    first = re.split(r"(?<=[.!?])\s+(?=[A-Z])", text)[0]
    return compact(first if len(first) > 32 else text)


def channel(key: str, text: str, names: list[str]) -> str:
    """The project a record names. A keyword match is a hint, never proof that the work belongs there."""
    label = key + " " + text[:330]
    for name in names:
        if re.search(r"(?<![\w-])" + re.escape(name) + r"(?![\w-])", label, re.I):
            return name
    return ""


def connect(notes: dict[str, dict[str, Any]], records: dict[str, dict[str, Any]]) -> None:
    """Link records by exact mentions, shared task ids, citations and declared dependencies only."""
    keys = {r["address"]: key for key, r in records.items() if key in notes}
    edges: dict[str, dict[str, str]] = defaultdict(dict)
    groups: dict[tuple[str, str], list[str]] = defaultdict(list)
    for key, it in notes.items():
        r = records[key]
        if r["task"]:
            groups["task", r["task"]].append(key)
        for a in r["about"]:
            if isinstance(a, str) and a and a != ".":
                groups["about", a].append(key)
                if a in notes:
                    edges[key][a] = "Dependency"
        for a in r["cites"]:
            if isinstance(a, str) and a in keys:
                edges[key][keys[a]] = "Cited"
        for ref in re.findall(r"(?:status|finding|handback|handoff|run|change)/[\w./-]+", it["body"]):
            ref = ref.rstrip(".")
            if ref in notes:
                edges[key].setdefault(ref, "Mentioned")
    for (kind, _), members in groups.items():
        for k in members:
            for a in members[:6]:
                edges[k].setdefault(a, "Same task" if kind == "task" else "Same dependency")
    for k, rels in list(edges.items()):
        for a, link in list(rels.items()):
            if k != a:
                edges[a].setdefault(k, "References this" if link in ("Cited", "Mentioned", "Dependency") else link)
    for k, it in notes.items():
        it["links"] = [dict(seq=notes[a]["seq"], reason=reason) for a, reason in edges[k].items() if a != k][:8]


def noted(body: str) -> str:
    """What a fired watch saw. The relay keeps it as JSON, with the words under `note`."""
    try:
        got = json.loads(body)
    except (ValueError, RecursionError):
        return body
    return str(got.get("note") or "") if isinstance(got, dict) else body


class World:
    """One fleet log, folded as it grows. `me` is the person's seat name. `names` are display names, when a caller has them.
    `called` is what agents call the person in prose, when that is not their seat name."""

    def __init__(self, path: str | Path, fleet: str = "tz", me: str = "human", names: dict[str, str] | None = None, called: str = "") -> None:
        self.path, self.fleet, self.me, self.names = Path(path), fleet, me, dict(names or {})
        self.people = {me.lower(), "human"}
        self.known_as(called)
        self.reset()

    def known_as(self, called: str) -> None:
        """Read for the person under this name too."""
        me = self.me
        self.called = called.lower() or me.lower()
        who = "(?:" + "|".join(sorted(re.escape(p) for p in {*self.people, self.called})) + ")"
        self.direct = re.compile(
            rf"\b(?:waiting (?:on|for)|waits (?:on|for)|blocked on|awaiting|needs?|asks?|over to) (?:a decision from )?{who}\b"
            rf"|\b{who}(?:'s|’s) (?:approval|go|decision) (?:needed|required|pending)\b|\b(?:open|action|left) for {who}\b|\b{who} (?:must|needs to|please)\b", re.I)
        self.opens = re.compile(rf"^(?:waiting (?:on|for) {who}|needs {who}|blocked on {who}|{who} please|for {who}:|approval needed from {who})", re.I)
        # Dana, McAllen or @dana, and a seat name that is not a first name as it is written. "Next: mark it ready" is no name, and "human" is too plain a word.
        by = "(?:" + "|".join(["(?![a-z])(?i:" + re.escape(self.called) + ")", "@(?i:" + "|".join(re.escape(p) for p in (me, self.called)) + ")", *([re.escape(me)] if me.lower() != self.called else [])]) + ")"
        self.owed = plain.owed(by)
        mark = r"(?i:next(?: actor| step)?|who acts(?: next)?)"
        # A handback says who acts next, in one marked place: "Next: Dana merges #7", "Who acts: Dana, ...", "Dana acts next: ...".
        # "on Dana's word" is history, "Next: review, then Dana merges" is somebody else's turn, "Dana can try it" is an offer.
        # "Open for Dana: ..." and "Waiting on Dana: ..." count only with the colon that says what for. The mark may sit in a list or in bold.
        self.turn = re.compile(rf"(?:^[ \t]*(?:[-*•>] +)?|(?<=[.;!?\n] ))(?:\*\*)?(?:{mark}(?::(?:\*\*)? *|\*\*: *| is ){by}(?:(?:'s|’s)(?= *:)|\b(?!'|’| (?:can|may|could|might|does not|doesn[’']t|need not|is done)\b))|{by} acts next\b"
                               rf"|(?i:(?:waiting|waits) on|(?:open|left) for|needs) {by}(?::(?:\*\*)?|\*\*:)(?![ *(]*(?i:none|nothing|n/a|no open)\b))"
                               r"[^\n;]*?(?=\.\s|[;\n]|\.?$)", re.M)
        self.settled = re.compile(rf"(?:already approved|no longer waiting|{who} approved|approval received|approved by {who})", re.I)

    def reset(self) -> None:
        self.signature: tuple[int, int, int, int] | None = None
        self.cached: dict[str, Any] | None = None
        self.used = 0
        self.state = State(self.fleet)
        self.history: list[dict[str, Any]] = []
        self.writes: dict[str, int] = {}
        self.revisions: list[dict[str, Any]] = []

    def read(self) -> None:
        stat = self.path.stat()
        sign = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
        if sign == self.signature:
            return
        if self.signature and (sign[:2] != self.signature[:2] or sign[2] <= self.used):
            self.reset()
        with self.path.open("rb") as f:
            f.seek(self.used)
            raw = f.read(max(0, stat.st_size - self.used))
        batch, torn, consumed, _ = scan_bytes(raw, seq=self.state.seq, final=False)
        if torn or not batch or consumed != len(raw) or any(ev["fleet"] != self.fleet for ev in batch):
            raise ValueError("Log changed during read or contains invalid records")
        try:
            for ev in batch:
                self.state.fold(ev)
                body, kind, who = ev["body"], ev["kind"], ev["agent"]
                if body.get("board") is not None or not who or who in SYSTEM_NAMES:
                    continue
                if kind in _WORK_KINDS:
                    self.writes[who] = int(_ts(ev["t"], 0))
                    # Only what is needed to infer activity is kept.
                    b = {k: body[k] for k in ("key", "op", "to", "agent", "status") if k in body}
                    if kind == "claim":
                        if body.get("body") is not None:
                            b["body"] = True
                        if str(body.get("key", "")).startswith(("steer/", "handoff/", "propose/")):
                            self.revisions.append(ev)
                    self.history.append(dict(ev, body=b))
            if self.state.bad or not self.state.opened:  # a closed one is fine: an idle daemon closes the fleet and leaves, and the next tz call opens it
                raise ValueError("Invalid fleet")
        except Exception:
            self.reset()
            raise
        self.used += consumed
        self.signature = sign

    def snapshot(self) -> dict[str, Any]:
        previous = self.signature
        self.read()
        old = self.cached
        if old and 0 <= time.time() - old["time"] < 12 and previous == self.signature:
            return old
        self.cached = self.view()
        return self.cached

    def label(self, seat: str) -> str:
        return self.names.get(seat) or safe(seat, 40)

    def topics(self) -> list[str]:
        """Project names a record may be filed under. A subclass that knows the projects says so."""
        return []

    def info(self, key: str, who: str, seq: int, stamp: object, body: str, kind: str, topics: list[str]) -> dict[str, Any]:
        txt = safe(body)
        return dict(key=key, seat=who, name=self.label(who), seq=seq, at=int(_ts(stamp, 0)), channel=channel(key, txt, topics), body=txt, title=headline(txt), kind=kind)

    def view(self, now: float | None = None) -> dict[str, Any]:
        self.read()
        now = int(time.time() if now is None else now)
        s, people, topics = self.state, self.people, self.topics()
        active = [r for r in s.claims.claims.values() if r["active"] and r["board"] is None and isinstance(r["key"], str) and KEY.fullmatch(r["key"]) and not coded(r["key"])]
        active.sort(key=lambda r: -r["seq"])
        h = handoff_state(self.revisions)
        actions: list[dict[str, Any]] = []
        feed: list[dict[str, Any]] = []
        status: dict[str, dict[str, Any]] = {}
        by_actor: dict[str, dict[str, Any]] = {}
        ask_rows: list[tuple[str, str, str, int]] = []
        notes: dict[str, dict[str, Any]] = {}
        asks: dict[str, tuple[dict[str, Any], str]] = {}
        merged = {noted(str(r["body"])) for r in active if r["key"].startswith("watch-fired/")}  # what tz itself saw land
        # And what the push log saw on GitHub: a record with no key that says which pull request became a branch's tip there
        merged |= {f"{b['repo']}#{b['number']} is merged".lower() for r in s.claims.claims.values() if r["active"] and r["board"] is None and r["key"] is None and r["kind"] == "evidence" and isinstance(b := r["body"], dict)
                   and b.get("observation") == "out" and b.get("what") == "merge" and isinstance(b.get("repo"), str) and isinstance(b.get("number"), int) and not isinstance(b["number"], bool)}
        for r in active:
            key, who = r["key"], r["agent"]
            prefix = key.split("/")[0]
            if prefix not in (*KINDS, "ask", "status", "needs", "request", "done"):
                continue
            if prefix not in ("ask", "handoff", "needs", "request") and now - _ts(r["t"], 0) > 7 * DAY:
                continue
            if prefix == "done":
                try:
                    txt = json.loads(r["body"]).get("summary")
                except (TypeError, ValueError, AttributeError, RecursionError):
                    continue
            elif prefix == "handoff":
                txt = h["handoffs"].get(key, {}).get("next")
            elif prefix == "steer":
                txt = (h["direction"] or {}).get("text")
            else:
                txt = r["body"]
            if not isinstance(txt, str) or not txt.strip():
                continue
            it = self.info(key, who, r["seq"], r["t"], txt, KINDS.get(prefix, "Update"), topics)
            if not it["title"]:
                continue
            notes[key] = it
            owner = key.partition("/")[2].split("/")[0].lower()
            if prefix == "ask":
                _, target = _ask_parts(key, who)
                ask_rows.append((who, target, "", it["at"]))
                if (target.lower() in people or owner in people) and not DONE.match(it["body"]):
                    actions.append(it)
                continue
            if prefix in ("needs", "request") and owner in people:
                if not DONE.match(it["body"]):
                    actions.append(it)
                continue
            if prefix == "handback" and (turn := self.turn.search(txt)):  # the whole text: the line is often the last one
                after = re.sub(r"(?mi)^[ \t]*(?:title|kind|recommend|undo|waits):.*", "", re.split(r"\n\s*\n", txt[turn.end():])[0])
                asks[key] = (r, safe(turn[0].replace("**", "").lstrip(" \t-*•>"), 400), bool(re.search(r"\w", after)))
            if key == "status/" + who:
                status[who] = it
            if now - it["at"] > 7 * DAY:
                continue
            direct = (prefix == "status" and key == "status/" + who and self.direct.search(it["body"])) or (prefix in ("finding", "handback", "run") and self.opens.match(it["body"]))
            if direct and now - it["at"] <= DAY and not DONE.match(it["body"]) and not s.seats.agents.get(who, {}).get("closed") and not self.settled.search(it["body"]):
                actions.append(it)
            if prefix in KINDS or prefix == "done" and len(it["body"]) > 24:
                by_actor.setdefault(who, it)
                if prefix == "done" or key.startswith(("finding/drift-", "finding/stuck-")):
                    continue
                feed.append(it)
        for k, a in h["handoffs"].items():
            if a.get("ask") and k not in h["answered"] and (a.get("decider") or "human").lower() in people:
                actions.append(self.info(k, a["by"], a["seq"], a["t"], a["ask"], "Decision", topics))
        for tid in s.tasks.open_ids:
            task = s.tasks.tasks[tid]
            if task.get("board") is not None:
                continue
            holder = task.get("holder") or task.get("agent") or "pool"
            if holder.lower() in people:
                actions.append(self.info("task/" + tid, holder, task.get("seq", 0), task.get("t", ""), task["objective"], "Task", topics))
        said = [r for r in active if r["key"].startswith(tuple(f"proposal/{p}-" for p in (*self.people, self.called)))]
        over = lambda r: any(r["address"] in p["cites"] and p["seq"] > r["seq"] for p in said)
        done = {r["key"] for r in active if r["key"].startswith(("ask/", "needs/", "request/", "handoff/")) and over(r)}  # the person's recorded answer cites the question
        actions = [a for a in actions if a["key"] not in done]
        settled = [r for r in active if r["key"].startswith("handled/")]  # shown as handled, so a row that one of these settles never just vanishes
        settles = lambda r: any(r["address"] in p["cites"] and p["seq"] > r["seq"] for p in settled)

        def landed(r: dict[str, Any], turn: str) -> bool:
            whole = {pr for pr in re.findall(r"[\w.-]+/[\w.-]+#\d+\b", r["body"])}
            prs = re.findall(r"(?:[\w.-]+/)*[\w.-]*#\d+\b", turn)  # another repo has a #12 too: a watch counts only for owner/repo#12, which the handback may say once and then shorten
            long = {pr: named[0] for pr in prs if len(named := [w for w in whole if w.endswith(pr)]) == 1}
            # Only what tz itself saw land counts. A report's own "#12 merged as a1b2c3d" does not: it may be a local merge, another repository's number or a plan, and no list of words tells them apart
            return bool(prs) and all(pr in long and {f"{long[pr]} is merged", f"{long[pr]} is merged".lower()} & merged for pr in prs)

        for key, (r, turn, more) in asks.items():  # the person's turn, unless the log shows it is over
            if not landed(r, turn) and not settles(r) and not over(r):
                actions = [a for a in actions if a["key"] != key] + [dict(notes[key], turn=turn, more=more)]
        had, seats = {a["key"] for a in actions}, plain.names([a for a in {*s.seats.agents, "coordinator"} if a.lower() not in people | {self.called}])
        for r in active:  # what says in other words that it waits on the person, or on a yes without saying whose. Without a row the page would look as if nothing did
            key, body = r["key"], r["body"]
            if not key.startswith(WAITING) or key in had or r in said or key.startswith(("proposal/auto-", "finding/drift-", "finding/stuck-")) or r["agent"].lower() in people or not isinstance(body, str) or now - _ts(r["t"], 0) > 7 * DAY:
                continue
            words, named = plain.waits(body, self.owed, seats)
            if words and not DONE.match(body.strip()) and not landed(r, words) and not settles(r) and not over(r):
                actions.append(self.info(key, r["agent"], r["seq"], r["t"], body, KINDS.get(key.split("/")[0], "Plan"), topics) | dict(maybe=safe(words, 400), named=named))
        connect(notes, {r["key"]: r for r in active})
        actions.sort(key=lambda a: -a["seq"])
        for it in actions:
            refs = re.findall(r"(?:finding|handback|run)/[\w.-]+", it["body"])
            it["references"] = [dict(key=k, body=notes[k]["body"]) for k in refs[:3] if k in notes and k != it["key"]]
        linked = {k["key"] for a in actions if not a.get("maybe") for k in a["references"]}  # a guess hides nothing
        actions = [a for a in actions if a["key"] not in linked or a.get("turn") or a["kind"] in ("Task", "Decision")]
        seen: set[tuple[str, str]] = set()
        events = []
        for it in feed:  # a handback and a change note often report the very same merge
            if any(it["key"] == a["key"] and not a.get("maybe") for a in actions):  # that one is a guess, so the report stays in the feed too
                continue
            m = re.search(r"\bPR #?(\d+) (?:is on main|merged)", it["body"], re.I)
            token = (it["seat"], m[1] if m else it["title"])
            if token in seen:
                continue
            seen.add(token)
            events.append(it)
        live: dict[str, list[str]] = defaultdict(list)
        for g in s.resources.active(now_ms=int(now * 1000)):
            if g.get("board") is None:
                live[g["holder"]].append(g["scope"])
        closed = {k: v.get("closed") for k, v in s.seats.agents.items() if v.get("closed")}
        known = set(self.writes) | set(live) | set(status)
        states = seat_states(self.history, now, seats=known, live=live, closed=closed, unread={}, asks=ask_rows, handoffs=h["handoffs"], answered=h["answered"])
        agents = []
        for name in known:
            last = self.writes.get(name, 0)
            if not KEY.fullmatch(name) or coded(name) or not last:
                continue
            if now - last > DAY and not live.get(name):
                continue
            row, last_record, state = status.get(name), by_actor.get(name), states[name].state
            if name in closed:
                state = "closed"
            elif row and row in actions:
                state = "waiting"
            elif row and re.match(r"^(?:idle|finished|complete|done)\b", row["body"], re.I) and not live.get(name):
                state = "finished"
            if not row or (state in ("closed", "finished", "quiet") and last_record and last_record["seq"] > row["seq"]):
                row = last_record
            agents.append({"seat": name, "name": self.label(name), "at": last, "state": state, "holds": len(live.get(name, [])), "report": row})
        agents.sort(key=lambda a: (a["state"] != "running", a["state"] != "waiting", -a["at"]))
        return {"seq": s.seq, "time": now, "agents": agents, "needs": actions, "changes": events}

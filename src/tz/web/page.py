"""tz fleet: projects, threads and handoffs for one fleet, as a local web page.

The page reads the fleet log. It sends only on a reviewed click, with the same path as
`tz send --ask --wake --key`. A request shows as Queued until the log proves more:
Read needs the seat's own fetch, Replied needs a message that names the request.
The demo builds a made-up fleet in a temp folder. Its sends never reach a real fleet.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import socketserver
import subprocess
import sys
import tempfile
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from typing import Any, Callable

from tz.cli.asks import AUTO, DIAL, auto_body, with_fields
from tz.core.log import encode_line, stamp
from tz.core.types import SYSTEM_NAMES, valid_name
from tz.ui.top import _ts

from . import door, hosts, needs, reader, tools
from .reader import DAY, clean, safe

HOST, DEMO_PORT = "127.0.0.1", 8831
PORTS = range(20000, 60000)  # where a page with no fixed port picks one
STATIC = Path(__file__).resolve().parent / "static"
PROJECT = r"[A-Za-z][A-Za-z0-9_-]{0,23}"
KEY = re.compile(rf"brief:({PROJECT}):([0-9a-f]{{16}}):([0-9a-f]{{16}})")
TITLE = re.compile(r"[\w .,?!()&+'-]{1,68}")
HEX = re.compile(r"[a-f0-9]{16}")
MID = re.compile(r"m\d{1,9}")
TASK = re.compile(r"t\d{1,9}")
# A seat lets the page send in its name by writing this key itself. Nobody else can write it for the seat.
VOICE = re.compile(r"page/coordinator/([A-Za-z0-9][A-Za-z0-9_.-]{0,62})")
NO = re.compile(r"(?:no|off|stop|closed|withdrawn)\b", re.I)
SUMMARY = re.compile(r"summary/([a-z0-9][a-z0-9_-]{0,40})(?:/([A-Za-z0-9][A-Za-z0-9_.-]{0,62}))?")
STALE = 2 * 3600
TRIES = 3  # tz stops offering after this many failed tries

Send = Callable[[str, str, str, str], tuple[str, bool]]


class Refused(ValueError):
    """Nothing was sent or saved. The code tells the page why."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def suffix(sender: str) -> str:
    return f"\nReply with evidence or a blocker using tz send {sender} --re <this message address>."


def named(project: object) -> bool:
    """A project name the page can show. One it would hide inside a request could never show a thread."""
    return type(project) is str and bool(re.fullmatch(PROJECT, project)) and not reader.secret(f"[Fleet/{project}/x] x")


def named_seat(name: str) -> bool:
    """A name that can be a person's. "human" is every person already, and tz's own names are nobody's."""
    return valid_name(name) and name.lower() not in {"human", *SYSTEM_NAMES}


def forked(fleet: str, body: str) -> str:
    """The message a forked request says it came from, or nothing."""
    m = re.match(rf"Forked from tz://{re.escape(fleet)}/msg/(m\d+)", body)
    return m[1] if m else ""


def wake_of(events: list[dict[str, Any]], seq: int, answered: int) -> dict[str, Any] | None:
    """What the wake driver's records say about one request. None of it proves the agent resumed."""
    mine = [e for e in events if e["through"] >= seq and e["seq"] > seq]
    if answered:
        # The turn the answer came from: the last offer before it, and how that offer ended.
        offer = next((e for e in reversed(mine) if e["kind"] == "offer" and e["seq"] < answered), None)
        if not offer:
            return None
        after = [e for e in mine if e["seq"] > offer["seq"] and e["kind"] != "offer"]
        end = next((e for e in after if e["kind"] != "lost"), None)
        if end and end["seq"] < answered:
            return None
        if not end and after:
            return dict(kind="lost", at=after[0]["at"])
        kind = "finished" if end and end["kind"] == "landed" else "released" if end else "working"
        return dict(kind=kind, at=(end or offer)["at"])
    # Once a command ran with this request in the inbox, later offers are for other mail.
    landed = next((i for i, e in enumerate(mine) if e["kind"] == "landed"), None)
    if landed is not None:
        del mine[landed + 1:]
    if not mine:
        return None
    last = mine[-1]
    if last["kind"] == "landed":
        return dict(kind="landed", at=last["at"])
    if last["kind"] == "lost":
        # The driver stopped calling while its command ran. The offer is still open, so this is not an end.
        return dict(kind="lost", at=last["at"])
    if last["kind"] == "offer":
        return dict(kind="offered", at=last["at"])
    tries = 0
    for e in reversed(mine):
        if e["kind"] == "landed":
            break
        tries += e["kind"] == "release" and e["through"] == last["through"]
    return dict(kind="failed" if tries >= TRIES else "released", at=last["at"], tries=tries)


def rows(state: Any, voices: dict[str, str], me: str, verified: dict[str, Any], wakes: dict[str, list[dict[str, Any]]], now: int) -> list[dict[str, Any]]:
    """Threads are keyed requests from the person or a coordinator, plus explicit --re replies to them.

    `voices` is every seat that ever offered to coordinate, so the threads a past coordinator sent stay readable."""
    groups: dict[str, dict[str, Any]] = {}
    sent: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    fleet = state.fleet_name
    for m in state.messages.messages.values():
        if m["target_kind"] != "agent":
            continue
        k = KEY.fullmatch(m["key"] or "")
        if k and (m["from"] in voices or m["from"] == me):
            project, tid, _ = k.groups()
            body = clean(m["body"], 1600)
            head = f"[Fleet/{project}/"
            if not body.startswith(head) or "] " not in body:
                continue
            title, body = body[len(head):].split("] ", 1)
            if not TITLE.fullmatch(title):
                continue
            who, frm = m["target"], m["from"]
            t = groups.setdefault(tid, dict(id=tid, title=title, project=project, seat=who, sender=frm, source="", items=[]))
            if (t["seat"], t["sender"], t["project"], t["title"]) != (who, frm, project, title):
                continue
            tail = suffix(frm)
            for end in (tail.strip(), " ".join(tail.split())):
                body = body.removesuffix(end).strip()
            item = dict(kind="request", mid=m["id"], seq=m["seq"], at=int(_ts(m["t"], 0)), by=frm, body=body,
                        cancelled=bool(m["cancelled"]), matched=bool(m["answered_by"]), reply="", bounce="", answered=0)
            if not t["items"]:
                t["source"] = forked(fleet, body)
            sent[m["address"]] = (t, item)
        elif m["re"] in sent:
            t, req = sent[m["re"]]
            if m["target"] != t["sender"]:
                continue
            item = dict(mid=m["id"], seq=m["seq"], at=int(_ts(m["t"], 0)), re=req["mid"])
            if m["from"] == t["seat"]:
                item.update(kind="reply", by=t["seat"], body=clean(m["body"], 12000))
                req["reply"] = m["id"]  # the latest answer is the one to verify
                req["answered"] = m["seq"]
                if m["id"] in verified:
                    item["verified"] = verified[m["id"]]
            elif m["from"] in SYSTEM_NAMES:
                # The program answered for a seat that could not. Not a worker reply.
                item.update(kind="system", by="tz", body=clean(m["body"], 600))
                req["bounce"] = m["id"]
            else:
                continue
        else:
            continue
        t["items"].append(item)
        t["seq"] = m["seq"]
    for t in groups.values():
        rec = state.seats.agents.get(t["seat"]) or {}
        closed = rec.get("closed") or ""
        events = wakes.get(t["seat"], [])
        last: dict[str, Any] = {}
        for it in t["items"]:
            if it["kind"] != "request":
                continue
            seen = it["seq"] <= rec.get("inbox_mark", 0) or f"tz://{fleet}/msg/{it['mid']}" in rec.get("inbox_ahead", {})
            if it["cancelled"]:
                st = "cancelled"
            elif it["reply"]:
                st = "verified" if it["reply"] in verified else "replied"
            elif it["bounce"]:
                st = "undelivered"
            elif it["matched"]:
                st = "unmatched"
            elif seen:
                st = "read"
            else:
                st = "undelivered" if closed else "queued"
            it["state"] = st
            it["read"] = bool(seen)  # a closed seat's unread mail waits for it; read mail does not come back
            if st in ("queued", "read", "replied", "verified") and (wake := wake_of(events, it["seq"], it["answered"])):
                it["wake"] = wake
            del it["cancelled"], it["matched"], it["bounce"], it["answered"]
            last = it
        t.update(state=last["state"], latest=last["mid"], wake=last.get("wake", {}).get("kind", ""), closed=safe(closed, 140) if closed else "",
                 line=False,
                 stale=last["state"] in ("queued", "read") and now - last["at"] > STALE)
    return sorted(groups.values(), key=lambda t: -t["seq"])


def current_rev(state: Any, ref: str) -> int | None:
    """An input's revision now: a key's last write or a task's result. Matches core's TaskStore.rev for the owner."""
    if ref.startswith("tz://"):
        t = state.tasks.tasks.get(ref.rsplit("/", 1)[-1]) if f"tz://{state.fleet_name}/task/" in ref else None
        return (t.get("end_seq") or t["updated_seq"]) if t else None
    c = state.claims.claims.get(state.claims.by_board_key.get((None, ref)) or "")
    return c["seq"] if c else None


def requests(state: Any, me: str, label: Callable[[str], str], history: dict[str, list[dict[str, Any]]], reviewed: dict[str, int], now: int) -> list[dict[str, Any]]:
    """One row per task. The task gives the goal, worker and result. Linked messages give questions and replies.
    The row is a view over those records, with no status of its own to keep in sync."""
    links: dict[str, list[dict[str, Any]]] = {}
    for m in state.messages.messages.values():
        if m.get("thread") and not m["cancelled"]:
            links.setdefault(m["thread"], []).append(m)
    out = []
    for tid, t in state.tasks.tasks.items():
        msgs, events = links.get(tid, []), history.get(tid, [])
        at = max([e["at"] for e in events] + [int(_ts(m["t"], 0)) for m in msgs] + [0])
        done = t["status"] in ("completed", "failed", "cancelled")
        if done and now - at > 7 * DAY:
            continue
        asks = [m for m in msgs if m["to"] == me and m["ask"] and not m["answered_by"]]
        pinned = (t.get("inputs") if done else t.get("pins")) or {}  # a result's checked inputs, or what the running attempt must still match
        drift = [dict(input=k, checked=v, now=current_rev(state, k)) for k, v in pinned.items() if current_rev(state, k) != v]
        rev, holder = t.get("end_seq"), t["holder"]
        note = clean(t["note"], 200) if t["note"] is not None else ""
        if asks:
            section, action, line = "needs", "Answer", f"{label(asks[-1]['from'])} asks: {clean(asks[-1]['body'], 200)}"
        elif t["status"] == "completed" and (reviewed.get(tid) != rev or drift):
            section, action = "review", ("Compare" if drift else "Review")
            line = (f"Inputs changed since the check: {', '.join(d['input'] for d in drift)}" if drift else clean(t["result"], 200))
        elif t["status"] in ("running", "waiting", "blocked"):
            last_note = next((e["seq"] for e in reversed(events) if e["kind"] == "note"), 0)
            newest = max(msgs, key=lambda m: m["seq"], default=None)
            line = f"{label(newest['from'])}: {clean(newest['body'], 200)}" if newest and newest["seq"] > last_note else note or clean(t["objective"], 200)
            line = f"Pinned input moved: {', '.join(d['input'] for d in drift)}. The finish will be refused until it is checked again" if drift else line
            section, action = "progress", "Open"
        elif t["status"] == "ready":
            section, action, line = "available", "Open", f"For {label(t['agent'])}" if t["agent"] else "Anyone can take it"
        else:
            section, action, line = "history", "Open", clean(t["result"] if t["status"] == "completed" else t["note"] or t.get("why") or "", 200)
        items = [dict(e) for e in events] + [dict(kind="ask" if m["ask"] else "msg", mid=m["id"], by=m["from"], to=m["to"], seq=m["seq"], at=int(_ts(m["t"], 0)),
                                                  body=clean(m["body"], 4000), open=m in asks, re=(m["re"] or "").rsplit("/", 1)[-1]) for m in msgs]
        items.sort(key=lambda i: i["seq"])
        out.append(dict(id=tid, address=t["address"], goal=clean(t["objective"], 140), objective=clean(t["objective"], 4000), status=t["status"],
                        holder=holder or "", to=t["agent"] or "", attempt=t.get("attempt") or 0, protected=bool(t.get("protected") or t.get("pins")),
                        section=section, action=action, line=line, at=at, seq=max([t["updated_seq"], *(m["seq"] for m in msgs)]), rev=rev or 0,
                        result=clean(t["result"], 4000) if t["result"] is not None else "", inputs=dict(pinned), drift=drift,
                        reviewed=reviewed.get(tid) == rev and rev is not None, items=items))
    order = {"needs": 0, "review": 1, "progress": 2, "available": 3, "history": 4}
    return sorted(out, key=lambda r: (order[r["section"]], -r["seq"]))


def task_act(data: object, world: "World", run: Callable[[list[str], str], str]) -> dict[str, Any]:
    """Two writes from a request thread: offer new work, or answer a question asked of you in it.
    Each runs the same tz verb a shell would, as the person's seat."""
    if not isinstance(data, dict) or type(data.get("op")) is not str or type(data.get("body")) is not str:
        raise Refused("invalid")
    body = data["body"]
    if not 1 <= len(body) <= 950 or not body.strip() or any(ord(c) < 32 and c != "\n" for c in body):
        raise Refused("invalid")
    if reader.secret(body):
        raise Refused("secret")
    try:
        world.read()
    except ValueError:
        raise RuntimeError("Fleet unreadable") from None
    s = world.state
    if data["op"] == "offer" and set(data) == {"op", "body", "to"} and type(data["to"]) is str:
        if data["to"] and data["to"] not in world.askable():
            raise Refused("invalid")
        return dict(address=run(["offer", "-", *(["--to", data["to"]] if data["to"] else [])], body))
    if (data["op"] == "answer" and set(data) == {"op", "body", "task", "mid"} and type(data["task"]) is str and TASK.fullmatch(data["task"])
            and type(data["mid"]) is str and MID.fullmatch(data["mid"])):
        m = s.messages.messages.get(data["mid"])
        if not m or m.get("thread") != data["task"] or m["to"] != world.me or not m["ask"]:
            raise Refused("invalid")
        if m["answered_by"] or m["cancelled"]:
            raise Refused("stale")
        return dict(address=run(["send", m["from"], "-", "--re", m["address"], "--task", f"tz://{world.fleet}/task/{data['task']}"], body))
    raise Refused("invalid")


def child_env(environ: Any, fleet: str, sender: str) -> dict[str, str]:
    """What the sending child may see: where tz lives and the telemetry choice. No key, token or other tool's setting."""
    keep = ("HOME", "PATH", "LANG", "TMPDIR", "PYTHONPATH", "TZ_HOME", "TZ_FLEET_HOME", "XDG_STATE_HOME", "TZ_TELEMETRY", "DO_NOT_TRACK")
    return {**{k: environ[k] for k in keep if k in environ}, "TZ_FLEET": fleet, "TZ_AGENT": sender}


def wire(fleet: str, home: str | None) -> Send:
    """Send with the tz that runs this page, as the named seat. The page never holds a seat of its own."""
    def send(sender: str, target: str, body: str, key: str) -> tuple[str, bool]:
        env = child_env(os.environ, fleet, sender)
        cmd = [sys.executable, "-P", "-m", "tz", "send", target, "-", "--ask", "--wake", "--key", key, "--jsonl", "--fleet", fleet, *(["--home", home] if home else [])]
        r = subprocess.run(cmd, env=env, text=True, input=body, capture_output=True, timeout=15)
        if r.returncode:
            if "wake limit" in r.stdout + r.stderr:
                raise Refused("limit")
            raise RuntimeError("Unconfirmed")
        ids = re.findall(rf'"ok"\s*:\s*"tz://{re.escape(fleet)}/msg/(m\d+)"', r.stdout)
        if len(ids) != 1:
            raise RuntimeError("Unconfirmed")
        return ids[0], "queued_no_driver" in r.stdout + r.stderr
    return send


def wire_tasks(fleet: str, home: str | None, me: str) -> Callable[[list[str], str], str]:
    """Run one tz verb as the person's seat and return the address it wrote."""
    def run(argv: list[str], body: str) -> str:
        cmd = [sys.executable, "-P", "-m", "tz", *argv, "--jsonl", "--fleet", fleet, *(["--home", home] if home else [])]
        r = subprocess.run(cmd, env=child_env(os.environ, fleet, me), text=True, input=body, capture_output=True, timeout=15)
        ids = re.findall(rf'"ok"\s*:\s*"(tz://{re.escape(fleet)}/(?:msg|task)/[mt]\d+)"', r.stdout)
        if r.returncode or len(ids) != 1:
            raise RuntimeError("Unconfirmed")
        return ids[0]
    return run


SAY = "import json,sys\nfrom tz.cli.verbs import _rpc\nprint(json.dumps(_rpc(sys.argv[1], sys.argv[2] or None, json.load(sys.stdin))))"


def wire_say(fleet: str, home: str | None, me: str) -> Callable[[list[tuple[str, dict[str, Any]]]], list[dict[str, Any]]]:
    """Make daemon calls (send, cancel) as the person's seat, in a child process, so the page holds no seat itself.
    A send here is a notice: unlike a plain tz send, it answers none of the asks the recipient owes the person."""
    def say(calls: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
        r = subprocess.run([sys.executable, "-P", "-c", SAY, fleet, home or ""], env=child_env(os.environ, fleet, me), text=True,
                           input=json.dumps(calls), capture_output=True, timeout=15)
        out = json.loads(r.stdout) if not r.returncode and r.stdout.strip() else None
        if not isinstance(out, list) or len(out) != len(calls):
            raise RuntimeError("Unconfirmed")
        return out
    return say


def dispatch(data: object, world: "World", send: Send) -> dict[str, Any]:
    fields = ("sender", "seat", "title", "project", "body", "rid", "thread", "after")
    if not isinstance(data, dict) or set(data) != set(fields) or not all(type(v) is str for v in data.values()):
        raise Refused("invalid")
    sender, who, title, project, body, rid, tid, after = (data[k] for k in fields)
    if (who == sender or not TITLE.fullmatch(title) or not title.strip() or not re.fullmatch(PROJECT, project)
            or not HEX.fullmatch(rid) or not HEX.fullmatch(tid) or not 1 <= len(body) <= 950 or not body.strip()
            or any(ord(c) < 32 and c != "\n" for c in body)):
        raise Refused("invalid")
    # The page reads the project, title and body back out of this one text. If any part of it would be hidden, the thread
    # would be sent and never shown, so the whole text is checked, not the title and body apart.
    text = f"[Fleet/{project}/{title}] " + body + suffix(sender)
    if reader.secret(text):
        raise Refused("secret")
    try:
        world.read()
    except ValueError:
        raise RuntimeError("Fleet unreadable") from None
    s, voices = world.state, world.voices()
    own = sender == world.me
    if not own and sender not in voices:
        raise Refused("invalid")
    known = world.threads()
    record = s.seats.agents.get(who)
    lead = world.coordinator(project, known, world.local.load())[0]
    if own and lead != world.me:
        # When an agent coordinates the project, the person's own messages go to it and nowhere else.
        if who != lead:
            raise Refused("invalid")
    elif not record or who not in world.askable():
        raise Refused("invalid")
    key = f"brief:{project}:{tid}:{rid}"
    prior = s.messages.by_key.get((sender, key))
    if prior:
        original = s.messages.messages[prior]
        if original["target"] != who or original["body"] != text:
            raise Refused("conflict")
        return dict(mid=prior, duplicate=True)
    if not record or not own and sender != lead:
        raise Refused("invalid")  # a coordinator sends only in the projects it coordinates
    if record.get("closed"):
        raise Refused("closed")
    existing = next((x for x in known if x["id"] == tid), None)
    if existing:
        if (existing["seat"], existing["sender"], existing["project"], existing["title"]) != (who, sender, project, title):
            raise Refused("conflict")
        if str(existing["seq"]) != after:
            raise Refused("stale")
    elif rid != tid or after:
        raise Refused("invalid")
    if src := forked(world.fleet, body):
        # A fork may only point at a message this page already shows.
        if existing or not any(i["mid"] == src for t in known for i in t["items"]):
            raise Refused("invalid")
    mid, no_driver = send(sender, who, text, key)
    return dict(mid=mid, no_driver=bool(no_driver))


def summaries(state: Any, changes: list[dict[str, Any]], names: list[str], label: Callable[[str], str], owners: dict[str, str]) -> dict[str, dict[str, Any]]:
    """Summaries an agent wrote to summary/<project> or summary/fleet. A cited line gets its record's time and author.
    Only a key's author can replace it, so a seat may also write summary/<project>/<its own seat>.
    The project's coordinator wins, then the newest. Nothing here checks that a line is true."""
    latest: dict[str, dict[str, Any]] = {}
    picked: dict[str, tuple[tuple[bool, int], str, dict[str, Any], dict[str, Any]]] = {}
    for r in state.claims.claims.values():
        if r["active"] and r["board"] is None and isinstance(r["key"], str) and isinstance(r["body"], str):
            if r["key"] not in latest or latest[r["key"]]["seq"] < r["seq"]:
                latest[r["key"]] = r
    for key, r in latest.items():
        m = SUMMARY.fullmatch(key)
        if not m or (m[2] and m[2] != r["agent"]):
            continue
        try:
            d = json.loads(r["body"])
        except (ValueError, RecursionError):
            continue
        name = "" if m[1] == "fleet" else next((n for n in names if n.lower() == m[1]), None)
        if name is None or not isinstance(d, dict) or not isinstance(d.get("headline"), str) or not d["headline"].strip():
            continue
        rank = (r["agent"] == owners.get(name), r["seq"])
        if name not in picked or picked[name][0] < rank:
            picked[name] = (rank, key, r, d)

    def lines(d: dict[str, Any], field: str, cap: int) -> list[dict[str, Any]]:
        got = []
        for x in d[field] if isinstance(d.get(field), list) else []:
            if not isinstance(x, dict) or not isinstance(x.get("text"), str) or not x["text"].strip():
                continue
            cite = x["cite"] if isinstance(x.get("cite"), str) and reader.KEY.fullmatch(x["cite"]) else ""
            src = latest.get(cite)
            got.append(dict(text=safe(x["text"], 160), cite=cite if src else "", seq=src["seq"] if src else 0,
                            at=int(_ts(src["t"], 0)) if src else 0, by=label(src["agent"]) if src else "",
                            who=label(x["who"]) if isinstance(x.get("who"), str) and x["who"] else ""))
        return got[:cap]
    return {name: dict(key=key, seq=r["seq"], at=int(_ts(r["t"], 0)), seat=r["agent"], headline=safe(d["headline"], 200),
                       done=lines(d, "done", 6), next=lines(d, "next", 3),
                       newer=sum(1 for c in changes if c["seq"] > r["seq"] and (not name or c.get("channel") == name)))
            for name, (_, key, r, d) in picked.items()}


class Local:
    """What the person decided on this page. Kept in one local file, never on the fleet."""
    BLANK: dict[str, Any] = dict(verified={}, goals={}, coordinators={}, aside=[], caught=0, caught_at=0, reviewed={}, also="", theme="", home={}, me="")

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> dict[str, Any]:
        data = {k: (v.copy() if isinstance(v, (dict, list)) else v) for k, v in self.BLANK.items()}
        try:
            raw = json.loads(self.path.read_text())
            for k, v in self.BLANK.items():
                if type(raw.get(k)) is type(v):
                    data[k] = raw[k]
        except (OSError, ValueError, AttributeError):
            pass
        return data

    def save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, self.path)

    def apply(self, data: object, world: "World") -> dict[str, Any]:
        if not isinstance(data, dict) or type(data.get("op")) is not str:
            raise Refused("invalid")
        op, local, now = data["op"], self.load(), int(time.time())

        def text(k: str, cap: int) -> str | None:
            return data[k] if type(data.get(k)) is str and len(data[k]) <= cap and not reader.secret(data[k]) else None
        try:
            world.read()
        except ValueError:
            raise RuntimeError("Fleet unreadable") from None
        if op in ("verify", "unverify") and set(data) <= {"op", "mid", "note"} and type(data.get("mid")) is str and MID.fullmatch(data["mid"]):
            mid = data["mid"]
            if not any(i["mid"] == mid and i["kind"] == "reply" for t in world.threads() for i in t["items"]):
                raise Refused("invalid")
            if op == "unverify":
                local["verified"].pop(mid, None)
            else:
                note = text("note", 200) if "note" in data else ""
                if note is None:
                    raise Refused("invalid")
                local["verified"][mid] = dict(at=now, note=" ".join(note.split()))
        elif op == "goal" and set(data) == {"op", "project", "text"} and named(data["project"]):
            goal = text("text", 300)
            if goal is None:
                raise Refused("invalid")
            if goal.strip():
                local["goals"][data["project"]] = dict(text=" ".join(goal.split()), at=now)
            else:
                local["goals"].pop(data["project"], None)
        elif op == "coordinator" and set(data) == {"op", "project", "seat"} and named(data["project"]):
            if data["seat"] not in world.voices():
                raise Refused("invalid")
            local["coordinators"][data["project"]] = dict(seat=data["seat"], at=now)
        elif op == "aside" and set(data) == {"op", "id", "on"} and type(data["id"]) is str and re.fullmatch(r"[\w:-]{1,40}", data["id"]) and type(data["on"]) is bool:
            local["aside"] = [x for x in local["aside"] if x != data["id"]][-199:] + ([data["id"]] if data["on"] else [])
        elif op == "review" and set(data) == {"op", "task", "rev"} and type(data["task"]) is str and type(data["rev"]) is int:
            t = world.state.tasks.tasks.get(data["task"])
            if not t or t["status"] != "completed" or t.get("end_seq") != data["rev"]:
                raise Refused("stale")  # review names the exact result; a newer one needs its own look
            local["reviewed"][data["task"]] = data["rev"]
        elif op == "also" and set(data) == {"op", "name"} and type(data["name"]) is str and named_seat(data["name"]):
            local["also"] = data["name"].lower()  # the person's own word for who they are. Nothing here guesses it
        elif op == "theme" and set(data) == {"op", "name"} and data["name"] in ("dark", "light"):
            local["theme"] = data["name"]  # the browser forgets it: the page has a new address after each start
        elif op == "home" and set(data) == {"op", "mids", "id"} and type(data["id"]) is str and re.fullmatch(r"[\w-]{1,40}", data["id"]) and type(data["mids"]) is list \
                and 1 <= len(data["mids"]) <= 20 and all(type(m) is str and MID.fullmatch(m) for m in data["mids"]):  # sent from the home, under one id
            local["home"] = dict([*local["home"].items(), *((m, data["id"]) for m in data["mids"])][-300:])
        elif op == "caught" and set(data) == {"op", "seq"} and type(data["seq"]) is int and 0 <= data["seq"] <= world.state.seq:
            local.update(caught=data["seq"], caught_at=now if data["seq"] else 0)
        else:
            raise Refused("invalid")
        self.save(local)
        return dict(ok=True)


class World(reader.World):
    """The reader plus threads. `only` narrows who can be asked from the page. An empty set means every open seat."""

    def __init__(self, path: str | Path, local: Local, fleet: str = "tz", me: str = "human", names: dict[str, str] | None = None,
                 only: set[str] | None = None, mode: str = "live", hint: str = "", persons: tuple[str, ...] = ()) -> None:
        self.local, self.mode, self.only, self.hint, self.persons = local, mode, set(only or ()), hint, persons or (me,)
        self.ears: Callable[[], set[str] | None] = lambda: None  # who something on this computer waits for mail as
        self.driven: Callable[[], bool] = lambda: False  # is a driver on this computer running that starts the coordinator when it is asked
        self.drove = False  # what driven() said for the read that is kept
        self.hosts, self.hosted = hosts.Hosts(), 0  # what tz host says of its sessions, and the revision of it in the read that is kept
        self.role = "local"  # what the page's seat joins as with its first write. Not known for a fleet on another computer
        super().__init__(path, fleet, me, names, local.load()["also"])

    def reset(self) -> None:
        super().reset()
        self.wakes: dict[str, list[dict[str, Any]]] = {}
        self.task_log: dict[str, list[dict[str, Any]]] = {}
        self.pulse = needs.Pulse()
        fold = self.state.fold

        def tap(ev: dict[str, Any]) -> None:
            fold(ev)
            self.pulse.fold(ev)
            # Wake driver records. An offer is not a delivery and landed is not a resume.
            if ev["kind"] in ("worker.offer", "worker.landed", "worker.release", "worker.lost") and isinstance(ev.get("agent"), str) and isinstance(ev.get("body"), dict):
                through = ev["body"].get("through")
                if type(through) is int:
                    log = self.wakes.setdefault(ev["agent"], [])
                    log.append(dict(kind=ev["kind"][7:], through=through, at=int(_ts(ev["t"], 0)), seq=ev["seq"]))
                    del log[:-400]
            if ev["kind"].startswith("task.") and isinstance(ev.get("body"), dict):
                b = ev["body"]
                tid = b.get("id") if ev["kind"] == "task.add" else ev.get("task")
                text = {"task.add": b.get("objective"), "task.note": b.get("text"), "task.hand": f"to {b.get('to')}", "task.cancel": b.get("reason"),
                        "task.end": b.get("result") if b.get("status") == "completed" else b.get("note")}.get(ev["kind"], "")
                if isinstance(tid, str) and not b.get("footprint_only"):
                    log = self.task_log.setdefault(tid, [])
                    log.append(dict(kind=ev["kind"][5:], by=ev.get("agent") or "", seq=ev["seq"], at=int(_ts(ev["t"], 0)), body=clean(text, 1200) if text else "",
                                    status=b.get("status") or "", inputs=b.get("inputs") or {}))
                    del log[:-60]
        self.state.fold = tap  # type: ignore[method-assign]

    def label(self, seat: str) -> str:
        return "You" if seat == self.me else super().label(seat)

    def fleet_read(self, now: float | None = None) -> needs.Fleet:
        """The same read the page shows, with the rows a send is checked against."""
        self.view(now)
        return self.reading

    def set_aside(self, key: str) -> None:
        self.local.apply(dict(op="aside", id=key, on=True), self)

    def voices(self, past: bool = False) -> dict[str, str]:
        """Open seats that offered to coordinate, oldest offer first. An offer counts only under the seat's own name.

        `past` also names seats that took the offer back or closed, so the threads they sent stay readable."""
        latest: dict[str, dict[str, Any]] = {}
        for r in self.state.claims.claims.values():
            if r["active"] and r["board"] is None and isinstance(r["key"], str) and isinstance(r["body"], str):
                m = VOICE.fullmatch(r["key"])
                if m and m[1] == r["agent"] and m[1] != self.me and (r["key"] not in latest or latest[r["key"]]["seq"] < r["seq"]):
                    latest[r["key"]] = r
        gone = {n for n, rec in self.state.seats.agents.items() if rec.get("closed")}
        return {r["agent"]: self.label(r["agent"]) for r in sorted(latest.values(), key=lambda r: r["seq"])
                if past or not (r["agent"] in gone or NO.match(r["body"].strip()))}

    def askable(self) -> set[str]:
        """Every agent the fleet knows, open or closed, that the page may address."""
        return {n for n in self.state.seats.agents if isinstance(n, str) and n not in SYSTEM_NAMES and n != self.me and (not self.only or n in self.only)}

    def threads(self, now: float | None = None) -> list[dict[str, Any]]:
        self.read()
        local = self.local.load()
        return self.lines(rows(self.state, self.voices(True), self.me, local["verified"], self.wakes, int(now or time.time())), local)

    def topics(self) -> list[str]:
        names: list[str] = []
        for n in [*(t["project"] for t in self.threads()), *self.local.load()["goals"]]:
            if n not in names:
                names.append(n)
        return names

    def coordinator(self, project: str, threads: list[dict[str, Any]], local: dict[str, Any]) -> tuple[str, int]:
        """Who coordinates a project, and since when the person chose it. Whoever started it keeps it until the person hands it off."""
        voices = self.voices()
        chosen = local["coordinators"].get(project, {})
        if chosen.get("seat") in voices:
            return chosen["seat"], chosen.get("at", 0)
        # A seat that offers later cannot take a project, by sending or by offering. With no starter still open, the person has it.
        began = [t for t in threads if t["project"] == project and (t["sender"] in voices or t["sender"] == self.me)]
        return (min(began, key=lambda t: t["items"][0]["seq"])["sender"] if began else self.me), 0

    def lines(self, threads: list[dict[str, Any]], local: dict[str, Any]) -> list[dict[str, Any]]:
        """Mark the person's own thread to a project's coordinator. Every other thread is work under the project."""
        who: dict[str, str] = {}
        for t in threads:
            if t["sender"] == self.me:
                if t["project"] not in who:
                    who[t["project"]] = self.coordinator(t["project"], threads, local)[0]
                t["line"] = t["seat"] == who[t["project"]]
        return threads

    def snapshot(self) -> dict[str, Any]:
        if self.cached and (self.driven() != self.drove or self.hosts.read()[1] != self.hosted):  # neither a driver that started or died nor a hosted session is in the log, so the kept read would not show it
            self.cached = None
        return super().snapshot()

    def view(self, now: float | None = None) -> dict[str, Any]:
        local = self.local.load()
        if (local["also"] or self.me.lower()) != self.called:
            self.known_as(local["also"])
        base = super().view(now)
        now, s = base["time"], self.state
        voices = self.voices()
        threads = self.lines(rows(s, self.voices(True), self.me, local["verified"], self.wakes, now), local)
        known = {a["seat"]: a for a in base["agents"]}
        ask = self.askable()
        targets = {n: self.label(n) for n in sorted(ask) if n in known or n in self.only or n in voices or any(t["seat"] == n for t in threads)}
        harness = {seat["agent"]: seat.get("harness") for seat in s.seats.seats.values()}
        seats = []
        for name in [*known, *(n for n in [*voices, *targets, self.me] if n not in known)]:
            rec = s.seats.agents.get(name) or {}
            a = known.get(name) or dict(seat=name, at=int(_ts(rec.get("last_t"), 0)) if rec.get("last_t") else 0,
                                        state="closed" if rec.get("closed") else "quiet", holds=0, report=None)
            seats.append(dict(a, name=self.label(name), harness=tools.kind(tools.harness(s, name, harness.get(name)), tools.card(s, name).get("model")),
                              closed=safe(rec.get("closed") or "", 140), joined=bool(rec), sends=name in voices, asks=name in targets))
        names = self.topics()
        decisions = []
        for r in s.claims.claims.values():
            if (r["active"] and r["board"] is None and isinstance(r["key"], str) and r["key"].startswith((f"proposal/{self.me}-", f"proposal/{self.called}-"))
                    and reader.KEY.fullmatch(r["key"]) and isinstance(r["body"], str) and r["body"].strip() and now - _ts(r["t"], 0) <= 7 * DAY):
                it = self.info(r["key"], r["agent"], r["seq"], r["t"], r["body"], "Decision", names)
                it["links"] = []
                decisions.append(it)
        decisions.sort(key=lambda d: -d["seq"])
        projects = []
        for n in names:
            who, since = self.coordinator(n, threads, local)
            work = sum(1 for t in threads if t["project"] == n and not t["line"])
            projects.append(dict(name=n, threads=work, goal=local["goals"].get(n), coordinator=who, since=since))
        first = next(iter(voices), self.me)
        owners = {p["name"]: p["coordinator"] or first for p in projects}
        owners[""] = next((p["coordinator"] for p in projects if p["threads"]), first)
        crew = any(n not in SYSTEM_NAMES and n != self.me for n in s.seats.agents)
        self.drove = self.driven()
        sessions, self.hosted = self.hosts.read()
        self.reading = needs.Fleet(s, self.pulse, self.me, now, frozenset(local["aside"]), threads, base["needs"], local["caught"], self.label, self.called, self.ears(), "" if local["also"] else self.hint, self.persons, self.drove, self.role, sessions)
        return dict(self.reading.view(), mode=self.mode, fleet=self.fleet, seq=base["seq"], size=self.used, hosts=self.hosted, time=now, threads=threads, changes=base["changes"],
                    summaries=summaries(s, base["changes"], [p["name"] for p in projects], self.label, owners),
                    decisions=decisions, seats=seats, projects=projects, senders=voices, targets=targets, human=self.me,
                    requests=requests(s, self.me, self.label, self.task_log, local["reviewed"], now),
                    start=None if crew else start(self.path.parent), local=dict(caught=local["caught"], caught_at=local["caught_at"], also=local["also"], theme=local["theme"], home=local["home"], hint=self.hint if self.hint != self.me else ""),
                    suffix=suffix("{sender}").strip(), stale_after=STALE)


def seldom(look: Callable[[], bool], every: float = 10.0) -> Callable[[], bool]:
    """`look`, asked again at once while it says yes, and at most once in `every` seconds after a no. A look at a driver's lock takes
    the lock for an instant, and a driver that starts in that instant would see it taken."""
    last = [-every]

    def ask() -> bool:
        if time.monotonic() - last[0] < every:
            return False
        yes = look()
        last[0] = -every if yes else time.monotonic()
        return yes
    return ask


def start(fleet_folder: Path) -> dict[str, Any]:
    """What the page shows until the first agent comes: the repo, and what to type to open each coding tool found here."""
    from tz.cli.handoff import roots_of
    from tz.hooks.install import open_commands

    folder = next(iter(roots_of(str(fleet_folder))), "")
    go = f"cd {shlex.quote(folder)} && " if folder else ""
    return dict(repo=os.path.basename(folder), tools=[dict(name=t["name"], label=t["label"], command=t["command"] and go + t["command"]) for t in open_commands()])


class Demo:
    """A scratch fleet for rehearsal and tests. Everything in it is made up."""
    FLEET, ME = "demo", "ada"
    NAMES = {"nova": "Nova", "claude": "Claude", "iris": "Iris", "reed": "Reed"}
    T1, T2 = "0ac1ecc1aefbc7dd", "0c5e3aae6b2111fd"

    def __init__(self, folder: str | Path) -> None:
        self.folder = Path(folder)
        self.path = self.folder / "log.jsonl"
        self.build()

    def ev(self, kind: str, body: dict[str, Any], agent: str | None, ago: float = 0, task: str | None = None) -> int:
        self.n += 1
        with self.path.open("ab") as f:
            f.write(encode_line(dict(v=2, seq=self.n, t=stamp(time.time() - ago), fleet=self.FLEET, kind=kind, task=task, agent=agent, trace=None, body=body)))
        return self.n

    def msg(self, frm: str, to: str, body: str, re: str | None = None, key: str | None = None, ago: float = 0, thread: str | None = None, ask: bool = False,
            plain: bool = False, notice: bool = False) -> str:
        """A message. A key makes it a woken ask, as the page's sends are, unless `plain`: a keyed note with no wake."""
        self.mid += 1
        mid = f"m{self.mid}"
        self.sent[mid] = self.ev("msg", dict(id=mid, to=to, target_kind="agent", target=to, body=body, re=f"tz://{self.FLEET}/msg/{re}" if re else None,
                                             ask=(bool(key) or ask) and not plain, wake=bool(key) and not plain, key=key, **({"notice": True} if notice else {}), expires_at=None, **({"thread": thread} if thread else {})), frm, ago)
        return mid

    def task(self, kind: str, tid: str, who: str, ago: float, **body: Any) -> int:
        """One task event as core writes it. task.add takes the goal; the rest name the task."""
        if kind == "task.add":
            self.tid += 1
            body = dict(id=tid, objective=body["objective"], agent=body.get("agent"), key=None, space="_tz", about=[], needs=[], needs_any=[], parent=None, depth=0)
        elif kind == "task.take":
            body = dict(agent=who, seat=self.seat.get(who), role="local", **body)
        elif kind == "task.note":
            body = dict(reads=[], writes=[], sha=None, overlaps=[], **body)
        return self.ev(kind, body, who, ago, task=None if kind == "task.add" else tid)

    def note(self, agent: str, key: str, body: str, ago: float) -> int:
        old, self.notes[key] = self.notes.get(key), f"tz://{self.FLEET}/claim/{self.n + 1}"
        return self.ev("claim", dict(kind="question", id=str(self.n + 1), priority="low", body=body, key=key, **({"replaces": old} if old else {})), agent, ago)

    def settle(self, agent: str, question: str, kind: str, recommend: str, undo: str, ago: float = 0, to: str = ME, cites: str = "") -> int:
        """An agent takes the option it recommends under the dial, and files it as tz ask does."""
        self.auto += 1
        text = with_fields(question, kind, recommend, undo)
        return self.ev("claim", dict(kind="evidence", id=str(self.n + 1), priority="low", key=f"{AUTO}{agent}-{self.auto}", body=auto_body(text, "autopilot", to), cites=[cites or self.notes[DIAL]]), agent, ago)

    def ask(self, sender: str, to: str, project: str, tid: str, title: str, body: str, ago: float, rid: str | None = None) -> str:
        return self.msg(sender, to, f"[Fleet/{project}/{title}] " + body + suffix(sender), key=f"brief:{project}:{tid}:{rid or tid}", ago=ago)

    def join(self, agent: str, harness: str) -> None:
        self.sid += 1
        self.seat[agent] = f"s{self.sid}"
        self.ev("seat.join", dict(seat=self.seat[agent], agent=agent, role="local", token_hash=f"demo{self.sid}", harness=harness), agent, 0 if self.n > 9 else 30000)

    def read(self, agent: str, mid: str, ago: float = 0) -> None:
        self.ev("msg.read", dict(address=f"tz://{self.FLEET}/msg/{mid}", seq=self.sent[mid]), agent, ago)

    def build(self) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes(b"")
        self.n = self.mid = self.sid = 0
        self.seat: dict[str, str] = {}
        self.sent: dict[str, int] = {}
        self.notes: dict[str, str] = {}  # record key -> its newest record
        self.tid = 0
        self.fail, self.auto = "", 0
        self.ev("fleet.open", {"salt": "demo", "captains": [self.ME]}, None, 30000)  # the person may steer, so the demo can show a switch being set
        for agent, harness in [("nova", "codex"), ("claude", "claude"), ("iris", "unknown"), ("reed", "claude")]:
            self.join(agent, harness)
        A, C, Q, H = "nova", "claude", "iris", 3600
        self.note(A, "seat/nova", "model: gpt-5.4", 9.6 * H)
        self.note(C, "seat/claude", "model: claude-opus-5-6", 9.6 * H)
        self.note(A, "page/coordinator/nova", "yes", 9.5 * H)
        self.note(C, "page/coordinator/claude", "yes", 9.4 * H)
        self.note(A, "proposal/ada-ledger-pilot-demo", "Ada in chat, demo: \"You have my approval for the Ledger pilot once checks pass.\"", 9 * H)
        m = self.ask(A, C, "Ledger", self.T1, "native", "Report the matched SQLite and real tz latency for Ledger, apart from policy scores. Offline only.", 8 * H)
        self.read(C, m, 8 * H)
        self.msg(C, A, "Demo reply. SQLite in one child 2.34 ms. Real tz through a kept relay 112 to 128 ms. Verdicts equal 10 of 10.\nEvidence: handback/demo-tz-interface.", re=m, ago=7.9 * H)
        m = self.ask(A, Q, "Ledger", self.T2, "review", "Check the three-arm timing and scoring gates for the Ledger pilot. Offline only.", 7.8 * H)
        self.read(Q, m, 7.7 * H)
        self.msg(Q, A, "Demo reply. NO-GO until two live-gate bugs are patched.\n1. First-four gate aborts on the outcome the pilot tests.\n2. Twin cost stop compares two identical episodes.\nEvidence: handback/demo-iris-check.", re=m, ago=7 * H)
        self.note(Q, "handback/demo-iris-check", "Checked the Ledger pilot controls. Two stop-ship bugs found, both reproduced in scratch runs. Demo record.", 7 * H)
        self.note(C, "handback/demo-tz-interface", "Real tz and SQLite agreed on all 10 Ledger cases. SQLite was faster. Demo record.", 6.9 * H)
        self.note(C, "change/demo-wake-fix", "PUSHED, PR open: PR 50 for the wake chain. Demo record.", 5 * H)
        m = self.ask(A, Q, "Ledger", self.T2, "review", f"Regarding tz://{self.FLEET}/msg/m3. Thanks. Grade the finished Stage 1 episodes when they land. No model calls.", 4.5 * H, "1" * 16)
        self.close(Q, m, 4.2 * H)
        self.note(A, "finding/demo-ledger-poll", "Hold Ledger Stage 2. Polling reproduced at 142 of 160. Demo record.", 4 * H)
        self.ask(A, C, "Ledger", self.T1, "native", f"Regarding tz://{self.FLEET}/msg/m1. Focus on the wake-driver side of PR 50. Say what proof of a resume the page should need.", 3 * H, "2" * 16)
        self.note(A, "run/demo-ledger-stage1", "Ledger Stage 1 complete. 12 of 12 episodes graded and the ledger reconciled. Demo record.", 2.5 * H)
        self.note("iris", "handback/demo-csv-flag", "CSV export is built behind a flag. 14 checks passed. Next: Ada picks the flag name, then Claude merges. Demo record.", 1.5 * H)
        self.note("reed", "handback/demo-docs-merge", "PR 7 merged on Ada's word. The README still lists the old tasks. Demo record.", 2 * H)
        self.note(A, "ask/ada/nova-1", "Approve Stage 2 of the Ledger pilot? Demo record.", H)
        self.note("reed", "summary/ledger", json.dumps(dict(
            headline="Stage 1 is done, 12 of 12 graded. Stage 2 is on hold for a polling gap.",
            done=[dict(text="Iris found two stop-ship bugs in the pilot controls", cite="handback/demo-iris-check"),
                  dict(text="Real tz and SQLite agreed on all 10 cases", cite="handback/demo-tz-interface"),
                  dict(text="Nova patched both bugs"),
                  dict(text="Stage 1 graded 12 of 12 episodes", cite="run/demo-ledger-stage1")],
            next=[dict(text="Fix the polling gap before Stage 2", who="nova", cite="finding/demo-ledger-poll"),
                  dict(text="Approve or hold Stage 2", who="ada", cite="ask/ada/nova-1")])), .8 * H)
        self.note("reed", "summary/fleet", json.dumps(dict(
            headline="Ledger Stage 1 is done. Stage 2 and PR 50 wait on you.",
            done=[dict(text="Wake fix opened as PR 50", cite="change/demo-wake-fix"),
                  dict(text="Ledger Stage 1 graded 12 of 12", cite="run/demo-ledger-stage1"),
                  dict(text="PR 7 merged", cite="handback/demo-docs-merge")],
            next=[dict(text="Merge PR 50", who="ada", cite="status/claude")])), .7 * H)
        self.notes[DIAL] = f"tz://{self.FLEET}/claim/{self.n + 1}"  # autopilot was on for a while this morning, and ran out
        self.ev("claim", dict(kind="decision", id=str(self.n + 1), priority="standing", key=DIAL, body=f"level: autopilot\nuntil: {stamp(time.time() - 2 * H)}"), self.ME, 6 * H)
        self.settle(C, "Keep the old export route for one release, or drop it now?", "choice", "keep it for one release", "delete the route in src/ledger/export.py", 5 * H)
        self.settle("reed", "Rebuild the demo index?", "local", "rebuild it", "restore data/index.bak", 3 * H)
        self.requests(H)
        self.crew(H)

    def grant(self, holder: str, scope: str, ago: float, root: str = "") -> None:
        self.gid += 1
        exp = int((time.time() + 3600) * 1000)
        self.ev("resource.tx", dict(op="acquire", id=f"g{self.gid}", scope=scope, mode="advisory", holder=holder, seat=self.seat.get(holder),
                                    expires_ms=exp, ttl_ms=3_600_000, **({"meta": {"root": root}, "space": "demo"} if root else {})), holder, ago)

    def crew(self, H: float) -> None:
        """What the lists show: the coordinator seat, two seats on one file, a quiet seat with work, one question asked twice, a missed change."""
        self.gid = 0
        self.asked: dict[str, str] = {}  # message address -> its ask record's address
        self.asks: dict[str, str] = {}  # ask record key -> its address
        self.keys: dict[str, str] = {}  # message key -> the message it sent
        self.join("kai", "codex")
        self.join("coordinator", "claude")
        self.note("coordinator", "status/coordinator", "Watching the Ledger work. Demo record.", .02 * H)
        self.grant("kai", "tests/ledger/test_export.py", .9 * H)
        self.note("kai", "status/kai", "Writing export tests for the ledger page. Demo record.", .85 * H)
        self.task("task.add", "t6", "nova", .9 * H, objective="Cover the CSV export with tests")
        self.task("task.take", "t6", "kai", .88 * H)
        self.grant("reed", "src/ledger/export.py", .15 * H)
        self.ev("claim", dict(kind="contract", id=str(self.n + 1), priority="low", body="Ledger rows carry currency now. Exports must write it. Demo record.",
                              key="contract/demo-ledger-rows", about=["src/ledger/"]), "nova", .12 * H)
        self.grant("claude", "src/ledger/export.py", .06 * H)
        self.note("claude", "status/claude", "Adding the CSV export button. Waiting on Ada to merge PR 50. Demo record.", .03 * H)
        self.ev("check.run", dict(commit="b41f0a", check="unit", ok=True, passed=48, failed_ids=[], seconds=21.0), "claude", .01 * H)
        self.msg("nova", "kai", "Do the export tests cover an empty ledger?", ask=True, ago=.5 * H)  # kai has not read it, so it waits for the person to drive
        self.msg("nova", self.ME, "Ship the CSV export behind a flag, or to everyone at once?", ask=True, ago=.15 * H)
        self.msg("claude", self.ME, "Ship the CSV export behind a flag, or to everyone at once?", ask=True, ago=.1 * H)
        self.note("_tz", "handled/ask/iris/nova-9", "Closed ask ask/iris/nova-9 from nova to iris: no reply in 2 days. Demo record.", 1.1 * H)
        self.note("_tz", "handled/ask/reed/claude-3", "Closed ask ask/reed/claude-3 from claude to reed: answered in done/reed. Demo record.", .6 * H)

    def say(self, calls: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
        """The demo's send and cancel, as the person, written straight to the scratch log."""
        fail, self.fail = self.fail, ""
        if fail:
            raise RuntimeError("Unconfirmed")
        out = []
        for op, p in calls:
            if op == "cancel":
                mid = p["item"].rsplit("/", 1)[-1]
                self.keys = {k: m for k, m in self.keys.items() if m != mid}  # and a cancelled one may go again
                self.ev("msg.cancel", dict(id=mid), self.ME)
                if claim := self.asked.pop(p["item"], None):  # no reply will come, so its ask record closes, as core does
                    key = next(k for k, v in self.asks.items() if v == claim)
                    self.ev("claim", dict(kind="question", id=str(self.n + 1), priority="high", body=None, key=key, replaces=claim), self.ME)
                out.append(dict(ok=f"tz://{self.FLEET}/msg/{mid}"))
            elif p.get("record_ask"):  # a recorded ask, as core writes it: a message, then ask/<to>/<me>-<n> citing it
                mid = self.msg(self.ME, p["to"], p["body"], ask=True, notice=True)
                addr = f"tz://{self.FLEET}/msg/{mid}"
                n = 1
                while f"ask/{p['to']}/{self.ME}-{n}" in self.asks:
                    n += 1
                key = f"ask/{p['to']}/{self.ME}-{n}"
                cid = str(self.n + 1)
                self.ev("claim", dict(kind="question", id=cid, priority="high", body=p["body"], key=key, cites=[addr]), self.ME)
                self.asks[key] = self.asked[addr] = f"tz://{self.FLEET}/claim/{cid}"
                out.append(dict(ok=dict(key=key, message=addr, claim=self.asks[key])))
            elif op == "publish":
                cid = str(self.n + 1)
                old, self.notes[p["key"]] = self.notes.get(p["key"]), f"tz://{self.FLEET}/claim/{cid}"
                self.ev("claim", dict(id=cid, key=p["key"], **({"replaces": old} if old else {}), **dict({"priority": "low"}, **p["claim"])), self.ME)
                out.append(dict(ok=self.notes[p["key"]]))
            else:
                re_id = p["re"].rsplit("/", 1)[-1] if p.get("re") else None
                mid = self.keys.get(p["key"]) or self.msg(self.ME, p["to"], p["body"], re=re_id, key=p["key"], plain=True, notice=bool(p.get("notice")))
                self.keys[p["key"]] = mid  # a key sends once, as in core
                out.append(dict(ok=f"tz://{self.FLEET}/msg/{mid}"))
        return out

    def sessions(self) -> hosts.Hosts:
        """What tz host would say, one agent for each state. Reed came to its prompt six minutes ago."""
        held = "wake held: cannot tell whether the session is busy. Open it and look. If it is gone, run stop kai, then start it again"
        rows = [dict(seat=seat, state=state, note=note, attach=f"tz host open {seat} --fleet {self.FLEET}")
                for seat, state, note in (("nova", "working", ""), ("claude", "idle", ""), ("reed", "prompt", ""), ("kai", "unknown", held), ("iris", "closed", ""))]
        h, now = hosts.Hosts(lambda: rows), time.time()
        for ago in range(420, -1, -60):
            h.take(rows if ago < 420 else [], now - ago)
        return h

    def requests(self, H: float) -> None:
        """Request threads: one task each, handed between harnesses, with a question for Ada in one."""
        A, C, me = "nova", "claude", self.ME
        api = self.note(A, "contract/profile-api", "Profile API returns id. user_id stays for one release. Demo record.", 6 * H)
        self.task("task.add", "t1", me, 3 * H, objective="Show the customer ID on the profile page")
        self.task("task.take", "t1", C, 2.9 * H)
        self.task("task.note", "t1", C, 2.5 * H, text="Checkpoint: the page reads user_id. Tests pass on the old field. Demo record.")
        self.task("task.hand", "t1", C, 2.4 * H, **{"from": C, "to": A, "named": True})
        self.task("task.take", "t1", A, 2.3 * H, inputs={"contract/profile-api": api})
        self.msg(A, me, "The API changed from user_id to id. Two clients still read user_id. Keep both for one release, or switch now?", ago=.4 * H, thread="t1", ask=True)
        self.task("task.add", "t2", me, 5 * H, objective="Fix the timezone display on invoices")
        self.task("task.take", "t2", C, 4.8 * H)
        self.task("task.end", "t2", C, 1.2 * H, status="completed", result="Invoices show the account timezone. 12 checks passed at a31c2e. Demo record.", artifacts=[], sha="a31c2e")
        self.task("task.add", "t3", A, 1.5 * H, objective="Update the profile fixtures for the new id field")
        self.task("task.take", "t3", C, 1.4 * H)
        self.task("task.note", "t3", C, .3 * H, text="Fixtures for 3 of 5 clients done. Demo record.")
        self.task("task.add", "t4", me, .5 * H, objective="Add a CSV export to the ledger page")
        self.task("task.add", "t5", A, 8 * H, objective="Rename user_id in the mobile API client")
        self.task("task.take", "t5", C, 7.9 * H, inputs={"contract/profile-api": api})
        self.task("task.end", "t5", C, 6.5 * H, status="completed", result="Mobile client reads id. Checked against the profile API decision. Demo record.", artifacts=[], sha=None, inputs={"contract/profile-api": api})
        self.note(A, "contract/profile-api", "Profile API returns id only. user_id is gone. Demo record.", .2 * H)

    def run(self, argv: list[str], body: str) -> str:
        """The demo's tz offer and tz send --re --task, written straight to the scratch log."""
        fail, self.fail = self.fail, ""
        if fail:
            raise RuntimeError("Unconfirmed")
        if argv[:2] == ["offer", "-"]:
            tid = f"t{self.tid + 1}"
            self.task("task.add", tid, self.ME, 0, objective=body, agent=argv[3] if len(argv) > 3 else None)
            return f"tz://{self.FLEET}/task/{tid}"
        to, re_addr, task = argv[1], argv[4], argv[6]
        return f"tz://{self.FLEET}/msg/" + self.msg(self.ME, to, body, re=re_addr.rsplit("/", 1)[-1], thread=task.rsplit("/", 1)[-1])

    def close(self, agent: str, mid: str | None = None, ago: float = 0, sender: str = "nova") -> None:
        self.ev("seat.gone", dict(seat=self.seat[agent], agent=agent, why="closed by _tz: quiet 1h with no live claim", closed=True, by="_tz"), agent, ago)
        if mid:
            self.msg("_tz", sender, f"{agent} is closed (closed by _tz: quiet 1h with no live claim). Your ask {mid} stays in its mail and may get an answer when it is back. It no longer owes one. To get an answer sooner, ask another seat. tz agents lists who is active", re=mid, ago=ago)

    def send(self, sender: str, target: str, body: str, key: str) -> tuple[str, bool]:
        fail, self.fail = self.fail, ""
        if fail == "limit":
            raise Refused("limit")
        if fail:
            raise RuntimeError("Unconfirmed")
        return self.msg(sender, target, body, key=key), True

    def act(self, data: object, world: World) -> dict[str, Any]:
        if not isinstance(data, dict) or type(data.get("op")) is not str or set(data) - {"op", "thread"}:
            raise Refused("invalid")
        op = data["op"]
        if op == "reset":
            self.build()
            world.local.save(dict(Local.BLANK))
            return dict(ok=True)
        if op in ("fail", "limit"):
            self.fail = op
            return dict(ok=True)
        if op in ("solo", "offers"):  # the coordinators take their offer back, or make it again
            for seat in ("nova", "claude"):
                self.note(seat, f"page/coordinator/{seat}", "no" if op == "solo" else "yes", 0)
            return dict(ok=True)
        if op == "report":
            self.note("nova", f"handback/demo-later-{self.n}", "Ledger Stage 2 dry run passed offline. Demo record.", 0)
            return dict(ok=True)
        t = next((x for x in world.threads() if x["id"] == data.get("thread")), None)
        if not t:
            raise Refused("invalid")
        seat, sender, mid = t["seat"], t["sender"], t["latest"]
        through = self.sent.get(mid, self.n)
        if op == "read":
            self.read(seat, mid)
        elif op == "reply":
            self.read(seat, mid)
            self.msg(seat, sender, f"Demo reply to {mid}. Done as asked.\nEvidence: handback/demo-{mid}.", re=mid)
        elif op == "unrelated":
            self.msg(seat, sender, "Demo note about something else. It names no request.")
        elif op in ("offer", "landed", "release", "lost"):
            if op == "lost":
                self.ev("worker.offer", dict(id="o" + mid, through=through, count=1), seat, 40)
            self.ev("worker." + op, dict(id="o" + mid, through=through, count=1), seat)
        elif op == "close":
            self.close(seat, mid if t["state"] in ("queued", "read") else None, sender=sender)
        elif op == "rejoin":
            self.join(seat, "unknown" if seat == "iris" else "claude")
        else:
            raise Refused("invalid")
        return dict(ok=True)


FILES = {"/": ("fleet.html", "text/html"), "/fleet.js": ("fleet.js", "text/javascript"), "/board.js": ("board.js", "text/javascript"),
         "/fleet.css": ("fleet.css", "text/css"), "/favicon.svg": ("favicon.svg", "image/svg+xml")}
ACTIONS = {"/threads": "send", "/local": "local", "/demo": "demo", "/tasks": "task", "/needs": "needs", "/key": "key", "/code": "code"}
CSP = "default-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; img-src 'self'"


class Server(ThreadingHTTPServer):
    def server_bind(self) -> None:
        """The stock one also asks DNS for this machine's full name, which can take longer than setup waits for the page."""
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def bound(port: int) -> Server:
    """A server on this port, or on one picked at random when it is 0. The system hands out free ports nearly in order, so
    the next one could be guessed. A picked port is taken without address reuse: with it, macOS lets us bind over another
    program. Linux never does, and without it nothing could use the port for a minute after the page stops."""
    for want in [port] if port else [*(secrets.choice(PORTS) for _ in range(20)), 0]:
        server = Server((HOST, want), Web, bind_and_activate=False)
        server.allow_reuse_address = bool(port) or sys.platform == "linux"
        try:
            server.server_bind()
            server.server_activate()
            return server
        except OSError:
            server.server_close()
            if want == port:
                raise
    raise AssertionError("the last try returns or raises")


class Web(BaseHTTPRequestHandler):
    """Loopback only. A request from another site, or with another Host, is refused before anything is read. So is one without
    the page's key, except for the page's own files and for trading a code for the key."""
    server: Any

    def keyed(self) -> bool:
        return self.server.door.opens(self.headers.get("X-Fleet-Key"))

    def log_message(self, *args: object) -> None:
        pass

    def out(self, status: int, payload: object, mime: str = "application/json", **headers: str) -> None:
        if not isinstance(payload, bytes):
            payload = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(payload)

    def handle(self) -> None:
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass  # the browser gave up on a request. Nothing to report

    def do_POST(self) -> None:
        h, srv = self.headers, self.server
        action = ACTIONS.get(self.path)
        if (not action or (action == "demo" and not srv.demo) or h.get("Host") != srv.addr or h.get("Origin") != "http://" + srv.addr
                or h.get("Sec-Fetch-Site", "same-origin") != "same-origin" or h.get("Content-Type") != "application/json"
                or h.get("X-Fleet-Action") != action or h.get("Transfer-Encoding")):
            return self.send_error(403)
        try:
            size = int(h.get("Content-Length", "0"))
            if not 1 <= size <= 8192:
                raise Refused("invalid")
            self.connection.settimeout(20)
            body = self.rfile.read(size)  # before any answer: closing on unread words can lose the answer
            if action != "key" and not self.keyed():
                return self.out(401, {"error": "shut"})
            data = json.loads(body)
            if action == "key":
                key = srv.door.trade(data.get("code") if isinstance(data, dict) else None)
                return self.out(200, {"key": key}) if key else self.out(401, {"error": "shut"})
            if action == "code":  # tz asks for one, to open the page in a browser
                return self.out(200, {"code": srv.door.code()})
            with srv.lock:
                try:
                    if action == "send":
                        result = dispatch(data, srv.world, srv.send)
                    elif action == "local":
                        result = srv.world.local.apply(data, srv.world)
                    elif action == "task":
                        result = task_act(data, srv.world, srv.run)
                    elif action == "needs":
                        result = needs.act(data, srv.world.fleet_read, srv.say, srv.world.set_aside)
                    else:
                        result = srv.demo.act(data, srv.world)
                finally:
                    srv.world.cached = None  # also when it failed: part of it may have gone out
        except Refused as e:
            return self.out(409, {"error": e.code})
        except (ValueError, UnicodeError):
            return self.out(409, {"error": "invalid"})
        except Exception:
            return self.out(503, {"error": "unconfirmed"})
        self.out(200, result)

    def do_GET(self) -> None:
        h, addr, path = self.headers, self.server.addr, self.path.partition("?")[0]  # a link may carry a query, and the page ignores it
        if h.get("Host") != addr or h.get("Origin", "http://" + addr) != "http://" + addr or (
                h.get("Sec-Fetch-Site", "none") not in ("none", "same-origin")
                and not (path in ("/", "/view") and h.get("Sec-Fetch-Mode") == "navigate")):
            return self.send_error(403)
        if path in FILES:
            name, mime = FILES[path]
            return self.out(200, (STATIC / name).read_bytes(), mime)
        if path == "/view":  # an old link. The browser carries its #now, #agents or #activity over to the one page
            return self.out(302, b"", "text/html", Location="/")
        if path in ("/size", "/live.json") and not self.keyed():
            return self.out(401, {"error": "shut"})
        if path == "/size":  # has the log grown, or a hosted session moved? Asked every second, so it reads nothing. live.json says what it covers
            try:
                return self.out(200, {"size": self.server.world.path.stat().st_size, "hosts": self.server.world.hosts.read()[1]})
            except OSError:
                return self.out(503, {"error": "Fleet unavailable"})
        if path != "/live.json":
            return self.send_error(404)
        try:
            with self.server.lock:
                payload = self.server.world.snapshot()
        except Exception:
            return self.out(503, {"error": "Fleet unavailable"})
        self.out(200, payload)


def make(port: int = 0, *, demo: bool = False, fleet: str = "tz", home: str | None = None, me: str = "human", only: set[str] | None = None,
         state: str | Path | None = None) -> Any:
    """A server bound to loopback, not yet serving. Port 0 picks a free one at random."""
    from tz.cli.wake import driven, waiting
    from tz.daemon.autostart import person_seats
    from tz.daemon.paths import fleet_log_path
    from tz.daemon.remote import link_of

    server: Any = bound(port)
    server.lock = Lock()
    server.addr = f"{HOST}:{server.server_port}"
    server.door = door.Door()
    if demo:
        server.demo = Demo(tempfile.mkdtemp(prefix="tz-fleet-demo-"))
        server.world = World(server.demo.path, Local(server.demo.folder / "local.json"), Demo.FLEET, Demo.ME, Demo.NAMES, mode="demo")
        server.world.ears = set  # nothing listens for a made-up agent
        server.world.hosts = server.demo.sessions()
        server.send, server.run, server.say = server.demo.send, server.demo.run, server.demo.say
    else:
        log = Path(fleet_log_path(fleet, home))
        server.demo = None
        server.world = World(log, Local(state or log.parent / "page.json"), fleet, me, only=only, hint=first_name(), persons=person_seats(fleet, home))
        if link_of(str(log.parent)) is None:  # a copy of another computer's log: its seats wait over there
            server.world.ears = lambda: waiting(fleet, home)
            server.world.driven = seldom(lambda: driven(fleet, home, needs.COORDINATOR))
            server.world.hosts = hosts.Hosts(hosts.looker(fleet, home))
        else:
            server.world.role = ""
        server.send, server.run, server.say = wire(fleet, home), wire_tasks(fleet, home, me), wire_say(fleet, home, me)
    return server


def person_of(fleet: str, home: str | None) -> str:
    """The seat the person sends as on this fleet: the name they last gave `tz fleet --me`, else their login name."""
    from tz.daemon.autostart import person_seats

    return next(iter(person_seats(fleet, home)), "human")


def agents_seat(fleet: str, home: str | None, name: str) -> bool:
    """Is this name an agent's: `lead`, the coordinator, or a seat whose own card names a harness, a model or a parent. A harness at its
    join alone does not count, since an agent that reads the person's mail for them joins under the person's name."""
    from tz.cli.cards import _stored

    return name.lower() in {"lead", needs.COORDINATOR} or not {"harness", "model", "parent"}.isdisjoint(_stored(fleet, home, name)[0])


def be(fleet: str, home: str | None, me: str) -> bool:
    """Keep `me` as the seat the person sends as. False when that name can't be one or is an agent's, or there is no fleet yet.
    The kept name has the person's say (see `person_seats`), so an agent's name would give that agent the same."""
    from tz.daemon.paths import fleet_log_path

    log = Path(fleet_log_path(fleet, home))
    if not named_seat(me) or not log.is_file() or agents_seat(fleet, home, me):
        return False
    local = Local(log.parent / "page.json")
    local.save(local.load() | dict(me=me))
    return True


def first_name() -> str:
    """What agents may call the person at this computer: "ada" when the seat is `adalovelace`. The page asks before it reads for it, since it may be someone else's name."""
    try:
        import pwd

        return (pwd.getpwuid(os.getuid()).pw_gecos.split(",")[0].split() or [""])[0].lower()
    except (ImportError, KeyError, OSError):
        return ""


def run(fleet: str | None, home: str | None, *, demo: bool = False, port: int | None = None, me: str | None = None, only: list[str] | None = None, show: bool = True) -> int:
    from tz.daemon.autostart import os_user, resolve_repo_fleet
    from tz.daemon.paths import fleet_log_path

    name = fleet or resolve_repo_fleet()[0]
    person = me or (os_user() or "human" if demo else person_of(name, home))
    if not valid_name(person) or any(not valid_name(n) for n in only or ()):
        print("tz fleet: --me and --ask take seat names, like ada or claude-2", file=sys.stderr)
        return 2
    if not demo and not os.path.isfile(fleet_log_path(name, home)):
        print(f"tz fleet: fleet {name} has no log yet. Start: tz claim <path> \"what you will change\". Or look around first: tz fleet --demo", file=sys.stderr)
        return 1
    want = port if port is not None else DEMO_PORT if demo else 0  # a new address each time: see `mission.serve`
    try:
        server = make(want, demo=demo, fleet=name, home=home, me=person, only=set(only or ()))
    except OSError:
        if port is not None:
            print(f"tz fleet: port {port} is taken. Pick another with --port", file=sys.stderr)
            return 1
        server = make(0, demo=demo, fleet=name, home=home, me=person, only=set(only or ()))
    try:
        server.world.read()  # the first read of a long log is slow. Do it before the browser is sent here
    except (OSError, ValueError):
        pass  # the page says the fleet cannot be read
    what = "a made-up demo fleet. Nothing here reaches a real agent" if demo else f"fleet {name}, as {person}. It sends only on a reviewed click"
    print(f"tz fleet: {door.link(server.addr, server.door.code())}  {what}. Ctrl-C stops it.", flush=True)
    if show and sys.stdout.isatty() and not os.environ.get("TZ_NO_OPEN", "").strip():
        door.show(server.world.path.parent, door.link(server.addr, server.door.code()))
    try:
        with server:
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0

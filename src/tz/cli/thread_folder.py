"""`tz thread folder NAME`: one thread as a folder of plain files, rendered from the fleet log.

    log ─► render(events, name) ─► .tz/threads/<name>/
                                     brief.md     the task, the direction that stands, who holds files near it
                                     state.md     what its seats finished, handed back and still hold
                                     scope        the paths it may write (+) and the paths another seat holds (!)
                                     inbox/       one file per message nobody opened yet
                                     read/        one file per message that was opened
                                     sessions/    one file per harness session that wrote for it
                                     thread.json  what this folder is, and the files tz wrote in it

The folder is a view. The log is the only store: delete the folder and the same call writes the same bytes again.
Nothing here writes to the log, asks the daemon or reads a clock, so it works with the daemon down and inside a sandbox,
and two renders of one log are identical. An agent in any harness reads the files with its own file tools.

A thread is a name. Its seats are the seat of that name, and every seat whose card says `thread: <that name>` (spaces
and capitals folded, so `tz me thread="JSON flag"` belongs to `json-flag`). A `tz thread add` note gives it a title,
a branch and the paths it touches.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from datetime import datetime, timezone
from typing import Any, TextIO

from ..core.types import overlap_scope
from ..ui.text import clean_line, clean_multiline, safe_json

FOLDER = "threads"
MANIFEST = "thread.json"
IDLE_CAUTION_MS = 86_400_000  # a thread with no record of its own for a day says so in its brief
BRIEF_MOST, STATE_MOST = 3000, 1500  # UTF-8 bytes. Together 1,500 tokens at three bytes a token, which paths and ids come close to
MAIL_MOST = 4000  # UTF-8 bytes of one message in its file. The whole text: tz read <address>
UNREAD_MOST, READ_MOST = 200, 50  # message files kept, newest first
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")  # a thread or seat name that is safe as one folder name
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")
_ASIDE = re.compile(r"\([^()]*\)")


def slug(text: object) -> str:
    """A thread name from a title: lower case, runs of anything else become one dash."""
    return re.sub(r"[^a-z0-9._]+", "-", str(text or "").lower()).strip("-")


def _safe(text: object, cap: int = 64) -> str:
    name = _UNSAFE.sub("_", str(text or ""))[:cap] or "_"
    return "_" + name[1:] if name[0] == "." else name


def _cut(text: str, most: int, more: str) -> str:
    """`text` whole, or its first lines that fit in `most` UTF-8 bytes with one line that says where the rest is."""
    if len(text.encode("utf-8")) <= most:
        return text
    tail = f"... cut at {most} bytes. The rest: {more}\n"
    room, kept = most - len(tail.encode("utf-8")), []
    for line in text.splitlines(keepends=True):
        room -= len(line.encode("utf-8"))
        if room < 0:
            break
        kept.append(line)
    if not kept:  # one line longer than the whole budget
        kept = [text.encode("utf-8")[: most - len(tail.encode("utf-8")) - 1].decode("utf-8", "ignore") + "\n"]
    return "".join(kept) + tail


def _clip(value: object, most: int, more: str = "...") -> str:
    """`value` as one clean line of at most `most` UTF-8 bytes."""
    text = clean_line(value)
    raw = text.encode("utf-8")
    return text if len(raw) <= most else raw[: max(0, most - len(more))].decode("utf-8", "ignore").rstrip() + more


def _part(title: str, lines: list[str], most: int, more: str) -> str:
    """One `## title` section of at most `most` bytes."""
    return _cut(f"## {title}\n" + "\n".join(lines) + "\n", most, more)


def _page(head: str, parts: list[tuple[str, list[str], int, str]], most: int, more: str) -> str:
    """A file of `## title` sections in at most `most` bytes. Every section is whole when the file fits. When it does
    not, each section keeps to its own share, so a long one never pushes another off the page."""
    whole = "\n".join([head, *(_part(title, lines, most, hint) for title, lines, _, hint in parts)])
    if len(whole.encode("utf-8")) <= most:
        return whole
    return _cut("\n".join([head, *(_part(*part) for part in parts)]), most, more)


def members(events: list[dict[str, Any]], name: str) -> list[str]:
    """Pure. The seats that work on thread `name`, sorted."""
    from .cards import cards_from

    seats = {seat for seat, card in cards_from(events).items() if slug(card.get("thread")) == name}
    seats |= {str(ev.get("agent")) for ev in events if ev.get("kind") == "seat.join" and ev.get("agent") == name}
    return sorted(seats)


def _ms(t: object) -> int | None:
    try:
        return int(datetime.fromisoformat(str(t)).timestamp() * 1000)
    except (ValueError, OverflowError):
        return None


def _day(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d")


def _span(ms: int) -> str:
    """A length of time in its largest whole unit: 9 d, 5 h, 12 min."""
    for unit, size in (("d", 86_400_000), ("h", 3_600_000), ("min", 60_000)):
        if ms >= size:
            return f"{ms // size} {unit}"
    return "under a minute"


def _when(ms: int | None, tip: int | None) -> str:
    """How long before the log's last record a record was written: `, 2026-12-21, 9 d earlier`, or `, 5 h earlier` within
    a day, when the date is the brief's own. Empty when the record has no time."""
    if ms is None:
        return ""
    if tip is None or tip < ms:
        return f", {_day(ms)}"
    return (f", {_day(ms)}" if tip - ms >= 86_400_000 else "") + (f", {_span(tip - ms)} earlier" if tip - ms >= 60_000 else ", the same minute")


def stamp(events: list[dict[str, Any]], name: str, names: set[str] | None = None) -> dict[str, Any]:
    """Pure. When the log's last record was written, when this thread last wrote one, and the time between.

    The log's own last record is the clock: no clock is read, so one log always gives one answer. A thread's records
    are those its seats wrote, and its own `thread/NAME` and `handback/NAME` notes, which is how a thread tz cannot
    see shows that it moved."""
    names = set(members(events, name)) | {name} if names is None else names
    own = (f"thread/{name}", f"handback/{name}")
    last = next((ev for ev in reversed(events) if ev.get("agent") in names or (isinstance(ev.get("body"), dict) and ev["body"].get("key") in own)), None)
    tip = events[-1] if events else None
    tip_ms, last_ms = _ms(tip.get("t")) if tip else None, _ms(last.get("t")) if last else None
    return {"seq": int(tip.get("seq") or 0) if tip else 0, "at": clean_line(tip.get("t") or "", 40) if tip else "", "at_ms": tip_ms,
            "last_seq": int(last.get("seq") or 0) if last else None, "last_at": clean_line(last.get("t") or "", 40) if last else "", "last_ms": last_ms,
            "idle_s": (tip_ms - last_ms) // 1000 if tip_ms is not None and last_ms is not None and tip_ms >= last_ms else None}


def _grants(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every file claim that is held as of the log's last record, oldest first: taken, not given back, and not
    past its lease by that record's time. The log's own time is the clock, so one log always gives one answer.
    A claim that lapses after the last record shows as held until the next record is written."""
    held: dict[str, dict[str, Any]] = {}
    for ev in events:
        body = ev.get("body")
        if ev.get("kind") != "resource.tx" or not isinstance(body, dict):
            continue
        gid, op = str(body.get("id")), body.get("op")
        if op == "acquire" and body.get("board") is None and isinstance(body.get("scope"), str) and "://" not in body["scope"]:
            held[gid] = {"path": clean_line(body["scope"], 512), "by": clean_line(body.get("holder") or "?", 64), "seq": int(ev.get("seq") or 0), "note": clean_line(body.get("note") or "", 120), "until": body.get("expires_ms"), "ms": _ms(ev.get("t"))}
        elif op == "renew":
            for one in [gid, *(str(i) for i in body.get("also") or [])]:
                if one in held:
                    held[one]["until"] = body.get("expires_ms")
        elif op in ("release", "expire"):
            held.pop(gid, None)
    tip = _ms(events[-1].get("t")) if events else None
    return sorted((g for g in held.values() if tip is None or not isinstance(g["until"], (int, float)) or g["until"] > tip), key=lambda g: g["seq"])


def _covers(rule: str, path: str) -> bool:
    rule, path = rule.strip().removeprefix("./"), path.strip().removeprefix("./")
    return rule in (".", "") or rule == path or path.startswith(rule.rstrip("/") + "/")


def may_write(scope_text: str, path: str) -> bool:
    """Pure. Whether `scope` lets this thread write `path`. The longest rule that covers the path decides, and a
    tie goes to the other seat. A path no rule covers is not this thread's to write."""
    best, allowed = -1, False
    for line in scope_text.splitlines():
        cols = line.split("\t")
        if len(cols) < 2 or cols[0] not in ("+", "!") or not _covers(cols[1], path):
            continue
        size = len(cols[1].strip().removeprefix("./").rstrip("/"))
        if size > best or (size == best and cols[0] == "!"):
            best, allowed = size, cols[0] == "+"
    return allowed


def _latest(events: list[dict[str, Any]], prefix: str) -> dict[str, dict[str, Any]]:
    """The standing note of each key under `prefix`: its text, writer, seq and id. A withdrawn key is gone."""
    out: dict[str, dict[str, Any]] = {}
    for ev in events:
        body = ev.get("body") if isinstance(ev.get("body"), dict) else {}
        key = body.get("key")
        if ev.get("kind") != "claim" or not isinstance(key, str) or not key.startswith(prefix) or body.get("board") is not None:
            continue
        if body.get("body") is None:
            out.pop(key, None)
        else:
            out[key] = {"text": body.get("body"), "by": clean_line(ev.get("agent") or "?", 64), "seq": int(ev.get("seq") or 0), "id": str(body.get("id") or ""), "ms": _ms(ev.get("t"))}
    return out


def _mail(events: list[dict[str, Any]], names: set[str]) -> list[dict[str, Any]]:
    """Every message to one of `names` that was not cancelled, oldest first."""
    from .inbox import guests

    mail: dict[str, dict[str, Any]] = {}
    theirs = guests(events)
    for ev in events:
        body = ev.get("body") if isinstance(ev.get("body"), dict) else {}
        if ev.get("kind") == "msg.cancel" and body.get("id"):
            mail.pop(str(body["id"]), None)
        elif ev.get("kind") == "msg" and body.get("target_kind") in ("agent", "name") and body.get("target") in names and ev.get("agent") not in names and ev.get("agent") not in theirs and body.get("id"):
            mail[str(body["id"])] = {"id": str(body["id"]), "to": str(body["target"]), "from": clean_line(ev.get("agent") or "?", 64), "seq": int(ev.get("seq") or 0),
                                     "t": clean_line(ev.get("t") or "", 40), "ms": _ms(ev.get("t")), "ask": bool(body.get("ask")), "re": clean_line(body.get("re") or "", 200), "body": body.get("body")}
    return sorted(mail.values(), key=lambda m: m["seq"])


def _mail_file(fleet: str, m: dict[str, Any]) -> str:
    text = clean_multiline(m["body"] if isinstance(m["body"], str) else json.dumps(m["body"], ensure_ascii=False, sort_keys=True))
    head = [f"from: {m['from']}", f"to: {clean_line(m['to'], 64)}", f"id: {clean_line(m['id'], 32)}", f"address: tz://{fleet}/msg/{clean_line(m['id'], 32)}", f"seq: {m['seq']}", f"sent: {m['t']}",
            f"ask: {'yes' if m['ask'] else 'no'}"] + ([f"re: {m['re']}"] if m["re"] else [])
    return "\n".join(head) + "\n\n" + _cut(text.rstrip("\n") + "\n", MAIL_MOST, f"tz read tz://{fleet}/msg/{clean_line(m['id'], 32)}")


def render(events: list[dict[str, Any]], name: str, fleet: str) -> dict[str, str] | None:
    """Pure. The thread's files, by path inside its folder. None when the log knows no thread or seat of that name."""
    from .cards import cards_from
    from .handoff import fold
    from .inbox import unread
    from .threads import threads_from

    card = (threads_from(events).get(name) or {}).get("card")
    seats = members(events, name)
    names = set(seats) | {name}
    mail = _mail(events, names)
    if card is None and not seats and not mail:
        return None
    card = card or {}
    seat_cards = cards_from(events)
    grants = _grants(events)
    mine, lost, others, taken = [], [], [], []
    for g in grants:  # first come, first served: a claim an earlier claim already covers is behind it
        first = next((h for h in taken if _covers(h["path"], g["path"])), None)
        ours = g["by"] in names
        if first is None or (first["by"] in names) == ours:
            (mine if ours else others).append(g)
        elif ours:
            lost.append(g)  # the earlier seat's `!` line covers it
        taken.append(g)
    said = str(card.get("touches") or "")
    aside = [clean_line(m, 120) for m in _ASIDE.findall(said)]  # words in brackets are a remark, such as "(not docs/spec/)", and never a path
    touches = [clean_line(p, 512) for p in _ASIDE.sub(" ", said).replace(",", " ").split() if "(" not in p and ")" not in p]
    near = [g for g in others if g["by"] not in names and any(overlap_scope(g["path"], p, tails=False) for p in touches + [m["path"] for m in mine + lost])]

    # scope
    scope = [f"# The paths this thread may write (+) and the paths another seat holds (!), as of seq {int(events[-1].get('seq') or 0) if events else 0}. The longest rule that covers a path decides.",
             "# Columns, tab-separated: sign, path, source, seat, seq of the record, the seat's words."]
    scope += [f"+\t{g['path']}\tclaim\t{g['by']}\t{g['seq']}\t{g['note']}" for g in mine]
    scope += [f"+\t{p}\ttouches\t{name}\t\t" for p in touches]
    if aside:
        scope.insert(2, f"# The thread's note also says, and no line below covers it: {' '.join(aside)}")
    scope += [f"!\t{g['path']}\tclaim\t{g['by']}\t{g['seq']}\t{g['note']}" for g in others]  # every one: a missing ! line would read as a yes

    # inbox and read
    unopened = {row["id"] for who in names for row in unread(events, who)}
    files: dict[str, str] = {}
    waiting = [m for m in mail if m["id"] in unopened]
    opened = [m for m in mail if m["id"] not in unopened]
    for folder, rows in (("inbox", waiting[-UNREAD_MOST:]), ("read", opened[-READ_MOST:])):
        for m in rows:
            files[f"{folder}/{m['seq']:08d}-{_safe(m['id'], 16)}-from-{_safe(m['from'], 32)}.md"] = _mail_file(fleet, m)

    # sessions
    harness = {str(ev.get("agent")): clean_line((ev.get("body") or {}).get("harness") or "", 32) for ev in events if ev.get("kind") == "seat.join" and isinstance(ev.get("body"), dict)}
    seen: dict[str, dict[str, Any]] = {}
    for ev in events:
        if ev.get("agent") in names and isinstance(ev.get("trace"), str) and ev["trace"]:
            s = seen.setdefault(ev["trace"], {"seat": str(ev["agent"]), "first": int(ev.get("seq") or 0), "first_t": clean_line(ev.get("t") or "", 40), "n": 0})
            s.update(last=int(ev.get("seq") or 0), last_t=clean_line(ev.get("t") or "", 40), n=s["n"] + 1)
    for trace, s in seen.items():
        files[f"sessions/{_safe(trace, 80)}.md"] = "\n".join([f"session: {clean_line(trace, 120)}", f"seat: {clean_line(s['seat'], 64)}", f"harness: {harness.get(s['seat']) or 'unknown'}",
                                                             f"first record: seq {s['first']} at {s['first_t']}", f"last record: seq {s['last']} at {s['last_t']}", f"records: {s['n']}"]) + "\n"

    # brief.md: every part has its own share of the budget, so a long task never pushes the direction off the page
    state = fold(events)
    now = stamp(events, name, names)
    tip = now["at_ms"]
    as_of = f"seq {now['seq']}" + (f", {_day(tip)} {datetime.fromtimestamp(tip / 1000, timezone.utc):%H:%M} UTC" if tip is not None else "")
    if now["last_seq"] is None:
        moved = "No seat of this thread has written a record."
    elif now["idle_s"] is None:
        moved = f"This thread's last record is seq {now['last_seq']}."
    elif now["idle_s"] * 1000 >= IDLE_CAUTION_MS:
        moved = f"Idle for {_span(now['idle_s'] * 1000)}: this thread's last record is seq {now['last_seq']} on {_day(now['last_ms'])}. Check that the task still stands before you act on it: tz brief."
    else:
        moved = f"This thread's last record is seq {now['last_seq']}" + (f", {_span(now['idle_s'] * 1000)} earlier." if now["idle_s"] >= 60 else ", the same minute.")
    title = _clip(card.get("title") or next((seat_cards[s].get("thread") for s in seats if seat_cards.get(s, {}).get("thread")), "") or name, 100)
    task = [f"- {k}: {_clip(card[k], 150)}" for k in ("plan", "branch", "touches", "pr", "where") if card.get(k)]
    for s in seats[:3]:
        c = seat_cards.get(s, {})
        task.append(_clip(f"- seat {s}" + (f" ({harness[s]})" if harness.get(s) else "") + (f": {_clip(c['plan'], 110)}" if c.get("plan") else "")
                          + "".join(f", {k} {_clip(c[k], 40)}" for k in ("worktree", "branch") if c.get(k)), 230))
    if len(seats) > 3:
        task.append(f"- {len(seats) - 3} more seats: tz agents")
    task = task or [f"- no card yet. Its seat sets one: tz me thread=\"{name}\" plan=\"...\""]
    way = []
    if d := state.get("direction"):
        way.append(f"{_clip(d.get('text'), 330)} (by {_clip(d.get('by'), 32)}, seq {d.get('seq')}{_when(_ms(d.get('t')), tip)})")
    contracts = sorted(_latest(events, "contract/").items(), key=lambda kv: -kv[1]["seq"])
    way += [f"- {_clip(k, 40)} (by {_clip(v['by'], 32)}, seq {v['seq']}{_when(v['ms'], tip)}): {_clip(v['text'], 130)}" for k, v in contracts[:2]]
    if len(contracts) > 2:
        way.append(f"- {len(contracts) - 2} older: tz get contract/")
    way = way or ["None set. tz steer sets one."]
    close = [_clip(f"- {g['by']} holds {_clip(g['path'], 70)}" + (f": {_clip(g['note'], 40)}" if g["note"] else "") + f" (seq {g['seq']}{_when(g['ms'], tip)})", 180) for g in near[:3]]
    if len(near) > 3:
        close.append(f"- {len(near) - 3} more: the ! lines in scope")
    close = close + ["Ask before you edit one: tz ask <seat> \"...\""] if close else ["Nobody else holds a file this thread touches."]
    nxt = ["- state.md: what is done, what was handed back, what is held, which asks are owed", f"- inbox/: {len(waiting)} message{'' if len(waiting) == 1 else 's'} not opened yet. tz recv opens one and tells its sender",
           "- scope: the paths this thread may write (+) and the paths another seat holds (!)"]
    head = (f"# {title}\n\nThread `{name}` of fleet `{fleet}`. tz writes this folder from the fleet log. A change made here reaches nobody.\n\n"
            f"As of the log's last record, {as_of}. {moved} Every age here counts back from that record, not from now.\n")
    files["brief.md"] = _page(head, [("Task", task, 780, f"tz get thread/{name}, tz agents"), ("Direction", way, 760, "tz brief"),
                                     ("Near", close, 520, "scope"), ("Read next", nxt, 320, "the files beside this one")], BRIEF_MOST, "tz brief")

    # state.md
    done = sorted(((k, v) for k, v in _latest(events, "done/").items() if k[5:] in names), key=lambda kv: -kv[1]["seq"])
    did = []
    for key, v in done[:2]:
        try:
            rec = json.loads(v["text"]) if isinstance(v["text"], str) else v["text"]
        except ValueError:
            rec = None
        rec = rec if isinstance(rec, dict) else {"summary": v["text"]}
        paths = [p for p in rec.get("paths") or [] if isinstance(p, str)]
        did.append(f"- {_clip(rec.get('summary'), 80)}" + (f" ({_clip(paths[0], 40)}{f' and {len(paths) - 1} more' if len(paths) > 1 else ''})" if paths else "")
                   + (f" at {_clip(rec['sha'], 12, '')}" if isinstance(rec.get("sha"), str) and rec["sha"].strip() else "") + f". {_clip(key[5:], 32)}, seq {v['seq']}{_when(v['ms'], tip)}, {_clip(f'tz://{fleet}/claim/' + v['id'], 70)}")
    if len(done) > 2:
        did.append(f"- {len(done) - 2} more: tz get done/")
    notes = sorted(((k, v) for p in ("handback/", "handoff/", "status/") for k, v in _latest(events, p).items()
                    if k.split("/", 1)[1] in names or (p != "status/" and v["by"] in names)), key=lambda kv: -kv[1]["seq"])  # a seat may name its handback after the work
    back = [f"- {_clip(k, 40)} (by {_clip(v['by'], 32)}, seq {v['seq']}{_when(v['ms'], tip)}): {_clip(v['text'] if isinstance(v['text'], str) else json.dumps(v['text'], ensure_ascii=False, sort_keys=True), 100)}" for k, v in notes[:2]]
    if len(notes) > 2:
        back.append(f"- {len(notes) - 2} more: tz get handback/ and tz get handoff/")
    holds = [_clip(f"- {_clip(g['path'], 60)} ({g['by']}, seq {g['seq']}{_when(g['ms'], tip)})", 130) for g in mine[-2:]]
    if len(mine) > 2:
        holds.append(f"- {len(mine) - 2} more: the + lines in scope")
    answered = {str(ev["body"]["re"]).rsplit("/", 1)[-1] for ev in events if ev.get("kind") == "msg" and ev.get("agent") in names and isinstance(ev.get("body"), dict) and isinstance(ev["body"].get("re"), str)}
    asks = [m for m in mail if m["ask"] and m["id"] not in answered]
    owed = [f"- {_clip(m['id'], 16)} from {_clip(m['from'], 32)} (seq {m['seq']}{_when(m['ms'], tip)}): {_clip(m['body'] if isinstance(m['body'], str) else '', 70)}" for m in asks[-1:]]
    if len(asks) > 1:
        owed.append(f"- {len(asks) - 1} older: tz brief")
    files["state.md"] = _page(f"# State of {name}\n\nAs of the log's last record, {as_of}.\n", [("Done", did or ["Nothing recorded yet."], 490, "tz get done/"),
                              ("Handed back", back or ["Nothing yet."], 360, "tz get handback/ and tz get handoff/"), ("Holding", holds or ["No file."], 270, "scope"),
                              ("Owed answers", owed or ["None."], 220, "tz brief")], STATE_MOST, "tz brief")
    files["scope"] = "\n".join(scope) + "\n"
    return files


def manifest(files: dict[str, str], name: str, fleet: str, tip: int, seats: list[str], now: dict[str, Any] | None = None) -> str:
    """`now` is `stamp()`'s answer: with it the folder also says when the log's last record and the thread's last record were written."""
    when = {"at": now["at"], "last_seq": now["last_seq"], "last_at": now["last_at"], "idle_s": now["idle_s"]} if now else {}
    return json.dumps({"fleet": fleet, "thread": name, "seq": tip, "seats": seats, "files": sorted(files)} | when, indent=1, sort_keys=True) + "\n"


def _owner(folder: str) -> dict[str, Any] | None:
    try:
        with open(os.path.join(folder, MANIFEST), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def sync(folder: str, files: dict[str, str], name: str, fleet: str, tip: int, seats: list[str], now: dict[str, Any] | None = None) -> str | None:
    """Make `folder` hold exactly `files` and the manifest. Returns why not, or None when it is done.

    It writes only into a folder that is new, empty or already this thread's, and removes only files an earlier
    render of this thread wrote. A file someone else put there stays."""
    from .handoff import _atomic

    try:
        mode = os.lstat(folder).st_mode
    except FileNotFoundError:
        mode = None
    if mode is not None and not stat.S_ISDIR(mode):
        return f"{folder} is not a folder"
    old = _owner(folder) if mode is not None else None
    if mode is not None and old is None and os.listdir(folder):
        return f"{folder} holds files tz did not write"
    if old is not None and (old.get("fleet"), old.get("thread")) != (fleet, name):
        return f"{folder} is the folder of thread {clean_line(old.get('thread'), 64)} in fleet {clean_line(old.get('fleet'), 64)}"
    for sub in ("", "inbox", "read"):  # an empty inbox is an answer too
        os.makedirs(os.path.join(folder, sub), exist_ok=True)
    for rel in sorted(set(old.get("files") or []) - set(files) if old else ()):
        path = os.path.join(folder, *str(rel).split("/"))
        if isinstance(rel, str) and ".." not in rel.split("/") and not os.path.isabs(rel) and os.path.isfile(path) and not os.path.islink(path):
            os.unlink(path)
    for rel, text in sorted(files.items()):
        path = os.path.join(folder, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            with open(path, encoding="utf-8", newline="") as f:
                if f.read() == text:
                    continue
        except (OSError, ValueError):
            pass
        _atomic(path, text)
    _atomic(os.path.join(folder, MANIFEST), manifest(files, name, fleet, tip, seats, now))
    return None


def run_folder(fleet: str | None, home: str | None, name: str, *, into: str | None = None, json_out: bool = False, out: TextIO | None = None) -> int:
    """`tz thread folder NAME [--out DIR]`. Exit 0 written, 1 no such thread, 2 the folder is not ours to write."""
    from ..core.log import read_log
    from ..daemon.autostart import resolve_repo_fleet
    from ..daemon.paths import fleet_dir, fleet_log_path
    from .handoff import MIRROR_DIR, _atomic, roots_of, workspace_root
    from .output import fail, next_step

    w = out or sys.stdout
    fname = fleet or resolve_repo_fleet()[0]
    path = fleet_log_path(fname, home)
    events = read_log(path)[0] if os.path.isfile(path) else []
    files = render(events, name, fname)
    if files is None:
        print(f"No thread or seat named {clean_line(name)} in fleet {fname}. See the names: tz thread, tz agents", file=w)
        return 1
    if into:
        folder = os.path.abspath(into)
    else:
        root = workspace_root(known=roots_of(fleet_dir(fname, home)))[0]
        mirror = os.path.join(root, MIRROR_DIR)
        if os.path.islink(mirror) or (os.path.lexists(mirror) and not os.path.isdir(mirror)):
            return fail("thread", f"{mirror} is not a folder tz may write in", f"tz thread folder {name} --out <folder>", out)
        if not os.path.isdir(mirror):
            os.mkdir(mirror)
            _atomic(os.path.join(mirror, ".gitignore"), "*\n")
        elif not os.path.isfile(os.path.join(mirror, "brief.json")) and set(os.listdir(mirror)) - {".gitignore", ".lock", FOLDER}:
            return fail("thread", f"{mirror} was here first and holds files tz did not write", f"tz thread folder {name} --out <folder>", out)
        folder = os.path.join(mirror, FOLDER, name)
    tip = int(events[-1]["seq"]) if events else 0
    seats = members(events, name)
    now = stamp(events, name, set(seats) | {name})
    try:
        why = sync(folder, files, name, fname, tip, seats, now)
    except OSError as err:
        why = str(err)
    if why:
        return fail("thread", why, f"tz thread folder {name} --out <an empty folder>", out)
    unopened = sum(1 for rel in files if rel.startswith("inbox/"))
    if json_out:
        print(safe_json({"fleet": fname, "thread": name, "folder": folder, "seq": tip, "seats": seats, "files": sorted(files), "unopened": unopened,
                         "at": now["at"], "last_seq": now["last_seq"], "last_at": now["last_at"], "idle_s": now["idle_s"]}), file=w)
        return 0
    print(f"ok thread folder {folder} seq={tip} files={len(files)} unopened={unopened}", file=w)
    next_step("tz recv" if unopened else f"tz thread folder {name}   (again, after the log changes)")
    return 0

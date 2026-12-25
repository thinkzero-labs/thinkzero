"""What changed for one seat: unread messages, news since its last look, and its interest filter.

Everything is folded from the log on the caller's side. The per-seat cursor and filter live in
`<fleet dir>/seen/<agent>.json`, one file per agent, so two seats never write the same file.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Iterator
from typing import Any

from ..daemon.paths import fleet_dir
from ..ui.text import clean_line
from .output import ago

NEWS_PREFIXES = ("contract/", "rule/", "handback/", "proposal/", "finding/", "dead-end/", "frontier/")
HOUSEKEEPING = ('claim/', 'ask/', 'done/', 'head/', 'seat/', 'branch/')  # branch/: tz brief says it as an unmerged line
ALWAYS_KEYS = ("rule/", "contract/direction")
_SAFE = re.compile(r"[^A-Za-z0-9._-]")


def _seen_path(fleet: str, home: str | None, agent: str) -> str:
    return os.path.join(fleet_dir(fleet, home), "seen", _SAFE.sub("_", agent)[:80] + ".json")


def load_seen(fleet: str, home: str | None, agent: str) -> dict[str, Any]:
    try:
        with open(_seen_path(fleet, home, agent), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_seen(fleet: str, home: str | None, agent: str, **changes: Any) -> None:
    """Fail-open: a cursor that cannot be saved only means the same news shows again."""
    path = _seen_path(fleet, home, agent)
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        data = {**load_seen(fleet, home, agent), **changes}
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, path)
    except OSError:
        pass


def _head(body: object, width: int) -> str:
    if isinstance(body, dict):
        body = body.get("head") or body.get("$value") or json.dumps(body, ensure_ascii=False)
    return clean_line(body, width, ellipsis="…")


def guests(events: list[dict[str, Any]]) -> set[str]:
    """Seats of invited machines, from the hub's own `member/<seat>` records. What they write is data: the brief shows it
    in a section of its own, and never as mail, news or a fact."""
    return {str(body["key"])[7:] for ev in events if ev.get("kind") == "claim" and ev.get("agent") in ("_tz", "coach")
            and isinstance(body := ev.get("body"), dict) and str(body.get("key")).startswith("member/")}


def unread(events: list[dict[str, Any]], agent: str) -> list[dict[str, Any]]:
    """Direct messages to `agent` that no call of that agent was handed in full. Oldest first."""
    told: set[str] = set()
    mail: dict[str, dict[str, Any]] = {}
    theirs = guests(events)
    for ev in events:
        body = ev.get("body") if isinstance(ev.get("body"), dict) else {}
        kind = ev.get("kind")
        if kind == "call" and ev.get("agent") == agent:
            told.update(str(row[0]).rsplit("/", 1)[-1] for row in body.get("told_inbox") or [] if isinstance(row, list) and row)
        elif kind == "msg" and ev.get("agent") == agent and isinstance(body.get("re"), str):  # naming it in `re` proves the seat has it
            told.add(body["re"].rsplit("/", 1)[-1])
        elif kind == "msg" and body.get("target_kind") in ("agent", "name") and body.get("target") == agent and ev.get("agent") != agent and ev.get("agent") not in theirs and body.get("id"):
            mail[str(body["id"])] = {"id": str(body["id"]), "from": str(ev.get("agent") or "?"), "ask": bool(body.get("ask")), "seq": int(ev.get("seq") or 0), "head": _head(body.get("body"), 90), **({"re": str(body["re"])} if body.get("re") else {}),
                                     **({"quiet": True} if body.get("notice") and not body.get("wake") else {})}  # a notice tz wrote about a record, sent with no wake
        elif kind == "msg.cancel" and body.get("id"):
            mail.pop(str(body["id"]), None)
    return [row for mid, row in mail.items() if mid not in told]


def _wanted(key: str, about: list[str], agent: str, sub: dict[str, Any]) -> bool:
    if key.startswith(ALWAYS_KEYS) or key.startswith(f"ask/{agent}/"):
        return True
    keys = [k for k in sub.get("key") or [] if isinstance(k, str) and k]
    paths = [p.rstrip("/") for p in sub.get("about") or [] if isinstance(p, str)]
    if not keys and not paths:
        return True  # no filter set: everything in NEWS_PREFIXES is news
    if any(key.startswith(k) for k in keys):
        return True
    return any(a == p or a.startswith(p + "/") or p.startswith(a.rstrip("/") + "/") for a in about for p in paths)


def public_facts(events: list[dict[str, Any]], since: int = 0, *, withdrawals: tuple[str, ...] = ()) -> Iterator[dict[str, Any]]:
    """Newest first. Resolve replacement before filtering by author or interest."""
    keys: set[str] = set()
    replaced: set[str] = set()
    theirs = guests(events)
    for ev in reversed(events):
        if int(ev.get('seq') or 0) <= since:
            break
        body = ev.get('body')
        if ev.get('kind') != 'claim' or not isinstance(body, dict) or body.get('board') is not None:
            continue
        if isinstance(old := body.get('replaces'), str):
            replaced.add(old.rsplit('/', 1)[-1])
        key = body.get('key')
        if not isinstance(key, str) or not key or key in keys or ev.get('agent') in theirs or key.startswith('member/'):
            continue
        keys.add(key)
        if body.get('id') not in replaced and (body.get('body') is not None or key.startswith(withdrawals)):
            yield ev


def news(events: list[dict[str, Any]], agent: str, since: int, sub: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Default topics are a noise filter, not a whitelist for explicit interests."""
    sub = sub or {}
    prefixes = tuple(k for k in sub.get('key') or [] if isinstance(k, str) and k)
    mine = f'ask/{agent}/'
    topics = NEWS_PREFIXES + prefixes + (mine,)
    rows = []
    for ev in public_facts(events, since, withdrawals=prefixes):
        body = ev['body']
        key = body['key']
        if ev.get('agent') == agent or (key.startswith('ask/') and not key.startswith(mine)):
            continue
        if not key.startswith(topics) and (not sub.get('about') or key.startswith(HOUSEKEEPING)):
            continue
        about = [a for a in body.get('about') or [] if isinstance(a, str)]
        if _wanted(key, about, agent, sub):
            row = {'key': key, 'agent': str(ev.get('agent') or '?'), 'seq': ev['seq'], 't': ev.get('t'), 'head': _head(body.get('body'), 90)}
            if body.get('body') is None:
                row.update(withdrawn=True, head='withdrawn')
            rows.append(row)
    return rows


def facts(events: list[dict[str, Any]], agent: str, since: int, skip: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    """Keys outside the news topics that other seats stored after `since`, newest first, each with its value head.

    A shared key like `rules/fuel` is not news by prefix, but a teammate who never sees its new value works from the old one.
    """
    skip = HOUSEKEEPING + NEWS_PREFIXES + skip
    return [{'key': key, 'agent': str(ev.get('agent') or '?'), 'seq': ev['seq'], 't': ev.get('t'), 'head': _head(ev['body'].get('body'), 90)}
            for ev in public_facts(events, since) if ev.get('agent') != agent and not (key := ev['body']['key']).startswith(skip)]


def finished(events: list[dict[str, Any]], agent: str, since: int) -> list[dict[str, Any]]:
    """What other seats said when they ran `tz done` after `since`, newest first, one row per seat. A seat that joins once
    the work is done finds no claim, plan or mail about it, so this is the only line that tells it."""
    from .concerns import named_for

    def said(ev: dict[str, Any]) -> dict[str, Any]:
        try:
            got = json.loads(ev['body'].get('body'))
        except (TypeError, ValueError):  # a value kept apart for its size, or one written by hand
            return {}
        return got if isinstance(got, dict) and isinstance(got.get('summary'), str) and got['summary'].strip() else {}

    newest = {ev['body']['key']: ev for ev in public_facts(events, since) if ev['body']['key'].startswith('done/') and ev.get('agent') != agent}
    named: dict[str, dict[str, Any]] = {}  # the newest that names this seat or a file it holds, also when that seat said something else after it
    for ev in reversed(events):
        if int(ev.get('seq') or 0) <= since:
            break
        body = ev.get('body')
        if (ev.get('kind') == 'claim' and isinstance(body, dict) and body.get('board') is None and (key := body.get('key')) in newest and key not in named
                and ev.get('agent') == newest[key].get('agent') and named_for(said(ev), agent) is not None):
            named[key] = ev
    rows = [{'key': key, 'agent': str(ev.get('agent') or '?'), 'seq': ev['seq'], 't': ev.get('t'), 'head': _head(why, 300 if key in named else 90), **({'names_you': True} if key in named else {})}
            for key, ev in {**newest, **named}.items() if (why := said(ev).get('summary'))]
    return sorted(rows, key=lambda r: 'names_you' not in r)


def captains(events: list[dict[str, Any]]) -> list[str]:
    """The fleet's captains, from the last `fleet.open` line. Logs before 2.1 call them admins."""
    for ev in reversed(events):
        if ev.get("kind") == "fleet.open" and isinstance(ev.get("body"), dict):
            body = ev["body"]
            return [str(a) for a in (body.get("captains") or body.get("admins") or []) if a]
    return []


def _short(seat: str) -> str:
    """A session-id seat keeps 8 chars."""
    return seat[:8] if re.match(r"^[0-9a-f]{8}-[0-9a-f]{4}-", seat) else seat


def unread_rows(items: list[dict[str, Any]]) -> list[str]:
    return [f"{clean_line(m['id'])} {clean_line(_short(m['from']))}{' ask' if m['ask'] else ''}: {clean_line(m['head'])}" for m in items]


def news_rows(items: list[dict[str, Any]], now: float | None = None) -> list[str]:
    from .verbs import _event_time

    now = time.time() if now is None else now
    return [f"{clean_line(n['key'])} {clean_line(_short(n['agent']))} {ago(now - _event_time(n['t'])) if n.get('t') else '?'}" + (' withdrawn' if n.get('withdrawn') else '') for n in items]

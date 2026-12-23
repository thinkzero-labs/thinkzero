"""`tz query "SQL"`: ask the fleet log anything, in SQL.

One table, `log`, with one row per record of the log as it was written. Nothing here knows what seats write: whatever is
in the log can be asked for the day it is written. That includes mail between other seats, which `tz find` does not show:
the log is one file, and anyone who can run this can read it.

A second table, `prompts`, holds what the person typed to agents while `tz prompts` is on. That is a file beside the log
on this machine, so the table is empty anywhere else.

The only limits are the ones that protect the machine: the table is a copy in memory and takes nothing but a select, a
query stops after 5 seconds, one value may not pass 50 MB, and the output is cut with a line that says how to get more.
It reads the log file and never the daemon, so it works with the daemon down and inside a sandbox.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Any, TextIO

COLUMNS = ("seq", "t", "kind", "agent", "task", "session", "key", "body")
PROMPTS = ("id", "t", "session", "seat", "harness", "git_commit", "text")  # a saved message's own fields. `commit` is a word of SQL
SINCE = "14d"
ROWS, ROWS_MOST = 50, 10_000
BYTES, BYTES_MOST = 8_000, 1_000_000
SECONDS = 5.0
VALUE_MOST = 50_000_000  # bytes in one value a query builds. No record is near it
HIDDEN = ("token_hash", "salt")  # what a seat signs in with: never in the table
_READS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
_SPAN = re.compile(r"^(\d+)([mhd])$")
SHAPE = "tz query"
BODY = "tz query \"select body from log where kind='msg' order by seq desc limit 1\""
WORD = "tz query --bytes 40000 \"select seq, agent, session, body from log where kind in ('msg','claim') and body like '%release%' order by seq desc limit 10\""
FIELD = "tz query \"select seq, agent, json_extract(body,'$.target') from log where kind='msg' order by seq desc limit 5\""


def cutoff(since: str, now: datetime | None = None) -> str:
    """The earliest `t` to load: '' for all, else an ISO time in UTC. Takes 14d, 36h, 90m, all, or an ISO time."""
    since = (since or SINCE).strip()
    if since == "all":
        return ""
    if m := _SPAN.match(since):
        gap = timedelta(**{{"m": "minutes", "h": "hours", "d": "days"}[m[2]]: int(m[1])})
        return ((now or datetime.now(timezone.utc)) - gap).strftime("%Y-%m-%dT%H:%M:%S")
    t = datetime.fromisoformat(since.replace("Z", "+00:00"))
    return (t if t.tzinfo else t.astimezone()).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def load(path: str, since: str = "", prompts: list[dict[str, Any]] | None = None) -> tuple[sqlite3.Connection, dict[str, dict[str, Any]]]:
    """The log from `since` on as a table in memory, and for each kind its count and the fields its bodies carry.

    `prompts` is the person's saved messages, which go in a table of their own from `since` on."""
    db = sqlite3.connect(":memory:")
    db.execute(f"create table log({', '.join(COLUMNS)})")
    db.execute(f"create table prompts({', '.join(PROMPTS)})")
    db.executemany(f"insert into prompts values({', '.join('?' * len(PROMPTS))})",
                   [tuple(m.get("commit" if c == "git_commit" else c) for c in PROMPTS) for m in prompts or [] if str(m.get("t") or "") >= since])
    rows: list[tuple[Any, ...]] = []
    kinds: dict[str, dict[str, Any]] = {}
    floor = since.encode()
    with open(path, "rb") as f:
        for raw in f:
            if floor and 0 <= (i := raw.find(b'"t":"', 0, 96)) and raw[i + 5 : i + 5 + len(floor)] < floor:
                continue  # older than asked for, told from the head of the line
            try:
                ev = json.loads(raw)
                body = ev.get("body")
                if since and str(ev.get("t") or "") < since:
                    continue
            except (ValueError, AttributeError):
                continue  # a line still being written, or not a record
            seen = kinds.setdefault(str(ev.get("kind")), {"n": 0, "fields": {}})
            seen["n"] += 1
            key = None
            if isinstance(body, dict):
                for name in HIDDEN:
                    if name in body:
                        body[name] = "[hidden]"
                for name in body:
                    seen["fields"][name] = seen["fields"].get(name, 0) + 1
                key = body.get("key") if isinstance(body.get("key"), str) else None
            rows.append((ev.get("seq"), ev.get("t"), ev.get("kind"), ev.get("agent"), ev.get("task"), ev.get("trace"), key,
                         None if body is None else json.dumps(body, ensure_ascii=False, separators=(",", ":"))))
    db.executemany(f"insert into log values({', '.join('?' * len(COLUMNS))})", rows)
    return db, kinds


def run(db: sqlite3.Connection, sql: str, seconds: float = SECONDS) -> sqlite3.Cursor:
    """One select over the table. Anything that would change it, or reach outside it, is refused by SQLite itself."""
    db.set_authorizer(lambda action, *_rest: sqlite3.SQLITE_OK if action in _READS else sqlite3.SQLITE_DENY)
    db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, VALUE_MOST)  # the clock is read between steps, so one step must not be able to build a gigabyte
    end = time.monotonic() + seconds
    db.set_progress_handler(lambda: 1 if time.monotonic() > end else 0, 10_000)
    return db.execute(sql)


def _cell(value: Any) -> str:
    """One value on a line of the table: any seat wrote it, so no control character of theirs reaches the reader's terminal."""
    from ..ui.text import clean_line

    return "" if value is None else clean_line(value) if isinstance(value, (str, bytes)) else str(value)


def _names(cur: sqlite3.Cursor) -> list[str]:
    """The column names, each once: a second `t` is `t_2`, so a join of two tables loses no column as JSON."""
    out: list[str] = []
    for d in cur.description:
        name, n = _cell(d[0]), 2
        while name in out:
            name, n = f"{_cell(d[0])}_{n}", n + 1
        out.append(name)
    return out


def shape(kinds: dict[str, dict[str, Any]], since: str, out: TextIO, prompts: int = 0) -> None:
    """What there is to ask about, read off the log itself: the columns, the kinds, and the fields each kind's body carries."""
    n = sum(k["n"] for k in kinds.values())
    print(f"table log: {n} records, {'the whole log' if not since else 'since ' + since + 'Z'} (--since 14d, 36h, all, or a time)", file=out)
    print("columns: seq, t (UTC text, as in t > '2026-12-22T09:20'), kind, agent, task, session (the harness session that wrote it), key (the body's key, when it has one), body (JSON text)", file=out)
    for kind, seen in sorted(kinds.items(), key=lambda kv: -kv[1]["n"]):
        fields = ", ".join(sorted(seen["fields"], key=lambda name: (-seen["fields"][name], name))[:16])
        print(f"{kind} {seen['n']}" + (f": {fields}" if fields else ""), file=out)
    print(f"see a body: {BODY}", file=out)
    print(f"whole texts with a word: {WORD}", file=out)
    print(f"one field:  {FIELD}", file=out)
    print(f"table prompts: {prompts} message{'' if prompts == 1 else 's'} the person typed to agents, saved on this machine only (tz prompts)", file=out)
    print(f"columns: {', '.join(PROMPTS)}", file=out)


def run_query(args: Any, out: TextIO | None = None) -> int:
    from ..daemon.autostart import resolve_repo_fleet
    from ..daemon.paths import fleet_log_path
    from .output import fail

    out = out or sys.stdout
    try:
        name = resolve_repo_fleet(None, fleet=args.fleet)[0]
    except Exception as err:
        return fail("query", err, "tz doctor")
    path = fleet_log_path(name, args.home)
    if not os.path.isfile(path):
        return fail("query", f"fleet {name} has no log on this machine", "tz doctor")
    try:
        since = cutoff(args.since)
    except (ValueError, OverflowError):
        return fail("query", "--since takes 14d, 36h, 90m, all, or a time like 2026-12-22T05:00", "tz query --since all \"select count(*) from log\"")
    if not 1 <= args.limit <= ROWS_MOST or not 1 <= args.bytes <= BYTES_MOST:
        return fail("query", f"--limit takes 1 to {ROWS_MOST} and --bytes 1 to {BYTES_MOST}", "tz query \"select kind, count(*) from log group by 1\"")
    from . import prompts
    from .client import held_ticket, is_joined

    # The person's own seats read what they typed, while saving is on. A seat that came in with a code does not: those
    # words were not said to it. The same rule as `tz find`.
    db, kinds = load(path, since, prompts.saved(name, args.home) if prompts.enabled(name, args.home) and not is_joined(held_ticket(name)) else [])
    try:
        return _answer(db, kinds, since, args, out)
    finally:
        db.close()


def _answer(db: sqlite3.Connection, kinds: dict[str, dict[str, Any]], since: str, args: Any, out: TextIO) -> int:
    from ..ui.text import safe_json
    from .output import fail

    sql = " ".join(args.sql).strip()
    if not sql:
        shape(kinds, since, out, db.execute("select count(*) from prompts").fetchone()[0])
        return 0
    try:
        cur = run(db, sql)
        if cur.description is None:
            return fail("query", "that is not a select. The log is read-only here", SHAPE)
        names = _names(cur)
        if not args.jsonl:
            print("\t".join(names), file=out)
        shown = size = 0
        more = False
        for row in cur:
            line = safe_json({n: v.decode("utf-8", "replace") if isinstance(v, bytes) else v for n, v in zip(names, row)}) if args.jsonl else "\t".join(_cell(v) for v in row)
            if shown >= args.limit or (shown and size + len(line) > args.bytes):
                more = True
                break
            if size + len(line) > args.bytes:  # one row larger than the whole budget: show its start, as a line a parser can still read
                line, more = safe_json({"cut": f"this row is {len(line)} bytes, over --bytes {args.bytes}", "start": line[: args.bytes]}) if args.jsonl else line[: args.bytes] + "…", True
            print(line, file=out)
            shown, size = shown + 1, size + len(line) + 1
            if more:
                break
    except sqlite3.OperationalError as err:
        why = str(err)
        if "interrupted" in why:
            return fail("query", f"stopped after {SECONDS:.0f} seconds. Narrow it: a where on seq, t or kind, or a limit", SHAPE)
        return fail("query", why, f"{SHAPE} (no SQL) shows the columns, the kinds and their fields")
    except (sqlite3.Warning, sqlite3.ProgrammingError) as err:
        return fail("query", err, "tz query \"select ...\" with one select in it")
    except sqlite3.DatabaseError as err:
        why = str(err)
        if "too big" in why:
            return fail("query", f"one value in that query grew past {VALUE_MOST // 1_000_000} MB. Narrow it", SHAPE)
        return fail("query", "the log is read-only here: only a select runs" if "not authorized" in why or "prohibited" in why else why, SHAPE)
    if more:
        print(f"next: {shown} row{'s' if shown != 1 else ''} shown and more match. See more with --limit {min(ROWS_MOST, max(args.limit * 4, 200))} --bytes {min(BYTES_MOST, args.bytes * 4)}, or narrow the query",
              file=sys.stderr)
    return 0 if shown else 1

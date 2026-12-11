"""Daily UTC observations from a v2 log. Never infer an overwritten edit from a lease."""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime
from statistics import median

from ..core.fleet import State
from ..core.log import read_log


def _day() -> dict:
    return dict(task_warnings=0, lease_warnings=0, confirmed_clobbers=0, asks=0,
                answered=0, median_answer_seconds=None, p90_answer_seconds=None,
                keyed_questions=0, lapsed_at_done=None, findings=0, seat_joins=0)


def daily_stats(path: str) -> list[dict]:
    events, torn = read_log(path)
    if torn:
        raise ValueError(f"{torn} unreadable log row(s); retry on a complete snapshot")
    if not events:
        return []
    days = defaultdict(_day)
    seen = set()
    latencies = defaultdict(list)
    state = State.from_events(events[0]["fleet"], events)
    if state.bad:
        raise ValueError(f"{state.bad} event(s) failed to fold")
    for ev in events:
        row = days[ev["t"][:10]]
        kind, body = ev["kind"], ev["body"]
        if kind == "seat.join":
            row["seat_joins"] += 1
        elif kind == "task.note":
            row["task_warnings"] += len(body.get("overlaps", []))
        elif kind == "claim":
            key, value = body.get("key") or "", body.get("body")
            if value is None:
                continue
            if key.startswith("done/") and isinstance(value, str):
                try:
                    done = json.loads(value)
                except ValueError:
                    done = None
                if isinstance(done, dict) and type(done.get("lapsed_count")) is int:
                    row["lapsed_at_done"] = (row["lapsed_at_done"] or 0) + done["lapsed_count"]
            if not key and isinstance(value, dict) and value.get("observation") == "claim.overlap":
                warnings = value.get("warnings")
                if isinstance(warnings, list):
                    row["lease_warnings"] += len(warnings)
            identity = (body.get("board"), key)
            if identity in seen:
                continue
            seen.add(identity)
            if key.startswith("finding/dogfood-"):
                row["findings"] += 1
                if key.startswith("finding/dogfood-clobber-"):
                    row["confirmed_clobbers"] += 1
            elif key.startswith("ask/"):
                row["keyed_questions"] += 1

    # The product fold pairs explicit replies and oldest-owed direct replies and
    # respects cancellation. A midnight reply belongs to the day its ask opened.
    messages = state.messages.messages
    for ask in messages.values():
        if not ask["ask"]:
            continue
        day = ask["t"][:10]
        days[day]["asks"] += 1
        if reply := ask["answered_by"]:
            end = messages[reply.rsplit("/", 1)[1]]["t"]
            lag = datetime.fromisoformat(end) - datetime.fromisoformat(ask["t"])
            latencies[day].append(max(0.0, lag.total_seconds()))
    for day, samples in latencies.items():
        samples.sort()
        days[day].update(answered=len(samples), median_answer_seconds=median(samples),
                         p90_answer_seconds=samples[(9 * len(samples) - 1) // 10])
    return [{"utc_day": day, **row} for day, row in sorted(days.items())]

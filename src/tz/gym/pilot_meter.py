"""Count disjoint token categories across all sessions of one registered worker."""
import json
import threading

CLAUDE_KEYS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")
CANON_KEYS = ("input", "cache_read", "cache_write", "output")


def _parse_claude_usage(raw):
    if not isinstance(raw, dict) or any(k not in raw for k in (CLAUDE_KEYS[0], CLAUDE_KEYS[-1])):
        raise ValueError("missing input/output metering")
    values = [raw.get(k, 0) for k in CLAUDE_KEYS]
    if any(type(n) is not int or n < 0 for n in values):
        raise ValueError("invalid usage counter")
    return dict(zip(CANON_KEYS, values))


def usage_event(harness, line):
    try:
        obj = json.loads(line)
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    if harness == "claude":
        if obj.get("type") == "result":
            return _parse_claude_usage(obj.get("usage"))
        return None
    if harness == "codex" and obj.get("type") == "turn.completed":
        raw = obj.get("usage")
        keys = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens")
    elif harness == "pi" and obj.get("type") == "message_end":
        message = obj.get("message")
        if not isinstance(message, dict) or message.get("role") != "assistant":
            return None
        raw = message.get("usage")
        keys = ("input", "cacheRead", "cacheWrite", "output")
    else:
        return None
    if not isinstance(raw, dict) or any(k not in raw for k in (keys[0], keys[-1])):
        raise ValueError("missing input/output metering")
    values = [raw.get(k, 0) for k in keys]
    if any(type(n) is not int or n < 0 for n in values):
        raise ValueError("invalid usage counter")
    if harness == "codex":
        # Codex includes cached input in input_tokens and reasoning in output_tokens.
        values[0] -= values[1] + values[2]
        if values[0] < 0:
            raise ValueError("cached usage exceeds total input")
    return dict(zip(CANON_KEYS, values))


def _claude_stream_event(line):
    try:
        obj = json.loads(line)
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    kind = obj.get("type")
    if kind == "result":
        return ("result", None, _parse_claude_usage(obj.get("usage")))
    if kind == "assistant":
        msg = obj.get("message")
        if not isinstance(msg, dict) or "usage" not in msg:
            return None
        mid = msg.get("id")
        if not isinstance(mid, str) or not mid:
            raise ValueError("missing assistant message id")
        return ("assistant", mid, _parse_claude_usage(msg.get("usage")))
    return None


class Meter:
    def __init__(self, harness, limit):
        self.harness = harness
        self.limit = limit
        self.sessions = {}
        self._claude_msgs = {}
        self._claude_final = set()
        self.fault = ""
        self.integrity_fault = ""
        self.cap_crossed_at = None
        self.cap_crossed_session = None
        self.cap_stop_signaled = False
        self.post_crossing_reports = 0
        self.cap_cancelled_by = None
        self.lock = threading.Lock()

    def record_cap_stop(self):
        with self.lock:
            if self.cap_crossed_at is not None and not self.integrity_fault:
                self.cap_stop_signaled = True

    def record_cap_cancel(self, cause_seat):
        with self.lock:
            if self.cap_cancelled_by is None and self.cap_crossed_at is None:
                self.cap_cancelled_by = str(cause_seat)

    def _observe_claude(self, session, totals, event):
        if event is None:
            return
        kind, mid, record = event
        if session in self._claude_final:
            if kind != "result" or record != totals:
                raise ValueError("inconsistent usage after final result")
            return
        if kind == "result":
            if any(record[k] < totals.get(k, 0) for k in CANON_KEYS):
                self.integrity_fault = "final usage below observed usage"
                self.fault = self.integrity_fault
            # Keep the observed lower bound on an inconsistent (invalid) receipt.
            totals.update({k: max(totals.get(k, 0), record[k]) for k in CANON_KEYS})
            self._claude_final.add(session)
            self._claude_msgs.pop(session, None)
            return
        prev = self._claude_msgs.setdefault(session, {}).setdefault(mid, {})
        for key, value in record.items():
            delta = max(0, value - prev.get(key, 0))
            totals[key] = totals.get(key, 0) + delta
            prev[key] = prev.get(key, 0) + delta

    def observe(self, session, line):
        with self.lock:
            totals = self.sessions.setdefault(session, {})
            before = self.total
            already_crossed = self.cap_crossed_at is not None
            try:
                if self.harness == "claude":
                    ev = _claude_stream_event(line)
                    self._observe_claude(session, totals, ev)
                    new_usage = ev is not None and self.total > before
                else:
                    record = usage_event(self.harness, line)
                    new_usage = record is not None and sum(record.values()) > 0
                    if record is not None:
                        for key, value in record.items():
                            totals[key] = totals.get(key, 0) + value
            except ValueError as exc:
                self.integrity_fault = str(exc)
                self.fault = self.integrity_fault
                new_usage = False
            if already_crossed and new_usage:
                self.post_crossing_reports += 1
            if not self.integrity_fault and self.total > self.limit:
                if self.cap_crossed_at is None:
                    self.cap_crossed_at = self.total
                    self.cap_crossed_session = session
                self.fault = "worker token cap exceeded"
            return self.fault

    @property
    def total(self):
        return sum(sum(row.values()) for row in self.sessions.values())

    def receipt(self):
        with self.lock:
            sessions = {sid: row.copy() for sid, row in self.sessions.items()}
            tokens = self.total
            fault = self.integrity_fault or self.fault
            if not fault:
                if not sessions or not all(sum(row.values()) for row in sessions.values()):
                    fault = "missing session usage"
                elif self.harness == "claude" and sessions.keys() != self._claude_final:
                    fault = "incomplete session usage (aborted before result)"
            proved_exhausted = (
                not self.integrity_fault
                and self.cap_crossed_at is not None
                and self.cap_stop_signaled
                and self.post_crossing_reports == 0
                and tokens >= self.cap_crossed_at > self.limit
                and all(sum(row.values()) for row in sessions.values())
                and (self.harness != "claude" or
                     set(sessions) - self._claude_final <= {self.cap_crossed_session})
            )
            out = {"sessions": sessions, "tokens": tokens, "limit": self.limit, "fault": fault}
            if proved_exhausted:
                out["budget_exhausted"] = True
                out["overshoot"] = tokens - self.limit
                out["cap_evidence"] = {
                    "first_crossing_tokens": self.cap_crossed_at,
                    "session": self.cap_crossed_session,
                    "stop_signaled": self.cap_stop_signaled,
                    "post_crossing_reports": self.post_crossing_reports,
                }
            elif self.cap_crossed_at is not None:
                out["cap_evidence"] = {
                    "first_crossing_tokens": self.cap_crossed_at,
                    "session": self.cap_crossed_session,
                    "stop_signaled": self.cap_stop_signaled,
                    "post_crossing_reports": self.post_crossing_reports,
                }
            if self.cap_cancelled_by is not None and not self.integrity_fault and self.cap_crossed_at is None:
                out["cancelled_by_cap"] = self.cap_cancelled_by
            return out


def usd_cents(value):
    """Use exact cents at registration and dispatch, including for a zero cap."""
    from decimal import Decimal, InvalidOperation

    try:
        dollars = Decimal(str(value))
        if not dollars.is_finite() or not 0 <= dollars <= 150:
            raise ValueError
        cents = dollars * 100
        if cents != cents.to_integral_value():
            raise ValueError
        return int(cents)
    except (InvalidOperation, ValueError):
        raise ValueError("max USD must be a finite amount from 0 to 150 in whole cents") from None


def reserve_dispatch(database, registration, trial, cap_cents, guaranteed_cents):
    """Charge a trusted transport's enforceable worst case before starting the arm.

    Reservations survive crashes and are never refunded automatically. All four
    models share this database. Late usage reports cannot establish an upper bound.
    """
    import sqlite3
    from contextlib import closing

    if type(cap_cents) is not int or not 0 <= cap_cents <= 15000:
        raise ValueError("invalid campaign cap")
    if type(guaranteed_cents) is not int or guaranteed_cents < 0:
        raise ValueError("transport cannot guarantee a pre-dispatch USD bound")
    with closing(sqlite3.connect(database, timeout=10)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS campaign (registration TEXT, cap INTEGER)")
        db.execute("CREATE TABLE IF NOT EXISTS reservations (trial INTEGER PRIMARY KEY, cents INTEGER)")
        campaign = db.execute("SELECT registration, cap FROM campaign").fetchone()
        if campaign is None:
            db.execute("INSERT INTO campaign VALUES (?, ?)", (registration, cap_cents))
        elif campaign != (registration, cap_cents):
            raise ValueError("spend ledger belongs to a different campaign or cap")
        used = db.execute("SELECT COALESCE(SUM(cents), 0) FROM reservations").fetchone()[0]
        if used + guaranteed_cents > cap_cents:
            raise ValueError("campaign USD cap would be exceeded")
        if db.execute("SELECT 1 FROM reservations WHERE trial = ?", (trial,)).fetchone():
            raise ValueError("trial already reserved; inspect the original receipt")
        db.execute("INSERT INTO reservations VALUES (?, ?)", (trial, guaranteed_cents))

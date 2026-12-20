"""`tz watch`: ask to be told when something happens. One tz mail when it does.

A subscription is the seat's own key `watch/<seat>/<id>`, JSON `{"when": {...}, "until": ISO}`. The relay
(`tz watch --run`, in watch_relay.py) checks every subscription and sends the seat one message. It records
the end of each in `watch-fired/<seat>/<id>`, so a restart never fires anything twice.

Sources: {"pr": "o/r#n", "is": "merged|closed|open"}, {"pr": "o/r#n", "checks": "done"}, {"key": "handback/"},
{"at": "2026-12-20T09:00"}, {"every": "1h"}. A key set to `cancel` ends it. `"for": "<seat>"` mails that seat
instead: the watch stays the setter's to list and cancel, so a seat hands an asker a watch instead of a promise. This file is the pure part:
parsing, checking a spec and deciding what a subscription needs next. No network, no subprocess.
"""

from __future__ import annotations

import io
import json
import re
import sys
import time
from datetime import datetime, timezone
from typing import Any

from .output import fail, next_step

DAY = 86400
UNITS = {"s": 1, "m": 60, "h": 3600, "d": DAY}
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
PR = re.compile(r"([\w.-]+/[\w.-]+)#(\d+)")
IS = ("merged", "closed", "open")
AT_MARGIN = 3600  # how long past its time an `at` watch may still fire when it was set late or the relay was down
FRESH_S = 900  # a relay that has not marked its status in this long is not running


PR_LINK = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")
PR_REF = re.compile(r"(?<![\w./#-])([A-Za-z0-9][\w.-]*/[\w.-]+)#(\d+)\b")
SET_FOR = "set a watch for you"  # the notice --for sends. tz recv offers no second watch for it
WAITS = re.compile(r"\b(wait\w*|block\w*)\b", re.I)


def pr_in(text: object) -> str:
    """The first GitHub PR a text names, as owner/repo#n: a pull link or owner/repo#n. "" if none."""
    text = str(text or "")
    m = PR_LINK.search(text) or PR_REF.search(text)
    return f"{m[1]}#{m[2]}" if m else ""


def offer(text: object, to: str = "") -> str:
    """The `tz watch` command for the first PR in a text, for a next: line. With `to`, the hand-off form, so the
    seat that would promise "I'll tell you when it merges" gives the asker a watch instead. "" if no PR."""
    ref = pr_in(text)
    if not ref:
        return ""
    n = ref.rsplit("#", 1)[1]
    sid = f"pr{n}-{to}" if to and ID.fullmatch(f"pr{n}-{to}") else f"pr{n}-merged"
    return f"tz watch {sid} --pr {ref} --is merged" + (f" --for {to}" if to else "")


def stamp(text: str) -> float:
    """Seconds since the epoch for an ISO time. A time with no zone is local."""
    t = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    return t.timestamp() if t.tzinfo else t.astimezone().timestamp()


def span(text: object) -> int:
    m = re.fullmatch(r"(\d+)([smhd])", str(text or ""))
    if not m:
        raise ValueError("every takes a number and s, m, h or d, like 1d")
    return int(m[1]) * UNITS[m[2]]


def validate(when: dict[str, Any]) -> None:
    """Raise ValueError, in words, for a source the relay could never check."""
    if "pr" in when:
        if not PR.fullmatch(str(when["pr"])):
            raise ValueError("pr takes owner/repo#number")
        if "is" in when:
            if when["is"] not in IS:
                raise ValueError("is takes merged, closed or open")
        elif when.get("checks") != "done":
            raise ValueError("a pr needs is (merged, closed or open) or checks done")
    elif "key" in when:
        if not isinstance(when["key"], str) or not when["key"]:
            raise ValueError("key takes a key prefix, like handback/")
    elif "at" in when:
        try:
            stamp(when["at"])
        except (ValueError, TypeError):
            raise ValueError("at takes an ISO time, like 2026-12-20T09:00") from None
    elif "every" in when:
        span(when["every"])
    else:
        raise ValueError("unknown source. Use pr, key, at or every")


def describe(when: object) -> str:
    """The source in a few words, for a list. Anything may be in a key another tool wrote, so keep it short."""
    if not isinstance(when, dict):
        return "?"
    if "pr" in when:
        return f"pr {when['pr']} " + (f"is {when['is']}" if "is" in when else "checks done")
    for k in ("key", "at", "every"):
        if k in when:
            return f"{k} {when[k]}"
    return "?"


def is_cancel(body: str) -> bool:
    """`cancel`, or `cancel: <what it watched>` as tz watch --cancel writes it, so a list can still say what it was."""
    body = body.strip()
    return body == "cancel" or body.startswith("cancel:")


def ended(body: str, seq: object, note: dict[str, Any]) -> str:
    """How a subscription already ended, or "" if it is live. The relay's note counts only for this version of the key."""
    if is_cancel(body):
        return "cancelled"
    return str(note.get("end") or "") if note.get("sub") == seq else ""


def build_when(pr: str | None, is_: str | None, checks: bool, key: str | None, at: str | None, every: str | None) -> dict[str, Any]:
    """The when from flags. Exactly one source."""
    picked = {k: v for k, v in (("pr", pr), ("key", key), ("at", at), ("every", every)) if v}
    if len(picked) != 1:
        raise ValueError("name one source: --pr, --key, --at or --every")
    when: dict[str, Any] = dict(picked)
    if pr:
        if bool(is_) == bool(checks):
            raise ValueError("a pr needs --is merged|closed|open or --checks")
        when.update({"is": is_} if is_ else {"checks": "done"})
    elif is_ or checks:
        raise ValueError("--is and --checks go with --pr")
    validate(when)
    return when


def until_text(raw: str, now: float) -> str:
    """`6h` is that long from now. Anything else is an ISO time."""
    if re.fullmatch(r"\d+[smhd]", raw):
        return datetime.fromtimestamp(now + span(raw), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    stamp(raw)
    return raw


def decide(seat: str, author: str, seq: int, body: str, t: float, state: dict[str, Any], now: float) -> tuple[Any, ...]:
    """What one subscription needs on this pass, from its record and the relay's note about it. Pure.

    ("skip",)                    it already ended, or a repeating one has nothing to do yet
    ("end", end, note)           record this end, send nothing: refused, cancelled, invalid or expired
    ("check", spec, state)       look at its source. `state` is the relay's note, reset if the seat wrote a new one
    """
    if state.get("sub") == seq and state.get("end"):
        return ("skip",)
    if state.get("sub") != seq:
        state = {}  # the seat wrote a new subscription under the same id
    if author != seat:
        return ("end", "refused", f"written by {author}, not {seat}")
    body = body.strip()
    if is_cancel(body):
        return ("end", "cancelled", "the seat cancelled it")
    try:
        spec = json.loads(body)
        assert isinstance(spec, dict) and isinstance(spec.get("when"), dict)
        until = stamp(spec["until"]) if spec.get("until") else t + DAY
        if not spec.get("until") and "at" in spec["when"]:
            until = max(until, stamp(spec["when"]["at"]) + AT_MARGIN)  # a time further out than a day is not a day-old subscription
    except Exception:
        return ("end", "invalid", "not JSON with a when object")
    if now >= until:
        return ("end", "expired", "until passed before it fired")
    if "for" in spec and not ID.fullmatch(str(spec["for"])):
        return ("end", "invalid", "for takes a seat name")
    if "for" in spec and "every" in spec["when"]:
        return ("end", "invalid", "for does not go with every")
    try:
        validate(spec["when"])
    except ValueError as err:
        return ("end", "invalid", str(err)[:200])
    return ("check", spec, state)


def run_watch(args: Any) -> int:
    from ..daemon.autostart import resolve_repo_fleet
    from .verbs import _held_agent, run_put

    if args.run:
        from .watch_relay import run_relay

        return run_relay(args.fleet, args.home, every=args.poll, once=args.once, gh=args.gh)
    try:
        name, _root = resolve_repo_fleet(None, fleet=args.fleet)
        me = _held_agent(name, args.home)
    except Exception as err:
        return fail("watch", err, "tz doctor")
    if args.cancel:
        key = f"watch/{me}/{args.cancel}"
        rows = [r for r in _safe_find(name, args.home, key) if r.get("key") == key]
        if not rows:
            return fail("watch", f"you have no watch {args.cancel}", "tz watch")
        body, spec, note = _state(name, args.home, me, rows[0])
        end = ended(body, rows[0].get("seq"), note)
        if end:  # say what happened, so a late cancel is not read as stopping a mail that already went out
            what = f": {str(note.get('note'))[:120]}" if end != "cancelled" and note.get("note") else ""
            print(f"ok watch {args.cancel} already ended, {end}{what}. Nothing to cancel")
            return 0
        buf = io.StringIO()
        what = describe(spec.get("when")) if spec else ""
        if run_put(name, args.home, key, f"cancel: {what}" if what != "?" and what else "cancel", about=[], notify=["none"], hint=False, out=buf):
            return fail("watch", buf.getvalue().strip().removeprefix("tz put: "), "tz watch")
        print(f"ok watch {args.cancel} cancelled")
        return 0
    if not args.id:
        return _list(name, args.home, me)
    if not ID.fullmatch(args.id):
        return fail("watch", f"id {args.id!r} takes letters, digits, . _ - up to 64", "tz watch pr70 --pr o/r#70 --is merged")
    now = time.time()
    try:
        if args.spec:
            spec = json.loads(args.spec)
            if not isinstance(spec, dict):
                raise ValueError("the spec is a JSON object")
            spec = spec if "when" in spec else {"when": spec}
            validate(spec["when"])
            extra = set(spec) - {"when", "until", "wake", "for"}
            if extra:
                raise ValueError(f"unknown field {sorted(extra)[0]}. Use when, until, wake, for")
        else:
            spec = {"when": build_when(args.pr, args.is_, args.checks, args.key, args.at, args.every)}
        if args.until:
            spec["until"] = until_text(args.until, now)
        elif spec.get("until"):
            stamp(spec["until"])
        at = spec["when"].get("at")
        if at and not spec.get("until"):
            spec["until"] = datetime.fromtimestamp(max(stamp(at) + AT_MARGIN, now + DAY), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if at and stamp(spec["until"]) <= stamp(at):
            raise ValueError("until is not later than at, so it could never fire")
        if args.wake:
            spec["wake"] = True
        if args.for_:
            spec["for"] = args.for_
        if spec.get("for") == me:
            del spec["for"]  # a watch for yourself is a plain watch
        if "for" in spec and not ID.fullmatch(str(spec["for"])):
            raise ValueError(f"--for takes a seat name, not {str(spec['for'])[:40]!r}")
        if "for" in spec and "every" in spec["when"]:
            raise ValueError("--for takes a one-shot watch, not --every, since that seat could not cancel a repeat")
    except (ValueError, TypeError) as err:
        return fail("watch", err, 'tz watch pr70 --pr o/r#70 --is merged   or   tz watch hb --key handback/ --until 6h')
    key = f"watch/{me}/{args.id}"
    buf = io.StringIO()
    if run_put(name, args.home, key, json.dumps(spec), about=[], notify=["none"], hint=False, out=buf):
        return fail("watch", buf.getvalue().strip().removeprefix("tz put: "), "tz watch")
    until = spec.get("until") or datetime.fromtimestamp(now + DAY).astimezone().strftime("%Y-%m-%dT%H:%M")
    to = spec.get("for")
    print(f"ok watch {args.id}: {describe(spec['when'])}, until {until}. One tz mail {'to ' + to + ' ' if to else ''}when it happens")
    if not _relay_up(name, args.home):
        print("note: no relay has run on this fleet in 15 minutes. Start it: tz watch --run (as seat watch), or this waits", file=sys.stderr)
    if to:
        why = _tell(name, args.home, to, f"{me} {SET_FOR}: one tz mail when {describe(spec['when'])}, until {until}. No need to wait on a promise. To stop it: tz ask {me} 'cancel watch {args.id}'")
        if why:  # the watch is set either way, so this is a warning and the exit code stays 0
            print(f"not told {to}: {why}. The watch still mails them when it fires", file=sys.stderr)
        else:
            print(f"told {to}")
        next_step(f"nothing to keep: the relay mails {to}. Cancel it: tz watch --cancel {args.id}")
        return 0
    next_step("the tz Stop hook wakes you when it comes. Without the hook: tz wait --mail in the background")
    return 0


def _tell(name: str, home: str | None, seat: str, body: str) -> str:
    """Mail a seat a plain notice. Returns why it did not go, or ""."""
    from .verbs import _rpc

    try:
        reply = _rpc(name, home, [("send", {"to": seat, "body": body, "notice": True})])[0]
    except Exception as err:
        return " ".join(str(err).split()) or type(err).__name__
    return " ".join(str(reply.get("refused") or "").split())


def _safe_find(name: str, home: str | None, key: str) -> list[dict[str, Any]]:
    from .verbs import _find

    try:
        return _find(name, home, {"key": key, "limit": 200})
    except Exception:
        return []


def _relay_up(name: str, home: str | None) -> bool:
    """The relay marks `status/watch` as it runs. Only a recent mark counts."""
    from .verbs import _read_bodies

    try:
        rows = [r for r in _safe_find(name, home, "status/watch") if r.get("key") == "status/watch"]
        got = _read_bodies(name, home, rows[:1], full=False)
        return bool(got) and time.time() - stamp(got[0]["t"]) < FRESH_S
    except Exception:
        return True  # cannot tell: say nothing


def _json(text: object) -> dict[str, Any]:
    try:
        got = json.loads(str(text))
    except ValueError:
        return {}
    return got if isinstance(got, dict) else {}


def _state(name: str, home: str | None, me: str, row: dict[str, Any], fired: dict[str, Any] | None = None, look: bool = True) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """The key's body, its spec and the relay's note."""
    from .verbs import _read_bodies

    rec = _read_bodies(name, home, [row], full=True)
    body = str(rec[0].get("body") if rec else row.get("head") or "")
    spec = _json(body)
    if fired is None and look:
        sid = str(row["key"]).rsplit("/", 1)[-1]
        fired = next((r for r in _safe_find(name, home, f"watch-fired/{me}/{sid}") if r.get("key") == f"watch-fired/{me}/{sid}"), None)
    got = _read_bodies(name, home, [fired], full=True) if fired else []
    return body, spec, _json(got[0].get("body")) if got else {}


def _list(name: str, home: str | None, me: str) -> int:
    subs = [r for r in _safe_find(name, home, f"watch/{me}/") if str(r.get("key", "")).count("/") == 2]
    ended_rows = {str(r["key"]).rsplit("/", 1)[-1]: r for r in _safe_find(name, home, f"watch-fired/{me}/")}
    if not subs:
        print("ok watch: none of yours. Add one: tz watch pr70 --pr o/r#70 --is merged")
        return 0
    lines = []
    for row in sorted(subs, key=lambda r: str(r["key"])):
        sid = str(row["key"]).rsplit("/", 1)[-1]
        body, spec, note = _state(name, home, me, row, ended_rows.get(sid), look=False)
        status = ended(body, row.get("seq"), note)
        gone = bool(status)
        status = status or ("repeating" if "every" in (spec.get("when") or {}) else "waiting")
        until = f", until {spec['until']}" if spec.get("until") and not gone else ""
        what = body.strip().partition(":")[2].strip() if is_cancel(body) else describe(spec.get("when")) + (f", for {spec['for']}" if spec.get("for") else "")
        lines.append(f"{sid:<14} {status:<10} {what or '?'}{until}")
    live = sum(1 for ln in lines if ln.split()[1] in ("waiting", "repeating"))
    print(f"ok watch: {len(lines)} of yours, {live} live")
    print("\n".join(lines))
    next_step("tz watch --cancel <id>")
    return 0

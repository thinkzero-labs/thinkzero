"""Start a fresh worker as a seat when an ask waits for it and nobody is running that seat.

`tz wake-driver --fresh SEAT --cap N -- CMD`, run from your own seat. When SEAT has an open ask under ask/SEAT/ and SEAT
is not running, it runs CMD once as SEAT (TZ_AGENT=SEAT), with the asks on stdin. The command line fixes what runs and
as whom; the log only says when. A role is just a seat name: whoever coordinates runs as TZ_AGENT=coordinator.
"""
from __future__ import annotations

import datetime
import fcntl
import json
import os
import re
import signal
import sys
import time
from typing import Any, Callable

from ..cli.output import fail
from ..daemon.paths import fleet_dir
from .worker_driver import run_child

FAILS = 3  # starts in a row that fail before the driver stops
AWAY_S = 600.0  # how long the driver keeps trying a daemon that does not answer


def running(seat: str, rows: list[dict[str, Any]], now: float) -> bool:
    """Might anyone be running `seat`? Only a closed seat says no (wake.seat_state): left on purpose or never joined.
    An open but quiet seat may still run, so nothing starts. Pure."""
    from ..cli.wake import seat_state

    row = next((r for r in rows if isinstance(r, dict) and r.get("name") == seat), None)
    return seat_state(row, now) != "closed"


class Ledger:
    """Starts today, the asks a worker took, and the asks whose worker failed, kept in the fleet folder so a restarted
    driver keeps its cap and does not spend a second start on a failed ask unless someone asks for a retry."""

    def __init__(self, path: str):
        self.path = path
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        self.day = str(data.get("day") or "")
        self.starts = int(data.get("starts") or 0)
        self.given = set(data.get("given") or [])
        self.failed = set(data.get("failed") or [])
        self.retry_seq = int(data.get("retry_seq") or 0)

    def today(self) -> int:
        day = datetime.date.today().isoformat()
        if day != self.day:
            self.day, self.starts = day, 0
        return self.starts

    def record(self, asks: list[dict[str, Any]]) -> None:
        self.today()
        self.starts += 1
        self.given.update(a["address"] for a in asks)
        self.save()

    def fail(self, asks: list[dict[str, Any]]) -> None:
        done = {a["address"] for a in asks}
        self.given -= done
        self.failed |= done
        self.save()

    def retry(self, seq: int, addresses: set[str]) -> None:
        self.failed -= addresses
        self.retry_seq = seq
        self.save()

    def keep(self, open_now: set[str]) -> None:
        self.given &= open_now  # an ask that closed is forgotten, so the file does not grow
        self.failed &= open_now

    def save(self) -> None:
        os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"day": self.day, "starts": self.starts, "given": sorted(self.given), "failed": sorted(self.failed),
                       "retry_seq": self.retry_seq}, f)
        os.replace(tmp, self.path)


def run_fresh_driver(args) -> int:
    from ..cli.verbs import _find, _held_agent, _ok, _read_bodies, _rpc
    from ..daemon.autostart import resolve_repo_fleet
    from ..mcp.worker_stdio import local_transport, rpc

    seat, cap = args.fresh, 3 if args.cap is None else args.cap
    usage = f"tz wake-driver --fresh {seat if seat and re.fullmatch(r'[A-Za-z0-9._-]+', seat) else 'coordinator'} --cap {cap if cap and cap > 0 else 3} -- <command>"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", seat or ""):
        return fail("wake-driver", f"--fresh takes one seat name, not {seat!r}", usage)
    if cap < 1:
        return fail("wake-driver", "--cap takes a number of starts a day, 1 or more", usage)
    cmd = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not cmd:
        return fail("wake-driver", "--fresh needs the command that starts a worker, after --", f"tz wake-driver --fresh {seat} --cap {cap} -- claude -p \"Run tz brief and answer your open asks\"")
    name = resolve_repo_fleet(fleet=args.fleet)[0]
    home = args.home
    me = _held_agent(name, home)
    if me == seat:
        return fail("wake-driver", f"this driver runs as {seat}, so {seat} always looks running",
                    f"run it from your own seat: TZ_AGENT=<you> tz wake-driver --fresh {seat} --cap {cap} -- ...")
    folder = os.path.join(fleet_dir(name, home), "drivers")
    os.makedirs(folder, mode=0o700, exist_ok=True)
    lock = open(os.path.join(folder, f"{seat}.lock"), "a")  # noqa: SIM115 - held for the driver's whole life
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        return fail("wake-driver", f"another driver already starts workers as {seat} on this fleet. One runner takes each ask",
                    "stop that driver first, or leave it running")
    ledger = Ledger(os.path.join(folder, f"{seat}.json"))
    fails = 0
    said = ""
    reached = False

    def say(line: str) -> None:
        nonlocal said
        if line != said:  # the loop wakes often: print a state once, not every pass
            print(f"tz wake-driver: {line}", flush=True)
            said = line

    def note(text: str) -> None:
        try:  # the fleet and the fleet page see each start, each held ask and each failure
            _rpc(name, home, [("publish", {"claim": {"kind": "evidence", "body": text}, "key": f"driver/{seat}"})])
        except Exception:
            pass

    def reach(call: Callable[[], Any]) -> Any:
        """Make one call to the daemon. It restarts under a driver that runs for days (a rebuild, an idle exit), so a call
        that fails is made again for AWAY_S before the driver gives up. No start is lost or doubled: asks are read again.
        Until one call has worked the fleet was never there, so the first failure ends the driver."""
        nonlocal reached
        until, pause = time.monotonic() + AWAY_S, 0.5
        while True:
            try:
                out = call()
                reached = True
                return out
            except Exception as err:
                if not reached or time.monotonic() >= until:
                    raise
                say(f"the fleet does not answer ({err}). Trying again for up to {AWAY_S / 60:g} minutes")
                time.sleep(pause)
                pause = min(pause * 2, 10.0)

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    signal.signal(signal.SIGHUP, lambda *_: sys.exit(129))
    cursor = 0
    say(f"watching ask/{seat}/ (cap {cap} a day, {ledger.today()} used). Stop with Ctrl-C")
    while True:
        asks = sorted((r for r in reach(lambda: _find(name, home, {"key": f"ask/{seat}/", "limit": 100}))
                       if r.get("status") == "active" and str(r.get("key", "")).startswith(f"ask/{seat}/") and r.get("address")),
                      key=lambda r: r.get("seq") or 0)
        ledger.keep({a["address"] for a in asks})
        retry = [r for r in reach(lambda: _find(name, home, {"key": f"retry/{seat}", "limit": 20})) if r.get("key") == f"retry/{seat}" and r.get("status") == "active"]
        latest = max(retry, key=lambda r: r.get("seq") or 0) if retry else None
        if latest and (latest.get("seq") or 0) > ledger.retry_seq and ledger.failed:
            want = set(str(reach(lambda: _read_bodies(name, home, [latest], full=True))[0].get("body") or "").split())
            ledger.retry(int(latest["seq"]), {a["address"] for a in asks if a["address"] in ledger.failed and ({a["key"], "all"} & want)})
        new = [a for a in asks if a["address"] not in ledger.given | ledger.failed]
        if not new:
            say(f"no new ask for {seat} ({ledger.today()} of {cap} starts today)")
        else:
            reply = reach(lambda: _rpc(name, home, [("agents", {"all": True})]))[0]
            if "refused" in reply:  # a daemon from before `all`
                reply = reach(lambda: _rpc(name, home, [("agents", {})]))[0]
            if running(seat, [r for r in _ok(reply) or [] if isinstance(r, dict)], time.time()):
                say(f"{len(new)} ask(s) for {seat} wait, and its seat is open, so it may still run. Nothing starts until it closes")
            elif ledger.today() >= cap:
                line = f"cap reached ({cap} of {cap} starts today). {new[0]['key']} waits for {seat}"
                if said != f"tz wake-driver: {line}":
                    note(f"{line}. Raise it: tz wake-driver --fresh {seat} --cap {cap + 1} -- ...")
                say(line)
            else:
                ledger.record(new)
                n, keys = ledger.starts, [a["key"] for a in new]
                say(f"starting {seat} for {', '.join(keys)} ({n} of {cap} today)")
                note(f"started {seat}: {', '.join(keys)} ({n} of {cap} today)")
                env = {**os.environ, "TZ_AGENT": seat, "TZ_FLEET": name}
                for k in ("TZ_TICKET_FILE", "TZ_JOIN_CODE", "TZ_SEAT_FILE"):
                    env.pop(k, None)  # the worker joins as the seat, not on this driver's seat
                code = run_child(cmd, {"seat": seat, "asks": keys, "start": n, "cap": cap}, lambda: None, env=env)
                said = ""
                if code:
                    fails += 1
                    ledger.fail(new)  # retriable, but never retried on its own: a second start is spent only when asked
                    line = f"{seat}'s worker exited {code}. {', '.join(keys)} waits, retriable: tz put retry/{seat} {' '.join(keys)}"
                    note(line)
                    if fails >= FAILS:
                        return fail("wake-driver", f"{FAILS} starts in a row exited non-zero (last {code})", "check the command by hand, then start the driver again")
                    say(line)
                else:
                    fails = 0
                    if args.once:
                        return 0
                continue
        wait = {"until": {"changed": f"ask/{seat}/"}, "since": cursor, "timeout_ms": 5000 if ledger.failed else 30000}
        result = reach(lambda: rpc(local_transport(name, home), "tz/subscribe", wait, timeout=40))  # a retry/ record is read on the next pass
        if isinstance(result.get("head"), int):
            cursor = result["head"]

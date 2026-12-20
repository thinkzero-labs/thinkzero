"""`tz wait --mail`: block until this seat has mail worth waking for, print it and exit 0.

A Claude Code seat runs this with Bash run_in_background before it ends a turn. The app starts a new turn when
the command exits. It needs no wake driver and no daemon socket: the fleet log is a file, so a sandbox that
refuses the socket can still read it. With the socket up, the mail is received and marked read. Without it the
mail is printed from the log and left unread, so `tz recv` still shows it.

Quiet by default. It wakes on mail from the watch relay, an ask this seat owes, and mail sent to this seat by
name. A broadcast does not wake it. `--all` wakes on everything.
"""

from __future__ import annotations

import json
import os
import sys
import time
from typing import Any, TextIO

from .broadcast import MARK
from .output import EXIT_MISS, fail, next_step

WATCH_SEAT = "watch"
POLL_S = 2.0
HOURS = 12  # a Claude Code background command should not run for days
CAP = 4000


def worth(row: dict[str, Any], everything: bool = False) -> bool:
    """Whether one unread message wakes a sleeping seat. Broadcasts do not, unless everything does."""
    return everything or bool(row.get("ask")) or row.get("from") == WATCH_SEAT or not str(row.get("head") or "").startswith(MARK)


def _text(body: object) -> str:
    if isinstance(body, dict):
        body = body.get("value") or body.get("head") or json.dumps(body, ensure_ascii=False)
    return str(body or "")


class Mail:
    """One seat's mail, folded from the log file: read it all once, then only what was added."""

    def __init__(self, seat: str, path: str) -> None:
        self.seat, self.path, self.events, self.bodies, self.offset, self.ino, self.seq, self.rest = seat, path, [], {}, 0, None, 0, b""
        self.expires, self.read = {}, set()

    def feed(self, line: str) -> None:
        """Keep a line only if it is mail to this seat, a cancelled message, or this seat's own receipt of mail."""
        head = line[:40].split('"seq":', 1)
        if len(head) == 2 and (digits := head[1].split(",", 1)[0]).isdigit():
            self.seq = int(digits)
        if '"kind":"msg' in line:
            ev = json.loads(line)
            body = ev.get("body") if isinstance(ev.get("body"), dict) else {}
            if ev.get("kind") == "msg" and body.get("target_kind") == "agent" and body.get("target") == self.seat:
                self.bodies[str(body.get("id"))] = _text(body.get("body"))
                if body.get("expires_at"):
                    self.expires[str(body.get("id"))] = float(body["expires_at"])
                self.events.append(ev)
            elif ev.get("kind") == "msg.cancel":
                self.events.append(ev)
            elif ev.get("kind") == "msg.read" and ev.get("agent") == self.seat:
                self.read.add(str(body.get("address") or "").rsplit("/", 1)[-1])
        elif '"kind":"call"' in line and self.seat in line and '"told_inbox":[]' not in line:
            ev = json.loads(line)
            if ev.get("agent") == self.seat:
                self.events.append(ev)

    def refresh(self) -> None:
        """Read what the log gained. A log that shrank or was replaced is read again. A half line waits."""
        try:
            st = os.stat(self.path)
            if st.st_ino != self.ino or st.st_size < self.offset:
                self.events, self.bodies, self.offset, self.ino, self.rest = [], {}, 0, st.st_ino, b""
                self.expires, self.read = {}, set()
            if st.st_size == self.offset:
                return
            with open(self.path, "rb") as fh:
                fh.seek(self.offset)
                data = fh.read(st.st_size - self.offset)
        except OSError:
            return
        self.offset += len(data)
        *lines, self.rest = (self.rest + data).split(b"\n")
        for raw in lines:
            try:
                self.feed(raw.decode("utf-8"))
            except ValueError:
                continue  # a damaged line is not mail

    def pending(self) -> list[dict[str, Any]]:
        from .inbox import unread

        now = time.time()
        return [r for r in unread(self.events, self.seat) if r["id"] not in self.read and now < self.expires.get(r["id"], now + 1)]


def reachable(fleet: str, home: str | None) -> bool:
    """Is the daemon socket usable from here? A sandbox that refuses it says no."""
    from ..daemon.autostart import _face_sock, _socket_alive
    from ..daemon.paths import fleet_dir

    return _socket_alive(_face_sock(fleet_dir(fleet, home)), timeout=0.5)


def _show(seat: str, rows: list[dict[str, Any]], marked: bool, out: TextIO) -> None:
    ask = sum(1 for r in rows if r.get("ask"))
    print(f"ok wait mail: {len(rows)} for {seat}" + (f", {ask} ask owed" if ask else "") + ("" if marked else ", left unread (the daemon socket is blocked here)"), file=out)
    for r in rows:
        body = " ".join(str(r.get("body") or r.get("head") or "").split())
        print(f"from {r.get('from')}{' (ask)' if r.get('ask') else ''}: {body[:CAP]}" + ("…" if len(body) > CAP else ""), file=out)


def _receive(fleet: str, home: str | None, seat: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    """Receive and mark read through the daemon. None when the daemon cannot be reached."""
    from .verbs import _rpc

    try:
        got = _rpc(fleet, home, [("recv", {"all": True})])[0].get("ok")
        if not isinstance(got, list):
            return None
        if got:
            try:  # the daemon marks mail read on the seat's next call, as tz recv does
                _rpc(fleet, home, [("agents", {})])
            except Exception:
                pass
        return [{"from": m.get("from"), "ask": m.get("ask") and not m.get("answered_by"), "body": _text(m.get("body"))} for m in got if isinstance(m, dict)]
    except Exception:
        return None


def run_wait_mail(fleet: str | None, home: str | None, *, everything: bool = False, timeout: float = HOURS * 3600.0, poll: float = POLL_S, cwd: str | None = None, out: TextIO | None = None) -> int:
    from ..daemon.autostart import resolve_repo_fleet
    from ..daemon.paths import fleet_log_path
    from .verbs import _held_agent

    if not 0 < timeout <= HOURS * 3600:
        return fail("wait", f"--timeout takes up to {HOURS * 3600} seconds", f"tz wait --mail --timeout {HOURS * 3600}")
    out = out or sys.stdout
    try:
        name, _root = resolve_repo_fleet(cwd, fleet=fleet)
        seat = _held_agent(name, home)
    except Exception as err:
        return fail("wait", err, "tz doctor")
    mail = Mail(seat, fleet_log_path(name, home))
    mail.refresh()
    start, end = mail.seq, time.monotonic() + timeout
    while True:
        mail.refresh()
        up = reachable(name, home)
        # Mail that was already there waits for the daemon: only the daemon can mark it read, or the next arm would print it again.
        rows = [r for r in mail.pending() if worth(r, everything) and (up or r["seq"] > start)]
        if rows:
            got = _receive(name, home, seat, rows) if up else None
            if got != []:  # [] means another call of this seat read it first
                marked = got is not None
                _show(seat, got if marked else [{**r, "body": mail.bodies.get(r["id"], r["head"])} for r in rows], marked, out)
                next_step("act on it, then run tz wait --mail in the background again before you end your turn")
                return 0
        if time.monotonic() >= end:
            return fail("wait", f"no mail for {seat} in {timeout:g}s", "tz wait --mail", code=EXIT_MISS)
        time.sleep(poll)

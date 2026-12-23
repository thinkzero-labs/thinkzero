"""What `tz host` says about the sessions it keeps, for the page. It only looks: it never opens, closes, wakes or types into one.

A look can take seconds, since it asks each coding tool. So it runs beside the page, and a request gets what the last look saw.
Nothing looks while no page asks.
"""

from __future__ import annotations

import contextlib
import os
import socket
import time
from threading import Lock, Thread
from typing import Any, Callable

from .reader import safe

STATES = ("idle", "working", "prompt", "closed", "unknown")
EVERY, MOST = 15.0, 60.0  # seconds between two looks. A slow look is followed by a rest of ten times what it took, a minute at most
OLD = 120.0  # what a look saw longer ago than this says nothing about now. More when looks are so slow that the next is not in by then
LONG = 120.0  # a prompt often clears by itself, so the page points at one only after this long

Look = Callable[[], list[dict[str, Any]]]


def looker(fleet: str, home: str | None) -> Look:
    """`tz host`'s own list, without the unread mail: the page reads the log itself."""
    from tz.daemon.paths import fleet_dir

    folder = os.path.join(fleet_dir(fleet, home), "host")

    def look() -> list[dict[str, Any]]:
        try:
            if not any(f.endswith(".json") for f in os.listdir(folder)):
                return []
        except FileNotFoundError:  # most fleets host nothing: load nothing for them, and make no folder
            return []
        from tz.runner.host import PROMPT, Host
        from tz.runner.host_harness import Claude, Codex

        codex = Codex()  # new ones for each look: one that is kept would use its old list again after the Mac slept or the clock was set back
        said, rows = ("wake held: mid-turn", PROMPT, "wake held: " + PROMPT), Host(folder, {"codex": codex, "claude": Claude()}, lambda seat: [], lambda text: None).ls()
        for r in rows:
            if r["note"] in said:  # the state says that already
                r["note"] = ""
            if r["harness"] == "codex" and r["state"] == "closed" and not answers(codex.sock):
                r["state"] = "unknown"  # tz host takes no server for closed. The session may run under another CODEX_HOME than this page's
        return rows
    return look


def answers(path: str) -> bool:
    """Does a server listen on this socket? One that died can leave its file."""
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(2)
        return s.connect_ex(path) == 0


class Hosts:
    """The last look, by seat. With no `look` nothing is hosted."""

    def __init__(self, look: Look | None = None) -> None:
        self.look, self.lock = look, Lock()
        self.seats: dict[str, dict[str, Any]] = {}
        self.rev = 0  # moves when what the page shows would change. The log says nothing of that
        self.ended = self.seen = self.rest = 0.0
        self.old, self.busy = OLD, False

    def read(self) -> tuple[dict[str, dict[str, Any]], int]:
        """What is known now, and its revision. Never waits for a look, but starts one when it is time."""
        if not self.look:
            return {}, 0
        with self.lock:
            now = time.time()
            if not self.busy and not 0 <= now - self.ended < self.rest:
                with contextlib.suppress(RuntimeError):  # no thread to be had now: the next request tries again
                    Thread(target=self.run, daemon=True).start()
                    self.busy = True
            fresh = 0 <= now - self.seen <= self.old
            self.keep({s: dict(r, stuck=self.long(r, now)) if fresh else dict(r, state="unknown", note="", since=0, sure=False, stuck=False) for s, r in self.seats.items()})
            return self.seats, self.rev

    def run(self) -> None:
        began = time.monotonic()
        try:
            rows = self.look() if self.look else []
        except Exception:  # noqa: BLE001  # tz host is missing or failed: the page is as it is without it
            rows = None
        with self.lock:
            now, took = time.time(), time.monotonic() - began
            rest = min(MOST, max(EVERY, 10 * took))
            old = max(OLD, rest + 2 * took)
            self.old = max(self.old, old)  # a slow look after quick ones is no gap
            self.take(rows or [], now)
            self.seen = now if rows is not None else 0.0  # a look that failed saw nothing begin
            self.ended, self.rest, self.old = now, rest, old
            self.busy = False

    def take(self, rows: list[dict[str, Any]], now: float) -> None:
        """tz host does not say since when a session waits at a prompt, so this counts from its own looks. `sure` is False for one that
        was there at the first look, at the first after a gap, or after a look that could not tell: nobody saw it begin, and it may have been there all night."""
        watched, out = 0 <= now - self.seen <= self.old, {}
        for r in rows:
            state, was = r["state"] if r["state"] in STATES else "unknown", self.seats.get(r["seat"], {})
            since, sure = 0, False
            if state == "prompt":
                since, sure = (was["since"], was["sure"]) if watched and was.get("state") == "prompt" else (int(now), watched and was.get("state") != "unknown")
            up = was.get("open", False) if state == "unknown" else state != "closed"  # as last known, so an agent does not come and go with a look that could not tell
            new = dict(state=state, open=up, note=safe(r["note"], 200), attach=str(r["attach"]), since=since, sure=sure)
            out[r["seat"]] = dict(new, stuck=self.long(new, now))
        self.seen = now
        self.keep(out)

    @staticmethod
    def long(r: dict[str, Any], now: float) -> bool:
        return r["state"] == "prompt" and (not r["sure"] or now - r["since"] >= LONG)

    def keep(self, seats: dict[str, dict[str, Any]]) -> None:
        if seats != self.seats:
            self.seats, self.rev = seats, self.rev + 1

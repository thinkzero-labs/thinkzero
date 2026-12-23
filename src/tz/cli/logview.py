"""Reads with no daemon socket: replay `log.jsonl` and answer read calls from it.

A sandboxed shell (Claude Code's Bash, Codex's workspace-write) may read the fleet folder but not connect to the
daemon's Unix socket. Writes still need the daemon. Reads (`find`, `read`, `resources`, `tasks`, `agents`) need
only the log, so they are served from a read-only replay here: no lock, no append, nothing written.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from typing import Any

from ..core.fleet import Fleet, State
from ..core.log import read_log
from ..core.sync import StandingRules
from ..core.types import Caller
from ..core.values import ValueStore

READ_CALLS = frozenset(("find", "read", "resources", "tasks", "agents"))
_SAID: set[str] = set()


def blocked(err: BaseException) -> bool:
    """True when `err` says a sandbox or file permissions kept this process off the daemon socket, or that the daemon is
    on another machine that does not answer."""
    from ..daemon.remote import FarOff

    text = str(err)
    return isinstance(err, FarOff) or isinstance(err, PermissionError) or "sandbox or permissions blocked" in text or "Operation not permitted" in text


class LogView(Fleet):
    """A Fleet over the log as it stands, read only. Write verbs fail: there is no log handle to append to."""

    def __init__(self, name: str, folder: str) -> None:  # noqa: D107  (Fleet.__init__ opens the log for writing)
        self.name, self.folder = name, folder
        self.home_dir = folder
        self.path = os.path.join(folder, "log.jsonl")
        self.values = ValueStore(name, folder)
        events = read_log(self.path)[0] if os.path.isfile(self.path) else []
        self.state = State.from_events(name, events)
        self._rules = StandingRules()
        self.state._active_rules = self._rules
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self.log = None  # type: ignore[assignment]

    def caller(self, agent: str) -> Caller:
        role = self.state.seats.agents.get(agent, {}).get("role")
        return Caller(agent, role=role, rights=self.state.rights(agent, role))


def serve(fleet: str, home: str | None, calls: list[tuple[str, dict[str, Any]]], agent: str) -> list[dict[str, Any]]:
    """Answer read `calls` from the log, as the daemon would answer `agent`: `{"ok": result}` or `{"refused": why}`."""
    from ..daemon.paths import fleet_dir
    from ..daemon.remote import link_of

    view = LogView(fleet, fleet_dir(fleet, home))
    who = view.caller(agent)
    if fleet not in _SAID:  # one line per process: the answer is the log as of now, and no write went through
        _SAID.add(fleet)
        if link := link_of(view.folder):
            print(f"tz: {link['there']} does not answer, so this read came from the copy here (seq {view.state.seq}). Writes are refused until it is back.", file=sys.stderr)
        else:
            print(f"tz: the sandbox blocks the daemon socket, so this read came from {view.path} (seq {view.state.seq}). Writes need tz outside the sandbox; tz doctor says what to allow.", file=sys.stderr)
    out: list[dict[str, Any]] = []
    for verb, args in calls:
        try:
            out.append({"ok": getattr(view, verb)(**args, _caller=who)})
        except Exception as err:  # a refusal or a bad argument, worded as the daemon words it
            out.append({"refused": str(err) or type(err).__name__})
    return out


def wait_free(fleet: str, home: str | None, scope: str, agent: str, timeout: float, *, poll: float = 1.0) -> dict[str, Any] | None:
    """`tz wait <file>` with no daemon to ask: read the log until no other seat holds `scope`, or `timeout`. The answer has
    the shape of the daemon's. None on a joined machine, whose copy of the log hears nothing while the hub is away."""
    from ..daemon.autostart import _paths_hit
    from ..daemon.leases import LeaseStore
    from ..daemon.paths import fleet_log_path
    from ..daemon.remote import link_of

    path = fleet_log_path(fleet, home)
    if link_of(os.path.dirname(path)) or not os.path.isfile(path):
        return None
    print(f"tz: the sandbox blocks the daemon socket, so this wait reads {path}", file=sys.stderr)
    store, end, size, rows, took = LeaseStore(fleet, home=home), time.monotonic() + timeout, -1, [], 0.0
    while True:
        if (now := os.path.getsize(path)) != size:  # a big log is parsed again only when it grew
            began = time.monotonic()
            size, events = now, read_log(path)[0]
            rows = [r for r in store.reap(events)["leases"].values() if r["seat"] != agent and _paths_hit([scope], r["paths"])]
            took = time.monotonic() - began
        if not any(r["status"] == "live" and r["updated_t"] + r["ttl"] > time.time() for r in rows):
            return {"status": "ready", "reason": "free"}
        if (left := end - time.monotonic()) <= 0:
            return {"status": "timeout"}
        time.sleep(min(max(poll, 10 * took), left))  # a big log on a busy fleet takes a while to read: spend a tenth of the time on it at most


def can_serve(calls: list[tuple[str, dict[str, Any]]]) -> bool:
    return bool(calls) and all(verb in READ_CALLS for verb, _args in calls)

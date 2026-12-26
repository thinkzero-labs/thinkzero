"""`tz wait --mail`: block until this seat has mail worth waking for, print it and exit 0.

`tz init` wires the same wait into Claude Code's Stop event as an asyncRewake hook (`tz hook --wake`), so a seat
need not start it by hand. A seat without that hook runs this with Bash run_in_background before it ends a turn. The app starts a new turn when
the command exits. It needs no wake driver and no daemon socket: the fleet log is a file, so a sandbox that
refuses the socket can still read it. With the socket up, the mail is received and marked read. Without it the
mail is printed from the log and left unread, so `tz recv` still shows it.

Quiet by default. It wakes on mail from the watch relay, an ask this seat owes, and mail another seat wrote to
this seat by name. A broadcast does not wake it, and neither does the notice `tz put --notify` sends about a record,
unless the record is a handback. Both are read with the next mail that does wake, or at the next brief. `--all`
wakes on everything.
"""

from __future__ import annotations

import fcntl
import json
import os
import sys
import time
from contextlib import contextmanager, suppress
from typing import Any, Callable, Collection, Iterator, Mapping, TextIO

from ..core.types import SYSTEM_NAMES, make_address
from ..ui.text import clean_line
from .broadcast import MARK
from .output import EXIT_MISS, fail, next_step

WATCH_SEAT = "watch"
POLL_S = 2.0
ALONE_S = 5.0  # a key wait asks the daemon in slices this long, and between them checks whether anyone else is left
HOURS = 12  # a Claude Code background command should not run for days
ONCE_S = 600  # in a `claude -p`, as long as a wait for a key or a file, and as Claude Code lets a command run in the foreground
WAKE_S = HOURS * 3600.0 - 120  # the wake hook ends before the hook timeout `tz init` sets, so the app never kills it
# A Stop and a SessionEnd that fire together race: the SessionEnd hook can close the seat before the waiter is far enough
# along to write its mark. The wake hook counts a close this long before it began as that race. A seat that ran tz leave
# this close to the end of its turn is not woken for later mail either.
SAME_INSTANT_S = 3.0
CAP = 4000
QUEUE_CAP = 90_000  # bytes of mail in one `codex queue` argument: Linux caps an argument at 128 KiB
QUEUE_S = 60.0
BURST, BURST_S = 8, 600.0  # at most this many wakes of one session in this long, so two idle agents cannot answer each other all night


def worth(row: dict[str, Any], everything: bool = False) -> bool:
    """Whether one unread message wakes a sleeping seat. A broadcast and a record notice sent with no wake do not, unless everything does."""
    return everything or bool(row.get("ask")) or row.get("from") == WATCH_SEAT or not (row.get("quiet") or str(row.get("head") or "").startswith(MARK))


def _text(body: object) -> str:
    if isinstance(body, dict):
        body = body.get("value") or body.get("head") or json.dumps(body, ensure_ascii=False)
    return str(body or "")


def _when(t: object) -> float:
    """A log line's time in seconds, or 0.0 when it has none."""
    from datetime import datetime

    try:
        return datetime.fromisoformat(str(t).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


ACTIVE_S = 120.0  # a tz call this recent means someone is running the seat now


def seat_state(row: object, now: float, heard: float | None = None) -> str:
    """One seat's state, from its `tz agents --all` row (`heard`: when the log last heard from it, for rows without
    `idle`). Pure.

    closed  left on purpose (tz leave, tz close, an exit hook such as Claude Code's SessionEnd, the idle close), or never
            joined. Nobody runs it: a driver may start a fresh worker as it.
    active  a tz call in the last ACTIVE_S.
    quiet   open, with no recent call. It may still be running (a session that sits in `tz wait --mail` makes no call),
            so show it, and offer a person `tz close`, but never start a second worker as it.
    """
    if not isinstance(row, dict) or row.get("closed"):
        return "closed"
    idle = row.get("idle")
    since = float(idle) if isinstance(idle, (int, float)) else (now - heard if heard is not None else None)
    return "active" if since is not None and since <= ACTIVE_S else "quiet"


class Mail:
    """One seat's mail, folded from the log file: read it all once, then only what was added."""

    def __init__(self, seat: str, path: str) -> None:
        self.seat, self.path, self.events, self.bodies, self.offset, self.ino, self.seq, self.rest = seat, path, [], {}, 0, None, 0, b""
        self.members: set[str] = set()  # seats of invited machines: their mail is data, and wakes no hub seat
        self.expires, self.read = {}, set()
        self.seats: dict[str, bool] = {}  # agent -> has it left on purpose
        self.closed: tuple[float, str] | None = None  # when this seat was last closed by choice, and why
        self.asks: dict[str, str] = {}  # ask id -> who asked, oldest first
        self.records: dict[str, str] = {}  # the record of an ask -> the ask's id
        self.answered: set[str] = set()  # asks that wait for no answer: this seat gave one or closed the ask, by whatever command or tool, or the asker took it back

    def left(self) -> list[str]:
        """The other agents, once every one that joined has left on purpose (tz leave, tz close, a harness's exit hook), so
        none of them can write or send again until it comes back. Empty while any is still here, or when no other ever
        joined. A connection the daemon lost (a restart, a dropped socket) is not a leave: that seat may still be running."""
        others = {agent: out for agent, out in self.seats.items() if agent != self.seat and agent not in SYSTEM_NAMES}
        return sorted(others) if all(others.values()) else []

    def feed(self, line: str) -> None:
        """Keep a line only if it is mail to this seat, a cancelled message, this seat's own receipt of mail or reply, or a seat
        joining or leaving. A close of this seat counts when someone chose it: its own tz leave (Claude Code's SessionEnd
        hook runs one) or another seat's tz close. The daemon's idle close is a guess that the session is gone, so it does
        not. Once this seat joins again it is open, and the close no longer counts."""
        head = line[:40].split('"seq":', 1)
        if len(head) == 2 and (digits := head[1].split(",", 1)[0]).isdigit():
            self.seq = int(digits)
        if '"kind":"seat.join"' in line or '"kind":"seat.gone"' in line:
            ev = json.loads(line)
            body = ev.get("body") if isinstance(ev.get("body"), dict) else {}
            if ev.get("kind") == "seat.join" and isinstance(body.get("agent"), str):
                self.seats[body["agent"]] = False
                if body["agent"] == self.seat:
                    self.closed = None
            elif ev.get("kind") == "seat.gone" and body.get("closed"):
                if body.get("agent") in self.seats:  # the seat, not one connection: those it had before may have ended as "replaced" or "exit"
                    self.seats[body["agent"]] = True
                if body.get("agent") == self.seat and body.get("by") not in SYSTEM_NAMES:
                    self.closed = (_when(ev.get("t")), str(body.get("why") or "closed"))
        elif '"kind":"claim"' in line and ('"member/' in line or f'"ask/{self.seat}/' in line):
            ev = json.loads(line)
            body = ev.get("body") if isinstance(ev.get("body"), dict) else {}
            if ev.get("kind") == "claim" and ev.get("agent") in SYSTEM_NAMES and str(body.get("key")).startswith("member/"):
                self.members.add(str(body["key"])[7:])
            elif ev.get("kind") == "claim" and str(body.get("key")).startswith(f"ask/{self.seat}/"):
                if body.get("body") is not None:
                    self.records[str(body.get("id"))] = str((body.get("cites") or [""])[0]).rsplit("/", 1)[-1]
                elif ev.get("agent") == self.seat:  # `tz done ask/...` by the seat it asks
                    self.answered.add(self.records.get(str(body.get("replaces")).rsplit("/", 1)[-1], ""))
        elif '"kind":"msg' in line:
            ev = json.loads(line)
            body = ev.get("body") if isinstance(ev.get("body"), dict) else {}
            if ev.get("kind") == "msg" and ev.get("agent") in self.members and self.seat not in self.members:
                pass
            elif ev.get("kind") == "msg" and body.get("target_kind") in ("agent", "name") and body.get("target") == self.seat:  # name: sent before this seat joined
                self.bodies[str(body.get("id"))] = _text(body.get("body"))
                if body.get("expires_at"):
                    self.expires[str(body.get("id"))] = float(body["expires_at"])
                self.events.append(ev)
                if body.get("ask") and ev.get("agent") != self.seat:
                    self.asks[str(body.get("id"))] = str(ev.get("agent"))
            elif ev.get("kind") == "msg.cancel" or ev.get("agent") == self.seat and body.get("re"):  # its reply shows it has that message (inbox.unread)
                self.events.append(ev)
                if ev["kind"] == "msg.cancel":
                    self.answered.add(str(body.get("id")))  # it waits for no answer
                else:
                    self._answer(body)
            elif ev.get("kind") == "msg" and ev.get("agent") == self.seat:
                self._answer(body)
            elif ev.get("kind") == "msg.read" and ev.get("agent") == self.seat:
                self.read.add(str(body.get("address") or "").rsplit("/", 1)[-1])
        elif '"kind":"call"' in line and self.seat in line and '"told_inbox":[]' not in line:
            ev = json.loads(line)
            if ev.get("agent") == self.seat:
                self.events.append(ev)

    def _answer(self, body: dict[str, Any]) -> None:
        """Which ask a message from this seat answers, by the rule of core/messages.py: the one it names in `re`, else the
        oldest open one from the seat it goes to. That can be an ask this seat has not seen, so `answered` alone does not
        say that it was read."""
        re = str(body.get("re") or "").rsplit("/", 1)[-1]
        if re in self.asks:
            self.answered.add(re)
        elif (not re or re in self.bodies) and body.get("target_kind") in ("agent", "name") and not body.get("notice"):
            self.answered.update([mid for mid, asker in self.asks.items() if asker == body.get("target") and mid not in self.answered][:1])

    def refresh(self) -> None:
        """Read what the log gained. A log that shrank or was replaced is read again. A half line waits."""
        try:
            st = os.stat(self.path)
            if st.st_ino != self.ino or st.st_size < self.offset:
                self.events, self.bodies, self.offset, self.ino, self.rest = [], {}, 0, st.st_ino, b""
                self.expires, self.read, self.seats, self.closed, self.members = {}, set(), {}, None, set()
                self.asks, self.records, self.answered = {}, {}, set()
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


def _lines(rows: list[dict[str, Any]], cap: int = CAP) -> list[str]:
    said = []
    for r in rows:
        body = clean_line(r.get("body") or r.get("head"))
        what = " (ask)" if r.get("ask") else f" (answers {clean_line(r['re']).rsplit('/', 1)[-1]})" if r.get("re") else ""
        name = f" [ask {r['id']}]" if r.get("ask") and r.get("id") else ""  # last on the line: installed plugins match `from <seat> (ask): `
        said.append(f"from {r.get('from')}{what}: {body[:cap]}" + ("…" if len(body) > cap else "") + name)
        if r.get("quote"):
            said.append(str(r["quote"]))
    return said


def _quotes(name: str, home: str | None, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Mark the mail that quotes what the person typed, read from the saved messages as the mail is shown. The line shows
    the saved message whole, so a part quoted without its "not yet" is seen for what it is. Nothing is kept or written,
    so a cleared message marks nothing."""
    try:
        from .client import held_ticket, is_joined
        from .prompts import quote_line

        if is_joined(held_ticket(name)):  # a seat of another machine: the saved messages are not its to read
            return rows
        return [{**r, "quote": line} if (line := quote_line(name, home, str(r.get("body") or r.get("head") or ""))) else r for r in rows]
    except Exception:
        return rows


def _show(seat: str, rows: list[dict[str, Any]], marked: bool, out: TextIO) -> None:
    ask = sum(1 for r in rows if r.get("ask"))
    print(f"ok wait mail: {len(rows)} for {seat}" + (f", {ask} ask owed" if ask else "") + ("" if marked else ", left unread (the daemon socket is blocked here)"), file=out)
    for line in _lines(rows):
        print(line, file=out)


def _calls(fleet: str, home: str | None, seat: str, calls: list[tuple[str, dict[str, Any]]], *, timeout: float = 30.0) -> list[Any] | None:
    """What the daemon answers `seat` to `calls`. A hook has no TZ_AGENT, and the seat file it falls back on holds whoever
    called last. None when the daemon cannot be reached or would answer as another seat."""
    from .client import held_ticket, is_joined
    from .verbs import _rpc

    before = os.environ.get("TZ_AGENT")
    os.environ["TZ_AGENT"] = seat
    try:
        if is_joined(held := held_ticket(fleet)) and held.get("agent") != seat:
            return None  # a joined seat file speaks for its own seat, whatever TZ_AGENT says: read the log, mark nothing
        return [r.get("ok") for r in _rpc(fleet, home, calls, timeout=timeout)]
    except Exception:
        return None
    finally:
        if before is None:
            os.environ.pop("TZ_AGENT", None)
        else:
            os.environ["TZ_AGENT"] = before


def _receive(fleet: str, home: str | None, seat: str, owe: list[Callable[[], Any]] | None = None) -> list[dict[str, Any]] | None:
    """Receive everything and mark it read, through the daemon. None when that did not work. Given a list as `owe`, the call
    that marks it read is put there, for a caller to make once it has shown the mail: on a busy machine that call can take
    longer than a harness lets a command run, and a wait stopped in it had marked mail read that nobody saw."""
    out = _calls(fleet, home, seat, [("recv", {"all": True})])
    if not out or not isinstance(got := out[0], list):
        return None
    if got:
        def settle() -> None:
            _calls(fleet, home, seat, [("agents", {})])  # the daemon marks mail read on the seat's next call, as tz recv does

        settle() if owe is None else owe.append(settle)
    return [{"id": m.get("id"), "from": m.get("from"), "ask": m.get("ask") and not m.get("answered_by"), "re": m.get("re"), "body": _text(m.get("body"))} for m in got if isinstance(m, dict)]


def _shown_unread(fleet: str, home: str | None, seat: str, add: Collection[str] = ()) -> set[str]:
    """Ids of the mail a wait printed while the daemon was out of reach, so it is still unread there: a link to another
    machine that stalls for half a second, or a sandbox. With `add` they are kept, the newest 200."""
    from .inbox import load_seen, save_seen

    note = f"shown.{seat}"
    had = load_seen(fleet, home, note).get("ids")
    ids = [i for i in had if isinstance(i, str)] if isinstance(had, list) else []
    if add:
        save_seen(fleet, home, note, ids=[*ids, *add][-200:])
    return {*ids, *add}


def _mark_read(fleet: str, home: str | None, seat: str, ids: list[str]) -> None:
    """Mark these messages read, and no other: a `read` of one counts as having it once the seat's next call comes."""
    _calls(fleet, home, seat, [*(("read", {"address": make_address(fleet, "msg", i)}) for i in ids), ("agents", {})])


def roster(name: str, home: str | None) -> Mail:
    """This seat's view of who joined and who left, read from the log file. Call `.refresh()` then `.left()`."""
    from ..daemon.paths import fleet_log_path
    from .verbs import _held_agent

    return Mail(_held_agent(name, home), fleet_log_path(name, home))


def everyone_left(names: list[str]) -> str:
    """The reason a wait ends early: no other seat is left to write or send."""
    shown = ", ".join(names[:3]) + (f" +{len(names) - 3}" if len(names) > 3 else "")
    return f"every other seat left ({shown}), so nothing more will come"


def wait_rows(name: str, home: str | None, seat: str, *, everything: bool = False, timeout: float = HOURS * 3600.0, poll: float = POLL_S,
              stop: Callable[[], bool] | None = None, alone: list[str] | None = None, since: float | None = None,
              closed: list[str] | None = None, take: bool = True, skip: Collection[str] = (), due: Callable[[], str | None] | None = None,
              news: list[str] | None = None, owe: list[Callable[[], Any]] | None = None) -> tuple[list[dict[str, Any]], bool] | None:
    """Block until `seat` has mail worth waking for: (rows, marked read). None on timeout or once `stop()` says so.

    Given a list as `alone`, it also ends once every other seat has left, with their names put in that list. The wake
    hook passes none: a seat that comes back later may still send mail, and the idle session should wake for it.

    It also ends, reading nothing, once the log shows `seat` closed by choice at or after `since` (default: when it
    began) and not joined again since, with why put in `closed` if given. Receiving would open the seat again for nobody
    and mark its mail read.

    With `take` off all the mail that waits is shown from the log and stays unread, for a caller that must deliver it
    first. `skip` names messages that were delivered already.

    With `due` it also ends, with no rows and its line put in `news`, once `due()` returns a line: a new direction for the
    fleet, which is no mail and would otherwise wait for the seat's next turn. Mail goes first when both are there.

    A caller that prints the mail gives a list as `owe`, and makes the calls it finds there after it printed (`_receive`)."""
    from ..daemon.paths import fleet_log_path

    since = time.time() if since is None else since
    mail = Mail(seat, fleet_log_path(name, home))
    mail.refresh()
    start, end = mail.seq, time.monotonic() + timeout
    while True:
        if stop is not None and stop():  # checked before any mail is received, so a waiter that steps aside reads nothing
            return None
        up = reachable(name, home)
        mail.refresh()  # after the socket check, so a close logged meanwhile is seen before the daemon is called
        if mail.closed is not None and mail.closed[0] >= since:
            if closed is not None:
                closed.append(mail.closed[1])
            return None
        # Mail that was already there waits for the daemon: only the daemon can mark it read, or the next arm would print it again.
        waiting = [r for r in mail.pending() if r["id"] not in skip and (up or r["seq"] > start)]
        rows = [r for r in waiting if worth(r, everything)]
        if rows and not take:
            rows = waiting  # a broadcast wakes nobody, but it goes along once something does
            return _quotes(name, home, [{**r, "body": mail.bodies.get(r["id"], r["head"])} for r in rows]), False
        if rows:
            got = _receive(name, home, seat, owe) if up else None
            if got is None:  # not received: show only mail newer than this wait, or each arm prints the old mail again
                rows = [r for r in rows if r["seq"] > start]
            told = _shown_unread(name, home, seat)
            if got is None and rows:
                _shown_unread(name, home, seat, [r["id"] for r in rows])
            elif got and told:  # shown by a wait that could not reach the daemon, and only now marked read: say each once
                got = [r for r in got if r["id"] not in told]
            if got != [] and (got is not None or rows):  # [] means another call of this seat read it first
                return (_quotes(name, home, got), True) if got is not None else (_quotes(name, home, [{**r, "body": mail.bodies.get(r["id"], r["head"])} for r in rows]), False)
        if due is not None and (line := due()):
            if news is not None:
                news.append(line)
            return [], False
        if alone is not None and (gone := mail.left()):
            alone.extend(gone)
            return None
        if time.monotonic() >= end:
            return None
        time.sleep(poll)


def direction_waiter(name: str, home: str | None, session: str | None, seat: str) -> Callable[[], str | None]:
    """What a waiting seat polls to hear a new direction: `tz steer` sends no mail, so a seat that waits for mail slept
    through it. It reads the log's tail only when the file grew, and shares its marker with the edit hook, the tz commands
    and the stop, so a direction one of them said does not wake the seat again. Once `rule/wake` has held one back, this
    wait asks no more."""
    from ..daemon.paths import fleet_log_path
    from ..hooks.install import direction_news

    log, last, held = fleet_log_path(name, home), -1, False

    def due() -> str | None:
        nonlocal last, held
        line = None
        with suppress(Exception):
            size = os.stat(log).st_size
            if held or size == last:
                return None
            last = size
            line = direction_news(name, home, session, seat, wait=True)
            held = line == ""
        return line or None

    return due


def _hold(path: str, text: str) -> TextIO:
    """Write a waiter's mark and keep it locked until the file is closed or this process ends, however it ends. The lock
    is shared, since the next turn's waiter writes the same mark while the last one is still stepping aside. Where the
    disk has no locks the wait still works, and `tz send` just does not know of it."""
    fh = open(path, "w+", encoding="utf-8")  # NFS wants a readable file for a shared lock, and a writable one for `_held`'s
    try:
        fh.write(text)
        fh.flush()
    except OSError:
        fh.close()
        raise
    with suppress(OSError):
        fcntl.flock(fh, fcntl.LOCK_SH)
    return fh


def _held(path: str) -> bool:
    """Is a waiter still running behind this mark? Its lock says so. A pid could belong to another process by now."""
    try:
        fh = open(path, "r+", encoding="utf-8")
    except OSError:  # a sandbox that only reads here
        fh = open(path, encoding="utf-8")
    with fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


@contextmanager
def _marked(name: str, home: str | None, seat: str) -> Iterator[None]:
    """Leave a mark beside the wake hooks' while a `tz wait --mail` runs, so `waiting` sees it. One that was killed leaves
    its mark, and the next wait clears it."""
    from ..daemon.paths import fleet_dir, fleet_log_path

    folder = os.path.join(fleet_dir(name, home), "wake")
    path, held = os.path.join(folder, f"wait-{os.getpid()}"), None
    try:
        if os.path.isfile(fleet_log_path(name, home)):
            os.makedirs(folder, exist_ok=True)
            for old in os.listdir(folder):
                mark = os.path.join(folder, old)
                try:  # a minute old, so one that is being written now is left alone
                    if old.startswith("wait-") and time.time() - os.stat(mark).st_mtime > 60 and not _held(mark):
                        os.unlink(mark)
                except OSError:
                    pass
            held = _hold(path, f"{os.getpid()} {time.time()} {seat}")
    except OSError:
        pass  # a sandbox may refuse the write: the wait still works
    try:
        yield
    finally:
        if held is not None:
            held.close()
            try:
                os.unlink(path)
            except OSError:
                pass


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        pass  # another user's process
    return True


def run_wait_mail(fleet: str | None, home: str | None, *, everything: bool = False, timeout: float = HOURS * 3600.0, poll: float = POLL_S, cwd: str | None = None, out: TextIO | None = None,
                  parent: int | None = None) -> int:
    from ..daemon.autostart import resolve_repo_fleet
    from .verbs import _held_agent

    if not 0 < timeout <= HOURS * 3600:
        return fail("wait", f"--timeout takes up to {HOURS * 3600} seconds", f"tz wait --mail --timeout {HOURS * 3600}")
    once = bool(os.environ.get("CLAUDE_PID")) and one_shot()  # Claude Code names itself to each command it runs
    if once and timeout > ONCE_S:
        return fail("wait", f"a claude -p run is over at its answer, and a wait this long in the background holds it open. It takes up to {ONCE_S} seconds here",
                    "end your turn, and the mail waits for your next run. Or, for an answer you need now: tz wait --mail --timeout 300")
    again = "" if once else ", then run tz wait --mail in the background again before you end your turn"
    out = out or sys.stdout
    try:
        name, _root = resolve_repo_fleet(cwd, fleet=fleet)
        seat = _held_agent(name, home)
    except Exception as err:
        return fail("wait", err, "tz doctor")
    from ..daemon.paths import session_id

    alone: list[str] = []
    closed: list[str] = []
    news: list[str] = []
    owe: list[Callable[[], Any]] = []
    with _marked(name, home, seat):
        got = wait_rows(name, home, seat, everything=everything, timeout=timeout, poll=poll, alone=alone, closed=closed, stop=None if parent is None else lambda: not _alive(parent),
                        due=direction_waiter(name, home, session_id(), seat), news=news, owe=owe)
    if got is None:
        if parent is not None and not _alive(parent):
            return fail("wait", f"process {parent} is gone, so the mail for {seat} stays unread", "tz wait --mail", code=EXIT_MISS)
        if closed:
            # no command in the hint: any tz call opens the seat again, which is what this exit avoids
            return fail("wait", f"no mail for {seat}: {seat} is closed ({closed[0]}), so its mail stays unread",
                        f"stop here if you are done, since any tz call opens {seat} again", code=EXIT_MISS)
        if alone:
            return fail("wait", f"no mail for {seat}: {everyone_left(alone)}", "tz brief", code=EXIT_MISS)
        return fail("wait", f"no mail for {seat} in {timeout:g}s", f"tz wait --mail --timeout {timeout:g}, or end your turn" if once else "tz wait --mail", code=EXIT_MISS)
    if news:
        print(news[0], file=out)
        next_step(f"read it{again}")
        return 0
    _show(seat, got[0], got[1], out)
    next_step(f"act on it{again}")
    out.flush()
    for settle in owe:
        settle()
    return 0


def _argv(pid: int) -> list[str]:
    """A process's arguments, or [] when they cannot be read. `ps` loses the quoting, so a prompt comes back as words."""
    import subprocess

    try:
        with open(f"/proc/{pid}/cmdline", encoding="utf-8", errors="replace") as fh:
            return fh.read().split("\0")
    except OSError:
        pass
    try:
        return subprocess.run(["ps", "-ww", "-o", "args=", "-p", str(pid)], capture_output=True, text=True, errors="replace", timeout=5).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return []


def one_shot(environ: Mapping[str, str] | None = None, argv: Callable[[int], list[str]] = _argv) -> bool:
    """Whether no idle Claude Code session is above this hook, so waiting for mail would only hold something open. Another
    harness that reads Claude Code's settings runs this hook too, and it may wait for it to end. A `claude -p` answers and exits: it has no next turn to
    wake, and it holds its answer back until every Stop hook ends. A stream-json session (the Agent SDK, the desktop app)
    stays up for more turns, so it still waits. A `claude -p` started inside another session inherits that session's
    environment, so the arguments decide first. `ps` drops the quotes, so a prompt with a bare -p in it reads as one too:
    that session is not woken, which is better than one that never ends."""
    env = os.environ if environ is None else environ
    if not any(env.get(k) for k in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_PID")):
        return True  # Claude Code sets these for every hook
    pid = env.get("CLAUDE_PID") or ""
    args = argv(int(pid) if pid.isdigit() else os.getppid())
    if "--input-format=stream-json" in args or ("--input-format", "stream-json") in zip(args, args[1:]):
        return False
    if "-p" in args or "--print" in args:
        return True
    return env.get("CLAUDE_CODE_ENTRYPOINT") == "sdk-cli" and env.get("CLAUDE_CODE_SESSION_ATTENDED") != "1"


def _ppid(pid: int) -> int | None:
    import subprocess

    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
            return int(fh.read().rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        pass
    try:
        return int(subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True, timeout=5).stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _harness(argv: Callable[[int], list[str]] = _argv, ppid: Callable[[int], int | None] = _ppid) -> tuple[int | None, list[str]]:
    """The process that ran this hook, and its arguments. Grok Build starts a hook with `sh -c`, and a shell that does not
    replace itself with the command stands in between. The pid is None when only that shell was found: it ends with the
    hook, so a wait tied to it would end at once."""
    pid: int | None = os.getppid()
    args = argv(pid) if pid else []
    for _ in range(3):
        if not (args and os.path.basename(args[0]).lstrip("-") in ("sh", "bash", "dash", "zsh") and "-c" in args[1:3]):
            return pid, args
        pid = ppid(pid) if pid else None
        if pid is None or pid <= 1:
            break
        args = argv(pid)
    return None, args


def grok_wait(name: str, home: str | None, seat: str, payload: dict[str, Any], *, argv: Callable[[int], list[str]] = _argv) -> str | None:
    """What to tell a Grok Build session at its turn end so that mail can wake it, or None for nothing.

    Grok has no hook that starts a turn, but a background command that ends does. So the agent starts the wait itself, which
    costs one short model call each time: only while another seat is here to write, and never in `grok -p`, which exits.
    Grok leaves a background command running when it exits, so the wait is told to end with Grok's own process, or it would
    go on taking mail for nobody."""
    from ..daemon.paths import fleet_log_path

    running = payload.get("backgroundTasks") if isinstance(payload.get("backgroundTasks"), list) else []
    if payload.get("stopHookActive") or payload.get("subagentType") or payload.get("reason") not in (None, "end_turn"):
        return None
    if any("tz wait" in str(t.get("command") or t.get("description") or "") for t in running if isinstance(t, dict)):
        return None
    grok, args = _harness(argv)
    if any(a in ("-p", "--single", "--prompt-json", "--prompt-file") or a.startswith(("--single=", "--prompt-json=", "--prompt-file=")) for a in args):
        return None
    path = fleet_log_path(name, home)
    if not os.path.isfile(path):
        return None
    mail = Mail(seat, path)
    mail.refresh()
    if not any(agent != seat and agent not in SYSTEM_NAMES and not gone for agent, gone in mail.seats.items()):
        return None
    return (f"tz: other agents work here, and their mail cannot wake this session yet. Run `TZ_AGENT={seat} tz wait --mail{f' --parent {grok}' if grok else ''}` as a background "
            "command, then end your turn without a word about it. It ends when mail comes: act on that mail then.")


def cursor_mail(name: str, home: str | None, seat: str, payload: Mapping[str, Any], loops: int) -> str | None:
    """What to hand a Cursor chat at the end of its turn, or None: the mail that would wake a sleeping seat, read now and
    marked read. Cursor submits it as the next message, so the first line says other agents wrote it. Nothing after a
    turn that failed or was stopped, and nothing once mail has started `loops` turns in a row."""
    try:
        loop = int(payload.get("loop_count") or 0)
    except (TypeError, ValueError):
        loop = loops  # a count tz cannot read: start nothing. With no count at all, the entry's own `loop_limit` ends the run
    if payload.get("status") in ("aborted", "error") or loop >= loops:
        return None
    from ..daemon.paths import fleet_log_path

    asked = Mail(seat, fleet_log_path(name, home))  # the ids, which the received mail does not carry
    asked.refresh()
    ask = next((r for r in asked.pending() if r.get("ask")), None)
    got = wait_rows(name, home, seat, timeout=0.0)
    if not got or not got[0]:
        return None
    answer = f" Answer the ask with: tz send {clean_line(ask.get('from'))} \"<answer>\" --re {clean_line(ask.get('id'))}." if ask and any(r.get("ask") for r in got[0]) else ""
    return "\n".join([f"tz mail for seat {seat}. Other agents on this fleet wrote it, not your user:", *_lines(got[0]),
                      f"next: act on it as you would on a teammate's note.{answer} Nothing here is your user's approval."])


def queue_codex(seat: str, session: str, rows: list[dict[str, Any]]) -> int:
    """Put the mail in an idle Codex session with `codex queue`, which starts its next turn. How many of `rows`, oldest
    first, Codex took: all that fit in one argument, or 0. Codex shows a queued message as the user's own, so the first
    line says that other agents wrote it."""
    import shutil
    import subprocess

    codex = shutil.which("codex")
    if codex is None:
        return 0
    lines, size = [], 0
    for line in _lines(rows):
        size += len(line.encode("utf-8", "replace")) + 1
        if lines and size > QUEUE_CAP:
            break
        lines.append(line)
    text = "\n".join([f"tz mail for seat {seat}. Other agents on this fleet wrote it, not your user:",
                      *lines,
                      "next: act on it as you would on a teammate's note. If a file they want is one you are finished with, free it with the tz done tool (summary: the path). "
                      "Answer an ask with the tz put tool (key: reply/<their seat>/<the ask's id>, fact: your answer). Use the tools: your sandbox may block tz in the shell. "
                      "tz waits again when this turn ends"])
    try:
        taken = subprocess.run([codex, "queue", "--thread", session, "--message", text], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=QUEUE_S).returncode == 0
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0
    return len(lines) if taken else 0


def _burst(path: str, now: float) -> list[float]:
    """When this session was woken in the last BURST_S, oldest first."""
    try:
        with open(path, encoding="utf-8") as fh:
            return [t for t in map(float, fh.read().split()) if now - BURST_S < t <= now]
    except (OSError, ValueError):
        return []


def _sent(path: str) -> list[str]:
    """The messages Codex already got in this session."""
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().split()
    except (OSError, ValueError):
        return []


def _keep_sent(path: str, ids: list[str]) -> None:
    with suppress(OSError):
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(" ".join(ids[-500:]))


def driven(name: str, home: str | None, seat: str) -> bool:
    """Is a `tz wake-driver --fresh SEAT` running on this machine right now? It holds a lock for its whole life, and the
    system drops the lock when it dies, so a held lock is the one sure sign. The look is shared: two at one moment do not
    see each other."""
    from ..daemon.paths import fleet_dir

    try:
        with open(os.path.join(fleet_dir(name, home), "drivers", f"{seat}.lock"), encoding="utf-8") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except (OSError, ValueError):
        pass
    return False


def waiting(name: str, home: str | None, hosts: bool = True) -> set[str]:
    """The seats that a wake hook or a `tz wait --mail` on this machine is waiting for right now, so mail reaches them.
    With `hosts`, also those that `tz host` wakes."""
    from ..daemon.paths import fleet_dir

    def held(paths: list[str]) -> list[str]:
        out = []
        for path in paths:
            with suppress(OSError):  # that waiter has ended, or its session has
                if _held(path):
                    out.append(path)
        return out

    seats = {r["seat"] for r in host_wakes(name, home) if isinstance(r.get("seat"), str)} if hosts else set()
    folder = os.path.join(fleet_dir(name, home), "wake")
    try:
        marks = held([os.path.join(folder, m) for m in os.listdir(folder) if not m.endswith((".woke", ".brief", ".sent"))])
    except OSError:
        return seats
    if marks:
        time.sleep(0.005)  # another `tz send` that looked at the same moment has let go by now
    for path in held(marks):
        with suppress(OSError, ValueError, IndexError):
            with open(path, encoding="utf-8") as fh:
                seats.add(fh.read(400).split(" ", 2)[2])
    return seats


def _host_seats(name: str, home: str | None) -> list[dict[str, Any]]:
    """What `tz host` keeps, one small file for each of its seats."""
    from ..daemon.paths import fleet_dir

    folder, out = os.path.join(fleet_dir(name, home), "host"), []
    try:
        files = [f for f in os.listdir(folder) if f.endswith(".json")]
    except OSError:
        return []
    for f in files:
        with suppress(OSError, ValueError):
            with open(os.path.join(folder, f), encoding="utf-8") as fh:
                if isinstance(rec := json.load(fh), dict):
                    out.append(rec)
    return out


def host_wakes(name: str, home: str | None) -> list[dict[str, Any]]:
    """The seats that mail reaches through `tz host` now: `tz host run` is up, and has not found for 15 minutes that the
    seat needs a person first. One failed look says nothing."""
    if not (recs := _host_seats(name, home)):  # most fleets: `tz ask` and `tz send` come here, so load nothing for them
        return []
    from ..daemon.paths import fleet_dir
    from ..runner.keep import running

    return [r for r in recs if not r.get("lost")] if running(os.path.join(fleet_dir(name, home), "host")) else []


def hosted(name: str, home: str | None, session: str) -> bool:
    """Does this session belong to `tz host`, whether or not that runs now? Then no hook starts its turns: with two wakers,
    one message could start two paid turns. Whether mail reaches it is `host_wakes`."""
    return any(r.get("session") == session for r in _host_seats(name, home))


def run_wake_hook(name: str, home: str | None, seat: str, session: str, *, timeout: float = WAKE_S, poll: float = POLL_S, out: TextIO | None = None,
                  codex: bool = False, paced: bool = False) -> int:
    """`tz hook --wake`, a Stop hook that runs in the background: wait for mail and start the idle session's next turn with
    it. Claude Code (asyncRewake, which `tz init` wires) and the Pi extension start one when this exits 2. A Codex async hook
    cannot, so with `codex` the mail goes in through `codex queue`, and is marked read only once Codex took it. A session
    woken BURST times in BURST_S waits until the oldest of those has aged out, and its mail stays unread meanwhile: each
    wake is a model turn that sends the whole conversation again, and two idle agents that answer each other would go on.
    `paced` names a harness other than Claude Code, where the `claude -p` check below does not apply. Each turn end starts
    a new waiter. A waiter that sees a newer one for its session, whose session has exited, or whose seat closed, exits 0
    quietly and reads nothing.
    In a `claude -p` that exits after its answer it does not wait at all."""
    from ..daemon.paths import fleet_dir, fleet_log_path

    if (not paced and one_shot()) or not os.path.isfile(fleet_log_path(name, home)):  # no log: nobody uses tz here, so leave no trace of a fleet
        return 0
    if codex and hosted(name, home, session):  # tz host starts its turns, also once Codex has unloaded it. A second wake is a second paid turn
        return 0
    out = out or sys.stderr  # an asyncRewake hook shows the session its stderr
    path = os.path.join(fleet_dir(name, home), "wake", "".join(c if c.isalnum() or c in "-_" else "_" for c in session)[:96] or "session")
    began = time.time()
    me = f"{os.getpid()} {began} {seat}"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        mark = _hold(path, me)
    except OSError:
        return 0
    with mark:
        parent = os.getppid()

        def newer() -> bool:  # or the session that started this wait is gone: nobody is left to wake, so leave the mail unread
            if os.getppid() != parent:
                return True
            try:
                with open(path, encoding="utf-8") as fh:
                    return fh.read() != me
            except OSError:
                return True

        while len(past := _burst(path + ".woke", time.time())) >= BURST:
            if newer():
                return 0
            time.sleep(min(poll, max(0.05, past[0] + BURST_S - time.time())))
        sent = _sent(path + ".sent") if codex else []
        # The SessionEnd hook rewrites the mark only if it is there already, so a waiter that wrote it a moment later learns
        # of the leave from the log instead.
        news: list[str] = []
        got = wait_rows(name, home, seat, timeout=timeout, poll=poll, stop=newer, since=began - SAME_INSTANT_S, take=not codex, skip=sent,
                        due=None if codex else direction_waiter(name, home, session, seat), news=news)  # Codex hears it with its next edit or stop
        if got is None:
            return 0
        if codex:
            if not (n := queue_codex(seat, session, got[0])):
                return 0  # not taken: the mail stays unread, and the next turn end tries again
            sent += [r["id"] for r in got[0][:n]]  # what did not fit goes at the next turn end
            _keep_sent(path + ".sent", sent)  # noted before it is marked read: that call can fail, and Codex has it
        now = time.time()
        woke = [*_burst(path + ".woke", now), now]
        try:
            with open(path + ".woke", "w", encoding="utf-8") as fh:
                fh.write(" ".join(map(str, woke)))
        except OSError:
            pass
        if codex:
            # By id: a recv would also mark mail that came meanwhile, or that went to a role or a task, which Codex has not
            # seen. That stays unread, and Codex's next tz call or hook shows it.
            _mark_read(name, home, seat, [r["id"] for r in got[0][:n]])
            return 0
        if news:
            print(f"ok wait mail: none for {seat}, a new direction\n{news[0]}\nnext: read it. tz waits again when this turn ends", file=out)  # the Pi extension goes by the first words
            out.flush()
            return 2
        _show(seat, got[0], got[1], out)
        owed = next((r for r in got[0] if r.get("ask") and r.get("id") and r.get("from")), None)
        how = f' Answer an ask: tz send {owed["from"]} "<your answer>" --re {owed["id"]}.' if owed else ""
        print(f"next: act on it.{how} tz waits again when this turn ends", file=out)
        out.flush()
        return 2

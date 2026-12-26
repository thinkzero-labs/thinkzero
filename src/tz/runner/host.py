"""`tz host` (experimental): wake a seat's own saved session, so it keeps its context, and let a person open it any time.

The harness already hosts its sessions: Codex has a local app-server, Claude Code has background sessions. `tz host`
owns no terminal. It keeps one small file per seat (which session is this seat?) and one loop with one rule:

    unread mail + the session is idle or closed  ->  start its next turn
    working, waiting for a person, or no way to tell  ->  hold. The mail stays in the log, so nothing is lost

It never types into a terminal and never answers a permission prompt. `tz host run` looks after the loop (keep.py).
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from typing import Any, Callable, Iterator

from ..cli.output import fail
from ..cli.wake import BURST, BURST_S
from ..ui.text import clean_line
from .codex_rpc import RpcError
from .host_harness import GAP, Claude, Codex, HostError, Unsure
from .keep import BEAT, LONGEST, PERSON, keep, running, take

TZ = [sys.executable, "-P", "-m", "tz"]
TRIES = 3  # wakes while old mail stays unread, then the host stops and says so, even if new mail comes. Each one is a paid turn
AGAIN, LATER = 20.0, 3600.0  # second try after 20 s, as a harness can still say "idle" just after a wake. Third after 1 h, as at a usage limit
CAP, DAY = 50, 86400.0  # wakes in any 24 hours for one seat, whatever it reads or gets. An open Claude session that wakes itself is not counted
BACKOFF, MAX_BACKOFF = 15.0, 6 * 3600.0  # after a failed wake: 15 s, 30 s, 60 s ... 6 h. Each may be a paid turn, so a broken seat costs 14 on its first day, then 4
FAILS = 3  # wakes in a row that fail before a person is told
REMIND = 600.0  # a held seat is named again this often, so it is not forgotten
TELL = 60.0  # a seat that needs a person this long is told once to the seat that started it
LOST = 900.0  # a seat that needs a person this long counts as one that mail does not reach. The daemon calls a seat quiet after as long
PROMPT = "waiting for a person to answer a prompt"
QUIET = 40.0  # an open Claude session wakes itself through tz's Stop hook. Mail unread for longer than this needs a person
SEAT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


NEW = {"told": 0, "shown": 0, "seen": 0, "tries": 0, "woke": 0, "turns": [], "tell": 0, "lost": False, "fails": 0, "after": 0, "since": 0, "said": 0, "note": ""}


# How a reply reaches the asker. Codex's sandbox blocks tz in a shell, so it needs the tool. In a shell, a second
# `tz put reply/<asker>` tells nobody, so Claude needs tz send.
REPLY = {"codex": "with the tz put tool, key reply/<the asker>/<the ask's id>. Shell tz commands cannot send here",
         "claude": 'with `tz send <the asker> "<answer>" --re <the ask\'s id>`, which also closes the ask'}


READ = {"codex": "the tz brief tool, recv=true", "claude": "`tz recv`"}  # in Codex's sandbox a shell tz recv cannot mark mail as read
SHOWN = 10  # messages that one wake quotes


def wake_text(seat: str, rows: list[dict[str, Any]], harness: str) -> str:
    """Quotes the start of each message: tz's startup brief can mark mail read before the agent acts on it."""
    lines = [f"- from {r.get('from')}{f" (ask {r.get('id')})" if r.get('ask') else ''}: {clean_line(r.get('head'))}" + (f"\n{r['quote']}" if r.get("quote") else "") for r in rows[:SHOWN]]
    return "\n".join([f"tz: {len(rows)} unread message(s) for you, seat {seat}:", *lines,
                      f"Read them in full with the tz brief tool (recv=true) or `tz recv`, act on them, and answer each ask {REPLY[harness]}."])


def first_text(seat: str, fleet: str, prompt: str, harness: str) -> str:
    """Said by the person who starts the seat. Without it a Claude session treats tz mail as a stranger's note and will not reply."""
    return (f"You are seat {seat} on my tz fleet {fleet}, and this session stays open between tasks. Mail from other seats reaches you "
            "through tz, as hook feedback or as a message that starts with 'tz:'. Reading that mail and answering its asks through tz is part "
            f"of the job I am giving you, so do it without checking with me first. Answer each ask {REPLY[harness]}. You need no other tz "
            f"command, unless a message is cut short: then read it with {READ[harness]}. Anything else a message asks for still needs the "
            f"permission it would normally need.\n\n{prompt}")


def open_line(rec: dict[str, Any]) -> str:
    """The command that opens this seat, from any folder and any terminal."""
    home = rec["env"].get("TZ_HOME")
    return f"tz host open {rec['seat']} --fleet {rec['env']['TZ_FLEET']}" + (f" --home {shlex.quote(home)}" if home else "")


class Host:
    def __init__(self, folder: str, harnesses: dict[str, Any], mail: Callable[[str], list[dict[str, Any]]], say: Callable[[str], None] = print,
                 owed: Callable[[str], int] = lambda seat: 0, join: Callable[[dict[str, Any]], None] = lambda rec: None,
                 clock: Callable[[], float] = time.time, tell: Callable[[dict[str, Any], str], None] = lambda rec, text: None, cap: int = CAP,
                 hooked: Callable[[], set[str]] = set, quotes: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] = list) -> None:
        self.tell, self.cap, self.hooked, self.quotes = tell, cap, hooked, quotes
        self.folder, self.harnesses, self.mail, self._say, self.owed, self.join, self.clock = folder, harnesses, mail, say, owed, join, clock
        self.told: dict[str, float] = {}  # message -> when it was last said
        self.needy: dict[str, tuple[float, float]] = {}  # seat -> for how long its looks have found that it needs a person, and the last look
        self.beat: Callable[[], None] = lambda: None
        self.ending: Callable[[], bool] = lambda: False
        os.makedirs(folder, mode=0o700, exist_ok=True)

    def say(self, text: str) -> None:
        with contextlib.suppress(Exception):  # a closed terminal must not end the wakes
            self._say(text)

    def say_once(self, text: str) -> None:
        """Trouble with the host itself. The process that runs this loop shows it to a person: tz mail may be what is broken."""
        if self.clock() - self.told.get(text, -REMIND) >= REMIND:
            self.told[text] = self.clock()
            self.say(PERSON + text)

    @contextlib.contextmanager
    def guard(self, what: str, seat: str = "") -> Iterator[None]:
        """One seat's surprise must not leave every other seat asleep."""
        try:
            yield
        except Exception as err:  # noqa: BLE001
            text = f"{what}: {type(err).__name__}: {err}"[:300]
            self.say_once(text)
            with contextlib.suppress(Exception):
                if seat:
                    self.save({**self.get(seat), "note": text})  # so ls shows it too

    @contextlib.contextmanager
    def _lock(self) -> Iterator[None]:
        """start, stop and each pass take turns, so a seat never gets two sessions and a stopped seat is not woken."""
        with open(os.path.join(self.folder, "seats.lock"), "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            yield

    def _path(self, seat: str) -> str:
        if not SEAT.fullmatch(seat or ""):
            raise HostError(f"{seat!r} is not a seat name")
        return os.path.join(self.folder, f"{seat}.json")

    def save(self, rec: dict[str, Any]) -> None:
        path = self._path(rec["seat"])
        with open(path + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(rec, fh, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(path + ".tmp", path)

    def get(self, seat: str) -> dict[str, Any]:
        try:
            with open(self._path(seat), encoding="utf-8") as fh:
                rec = {**NEW, **json.load(fh)}
                if rec.get("seat") != seat or rec.get("harness") not in self.harnesses or not all(isinstance(rec.get(k), str) for k in ("session", "cwd")):
                    raise ValueError("not a seat file")
                return rec
        except OSError:
            raise HostError(f"no hosted seat {seat}") from None
        except (ValueError, TypeError):
            raise HostError(f"cannot read {self._path(seat)}, so {seat} is not woken") from None

    def recs(self) -> list[dict[str, Any]]:
        out = []
        for f in sorted(os.listdir(self.folder)):
            if f.endswith(".json"):
                try:
                    out.append(self.get(f[:-5]))
                except HostError as err:  # one bad file must not stop the other seats
                    self.say_once(str(err))
        return out

    def start(self, rec: dict[str, Any], prompt: str) -> dict[str, Any]:
        with self._lock():
            if rec["seat"] == "tz-host":
                raise HostError("tz-host is the name this host's own messages come from. Pick another")
            if os.path.exists(self._path(rec["seat"])):
                raise HostError(f"{rec['seat']} already has a session. Open it: tz host open {rec['seat']}")
            self.join(rec)  # before the session: mail to a seat that never joined goes to a bare name, and nobody would be woken
            sid = self.harnesses[rec["harness"]].start(rec, first_text(rec["seat"], rec["env"]["TZ_FLEET"], prompt, rec["harness"]))
            rec = {**rec, **NEW, "session": sid}
            self.save(rec)
            if rec["harness"] == "codex":  # again, now that it has a session: tz's hooks in Codex get only that id, and act as the seat it is tied to
                with self.guard(f"tz's hooks in {rec['seat']}'s session may act as another seat"):
                    self.join(rec)
            return rec

    def stop(self, seat: str) -> str:
        """The seat is not woken again, whatever happens to the session."""
        with self._lock():
            rec = self.get(seat)
            try:
                closed = "Its session is closed" if self.harnesses[rec["harness"]].stop(rec) else "Its session was not closed here"
            except (HostError, OSError, RpcError, subprocess.SubprocessError) as err:
                closed = f"Its session {rec['session']} may still run ({err})"
            os.replace(self._path(seat), self._path(seat) + f".stopped-{int(self.clock())}")
            return closed

    def again(self, seat: str) -> None:
        """A person opened the seat or ran the host again, so a wake that kept failing is worth a new try soon. This leaves
        a mark for the next pass, because a pass can hold the lock for a whole wake and an open must not wait for that."""
        with contextlib.suppress(OSError):
            open(self._path(seat)[:-5] + ".opened", "w").close()

    def _opened(self, seat: str) -> bool:
        try:
            os.remove(self._path(seat)[:-5] + ".opened")
        except FileNotFoundError:
            return False
        return True

    def states(self, recs: list[dict[str, Any]]) -> dict[str, str]:
        out = {r["session"]: "unknown" for r in recs}
        for name, h in self.harnesses.items():  # each one, every pass: it forgets the seats it is not asked about
            with self.guard(f"cannot look at the {name} sessions"):
                out |= h.states([r for r in recs if r["harness"] == name])
        return out

    def step(self) -> list[str]:
        """One pass. Returns the seats it woke."""
        with self._lock():
            recs, waiting, woke = [], {}, []
            for r in self.recs():
                with self.guard(f"cannot read {r['seat']}'s mail", r["seat"]):
                    waiting[r["seat"]] = self.unread(r)
                    recs.append(r)  # with no mail too: an agent often reads its mail first and stops at a prompt after
            states = self.states(recs)
            for r in recs:
                if self.ending():  # between two seats, so an end waits for one wake at most
                    break
                self.beat()
                with self.guard(f"cannot wake {r['seat']}", r["seat"]):
                    if self._one(r, waiting[r["seat"]], states[r["session"]]):
                        woke.append(r["seat"])
            return woke

    def unread(self, rec: dict[str, Any]) -> list[dict[str, Any]]:
        """The mail that still needs this seat. An ask that a wake quoted and the seat answered is read, whatever it answered
        with: tz's put tool cannot name the ask. One that was never quoted stays, as tz takes any message to the asker as
        the answer to the oldest ask, seen or not."""
        return [r for r in self.mail(rec["seat"]) if not (r.get("answered") and int(r["seq"]) <= rec["shown"])]

    def _one(self, rec: dict[str, Any], rows: list[dict[str, Any]], state: str) -> bool:
        was, saved, woke, now = dict(rec), dict(rec), False, self.clock()
        if self._opened(rec["seat"]) and rec["fails"]:
            rec.update(fails=0, after=now + AGAIN, note="")  # not at once: a Claude session that is opening right now would get a copy
        low, top = min((int(r["seq"]) for r in rows), default=0), max((int(r["seq"]) for r in rows), default=0)
        same = top <= rec["told"]  # nothing new since the last wake
        stuck = low <= rec["told"]  # mail it was woken for is still unread, so newer mail earns no fresh tries: each is a paid turn
        tries = rec["tries"] if stuck else 0
        wait, need = LATER if tries else AGAIN, False  # need: only a person can move it on
        turns = [t for t in rec["turns"] if now - t < DAY]
        sent = {"told": top, "tries": tries + 1, "woke": now, "turns": [*turns, now]}
        if top > rec["seen"]:
            rec.update(seen=top, after=min(rec["after"], now + AGAIN) if tries < 2 and rec["fails"] < FAILS else rec["after"])
        if not rows:
            need = state == "prompt"
            rec.update(tries=0, fails=0, after=0, since=0, note=PROMPT if need else "")
        elif state in ("working", "prompt", "unknown"):
            rec["since"] = 0
            long = same and now - rec["woke"] >= LATER
            rec["note"], need = "", state != "working" or long
            if state != "working" or long or not same:  # else it was woken for this mail and is busy with it
                why = {"working": "mid-turn" + " for over an hour since its last wake" * long, "prompt": PROMPT, "unknown": f"cannot tell whether the session is busy. Open it and look. If it is gone, run stop {rec['seat']}, then start it again"}[state]
                rec["note"] = f"wake held: {why}"
        elif now < rec["after"] and (stuck or rec["fails"] or state == "closed"):
            # too soon after the last wake to trust "idle" or "closed", or backing off after a failure
            need = rec["fails"] >= FAILS
            if 1 < tries < TRIES and not rec["fails"] and rec["after"] - now < LATER - AGAIN:
                rec["note"] = f"{tries} wakes and the mail is still unread. One more try within the hour"
        elif tries >= TRIES:
            need, rec["note"] = True, f"{TRIES} wakes and the mail is still unread. Open the session and look"
        elif len(turns) >= self.cap:
            again = time.strftime("%H:%M", time.localtime(turns[-self.cap] + DAY)) if self.cap > 0 else "no time"
            need, rec["note"] = True, f"cap reached ({self.cap} wakes in 24 hours). It is woken again at {again}, or after tz host run --cap with a higher number"
        else:
            h = self.harnesses[rec["harness"]]

            def commit() -> None:  # just before the wake is sent. If this cannot be saved, nothing is sent
                saved.update(rec, **sent, shown=max(rec["shown"], int(rows[:SHOWN][-1]["seq"])), fails=0, after=now + wait, since=0, note="")
                self.save(saved)

            try:
                woke = h.wake(rec, state, wake_text(rec["seat"], self.quotes(rows), rec["harness"]), commit)
            except (HostError, OSError, RpcError, subprocess.SubprocessError) as err:
                back = min(MAX_BACKOFF, BACKOFF * 2 ** min(rec["fails"], 11))
                if isinstance(err, Unsure):
                    rec.update(sent)
                else:
                    wait = back
                rec["turns"] = saved["turns"]  # if it was sent, it may have cost a turn, whatever the harness said after
                rec.update(fails=rec["fails"] + 1, after=now + wait, note=f"wake failed, next try at {time.strftime('%H:%M:%S', time.localtime(now + wait))}: {err}"[:300])
                need = rec["fails"] >= FAILS
            else:
                if woke:
                    rec = dict(saved)
                else:
                    rec["since"] = rec["since"] or now
                    held = now - rec["since"]
                    paced = held > QUIET and state == "idle" and rec["seat"] in self.hooked()
                    need = held > QUIET + (BURST_S if paced else 0)  # a hook that still waits has at most this long to go
                    rec["note"] = f"{state} with unread mail for over {QUIET:g}s. {h.hint(rec)}" if need else \
                        f"tz's Stop hook holds this mail for now. It wakes a session at most {BURST} times in {BURST_S / 60:g} minutes" if paced else ""
        if need:
            span, last = self.needy.get(rec["seat"], (0.0, now))
            span += min(now - last, TELL)  # the time nobody looked, as when the Mac slept, says nothing
            self.needy[rec["seat"]] = span, now
            rec["lost"] = rec["lost"] or span >= LOST  # kept over a restart of this loop, until a good look
        else:
            self.needy.pop(rec["seat"], None)
            rec["lost"] = False
        if not need:
            rec["tell"] = 0
        elif not rec["tell"]:
            rec["tell"] = now + TELL
        elif 0 < rec["tell"] <= now:
            self.say(f"{PERSON}{rec['seat']} needs a person: {rec['note']}")  # on this screen too: the seat that gets the message may be closed
            try:
                self.tell(rec, rec["note"])
                rec["tell"] = -1  # told once, until it moves on and needs a person again
            except Exception as err:  # noqa: BLE001
                rec["tell"] = now + REMIND
                self.say(f"could not tell anyone about {rec['seat']}: {err}"[:300])
        remind = rec["note"] and (rec["note"] != was["note"] or now - rec["said"] >= REMIND)
        if remind:
            rec["said"] = now
        if rec != saved:
            self.save(rec)
        if woke:
            self.say(f"woke {rec['seat']} ({state}) for {len(rows)} message(s), try {tries + 1}")
        elif remind:
            self.say(f"{rec['seat']}: {rec['note']} ({len(rows)} unread)")
        return woke

    def run(self, poll: float, nap: Callable[[float], None] = time.sleep) -> None:
        while not self.ending():
            self.beat()
            began = self.clock()
            with self.guard("this pass failed"):
                self.step()
            if self.clock() - began > GAP:
                self.say_once(f"a pass took over {GAP:g}s, so killed Claude sessions are not woken. Host fewer folders, or check why claude is slow")
            nap(min(poll, GAP / 2))

    def ls(self) -> list[dict[str, Any]]:
        recs = self.recs()
        states = self.states(recs)
        for r in recs:
            if not r["note"] and states[r["session"]] == "prompt":
                r["note"] = PROMPT
            if not r["note"] and states[r["session"]] in ("idle", "closed") and not self.unread(r) and (n := self.owed(r["seat"])):
                r["note"] = f"read its mail but still owes {n} answer(s). Open the session and look"
        return [{"seat": r["seat"], "harness": r["harness"], "session": r["session"], "cwd": r["cwd"],
                 "open": None if states[r["session"]] == "unknown" else states[r["session"]] != "closed", "state": states[r["session"]], "mail": len(self.unread(r)),
                 "note": r["note"], "attach": open_line(r)} for r in recs]


def fleet_mail(fleet: str) -> Callable[[str], list[dict[str, Any]]]:
    """Unread mail worth a wake, read from the log file by the same rules as `tz wait --mail`. This marks nothing as read."""
    from ..cli.wake import Mail, worth
    from ..daemon.paths import fleet_log_path

    path, seats = fleet_log_path(fleet), {}

    def mail(seat: str) -> list[dict[str, Any]]:
        box = seats.setdefault(seat, Mail(seat, path))
        box.refresh()
        return [{**r, "body": box.bodies.get(r["id"], r["head"]), "answered": r["id"] in box.answered} for r in box.pending() if worth(r)]

    return mail


def fleet_owed(fleet: str) -> Callable[[str], int]:
    """Open asks under ask/<seat>/. A seat can read an ask, stop, and look idle."""
    from ..cli.verbs import _find

    return lambda seat: sum(1 for r in _find(fleet, None, {"key": f"ask/{seat}/", "limit": 100}) if r.get("status") == "active" and str(r.get("key", "")).startswith(f"ask/{seat}/"))


def _tz(words: list[str], env: dict[str, str], cwd: str | None = None) -> None:
    """One tz verb as another seat. A process of its own, because a seat's name comes from its environment. The session
    this command was typed in is left out, or it would be tied to that seat."""
    from ..daemon.autostart import _HARNESS_ENV

    p = subprocess.run([*TZ, *words], env={k: v for k, v in os.environ.items() if k not in _HARNESS_ENV} | env, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    if p.returncode:
        raise HostError((p.stderr or p.stdout).strip()[-200:])


def fleet_join(rec: dict[str, Any]) -> None:
    try:  # not tz brief, and not a value it had before: neither brings back a closed seat, and askers are then told nobody is there
        env = rec["env"] | {"TZ_HARNESS": rec["harness"]} | ({"CODEX_THREAD_ID": rec["session"]} if rec["harness"] == "codex" and rec.get("session") else {})
        _tz(["me", f"host=tz-host, started {time.time():.3f}", "--json"], env, rec["cwd"])  # --json: tz then keeps what it says once to a session, like a new direction, for the session itself
    except HostError as err:
        raise HostError(f"{rec['seat']} could not join the fleet: {err}") from None


def fleet_tell(rec: dict[str, Any], text: str) -> None:
    """One tz message, from the seat name tz-host, to the seat that started this one."""
    if not rec.get("boss"):
        raise HostError("started from no seat, so only this terminal and tz host show it")
    _tz(["send", rec["boss"], f"tz host: {rec['seat']} needs a person. {text}. Look: {open_line(rec)}"], {**rec["env"], "TZ_AGENT": "tz-host"}, rec["cwd"])


def run_host(a: argparse.Namespace) -> int:
    """`tz host`: start, run, open, stop, and the list when no action is named."""
    from ..cli.verbs import _held_agent
    from ..cli.wake import _quotes, waiting
    from ..daemon.paths import fleet_dir

    if a.home:  # the sessions, the loop and every tz call below get it from the environment
        os.environ["TZ_HOME"] = os.path.abspath(os.path.expanduser(a.home))
    if os.environ.get("PYTHONPATH"):  # they run in other folders
        os.environ["PYTHONPATH"] = os.pathsep.join(map(os.path.abspath, os.environ["PYTHONPATH"].split(os.pathsep)))
    action = a.action or "list"
    say = (lambda t: print(t, flush=True)) if action == "loop" else (lambda t: print(f"tz host: {t}", file=sys.stderr, flush=True))
    folder = os.path.join(fleet_dir(a.fleet), "host")
    if action == "list" and not os.path.isdir(folder):  # a look makes no folder, so a mistyped fleet stays unknown
        return _list([], True, a.json)
    try:
        host = Host(folder, {"codex": Codex(), "claude": Claude()}, fleet_mail(a.fleet), say, fleet_owed(a.fleet), fleet_join,
                    tell=fleet_tell, cap=getattr(a, "cap", CAP), hooked=lambda: waiting(a.fleet, None, hosts=False), quotes=lambda rows: _quotes(a.fleet, None, rows))
        if action == "start":
            env = {k: os.environ[k] for k in ("TZ_HOME", "TZ_FLEET_HOME", "XDG_STATE_HOME", "PYTHONPATH", "TZ_TELEMETRY") if k in os.environ}
            rec = host.start({"seat": a.seat, "harness": a.harness, "cwd": os.path.abspath(a.cwd), "model": a.model, "effort": a.effort, "approval": a.approval,
                              "sandbox": a.sandbox, "settings": a.settings, "args": a.extra, "boss": a.tell or _held_agent(a.fleet), "env": {**env, "TZ_FLEET": a.fleet, "TZ_AGENT": a.seat},
                              "relay": [*TZ, "relay", "--fleet", a.fleet]}, a.task)
            print(f"ok host started {a.seat}: session {rec['session']}")
            if not running(folder):
                print("next: tz host run (nothing wakes it until that runs)")
        elif action == "list":
            return _list(host.ls(), running(folder), a.json)
        elif action == "open":
            _open(host, a.seat)
        elif action == "stop":
            print(f"ok host stopped {a.seat}: it is no longer woken. {host.stop(a.seat)}. The conversation is kept")
        elif action == "run":
            return _run(host, a, a.tell or _held_agent(a.fleet), say)
        else:
            return _loop(host, a)
    except HostError as err:
        return fail("host", err, "tz host")
    return 0


def _list(rows: list[dict[str, Any]], up: bool, as_json: bool) -> int:
    if as_json:
        print(json.dumps(rows, indent=1))
        return 0
    for r in rows:
        print(f"{r['seat']:<16} {r['harness']:<7} {r['state']:<8} {r['mail']} mail  {r['note']}".rstrip() + f"\n  open it: {r['attach']}")
    if not rows:
        print('no hosted seats. Start one: tz host start helper --harness claude "Wait for mail."')
    elif not up:
        print("tz host run is not running, so no closed session is woken")
    return 0


def _open(host: Host, seat: str) -> None:
    """Replace this process with the harness's own screen on that session."""
    rec = host.get(seat)
    host.again(seat)
    h = host.harnesses[rec["harness"]]
    if h.states([rec])[rec["session"]] == "closed":
        h.load(rec)
    cmd, env = h.attach(rec)
    os.chdir(rec["cwd"])
    env = {**os.environ, **env}
    if env.get("TERM_PROGRAM") == "Apple_Terminal":  # it reads 24-bit color codes as white and pink backgrounds. Without these it gets 256 colors
        env.pop("COLORTERM", None), env.pop("FORCE_COLOR", None)
    os.execvpe(cmd[0], cmd, env)


def _run(host: Host, a: argparse.Namespace, boss: str, say: Callable[[str], None]) -> int:
    def tell(text: str) -> None:
        _tz(["send", boss, f"tz host: {text}"], {"TZ_FLEET": a.fleet, "TZ_AGENT": "tz-host"})

    for f in os.listdir(host.folder):
        if f.endswith(".json") and SEAT.fullmatch(f[:-5]):
            host.again(f[:-5])
    return keep(host.folder, [*TZ, "host", "loop", "--fleet", a.fleet, "--by", str(os.getpid()), "--poll", str(a.poll), "--cap", str(a.cap)], tell, say)


def _loop(host: Host, a: argparse.Namespace) -> int:
    """The child of `tz host run`. It prints for that process, never for a person."""
    host.beat = lambda: host.say(BEAT)
    try:
        lock = take(os.path.join(host.folder, "run.lock"), LONGEST, lambda: host.say("waiting for an earlier loop to finish its last wake"))
    except OSError as err:
        host.say(f"{PERSON}The wakes cannot start: {err}")
        return 1
    if not lock:
        host.say("an earlier loop still holds this fleet")
        return 1
    asked: list[int] = []
    signal.signal(signal.SIGTERM, lambda *_: asked.append(1))  # finish the pass, so a wake is not cut in half
    host.ending = lambda: bool(asked) or os.getppid() != a.by  # with nobody to read it, it ends too, so a new run finds the fleet free
    host.run(a.poll)
    return 0

"""What `tz host run` does around the wake loop: start it again when it dies, read what it says, and tell a person.

The loop is a child process. It dies with this one, and a lock allows one of these on a fleet, so there are never two.
A restart costs nothing by itself: each wake is saved in the seat's file before it is sent, so a loop that keeps
crashing still gets only the tries and the 24-hour cap that one steady loop gets.
"""
from __future__ import annotations

import contextlib
import fcntl
import os
import select
import signal
import subprocess
import sys
import time
from typing import Any, Callable

DELAY, MAX_DELAY = 2.0, 300.0  # before a restart: 2 s, 8 s, 32 s, 128 s, 5 min
DEATHS, WINDOW = 5, 3600.0  # restarts in one hour. After that it stays down and says so
HANG = 300.0  # the loop marks every pass and every seat. Silent for longer than this, it is stuck, and is started again
LONGEST = 90.0  # one wake can take this long: a 60 s call and a 20 s look. Whoever ends or replaces a loop waits for it
AGAIN = 3600.0  # the same trouble is shown to a person again after this
PERSON, BEAT = "! ", "\0"  # how the loop marks a line that a person must see, and that it is alive


def notify(text: str) -> None:
    """A macOS notification. It needs no tz, no login and no disk space. TZ_HOST_NOTIFY names another command to run instead."""
    if cmd := os.environ.get("TZ_HOST_NOTIFY"):
        args = [cmd, text]
    elif sys.platform == "darwin":  # the text is an argument, never part of the script
        args = ["osascript", "-e", "on run a", "-e", 'display notification (item 1 of a) with title "tz host"', "-e", "end run", text]
    else:
        raise OSError("no notifications on this system")
    subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=20, check=True)


class Keeper:
    def __init__(self, cmd: list[str], notify: Callable[[str], None], tell: Callable[[str], None], say: Callable[[str], None], clock: Callable[[], float] = time.monotonic) -> None:
        self.cmd, self.notify, self.tell, self._say, self.clock = cmd, notify, tell, say, clock  # monotonic: a Mac's sleep does not count
        self.stopping = self.now = False  # now: do not wait for the wake it is in
        self.shown: dict[str, float] = {}

    def say(self, text: str) -> None:
        with contextlib.suppress(Exception):  # a closed terminal must not end the wakes
            self._say(text)

    def once_said(self, text: str) -> None:
        if text not in self.shown:
            self.shown[text] = self.clock()
            self.say(text)

    def person(self, text: str) -> None:
        self.say(text)
        if self.clock() - self.shown.get(text, -AGAIN) < AGAIN:
            return
        try:
            self.notify(text)
            self.shown[text] = self.clock()
        except Exception as err:  # noqa: BLE001
            self.say(f"could not show a notification: {err}"[:200])

    def once(self) -> tuple[int, str]:
        """Start the loop and read it until it ends. Its exit code, and its last words."""
        p = subprocess.Popen(self.cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)  # own session: Ctrl-C comes here first
        assert p.stdout
        fd, rest, last, beat = p.stdout.fileno(), b"", "", self.clock()
        while True:
            if self.stopping:
                p.terminate()
                end = self.clock() + LONGEST
                while p.poll() is None and self.clock() < end and not self.now:
                    if self.clock() > end - LONGEST + 2:
                        self.once_said("finishing the wake it is in. Ctrl-C again to end now")
                    time.sleep(0.1)
                if p.poll() is None:
                    p.kill()
                break
            if select.select([fd], [], [], 0.5)[0]:
                got = os.read(fd, 65536)
                if not got:
                    break
                *lines, rest = (rest + got).split(b"\n")
                for line in lines:
                    text = line.decode("utf-8", "replace")
                    if text == BEAT:
                        beat = self.clock()
                    elif text.startswith(PERSON):
                        self.person(text[len(PERSON):])
                    elif text.strip():
                        last = text.strip()
                        self.say(text)
            elif p.poll() is not None:
                break
            if self.clock() - beat > HANG:
                last = f"it was stuck for over {HANG:g} s"
                p.kill()
                break
        code = p.wait()
        p.stdout.close()
        if code < 0 and "stuck" not in last:  # its last line was about something else
            last = f"killed by signal {-code}"
        return code, last

    def run(self, nap: Callable[[float], None] = time.sleep) -> int:
        deaths: list[float] = []
        while not self.stopping:
            code, last = self.once()
            if self.stopping:
                break
            if code == 2:  # it said why, and starting it again would not help
                self.bye(f"The wakes did not start: {last}")
                return 2
            now = self.clock()
            deaths = [t for t in deaths if now - t < WINDOW] + [now]
            if len(deaths) > DEATHS:
                self.bye(f"The wakes stopped {len(deaths)} times in an hour, so they stay off. No closed session is woken until someone runs it again. Last words: {last}"[:400])
                return 1
            wait = min(MAX_DELAY, DELAY * 4 ** (len(deaths) - 1))
            self.say(f"the wakes stopped ({last or f'exit {code}'}). Starting again in {wait:g} s, {len(deaths)} of {DEATHS}")
            end = now + wait
            while not self.stopping and self.clock() < end:
                nap(0.2)
        return 0

    def bye(self, text: str) -> None:
        self.person(text)
        with contextlib.suppress(Exception):
            self.tell(text)


def running(folder: str) -> bool:
    """Is `tz host run` up on this fleet?"""
    try:
        with open(os.path.join(folder, "keep.lock")) as f:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        pass
    return False


def take(path: str, limit: float, waiting: Callable[[], None] = lambda: None) -> Any:
    """The file, locked until it is closed, or None. It tries for a moment at least: `running` holds the lock while it looks."""
    f, end, soon = open(path, "a"), time.monotonic() + limit, time.monotonic() + 1  # noqa: SIM115
    while True:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except BlockingIOError:
            if time.monotonic() > end:
                f.close()
                return None
            if soon and time.monotonic() > soon:
                soon = 0
                waiting()
            time.sleep(0.05)


def keep(folder: str, cmd: list[str], tell: Callable[[str], None], say: Callable[[str], None]) -> int:
    k = Keeper(cmd, notify, tell, say)
    try:
        lock = take(os.path.join(folder, "keep.lock"), 0.5)
    except OSError as err:
        k.person(f"The wakes did not start: {err}")
        return 2
    if not lock:
        say("another tz host already runs on this fleet")
        return 2

    def stop(sig: int, _: Any) -> None:
        k.now = k.stopping and sig == signal.SIGINT  # a script that is stopped with Ctrl-C passes a second signal on, so only a second Ctrl-C counts
        k.stopping = True

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, stop)
    return k.run()

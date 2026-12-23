"""A fleet's log on a machine that joined it: how the machine that writes the log sends it, and how the copy is kept.

    send_log ── {"$from": n, "now": t}, {"$put": sha, "raw": …}, records byte for byte, {"$ready": n}, records … ──► LogCopy

Lines that start with `{"$` are the link's own. What carries them (ssh in `remote`, TLS in `listener`) does not matter here.
A copy is always whole: a resumed one is checked against the log first, and a new one is built beside the old.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import time
from typing import Any, BinaryIO, Callable

MAX_LINE = 64 * 1024 * 1024  # far more than any record: a longer line is not a log
CLOCK_FILE = "link.clock"  # seconds the other machine's clock is ahead
_VALUE = re.compile(rb'"sha":"([0-9a-f]{64})"')


def private(path: str, data: bytes) -> None:
    """Write a file only this user can read, whole or not at all."""
    tmp = f"{path}.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with open(fd, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def send_log(folder: str, have: dict[str, Any], out: BinaryIO, *, keep: Callable[[], None] | None = None, stopped: Callable[[], bool] = lambda: False) -> int:
    """Send the log of `folder` from where the copy described by `have` ends, then each new record, until `out` breaks or
    `stopped`. `keep` runs every two seconds. Returns 3 when the log was replaced, so the other side starts over."""
    path, values = os.path.join(folder, "log.jsonl"), os.path.join(folder, "values")
    sent = {s for s in have.get("values") or () if isinstance(s, str)}

    def say(obj: dict[str, Any]) -> None:
        out.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n")

    def ship(sha: str) -> None:
        if sha not in sent:
            sent.add(sha)
            with contextlib.suppress(FileNotFoundError, UnicodeDecodeError):
                with open(os.path.join(values, sha), encoding="utf-8", newline="") as fh:
                    raw = fh.read()
                say({"$put": sha, "raw": raw})

    with open(path, "rb") as log:
        size = have.get("size")
        size = size if type(size) is int and size > 0 else 0
        head = log.read(size)
        pos = size if len(head) == size and hashlib.sha256(head).hexdigest() == have.get("sha256") else 0
        say({"$from": pos, "now": time.time()})
        if pos and b'"$value"' in head:  # a value the other side lost, or never got before its line dropped
            for sha in _VALUE.findall(head):
                ship(sha.decode())
        del head
        ino, ready, checked = os.fstat(log.fileno()).st_ino, False, time.monotonic()
        log.seek(max(0, pos - 4096))
        tail = log.read(min(pos, 4096))  # the last few records sent
        while not stopped():
            log.seek(pos - len(tail))
            more = log.read()
            if not more.startswith(tail):
                return 3  # what was sent is no longer there: the log was cut or restored in place
            more = more[len(tail):]
            more = more[: more.rfind(b"\n") + 1]  # whole records only
            if more:
                if b'"$value"' in more:
                    for sha in _VALUE.findall(more):
                        ship(sha.decode())
                out.write(more)
                pos += len(more)
                tail = (tail + more)[-4096:]
            if not ready:
                say({"$ready": pos})
            if more or not ready:
                ready = True
                out.flush()
            time.sleep(0.05)
            if time.monotonic() - checked > 2.0:
                checked = time.monotonic()
                if os.stat(path).st_ino != ino:
                    return 3  # another file took its place
                if keep is not None:
                    keep()
    return 0


class LogCopy:
    """The copy in `folder`, for one connection. Send `have` first, then give `take` every chunk that arrives.

    ValueError means the other side sent something wrong: drop the connection. Always `close`."""

    def __init__(self, folder: str) -> None:
        self.folder, self.log = folder, os.path.join(folder, "log.jsonl")
        self.have = self._have()
        self.ready = False  # the copy is whole and in place
        self._buf, self._size, self._whole = b"", 0, False
        self._out: Any = None

    def _have(self) -> dict[str, Any]:
        """What the copy holds: whole records only, so a write cut short is dropped and sent again."""
        try:
            with open(self.log, "rb") as fh:
                data = fh.read()
        except OSError:
            data = b""
        whole = data.rfind(b"\n") + 1
        if whole != len(data):
            os.truncate(self.log, whole)
        try:
            values = [n for n in os.listdir(os.path.join(self.folder, "values")) if len(n) == 64]
        except OSError:
            values = []
        return {"size": whole, "sha256": hashlib.sha256(data[:whole]).hexdigest(), "values": values}

    def take(self, chunk: bytes) -> bool:
        """Store what `chunk` completes. True once, when the copy is whole."""
        self._buf += chunk
        cut = self._buf.rfind(b"\n") + 1
        lines, self._buf = self._buf[:cut].splitlines(keepends=True), self._buf[cut:]
        if len(self._buf) > MAX_LINE:
            raise ValueError("the other machine sent a line without an end")
        batch: list[bytes] = []
        now_whole = False
        for raw in lines:
            if self._out is None:  # a login file may print above the first line
                if raw.startswith(b'{"$from":'):
                    self._begin(json.loads(raw))
            elif not raw.startswith(b'{"$'):
                batch.append(raw)
            else:
                note = json.loads(raw)
                if "$put" in note:
                    self._keep_value(str(note["$put"]), str(note.get("raw") or "").encode("utf-8"))
                elif "$ready" in note:
                    self._size += self._out.write(b"".join(batch))
                    batch = []
                    self._finish(note["$ready"])
                    now_whole = self.ready = True
        if batch:
            self._size += self._out.write(b"".join(batch))
        return now_whole

    def _begin(self, first: dict[str, Any]) -> None:
        self._size = first["$from"]
        if type(first.get("now")) in (int, float):
            private(os.path.join(self.folder, CLOCK_FILE), f"{first['now'] - time.time():.3f}".encode())
        if self._size not in (0, self.have["size"]):
            raise ValueError("the other machine sent a wrong start")
        self._whole = self._size == 0  # a whole copy is built beside the old one
        self._out = open(f"{self.log}.new" if self._whole else self.log, "wb" if self._whole else "ab", buffering=0)

    def _finish(self, size: object) -> None:
        if self._size != size:
            raise ValueError(f"the copy has {self._size} bytes of {size}")
        if self._whole:
            if self.have["size"]:  # not the log this copy came from. It may hold records the other machine lost
                with contextlib.suppress(OSError):
                    os.unlink(f"{self.log}.old")
                with contextlib.suppress(OSError):
                    os.link(self.log, f"{self.log}.old")
            os.replace(f"{self.log}.new", self.log)

    def _keep_value(self, sha: str, raw: bytes) -> None:
        if hashlib.sha256(raw).hexdigest() == sha:
            os.makedirs(os.path.join(self.folder, "values"), mode=0o700, exist_ok=True)
            private(os.path.join(self.folder, "values", sha), raw)

    def close(self) -> None:
        if self._out is not None:
            self._out.close()
        with contextlib.suppress(OSError):
            os.unlink(f"{self.log}.new")  # cut off before it was whole: the old copy stays the one to read

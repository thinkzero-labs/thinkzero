"""Single-writer transactional JSONL log (`v: 2`) with flock lease, torn-line recovery, and tail following."""
import fcntl, hashlib, json, os, time
from typing import Callable, Iterator
from .types import ENVELOPE, V, Busy

HEAD_KIND, MARK_EVERY, GENESIS = "log.head", 64, hashlib.sha256(b"tz log v2").digest()

class Chain:
    """Running hash of every record line: `head` after record n is sha256(head after n-1 + the line as stored).

    So `head` names the whole history up to `seq`, as a git commit names its ancestors. It is kept in memory and
    written down now and then as a `log.head` record, an ordinary v2 record that older readers skip. A mark that
    does not match the lines before it means the log was changed after it was written: `broken` is that span."""
    def __init__(self) -> None: self.head, self.seq, self.marked, self.good, self.marks, self.broken = GENESIS, 0, 0, 0, 0, None
    def add(self, ev: dict, raw: bytes) -> None:
        if ev["kind"] == HEAD_KIND:
            if ev["body"].get("upto") == self.seq and ev["body"].get("sha256") == self.head.hex(): self.good, self.marks = self.seq, self.marks + 1
            elif self.broken is None: self.broken = (self.good + 1, self.seq)
            self.marked = ev["seq"]
        self.head, self.seq = hashlib.sha256(self.head + raw).digest(), ev["seq"]

def stamp(now: float | None = None) -> str:
    ms = int(round((time.time() if now is None else now) * 1000))
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ms // 1000)) + f".{ms % 1000:03d}Z"

def encode_line(event: dict) -> bytes: return (json.dumps(event, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")

def valid_envelope(event: object, expected_seq: int) -> bool:
    return (isinstance(event, dict) and tuple(event.keys()) == ENVELOPE and event["v"] == V and type(event["seq"]) is int and event["seq"] == expected_seq
            and all(isinstance(event[k], str) for k in ("t", "fleet", "kind")) and isinstance(event["body"], dict) and all(event[k] is None or isinstance(event[k], str) for k in ("task", "agent", "trace")))

def _parse_one(raw: bytes, expected_seq: int) -> dict | None:
    try:
        ev = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):  # a line nested too deep is a damaged line, not a crash
        return None
    return ev if valid_envelope(ev, expected_seq) else None

def _loose(raw: bytes) -> object:
    try: return json.loads(raw)
    except (ValueError, RecursionError): return None

def scan_bytes(data: bytes, seq: int = 0, final: bool = True, chain: Chain | None = None) -> tuple[list[dict], int, int, int]:
    events, torn, used, parts = [], 0, 0, data.split(b"\n")
    tail = parts.pop()
    for raw, extra in (*((p, 1) for p in parts), *(((tail, 0),) if tail and final else ())):
        used += len(raw) + extra
        if (ev := _parse_one(raw, seq + 1) if raw else None) is None:
            torn += 1
        else:
            events.append(ev)
            seq += 1
            if chain is not None: chain.add(ev, raw)
    return events, torn, used, seq

def read_log(path: str, since: int = 0) -> tuple[list[dict], int]:
    try:
        with open(path, "rb") as f:
            events, torn, _, _ = scan_bytes(f.read(), seq=0, final=True)
    except FileNotFoundError:
        return [], 0
    return (events if since <= 0 else [e for e in events if e["seq"] > since]), torn

def follow_log(path: str, since: int = 0, stop: Callable[[], bool] | None = None, poll: float = 0.02, timeout: float | None = None) -> Iterator[dict]:
    buf, seq, pos, idle = b"", 0, 0, time.monotonic()
    while True:
        try:
            with open(path, "rb") as f:
                f.seek(pos)
                more = f.read()
        except FileNotFoundError:
            more = b""
        if more:
            pos, buf = pos + len(more), buf + more
            events, _, used, seq = scan_bytes(buf, seq=seq, final=False)
            buf = buf[used:] if used else buf
            for e in (ev for ev in events if ev["seq"] > since):
                idle = time.monotonic()
                yield e
        if (stop is not None and stop()) or (timeout is not None and time.monotonic() - idle > timeout):
            return
        time.sleep(poll)

class Log:
    def __init__(self, path: str) -> None:
        self.path = os.path.abspath(path)
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.lease_path = f"{os.path.realpath(self.path)}.lease"
        lease_fd = os.open(self.lease_path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(lease_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(lease_fd)
            raise Busy(f"{self.path}: another process holds this fleet log") from None
        if os.path.exists(os.path.join(os.path.dirname(self.lease_path), "link.json")):  # `tz join you@host:path` put it there
            os.close(lease_fd)
            raise Busy(f"{self.path} is a copy: this fleet lives on another machine, and only that one writes its log")
        self._lease_fd, self._pid, self._fd, self.tap = lease_fd, os.getpid(), None, None  # tap(ev, line): called after each write, under the writer's lock
        try:
            self._fd = os.open(self.path, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC, 0o600)
            with open(self.path, "rb") as f:
                data = f.read()
            self.chain = Chain()
            self.lines, self.torn, _, self.seq, self._ends_newline = *scan_bytes(data, seq=0, final=True, chain=self.chain), ((not data) or data.endswith(b"\n"))
            if self.torn and any(isinstance(e, dict) and type(e.get("seq")) is int and e["seq"] > self.seq + 1 for e in map(_loose, data.split(b"\n"))):
                raise ValueError(f"{self.path}: a damaged line hides the records after it. Nothing was written. Run tz doctor for the backup to restore")
        except BaseException:
            self.close()
            raise

    def make(self, fleet: str, kind: str, body: dict, *, task: str | None = None, agent: str | None = None, trace: str | None = None, now: float | None = None) -> dict:
        return {"v": V, "seq": self.seq + 1, "t": stamp(now), "fleet": fleet, "kind": kind, "task": task, "agent": agent, "trace": trace, "body": body}

    def append(self, event: dict) -> dict:
        if self._fd is None or event["seq"] != self.seq + 1:
            raise ValueError("the log is closed" if self._fd is None else f"expected seq {self.seq + 1}, got {event['seq']}")
        if os.getpid() != self._pid:
            raise Busy("a forked child process may not write to its parent's log")
        raw = encode_line(event)
        out, was_ended, self._ends_newline, mv = (raw if self._ends_newline else b"\n" + raw), self._ends_newline, False, memoryview(b"")
        mv = memoryview(out)
        try:
            while mv:
                mv = mv[os.write(self._fd, mv):]
        except BaseException:
            self._ends_newline = was_ended if len(mv) == len(out) else False
            raise
        self._ends_newline, self.seq, ev = True, self.seq + 1, json.loads(raw.decode("utf-8"))
        self.chain.add(ev, raw[:-1])
        if self.tap is not None:
            self.tap(ev, raw[:-1])
        return ev

    def mark(self, fleet: str) -> dict:
        """Write the head down, so a later reader can check every line before it."""
        return self.append(self.make(fleet, HEAD_KIND, {"upto": self.seq, "sha256": self.chain.head.hex()}))

    def close(self) -> None:
        self.lines, fd, lease, self._fd, self._lease_fd = [], self._fd, self._lease_fd, None, None
        for h in (h for h in (fd, lease) if h is not None):
            os.close(h)

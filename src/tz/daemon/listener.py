"""A fleet's door to other machines over the network. Standard library only. `netline` is the member's end of it.

    member machine                       the hub
    tz, hooks ══ TLS, one per call ══► Listener ─► signature ─► member_ops.parse ─► the daemon's socket

A person runs `tz join` and pastes an invite, `tzn://host:port/<code>#<pin>`: the code is a one-time invite (`members`), and the pin
is the SHA-256 of the hub's TLS certificate, so no certificate authority is needed. The member makes its own
machine key, and the hub records the public half against the invite. Every connection after that opens with a line
signed by that key, and then carries operations of the member protocol (`member_ops`), nothing else. The listener
checks each against the table and builds the line the daemon gets from what the check returned, so no byte a member
sent reaches the daemon as it came. A machine's connections drop the moment it is revoked.
"""
from __future__ import annotations

import collections
import contextlib
import hashlib
import json
import os
import socket
import ssl
import threading
import time
from typing import Any, Callable

from . import member_ops, members as mb
from .auth import sock_path
from .paths import fleet_dir

MAX_FIRST = 8192  # the first line, read before anyone knows who sent it
MAX_ANSWER = 4 * 1024 * 1024
IDLE_S = 30.0  # a member's connection that is silent this long is closed
MAX_CONNS = 256  # open connections the hub serves at once; more are closed at once
MAX_MACHINE = 128  # of those, from one machine
STRANGERS, STRANGERS_IP, STRANGERS_FAILED = 256, 64, 16  # connections that have not proved who they are: in all, from one address, and from one that failed too often. They have their own places, so they never take a member's, and a newcomer takes the place of the oldest that has said nothing
PROVE_S = 10.0  # for TLS and the first line together, however slowly they come
FAILS, FAIL_WINDOW = 20, 600.0  # failed joins or signatures from one address in this many seconds, then no join from there for that long. A member behind the same router still gets in


def _line(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"


def quick_to_notice(sock: socket.socket) -> None:
    """Find out in about 20 seconds that the other machine is gone, when it never said so. And send small lines at once."""
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for name, val in (("TCP_KEEPIDLE" if hasattr(socket, "TCP_KEEPIDLE") else "TCP_KEEPALIVE", 5), ("TCP_KEEPINTVL", 5), ("TCP_KEEPCNT", 3)):
        if hasattr(socket, name):
            sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), val)


def hang_up(sock: socket.socket) -> None:
    """End a connection another thread uses. That thread wakes, and closes it. `SSLSocket.shutdown` would also take the
    TLS state from under it, so this shuts only the socket below."""
    with contextlib.suppress(OSError):
        socket.socket.shutdown(sock, socket.SHUT_RDWR)


def read_line(sock: socket.socket, most: int, had: bytes = b"", end: float | None = None) -> tuple[bytes, bytes]:
    """The next line, and what came after it in the same read, which is `had` next time. A line that is cut off, or
    longer than `most`, has no end. With `end`, a time on the monotonic clock, the whole line is here by then or it
    raises TimeoutError, however slowly it comes."""
    got = bytearray(had)
    while (cut := got.find(b"\n")) < 0 and len(got) <= most:
        if end is not None:
            sock.settimeout(left(end))
        if not (data := sock.recv(65_536)):
            break
        got += data
    return (bytes(got[:cut + 1]), bytes(got[cut + 1:])) if 0 <= cut <= most else (bytes(got[:most]), b"")


def left(end: float) -> float:
    """Seconds until `end` on the monotonic clock. TimeoutError when it has passed."""
    if (s := end - time.monotonic()) <= 0:
        raise TimeoutError("timed out")
    return s


def log_id_of(path: str) -> str:
    """The fleet's id from its log: sha256 of the salt in `fleet.open`, as the daemon's `log_id`."""
    with contextlib.suppress(OSError), open(path, "rb") as fh:
        for raw in fh:
            with contextlib.suppress(ValueError):
                ev = json.loads(raw)
                if ev.get("kind") == "fleet.open":
                    return hashlib.sha256(str(ev["body"].get("salt") or "").encode()).hexdigest()[:24]
    return ""


def invite_url(host: str, port: int, code: str, pin: str) -> str:
    return f"tzn://{host}:{port}/{code}#{pin}"


def cert_pin(certfile: str) -> str:
    with open(certfile, encoding="ascii") as fh:
        return hashlib.sha256(ssl.PEM_cert_to_DER_cert(fh.read())).hexdigest()


# ---- the hub ----


class Listener:
    """Serve one fleet to member machines on `host:port` over TLS. Run it on the machine that writes the fleet's log."""

    def __init__(self, fleet: str, home: str | None, host: str, port: int, certfile: str, keyfile: str, *, say: Callable[[str], None] | None = None) -> None:
        self.fleet, self.home, self.folder = fleet, home, fleet_dir(fleet, home)
        self.log = os.path.join(self.folder, "log.jsonl")
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        self.ctx.load_cert_chain(certfile, keyfile)
        self.pin = cert_pin(certfile)
        self.srv = socket.create_server((host, port), reuse_port=False)
        self.port = self.srv.getsockname()[1]
        self.say = lambda text: say("".join(c for c in text if c.isprintable())[:300]) if say else None  # some of it is a stranger's words
        self.open: dict[str, set[socket.socket]] = {}
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.new: dict[socket.socket, tuple[str, float]] = {}  # not proved yet, oldest first -> its address and when it came
        self.heard: set[socket.socket] = set()  # of those, the ones whose first line is here and being checked
        self.fails: dict[str, list[float]] = {}

    # -- lifecycle --

    def serve(self) -> None:
        threading.Thread(target=self._watch, name="tz-net-watch", daemon=True).start()
        self.srv.settimeout(0.5)
        while not self.stopped.is_set():
            try:
                raw, addr = self.srv.accept()
            except TimeoutError:
                continue
            except OSError as err:  # a caller that left again, or no files left. The door stays open
                if not self.stopped.wait(0.2):
                    self.say(f"accept: {err.strerror or err}")
                continue
            conn = None
            try:
                conn = self._let_in(raw, addr[0])
                if conn is not None:
                    threading.Thread(target=self._serve_one, args=(conn, addr[0]), name="tz-net-conn", daemon=True).start()
                    continue
            except (OSError, RuntimeError) as err:  # RuntimeError: no more threads
                self.say(f"accept: {err}")
                raw = conn or raw
            with self.lock:
                self.new.pop(raw, None)
            with contextlib.suppress(OSError):
                raw.close()

    def _let_in(self, raw: socket.socket, ip: str) -> ssl.SSLSocket | None:
        """A place for a caller nobody knows yet. When its address has all of its places, or all are taken, the oldest
        that has said nothing makes room, from the address with the most: a member says who it is at once, and a caller
        that holds places and is silent must not keep it out. None when every one of them is being checked."""
        most = STRANGERS_FAILED if self._blocked(ip) else STRANGERS_IP
        with self.lock:
            held = collections.Counter(at for at, _ in self.new.values())
            crowd = ip if held[ip] >= most else max(held, key=lambda at: held[at]) if len(self.new) >= STRANGERS else None
            if crowd is not None:
                out = next((c for c, (at, _) in self.new.items() if at == crowd and c not in self.heard), None)
                if out is None:
                    return None
                del self.new[out]
                hang_up(out)
            raw.settimeout(PROVE_S)
            conn = self.ctx.wrap_socket(raw, server_side=True, do_handshake_on_connect=False)
            self.new[conn] = (ip, time.monotonic())
            return conn

    def _proved(self, conn: socket.socket, machine: str) -> bool:
        """The caller is this member: from a stranger's place to one of the members'."""
        with self.lock:
            if self.new.pop(conn, None) is None:
                return False
            mine = self.open.setdefault(machine, set())
            if len(mine) >= MAX_MACHINE or sum(map(len, self.open.values())) >= MAX_CONNS:
                return False
            mine.add(conn)
            return True

    def _blocked(self, ip: str) -> bool:
        now = time.monotonic()
        with self.lock:
            recent = [t for t in self.fails.get(ip, ()) if t > now - FAIL_WINDOW]
            if recent:
                self.fails[ip] = recent
            else:
                self.fails.pop(ip, None)
            return len(recent) >= FAILS

    def _failed(self, ip: str) -> None:
        with self.lock:
            self.fails.setdefault(ip, []).append(time.monotonic())

    def stop(self) -> None:
        self.stopped.set()
        with contextlib.suppress(OSError):
            self.srv.close()
        with self.lock:
            for conns in (self.new, *self.open.values()):
                for c in conns:
                    hang_up(c)

    def _watch(self) -> None:
        """Hang up on machines that were revoked, and on callers that never said who they are."""
        while not self.stopped.wait(0.5):
            with self.lock:
                for c in [c for c, (_, t) in self.new.items() if time.monotonic() - t > PROVE_S]:
                    hang_up(c)
                for ip in [ip for ip, at in self.fails.items() if at[-1] < time.monotonic() - FAIL_WINDOW]:
                    del self.fails[ip]
            ms = mb.members(self.folder)
            with self.lock:
                for machine, conns in list(self.open.items()):
                    if (ms.get(machine) or {}).get("revoked"):
                        for c in conns:
                            hang_up(c)

    # -- one connection --

    def _serve_one(self, conn: ssl.SSLSocket, ip: str) -> None:
        challenge = mb.new_challenge()
        machine = None
        try:
            conn.do_handshake()
            conn.sendall(_line({"tzn": mb.TZN, "challenge": challenge}))
            first, rest = read_line(conn, MAX_FIRST)
            with self.lock:
                if conn not in self.new:  # it made room for another caller
                    return
                self.heard.add(conn)
            try:
                line = json.loads(first)
                if not isinstance(line, dict):
                    raise ValueError
            except ValueError:
                return self._refuse(conn, "malformed first line")
            if why := mb.wrong_tzn(line.get("tzn"), mb.TZN):  # before the join and the signature, and never counted as a failure
                return self._refuse(conn, why)
            if isinstance(line.get("join"), dict):
                if self._blocked(ip):
                    return self._refuse(conn, "too many failed joins from this address. Try again in 10 minutes")
                if not self._join(conn, line["join"]):
                    self._failed(ip)
                return
            log_id = log_id_of(self.log)
            try:
                machine, rec = mb.verify_signed(self.folder, log_id, line, challenge)
            except mb.Refused as err:
                if isinstance(err, mb.Forged):  # a revoked machine or a wrong clock retries in good faith: no wait for those
                    self._failed(ip)
                    self.say(f"{ip}: {err}")  # here only. The caller is not told whether the name or the key was wrong
                    return self._refuse(conn, "this machine is not in this fleet, or its key is another one. Ask the fleet's owner for a new invite")
                return self._refuse(conn, str(err))
            if not self._proved(conn, machine):
                return self._refuse(conn, f"too many connections from machine {machine}, or the hub is full. Try again in a minute")
            quick_to_notice(conn)
            if line["hello"] != {"ops": {}}:
                return self._refuse(conn, "an invited machine speaks the member protocol only. Update tz there")
            self._ops(conn, rest, machine, rec)
        except (OSError, ssl.SSLError, ValueError):
            pass
        finally:
            with self.lock:
                self.new.pop(conn, None)
                self.heard.discard(conn)
                if machine:
                    self.open.get(machine, set()).discard(conn)
            with contextlib.suppress(OSError):
                conn.close()

    def _refuse(self, conn: socket.socket, why: str) -> None:
        self.say(f"refused: {why}")
        with contextlib.suppress(OSError):
            conn.sendall(_line({"ok": False, "refused": True, "error": why}))

    def _join(self, conn: socket.socket, req: dict[str, Any]) -> bool:
        try:
            got = mb.enroll_machine(self.folder, self.fleet, str(req.get("code") or ""), str(req.get("pub") or ""), str(req.get("want") or ""), str(req.get("computer") or ""))
        except mb.Refused as err:
            self._refuse(conn, str(err))
            return False
        self.say(f"machine {got['machine']} joined, rights {got['rights']}")
        conn.sendall(_line({"ok": True, **got, "fleet": self.fleet, "log_id": log_id_of(self.log)}))
        return True

    def _daemon(self) -> socket.socket:
        path = sock_path(self.folder)
        for attempt in range(2):
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                s.connect(path)
                return s
            except OSError:
                s.close()
                if attempt:
                    raise
                from .autostart import ensure_daemon

                ensure_daemon(self.fleet, home=self.home)
        raise OSError("no daemon")

    def _ops(self, conn: ssl.SSLSocket, rest: bytes, machine: str, rec: dict[str, Any]) -> None:
        """Answer operations of the member protocol, one line each way, until the member hangs up."""
        kind = str((rec.get("rights") or {}).get("kind", member_ops.DEFAULT_KIND))
        conn.settimeout(IDLE_S)
        while True:
            line, rest = read_line(conn, member_ops.MAX_LINE, rest)
            if not line.endswith(b"\n"):
                return self._refuse(conn, f"an operation is one line of at most {member_ops.MAX_LINE} bytes") if line else None
            try:
                got = member_ops.parse(kind, line)
            except member_ops.Refused as err:
                self._refuse(conn, str(err))
                continue
            op = {"op": got["op"], "seat": got["seat"], **({"id": got["id"]} if got["id"] is not None else {}), **got["fields"]}
            conn.sendall(self._run(machine, op))

    def _run(self, machine: str, op: dict[str, Any]) -> bytes:
        """Hand one checked operation to the daemon, which checks it again and runs it. Its answer is one line."""
        with contextlib.suppress(OSError), self._daemon() as inner:
            inner.settimeout(IDLE_S)
            inner.sendall(_line({"tz": 2, "member": {"machine": machine, "op": op}}))
            answer, _ = read_line(inner, MAX_ANSWER)
            if answer.endswith(b"\n"):
                return answer
        return _line({"ok": False, "id": op.get("id"), "error": "the fleet's daemon did not answer, so this may not be done. Look before you send it again"})

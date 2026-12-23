"""The hub's side of `tz invite --machine`: its certificate, and the listener in a process of its own.

`start` writes `listen.json` in the fleet folder: the address members reach, the port, and that the door is open. The
listener starts again with the daemon, on the same port, since every member has that port. `tz stop` stops both.
`close` shuts the door until the next invite.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import resource
import signal
import shutil
import socket
import subprocess
import sys
import time
from typing import Any

from .auth import ensure_face_dir
from .logcopy import private
from .paths import fleet_dir

FILE = "listen.json"
LOCK = "listen.lock"  # held by the listener while it runs, with its pid inside
PORT = 7447  # the first port tried, so a firewall rule can name one
_AT = re.compile(r"(?P<host>[A-Za-z0-9._-]+)(?::(?P<port>\d{1,5}))?")


class ListenError(RuntimeError):
    """The door could not be opened. The text says what to do."""


def saved(folder: str) -> dict[str, Any]:
    try:
        with open(os.path.join(folder, FILE), encoding="utf-8") as fh:
            got = json.load(fh)
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) and isinstance(got.get("host"), str) and type(got.get("port")) is int else {}


def running(folder: str) -> int | None:
    """The listener's pid, or None. The lock says so, never the file: a pid is reused."""
    try:
        fd = os.open(os.path.join(folder, LOCK), os.O_RDWR | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return None
    except OSError:
        raw = os.pread(fd, 20, 0).strip()
        return int(raw) if raw.isdigit() and int(raw) > 1 else None
    finally:
        os.close(fd)


def certificate(folder: str) -> tuple[str, str]:
    """(certificate, key), made once. Every member holds its fingerprint, so a new one would shut them all out."""
    face = ensure_face_dir(folder)
    cert, key = os.path.join(face, "net.crt"), os.path.join(face, "net.key")
    if os.path.isfile(cert) and os.path.isfile(key):
        return cert, key
    if not shutil.which("openssl"):
        raise ListenError("tz needs the openssl program once, to make this computer's certificate. Install openssl, then run this again")
    made = [f"{p}.{os.getpid()}" for p in (cert, key)]
    was = os.umask(0o077)
    try:
        got = subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "7300", "-subj", "/CN=tz",
                              "-keyout", made[1], "-out", made[0]], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
    finally:
        os.umask(was)
    if got.returncode or not all(os.path.isfile(p) for p in made):
        raise ListenError(f"openssl could not make a certificate: {(got.stderr.strip().splitlines() or ['no reason given'])[-1]}")
    os.replace(made[1], key)
    os.replace(made[0], cert)
    return cert, key


def own_address() -> str | None:
    """The address of this computer on its network. Nothing is sent: the system only says which one it would use."""
    with contextlib.suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("192.0.2.1", 9))
        host = s.getsockname()[0]
        return None if host.startswith(("127.", "0.")) else host
    return None


def parse_at(text: str) -> tuple[str, int | None]:
    m = _AT.fullmatch(text.strip())
    if not m or not 0 < int(m["port"] or 1) < 65536:
        raise ListenError(f"--at takes the address others reach this computer by, as host or host:port, not {text!r}")
    return m["host"], int(m["port"]) if m["port"] else None


def _bind(host: str) -> str:
    """Where to listen for calls to `host`. An address of this computer is the only one the door opens on, so a laptop
    that moved to another network is not open there. Behind a name or a router's address it has to be every one."""
    if host == "localhost" or host.startswith("127."):
        return "127.0.0.1"
    try:
        socket.inet_pton(socket.AF_INET, host)
    except (OSError, ValueError):
        return "0.0.0.0"
    return host if _mine(host) else "0.0.0.0"


def away(want: dict[str, Any]) -> bool:
    """Whether the door is for an address this computer does not have now: a laptop on another network."""
    return bool(want.get("bind")) and want["bind"] != "0.0.0.0" and not _mine(want["bind"])


def _mine(host: str) -> bool:
    with contextlib.suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return True
    return False


def start(fleet: str, *, home: str | None = None, at: str | None = None) -> dict[str, Any]:
    """Open the door if it is not open, and return {host, port, pin, started, moved}. `moved` is the address it had
    before, when this computer no longer has that one."""
    from .listener import cert_pin
    from .remote import link_of

    folder = fleet_dir(fleet, home)
    if link := link_of(folder):
        raise ListenError(f"this fleet lives on {link['there']}. Invite from there")
    old = saved(folder)
    host, port = parse_at(at) if at else (old.get("host") if not away(old) else own_address(), None)
    host = host or own_address()
    if not host:
        raise ListenError("this computer has no network address. Say the one others reach it by: --at host")
    port, bind = port or old.get("port") or 0, _bind(host)
    moved = old["host"] if away(old) and old["host"] != host else None
    want = {"host": host, "port": port, "bind": bind, "open": True}
    cert, _ = certificate(folder)
    pid = running(folder)
    if pid and port == old.get("port") and bind == old.get("bind"):
        private(os.path.join(folder, FILE), json.dumps(want).encode())
        return {"host": host, "port": port, "pin": cert_pin(cert), "started": False, "moved": None}
    if pid:
        stop(folder)
    private(os.path.join(folder, FILE), json.dumps(want).encode())
    try:
        _spawn(fleet, home, folder)
    except ListenError:  # leave what was there: a door that never opened is not one to open again
        private(os.path.join(folder, FILE), json.dumps(old or {**want, "port": 0, "open": False}).encode())
        raise
    return {"host": host, "port": saved(folder)["port"], "pin": cert_pin(cert), "started": True, "moved": moved}


def reopen(fleet: str, home: str | None = None) -> None:
    """The daemon calls this when it starts: a door that was open is open again. Does not wait, and never raises."""
    with contextlib.suppress(Exception):
        folder = fleet_dir(fleet, home)
        if saved(folder).get("open") and running(folder) is None:
            _popen(fleet, home, folder)


def _popen(fleet: str, home: str | None, folder: str) -> subprocess.Popen[bytes]:
    from .autostart import _child_env
    from .process import popen_detached

    cmd = [sys.executable, "-P", "-m", "tz.daemon.listen", fleet, os.path.abspath(home) if home else ""]
    return popen_detached(cmd, os.path.join(folder, "listen.log"), _child_env())


def _spawn(fleet: str, home: str | None, folder: str) -> None:
    log = os.path.join(folder, "listen.log")
    size = os.path.getsize(log) if os.path.exists(log) else 0
    proc, end = _popen(fleet, home, folder), time.monotonic() + 10
    while time.monotonic() < end and proc.poll() is None:
        with contextlib.suppress(OSError), open(log, "rb") as fh:
            fh.seek(size)
            if b"listening on" in fh.read():
                proc.returncode = 0  # it outlives this process on purpose
                return
        time.sleep(0.03)
    if proc.poll() is None:
        proc.terminate()
        proc.wait()
    with open(log, "rb") as fh:
        fh.seek(size)
        said = (fh.read().decode("utf-8", "replace").strip().splitlines() or ["no reason given"])[-1]
    raise ListenError(f"the door did not open: {said.removeprefix('tz listen: ')}")


def stop(folder: str, wait: float = 5.0) -> bool:
    """End the listener. `listen.json` stays, so it comes back with the daemon."""
    pid = running(folder)
    if pid is None:
        return False
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGTERM)
    end = time.monotonic() + wait
    while running(folder) is not None and time.monotonic() < end:
        time.sleep(0.03)
    return True


def close(folder: str) -> bool:
    """Shut the door until the next invite. Members keep their place in the fleet."""
    if got := saved(folder):
        private(os.path.join(folder, FILE), json.dumps({**got, "open": False}).encode())
    return stop(folder)


def serve(fleet: str, home: str | None) -> int:
    """The background process."""
    from .listener import Listener

    folder = fleet_dir(fleet, home)
    lock = os.open(os.path.join(folder, LOCK), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("tz listen: already running", file=sys.stderr)
        return 1
    with contextlib.suppress(OSError, ValueError):  # each connection takes two files, and macOS starts a program with room for 256
        _, most = resource.getrlimit(resource.RLIMIT_NOFILE)
        resource.setrlimit(resource.RLIMIT_NOFILE, (2048 if most == resource.RLIM_INFINITY else min(2048, most), most))
    os.ftruncate(lock, 0)
    os.pwrite(lock, f"{os.getpid()}\n".encode(), 0)
    want = saved(folder)
    if not want:
        print("tz listen: nothing to open. Run: tz invite --machine", file=sys.stderr)
        return 1
    cert, key = certificate(folder)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    bind, door = want.get("bind") or _bind(want["host"]), None
    if away(want):
        print(f"tz listen: this computer does not have {bind} now. Waiting until it does", file=sys.stderr, flush=True)
        while away(want):
            time.sleep(5)
    for port in ((want["port"],) if want["port"] else (PORT, 0)):  # a port members already have is the only one that will do
        try:
            door = Listener(fleet, home, bind, port, cert, key, say=lambda m: print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), m, file=sys.stderr, flush=True))
            break
        except OSError as err:
            said = err.strerror or str(err)
    if door is None:
        print(f"tz listen: port {want['port']} is taken here ({said}). Free it, or invite again with --at host:port", file=sys.stderr)
        return 1
    private(os.path.join(folder, FILE), json.dumps({**saved(folder), "port": door.port}).encode())
    print(f"tz listen: listening on {bind}:{door.port}", file=sys.stderr, flush=True)
    try:
        door.serve()
    finally:
        door.stop()
    return 0


if __name__ == "__main__":
    sys.exit(serve(sys.argv[1], sys.argv[2] or None))

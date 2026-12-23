"""HMAC-SHA256 tickets, join codes, key management, and safe file/home resolution."""

from __future__ import annotations

import base64
import errno
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import stat
import time

from ..core.types import valid_name
from .._home import user_home

KEY_BYTES = 32
TICKET_VERSION = 2
MACHINE_TICKET_VERSION = 3  # names a member machine; nothing mints one, and the daemon refuses it
WIRE = 1  # the socket contract. Add 1 when a daemon built before the change would mishandle a call from this CLI
DEFAULT_TTL = 30 * 86400
MAX_CLI_TTL = 365 * 86400
MAX_MCP_TTL = 30 * 86400
MAX_SECRET_FILE_BYTES = 8192

BASE32_ALPHABET = "abcdefghijklmnopqrstuvwxyz234567"
CODE_RE = re.compile(r"[a-z2-7]{4}-[a-z2-7]{4}-[a-z2-7]{4}\Z")


class TicketError(ValueError):
    """Raised when a ticket, key, or join-code file is invalid, expired, or unsafe."""


def default_home() -> str:
    env_home = os.environ.get("TZ_FLEET_HOME") or os.environ.get("TZ_HOME")
    if env_home:
        return os.path.abspath(os.path.expanduser(env_home))
    xdg = os.environ.get("XDG_STATE_HOME")
    base = os.path.expanduser(xdg) if xdg else os.path.join(user_home(), ".local", "state")
    return os.path.abspath(os.path.join(base, "thinkzero", "fleets"))


def resolve_fleet_dir(fleet: object, home: str | os.PathLike[str] | None = None) -> str:
    if isinstance(fleet, str):
        name = fleet
        if home is not None:
            return os.path.join(os.path.abspath(os.path.expanduser(os.fspath(home))), name)
        return os.path.join(default_home(), name)
    name = getattr(fleet, "name")
    if home is not None:
        return os.path.join(os.path.abspath(os.path.expanduser(os.fspath(home))), name)
    hd = getattr(fleet, "home_dir", None)
    if hd is not None:
        p = os.path.abspath(os.path.expanduser(os.fspath(hd)))
        if os.path.basename(p) == name or os.path.exists(os.path.join(p, "log.jsonl")):
            return p
        return os.path.join(p, name) if os.path.exists(os.path.join(p, name)) else p
    fh = getattr(fleet, "home", None)
    if fh is not None:
        return os.path.join(os.path.abspath(os.path.expanduser(os.fspath(fh))), name)
    return os.path.join(default_home(), name)


MAX_SUN_PATH = 104  # macOS AF_UNIX sun_path limit; Linux allows 108


def sock_path(fleet_dir: str | os.PathLike[str]) -> str:
    """The fleet's socket: `<fleet_dir>/face/sock`, or a short `/tmp/tz-<uid>/<hash>.sock` when that is too long to bind."""
    path = os.path.join(os.path.abspath(os.fspath(fleet_dir)), "face", "sock")
    real = os.path.join(os.path.realpath(os.fspath(fleet_dir)), "face", "sock")
    # The real path decides, so /tmp/x and /private/tmp/x name one socket even when only one spelling is too long.
    fits = len(os.fsencode(path)) < MAX_SUN_PATH
    if len(os.fsencode(real)) < MAX_SUN_PATH:
        return path if fits else real
    if fits and _is_socket(path):  # a daemon from before this rule bound the typed path: keep talking to it
        return path
    # Every caller, client or daemon, gets the folder made and checked here: /tmp is shared, so a
    # client must never connect into a folder another user made first.
    short = os.path.join(f"/tmp/tz-{os.getuid()}", hashlib.sha256(os.fsencode(real)).hexdigest()[:16] + ".sock")
    ensure_sock_dir(short)
    return short


def _is_socket(path: str) -> bool:
    try:
        return stat.S_ISSOCK(os.lstat(path).st_mode)
    except OSError:
        return False


def ensure_sock_dir(path: str) -> None:
    """Make the socket's folder, private to this user. Refuse a symlink or a folder someone else owns."""
    parent = os.path.dirname(path)
    try:
        os.mkdir(parent, 0o700)
    except FileExistsError:
        pass
    st = os.lstat(parent)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise TicketError(f"socket folder {parent} is not a folder you own. Set TZ_HOME to a short path you own")
    if stat.S_IMODE(st.st_mode) != 0o700:
        os.chmod(parent, 0o700)


def socket_fleet_dir(socket_path: str | os.PathLike[str]) -> str | None:
    """The fleet folder a `<fleet_dir>/face/sock` path sits in. None for any other socket path, such as the /tmp fallback."""
    face = os.path.dirname(os.path.abspath(os.fspath(socket_path)))
    return os.path.dirname(face) if os.path.basename(os.fspath(socket_path)) == "sock" and os.path.basename(face) == "face" else None


def candidate_fleet_dirs(
    fleet_name: str,
    home: str | os.PathLike[str] | None = None,
    socket_path: str | os.PathLike[str] | None = None,
) -> list[str]:
    if not valid_name(fleet_name):
        raise TicketError(f"invalid fleet name: {fleet_name!r}")
    if home is not None:
        return [os.path.join(os.path.abspath(os.path.expanduser(os.fspath(home))), fleet_name)]

    bases: list[str] = []
    if tz_home := (os.environ.get("TZ_FLEET_HOME") or os.environ.get("TZ_HOME")):
        bases.append(os.path.abspath(os.path.expanduser(tz_home)))
    if xdg := os.environ.get("XDG_STATE_HOME"):
        x = os.path.abspath(os.path.expanduser(xdg))
        bases.extend((os.path.join(x, "thinkzero", "fleets"), os.path.join(x, "tz"), os.path.join(x, "tz", "fleets"), x))
    state = os.path.abspath(os.path.join(os.path.expanduser("~"), ".local", "state"))
    bases.extend((os.path.join(state, "thinkzero", "fleets"), os.path.join(state, "tz"), os.path.join(state, "tz", "fleets")))

    cands = [os.path.join(b, fleet_name) for b in bases]
    if socket_path is not None:
        cands.append(socket_fleet_dir(socket_path))
    return list(dict.fromkeys(c for c in cands if c))


def find_fleet_dir(
    fleet_name: str,
    home: str | os.PathLike[str] | None = None,
    socket_path: str | os.PathLike[str] | None = None,
    *,
    prefer: tuple[str, ...] = ("joins", "sock"),
) -> str:
    cands = candidate_fleet_dirs(fleet_name, home=home, socket_path=socket_path)
    if len(cands) == 1:
        return cands[0]
    for sub in prefer:
        for cand in cands:
            if os.path.exists(sock_path(cand) if sub == "sock" else os.path.join(cand, "face", sub)):
                return cand
    for cand in cands:
        if os.path.isdir(os.path.join(cand, "face")):
            return cand
    return cands[0]


def write_all_fsync(fd: int, data: bytes) -> None:
    mv = memoryview(data)
    while mv:
        mv = mv[os.write(fd, mv) :]
    os.fsync(fd)


def _read_reg_fd(fd: int, max_bytes: int, label: str) -> bytes:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        raise TicketError(f"refusing non-regular file: {label}")
    if st.st_size > max_bytes:
        raise TicketError(f"file exceeds {max_bytes} bytes: {label}")
    chunks: list[bytes] = []
    total = 0
    while chunk := os.read(fd, max_bytes - total + 1):
        total += len(chunk)
        if total > max_bytes:
            raise TicketError(f"file exceeds {max_bytes} bytes: {label}")
        chunks.append(chunk)
    return b"".join(chunks)


def _ensure_private_dir(path: str) -> str:
    if os.path.islink(path):
        raise TicketError(f"refusing symlink directory: {path}")
    os.makedirs(path, mode=0o700, exist_ok=True)
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode):
        raise TicketError(f"not a directory: {path}")
    if stat.S_IMODE(st.st_mode) != 0o700:
        os.chmod(path, 0o700)
    return path


def ensure_face_dir(fleet_dir: str) -> str:
    base = os.path.abspath(os.fspath(fleet_dir))
    os.makedirs(base, mode=0o700, exist_ok=True)
    return _ensure_private_dir(os.path.join(base, "face"))


def read_secret_bytes(path: str, max_bytes: int = MAX_SECRET_FILE_BYTES) -> bytes:
    """Read a regular file without following symlinks or blocking on FIFOs."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as err:
        if err.errno == errno.ENOENT:
            raise FileNotFoundError(path) from None
        raise TicketError(f"cannot safely open {path}: {err}") from None
    try:
        return _read_reg_fd(fd, max_bytes, path)
    finally:
        os.close(fd)


def read_secret_file(path: str, max_bytes: int = MAX_SECRET_FILE_BYTES) -> str:
    try:
        return read_secret_bytes(path, max_bytes=max_bytes).decode("utf-8").strip()
    except UnicodeDecodeError as err:
        raise TicketError(f"invalid UTF-8 in secret file: {err}") from None


def ensure_key(fleet_dir: str) -> bytes:
    """Load or atomically create the 32-byte HMAC secret key at `<fleet_dir>/face/key` (`0o600`)."""
    face_dir = ensure_face_dir(fleet_dir)
    key_path = os.path.join(face_dir, "key")
    try:
        key = read_secret_bytes(key_path, max_bytes=KEY_BYTES)
    except FileNotFoundError:
        key = None
    if key is not None:
        if len(key) != KEY_BYTES:
            raise TicketError(f"invalid key length in {key_path}: expected {KEY_BYTES}, got {len(key)}")
        if stat.S_IMODE(os.lstat(key_path).st_mode) & 0o077:
            raise TicketError(f"insecure permissions on {key_path}")
        return key

    new_key = secrets.token_bytes(KEY_BYTES)
    tmp = os.path.join(face_dir, f".key.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        write_all_fsync(fd, new_key)
    finally:
        os.close(fd)
    try:
        os.link(tmp, key_path)
        return new_key
    except FileExistsError:
        existing = read_secret_bytes(key_path, max_bytes=KEY_BYTES)
        if len(existing) != KEY_BYTES:
            raise TicketError(f"invalid key length in {key_path}") from None
        return existing
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64url(text: str) -> bytes:
    if not text or not text.isascii():
        raise TicketError("invalid base64url token")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (ValueError, TypeError) as err:
        raise TicketError(f"invalid base64url encoding: {err}") from None


def _check_ttl(ttl: object, max_ttl: float | None = None) -> float:
    if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or not math.isfinite(ttl) or ttl <= 0:
        raise TicketError("ttl must be a positive finite number")
    return min(float(ttl), float(max_ttl)) if max_ttl is not None else float(ttl)


def issue_ticket(
    key: bytes, fleet_name: str, agent: str, role: str | None = None, ttl: float = DEFAULT_TTL, *, now: float | None = None, machine: str | None = None
) -> str:
    """A seat's ticket. With `machine`, one that names a member machine. The hub mints none: `verify_ticket` reads the shape so the daemon can refuse it."""
    if not isinstance(key, (bytes, bytearray)) or len(key) != KEY_BYTES:
        raise TicketError("key must be 32 bytes")
    if not valid_name(fleet_name) or not valid_name(agent) or (role is not None and not valid_name(role)):
        raise TicketError("invalid fleet, agent, or role name")
    ttl_s = _check_ttl(ttl)
    t_now = time.time() if now is None else float(now)
    payload: dict = {"v": TICKET_VERSION, "fleet": fleet_name, "agent": agent, "role": role, "exp": int(t_now + ttl_s)}
    if machine is not None:
        if not isinstance(machine, str) or not machine or len(machine) > 64:
            raise TicketError("invalid machine name")
        payload.update(v=MACHINE_TICKET_VERSION, machine=machine)
    body_b64 = _b64url(json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode("utf-8"))
    mac_b64 = _b64url(hmac.new(bytes(key), body_b64.encode("ascii"), hashlib.sha256).digest())
    return f"{body_b64}.{mac_b64}"


def verify_ticket(key: bytes, ticket: object, fleet_name: str, *, now: float | None = None, check_exp: bool = True) -> dict:
    if not isinstance(key, (bytes, bytearray)) or len(key) != KEY_BYTES:
        raise TicketError("key must be 32 bytes")
    if not isinstance(ticket, str) or not ticket or any(c.isspace() for c in ticket):
        raise TicketError("malformed ticket")
    parts = ticket.split(".")
    if len(parts) != 2 or not parts[0] or not parts[1] or not parts[0].isascii() or not parts[1].isascii():
        raise TicketError("malformed ticket")

    body_b64, mac_b64 = parts
    expected = _b64url(hmac.new(bytes(key), body_b64.encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(mac_b64.encode("ascii"), expected.encode("ascii")):
        raise TicketError("invalid ticket signature")
    try:
        payload = json.loads(_unb64url(body_b64).decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as err:
        raise TicketError(f"invalid ticket payload: {err}") from None

    if (
        not isinstance(payload, dict)
        or set(payload.keys()) != ({"v", "fleet", "agent", "role", "exp", "machine"} if payload.get("v") == MACHINE_TICKET_VERSION else {"v", "fleet", "agent", "role", "exp"})
        or type(payload["v"]) is not int
        or payload["v"] not in (TICKET_VERSION, MACHINE_TICKET_VERSION)
        or (payload["v"] == MACHINE_TICKET_VERSION and not (isinstance(payload["machine"], str) and payload["machine"]))
        or payload["fleet"] != fleet_name
        or not valid_name(payload["agent"])
        or (payload["role"] is not None and not valid_name(payload["role"]))
        or type(payload["exp"]) is not int
    ):
        raise TicketError("invalid ticket payload")
    if check_exp and payload["exp"] <= (time.time() if now is None else float(now)):
        raise TicketError("ticket expired")
    return payload


def generate_code() -> str:
    raw = "".join(secrets.choice(BASE32_ALPHABET) for _ in range(12))
    return f"{raw[:4]}-{raw[4:8]}-{raw[8:12]}"


def valid_code(code: object) -> bool:
    return isinstance(code, str) and CODE_RE.fullmatch(code) is not None


def make_invite(
    fleet_dir: str | os.PathLike[str],
    fleet_name: str,
    agent: str,
    role: str | None = None,
    ttl: float = DEFAULT_TTL,
    *,
    max_ttl: float = MAX_CLI_TTL,
    now: float | None = None,
) -> dict:
    capped = _check_ttl(ttl, max_ttl)
    t_now = time.time() if now is None else float(now)
    fdir = os.path.abspath(os.fspath(fleet_dir))
    key = ensure_key(fdir)
    joins_dir = _ensure_private_dir(os.path.join(ensure_face_dir(fdir), "joins"))
    ticket = issue_ticket(key, fleet_name, agent, role=role, ttl=capped, now=t_now)
    until = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(t_now + capped)))
    blob = (ticket + "\n").encode("ascii")

    for _ in range(16):
        code = generate_code()
        path = os.path.join(joins_dir, code)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        except FileExistsError:
            continue
        try:
            write_all_fsync(fd, blob)
        except BaseException:
            os.close(fd)
            try:
                os.unlink(path)
            except OSError:
                pass
            raise
        os.close(fd)
        return {"code": code, "agent": agent, "role": role, "until": until}
    raise TicketError("failed to allocate unique join code")


def read_join_code(fleet_dir: str | os.PathLike[str], code: str) -> str:
    """Safely read `<fleet_dir>/face/joins/<code>` using `O_NOFOLLOW | O_NONBLOCK`."""
    if not valid_code(code):
        raise TicketError("invalid join code format")
    fdir = os.path.abspath(os.fspath(fleet_dir))
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fds: list[int] = []
    try:
        try:
            face_fd = os.open(os.path.join(fdir, "face"), dir_flags)
            fds.append(face_fd)
            joins_fd = os.open("joins", dir_flags, dir_fd=face_fd)
            fds.append(joins_fd)
            file_fd = os.open(code, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=joins_fd)
            fds.append(file_fd)
        except OSError as err:
            if err.errno == errno.ENOENT:
                raise FileNotFoundError(code) from None
            raise TicketError(f"refusing unsafe join code path: {err}") from None
        try:
            return _read_reg_fd(file_fd, MAX_SECRET_FILE_BYTES, code).decode("utf-8").strip()
        except UnicodeDecodeError as err:
            raise TicketError(f"invalid UTF-8 in join code file: {err}") from None
    finally:
        for fd in reversed(fds):
            os.close(fd)


def consume_join_code(fleet_dir: str | os.PathLike[str], ticket: str) -> int:
    """Unlink every `<fleet_dir>/face/joins/<code>` that holds `ticket`, so a join code works once. Returns the count."""
    fdir = os.path.abspath(os.fspath(fleet_dir))
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    want, gone = ticket.encode("ascii", "replace"), 0
    try:
        joins_fd = os.open(os.path.join(fdir, "face", "joins"), dir_flags)
    except OSError:
        return 0
    try:
        for name in os.listdir(joins_fd):
            if not valid_code(name):
                continue
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=joins_fd)
                try:
                    held = _read_reg_fd(fd, MAX_SECRET_FILE_BYTES, name).strip()
                finally:
                    os.close(fd)
                if hmac.compare_digest(held, want):
                    os.unlink(name, dir_fd=joins_fd)
                    gone += 1
            except (OSError, TicketError):
                continue
    finally:
        os.close(joins_fd)
    return gone

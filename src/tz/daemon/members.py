"""Machines that join a fleet from elsewhere: a key per machine, invites that carry rights, and the check on every call.

    the hub                                            a member machine
    face/invites/<code>   one invite, its rights       face/machine.key   its own Ed25519 seed, never sent
    face/members.json     machine -> public key, rights, seats, revoked

A member never holds the fleet key and gets no ticket. It proves who it is by signing each request with its machine key.
A member's seats are named `<name>.<machine>`: its own namespace. It writes only
as those seats, only under the prefixes its invite's kind gives (`member_ops.RIGHTS`), claims only if that kind claims,
only answers mail sent to it, and never steers or holds a role, whatever its invite file says. The daemon holds every
call to this through `Guard`, whichever socket it came in on; the listener checks it once before as well.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import time
from typing import Any

from ..proof import ed25519
from .remote import name_machine
from .auth import (
    CODE_RE,
    TicketError,
    _check_ttl,
    _ensure_private_dir,
    ensure_face_dir,
    generate_code,
    write_all_fsync,
)

MEMBERS_FILE = "members.json"  # in face/
INVITES_DIR = "invites"  # in face/: one file per open invite code
SEED_FILE = "machine.key"  # in face/ on a member: its 32-byte Ed25519 seed
SKEW_MS = 120_000  # a signed request this far from the hub's clock is refused
TZN = 2  # the member protocol: the hub says it with its challenge, a member with each first line. Another is refused with the fix


def wrong_tzn(member: object, hub: object) -> str | None:
    """None when a member and the hub speak the same member protocol. Else what the member reads: which side is older, and
    the fix there. A line with no number is older than any that has one."""
    m, h = (v if type(v) is int else 1 for v in (member, hub))
    if m == h:
        return None
    if m < h:
        return f"this machine's tz is older than the hub's (member protocol {m} here, {h} there). Update tz here: uv tool upgrade thinkzero. Then run the same command again"
    return f"the hub's tz is older than this machine's (member protocol {h} there, {m} here). Ask the fleet's owner to update tz there: uv tool upgrade thinkzero"


class Refused(ValueError):
    """A member's request the hub will not run. The text is the line the member sees."""


class Forged(Refused):
    """A line no member could have sent: no such machine, or not its signature. These count toward an address's wait."""


# ---- the member's own key ----


def machine_seed(folder: str) -> bytes:
    """This machine's Ed25519 seed for the fleet in `folder`, made once and kept `0600`. It never leaves the machine."""
    path = os.path.join(ensure_face_dir(folder), SEED_FILE)
    with contextlib.suppress(FileNotFoundError):
        with open(path, "rb") as fh:
            seed = fh.read(64)
        if len(seed) == 32:
            return seed
    seed = secrets.token_bytes(32)
    tmp = f"{path}.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        write_all_fsync(fd, seed)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    return seed


def public_hex(seed: bytes) -> str:
    return ed25519.public_key(seed).hex()


def _canon(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")


def new_challenge() -> str:
    """What the hub sends first on every connection. The member signs it, so a copied line works on no other connection."""
    return secrets.token_hex(16)


def sign_hello(seed: bytes, log_id: str, machine: str, hello: dict[str, Any], challenge: str, *, now_ms: int | None = None) -> dict[str, Any]:
    """The line a member sends first on each connection: the hello it would send to a local daemon, signed with the hub's challenge."""
    ts = int(time.time() * 1000) if now_ms is None else now_ms
    sig = ed25519.sign(seed, _canon([log_id, machine, challenge, ts, hello]))
    return {"tzn": TZN, "machine": machine, "ts": ts, "hello": hello, "sig": sig.hex()}


# ---- invites ----


def make_machine_invite(fleet_dir: str, fleet_name: str, *, kind: str | None = None, ttl: float = 7 * 86400,
                        label: str | None = None, now: float | None = None) -> dict[str, Any]:
    """A one-time code a person on another machine joins with. Its kind (`member_ops.KINDS`) is its only setting: a
    reporter reports and reads bugs, a collaborator also claims files and writes notes (`member_ops.RIGHTS`). The hub
    checks the kind on every call. The invite also stores what the kind allows, for the member's side to show."""
    from .member_ops import DEFAULT_KIND, KINDS, rights_of

    kind = kind or DEFAULT_KIND
    if kind == "session":
        raise TicketError("a session joins with a session token, not a one-time code")
    if kind not in KINDS:
        raise TicketError(f"no invite kind {kind!r}. Kinds: {', '.join(k for k in KINDS if k != 'session')}")
    t_now, capped = time.time() if now is None else float(now), _check_ttl(ttl, 30 * 86400)
    folder = _ensure_private_dir(os.path.join(ensure_face_dir(fleet_dir), INVITES_DIR))
    rights = rights_of({"kind": kind})
    body = {"v": 3, "fleet": fleet_name, "rights": rights, "exp": int(t_now + capped), "label": label}
    for _ in range(16):
        code = generate_code()
        try:
            fd = os.open(os.path.join(folder, _code_file(code)), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        except FileExistsError:
            continue
        try:
            write_all_fsync(fd, _canon(body))
        finally:
            os.close(fd)
        return {"code": code, "rights": rights, "until": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(body["exp"]))}
    raise TicketError("failed to allocate unique invite code")


def _code_file(code: str) -> str:
    """An open invite's file name: the code's hash, so the hub's disk does not hold a code that works."""
    return hashlib.sha256(code.encode()).hexdigest()


def _computer_id() -> str:
    """A random id kept once per login on this computer, in `<XDG_STATE_HOME>/thinkzero/computer`. Not under TZ_HOME: a
    second fleet home on the same login is the same computer. "" when it cannot be kept: a join then reads as one from
    another computer, on either side, since the check only catches a mistake."""
    path = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state"), "thinkzero", "computer")
    for _ in range(2):
        with contextlib.suppress(OSError, ValueError):
            with open(path, encoding="ascii") as fh:
                if re.fullmatch(r"[0-9a-f]{32}", got := fh.read(64).strip()):
                    return got
        try:  # written whole under a temporary name, then put in place: a crash never leaves a short file
            os.makedirs(os.path.dirname(path), exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".computer-")
            with os.fdopen(fd, "w", encoding="ascii") as fh:
                fh.write(secrets.token_hex(16))
            try:
                try:
                    os.link(tmp, path)
                except FileExistsError:  # another first call got there, or the file is damaged: replace it only if it is still no id
                    with contextlib.suppress(OSError, ValueError):
                        with open(path, encoding="ascii") as fh:
                            if re.fullmatch(r"[0-9a-f]{32}", got := fh.read(64).strip()):
                                return got
                    os.replace(tmp, path)
            finally:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
        except OSError:
            return ""
    return ""


def computer_mark(code: str) -> str:
    """What a join says of the computer it runs on: this login's id hashed with the invite code as key, so it names no
    host or user and no two joins share it. The hub makes the same mark from its own id: equal means the invite was
    opened on the login the fleet runs under. Self-reported, so it catches a mistake and is no lock. "" when this login
    cannot keep an id: the join then sends none."""
    return hmac.new(code.encode(), got.encode(), hashlib.sha256).hexdigest() if (got := _computer_id()) else ""


def _take_invite(fleet_dir: str, code: str, fleet_name: str) -> dict[str, Any]:
    if not isinstance(code, str) or not CODE_RE.fullmatch(code):
        raise Refused("that is not an invite code")
    path = os.path.join(fleet_dir, "face", INVITES_DIR, _code_file(code))
    try:
        with open(path, "rb") as fh:
            body = json.loads(fh.read(8192))
        os.unlink(path)  # works once, even when what follows fails
    except (OSError, ValueError):
        raise Refused("invite code not found or already used. Ask for a new one: tz invite --machine") from None
    if not isinstance(body, dict) or body.get("v") != 3 or body.get("fleet") != fleet_name or not isinstance(body.get("rights"), dict):
        raise Refused("invite code is not for this fleet")
    if int(body.get("exp") or 0) <= time.time():
        raise Refused("invite code expired. Ask for a new one: tz invite --machine")
    return body


# ---- the hub's list of members ----


class _Members:
    """`face/members.json` under an exclusive lock for one read-modify-write."""

    def __init__(self, fleet_dir: str) -> None:
        self.path = os.path.join(ensure_face_dir(fleet_dir), MEMBERS_FILE)
        self.lock = os.path.join(fleet_dir, "face")

    def __enter__(self) -> dict[str, dict[str, Any]]:
        self.fd = os.open(self.lock, os.O_RDONLY)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        self.data = read_members_file(self.path)
        self.before = _canon(self.data)
        return self.data

    def __exit__(self, *exc: object) -> None:
        try:
            if exc[0] is None and _canon(self.data) != self.before:
                tmp = f"{self.path}.{os.getpid()}"
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
                try:
                    write_all_fsync(fd, _canon(self.data))
                finally:
                    os.close(fd)
                os.replace(tmp, self.path)
        finally:
            os.close(self.fd)


def read_members_file(path: str) -> dict[str, dict[str, Any]]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def strict_members(fleet_dir: str) -> dict[str, dict[str, Any]]:
    """members.json for a member's call: no file is no members, and a file the hub cannot read refuses every member."""
    path = os.path.join(fleet_dir, "face", MEMBERS_FILE)
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise Refused("the hub cannot read its list of member machines") from None
    if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
        raise Refused("the hub cannot read its list of member machines")
    return data


def members(fleet_dir: str) -> dict[str, dict[str, Any]]:
    return read_members_file(os.path.join(fleet_dir, "face", MEMBERS_FILE))


def machine_id(public_key: str) -> str:
    """The id machines.json keeps a member under: the same for one key on every call."""
    return hashlib.sha256(bytes.fromhex(public_key)).hexdigest()[:16]


def _name(taken: set[str], want: str) -> str:
    base = re.sub(r"[^A-Za-z0-9._-]", "", want or "")[:40] or "machine"
    if base.casefold().startswith("cs-"):  # `cs-` names are cloud sessions' (`sessions.machine_of`)
        base = "m" + base
    return next(n for i in range(1, 10_000) if (n := base if i == 1 else f"{base}-{i}").casefold() not in taken)


def enroll_machine(fleet_dir: str, fleet_name: str, code: str, public_key: str, wanted: str, computer: str = "") -> dict[str, Any]:
    """Take an invite for a machine's public key: the hub names the machine and records its rights. Returns {machine, rights}.
    `computer` is the join's `computer_mark`. A join without one (an older tz) is taken as before."""
    if not (isinstance(public_key, str) and re.fullmatch(r"[0-9a-f]{64}", public_key)):
        raise Refused("a machine key is 32 bytes of hex")
    if computer and not (isinstance(computer, str) and re.fullmatch(r"[0-9a-f]{64}", computer)):
        raise Refused("a computer mark is 32 bytes of hex")
    if computer and isinstance(code, str) and CODE_RE.fullmatch(code) and (mine := computer_mark(code)) and hmac.compare_digest(computer, mine):  # before the code is spent: it still works elsewhere
        raise Refused(f"this invite was opened under the login the fleet runs under, which needs none: work in a git worktree of the fleet's clone, or run tz here with TZ_FLEET={fleet_name}")
    spent = hashlib.sha256(code.encode()).hexdigest() if isinstance(code, str) else ""
    for name, m in members(fleet_dir).items():  # the same code from the same key again: a join whose answer was lost
        if m.get("code") == spent and m.get("pub") == public_key and not m.get("revoked"):
            return {"machine": name, "rights": m["rights"], "hub": name_machine(fleet_dir, machine_id(public_key), name)[0]}
    invite = _take_invite(fleet_dir, code, fleet_name)
    wanted = re.sub(r"[^A-Za-z0-9_-]+", "-", wanted or "").strip("-")[:40]  # no dot: a member's seats are <name>.<machine>
    if wanted.casefold().startswith("cs-"):  # `cs-` names are cloud sessions' (`sessions.machine_of`): a joiner never takes one
        wanted = "m" + wanted
    with _Members(fleet_dir) as ms:
        if any(m.get("pub") == public_key and not m.get("revoked") for m in ms.values()):
            raise Refused("this machine has already joined. To join again, revoke it first: tz invite --revoke <machine>")
        hub, name = name_machine(fleet_dir, machine_id(public_key), wanted or "machine")
        if name in ms:  # a name an earlier key had, if machines.json was lost: never take over its records
            name = _name({n.casefold() for n in ms} | {hub.casefold()}, wanted)
        ms[name] = {"pub": public_key, "rights": invite["rights"], "label": invite.get("label"), "joined": int(time.time()), "seats": [], "revoked": None, "code": spent}
    return {"machine": name, "rights": invite["rights"], "hub": hub}


def revoke_machine(fleet_dir: str, machine: str) -> dict[str, Any]:
    with _Members(fleet_dir) as ms:
        if machine not in ms:
            raise Refused(f"no machine {machine} has joined this fleet")
        ms[machine]["revoked"] = ms[machine].get("revoked") or int(time.time())
        return dict(ms[machine])


def verify_signed(fleet_dir: str, log_id: str, line: dict[str, Any], challenge: str, *, now_ms: int | None = None) -> tuple[str, dict[str, Any]]:
    """(machine, its record) for a signed first line, or Refused. Checks the key, the clock and this connection's challenge."""
    machine, ts, sig, hello = (line.get(k) for k in ("machine", "ts", "sig", "hello"))
    if not (line.get("tzn") == TZN and isinstance(machine, str) and type(ts) is int and isinstance(sig, str) and isinstance(hello, dict)):
        raise Forged("unsigned or malformed request")
    # The signature first, and the same words for an unknown machine and a bad signature: a stranger learns nothing
    # about which machines joined, were removed or keep the wrong time.
    rec = members(fleet_dir).get(machine)
    try:
        ok = rec is not None and ed25519.verify(bytes.fromhex(rec["pub"]), _canon([log_id, machine, challenge, ts, hello]), bytes.fromhex(sig))
    except (ValueError, KeyError, TypeError):
        ok = False
    if not ok or rec is None:
        raise Forged("request not signed by a machine of this fleet")
    if rec.get("revoked"):
        raise Refused(f"machine {machine} was removed from this fleet. Ask its owner for a new invite")
    now = int(time.time() * 1000) if now_ms is None else now_ms
    if abs(now - ts) > SKEW_MS:
        raise Refused("this machine's clock is more than 2 minutes off the hub's. Set the clock, then try again")
    return machine, rec


# ---- the second wall ----
#
# A member's calls come through `member_ops`, which checks each line against its table. The daemon also sets `Guard` as
# core's `Fleet.member_check`, so each call and each record a member's seat makes meets these rules inside core too.

_READS = {"find", "read", "recv", "agents", "room", "tasks", "wait", "wait_resource", "resources", "score"}
_CLAIMS = {"acquire_resource", "renew_resource", "release_resource", "expire_resource"}


def may_write(rights: dict[str, Any], agent: str, key: object) -> bool:
    """A member writes under its kind's prefixes, and its own bug reports."""
    from .member_ops import rights_of

    if not isinstance(key, str):
        return False
    return key.startswith(f"dogfood/{agent}-") or any(key.startswith(p) for p in rights_of(rights)["prefixes"])


def tool_refusal(machine: str, rights: dict[str, Any], agent: str, tool: object, args: dict[str, Any]) -> str | None:
    """Why a member's seat may not call `tool`, else None. A tool not named here is refused: the list only grows on purpose."""
    from .member_ops import rights_of

    if tool in _READS or tool in ("publish", "send"):  # a record and a mail are checked on what core parsed: `Guard`
        return None
    if tool in _CLAIMS:
        return None if rights_of(rights)["claim"] else f"machine {machine}'s invite may not claim"
    if tool == "leave":
        return None if args.get("agent") in (None, agent) else f"machine {machine} cannot close seat {args.get('agent')}"
    return f"machine {machine} may not use {tool}: an invited machine never steers"


def record_refusal(machine: str, rights: dict[str, Any], agent: str, rec: dict[str, Any]) -> str | None:
    """Why a member's seat may not write this record, as core parsed it ({kind, priority, board, key}), else None.
    A member writes low notes under its kind's prefixes and its own bug reports, never anything that steers."""
    from .member_ops import TYPES, rights_of

    kind, priority, board, key = (rec.get(k) for k in ("kind", "priority", "board", "key"))
    if not isinstance(key, str) or not re.fullmatch(TYPES["key"]["re"], key):
        return f"machine {machine} writes keyed records only, with keys of letters, digits and . _ / @ # : + -"
    if kind != "evidence" or priority != "low" or board is not None:
        return f"machine {machine} writes low notes only: an invited machine never steers"
    if not may_write(rights, agent, key):
        allowed = ", ".join(rights_of(rights)["prefixes"]) or "none"
        return f"machine {machine} may not write {key}: its invite allows keys under {allowed}, and its own reports under dogfood/"
    return None


class Guard:
    """The hub's check on a member machine's seats, set as core's `Fleet.member_check`: (agent, tool, args) -> why not.

    A seat is a member's when `face/members.json` lists it under a machine. Every other seat passes untouched."""

    def __init__(self, fleet_dir: str, fleet: Any = None) -> None:
        self.path, self.fleet = os.path.join(fleet_dir, "face", MEMBERS_FILE), fleet
        self._mark: tuple[int, int] | None = None
        self._ms: dict[str, dict[str, Any]] = {}
        self._seats: dict[str, str] = {}

    def owner(self, agent: str) -> tuple[str, dict[str, Any]] | None:
        try:
            st = os.stat(self.path)
            mark = (st.st_size, st.st_mtime_ns)
        except OSError:
            mark = (0, 0)
        if mark != self._mark:
            try:
                ms = strict_members(os.path.dirname(os.path.dirname(self.path)))
            except Refused:
                ms = {}  # unreadable: no machine is known, so every seat the log marks as a member's is refused
            self._ms, self._mark = ms, mark
            self._seats = {s: m for m, r in ms.items() for s in r.get("seats") or () if isinstance(s, str)}
        m = getattr(getattr(self.fleet, "state", None), "members", {}).get(agent) or self._seats.get(agent)  # the log's mark first: the file can be lost
        return (m, self._ms[m]) if m is not None and m in self._ms else None

    def __call__(self, agent: str, tool: str, args: dict[str, Any]) -> str | None:
        got = self.owner(agent)
        if got is None:
            marked = getattr(getattr(self.fleet, "state", None), "members", {})
            return f"seat {agent} is an invited machine's, and the hub cannot find that machine in its list" if agent in marked else None
        machine, rec = got
        if rec.get("revoked"):
            return f"machine {machine} was removed from this fleet"
        rights = rec.get("rights") or {}
        if tool == "$record":
            return record_refusal(machine, rights, agent, args)
        if why := tool_refusal(machine, rights, agent, tool, args):
            return why
        if tool == "send" and not self._answers(agent, args.get("to"), args.get("re")):
            return f"machine {machine}'s seats only answer mail sent to them"
        return None

    def _answers(self, agent: str, to: object, re_: object) -> bool:
        """A reply to a message `to` sent this seat: the one mail a member's seat sends (`member_ops` checks the same)."""
        msgs = getattr(getattr(getattr(self.fleet, "state", None), "messages", None), "messages", {})
        mid = re_.rsplit("/", 1)[-1] if isinstance(re_, str) and "/msg/" in re_ else None
        m = msgs.get(mid) if mid else None
        return bool(m and m.get("address") == re_ and m.get("from") == to and m.get("target_kind") in ("agent", "name") and m.get("target") == agent)

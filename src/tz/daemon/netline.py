"""Join a fleet on another machine with an invite, over the network, with no SSH. The machine that joins runs this.

`tz join`, given an invite (`tzn://host:port/<code>#<pin>`), makes a key for this machine and trades the code for a
place in the fleet. From then on each tz call here is one TLS connection to the hub, opened with a line signed by that key,
that carries operations of the member protocol (`member_ops`). The hub's certificate must match the pin, so no authority
is asked. This machine never holds the fleet's key, runs no daemon for the fleet and keeps no copy of its log.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import socket
import ssl
import time
from typing import Any, Callable

from ..core.types import valid_name
from . import members as mb
from .listener import MAX_ANSWER, _line, left, log_id_of, quick_to_notice, read_line
from .logcopy import private
from .paths import fleet_dir
from .remote import LinkError, _unset, link_of, set_to, settle, short_host

CONNECT_S = 5.0  # a computer that is there answers a call in less
AT_ONCE = 4  # operations sent before their answers are read: few enough that neither side waits for the other to read
_INVITE = re.compile(r"tzn://(?P<host>[^/\s:\[\]]+|\[[0-9a-fA-F:.]+\]):(?P<port>\d{1,5})/(?P<code>[a-z2-7]{4}-[a-z2-7]{4}-[a-z2-7]{4})#(?P<pin>[0-9a-f]{64})")


class Refused(LinkError):
    """The hub answered, and said no. Dialling again gets the same answer until someone there changes something."""


def _said(text: object) -> str:
    """A line from the other machine, safe to print."""
    return "".join(c for c in str(text) if c.isprintable())[:400]


def _connect(net: dict[str, Any], end: float) -> tuple[ssl.SSLSocket, str]:
    """A TLS connection to the hub whose certificate the invite named, and the challenge the hub sent on it, which this
    machine signs. OSError when nothing answers there by `end`."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE  # the pin says whose certificate it must be, checked below
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    raw = socket.create_connection((net["host"], net["port"]), timeout=left(end))
    try:
        quick_to_notice(raw)
        raw.settimeout(left(end))
        conn = ctx.wrap_socket(raw)
    except BaseException:
        raw.close()
        raise
    if hashlib.sha256(conn.getpeercert(binary_form=True) or b"").hexdigest() != net["pin"]:
        conn.close()
        raise Refused(f"{net['host']}:{net['port']} is not the machine the invite names (its certificate is another one). Nothing was sent. Ask for a new invite")
    try:
        hello = json.loads(read_line(conn, 8192, end=end)[0])
        challenge = str(hello["challenge"])
    except (OSError, ValueError, KeyError, TypeError) as err:
        conn.close()
        raise err if isinstance(err, OSError) else ConnectionResetError("it hung up before it said anything") from None
    if why := mb.wrong_tzn(mb.TZN, hello.get("tzn")):  # nothing is sent to a hub that speaks another member protocol
        conn.close()
        raise Refused(why)
    return conn, challenge


def _knock(net: dict[str, Any], end: float) -> tuple[ssl.SSLSocket, str]:
    """`_connect`, again when the hub hung up at once: it does that when too many call at the same moment."""
    end = min(end, time.monotonic() + CONNECT_S)
    for wait in (0.1, 0.3, 0.6):
        try:
            return _connect(net, end)
        except (ConnectionResetError, BrokenPipeError, ssl.SSLEOFError):
            time.sleep(min(wait, left(end)))
    return _connect(net, end)


def _answer(raw: bytes) -> dict[str, Any]:
    try:
        reply = json.loads(raw)
    except ValueError:
        raise ConnectionError("it hung up without an answer") from None
    if not isinstance(reply, dict) or reply.get("ok") is not True:
        raise Refused(_said(reply.get("error") if isinstance(reply, dict) else "") or "it said no, without a reason")
    return reply


def _ask(net: dict[str, Any], first: Callable[[str], bytes], timeout: float = 15.0) -> dict[str, Any]:
    """One request and its answer. `first` makes the line from the hub's challenge. OSError when nothing was sent."""
    end = time.monotonic() + timeout
    conn, challenge = _knock(net, end)
    with conn:
        try:
            conn.sendall(first(challenge))
            return _answer(read_line(conn, MAX_ANSWER, end=end)[0])
        except OSError as err:
            raise LinkError(f"{net['host']} did not answer ({_said(err)}), so the invite may be used. Run the same tz join here again: it finishes what was cut off") from None


def _free_name(fleet: str, hub: str, log_id: str, now: str, home: str | None) -> str:
    """What the fleet is called here: its own name, unless another fleet on this machine has it. That one is left alone."""
    names = [fleet, *(f"{fleet[:60]}-{hub[:40]}{n}" for n in ("", *(f"-{i}" for i in range(2, 100))))]
    folders = {n: fleet_dir(n, home) for n in names if valid_name(n)}
    for n, folder in folders.items():  # joined before
        if ((link_of(folder) or {}).get("net") or {}).get("log_id") == log_id:
            return n
    return next(n for n, folder in folders.items() if not os.path.lexists(folder) or (n == now and link_of(folder) is None))


def join_invite(url: str, *, directory: str = ".", home: str | None = None) -> dict[str, Any]:
    """Make this checkout share the fleet an invite is for. Everything that can be wrong here is checked before the code is spent."""
    from .autostart import git_top, resolve_repo_fleet
    from .process import git_common_dir

    m = _INVITE.fullmatch(url.strip())
    if not m or not 0 < int(m["port"]) < 65536:
        raise LinkError("that invite is not whole. It looks like tzn://host:port/abcd-efgh-ijkl#<64 letters and digits>. Copy all of it")
    here = git_top(os.path.realpath(directory))
    common = git_common_dir(here) if here else None
    if not here or not common:
        raise LinkError("run this inside the repo you want to share. To get it here: git clone <its address>")
    if (pin := set_to(here)) and not link_of(fleet_dir(pin, home)):
        raise LinkError(_unset(pin))
    now = resolve_repo_fleet(here)[0]
    net: dict[str, Any] = {"host": m["host"].strip("[]"), "port": int(m["port"]), "pin": m["pin"]}
    # the key is kept from before the code is spent until the join is done, so a join that was cut off can be run again
    waiting = os.path.join(os.path.dirname(fleet_dir("x", home)), ".joining")
    os.makedirs(waiting, mode=0o700, exist_ok=True)
    kept = os.path.join(waiting, hashlib.sha256(m["code"].encode()).hexdigest()[:16])
    try:
        with open(kept, "rb") as fh:
            seed = fh.read(64)
    except OSError:
        seed = b""
    if len(seed) != 32:
        private(kept, seed := secrets.token_bytes(32))
    try:
        got = _ask(net, lambda _: _line({"tzn": mb.TZN, "join": {"code": m["code"], "pub": mb.public_hex(seed), "want": short_host(), "computer": mb.computer_mark(m["code"])}}))
    except Refused:
        with contextlib.suppress(OSError):
            os.unlink(kept)
        raise
    except OSError as err:
        raise LinkError(f"nothing answers at {net['host']}:{net['port']} ({err.strerror or err}). The code was not used. Ask whether tz is listening there, and whether this network can reach it") from None
    fleet, machine, log_id = got.get("fleet"), got.get("machine"), got.get("log_id")
    hub = re.sub(r"[^A-Za-z0-9._-]", "", str(got.get("hub")))[:40] or "hub"
    if not (valid_name(fleet) and isinstance(machine, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", machine) and isinstance(log_id, str) and re.fullmatch(r"[0-9a-f]{24}", log_id)):
        raise LinkError(f"{net['host']} did not answer as tz does")
    if link_of(folder := fleet_dir(fleet, home)) is None and log_id_of(os.path.join(folder, "log.jsonl")) == log_id:
        raise LinkError(f"fleet {fleet} lives on this machine, so there is nothing to join. Run: tz init")
    said = got.get("rights") if isinstance(got.get("rights"), dict) else {}
    rights = {"kind": "collaborator" if said.get("kind") == "collaborator" else "reporter", "claim": said.get("claim") is True,
              "prefixes": [p for p in v[:50] if isinstance(p, str)] if isinstance(v := said.get("prefixes"), list) else []}
    net.update(machine=machine, fleet=fleet, log_id=log_id, rights=rights)
    link = {"host": net["host"], "path": "", "sock": "", "here": machine, "there": hub, "net": net}
    name = _free_name(fleet, hub, log_id, now, home)
    link = settle(name, link, {mb.SEED_FILE: seed}, [(common, None)], here, home=home)
    with contextlib.suppress(OSError):
        os.unlink(kept)
    return {**link, "fleet": name, "dir": here, "repos": 1, "ready": True, "may": may(rights)}


def may(rights: dict[str, Any]) -> str:
    """What an invite allows, in words."""
    if rights.get("kind") != "collaborator":
        return "report bugs, read the bug log and answer mail sent to them"
    keys = ", ".join(_said(p) for p in rights.get("prefixes") or ())
    can = [*(["claim files"] if rights.get("claim") else []), *([f"write notes under {keys}"] if keys else []), "report bugs", "read the fleet's records", "answer mail sent to them"]
    return f"{', '.join(can[:-1])} and {can[-1]}" + ("" if rights.get("claim") else ", not claim files")


def ask_hub(fleet: str, seat: str, ops: list[dict[str, Any]], *, home: str | None = None, timeout: float = 15.0) -> list[dict[str, Any]]:
    """Run operations as this machine's `seat` (a bare name), in order, on one connection. Returns each one's result.
    Raises Refused at the first the hub refuses, OSError when it does not answer, so nothing was done, and LinkError
    when the connection drops after something was sent. All of it together takes `timeout` seconds at most."""
    folder = fleet_dir(fleet, home)
    net = (link_of(folder) or {})["net"]
    with open(os.path.join(folder, "face", mb.SEED_FILE), "rb") as fh:
        seed = fh.read(64)
    end, rest = time.monotonic() + timeout, b""
    conn, challenge = _knock(net, end)
    out: list[dict[str, Any]] = []
    with conn:
        try:
            for at in range(0, len(ops), AT_ONCE):
                some = b"".join(_line({**op, "seat": seat}) for op in ops[at : at + AT_ONCE])
                conn.settimeout(left(end))
                conn.sendall(some if at else _line(mb.sign_hello(seed, net["log_id"], net["machine"], {"ops": {}}, challenge)) + some)
                for _ in ops[at : at + AT_ONCE]:
                    line, rest = read_line(conn, MAX_ANSWER, rest, end)
                    got = _answer(line).get("result")
                    out.append(got if isinstance(got, dict) else {})
        except OSError as err:
            raise LinkError(f"the connection to {net['host']} dropped before it answered ({_said(err)}). What you sent may have arrived: look before you send it again") from None
    return out

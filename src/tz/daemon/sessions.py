"""Cloud sessions as joiners: an agent session in a sandbox that cannot hold a connection to the hub.

A prototype, local only. Three parts:

- The token. `make_session_token` makes one multi-use code that many sessions share, kept by its hash in
  `face/session-tokens.json`, until `revoke_session_token`. A session joins with it and a key of its own, which the
  door takes for a day. In a sandbox the token may never reach the agent: a proxy outside it can add the header.
- The door (`Door`): always on, apart from the hub. It holds what sessions send, each line signed with the session's
  key and checked against the member protocol's `session` kind (`member_ops.KINDS`), until the hub takes it. It never
  connects to the hub and holds nothing of the log, so a session reads nothing there.
- The pull (`pull_door`): the hub asks the door for what it holds, outbound, checks every line again with its own
  view of the tokens, and runs it as the session's seat through `member_ops.run`. So the session's records land as an
  invited machine's: marked as data, under its own `session/<id>/` and `note/`, never steering.

What the door is trusted for. The door signs every pull's answer with a key of its own, which the hub pins at its
first pull (or is given), so nothing between them can add a line. The hub checks each line's signature against the key it came with, that its token is
live, that it is newer than the last line it took from that session, and the kind's own rules: which ops, which keys,
the budget. It cannot check that a session really joined with the token, because the token may never reach the
session (a proxy adds it), and the hub keeps only its hash. So the door vouches for that one thing. A door that lies
can write, under a live token's id and within that token's hourly budget, only `session/<id>/` traces and notes as the
hub's rules allow them; it cannot read, steer, claim or reply. Revoking the token stops it at once. Everything taken
from the door lands as an invited machine's seat: data at the lowest trust, which never steers, wakes or stops a seat.
The hub keeps each session's entry in `face/members.json` with the id of the token it came with (12 hex of the
token's hash, never the token), so revoking a token marks every session that used it. The log carries it too: a
session's `session/<id>/start` names that id (the hub refuses one that names another), and lines that reach the hub
after their token was revoked are dropped with one `door/dropped-<token id>` record saying how many. Both the door and the hub hold
each session, and all the sessions of each token, to an hourly share (`member_ops.BUDGET`).

`session/<id>/` keys belong to that session alone, so holding them while the hub is off conflicts with nothing. A held
note lands under the rules in force when the hub takes it: a session cannot replace another writer's note, and the
hub's own seats can replace a session's.

Lines are taken at most once. The hub marks a session's line as taken before it runs it, so a hub that stops between
the two loses that line rather than running it twice.
"""

from __future__ import annotations

import collections
import contextlib
import hashlib
import http.client
import hmac
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from ..proof import ed25519
from . import member_ops as mo
from .members import _Members, _canon, ensure_face_dir

TOKENS_FILE = "session-tokens.json"  # in face/: sha256(token) -> {id, made, revoked, label}
DOOR_FILE = "door.json"  # in face/: {url, epoch, after}; the shared secret is in door.secret
SESSION_MS = 86_400_000  # a session's key works this long, then it joins again
SKEW_MS = 120_000
MAX_BODY = 16_384
MAX_SPOOL, MAX_SPOOL_TOKEN = 20_000, 10_000  # lines a door holds at once, and for one token, so one never fills it for the others
MAX_PULL_BODY = 262_144  # a pull names the hub's tokens, so it may be longer than a session's call
MAX_PULL = 100  # rows a pull hands back; the hub pulls again for the rest
MAX_PULL_ANSWER = MAX_BODY * 32  # and their bytes: half of what `post` reads, so a full pull always parses
OWN_PER_HOUR = 30  # a session's own start and push traces an hour that spend no token share; past it they spend it too
DOOR_PROTO = 1  # every join, send and pull says it as "v", and a door refuses another with the fix (`wrong_door_proto`)
DOOR_VERSION = str(DOOR_PROTO)  # the door's plain GET answers this and nothing more, so a check can tell the door from anything in front of it
KEEP_MS = 2 * SESSION_MS  # the hub forgets a session this long after its last line; the door, a day after its key ran out


class Refused(ValueError):
    """What a session or the hub sees when the door or the hub will not take something."""


class Later(Refused):
    """A refusal that passes: an hour's share spent, a token's sessions for the hour, a full door. The door's answer says
    `"later": true`, so the sandbox holds the line and tries again, whatever the words."""


def wrong_door_proto(theirs: object, route: str) -> Refused | None:
    """None when a request speaks this door's protocol. Else the refusal its sender reads: which side is older, and the fix.
    A door older than a session is `Later`: the session holds its traces until the door is set up again."""
    v = theirs if type(theirs) is int else 0
    if v == DOOR_PROTO:
        return None
    who = "the hub's tz" if route == "/pull" else "this session's tz"
    if v < DOOR_PROTO:
        fix = "Update tz on the hub: uv tool upgrade thinkzero" if route == "/pull" else "Update tz in the environment's setup script: pip install -U thinkzero"
        return Refused(f"{who} is older than the door (door protocol {v} there, {DOOR_PROTO} here). {fix}")
    return Later(f"the door is older than {who} (door protocol {DOOR_PROTO} here, {v} there). Set the door up again from the same tz version")


class Unreachable(Refused):
    """The door could not be reached, or what answered was not a tz door: worth trying again later."""


class WrongDoor(Refused):
    """The door answered, but not as the one this hub knows: another key, or another door protocol."""

    def __init__(self, word: str, text: str) -> None:
        super().__init__(text)
        self.word = word


def _line(text: object) -> str:
    """What a door said, as one line of at most 200 printable characters. Its text is the door's, never the hub's word."""
    return " ".join("".join(c if c.isprintable() else " " for c in str(text)).split())[:200]


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8", "surrogatepass")).hexdigest()


class _Tokens(_Members):
    """`face/session-tokens.json` under the face folder's lock, as members.json is."""

    def __init__(self, fleet_dir: str) -> None:
        super().__init__(fleet_dir)
        self.path = os.path.join(ensure_face_dir(fleet_dir), TOKENS_FILE)


def session_tokens(fleet_dir: str) -> dict[str, dict[str, Any]]:
    from .members import read_members_file

    return read_members_file(os.path.join(fleet_dir, "face", TOKENS_FILE))


def make_session_token(fleet_dir: str, *, label: str | None = None) -> dict[str, Any]:
    """A token any number of cloud sessions join with, until it is revoked. Shown once: the hub keeps only its hash."""
    token = "tzs_" + secrets.token_urlsafe(32)
    h = _hash(token)
    with _Tokens(fleet_dir) as ts:
        ts[h] = {"id": h[:12], "made": int(time.time()), "revoked": 0, "label": label}
    return {"token": token, "id": h[:12]}


def revoke_session_token(fleet_dir: str, token_id: str) -> dict[str, Any]:
    """Stop a token. The hub refuses its sessions' records at once; the door learns it at the hub's next pull."""
    with _Tokens(fleet_dir) as ts:
        hit = next((r for r in ts.values() if r.get("id") == token_id), None)
        if hit is None:
            raise Refused(f"no session token {token_id}")
        hit["revoked"] = hit.get("revoked") or int(time.time())
    with _Members(fleet_dir) as ms:
        for rec in ms.values():
            if (rec.get("rights") or {}).get("token") == token_id:
                rec["revoked"] = rec.get("revoked") or int(time.time())
    return dict(hit)


def signed(seed: bytes, session: str, ts: int, line: dict[str, Any]) -> str:
    return ed25519.sign(seed, _canon(["tz-session", session, ts, line])).hex()


def _verify(pub: str, session: str, ts: object, line: object, sig: object) -> bool:
    try:
        return type(ts) is int and isinstance(sig, str) and ed25519.verify(bytes.fromhex(pub), _canon(["tz-session", session, ts, line]), bytes.fromhex(sig))
    except (ValueError, TypeError):
        return False


def _verify_door(pub: str, nonce: str, epoch: object, rows: object, sig: object) -> bool:
    try:
        return isinstance(sig, str) and ed25519.verify(bytes.fromhex(pub), _canon(["tz-door", nonce, epoch, rows]), bytes.fromhex(sig))
    except (ValueError, TypeError):
        return False


# ---- the door ----


def _spool_rows(path: str) -> list[dict[str, Any]]:
    """The spool's lines, skipping any cut short by a crash: one bad line never stops the door."""
    rows = []
    with contextlib.suppress(FileNotFoundError):
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                with contextlib.suppress(ValueError, TypeError, KeyError):
                    r = json.loads(line)
                    if isinstance(r, dict) and type(r["n"]) is int:
                        rows.append(r)
    return rows


def _recent(times: object, now: int) -> list[int]:
    return [t for t in times if type(t) is int and t > now - 3_600_000] if isinstance(times, list) else []


class Door:
    """The stand-in front door. Its folder holds `door.json` (tokens as the hub last sent them, each session's key) and
    `spool.jsonl` (what sessions sent, numbered). Sessions call `join` and `send`; only the hub, with the shared
    secret, calls `pull`."""

    def __init__(self, folder: str, hub_secret: str) -> None:
        os.makedirs(folder, mode=0o700, exist_ok=True)
        self.folder, self.secret, self.lock = folder, hub_secret, threading.Lock()
        self.state_path, self.spool_path = os.path.join(folder, "door.json"), os.path.join(folder, "spool.jsonl")
        try:
            with open(self.state_path, encoding="utf-8") as fh:
                self.state = json.load(fh)
        except (OSError, ValueError):
            self.state = {"tokens": {}, "sessions": {}, "n": 0}
        # a door that lost its state but kept its spool numbers on from it
        rows = _spool_rows(self.spool_path)
        self.state["n"] = max([int(self.state.get("n") or 0), *(r["n"] for r in rows)])
        self.held = collections.Counter(str(r.get("token")) for r in rows)  # lines waiting, per token
        if not self.state.get("epoch"):  # a new or wiped door names a new epoch, so the hub never drops by an old count
            self.state["epoch"] = secrets.token_hex(8)
            self._save()
        key = os.path.join(folder, "door.key")  # the door signs what it hands the hub; the hub pins its public half
        if not os.path.exists(key):
            with open(os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as fh:
                fh.write(secrets.token_bytes(32))
        with open(key, "rb") as fh:
            self.seed = fh.read(32)
        self.pub = ed25519.public_key(self.seed).hex()
        self.budget = mo.Budget()  # the door's own share per session and per token; the hub keeps its own as well
        self.own: dict[str, list[int]] = {}  # session -> when its own traces came, for OWN_PER_HOUR

    def _save(self) -> None:
        tmp = f"{self.state_path}.{os.getpid()}"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
            json.dump(self.state, fh)
        os.replace(tmp, self.state_path)

    def join(self, token: str | None, body: dict[str, Any], now_ms: int | None = None) -> dict[str, Any]:
        now = int(time.time() * 1000) if now_ms is None else now_ms
        sid, pub = body.get("session"), body.get("pub")
        if not (isinstance(sid, str) and re.fullmatch(mo.SESSION_ID, sid) and isinstance(pub, str) and re.fullmatch(r"[0-9a-f]{64}", pub)):
            raise Refused("a join names a session id and a 32-byte key in hex")
        with self.lock:
            t = self.state["tokens"].get(_hash(token)) if isinstance(token, str) else None
            if not t or t.get("revoked"):
                raise Refused("this session token is not known here or was revoked")
            self.state["sessions"] = {k: v for k, v in self.state["sessions"].items() if v["until"] > now - SESSION_MS}
            had = self.state["sessions"].get(sid)
            if had and had["pub"] != pub and had["until"] > now:
                raise Refused("this session already joined with another key")
            if not had and sum(1 for v in self.state["sessions"].values() if v["token"] == t["id"] and v.get("joined", 0) > now - 3_600_000) >= mo.BUDGET["new_seats_per_hour"]:
                raise Later(f"this session token has started {mo.BUDGET['new_seats_per_hour']} sessions this hour, its most. Try later")
            # `last` outlives a join, so joining again never lets an old line in twice
            self.state["sessions"][sid] = {"pub": pub, "token": t["id"], "until": now + SESSION_MS, "last": had["last"] if had else 0,
                                           "joined": had.get("joined", now) if had else now}
            self._save()
            return {"until": now + SESSION_MS, "token": t["id"]}

    def send(self, body: dict[str, Any], now_ms: int | None = None) -> dict[str, Any]:
        now = int(time.time() * 1000) if now_ms is None else now_ms
        sid, ts, line, sig = (body.get(k) for k in ("session", "ts", "line", "sig"))
        with self.lock:
            s = self.state["sessions"].get(sid) if isinstance(sid, str) else None
            if s is None or not _verify(s["pub"], sid, ts, line, sig):  # type: ignore[arg-type]
                raise Refused("not signed by a session that joined here")
            if s["until"] <= now:
                raise Refused("this session's key has run out. Join again")
            if not any(t["id"] == s["token"] and not t.get("revoked") for t in self.state["tokens"].values()):
                raise Refused("this session token was revoked")
            if abs(now - ts) > SKEW_MS or ts <= s["last"]:  # type: ignore[operator]
                raise Refused("a line is sent once, within 2 minutes of its time")
            if sum(self.held.values()) >= MAX_SPOOL or self.held[s["token"]] >= MAX_SPOOL_TOKEN:
                raise Later("the door is full until the hub pulls")
            try:
                parsed = mo.parse("session", line)  # type: ignore[arg-type]
            except mo.Refused as err:
                raise Refused(str(err)) from None
            try:
                size = len(json.dumps(parsed["fields"], ensure_ascii=False).encode())
                own = _recent(self.own.get(sid), now)
                free = _own_trace(sid, parsed) and len(own) < OWN_PER_HOUR  # a session's start and pushes spend only its own share, up to a point
                if not free:
                    self.budget.spend(f"token {s['token']}", size, False, now=now / 1000)
                self.budget.spend(f"session {sid}", size, False, now=now / 1000)
            except mo.Refused as err:  # only the hour's spend refuses here
                raise Later(str(err)) from None
            if free:
                self.own[sid] = [*own, now]
            self.held[s["token"]] += 1
            s["last"] = ts
            self.state["n"] += 1
            n = self.state["n"]
            with open(self.spool_path, "ab") as fh:
                fresh = fh.tell() == 0
                if not fresh:  # a line cut short by a crash stays on its own line
                    with open(self.spool_path, "rb") as end:
                        end.seek(-1, os.SEEK_END)
                        fresh = end.read(1) == b"\n"
                row = {"n": n, "session": sid, "token": s["token"], "pub": s["pub"], "ts": ts, "joined": s.get("joined", now), "line": line, "sig": sig}
                fh.write((b"" if fresh else b"\n") + json.dumps(row).encode() + b"\n")
                fh.flush()
                os.fsync(fh.fileno())
            self._save()
            return {"n": n}

    def pull(self, secret: str | None, body: dict[str, Any]) -> dict[str, Any]:
        """The hub's call: it sends its tokens and what it has taken, and gets what came after."""
        enc = lambda v: v.encode("utf-8", "surrogatepass")  # noqa: E731
        if not (isinstance(secret, str) and hmac.compare_digest(enc(secret), enc(self.secret))):
            raise Refused("not the hub")
        epoch, after, tokens, nonce = body.get("epoch"), body.get("after", 0), body.get("tokens"), body.get("nonce")
        if type(after) is not int or not isinstance(tokens, dict) or not isinstance(nonce, str):
            raise Refused("a pull says what it has taken and which tokens hold")
        with self.lock:
            self.state["tokens"] = {h: {"id": str(t.get("id")), "revoked": bool(t.get("revoked"))} for h, t in tokens.items() if isinstance(t, dict)}
            self._save()
            # The hub's count means something only for this door's epoch, and never past what this door has numbered.
            taken = after if epoch == self.state["epoch"] and 0 <= after <= self.state["n"] else 0
            rows = [r for r in _spool_rows(self.spool_path) if r["n"] > taken]
            self.held = collections.Counter(str(r.get("token")) for r in rows)
            self.own = {k: v for k, v in self.own.items() if _recent(v, int(time.time() * 1000))}
            tmp = f"{self.spool_path}.{os.getpid()}"  # what the hub has taken leaves the door
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.writelines(json.dumps(r) + "\n" for r in rows)
            os.replace(tmp, self.spool_path)
            size, fit = 0, 0
            for r in rows[:MAX_PULL]:
                size += len(json.dumps(r)) + 2
                if fit and size > MAX_PULL_ANSWER:
                    break
                fit += 1
            rows = rows[:fit]
            sig = ed25519.sign(self.seed, _canon(["tz-door", nonce, self.state["epoch"], rows])).hex()
            return {"v": DOOR_PROTO, "epoch": self.state["epoch"], "records": rows, "door": self.pub, "sig": sig}

    def serve(self, host: str = "127.0.0.1", port: int = 0) -> ThreadingHTTPServer:
        """Serve the door over HTTP. The prototype binds loopback only: a real door sits behind HTTPS with a public certificate."""
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise Refused("the prototype door listens on loopback only")
        door = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def do_GET(self) -> None:  # noqa: N802
                if self.path.rstrip("/") == "":
                    return self._answer(200, {"ok": True, "door": "tz", "version": DOOR_VERSION})
                self._answer(404, {"ok": False, "error": "no such door"})

            def do_POST(self) -> None:  # noqa: N802
                try:
                    self._post()
                except Exception:  # noqa: BLE001 - a door answers, it never drops the line with a trace
                    with contextlib.suppress(OSError):
                        self._answer(500, {"ok": False, "error": "the door failed"})

            def _read(self, most: int) -> bytes | None:
                """The body, sent with a length or in chunks (a proxy may send it either way); None past `most` bytes."""
                if "chunked" in (self.headers.get("Transfer-Encoding") or "").casefold():
                    data = b""
                    while True:
                        n = int(self.rfile.readline(64).split(b";")[0].strip() or b"0", 16)
                        if n == 0 or len(data) + n > most:
                            return data if n == 0 else None
                        data += self.rfile.read(n)
                        self.rfile.readline(8)
                size = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(size) if 0 <= size <= most else None

            def _post(self) -> None:
                most = MAX_PULL_BODY if self.path == "/pull" else MAX_BODY
                try:
                    data = self._read(most)
                except ValueError:
                    data = None
                if data is None:
                    return self._answer(413, {"ok": False, "error": f"a request is at most {most} bytes"})
                try:
                    body = json.loads(data or b"null")
                    if not isinstance(body, dict):
                        raise ValueError
                except (ValueError, RecursionError):
                    return self._answer(400, {"ok": False, "error": "not a JSON object"})
                scheme, _, cred = (self.headers.get("Authorization") or "").strip().partition(" ")
                bearer = cred.strip() or None if scheme.casefold() == "bearer" else None
                try:
                    if (wrong := wrong_door_proto(body.pop("v", None), self.path)) is not None:
                        raise wrong
                    if self.path == "/join":
                        got = door.join(self.headers.get("X-Tz-Token") or bearer, body)
                    elif self.path == "/send":
                        got = door.send(body)
                    elif self.path == "/pull":
                        got = door.pull(bearer, body)
                    else:
                        return self._answer(404, {"ok": False, "error": "no such door"})
                except Refused as err:
                    return self._answer(403, {"ok": False, "error": str(err), **({"later": True} if isinstance(err, Later) else {})})
                self._answer(200, {"ok": True, **got})

            def _answer(self, code: int, obj: dict[str, Any]) -> None:
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("X-Tz-Door", DOOR_VERSION)
                self.end_headers()
                self.wfile.write(data)

        server = ThreadingHTTPServer((host, port), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server


# ---- the hub's pull ----


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would call a 301, 302 or 303's new address with the same headers: the hub's secret or the token with them."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def post(url: str, body: dict[str, Any], headers: dict[str, str] | None = None, timeout: float = 10.0) -> dict[str, Any]:
    """One JSON call. urllib takes HTTPS_PROXY and NO_PROXY from the environment; SSL_CERT_FILE names a proxy's CA.
    A redirect is never followed: whatever moved the door's address is not the door."""
    import ssl

    ctx = ssl.create_default_context(cafile=os.environ.get("SSL_CERT_FILE") or None) if url.startswith("https:") else None
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=ctx))
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json", **(headers or {})}, method="POST")
    try:
        with opener.open(req, timeout=timeout) as resp:
            got = json.loads(resp.read(MAX_BODY * 64))
    except urllib.error.HTTPError as err:
        with err:
            # Only the door's own answer refuses. A redirect, a quota page, an outage, a proxy's block: away, and the trace is held.
            if 300 <= err.code < 400 or err.code == 429 or err.code >= 500 or not err.headers.get("X-Tz-Door"):
                raise Unreachable(f"{url} answered {err.code}, not as the door") from None
            try:
                got = json.loads(err.read(MAX_BODY))
            except ValueError:
                raise Unreachable(f"{url} answered {err.code}, not as the door") from None
    except (ValueError, http.client.HTTPException) as err:  # a sign-in page, a cut body, a bad status line
        raise Unreachable(f"{url} did not answer as a tz door ({type(err).__name__})") from None
    except OSError as err:
        raise Unreachable(f"{url} could not be reached ({err})") from None
    if not isinstance(got, dict) or not got.get("ok"):
        said = str((got or {}).get("error") or "the door refused")
        raise Later(said) if isinstance(got, dict) and got.get("later") is True else Refused(said)
    return got


def _own_trace(sid: str, parsed: dict[str, Any]) -> bool:
    """A session's `start` or `push-…` trace: what says who ran what, kept apart from the token's shared hour."""
    key = parsed["fields"].get("key") if parsed.get("op") == "put" else None
    return isinstance(key, str) and (key == f"session/{sid}/start" or key.startswith(f"session/{sid}/push-"))


def _named_token(text: object) -> object:
    try:
        got = json.loads(text) if isinstance(text, str) else None
    except ValueError:
        return None
    return got.get("token") if isinstance(got, dict) else None


def machine_of(session: str) -> str:
    """The machine name a session's seats carry: `<seat>.cs-<12 of its id>`."""
    return "cs-" + hashlib.sha256(session.encode()).hexdigest()[:12]


class _AtLineTime:
    """The hub's budget, spent at the time a line was written. Cloud sessions' machines and tokens spend only here."""

    def __init__(self, budget: mo.Budget, t: float) -> None:
        self.budget, self.t = budget, t

    def spend(self, machine: str, size: int, mail: bool, now: float | None = None) -> None:
        self.budget.spend(machine, size, mail, now=self.t)


def pull_door(fleet: Any, fleet_dir: str, url: str, secret: str, budget: mo.Budget, tokens: dict[str, str], door_key: str | None = None) -> dict[str, Any]:
    """Take what the door holds into the log. Every line is checked again here: see the module note for what the door
    is trusted for. `door_key` pins the door's public key; without it the hub pins the key of its first pull."""
    path = os.path.join(ensure_face_dir(fleet_dir), DOOR_FILE)
    try:
        with open(path, encoding="utf-8") as fh:
            was = json.load(fh)
        here = was.get("url") == url  # what the hub knows of a door is for that door's address only
        epoch, after = (was.get("epoch"), int(was.get("after", 0))) if here else (None, 0)
        pinned = door_key or (was.get("door") if here else None)
    except (OSError, ValueError, TypeError, AttributeError):
        epoch, after, pinned = None, 0, door_key
    mine = session_tokens(fleet_dir)
    nonce = secrets.token_hex(16)
    got = post(url.rstrip("/") + "/pull", {"v": DOOR_PROTO, "epoch": epoch, "after": after, "nonce": nonce,
                                           "tokens": {h: {"id": t.get("id"), "revoked": bool(t.get("revoked"))} for h, t in mine.items()
                                                      if not t.get("revoked") or int(t["revoked"]) > time.time() - KEEP_MS / 1000}},
               {"Authorization": f"Bearer {secret}"})
    if got.get("v") != DOOR_PROTO:  # a door that does not say it is the one that would let an old door's answer through
        raise WrongDoor("wrong protocol", f"the door speaks door protocol {got.get('v')!r} and this hub {DOOR_PROTO}. Set the door up again from this tz version")
    key = got.get("door")
    if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key) or pinned and key != pinned:
        raise WrongDoor("wrong key", f"the door answered with a key this hub does not know. If that door was set up again on purpose, pass its new key, "
                      f"or remove \"door\" from face/{DOOR_FILE} to take the key of the next pull")
    if not _verify_door(key, nonce, got.get("epoch"), got.get("records"), got.get("sig")):
        raise WrongDoor("wrong key", "the door's answer is not signed by its key")
    if got.get("epoch") != epoch:  # a new or wiped door counts from 0 again
        epoch, after = got.get("epoch"), 0
    live = {t.get("id") for t in mine.values() if not t.get("revoked")}
    gone = {t.get("id") for t in mine.values() if t.get("revoked")}
    done, refused, dropped = 0, [], {}  # dropped: token id -> sessions whose lines came under it after it was revoked
    for r in got.get("records") or []:
        try:
            sid = r["session"]
            if not (isinstance(sid, str) and re.fullmatch(mo.SESSION_ID, sid) and _verify(r["pub"], sid, r["ts"], r["line"], r["sig"])):
                raise Refused("not signed by the session it names")
            if r["token"] not in live:
                if r["token"] in gone:  # only this hub's own revoked ids reach the log, never what a door makes up
                    dropped.setdefault(r["token"], []).append(sid)
                raise Refused("its session token is not live")
            machine = machine_of(sid)
            now = int(time.time() * 1000)
            parsed = mo.parse("session", r["line"])
            at = _AtLineTime(budget, r["ts"] / 1000)  # the hour is counted back from each line, so a hub that wakes late drops nothing
            joined = r.get("joined")  # the cap on new sessions goes by when each joined the door, not by when the hub woke
            joined = joined if type(joined) is int and now - KEEP_MS <= joined <= now + SKEW_MS else now
            with _Members(fleet_dir) as ms:
                for name in [m for m, v in ms.items() if v.get("via") == "door" and not v.get("revoked") and v.get("seen", 0) < now - KEEP_MS]:
                    del ms[name]  # a session long gone: its seat stays in the log, its entry goes
                if machine not in ms and sum(1 for v in ms.values() if v.get("via") == "door" and (v.get("rights") or {}).get("token") == r["token"]
                                             and joined - 3_600_000 < v.get("door_joined", 0) <= joined) >= mo.BUDGET["new_seats_per_hour"]:
                    raise Refused(f"session token {r['token']} has started {mo.BUDGET['new_seats_per_hour']} sessions this hour, its most")
                rec = ms.setdefault(machine, {"pub": r["pub"], "rights": {"kind": "session", "session": sid, "token": r["token"]}, "joined": now // 1000,
                                              "door_joined": joined, "via": "door"})
                rights = rec.get("rights") or {}
                if rights.get("kind") != "session" or rights.get("session") != sid:
                    raise Refused(f"machine {machine} is not this session's")
                if rec.get("revoked"):
                    raise Refused("this session was revoked with its token, and stays out under any token")
                if r["ts"] <= rec.get("last", 0):
                    raise Refused("this line was taken before")
                own = _recent(rec.get("own"), r["ts"])
                free = _own_trace(sid, parsed) and len(own) < OWN_PER_HOUR
                rec.update(pub=r["pub"], last=r["ts"], seen=now, own=[*own, r["ts"]] if free else own)  # taken before it runs: at most once
                rights["token"] = r["token"]  # revoking the token it came with reaches it
                rec = json.loads(json.dumps(rec))
            if parsed["fields"].get("key") == f"session/{sid}/start" and _named_token(parsed["fields"].get("text")) != r["token"]:
                raise Refused("a session's start names the token it came with")
            if not free:  # one share for all of a token's sessions; a session's start and pushes spend it only past OWN_PER_HOUR
                at.spend(f"token {r['token']}", len(json.dumps(parsed["fields"], ensure_ascii=False).encode()), False)
            mo.run(fleet, machine, rec, parsed, tokens, at)
            done += 1
        except OSError:  # a full disk is not this line's fault: the pull ends, and the next round says so
            raise
        except Exception as err:  # noqa: BLE001 - whatever is wrong with one line, core's own refusal included, the lines after it still come in
            refused.append({"n": r.get("n") if isinstance(r, dict) else None, "error": str(err)})
        if isinstance(r, dict) and type(r.get("n")) is int:
            after = max(after, r["n"])
    if dropped:
        from ..core.types import PROGRAM_CALLER

        with fleet._lock:  # one line per token, so a revoke can be matched from the log alone
            for tid, sids in dropped.items():
                if not (isinstance(tid, str) and re.fullmatch(r"[0-9a-f]{12}", tid)):
                    continue
                with contextlib.suppress(Exception):  # the note is best effort: what the hub took is saved below either way
                    fleet.publish({"kind": "evidence", "priority": "low", "body": f"Dropped {len(sids)} records from {len(set(sids))} sessions at the door: session token {tid} was revoked"},
                                  key=f"door/dropped-{tid}", _caller=PROGRAM_CALLER)
    tmp = f"{path}.{os.getpid()}"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
        json.dump({"url": url, "door": key, "epoch": epoch, "after": after}, fh)
    os.replace(tmp, path)
    return {"appended": done, "refused": refused, "after": after, "records": len(got.get("records") or [])}


SECRET_FILE = "door.secret"
STATUS_FILE = "door.status"  # in face/: the last pull's time and result
DOWN_AFTER = 3600.0  # a door that has not answered this long is written in the log, once  # in face/: the secret the hub pulls with, made here and given to the door once
PULL_EVERY = 30.0  # seconds between pulls; one pull every 30 s is under 3,000 calls a day


def door_config(fleet_dir: str) -> dict[str, Any] | None:
    """The door this hub pulls from, or None when none is set."""
    try:
        face = ensure_face_dir(fleet_dir)
        with open(os.path.join(face, DOOR_FILE), encoding="utf-8") as fh:
            got = json.load(fh)
        with open(os.path.join(face, SECRET_FILE), encoding="utf-8") as fh:
            secret = fh.read().strip()
    except (OSError, ValueError, RecursionError):
        return None
    url = got.get("url") if isinstance(got, dict) else None
    return {"url": url, "secret": secret, "door": got.get("door")} if isinstance(url, str) and url and secret else None


def door_status(fleet_dir: str) -> dict[str, Any]:
    """The last pull's time and result, as the daemon's Puller wrote them. Empty before the first pull."""
    try:
        with open(os.path.join(fleet_dir, "face", STATUS_FILE), encoding="utf-8") as fh:
            got = json.load(fh)
        return got if isinstance(got, dict) else {}
    except (OSError, ValueError):
        return {}


def _where(url: object) -> tuple[str, int | None, str]:
    """A door's address as the network sees it: host without case or a final dot, port (the scheme's own when none is
    given) and path. Two spellings of one address are one door; anything else is another."""
    parts = urllib.parse.urlsplit(str(url).rstrip("/"))
    try:
        port = parts.port or {"https": 443, "http": 80}.get(parts.scheme)
    except ValueError:
        port = None
    return (parts.hostname or "").rstrip(".").lower(), port, parts.path


def set_door(fleet_dir: str, url: str, door_key: str | None = None) -> dict[str, Any]:
    """Point this hub at a door. Makes the hub's secret once, in a file only this user reads, for the door's HUB_SECRET."""
    url = url.rstrip("/")
    parts = urllib.parse.urlsplit(url)
    if not (parts.scheme == "https" and parts.hostname or parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost", "::1")):
        raise Refused("a door's address is https://host/path (http only on this computer)")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise Refused("a door's address carries no login, query or fragment")
    if door_key is not None and not re.fullmatch(r"[0-9a-f]{64}", door_key):
        raise Refused("a door's key is 64 hex")
    face = ensure_face_dir(fleet_dir)
    path, secret = os.path.join(face, DOOR_FILE), os.path.join(face, SECRET_FILE)
    try:
        with open(path, encoding="utf-8") as fh:
            was = json.load(fh)
    except (OSError, ValueError):
        was = {}
    old = _where(was["url"]) if isinstance(was, dict) and was.get("url") else None
    keep = was if old == _where(url) else {}  # a new address forgets the old door's key and count
    moved = old is not None and old[:2] != _where(url)[:2]
    now = {**keep, "url": url, **({"door": door_key} if door_key else {})}
    tmp = f"{path}.{os.getpid()}"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
        json.dump(now, fh)
    os.replace(tmp, path)
    made = moved or not os.path.exists(secret)  # another host never gets the secret a door elsewhere trusts
    if made:
        tmp = f"{secret}.{os.getpid()}"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
            fh.write(secrets.token_hex(32))
        os.replace(tmp, secret)
    return {"url": url, "secret_file": secret, "made_secret": made, "new_host": moved, "door": now.get("door")}


class Puller:
    """The hub's side of the door, in the daemon: pull on a timer, and at once after the computer wakes. Outbound only.

    It reads the door's settings each round, so pointing the hub at a door needs no restart. It says on stderr (the
    daemon's log) when a pull fails, once until something changes."""

    def __init__(self, fleet: Any, fleet_dir: str, tokens: dict[str, str], budget: mo.Budget, every: float = PULL_EVERY, step: float = 5.0) -> None:
        self.fleet, self.fleet_dir, self.tokens, self.budget, self.every, self.step = fleet, fleet_dir, tokens, budget, every, step
        self.stopped = threading.Event()
        self.last = 0.0  # wall clock of the last round: a jump past `every` while waiting means the computer slept
        self.said: str | None = None
        self.thread = threading.Thread(target=self._loop, name="tz-door-pull", daemon=True)

    def start(self) -> Puller:
        self.thread.start()
        return self

    def stop(self) -> None:
        self.stopped.set()
        if self.thread.is_alive() and self.thread is not threading.current_thread():
            self.thread.join(timeout=15)

    def _say(self, text: str | None) -> None:
        if text != self.said and text is not None:
            with contextlib.suppress(OSError, ValueError):  # the daemon's log is full or gone
                print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), f"tz door: {text}", file=sys.stderr, flush=True)
        self.said = text

    def _status(self, error: str | None, word: str | None = None) -> None:
        """face/door.status: the last pull's time and result, for `tz invite --session --list`. A door that has not answered
        for DOWN_AFTER becomes a record, door/status, once; and again once it answers, or once the hub uses another door. The record says only which way it
        failed (not reached, refused, wrong key, wrong protocol, failed): what the door said stays in face/ and the daemon's log."""
        path = os.path.join(self.fleet_dir, "face", STATUS_FILE)
        try:
            with open(path, encoding="utf-8") as fh:
                was = json.load(fh)
        except (OSError, ValueError, RecursionError):
            was = {}
        cfg = door_config(self.fleet_dir) or {}
        was, left_down = was if isinstance(was, dict) else {}, False
        if was.get("url") and _where(was["url"]) != _where(cfg.get("url")):
            was, left_down = {}, bool(was.get("told"))  # another door: its failures, and what was said of them, start again
        now = time.time()
        since = None if error is None else (was.get("failing_since") or now)
        told = bool(was.get("told")) and since is not None
        text = None
        if since is not None and not told and now - since >= DOWN_AFTER:
            text, told = (f"The door {cfg.get('url') or ''} has not answered this hub since {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(since))}: "
                          f"{word or 'failed'}. tz invite --session --list says more"), True
        elif since is None and was.get("told"):
            text = "The door answers this hub again. Cloud sessions' held traces come in with their next ones"
        elif left_down:  # the log still says the old door does not answer, and nothing else would put that right
            text = f"This hub now uses the door {cfg.get('url') or ''}. The one it used before had stopped answering"
        if text is not None:
            with contextlib.suppress(Exception):
                from ..core.types import PROGRAM_CALLER

                self.fleet.publish({"kind": "evidence", "priority": "low", "body": text}, key="door/status", _caller=PROGRAM_CALLER)
        state = {"url": cfg.get("url"), "last_try": now, "last_ok": now if error is None else was.get("last_ok"), "error": error, "class": word,
                 "failing_since": since, "told": told}
        with contextlib.suppress(OSError):
            tmp = f"{path}.{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(state, fh)
            os.replace(tmp, path)

    def round(self) -> int:
        """Pull until the door has nothing more; the last pull also tells it what was taken. Returns lines appended."""
        cfg = door_config(self.fleet_dir)
        if cfg is None:
            return 0
        done, error, word = 0, None, None
        try:
            for _ in range(100):  # 100 pulls of MAX_PULL at most a round; the rest waits for the next
                got = pull_door(self.fleet, self.fleet_dir, cfg["url"], cfg["secret"], self.budget, self.tokens)
                done += got["appended"]
                if got["refused"]:
                    self._say(f"refused {len(got['refused'])} lines, the first: {_line(got['refused'][0]['error'])}")
                if not got["records"]:
                    break
            if self.said and self.said.startswith("could not"):
                self._say("pulling again")
        except Unreachable as err:
            word, error = "not reached", f"could not reach the door: {_line(err)}"
        except WrongDoor as err:
            word, error = err.word, f"could not pull: {_line(err)}"
        except (Refused, mo.Refused) as err:
            word, error = "refused", f"could not pull: {_line(err)}"
        except Exception as err:  # noqa: BLE001 - whatever a door's answer sets off, like JSON nested too deep, is this round's failure
            word, error = "failed", f"could not pull: {type(err).__name__}: {_line(err)}"
        if error is not None:
            self._say(error)
        self._status(error, word)
        return done

    def _loop(self) -> None:
        while not self.stopped.is_set():
            now = time.time()
            if now - self.last >= self.every or now < self.last:  # also right after a wake, and after the clock was set back
                self.last = now
                try:
                    self.round()
                except Exception as err:  # noqa: BLE001 - this thread is the only one that pulls: it goes on, and the next round tries again
                    self._say(f"could not finish a pull: {type(err).__name__}: {_line(err)}")
            self.stopped.wait(self.step)

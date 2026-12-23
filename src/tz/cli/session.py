"""A cloud session's side of the door (`daemon/sessions.py`). A prototype, local only.

The session joins lazily: its first trace makes a key, joins with the session token and sends. Nothing here waits on
the hub, which may be off: the door holds what is sent. Two traces so far:

- `start`: the session's harness, id, repo and branch, at its first contact.
- `pre-push`: what a push is about to send, one record per ref, before it leaves. Git runs it as a pre-push hook:
  `python3 -m tz.cli.session pre-push <remote> <url>` with the refs on stdin.

It records and never blocks: a trace that cannot be sent says so on stderr and exits 0. When the door could not be
reached, the trace is held in the state folder and sent first with the session's next trace.

Settings come from the environment: `TZ_DOOR` (the door's address), `TZ_SESSION_TOKEN` (optional: a sandbox's proxy may
add it outside, so the agent never holds it), and the session id from `CLAUDE_CODE_REMOTE_SESSION_ID` when
`CLAUDE_CODE_REMOTE=true`, else `TZ_SESSION_ID`.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from typing import Any

from ..daemon import member_ops as mo
from ..daemon.sessions import DOOR_PROTO, Later, Refused, Unreachable, post, signed
from ..proof import ed25519
from .outbound import helper_url

try:
    import fcntl
except ImportError:  # Windows: no lock, so two sends at once may arrive out of order and one is refused
    fcntl = None  # type: ignore[assignment]

SEAT = "cloud"
HOOK_TIMEOUT = 3.0  # a push waits at most this long on the door, per call
OUTBOX_MAX = 50  # traces kept to send again when the door could not be reached


def session_id(env: Mapping[str, str] = os.environ) -> str | None:
    sid = env.get("CLAUDE_CODE_REMOTE_SESSION_ID") if env.get("CLAUDE_CODE_REMOTE") == "true" else None
    sid = sid or env.get("TZ_SESSION_ID")
    return sid if isinstance(sid, str) and re.fullmatch(mo.SESSION_ID, sid) else None


class Session:
    """One session's key and its join, kept in `state_dir`.

    A session that lost its key (a new container for the same session) cannot take its id back for a day: the door
    keeps the old key, so whoever holds the token cannot write as another session. It joins as `<id>-<8 hex of its new
    key>` instead, so its traces stay apart from the old ones and still name the session."""

    def __init__(self, door: str, session: str, state_dir: str, token: str | None = None, timeout: float = 10.0) -> None:
        self.door, self.base, self.session, self.token, self.timeout = door.rstrip("/"), session, session, token, timeout
        self.token_id: str | None = None  # the id of the token it joined with, as the door names it: 12 hex of its hash
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        self.dir = state_dir
        self.key_path, self.join_path = os.path.join(state_dir, f"{session}.key"), os.path.join(state_dir, f"{session}.json")

    def _seed(self) -> bytes:
        """This session's key. Two first calls at once keep one key: the first link wins and the other reads it."""
        for _ in range(3):
            with contextlib.suppress(OSError), open(self.key_path, "rb") as fh:
                if len(seed := fh.read(64)) == 32:
                    return seed
            seed = secrets.token_bytes(32)
            fd, tmp = tempfile.mkstemp(dir=self.dir, prefix=".key-")
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(seed)
                try:
                    os.link(tmp, self.key_path)
                    return seed
                except FileExistsError:
                    with contextlib.suppress(OSError), open(self.key_path, "rb") as fh:
                        if len(had := fh.read(64)) == 32:
                            return had
                    os.replace(tmp, self.key_path)  # still damaged: replace it whole
            finally:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
        raise Refused(f"cannot keep a key in {self.dir}")

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        """One send at a time per session on this computer, so its lines reach the door in the order of their times."""
        if fcntl is None:
            yield
            return
        fd = os.open(os.path.join(self.dir, f"{self.base}.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            deadline = time.monotonic() + self.timeout
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > deadline:
                        raise Refused("another tz call of this session is still sending") from None
                    time.sleep(0.02)
            yield
        finally:
            os.close(fd)

    def _next_ts(self) -> int:
        path = os.path.join(self.dir, f"{self.base}.ts")
        try:
            with open(path, encoding="utf-8") as fh:
                last = int(fh.read().strip() or 0)
        except (OSError, ValueError):
            last = 0
        ts = max(int(time.time() * 1000), last + 1)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(str(ts))
        return ts

    def join(self) -> None:
        headers = {"X-Tz-Token": self.token} if self.token else {}
        pub = ed25519.public_key(self._seed()).hex()
        for sid in (self.base, f"{self.base[:55]}-{pub[:8]}"):
            try:
                got = post(f"{self.door}/join", {"v": DOOR_PROTO, "session": sid, "pub": pub}, headers, self.timeout)
            except Refused as err:
                if sid == self.base and "already joined with another key" in str(err):
                    continue  # this container lost the key the door knows: join apart, under this key's own id
                raise
            if type(got.get("until")) is not int:
                raise Refused("the door's answer to a join names no time")
            tmp = f"{self.join_path}.{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"until": got["until"], "session": sid, "token": got.get("token")}, fh)
            os.replace(tmp, self.join_path)
            self.session, self.token_id = sid, got.get("token") if isinstance(got.get("token"), str) else None
            return

    def _joined(self) -> bool:
        try:
            with open(self.join_path, encoding="utf-8") as fh:
                got = json.load(fh)
            sid = got.get("session", self.base)
            if not (isinstance(sid, str) and re.fullmatch(mo.SESSION_ID, sid)) or int(got["until"]) <= time.time() * 1000 + 60_000:
                return False
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return False
        self.session, self.token_id = sid, got.get("token") if isinstance(got.get("token"), str) else None
        return True

    def _send(self, make: Callable[[str], dict[str, Any]]) -> dict[str, Any]:
        """Send one line; the caller holds the lock."""
        for attempt in (0, 1):
            if not self._joined():
                self.join()
            line = {"seat": SEAT, **make(self.session)}
            mo.parse("session", line)  # refused here, before anything leaves
            ts = self._next_ts()
            try:
                return post(f"{self.door}/send", {"v": DOOR_PROTO, "session": self.session, "ts": ts, "line": line, "sig": signed(self._seed(), self.session, ts, line)},
                            timeout=self.timeout)
            except Refused as err:
                if attempt or "Join again" not in str(err) and "not signed by a session that joined" not in str(err):
                    raise
                with contextlib.suppress(OSError):
                    os.replace(self.join_path, self.join_path + ".old")  # the door forgot this key: join again, once
        raise Refused("unreachable")

    def send(self, line: dict[str, Any]) -> dict[str, Any]:
        """Send one member line, joining first when this session has no live key. Raises Refused."""
        with self._locked():
            return self._send(lambda _sid: line)

    def _put(self, name: str, fields: dict[str, Any]) -> dict[str, Any]:
        def line(sid: str) -> dict[str, Any]:
            had = fields | {"token": self.token_id} if name == "start" else fields  # who ran this: the log alone answers
            return {"op": "put", "key": f"session/{sid}/{name}", "text": json.dumps(had, sort_keys=True)[:2000]}

        return self._send(line)

    def hold(self, name: str, fields: dict[str, Any]) -> None:
        """Keep a trace to send first with the next one, without trying the door now."""
        with self._locked(), open(os.path.join(self.dir, f"{self.base}.outbox"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"name": name, "fields": fields}) + "\n")

    def trace(self, name: str, fields: dict[str, Any]) -> dict[str, Any]:
        """Put `session/<id>/<name>`. Traces held before go first. This one is held with them when the door cannot be
        reached or says to try later (`Later`), and dropped, with a line on stderr, when the door refuses it for good."""
        box = os.path.join(self.dir, f"{self.base}.outbox")
        with self._locked():
            waiting: list[dict[str, Any]] = []
            with contextlib.suppress(OSError), open(box, encoding="utf-8", errors="replace") as fh:
                for line in fh:  # a cut line costs that line only
                    with contextlib.suppress(ValueError):
                        if isinstance(w := json.loads(line), dict):
                            waiting.append(w)
            waiting.append({"name": name, "fields": fields})
            got: dict[str, Any] = {}
            try:
                while waiting:
                    w = waiting[0]
                    try:
                        got = self._put(str(w.get("name")), w["fields"] if isinstance(w.get("fields"), dict) else {})
                    except (Unreachable, OSError):
                        raise
                    except (Refused, mo.Refused) as err:
                        if isinstance(err, Later):
                            raise Unreachable(str(err)) from None
                        waiting.pop(0)  # refused for good: never sent again
                        if not waiting:
                            raise
                        print(f"tz session: a held trace was refused and dropped: {err}", file=sys.stderr)
                        continue
                    waiting.pop(0)
            finally:
                if len(waiting) > OUTBOX_MAX:
                    print(f"tz session: {len(waiting) - OUTBOX_MAX} of the oldest held traces dropped: at most {OUTBOX_MAX} are held", file=sys.stderr)
                tmp = f"{box}.{os.getpid()}"
                with open(tmp, "w", encoding="utf-8") as fh:
                    fh.writelines(json.dumps(w) + "\n" for w in waiting[-OUTBOX_MAX:])
                os.replace(tmp, box)
            return got


def _git(*args: str) -> str:
    try:
        return subprocess.run(["git", *args], capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def from_env(env: Mapping[str, str] = os.environ, timeout: float = HOOK_TIMEOUT) -> Session | None:
    sid, door = session_id(env), env.get("TZ_DOOR")
    if not (sid and door):
        return None
    state = os.path.join(env.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state"), "thinkzero", "sessions")
    return Session(door, sid, state, env.get("TZ_SESSION_TOKEN") or None, timeout)


def _start_fields(harness: str = "") -> dict[str, Any]:
    return {"harness": harness or ("claude-code" if os.environ.get("CLAUDE_CODE_REMOTE") == "true" else ""),
            "root": _git("rev-list", "--max-parents=0", "HEAD")[:40], "branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
            "t": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}


def _mark_started(s: Session) -> None:
    with contextlib.suppress(OSError), open(os.path.join(s.dir, f"{s.base}.started"), "a", encoding="utf-8"):
        pass


def start(s: Session, harness: str = "") -> dict[str, Any]:
    try:
        got = s.trace("start", _start_fields(harness))
    except (Unreachable, OSError):
        _mark_started(s)  # held: it goes first with the next trace
        raise
    _mark_started(s)
    return got


def where_to(url: str) -> str:
    """A push url as host and path only: no login, password or query. A local path keeps only its last part."""
    if helper := helper_url(url):
        return helper[0] + (where_to(helper[1]) if helper[1] else "")
    if re.match(r"^[A-Za-z]:[\\/]", url) or url.startswith("file:") or "://" not in url and (os.path.exists(url) or not re.match(r"^[^/\\]+:(?!//)", url)):
        return "local:" + re.split(r"[\\/]", url.split("?", 1)[0].rstrip("\\/"))[-1]
    rest = (url.split("://", 1)[1] if "://" in url else url).split("?", 1)[0].split("#", 1)[0]
    slash = rest.find("/")
    head = rest if slash < 0 else rest[:slash]
    if "@" in head:  # the login is before the host: cut at its last @, so a password with an @ goes too
        rest = rest[head.rfind("@") + 1:]
    elif ":" in head and slash >= 0 and "://" in url:  # a password with a / in it: user:pa/ss@host
        nxt = rest.find("/", slash + 1)
        seg = rest[slash + 1:nxt if nxt >= 0 else len(rest)]
        if "@" in seg:
            rest = rest[slash + 1 + seg.rfind("@") + 1:]
    if "://" not in url:  # scp-like: host:path
        rest = rest.replace(":", "/", 1)
    return rest


def remote_name(remote: str, url: str) -> str:
    """A remote as git names it to the hook: origin stays origin. `git push <address>` has no name and gives the address
    again, login and all, so that is kept only as its host and path."""
    return where_to(remote) if remote == url or re.search(r"[:@?\\]|^[/.~]", remote) else remote


def pre_push(s: Session, remote: str, url: str, refs: str) -> int:
    """One trace per ref git is about to push. The url is kept only as its host and path (`where_to`)."""
    where, remote = where_to(url), remote_name(remote, url)
    n, held = 0, None
    if not os.path.exists(os.path.join(s.dir, f"{s.base}.started")):  # a session that never said it started says so first,
        try:  # so its start, and the token it came with, is in the log before its pushes
            start(s)
        except (Unreachable, OSError) as err:
            held = err
        except (Refused, mo.Refused):
            pass
    for row in refs.splitlines():
        parts = row.split()
        if len(parts) != 4:
            continue
        local_ref, local_sha, remote_ref, _ = parts
        name, fields = f"push-{int(time.time() * 1000)}-{n}", {"remote": remote, "to": where, "ref": remote_ref, "from": local_ref,
                                                               "commit": local_sha, "delete": set(local_sha) == {"0"}}
        if held is not None:
            s.hold(name, fields)  # the door is away: wait no longer on it for this push
        else:
            try:
                s.trace(name, fields)
            except (Unreachable, OSError) as err:
                held = err
        n += 1
    if held is not None:
        raise held
    return n


def record_out(name: str, fields: dict[str, Any]) -> bool:
    """For the out record (`cli/outbound.py`): when this is a cloud session with a door and no hub, put the record at the
    door as `session/<id>/<name>`. False when there is no door to put it at or it was not taken; never raises, never blocks."""
    try:
        s = from_env()
        if s is None:
            return False
        s.trace(name, fields)
    except (Unreachable, OSError) as err:
        print(f"tz session: not recorded yet: {err}. Held here and sent first with this session's next trace", file=sys.stderr)
        return False
    except Exception as err:  # noqa: BLE001 - a record that cannot be made never stops what it records
        print(f"tz session: not recorded: {type(err).__name__}: {err}", file=sys.stderr)
        return False
    return True


# The hooks git runs on a working machine. A global core.hooksPath turns off a repo's own .git/hooks, so each of these
# runs the repo's own hook of that name, and pre-push records the push first. Left out: the hooks of a repo that is pushed
# to (pre-receive, update, proc-receive, post-receive, post-update, push-to-checkout), and reference-transaction and
# post-index-change, which run on every ref and index change and would slow a long rebase. A repo's own hook of one of
# those two names does not run while this folder is set.
GIT_HOOKS = ("applypatch-msg", "pre-applypatch", "post-applypatch", "pre-commit", "pre-merge-commit", "prepare-commit-msg", "commit-msg",
             "post-commit", "pre-rebase", "post-checkout", "post-merge", "pre-push", "pre-auto-gc", "post-rewrite", "sendemail-validate")


def install_hooks(folder: str | None = None) -> str:
    """Write the hooks folder and point git's global core.hooksPath at it. Refuses when another hooks folder is set."""
    folder = folder or os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "tz", "hooks")
    was = subprocess.run(["git", "config", "--global", "--get", "core.hooksPath"], capture_output=True, text=True).stdout.strip()
    if was and os.path.realpath(os.path.expanduser(was)) != os.path.realpath(folder):
        raise Refused(f"git's global core.hooksPath is already {was}. Add this line to its pre-push instead: "
                      f'"{sys.executable}" -m tz.cli.session pre-push "$1" "$2" || true')
    os.makedirs(folder, exist_ok=True)
    py = sys.executable.replace("'", "'\\''")
    for name in GIT_HOOKS:
        own = f'own="$(git rev-parse --git-common-dir)/hooks/{name}"\n'
        if name == "pre-push":  # git gives the refs once on stdin: both read the same copy. A failed record never stops the push
            body = ("refs=$(cat)\n"
                    f"if [ -n \"$refs\" ]; then printf '%s\\n' \"$refs\"; fi | '{py}' -m tz.cli.session pre-push \"$1\" \"$2\" || true\n"
                    + own + '[ -x "$own" ] || exit 0\n'
                    "if [ -n \"$refs\" ]; then printf '%s\\n' \"$refs\"; fi | \"$own\" \"$@\"\n")
        else:
            body = own + '[ -x "$own" ] && exec "$own" "$@"\nexit 0\n'
        path = os.path.join(folder, name)
        with open(path, "w", encoding="utf-8") as fh:
            said = "records the push at the tz door, then runs" if name == "pre-push" else "runs"
            fh.write(f"#!/bin/sh\n# Written by tz: {said} this repo's own {name} hook, which a global core.hooksPath would skip.\n{body}")
        os.chmod(path, 0o755)
    subprocess.run(["git", "config", "--global", "core.hooksPath", folder], check=True)
    return folder


def main(argv: list[str]) -> int:
    if argv[:1] == ["install-hooks"]:
        try:
            print(f"tz session: git hooks in {install_hooks(argv[1] if len(argv) > 1 else None)}")
        except (Refused, OSError, subprocess.CalledProcessError) as err:
            print(f"tz session: {err}", file=sys.stderr)
            return 2
        return 0
    if argv[:1] not in (["start"], ["pre-push"]) or argv[:1] == ["pre-push"] and len(argv) < 3:
        print("usage: python3 -m tz.cli.session start | pre-push <remote> <url> | install-hooks [folder]", file=sys.stderr)
        return 2
    try:
        s = from_env()
        if s is None:
            return 0  # not a cloud session, or no door: nothing to record
        if argv[:1] == ["start"]:
            if own := _git("config", "--local", "--get", "core.hooksPath"):  # husky and the like: git skips the global folder here
                print(f"tz session: this repo sets its own core.hooksPath ({own}), so its pushes are not recorded. To record them, add to "
                      f'its pre-push: "{sys.executable}" -m tz.cli.session pre-push "$1" "$2" || true', file=sys.stderr)
            start(s)
        elif argv[:1] == ["pre-push"] and len(argv) >= 3:
            pre_push(s, argv[1], argv[2], sys.stdin.read())
    except (Unreachable, OSError) as err:
        print(f"tz session: not recorded yet: {err}. Held here and sent first with this session's next trace", file=sys.stderr)
    except Exception as err:  # noqa: BLE001 - record, never block: whatever the door does, the push goes on
        print(f"tz session: not recorded: {type(err).__name__}: {err}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

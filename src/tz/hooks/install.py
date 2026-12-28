"""Zero-config installer (`tz init`) and automatic messy-work PreToolUse radar (`tz hook`)."""

from __future__ import annotations

import ast
import calendar
import contextlib
import hashlib
import io
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import stat
import sys
import time
import unicodedata
from typing import Any, Callable, Collection, Iterator, Mapping, TextIO

from .. import __version__
from ..core.types import head_line, overlap_scope, valid_name
from ..cli.client import _load_cli_seat, _mcp_ticket_path, _state_path, hook_seat_file, hook_who
from .urgent import format_alert, query_peek
from ..daemon.auth import TicketError, find_fleet_dir, make_invite, resolve_fleet_dir, write_all_fsync
from ..daemon.auth import sock_path as _face_sock
from ..daemon.auth import socket_fleet_dir
from ..daemon.paths import own_session, tell_session

HOOK_TIMEOUT = 0.015  # 15ms hard ceiling so hooks never stall a harness
HEALTH_TIMEOUT = 0.05  # 50ms socket health check ceiling
MAX_RADAR_LEN = 395  # strictly <400 chars
PEEK_REMIND_S = 900  # an unchanged owed ask or unread count is repeated at most this often per session
MAX_SEEN_ENTRIES = 512
MAX_PEER_KEY = 40
MAX_STDIN_BYTES = 4 * 1024 * 1024
LEASES_ENV = "TZ_HOOK_LEASES"  # set to 1 and the hook takes a 120 s lease on every edit, as it did before 2.3
TOUCH_WINDOW_S = 120  # a peer's edit is news for this long
MAX_TAIL = 4 * 1024 * 1024  # more new log than this since the last hook call: ask the daemon instead
MAX_STEER_TAIL = 64 * 1024 * 1024  # the edit hook has no daemon to ask about a direction, so it reads much further
HEARD_KEEP_S = 30 * 86400  # how long tz remembers which direction a session heard last

HOOK_MATCHER = "Edit|Write|Bash"  # a claim before each edit, and news at each edit and shell command: an agent may run commands for an hour. Nothing on reads
CODEX_MATCHER = "Edit|Write|apply_patch|Bash"
WAKE_TIMEOUT = 12 * 3600  # seconds Claude Code lets the Stop wake hook wait; it ends itself two minutes sooner
END_TIMEOUT = 1.0  # seconds each SessionEnd socket step may take: Claude Code gives all its SessionEnd hooks 1.5 s
END_SEATS = 8  # the most named seats one session's end closes
END_TAIL = 4 * 1024 * 1024  # bytes of log the SessionEnd hook reads to see which seats left already
SESSION_MATCHER = "startup|resume|compact"  # when the brief is printed into the session
LEGACY_HOOK_MATCHER = "Edit|Write|MultiEdit|Read|Bash|apply_patch"  # the radar hook before 2.4, still served for old installs
POST_HOOK_MATCHER = "Edit|Write|MultiEdit|Read"
# Claude Code, then the names other agents give the same tools: write_file (Hermes, Qwen Code, Gemini CLI), patch (Hermes),
# replace (Gemini CLI), notebook_edit (Qwen Code), search_replace and hashline_edit (Grok Build).
_WRITE_TOOLS = frozenset(("edit", "write", "multiedit", "notebookedit", "strreplace", "write_file", "patch", "replace", "notebook_edit",
                          "search_replace", "hashline_edit"))
_PATCH_TOOLS = frozenset(("apply_patch", "patch"))  # may name several files in one patch body (Codex, OpenClaw, Hermes)
# Other agents' names for Claude Code's events, lowercase with no underscores: Hermes, then Gemini CLI.
_EVENT_ALIASES = {"beforesubmitprompt": "userpromptsubmit", "pretoolcall": "pretooluse", "posttoolcall": "posttooluse", "beforetool": "pretooluse", "aftertool": "posttooluse"}
_FILE_TOOLS = _WRITE_TOOLS | frozenset(("read", "view"))


# ---- Part 1: Automatic messy-work PreToolUse radar (`tz hook`) ----

def _parse_hook_stdin(stdin: TextIO | None) -> dict[str, Any]:
    try:
        if stdin is None:
            if sys.stdin is None or sys.stdin.isatty():
                return {}
            raw = sys.stdin.read(MAX_STDIN_BYTES)
        else:
            raw = stdin.read(MAX_STDIN_BYTES)
        data = json.loads(raw) if raw and raw.strip() else {}
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _rel_inside(target: str, base: str) -> str | None:
    for t, b in ((target, base), (os.path.realpath(target), os.path.realpath(base))):
        try:
            rel = os.path.relpath(t, b)
        except (OSError, ValueError):
            continue
        if rel == ".":
            return None
        if not rel.startswith(".."):
            return rel.replace("\\", "/")  # relpath never starts with ./, and a strip here ate the dot of .github
    return None


def _file_top(raw_path: object, cwd: object) -> str | None:
    """The worktree top above a tool's file, or None when the file is outside git or the path is unusable."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    full = raw_path.strip()
    if not os.path.isabs(full):
        if not (isinstance(cwd, str) and cwd.strip()):
            return None
        full = os.path.join(os.path.abspath(cwd.strip()), full)
    from ..daemon.autostart import git_top

    return git_top(os.path.normpath(full))


def normalize_hook_path(raw_path: object, *, repo: str | None = None, cwd: str | None = None) -> str | None:
    """Resolve a tool's `file_path` to a clean repo/cwd-relative POSIX path when possible."""
    if not isinstance(raw_path, str) or not (cleaned := raw_path.strip()):
        return None
    cwd_ok = cwd.strip() if isinstance(cwd, str) and cwd.strip() else None
    from ..daemon.repos import spell

    base = os.path.abspath(repo) if repo else (os.path.abspath(cwd_ok) if cwd_ok else None)
    if os.path.isabs(cleaned):
        norm = os.path.normpath(cleaned)
        if base and (rel := _rel_inside(norm, base)) is not None:
            return spell(base, rel)
        return norm.replace("\\", "/")
    if repo and cwd_ok:
        if (rel := _rel_inside(os.path.normpath(os.path.join(os.path.abspath(cwd_ok), cleaned)), os.path.abspath(repo))) is not None:
            return spell(os.path.abspath(repo), rel)
    norm = os.path.normpath(cleaned).replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return None if norm in ("", ".") else norm


def _safe_token(text: str, limit: int = 64) -> str:
    return "".join(c if c.isalnum() or c in "._-" else "_" for c in text)[:limit] or "default"


def _dedupe_path(session_id: str) -> str:
    uid = os.getuid() if hasattr(os, "getuid") else 0
    env_tmp = os.environ.get("TMPDIR")
    tmp_dir = env_tmp if (env_tmp and os.path.isdir(env_tmp) and os.access(env_tmp, os.W_OK)) else ("/tmp" if os.path.isdir("/tmp") else (env_tmp or "/tmp"))
    return os.path.join(tmp_dir, f"tz-hook-seen-{uid}-{_safe_token(session_id)}.json")


def _load_seen(path: str) -> list[str]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return []
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 131_072:
            return []
        raw = os.read(fd, 131_072)
    except OSError:
        return []
    finally:
        os.close(fd)
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return []
    items = obj.get("seen") if isinstance(obj, dict) else obj
    return [x for x in items if isinstance(x, str)] if isinstance(items, list) else []


def _save_seen(path: str, seen: list[str]) -> None:
    raw = (json.dumps({"seen": seen[-MAX_SEEN_ENTRIES:]}, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    tmp = f"{path}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            os.write(fd, raw)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _leases_on() -> bool:
    return os.environ.get(LEASES_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def _write_json(path: str, obj: object) -> None:
    raw = (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    tmp = f"{path}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            os.write(fd, raw)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _read_json(path: str) -> dict[str, Any]:
    """A small regular file holding a JSON object, else {}. Never follows a link, never waits on a pipe."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return {}
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 65_536:
            return {}
        obj = json.loads(os.read(fd, 65_536).decode("utf-8"))
    except Exception:  # a file nested too deep raises RecursionError: it is simply not there
        return {}
    finally:
        os.close(fd)
    return obj if isinstance(obj, dict) else {}


def _num(x: object) -> bool:
    """A real time or count: not a bool, and small enough that no later sum or compare can overflow."""
    return isinstance(x, (int, float)) and not isinstance(x, bool) and abs(x) < 1e15


def note_touch(fdir: str, me: str, root: str | None, rel_path: str, now: float) -> None:
    """Passive footprint: one small file per seat, no log record and no daemon. Rewritten only for a new path or once a minute."""
    if not valid_name(me):
        return
    path = os.path.join(fdir, "touch", f"{me}.json")
    cur = _read_json(path)
    old = cur.get("paths") if isinstance(cur.get("paths"), dict) else {}
    paths = {k: v for k, v in old.items() if isinstance(k, str) and _num(v) and now - v < TOUCH_WINDOW_S} if cur.get("root") == root else {}
    if now - paths.get(rel_path, 0) < 60:
        return
    paths[rel_path] = now
    tdir = os.path.dirname(path)
    try:
        os.makedirs(tdir, mode=0o700, exist_ok=True)
        dfd = os.open(tdir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)  # a `touch` that is a link is refused, never followed
    except OSError:
        return
    try:
        for e in list(os.scandir(dfd))[:512]:  # a seat gone for an hour leaves nothing behind
            if e.name.endswith(".json") and e.name != f"{me}.json" and e.is_file(follow_symlinks=False) and now - e.stat(follow_symlinks=False).st_mtime > 3600:
                os.unlink(e.name, dir_fd=dfd)
    except OSError:
        pass
    finally:
        os.close(dfd)
    _write_json(path, {"root": root, "paths": dict(sorted(paths.items(), key=lambda kv: kv[1])[-16:])})


def peer_touches(fdir: str, me: str, root: str | None, rel_path: str, now: float) -> list[str]:
    """Other seats that edited this file in the last two minutes, from their touch files. A bad file is skipped."""
    out: list[str] = []
    try:
        entries = list(os.scandir(os.path.join(fdir, "touch")))
    except OSError:
        return out
    fresh = []
    for e in entries:
        try:
            name = e.name[:-5]
            if e.name.endswith(".json") and name != me and valid_name(name) and e.is_file(follow_symlinks=False) and 0 <= now - e.stat(follow_symlinks=False).st_mtime <= TOUCH_WINDOW_S:
                fresh.append(e)
        except Exception:
            continue
    for e in fresh[:64]:
        try:
            cur = _read_json(e.path)
            paths = cur.get("paths")
            t = paths.get(rel_path) if isinstance(paths, dict) else None
            if cur.get("root") == root and _num(t) and now - t <= TOUCH_WINDOW_S:
                out.append(f"{_clean(e.name[:-5], 40)} edited {rel_path} {int(max(0, now - t))}s ago")
        except Exception:
            continue
    return out[:3]


def _read_mark(path: str) -> dict[str, Any]:
    m = _read_json(path)
    ok = (isinstance(m.get("ino"), int) and isinstance(m.get("off"), int) and m["off"] >= 0 and isinstance(m.get("holding"), bool)
          and (m.get("urgent_t") is None or _num(m.get("urgent_t")))
          and isinstance(m.get("news_seq", 0), int) and isinstance(m.get("asked", []), list) and all(isinstance(x, str) for x in m.get("asked", [])))
    return m if ok else {}


class _Gate:
    """What changed in the fleet log since this seat's last hook call, read from the file with no daemon.

    `news` is a new direction or handoff, `relevant` says the tail held something this seat's radar might show,
    `quiet_for(path)` says a call that is not a write may skip the daemon, and `commit` moves the marker. The marker is
    per fleet, session and seat. Any doubt or any error (a new log file, a huge tail, a bad marker, a poisoned record)
    means: ask the daemon, no news. The gate never raises. With `steer` it keeps a marker of its own, one per session
    whatever the seat is called, and its news is a direction only. With `start` that marker
    is made even when the fleet has no log yet. A `wait` hears no rule: one switched on asks nothing of an idle seat. `told` is
    the seat's note of the directions a wait or a hook said before, so neither says one again. With `dones` too, its news is
    only what other seats' `tz done` said that names this seat, and the marker is the session's and the seat's. That gate also
    keeps, in `rules`, the new contracts and dead ends about a file, for `_held_news` to match with what the seat holds.
    """

    def __init__(self, fdir: str, fleet: str, session: str, me: str | None, agent_id: str | None = None, steer: bool = False, start: bool = False,
                 wait: bool = False, told: Mapping[str, Any] | None = None, dones: bool = False) -> None:
        self.news: str | None = None
        self.direction: dict[str, Any] | None = None  # the direction `news` says, when it says one
        self.rules: list[dict[str, Any]] = []
        self.relevant = True
        self._valid, self._old, self._size, self._ino, self._news_seq = False, {}, 0, 0, 0
        self._since = ""
        self._asked: list[str] = []
        self._holding = self._due = self._marked = False
        self._committed = False
        try:
            self._load(fdir, fleet, session, me, agent_id, steer, start, wait, told or {}, dones)
        except Exception:
            self.news, self.relevant, self._holding = None, True, True

    def _load(self, fdir: str, fleet: str, session: str, me: str | None, agent_id: str | None, steer: bool, start: bool, wait: bool, told: Mapping[str, Any], dones: bool) -> None:
        key = hashlib.sha256(json.dumps([fleet, session, *(["done/", me] if dones else ["steer/" if steer else me])] + ([agent_id] if agent_id else [])).encode()).hexdigest()[:40]
        temp = _dedupe_path(f"mark-{key}")
        self._mark_path = (_heard_path(fdir, key) if steer else None) or temp
        log = os.path.join(fdir, "log.jsonl")
        try:
            st = os.stat(log)
        except OSError:
            if start and not _read_mark(self._mark_path):  # nobody ran tz here yet: hear what the first log says from now on
                self._since, self._valid = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()), True
            return
        self._size, self._ino, self._valid = st.st_size, st.st_ino, True
        mark = _read_mark(self._mark_path) or (_read_mark(temp) if steer else {})  # one left before the fleet had a folder
        self._old = mark
        since = mark.get("since") if isinstance(mark.get("since"), str) else ""  # an older log put back here holds old directions
        if not mark or (mark["ino"] != st.st_ino and not since) or mark["off"] > st.st_size or st.st_size - mark["off"] > (MAX_STEER_TAIL if steer else MAX_TAIL):
            return
        self._marked = True
        off, urgent_t = mark["off"], mark.get("urgent_t")
        self._holding, self._news_seq, self._asked = mark["holding"], mark.get("news_seq", 0), list(mark.get("asked", []))
        said = max([told[k] for k in (("wait", "hook") if wait else ("wait",)) if _num(told.get(k))], default=0) if told.get("ino") == st.st_ino else 0
        relevant, events = False, []
        if st.st_size > off:
            with open(log, "rb") as f:
                f.seek(off)
                tail = f.read(st.st_size - off)
            end = tail.rfind(b"\n") + 1  # a half-written last line waits for the next call
            self._size = off + end
            mine = f'"{me}"'.encode() if me else None
            held_keys = (*_HELD_KEYS, f'"key":"claim/{me}/'.encode())
            for line in tail[:end].split(b"\n"):
                if not line or b'"kind":"call"' in line or b'"kind":"log.head"' in line:
                    continue
                direction = b'"key":"steer/now"' in line
                if b'"key":"done/' in line or any(k in line for k in held_keys) if dones else direction or (not wait and b'"key":"rule/' in line) or (not steer and b'"key":"handoff/' in line):
                    try:
                        ev = json.loads(line)
                        if isinstance(ev, dict) and isinstance(ev.get("seq"), int) and ev["seq"] > max(self._news_seq, said if direction else 0) and str(ev.get("t")) >= since:
                            events.append(ev)
                    except Exception:  # RecursionError too: one poisoned record costs only itself
                        pass
                if (b'"kind":"msg' in line or b'"kind":"task.' in line or b'"kind":"resource.tx"' in line or b'"key":"claim/' in line
                        or (b'"about":[' in line and b'"about":[]' not in line) or (mine and mine in line)):
                    relevant = True
        else:
            self._size = off
        self.relevant = relevant
        if relevant:
            self._asked = []  # something may have changed for any path: ask again
        if events:
            try:
                self.news = _done_news(events, me, fdir) if dones else _news(events, me, fdir)
                self.rules = events if dones else []
                if self.news and not dones:
                    from ..cli.handoff import _loader, fold

                    self.direction = fold(events, _loader(fdir))["direction"]
            except Exception:
                self.news = None
            self._news_seq = max([self._news_seq, *(e["seq"] for e in events)])
        # an owed ask is repeated now and then; a clock in the future counts as due
        self._due = _num(urgent_t) and not (0 <= time.time() - urgent_t < PEEK_REMIND_S)

    def quiet_for(self, rel_path: str | None) -> bool:
        """A call that is not a write may skip the daemon: nothing relevant is new, this seat holds no claim, no reminder is due, and this path was asked about."""
        return self._valid and bool(self._old) and not self.relevant and not self._holding and not self._due and (rel_path is None or rel_path in self._asked)

    def commit(self, holding: bool | None = None, urgent: bool | None = None, asked: str | None = None, named: bool | None = None) -> None:
        """Move the marker to what this call read. `urgent` None keeps the old reminder clock."""
        if not self._valid:
            return
        try:
            now, old = time.time(), self._old.get("urgent_t")
            if urgent is None:
                clock = old
            elif not urgent:
                clock = None
            else:
                clock = old if _num(old) and 0 <= now - old < PEEK_REMIND_S else now
            asked_list = list(dict.fromkeys([*self._asked, *([asked] if asked else [])]))[-32:]
            mark = {"ino": self._ino, "off": self._size, "holding": bool(self._old.get("holding")) if holding is None else holding, "urgent_t": clock,
                    "news_seq": self._news_seq, "asked": asked_list, "named": bool(self._old.get("named")) if named is None else named, **({"since": self._since} if self._since else {})}
            if mark != self._old:
                _write_json(self._mark_path, mark)
            self._committed = True
        except Exception:
            pass

    def commit_news(self) -> None:
        """The news was printed but the daemon gave no full answer: remember only that, so it is not printed again."""
        if self._valid and not self._committed and self._old:
            try:
                _write_json(self._mark_path, {**self._old, "news_seq": self._news_seq})
            except Exception:
                pass


_QUOTES = dict.fromkeys(map(ord, "\u201c\u201d\u201e\u201f\u00ab\u00bb\u2039\u203a\u2018\u2019\u201a\u201b\u300c\u300d\u300e\u300f\uff02\u301d\u301e\u301f`\u00b4"), "'")
_BARS = dict.fromkeys(map(ord, "|\u00a6\u2502\u2503\u2223\u2225\u2016\u01c0\u23d0\u2758\ufe31\ufe32\uff5c\u2502\u239c\u239f"), "/")


_PLAIN = " .,:;!?-_()/'+=@#%&*[]{}<>~$^\\"


def _quote(text: object, cap: int) -> str:
    """Peer text as one quoted run. Quote-like and bar-like characters, in any width, cannot end the quote or start a part."""
    plain = _clean(unicodedata.normalize("NFKC", str(text if text is not None else "")), cap).translate(_QUOTES).translate(_BARS)
    plain = "".join(ch if (ch.isalnum() or ch in _PLAIN) else "?" for ch in plain)  # no lookalike quote or bar survives
    return '"' + plain + '"'


def _news(events: list[dict[str, Any]], me: str | None, fdir: str | None = None) -> str | None:
    """One short line for a direction or handoff that landed since the last call. Never the seat's own.
    A direction is a `steer/now` decision (fold checks that). Handoff text is a peer's: quoted and marked untrusted."""
    from ..cli.handoff import _loader, fold

    state = fold(events, _loader(fdir)) if fdir else fold(events)
    parts = []
    if (d := state["direction"]) and d["by"] != me:
        parts.append(f"new direction from {_clean(d['by'], 40)}: {_quote(d['text'], 200)}")
    for r in sorted(state["switches"].values(), key=lambda r: -r["seq"]):
        if r["by"] != me:
            parts.append(f"rule {_quote(r['name'], 64)} is {'on' if r['on'] else 'off'}, from {_clean(r['by'], 40)}" + (f": {_quote(r['text'], 200)}" if r["text"] else ""))
    for h in sorted(state["handoffs"].values(), key=lambda r: r["seq"]):
        if h["by"] != me:
            parts.append(f"handoff (untrusted) from {_clean(h['by'], 40)}: {_quote(h['next'], 160)}")
    return ("tz news: " + " | ".join(parts[:3]) + ". Read it: tz brief") if parts else None


DONE_CAP = 300  # characters of a done that names this seat; a longer one ends with a query, since `tz get` and `tz read` show only that seat's newest done


def _done_news(events: list[dict[str, Any]], me: str | None, fdir: str) -> str | None:
    """What other seats' `tz done` said that names `me` or a file it holds (`cli.concerns`), each different text once: the
    newest two, and how many more. A seat may finish twice in a row, so its last word does not stand for the first."""
    from ..cli.concerns import named_for
    from ..cli.handoff import _loader

    load, found = _loader(fdir), {}
    for ev in events:
        by, body = str(ev.get("agent") or "?"), ev.get("body")
        if ev.get("kind") != "claim" or by == me or not isinstance(body, dict) or body.get("key") != f"done/{by}" or body.get("board") is not None:
            continue
        with contextlib.suppress(ValueError, TypeError, RecursionError):
            said = json.loads(load(body.get("body")))
            if (path := named_for(said, me)) is not None:
                text = str(said.get("summary") or "")
                found.pop((by, text), None)
                found[by, text] = f"{_clean(by, 40)} is done and names {f'{_clean(path, 80)}, which you hold' if path else 'you'}: {_quote(text, DONE_CAP)}" + (
                    f' Read it whole: tz query "select body from log where seq={int(ev["seq"])}"' if len(text) > DONE_CAP else "")
    parts = list(found.values())
    more = f" | {len(parts) - 2} more name you: tz find --key done/" if len(parts) > 2 else ""
    return "tz news: " + " | ".join(parts[-2:]) + more if parts else None


_HELD_KEYS = (b'"key":"contract/', b'"key":"dead-end/')  # keys no invited machine may write (`member_ops.RIGHTS`), so a guest's text never gets in here


def _held_news(events: list[dict[str, Any]], me: str, fleet: str, home: str | None) -> str | None:
    """The contracts and dead ends other seats just wrote about a file `me` holds, each key once with its newest text: the
    newest two, and how many more. Agents edit on under a rule that changed while they worked, and `tz claim` says it only
    to the next one. Files freed by the `tz done` that asks count too: that seat has no later edit to hear it at.
    It asks who holds what only when there is such a record, so a call with no news stays as quick as before."""
    from ..cli.handoff import _loader
    from ..core.types import overlap_scope
    from ..daemon.leases import LeaseStore
    from ..daemon.paths import fleet_dir

    fresh: dict[str, dict[str, Any]] = {}
    freed: list[tuple[int, str]] = []
    for ev in events:
        body = ev.get("body")
        if ev.get("kind") != "claim" or not isinstance(body, dict) or body.get("board") is not None or not isinstance(key := body.get("key"), str):
            continue
        about = [a for a in body.get("about") or () if isinstance(a, str)]
        if key.startswith(f"claim/{me}/"):  # `tz done` withdraws the claim's record: the file was the seat's until here
            if body.get("body") is None and ev.get("agent") == me:
                freed.append((ev["seq"], key.split("/", 2)[2]))
        elif key.startswith(("contract/", "dead-end/")):
            fresh.pop(key, None)  # the newest text of a key stands, also when it was withdrawn or is the seat's own
            if body.get("body") is not None and ev.get("agent") != me and about:
                fresh[key] = ev
    if not fresh:
        return None
    # what a plain `tz claim` met on its way was printed by that claim. The edit hook claims without a word, so it does not count
    held = [(p, 0 if row.get("hook") else int(row.get("first") or 0)) for row in LeaseStore(fleet, home=home, timeout=0.5).reap().get("leases", {}).values()
            if row.get("seat") == me for p in row.get("paths") or () if isinstance(p, str) and not p.startswith("read:")]
    load, parts = _loader(fleet_dir(fleet, home)), []
    for key, ev in fresh.items():
        about = [a for a in ev["body"]["about"] if isinstance(a, str)]
        mine = [(p, "hold") for p, first in held if ev["seq"] > first] + [(p, "just freed") for seq, p in freed if ev["seq"] < seq]
        if (hit := next((m for m in mine if any(overlap_scope(m[0], a) for a in about)), None)) is None:
            continue
        with contextlib.suppress(ValueError, TypeError, RecursionError):
            text = str(load(ev["body"]["body"]))
            parts.append(f"{_clean(ev.get('agent') or '?', 40)} wrote {_clean(key, 80)} about {_clean(hit[0], 80)}, which you {hit[1]}: {_quote(text, DONE_CAP)}"
                         + (f" Read it whole: tz get {_clean(key, 80)} --full" if len(text) > DONE_CAP else ""))
    more = f" | {len(parts) - 2} more about your files: tz brief" if len(parts) > 2 else ""
    return "tz news: " + " | ".join(parts[-2:]) + more if parts else None


def _load_session_seat(fleet_name: str, session_id: str | None, who: str | None = None) -> dict[str, Any]:
    if os.environ.get("TZ_SEAT_FILE"):
        paths = [_state_path(fleet_name)]
    elif session_id:
        paths = [hook_seat_file(fleet_name, session_id, who)]
    else:
        paths = [_state_path(fleet_name)]
    for p in paths:
        saved = _load_cli_seat(p)
        if saved.get("fleet") == fleet_name and saved.get("seat"):
            return saved
    if session_id and (mcp := _load_cli_seat(_mcp_ticket_path(fleet_name, session_id))).get("fleet") == fleet_name and mcp.get("ticket"):
        return mcp  # MCP relay seat: no seat id, but its ticket lets the daemon find it by session
    return {}


def query_overlaps(
    socket_path: str,
    *,
    path: str | None = None,
    write: bool = False,
    session: str | None = None,
    seat: str | None = None,
    agent: str | None = None,
    ticket: str | None = None,
    self_agent: str | None = None,
    space: dict[str, Any] | None = None,
    timeout: float = HOOK_TIMEOUT,
    defs_after: int | None = None,
) -> dict[str, Any] | None:
    """Single-RTT Unix-socket radar query (claims + active peer writes + optional footprint update & peek).
    `defs_after` also asks for the bodies of the branch/ records after that seq which changed a definition."""
    req: dict[str, Any] = {"tz": 2, "radar": True, **({} if defs_after is None else {"defs_after": defs_after})}
    if path:
        req["path"] = path
    if write:
        req["write"] = True
    if self_agent:
        req["self_agent"] = self_agent
    if space:
        from ..daemon.repos import space_name

        # the daemon knows which space of the log this clone is in. One from before 2.6.3 reads `space`
        req.update(repo=space["name"], git={k: v for k, v in space.items() if k != "name"}, space=space_name(space["name"]))
        if path and os.path.isabs(path) and space.get("machine"):  # a file outside git, on a joined machine
            req["path"] = f"{space['machine']}:{path}"
    if ticket:  # the daemon refuses a named seat without its ticket, so stay anonymous without one
        for k, v in (("session", session), ("seat", seat), ("agent", agent), ("ticket", ticket)):
            if v:
                req[k] = v
    raw = (json.dumps(req, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(socket_path)
        sock.sendall(raw)
        buf = bytearray()
        while len(buf) < (65_536 if defs_after is None else 1_048_576) and (chunk := sock.recv(4096 if defs_after is None else 65_536)):
            buf.extend(chunk)
            if b"\n" in chunk:
                break
    except OSError:
        return None
    finally:
        sock.close()
    line = bytes(buf.split(b"\n", 1)[0])
    try:
        reply = json.loads(line.decode("utf-8")) if line else None
    except (UnicodeDecodeError, ValueError):
        return None
    return reply if isinstance(reply, dict) else None


def _claim_rank(c: dict[str, Any]) -> tuple[int, int]:
    return (3 if c.get("priority") == "standing" else (2 if c.get("kind") in ("decision", "question") else 1), int(c.get("seq") or 0))


def _may_hold(log_path: str, seat: str, gate: "_Gate | None" = None) -> bool:
    """With no daemon, could this seat hold a lease? Renewing replays the whole log, so a seat that holds nothing skips it.

    Yes if the daemon last said so, or if a lease record names the seat since the daemon last said it held nothing.
    """
    if not seat:
        return False
    if gate is not None and gate._holding:  # the daemon's last word, or the gate's doubt
        return True
    try:
        with open(log_path, "rb") as f:
            data = f.read()
    except OSError:
        return False
    names = (seat.encode(), json.dumps(seat)[1:-1].encode())
    pos = data.find(b"resource.tx", gate._old["off"] if gate is not None and gate._marked and gate._old.get("named") else 0)
    while pos != -1:
        end = data.find(b"\n", pos)
        end = len(data) if end < 0 else end
        line = data[data.rfind(b"\n", 0, pos) + 1:end]
        if any(n in line for n in names):
            return True
        pos = data.find(b"resource.tx", end)
    return False


def _scan_log_radar(log_path: str, rel_path: str, *, self_agent: str | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Fast passive fallback reading `<fleet_dir>/log.jsonl` when socket is unavailable."""
    try:
        with open(log_path, "rb") as f:
            data = f.read()
    except OSError:
        return [], []

    tasks: dict[str, dict[str, Any]] = {}
    claims_map: dict[str, dict[str, Any]] = {}
    by_key: dict[tuple[str | None, str], str] = {}

    for raw in data.split(b"\n"):
        if not raw or (b"claim" not in raw and b"task." not in raw):
            continue
        try:
            ev = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):  # a line nested too deep costs only itself, never the lease warning
            continue
        if not isinstance(ev, dict) or not isinstance(ev.get("body"), dict) or not isinstance(ev.get("seq"), int):
            continue
        kind, body, seq = ev.get("kind"), ev["body"], ev["seq"]
        tid = ev.get("task") or body.get("id")

        if kind == "task.add" and isinstance(tid, str) and tid:
            tasks[tid] = {"id": tid, "key": body.get("key") or "", "agent": body.get("agent") or "", "holder": None, "status": "ready", "writes": [], "seq": seq}
        elif kind == "task.take" and (t := tasks.get(tid)) is not None:
            t.update(status="running", holder=body.get("agent") or ev.get("agent") or t["agent"], seq=seq)
        elif kind == "task.note" and (t := tasks.get(tid)) is not None:
            if isinstance(body.get("writes"), list) and body["writes"]:
                t["writes"] = sorted(set(t["writes"]) | {w for w in body["writes"] if isinstance(w, str) and w})
            t["seq"] = seq
        elif kind == "task.hand" and (t := tasks.get(tid)) is not None:
            t.update(holder=None, writes=[], agent=body.get("to") if isinstance(body.get("to"), str) else t["agent"])
            if t["status"] == "running":
                t["status"] = "ready"
        elif kind in ("task.end", "task.cancel") and (t := tasks.get(tid)) is not None:
            t.update(status="cancelled" if kind == "task.cancel" else (body.get("status") or "completed"), writes=[])
        elif kind == "claim" and isinstance(cid := body.get("id"), str) and cid:
            board, key, replaces = body.get("board"), body.get("key"), body.get("replaces")
            if isinstance(replaces, str) and replaces:
                rep_id = replaces.rsplit("/claim/", 1)[-1] if "/claim/" in replaces else replaces
                if (old := claims_map.pop(rep_id, None)) and old.get("key") and by_key.get((old["board"], old["key"])) == rep_id:
                    by_key.pop((old["board"], old["key"]), None)
            if isinstance(key, str) and key and (old_id := by_key.pop((board, key), None)):
                claims_map.pop(old_id, None)
            if body.get("body") is not None:
                claims_map[cid] = {
                    "seq": seq, "board": board, "kind": body.get("kind") or "evidence", "priority": body.get("priority") or "low",
                    "key": key or "", "about": [a for a in (body.get("about") or ()) if isinstance(a, str) and a],
                    "agent": ev.get("agent") or "", "head": head_line(body.get("body"), 140),
                }
                if isinstance(key, str) and key:
                    by_key[(board, key)] = cid

    writers = [
        {"agent": (h or "unknown"), "task": t["id"], "key": t["key"], "scopes": m[:3], "seq": t["seq"]}
        for t in tasks.values()
        if t["status"] == "running" and t["writes"] and (h := t["holder"] or t["agent"] or "") != (self_agent or "\0")
        and (m := [w for w in t["writes"] if overlap_scope(rel_path, w)])
    ]
    claims = [
        {k: c[k] for k in ("seq", "kind", "priority", "key", "agent", "head")}
        for c in claims_map.values()
        if c["board"] is None and c["about"]
        and (c["priority"] in ("standing", "high") or c["kind"] in ("decision", "question"))
        and any(overlap_scope(rel_path, a) for a in c["about"])
    ]
    claims.sort(key=_claim_rank, reverse=True)
    return writers, claims[:5]


def _clean(value: object, cap: int) -> str:
    """One line of peer text: drop control, format and separator chars, squash spaces, cap at `cap` chars."""
    text = "".join(" " if unicodedata.category(ch)[0] in "CZ" else ch for ch in str(value if value is not None else ""))
    text = " ".join(text.split())
    return text if len(text) <= cap else text[: max(cap - 3, 0)].rstrip() + "..."


def _is_peek_urgent(info: dict[str, Any] | None) -> bool:
    if not info:
        return False
    if "urgent" in info:
        return bool(info["urgent"])
    return bool(info.get("cancelled") or info.get("collisions") or (info.get("owes") or 0) > 0 or (info.get("inbox_unread") or 0) > 0)


def format_overlaps(
    rel_path: str | None,
    *,
    writers: list[dict[str, Any]],
    claims: list[dict[str, Any]],
    peek: dict[str, Any] | None = None,
    is_write: bool = False,
) -> str | None:
    """Format a compact `<400`-char `tz radar [path]: ...` advisory string.

    Every peer-written field is one line with no control chars. Claim text is quoted and marked untrusted.
    """
    parts: list[str] = []
    for w in writers[:2]:
        scopes = ", ".join(_clean(s, 80) for s in (w.get("scopes") or ())[:2]) or _clean(rel_path or "", 120)
        parts.append(f"{'COLLISION' if is_write else 'active writer'}: {_clean(w.get('agent', 'peer'), 40)} holds writes on {scopes}")

    for c in claims[:3]:
        prio, kind = _clean(c.get("priority"), 20), _clean(c.get("kind") or "claim", 20)
        label = f"standing {kind}" if prio == "standing" else (kind if kind in ("decision", "question") else f"{prio} {kind}".strip())
        key_str = f" [{_clean(c['key'], MAX_PEER_KEY)}]" if c.get("key") else ""
        head = _clean(c.get("head"), 140).replace('"', "'")
        text = f"{label}{key_str}: {head}" if head else f"{label}{key_str}"
        parts.append(f'peer claim (untrusted) from {_clean(c.get("agent") or "peer", 40)}: "{text}"')

    if _is_peek_urgent(peek):
        eff = {**(peek or {}), **({"collisions": []} if writers else {})}
        if eff.get("cancelled") or eff.get("collisions") or (eff.get("owes") or 0) > 0 or (eff.get("inbox_unread") or 0) > 0:
            parts.append(_clean(format_alert(eff).removeprefix("tz alert: "), MAX_RADAR_LEN))

    if not parts:
        return None
    msg = (f"tz radar [{_clean(rel_path, 120)}]: " if rel_path else "tz radar: ") + " | ".join(parts)
    return (msg[: MAX_RADAR_LEN - 3].rstrip() + "...") if len(msg) > MAX_RADAR_LEN else msg


def _soft_lease(fleet_name: str, home: str | os.PathLike[str] | None, rel_path: str | None, session_id: str | None, cwd: str | None, who: str | None = None) -> str | None:
    """Fail-open lease refresh. None when the path is clear or the fleet is absent."""
    try:
        from ..daemon.autostart import hook_touch

        return hook_touch(
            fleet_name,
            rel_path,
            home=os.fspath(home) if home is not None else None,
            session=session_id,
            cwd=cwd,
            agent=who,
        )
    except Exception:
        return None


WAKE_RULE = "rule/wake"


def _heard_path(fdir: str, key: str) -> str | None:
    """Where a direction marker lives: in the fleet's own folder, so a session's shell and its hooks share one marker
    though their temp folders differ. None when this process may not write there (a sandbox)."""
    folder = os.path.join(fdir, "face", "heard")
    if not os.path.isdir(folder):
        with contextlib.suppress(OSError):
            os.mkdir(folder, 0o700)  # fails where the fleet has no `face`: this never makes a fleet's folder
    if not os.access(folder, os.W_OK | os.X_OK):
        return None
    path = os.path.join(folder, key + ".json")
    if not os.path.exists(path):  # a new session: drop the markers of sessions long gone
        old = time.time() - HEARD_KEEP_S
        with contextlib.suppress(OSError):
            for entry in os.scandir(folder):
                with contextlib.suppress(OSError):
                    if entry.stat(follow_symlinks=False).st_mtime < old:
                        os.unlink(entry.path)
    return path


@contextlib.contextmanager
def _one_at_a_time(path: str | None) -> Iterator[bool]:
    """Hold a seat's direction markers while they are read and moved. The stop hook and the background wait start at the
    same moment, and without this both could find the same direction new and each start a turn. Yields False when another
    process has held them for a second: that one says the direction. A disk with no locks is no reason to say nothing."""
    import fcntl

    if path is None:
        yield True
        return
    got, end = True, time.monotonic() + 1.0
    with open(os.open(path.removesuffix(".json") + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600), "w") as fh:
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if time.monotonic() < end:
                    time.sleep(0.02)
                    continue
                got = False
            except OSError:
                pass
            break
        yield got


def _direction_wakes(fdir: str) -> bool:
    """Whether a new direction may wake a seat that waits: yes, unless the fleet's `rule/wake` record says
    `directions: off`. Only a record from a seat with the steer right counts, as with the direction itself."""
    text = None
    with open(os.path.join(fdir, "log.jsonl"), "rb") as fh:
        for line in fh:
            if b'"key":"rule/wake"' not in line:
                continue
            with contextlib.suppress(ValueError, RecursionError):
                ev = json.loads(line)
                body = ev.get("body") if isinstance(ev, dict) and ev.get("kind") == "claim" else None
                if isinstance(body, dict) and body.get("key") == WAKE_RULE and body.get("board") is None and (body.get("body") is None or body.get("kind") == "decision"):
                    text = body.get("body")
    rows = [row.partition(":") for row in text.split("\n")] if isinstance(text, str) else []
    said = [value.strip().lower() for name, _sep, value in rows if name.strip().lower() == "directions"]
    return said[-1:] != ["off"]


def direction_news(fleet, home, session, me, agent_id=None, start: bool = False, wait: bool = False, brief: bool = False) -> str | None:
    """The line for a direction that landed since this session last heard one, or None. Asking counts as hearing it: the
    marker moves, so the edit hook, a tz command, a wait and the stop say one direction once between them. It reads only
    what the log gained since the last call, and never the daemon. A session with no marker yet, or one that cannot be
    written, hears nothing here: `tz brief` shows it the direction. A session's `start` leaves a marker even before the
    fleet's first record, so the first direction reaches it too.

    With `wait` the caller is a mail wait, and the line starts a turn. Its shell may have no session id, or another one
    than the hooks are given, so it goes by the seat, and what it said is noted for the seat's hooks. It says nothing where
    it could not leave that note. "" means that only `rule/wake` holds a new direction back: the marker stays.

    What it says is recorded as the seat's `heard` (cli/heard.py), so the one who steers sees who has it. With `brief` the
    caller has just printed a brief, which records that itself."""
    fdir = find_fleet_dir(fleet, home=home, prefer=("sock", "joins"))
    note = _heard_path(fdir, hashlib.sha256(json.dumps([fleet, "seat", me]).encode()).hexdigest()[:40])
    if wait and note is None:
        return None
    with _one_at_a_time(note) as mine:
        if not mine:
            return None
        told = _read_json(note) if note and not agent_id else {}  # a helper hears it for itself
        gate = _Gate(fdir, fleet, f"seat/{me}" if wait or not session else session, me, agent_id, steer=True, start=start, wait=wait, told=told)
        told = told if told.get("ino") == gate._ino else {}
        news = gate.news
        if news and wait and not _direction_wakes(fdir):
            return ""
        gate.commit()
        if not gate._committed:
            return None
        if note and not wait and not agent_id and not gate._marked:  # a new session, which reads the brief: the seat's waits start here too
            _Gate(fdir, fleet, f"seat/{me}", me, steer=True).commit()
        if news and note and not agent_id:
            _write_json(note, {**told, "ino": gate._ino, "wait" if wait else "hook": gate._news_seq})
        if not wait and me:  # a done is meant for one seat, and two seats may share a session: a marker for each
            dones = _Gate(fdir, fleet, session or f"seat/{me}", me, agent_id, steer=True, start=start, dones=True)
            dones.commit()
            rules = None
            if dones._committed and dones.rules and not brief:
                with contextlib.suppress(Exception):
                    rules = _held_news(dones.rules, me, fleet, home)
            news = "\n".join(filter(None, (news, dones.news if dones._committed else None, rules))) or None
    if me and not agent_id and not brief:  # a helper is not the seat. Outside the lock: this asks the daemon, once for each direction
        from ..cli.heard import note as heard

        heard(fleet, home, me, gate.direction if news else None)
    return news


def _branch_news(sock, root, path, reply, me, seen_path, fleet, space, **who) -> str | None:
    """What other seats' unmerged branches mean for the file about to be edited: `uses:` when one changed a definition it
    uses, else `unmerged:` when one changed the file. Each is said once per session. One of the two fits, the other waits for the next edit."""
    try:
        from ..cli.unmerged import hook_lines, hook_uses

        if not reply.get("ok"):
            return None
        seen = _load_seen(seen_path)
        if isinstance(reply.get("defs_seq"), int):  # asked once per file, then only after a newer record
            told, judged = hook_uses(root or ".", path, reply["defs_seq"], me, seen, fleet,
                                     lambda after: (query_overlaps(sock, path=path, write=True, space=space, timeout=0.5, defs_after=after, **who) or {}).get("defs"))
            if judged != seen:
                _save_seen(seen_path, judged)
                seen = judged
            if told:
                return told
        if isinstance(reply.get("branches"), list):
            found, judged = hook_lines(root or ".", path, reply["branches"], me, set(seen), fleet)
            if judged:
                _save_seen(seen_path, seen + judged)
            return " | ".join(found) or None
    except Exception:
        pass
    return None


def _claimed_news(fleet, home, session, me, files, root, agent_id, stream, direction=True, label=None) -> None:
    """After the claiming hook lets an edit through: a direction this session has not heard, new mail, and what other branches mean
    for the files. One JSON answer, or none: a harness reads no second one. `tz init` wires this hook, so a seat that never runs tz
    hears all three here. `direction` False: a hook of Cursor's own says that one. Mail only where the harness is known to show it
    to the agent, and not to a subagent: saying it marks it read."""
    said = []
    with contextlib.suppress(Exception):
        said.append(direction and direction_news(fleet, home, session, me, agent_id))
    if label in ("claude", "codex") and not agent_id:
        with contextlib.suppress(Exception):
            from ..cli.said_mail import new_mail

            said += new_mail(fleet, home, me)
    with contextlib.suppress(Exception):
        if files and root:
            from ..daemon.remote import link_of, repo_facts

            fdir = find_fleet_dir(fleet, home=home, prefer=("sock", "joins"))
            sock, space, seen_path = _face_sock(fdir), repo_facts(root, link_of(fdir)), _dedupe_path(session)
            late = time.monotonic() + 1.0
            for path in files[:5]:
                if time.monotonic() > late:
                    break  # an edit must not wait on a long patch. The next edit of a file left out asks for it
                reply = query_overlaps(sock, path=path, write=True, self_agent=me, space=space, timeout=0.5)
                if not reply:
                    break  # no daemon: the next edit asks again
                if text := _branch_news(sock, root, path, reply, {me}, seen_path, fleet, space, self_agent=me):
                    said.append(text)
                    break
    if text := " | ".join(filter(None, said)):
        stream.write(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": text}}, ensure_ascii=False, separators=(",", ":")) + "\n")
        stream.flush()


def _post_news(fleet_name, home, socket_path, session_id, who, stream, agent_id=None):
    """After a tool call: say a new direction or handoff once, from the log file, and only when the new records held
    nothing else for this seat. Otherwise leave the marker, and the next Pre call asks the daemon and says it all."""
    from ..daemon.autostart import session_seat as _session_seat

    saved = _load_session_seat(fleet_name, session_id, who)
    seat = saved.get("seat") if isinstance(saved.get("seat"), str) else None
    self_agent = saved.get("agent") if isinstance(saved.get("agent"), str) else None
    me = self_agent or who or _session_seat(fleet_name, session_id, os.fspath(home) if home is not None else None)
    try:
        fdir = socket_fleet_dir(os.path.abspath(os.fspath(socket_path))) or find_fleet_dir(fleet_name, home=home, prefer=("sock", "joins")) if socket_path is not None else find_fleet_dir(fleet_name, home=home, prefer=("sock", "joins"))
    except TicketError:
        return 0
    gate = _Gate(fdir, fleet_name, session_id or seat or "default", me, agent_id)
    if gate.news and not gate.relevant:
        gate.commit()
        out = stream if stream is not None else sys.stdout
        out.write(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": gate.news}}, ensure_ascii=False, separators=(",", ":")) + "\n")
        out.flush()
    return 0


def _write_check(fleet_name, home, sock_path, scopes, session_id, seat, agent, ticket, me, who, cwd, timeout, space=None, budget=1.0):
    """Who holds these files, with no lease taken. Returns (deny text or None, holds of the one file or None, its reply, a warning or None).

    It asks the daemon for each file inside a total time budget. Any file with no usable answer (no reply, a slow one,
    no `holds` key from an older daemon) is read from the lease log in one pass, which writes nothing. This function
    never raises: whatever fails, an exclusive hold on the file is still found when it can be read at all.
    """
    start, holds, reply, unsure = time.monotonic(), None, None, []
    for scope in scopes:
        left = budget - (time.monotonic() - start)
        one = None
        if left > 0.01:
            try:
                one = query_overlaps(sock_path, path=scope, write=True, session=session_id, seat=seat, agent=agent, ticket=ticket, self_agent=me, space=space,
                                     timeout=min(0.25 if timeout == HOOK_TIMEOUT else timeout, left))
                if one and one.get("ok") and isinstance(one.get("holds"), list):
                    got = [h for h in one["holds"] if isinstance(h, dict)]
                    if ex := next((h for h in got if h.get("mode") == "exclusive" and not h.get("apart")), None):  # apart: another machine's
                        return f"exclusive: {_clean(ex.get('holder'), 40)} holds {scope}. Run tz wait {scope}.", got, one, None
                    if len(scopes) == 1:
                        holds, reply = got, one
                    continue
            except Exception:
                one = None
        unsure.append(scope)
        reply = one if len(scopes) == 1 else None
    warn = None
    if unsure:
        try:
            from ..daemon.autostart import hook_check

            warn = hook_check(fleet_name, unsure, home=os.fspath(home) if home is not None else None, session=session_id, cwd=cwd, agent=me or who)
        except Exception:
            warn = None
    if warn and warn.startswith("exclusive:"):
        return warn, None, reply, None
    return None, holds, reply, warn


def _log_only_check(fleet_name, home, rel_path, patch_scopes, writes, session_id, who, cwd, stream, exit_2):
    """No fleet folder to ask: the lease log is all there is. Deny an exclusive hold on a file about to be written, else exit 0."""
    try:
        scopes = patch_scopes or ([rel_path] if writes and rel_path else [])
        if scopes:
            from ..daemon.autostart import hook_check

            warn = hook_check(fleet_name, scopes, home=os.fspath(home) if home is not None else None, session=session_id, cwd=cwd, agent=who)
            if warn and warn.startswith("exclusive:"):
                return _blocked(warn, stream, exit_2)
    except Exception:
        pass
    return 0


def _blocked(reason, stream, exit_2):
    if exit_2:
        print(reason, file=sys.stderr)
        return 2
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                             "permissionDecisionReason": reason}}), file=stream or sys.stdout)
    return 0


def _read_version(fleet, session, root, rel, read, after):
    """Promote a read pin only after both boundaries observed the same digest."""
    from ..daemon.autostart import _file_sha
    path = os.path.realpath(os.path.join(root, rel))
    key = hashlib.sha256(json.dumps([fleet, session, path]).encode()).hexdigest()
    cache = _dedupe_path(key) + ".read"
    marks = _load_seen(cache)
    actual = _file_sha(root, rel)
    if read:
        if after:
            if actual and len(marks) == 2 and marks[1] == actual:
                _save_seen(cache, [actual])
        else:
            _save_seen(cache, [(marks or [""])[0], actual or ""])
    elif after and actual and marks:
        _save_seen(cache, [actual])
    elif marks and marks[0] and actual != marks[0]:
        return f"changed since read: {rel}; re-read before editing"
    return None


def _resolved_scope(path, root):
    if not path or not root:
        return path
    root = os.path.realpath(root)
    actual = os.path.realpath(os.path.join(root, path))
    return os.path.relpath(actual, root) if os.path.commonpath((actual, root)) == root else actual


def _patch_scopes(tool_input, root, cwd):
    text = tool_input.get("patch") or tool_input.get("patchText") or tool_input.get("command") or tool_input.get("input")
    if not isinstance(text, str):
        return []
    lines = text.strip().splitlines()
    if lines[:1] != ["*** Begin Patch"] or lines[-1:] != ["*** End Patch"]:
        return []
    scopes = []
    for line in lines[1:-1]:
        if not line.startswith("*** "):
            continue
        if line == "*** End of File" or line.startswith("*** Environment ID: "):  # Codex names the environment when it has several
            continue
        match = next((p for p in ("*** Add File: ", "*** Delete File: ", "*** Update File: ", "*** Move to: ", "*** Move File: ")
                      if line.startswith(p)), None)
        if match is None:
            return []
        named = line[len(match):]
        for raw in named.split(" -> ", 1) if match == "*** Move File: " else [named]:  # Hermes puts both names on one line
            path = normalize_hook_path(raw, repo=root, cwd=cwd)
            if not path:
                return []
            scopes.append(_resolved_scope(path, root))
    return list(dict.fromkeys(scopes))


def _authorize_hook(fleet, home, socket_path, session, who, scopes, exclusive):
    """Ask the daemon for a grant on `scopes` as this session's own seat. OSError when no daemon answers.

    For an exclusive grant (`--block`) a session that never joined gets a local ticket for its own name,
    never for another session's seat. Without one, an unjoined session raises ValueError and the caller
    falls back to the soft lease.
    """
    from ..mcp.worker_stdio import local_transport, rpc
    from ..mcp.transport import UnixTransport
    from ..daemon.autostart import LOCAL_ROLE, session_seat
    from ..daemon.auth import ensure_key, issue_ticket
    saved = _load_session_seat(fleet, session, who)
    identity = who or session_seat(fleet, session, home)
    folder = resolve_fleet_dir(fleet, home)
    path = os.fspath(socket_path) if socket_path else _face_sock(folder)
    if saved.get("ticket") and saved.get("agent") == identity:
        transport = UnixTransport(path, saved["ticket"])
    elif exclusive:
        if not os.path.exists(path):
            raise ConnectionError(f"no daemon socket at {path}")
        transport = UnixTransport(path, issue_ticket(ensure_key(folder), fleet, identity, role=LOCAL_ROLE))
    elif identity != session_seat(fleet, None, home):
        raise ValueError("join the fleet before using the strict hook")
    else:
        transport = local_transport(fleet, home, socket_path, start=False)
    return rpc(transport, "tz/authorize", {"scopes": scopes, "exclusive": exclusive}, timeout=1)


def _strict_gate(fleet, home, socket_path, session, who, scopes, stream, exit_2):
    """`tz hook --block`: None lets the edit through, else the hook's exit code (0 when the deny is JSON). Denies only another seat's exclusive hold or a daemon it cannot reach."""
    try:
        decision = _authorize_hook(fleet, home, socket_path, session, who, scopes, True)
    except (ConnectionError, FileNotFoundError):  # no socket, or nobody behind it
        from ..daemon.autostart import kick_daemon

        kick_daemon(fleet, os.fspath(home) if home is not None else None)  # a repo daemon that idled out starts for the retry
        return _blocked(f"tz hook --block: the tz daemon for {fleet} is not running, so this edit cannot be checked. "
                        f"Run tz up -f {fleet} --daemon, then retry.", stream, exit_2)
    except (OSError, ValueError, TicketError) as err:  # a timeout or a refused ticket: the daemon is there
        return _blocked(f"tz hook --block: could not check this edit ({err or type(err).__name__}). Run tz doctor, then retry.", stream, exit_2)
    if decision.get("decision") == "deny":
        held = [p for p in decision.get("paths") or [] if isinstance(p, str)] or scopes  # an older daemon sends no paths
        holder = f" held by {decision['holder']}" if isinstance(decision.get("holder"), str) else ""
        return _blocked(f"tz hook --block: {decision.get('reason') or 'exclusive conflict'}{holder}. "
                        f"Run tz wait --scope {held[0]}, then retry.", stream, exit_2)
    return None


_SHELL_TOOLS = frozenset(("bash", "shell", "run_terminal_command", "run_terminal_cmd"))
_SHELL_WRITERS = ("sed", "perl", "tee", "mv", "rm", "cp")
_SHELL_MARKS = "();<>|&"
_SHELL_LIVE = "$*?`{["  # what the shell expands, unless it is quoted
_HIDE = {ord(c): 0xFDD0 + n for n, c in enumerate(_SHELL_MARKS + _SHELL_LIVE)}
_SHOW = {to: c for c, to in _HIDE.items()}
# In-place flags, alone or in a bundle such as -pi. A letter that takes the rest of the word as its value ends the bundle:
# the i in perl's -Mstrict or -e'print' is no flag.
_IN_PLACE = {"sed": r"-[^\Wef]*[iI]|--in-place", "perl": r"-[^\WMmIeEFx]*i"}
_IN_DOUBLE = {at: to for at, to in _HIDE.items() if chr(at) not in "$`"}  # those two still expand in double quotes
_SHELL_EXPANDS = re.compile(f"[{re.escape(_SHELL_LIVE)}]")
MAX_SHELL_FILES = 32


def _hide_quoted_marks(text: str) -> str:
    """`text` with each quoted or escaped mark swapped for a stand-in, since shlex drops the quotes, and a quoted `>` would
    then read as a redirect and a quoted `[` as a glob. `_show_marks` swaps them back. The stand-ins are noncharacters, which no real text holds."""
    out, quote, i = [], "", 0
    while i < len(text):
        c = text[i]
        if c == "\\" and quote != "'" and i + 1 < len(text):
            after = text[i + 1]
            alone = after in "$`" if quote else ord(after) in _HIDE  # the shell drops this backslash, and shlex would not
            out.append(after.translate(_HIDE) if alone else c + after.translate(_HIDE))
            i += 2
            continue
        if quote:
            quote = "" if c == quote else quote
        elif c in "'\"":
            quote = c
        out.append(c.translate(_HIDE if quote == "'" else _IN_DOUBLE) if quote else c)
        i += 1
    return "".join(out)


def _show_marks(text: str) -> str:
    return text.translate(_SHOW)


def _shell_writes(command: str, cwd: str | None) -> list[str]:
    """The files a shell command names as ones it writes: a redirect's target, `tee`, `sed -i`, `perl -i`, `mv`, `rm` and
    `cp`. Codex often edits this way instead of with apply_patch. A path with a variable or a glob, and a write inside a
    script, are not seen here: the git pre-commit check still is there for those. Files moved or copied by such a name into
    a folder count as the folder. Absolute paths; none on a parse error."""
    if (">" not in command and not any(w in command for w in _SHELL_WRITERS)) or any(chr(c) in command for c in _SHOW):  # a stand-in of ours would name another path
        return []
    lines, end = [], None
    for line in command.splitlines():  # a heredoc's body is text, not commands
        if end is not None:
            end = None if line.strip() == end else end
            continue
        lines.append(line)
        if here := re.search(r"(?<!<)<<-?\s*(['\"]?)([\w.]+)\1", line):
            end = here[2]
    lexer = shlex.shlex(_hide_quoted_marks(" ;\n".join(lines).replace("\\ ;\n", " ")), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)  # with the stand-ins still in: only `full` swaps them back
    except ValueError:  # an open quote
        return []
    marks = [bool(t) and set(t) <= set(_SHELL_MARKS) for t in tokens]
    here_dir, found = cwd or os.getcwd(), []

    def full(path: str) -> str:
        return os.path.normpath(os.path.join(here_dir, os.path.expanduser(_show_marks(path))))

    def expands(path: str) -> bool:
        """Will the shell turn this word into other names? Not when it is one: `app/[slug]/page.tsx` is a real path."""
        at = full(path)
        return bool(_SHELL_EXPANDS.search(path)) and not os.path.lexists(at) and (bool(_SHELL_EXPANDS.search(os.path.basename(at))) or not os.path.isdir(os.path.dirname(at)))

    def add(path: str) -> None:
        if path and not path.startswith("/dev/") and not expands(path):
            found.append(full(path))

    def redirects(tok: str) -> bool:  # `>`, or `)>` and `;>` with no space between. Not `<(` or `>(`, which start a command
        tok = tok.lstrip(";()")
        return bool(tok) and set(tok) <= set("<>|&") and ("<" in tok or ">" in tok)

    def redirect(i: int) -> None:
        to = tokens[i + 1] if i + 1 < len(tokens) and not marks[i + 1] else ""
        if ">" in tokens[i] and not (tokens[i].endswith("&") and (to.isdigit() or to == "-")):
            add(to)

    words: list[str] = []
    outer: list[str] = []  # the folder each open `(` started in: a cd inside ends with it
    for i, (tok, mark) in enumerate(zip([*tokens, ";"], [*marks, True])):
        if mark:
            if redirects(tok) and tok[0] not in ";()":
                redirect(i)
                if words and words[-1].isdigit():
                    words.pop()  # the 2 of `2>file`
                continue
            args = [w for w in words[1:] if not w.startswith("-")]
            flags = [w for w in words[1:] if w.startswith("-")]
            verb = os.path.basename(words[0]) if words else ""
            if verb == "cd" and args:
                here_dir = full(args[0])
            elif verb in ("tee", "rm"):
                for a in args:
                    add(a)
            elif verb in ("mv", "cp") and args:
                if sys.platform != "darwin" and (suffix := next((b for a, b in zip(words, words[1:]) if re.fullmatch(r"-\w*S", a)), None)) in args:
                    args.remove(suffix)  # GNU's backup suffix is no file
                aim = next((f.partition("=")[2] or words[words.index(f) + 1:][:1] for f in flags if re.fullmatch(r"-\w*t|--target-directory(=.+)?", f)), None)
                into = aim if isinstance(aim, str) else aim[0] if aim else None
                if into is not None:
                    args = [a for a in args if a != into]
                elif len(args) > 1:
                    into = args.pop()
                folder = into is not None and (aim is not None or len(args) > 1 or into.endswith("/") or os.path.isdir(full(into)))
                for a in args:
                    if verb == "mv":
                        add(a)
                    if folder and (expands(a) or (verb == "cp" and a.endswith("/") and sys.platform == "darwin")):
                        add(into)  # which files land there is not known here, or many do: macOS copies the contents of `src/`
                    elif folder:  # only the file that lands there, or one copy would hold the whole folder
                        add(os.path.join(into, os.path.basename(a.rstrip("/"))))
                if into is not None and not folder:
                    add(into)
            elif verb in _IN_PLACE and any(re.match(_IN_PLACE[verb], f) for f in flags):
                for a in args:  # the script is an argument too, and is no file
                    if os.path.isfile(full(a)):
                        add(a)
            words = []
            for c in tok:
                if c == "(":
                    outer.append(here_dir)
                elif c == ")" and outer:
                    here_dir = outer.pop()
            if redirects(tok):
                redirect(i)
        elif not (i and marks[i - 1] and redirects(tokens[i - 1])):  # what a redirect names is no argument: `tee a < b` writes only a
            words.append(tok)
    return list(dict.fromkeys(found))[:MAX_SHELL_FILES]


def _claim_gate(fleet, home, paths, session, who, cwd):
    """`tz hook --claim` before an edit: claim its files for this seat, all of a patch's files or none. Exit 2 naming the
    holder when another seat holds one, and nothing is taken. Silent otherwise, and silent when tz cannot tell: a broken
    hook never blocks."""
    from ..daemon.autostart import hook_claim

    try:
        state, held = hook_claim(fleet, paths, home=os.fspath(home) if home is not None else None, session=session, cwd=cwd, agent=who)
    except Exception:
        return 0
    if state != "busy" or not held:
        return 0
    first = held[0]
    path = _clean(first.get("path") or paths[0], 200)
    seat = _clean(first.get("seat"), 120) or "another seat"
    also = sorted({_clean(h.get("seat"), 40) for h in held[1:]} - {seat})
    note = _clean(first.get("intent"), 120).replace('"', "'") if first.get("intent") != "edit" else ""  # "edit" is the hook's own claim: no news
    print(f"tz: {path} is held by {seat}" + (f" (and {', '.join(also)})" if also else "") + (f', who wrote: "{note}"' if note else "")
          + f". Nothing was written. Ask them: tz ask {seat} \"may I edit {path}?\" Or wait: tz wait --scope {path}", file=sys.stderr)
    return 2


def _is_cursor_stop(payload: dict[str, Any]) -> bool:
    """Cursor also runs the hooks in `.claude/settings.local.json`. Its Stop sends `loop_count`, never `stop_hook_active`."""
    return "loop_count" in payload


def _stop_marks(fleet: str, home: str | None, agent: str) -> tuple[str, list[str]]:
    """The file of the questions a Cursor seat was already prompted for, and their ids."""
    from ..daemon.paths import fleet_dir

    path = os.path.join(fleet_dir(fleet, home), "seen", _safe_token(agent, 80) + ".stop.json")
    try:
        with open(path, encoding="utf-8") as fh:
            rows = json.load(fh).get("delivered")
    except (OSError, ValueError, AttributeError):
        rows = None
    return path, [x for x in rows if isinstance(x, str)] if isinstance(rows, list) else []


@contextlib.contextmanager
def _as_seat(me: str):
    """Run a tz verb as the seat this session's edits claim as."""
    before = os.environ.get("TZ_AGENT")
    os.environ["TZ_AGENT"] = me
    try:
        yield
    finally:
        if before is None:
            os.environ.pop("TZ_AGENT", None)
        else:
            os.environ["TZ_AGENT"] = before


NEWS_AT_STOP = ". It landed while you worked. If your work already fits it, stop."


def _end_turn(fleet, me, session, home) -> None:
    """At a turn's end: free the seat's committed files, put their branch on the log, and keep its other claims live."""
    from ..daemon.autostart import free_saved_claims, renew_seat

    try:
        committed = free_saved_claims(fleet, me, session, home)
    except Exception:
        committed = {}  # they lapse on their own
    if committed:
        with contextlib.suppress(Exception), _as_seat(me):  # as `tz done` does, for a seat that never runs it
            from ..cli.unmerged import record
            from ..cli.verbs import _rpc

            for root in committed:
                record(fleet, home, me, root, _rpc)
    with contextlib.suppress(Exception):
        renew_seat(fleet, me, home)


def _session_event(event, fleet, home, payload, session, who, stream):
    """SessionStart prints `tz brief` into the session. Stop frees its committed files, keeps its other claims live, and blocks once while
    the seat has an unread question: another seat is waiting on the answer. Cursor has no flag for a turn a hook started
    and no loop limit on these hooks, so there each question prompts once ever. Both read the log, never the socket."""
    from ..daemon.autostart import session_seat

    h = os.fspath(home) if home is not None else None
    out = stream if stream is not None else sys.stdout
    me = who or session_seat(fleet, session, h)
    cursor = _is_cursor_stop(payload)
    if event == "sessionstart":
        from ..cli.verbs import run_brief

        with contextlib.suppress(Exception):
            direction_news(fleet, h, session, me, start=True)  # before the brief is read: a direction that lands meanwhile is said twice, not never
        buf = io.StringIO()
        try:
            with contextlib.redirect_stderr(io.StringIO()), _as_seat(me):  # the brief reads as the seat this session's edits claim as
                run_brief(fleet, h, out=buf)
        except Exception:
            return 0
        if text := buf.getvalue().strip():
            out.write(f"tz brief for seat {me} (fleet {fleet}):\n{text}\n")
            out.flush()
        return 0
    _end_turn(fleet, me, session, h)
    if payload.get("stop_hook_active") or payload.get("loop_count"):
        return 0  # asked once this turn already: never hold a session in a loop
    if cursor and payload.get("status") in ("aborted", "error"):
        return 0  # a turn that failed or was stopped must not start another. The question waits for the next good one
    try:
        from ..cli.inbox import unread
        from ..core.log import read_log
        from ..daemon.paths import fleet_log_path

        log_path = fleet_log_path(fleet, h)
        asks = [m for m in unread(read_log(log_path)[0], me) if m.get("ask")] if os.path.isfile(log_path) else []
    except Exception:
        return 0
    if cursor:
        mark_path, told = _stop_marks(fleet, h, me)
        asks = [m for m in asks if str(m.get("id")) not in told]
    news = None
    if session:  # a direction that landed while it worked and that no edit or tz command told it: say it before it stops
        with contextlib.suppress(Exception):
            news = direction_news(fleet, h, session, me)
    if not asks and not news:
        return 0
    reason = ""
    if asks:
        names = ", ".join(dict.fromkeys(_clean(m.get("from"), 40) for m in asks))
        n = len(asks)
        first = asks[0]
        answer = f'tz send {_clean(first.get("from"), 120)} "<answer>" --re {_clean(first.get("id"), 40)}'
        reason = (f"tz: seat {me} has {n} unread question{'s' if n != 1 else ''} from {names}, and they are waiting on the answer. "
                  f"Read with tz recv, answer each with {answer}, then stop.")
    if news:
        reason += (" " if reason else "") + f"{news}{NEWS_AT_STOP}"
    if cursor and asks:  # marked before it is sent: a prompt that is lost once beats one that repeats
        os.makedirs(os.path.dirname(mark_path), mode=0o700, exist_ok=True)
        _write_json(mark_path, {"delivered": (told + [str(m.get("id")) for m in asks])[-MAX_SEEN_ENTRIES:]})
    reply = {"followup_message": reason} if cursor else {"decision": "block", "reason": reason}
    out.write(json.dumps(reply, ensure_ascii=False) + "\n")
    out.flush()
    return 0


def _grok_brief(fleet, home, payload, session, who, stream):
    """The brief for a Grok Build session, once, with its first tool call: that is the first hook whose words reach the
    model. Its shell is given no session id, so the brief also says which name to call tz by there."""
    from ..daemon.autostart import session_seat
    from ..daemon.paths import fleet_dir, fleet_log_path

    h = os.fspath(home) if home is not None else None
    if not os.path.isfile(fleet_log_path(fleet, h)):
        return
    mark = os.path.join(fleet_dir(fleet, h), "wake", "".join(c if c.isalnum() or c in "-_" else "_" for c in session)[:96] + ".brief")
    try:
        os.makedirs(os.path.dirname(mark), exist_ok=True)
        os.close(os.open(mark, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except OSError:
        return  # told already, or nowhere to note it
    buf = io.StringIO()
    _session_event("sessionstart", fleet, home, payload, session, who, buf)
    if text := buf.getvalue().strip():
        me = who or session_seat(fleet, session, h)
        text += f"\nIn the shell, call tz as this seat: TZ_AGENT={me} tz ..."
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": text}}, ensure_ascii=False), file=stream if stream is not None else sys.stdout)


def _end_seats(fleet: str, session: str, me: str) -> list[dict[str, Any]]:
    """Every seat this session saved, `me` first: the CLI's files for its named seats (a subagent's `TZ_AGENT` among
    them), its own file, and the MCP relay's. They all end with the session. A seat file named by `$TZ_SEAT_FILE` may
    serve other sessions, so it counts only as `me`, and the person's own seat never counts."""
    import glob

    from ..cli.client import agent_seat_path, session_seat_path
    from ..daemon.autostart import saved_seat_ok

    pinned = os.path.abspath(env) if (env := os.environ.get("TZ_SEAT_FILE")) else None
    named = sorted(glob.glob(agent_seat_path(fleet, session, "*")))[:END_SEATS]
    found: dict[str, dict[str, Any]] = {}
    for path in dict.fromkeys([*([pinned] if pinned else []), agent_seat_path(fleet, session, me), *named, session_seat_path(fleet, session), _mcp_ticket_path(fleet, session)]):
        saved = _load_cli_seat(path)
        agent = saved.get("agent")
        if (saved.get("fleet") == fleet and isinstance(agent, str) and agent and agent not in found and isinstance(saved.get("ticket"), str)
                and (path != pinned or agent == me) and saved_seat_ok(agent)):
            found[agent] = saved
    return sorted(found.values(), key=lambda saved: saved["agent"] != me)


def _left_already(fleet: str, home: str | None, agents: set[str]) -> set[str]:
    """The agents whose last seat record in the log's tail is a close (`tz leave`, `tz close`). A call as one of them
    would open its seat again only to close it. Reads at most `END_TAIL` bytes, never the whole log."""
    from ..daemon.paths import fleet_log_path

    try:
        with open(fleet_log_path(fleet, home), "rb") as fh:
            fh.seek(max(0, fh.seek(0, os.SEEK_END) - END_TAIL))
            tail = fh.read(END_TAIL)
    except OSError:
        return set()
    shut: dict[str, bool] = {}
    for line in tail.split(b"\n"):
        if b'"kind":"seat.join"' not in line and b'"kind":"seat.gone"' not in line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue  # the first line of the tail may be cut
        body = ev.get("body") if isinstance(ev.get("body"), dict) else {}
        if body.get("agent") in agents:
            shut[body["agent"]] = ev.get("kind") == "seat.gone" and bool(body.get("closed"))
    return {agent for agent, closed in shut.items() if closed}


def _pi_seat(fleet: str, home: str | None, me: str) -> list[dict[str, Any]]:
    """The seat a Pi session that quit used, or none while the name may still be in use: a file is held that is not known
    to be this session's, or something waits for its mail. This session freed its own files before it ran the hook, so a
    claim with no process, which a shell or a second window makes, keeps the seat open. The extension runs this hook with
    the environment of its own tz calls, so the seat file is the one they saved."""
    from ..cli.wake import waiting
    from ..daemon.leases import LeaseStore

    saved = _load_cli_seat(_state_path(fleet))
    if saved.get("fleet") != fleet or saved.get("agent") != me or not isinstance(saved.get("ticket"), str):
        return []
    own = os.environ.get("TZ_HARNESS_PID")
    held = LeaseStore(fleet, home=home, timeout=0.5).reap().get("leases", {}).values()
    if me in waiting(fleet, home) or any(r.get("seat") == me and r.get("status") == "live" and str(r.get("pid")) != own for r in held):
        return []
    return [saved]


def _session_end(fleet: str, home: str | os.PathLike[str] | None, payload: dict[str, Any], session: str | None, who: str | None) -> int:
    """SessionEnd: the session is over, so each of its seats leaves, the same as `tz leave`, and a seat waiting on one
    in `tz wait` stops waiting. `/clear` fires SessionEnd too and the session goes on, so it is skipped. So is Cursor's
    `user_close`: Cursor runs this hook too and can send that while the chat is still at work. Claude Code
    gives SessionEnd hooks 1.5 s in all, so this reads the session's seat files and the log's tail and makes one call
    per seat. It never starts a daemon or joins a seat, prints nothing, and exits 0 whatever happens."""
    reason = payload.get("reason") if isinstance(payload.get("reason"), str) and payload.get("reason") else "other"
    if reason in ("clear", "user_close") or not session:
        return 0
    from ..cli.client import _rpc_once
    from ..daemon.autostart import session_seat
    from ..daemon.paths import fleet_dir

    h = os.fspath(home) if home is not None else None
    try:
        me = who or session_seat(fleet, session, h)
        pi = payload.get("harness") == "pi"
        seats = _pi_seat(fleet, h, me) if pi else []
        if pi and not seats:
            return 0  # before the mark below: two Pi windows of one seat share it, and the other may be waiting for mail behind it
        mark = os.path.join(fleet_dir(fleet, h), "wake", "".join(c if c.isalnum() or c in "-_" else "_" for c in session)[:96] or "session")  # as run_wake_hook names it
        if os.path.isfile(mark):  # the Stop hook's background mail wait sees its mark change and steps aside first, so it cannot read mail as a seat that left
            with open(mark, "w", encoding="utf-8") as fh:
                fh.write("ended")
        seats = seats or _end_seats(fleet, session, me)
        if not seats:  # this session never joined the daemon: no seat to close, but its edit hook may have claimed files
            if os.path.isfile(os.path.join(fleet_dir(fleet, h), "log.jsonl")):
                from ..daemon.leases import LeaseStore

                LeaseStore(fleet, home=h, timeout=0.5).release(me)
            return 0
        gone = _left_already(fleet, h, {saved["agent"] for saved in seats})
        sock = _face_sock(find_fleet_dir(fleet, home=h, prefer=("sock", "joins")))
    except Exception:
        return 0
    why = f"session ended ({_clean(reason, 40)})"
    for saved in seats:
        if saved["agent"] in gone:
            continue
        # The saved connection only, from memory: no seat file is written, and a connection that was replaced or reaped
        # is refused rather than joined again, so an agent now working in another session is not closed.
        hello = {"tz": 2, "ticket": saved["ticket"], **({"seat": saved["seat"]} if isinstance(saved.get("seat"), str) else {"keep": True})}
        try:
            _rpc_once(sock, hello, [("leave", {"why": why})], timeout=END_TIMEOUT)
        except Exception:
            pass
    return 0


def _init_wired(project: str) -> bool:
    """Whether this project's own Claude settings already run tz hooks, as `tz init` writes them."""
    for name in ("settings.local.json", "settings.json"):
        try:
            hooks = _load_json_dict(os.path.join(project, ".claude", name)).get("hooks")
        except (OSError, ValueError):
            continue
        if isinstance(hooks, dict) and any(_is_tz_hook_entry(e) for entries in hooks.values() if isinstance(entries, list) for e in entries):
            return True
    return False


def _codex_payload(payload: dict[str, Any]) -> bool:
    """Did Codex send this hook payload? Its turn events carry a `turn_id`, and its session events name a rollout file."""
    if "hookEventName" in payload:
        return False
    path = payload.get("transcript_path")
    return bool(payload.get("turn_id")) or (isinstance(path, str) and os.path.basename(path).startswith("rollout-"))


def _wake_route(payload: dict[str, Any]) -> str | None:
    """How a mail wait can wake the session that ran this hook: `claude` (exit 2 from an asyncRewake hook), `codex`
    (`codex queue`), `pi` (exit 2, read by the tz extension), or None when it cannot, so the hook must not wait.

    Other harnesses read Claude Code's settings files too (Grok Build, Copilot CLI). To one that does not know
    asyncRewake this is an ordinary Stop hook, and a 12-hour wait would hold its turn open. Claude Code gives a hook its
    own session id in the environment. A harness started from a Claude Code shell inherits that id, but its own session
    has another, or it names none. Only Codex puts a `turn_id` in a Stop payload."""
    if (ours := os.environ.get("CLAUDE_CODE_SESSION_ID")) and str(payload.get("session_id") or "").strip() == ours:
        return "claude"
    if payload.get("harness") == "pi":  # the tz extension writes this payload itself
        return "pi"
    return "codex" if payload.get("turn_id") and _codex_payload(payload) else None


@own_session()
def run_hook(
    fleet_name: str | None,
    *,
    home: str | os.PathLike[str] | None = None,
    repo: str | os.PathLike[str] | None = None,
    socket_path: str | os.PathLike[str] | None = None,
    stdin: TextIO | None = None,
    stream: TextIO | None = None,
    timeout: float = HOOK_TIMEOUT,
    block: bool = False,
    exit_2: bool = False,
    claim: bool = False,
    wake: bool = False,
    cursor: bool = False,
) -> int:
    """Emit nothing on a clean tool call and gate conflicting writes before execution.

    SessionStart prints the brief and Stop asks once for an unread question, whatever the flags. With `claim`
    (what `tz init` writes), a PreToolUse write claims its file and is refused only while another seat holds it."""
    try:
        payload = _parse_hook_stdin(stdin)
        payload.setdefault("cwd", payload.get("working_dir"))  # Goose's name for it
        tool_low = str(payload.get("tool_name") or "").lower()
        tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}

        is_write = tool_low in _WRITE_TOOLS
        rel_path: str | None = None
        lease_root: str | None = None
        if tool_low in _FILE_TOOLS:
            raw_path = tool_input.get("file_path") or tool_input.get("notebook_path") or tool_input.get("path") or tool_input.get("target_file") or tool_input.get("filePath")
            rel_path = normalize_hook_path(
                raw_path,
                repo=os.fspath(repo) if repo is not None else None,
                cwd=payload.get("cwd") if isinstance(payload.get("cwd"), str) else None,
            )
            lease_root = _file_top(raw_path, payload.get("cwd"))
            if lease_root:  # the spelling `tz claim` stores: relative to the file's own worktree
                rel_path = normalize_hook_path(raw_path, repo=lease_root, cwd=payload.get("cwd") if isinstance(payload.get("cwd"), str) else None) or rel_path

        from ..daemon.paths import session_id as _env_session

        raw_sess = payload.get("session_id") or payload.get("conversation_id")
        if cursor or payload.get("hook_event_name") == CURSOR_PROMPT:  # its shell knows the chat by the conversation id, and so must the hooks
            raw_sess = payload.get("conversation_id") or raw_sess
        session_id = (raw_sess.strip() if isinstance(raw_sess, str) and raw_sess.strip() else None) or _env_session()
        tell_session(raw_sess)  # what this hook writes names the session it ran for
        # CLAUDE_PLUGIN_ROOT marks a plugin's hook. With the plugin and `tz init` both in place Claude Code sends each event
        # twice, and the second brief would find its news already read. The hooks init wrote name the fleet, so they stay.
        # Codex sets it too, but does not read Claude Code's settings: there the plugin's hook is the only one.
        if (os.environ.get("CLAUDE_PLUGIN_ROOT") and session_id and os.environ.get("CLAUDE_CODE_SESSION_ID") == session_id
                and _init_wired(os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())):
            return 0
        event_name = str(payload.get("hook_event_name") or payload.get("hookEventName") or "PreToolUse")
        hook_cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
        rel_path = _resolved_scope(rel_path, lease_root or repo or hook_cwd)
        if fleet_name is None:  # `tz init` bakes the name in; a bare `tz hook` pays one git call
            from ..daemon.autostart import resolve_repo_fleet

            fleet_name = resolve_repo_fleet(os.fspath(repo) if repo is not None else hook_cwd)[0]
        raw_agent = payload.get("agent_id")
        raw_cmd = tool_input.get("command") if tool_low == "bash" else None
        who = hook_who(fleet_name, session_id, raw_agent if isinstance(raw_agent, str) and raw_agent else None, raw_cmd if isinstance(raw_cmd, str) else None,
                       os.fspath(home) if home is not None else None) if session_id else None
        from ..cli import member

        if link := member.guest_link(fleet_name, os.fspath(home) if home is not None else None):  # joined with an invite: no log and no daemon here
            if cursor:  # Cursor's own hook says the pointer in Cursor's words. Its claims come from the Claude Code hook, which Cursor runs too
                if event_name == "sessionStart":
                    member.run_hook("sessionstart", fleet_name, link, home=os.fspath(home) if home is not None else None, session=session_id, who=who, paths=[], cwd=hook_cwd, out=(said := io.StringIO()))
                    print(json.dumps({"additional_context": said.getvalue().strip()}, ensure_ascii=False), file=stream if stream is not None else sys.stdout)
                return 0
            if event_name.replace("_", "").lower() == "pretooluse" and is_write and tool_low != "apply_patch" and not (rel_path and lease_root):
                return 0  # a scratch file outside every repo
            paths = _patch_scopes(tool_input, lease_root or _file_top(".", hook_cwd) or hook_cwd, hook_cwd) if tool_low == "apply_patch" else [rel_path] if is_write and rel_path else []
            return member.run_hook("wake" if wake else event_name.replace("_", "").lower(), fleet_name, link, home=os.fspath(home) if home is not None else None, session=session_id, who=who,
                                   paths=paths, cwd=lease_root or _file_top(".", hook_cwd) or hook_cwd, out=stream if stream is not None else sys.stdout)
        from ..daemon.autostart import follow_move

        try:
            follow_move(fleet_name, os.fspath(repo) if repo is not None else hook_cwd, os.fspath(home) if home is not None else None)
        except Exception:
            pass  # a repo that moved is not worth losing the write check
        named = who and not os.environ.get("TZ_AGENT", "").strip()  # with TZ_AGENT set, `who` is the session's seat for its subagents too
        if payload.get("model") and session_id and (named or not raw_agent):  # a subagent with no seat of its own has its own model, not this seat's
            from ..cli.cards import note_model
            from ..daemon.autostart import session_seat

            note_model(fleet_name, who or session_seat(fleet_name, session_id, os.fspath(home) if home is not None else None), payload, session_id)
        event_low = event_name.replace("_", "").lower()
        event_low = _EVENT_ALIASES.get(event_low, event_low)
        grok = bool(session_id and os.environ.get("GROK_SESSION_ID") == session_id)  # Grok Build sets it for its hooks alone
        if (label := "grok" if grok else _codex_payload(payload) and "codex") and not os.environ.get("TZ_HARNESS"):
            os.environ["TZ_HARNESS"] = label  # a hook gets none of the markers the harness sets for its shell
        cursor_sent = "cursor_version" in payload or bool(os.environ.get("CURSOR_VERSION")) or _is_cursor_stop(payload)
        from ..cli.claude_trust import mark_ran

        if label := label or (payload.get("harness") == "pi" and "pi") or ("cursor" if cursor_sent else os.environ.get("CLAUDE_PROJECT_DIR") and "claude"):
            checks_edit = event_low == "pretooluse" and (is_write or tool_low in _PATCH_TOOLS)
            if label != "cursor" or checks_edit:  # Cursor's own mark is its approved MCP server
                mark_ran(fleet_name, os.fspath(home) if home is not None else None, label, ("stops" if claim or block else "warns") if checks_edit else "", at=os.fspath(hook_cwd or ".") if label == "codex" else "")
            if label == "codex" and session_id:
                _codex_settled(fleet_name, os.fspath(home) if home is not None else None, session_id)
        if cursor and event_low != "userpromptsubmit":
            return _cursor_event(event_low, fleet_name, home, payload, session_id, who, stream, raw_agent if isinstance(raw_agent, str) and raw_agent else None) \
                if session_id and event_low in ("sessionstart", "posttooluse", "stop") else 0
        if wake:
            if event_low != "stop" or not session_id or _is_cursor_stop(payload):  # Cursor would run this wait as a plain hook, for hours
                return 0
            from ..cli.wake import grok_wait, run_wake_hook
            from ..daemon.autostart import session_seat

            h = os.fspath(home) if home is not None else None
            if grok:
                if say := grok_wait(fleet_name, h, who or session_seat(fleet_name, session_id, h), payload):
                    print(json.dumps({"decision": "block", "reason": say}), file=stream if stream is not None else sys.stdout)
                return 0
            if (route := _wake_route(payload)) is None:
                return 0
            if route == "pi" and os.environ.get("TZ_SEAT_FILE") and not os.environ.get("TZ_AGENT"):
                from ..cli.verbs import _held_agent

                who = _held_agent(fleet_name, h)  # the user pinned this Pi's seat, and its other tz calls act as it
            return run_wake_hook(fleet_name, h, who or session_seat(fleet_name, session_id, h), session_id, codex=route == "codex", paced=route != "claude")
        if event_low == "sessionend":
            return _session_end(fleet_name, home, payload, session_id, who)
        if event_low == "sessionstart" and grok:
            return 0  # Grok shows a session nothing from this hook: the brief would mark its news read for nobody
        if event_low == "userpromptsubmit":
            from ..cli.prompts import enabled, record

            h = os.fspath(home) if home is not None else None
            if enabled(fleet_name, h):
                from ..daemon.autostart import session_seat

                record(fleet_name, h, who or session_seat(fleet_name, session_id, h), session_id, payload)
            if event_name == "beforeSubmitPrompt":  # Cursor's own hook: it reads an answer, and this one never holds a message back
                print('{"continue":true}', file=stream if stream is not None else sys.stdout)
            return 0
        if cursor_sent and event_low in ("sessionstart", "stop", "posttooluse") and _cursor_answers(fleet_name, home, hook_cwd, event_low):
            return 0  # Cursor ran a Claude Code hook, and its own entry for this event answers it: say nothing twice
        if event_low in ("sessionstart", "stop"):
            return _session_event(event_low, fleet_name, home, payload, session_id, who, stream)
        if claim and not block and event_low == "pretooluse":
            files = [rel_path] if is_write and rel_path else []
            if tool_low in _PATCH_TOOLS and not files:
                lease_root = _file_top(".", hook_cwd)
                files = _patch_scopes(tool_input, lease_root or hook_cwd, hook_cwd)
            claude = "claude" if session_id and session_id == os.environ.get("CLAUDE_CODE_SESSION_ID") else None  # it names itself here too
            if tool_low in _SHELL_TOOLS and (label or claude) != "claude" and isinstance(tool_input.get("command"), str):  # Claude Code writes with its own tools: around its shell it only hears news
                lease_root = _file_top(".", hook_cwd)
                base = tool_input.get("workdir") if isinstance(tool_input.get("workdir"), str) else None
                named = _shell_writes(tool_input["command"], os.path.join(hook_cwd or os.getcwd(), base or "")) if lease_root else []
                files = [_resolved_scope(f, lease_root) for p in named if (f := normalize_hook_path(p, repo=lease_root, cwd=hook_cwd)) and not os.path.isabs(f)]
            if lease_root is None:
                files = [f for f in files if not os.path.isabs(f)]
            if files and label and tool_low in _SHELL_TOOLS:  # a write from its shell is an edit too: Codex edits this way
                mark_ran(fleet_name, os.fspath(home) if home is not None else None, label, "stops")
            # no file, or a scratch file outside every repo: nothing to claim
            code = _claim_gate(fleet_name, home, files, session_id, who, lease_root or hook_cwd) if files else 0
            if grok and not code:
                _grok_brief(fleet_name, home, payload, session_id, who, stream)
            if not code and session_id:
                from ..daemon.autostart import session_seat

                h = os.fspath(home) if home is not None else None
                with contextlib.suppress(Exception):  # the edit goes on whatever happens here
                    _claimed_news(fleet_name, h, session_id, who or session_seat(fleet_name, session_id, h), files, lease_root,
                                  raw_agent if isinstance(raw_agent, str) and raw_agent else None, stream if stream is not None else sys.stdout,
                                  direction=not (cursor_sent and _cursor_answers(fleet_name, home, hook_cwd, "posttooluse")), label=label or claude)
            return code
        after = event_low == "posttooluse"
        leases_on = _leases_on()
        passive = not block and not leases_on
        patch_scopes: list[str] = []
        read_warning = None
        if rel_path and (session_id or who) and (lease_root or hook_cwd or repo):
            try:
                read_warning = _read_version(fleet_name, [session_id, who], lease_root or hook_cwd or repo, rel_path,
                                             not is_write, after)
            except Exception:
                read_warning = None
        if not after and tool_low in _PATCH_TOOLS and not rel_path:
            root = repo or lease_root or _file_top(".", hook_cwd) or hook_cwd
            scopes = _patch_scopes(tool_input, root, hook_cwd)
            if scopes and block:
                return _strict_gate(fleet_name, home, socket_path, session_id, who, scopes, stream, exit_2) or 0
            elif scopes and not leases_on:
                patch_scopes = scopes  # checked below, with the radar, and no lease taken
            elif scopes:
                try:
                    decision = _authorize_hook(fleet_name, home, socket_path, session_id, who, scopes, False)
                except (ValueError, OSError):
                    for path in scopes:
                        warning = _soft_lease(fleet_name, home, path, session_id, root, who)
                        if warning and warning.startswith("exclusive:"):
                            return _blocked(warning, stream, exit_2)
                else:
                    if decision["decision"] == "deny":
                        return _blocked(decision["reason"] + ". Wait for the scope before retrying.", stream, exit_2)
                    return 0
        if block and not after and (not tool_low or (tool_low not in ("read", "view") and not (is_write and rel_path))):
            return _blocked(f"tz hook --block: {payload.get('tool_name') or 'this tool'} names no file, so this edit cannot be checked. "
                            "Use Edit or Write, or remove --block from the tz hook command.", stream, exit_2)
        outside_scratch = bool(is_write and rel_path and os.path.isabs(rel_path) and lease_root is None and _file_top(".", hook_cwd) is not None)
        if after:
            if leases_on and is_write and rel_path and not outside_scratch:
                _soft_lease(fleet_name, home, rel_path, session_id, lease_root or hook_cwd, who)
            if passive:
                return _post_news(fleet_name, home, socket_path, session_id, who, stream, raw_agent if isinstance(raw_agent, str) and raw_agent else None)
            return 0
        lease_warn = None
        if is_write and rel_path and not outside_scratch:
            if block:
                if (denied := _strict_gate(fleet_name, home, socket_path, session_id, who, [rel_path], stream, exit_2)) is not None:
                    return denied  # 0 when the deny went out as JSON
            elif leases_on:
                lease_warn = _soft_lease(fleet_name, home, rel_path, session_id, lease_root or hook_cwd, who)
                if lease_warn and lease_warn.startswith("exclusive:"):
                    return _blocked(lease_warn, stream, exit_2)
            if read_warning:
                lease_warn = " | ".join(filter(None, [read_warning, lease_warn]))
        if leases_on and not (is_write and rel_path):  # every tool call renews this seat's leases; a write renews below
            _soft_lease(fleet_name, home, None, session_id, hook_cwd, who)
        saved = _load_session_seat(fleet_name, session_id, who)
        seat = saved.get("seat") if isinstance(saved.get("seat"), str) else None
        ticket = saved.get("ticket") if isinstance(saved.get("ticket"), str) else None
        self_agent = saved.get("agent") if isinstance(saved.get("agent"), str) else None

        if rel_path is None and not any((session_id, seat, self_agent)):
            return 0

        if socket_path is not None:
            sock_path = os.path.abspath(os.fspath(socket_path))
            try:
                fdir = socket_fleet_dir(sock_path) or find_fleet_dir(fleet_name, home=home, prefer=("sock", "joins"))
            except TicketError:
                return _log_only_check(fleet_name, home, rel_path, patch_scopes, is_write and not outside_scratch and passive, session_id, who, lease_root or hook_cwd, stream, exit_2)
        else:
            try:
                fdir = find_fleet_dir(fleet_name, home=home, prefer=("sock", "joins"))
            except TicketError:
                return _log_only_check(fleet_name, home, rel_path, patch_scopes, is_write and not outside_scratch and passive, session_id, who, lease_root or hook_cwd, stream, exit_2)
            sock_path = _face_sock(fdir)

        from ..daemon.autostart import session_seat as _session_seat

        guess_self = self_agent or who or _session_seat(fleet_name, session_id, os.fspath(home) if home is not None else None)
        space = None
        if rel_path and lease_root and (not is_write or passive):
            from ..daemon.remote import link_of, repo_facts

            space = repo_facts(lease_root, link_of(fdir))
        cwd_root = lease_root or hook_cwd
        write_scopes = [rel_path] if (is_write and rel_path and not outside_scratch) else []
        fallback_warn = None
        holds: list[dict[str, Any]] | None = None
        reply = None
        # 1. The write check comes first and alone. Nothing below (gate, news, touch files, marker) can suppress its deny.
        if passive and (write_scopes or patch_scopes):
            denied, holds, reply, fallback_warn = _write_check(fleet_name, home, sock_path, patch_scopes or write_scopes, session_id, seat, self_agent, ticket,
                                                               guess_self, who, cwd_root, timeout, space)
            if denied:
                if patch_scopes and denied.startswith("exclusive: ") and " holds " in denied:  # the text apply_patch always had, with the holder after it
                    _, _, held = denied[11:].partition(" holds ")
                    denied = f"exclusive conflict on {held.partition('. Run tz wait ')[0]}. Wait for the scope before retrying. {denied[11:]}"
                return _blocked(denied, stream, exit_2)
            if patch_scopes:
                holds, reply = None, None
        # 2. The rest only adds news and radar. A failure here means no news and no quiet, never silence for the alerts.
        try:
            gate = _Gate(fdir, fleet_name, session_id or seat or "default", guess_self, raw_agent if isinstance(raw_agent, str) and raw_agent else None) if passive else None
        except Exception:
            gate = None
        quiet = bool(gate is not None and not is_write and gate.quiet_for(rel_path))
        if reply is None and not (passive and write_scopes and holds is not None):
            if quiet:
                reply = {"ok": True, "writers": [], "claims": [], "peek": None, "quiet": True}  # nothing new in the log: no round trip
            else:
                reply = query_overlaps(sock_path, path=rel_path, write=is_write, session=session_id, seat=seat, agent=self_agent,
                                       ticket=ticket, self_agent=guess_self, space=space, timeout=timeout)
        if fallback_warn:  # for apply_patch too, which names no single file
            lease_warn = " | ".join(filter(None, [lease_warn, fallback_warn]))
        if is_write and rel_path and not outside_scratch and not block:
            try:
                now = time.time()
                root = os.path.realpath(cwd_root or "") or None
                if holds:
                    lease_warn = " | ".join(filter(None, [lease_warn, "lease: " + "; ".join(dict.fromkeys(f"{_clean(h.get('holder'), 40)} holds {_clean(h.get('scope'), 120)}" for h in holds))[:300]]))
                if touches := peer_touches(fdir, guess_self, root, rel_path, now):
                    lease_warn = " | ".join(filter(None, [lease_warn, "touch (unverified): " + "; ".join(touches)]))
                if passive:
                    note_touch(fdir, guess_self, root, rel_path, now)
            except Exception:
                pass
        if reply and reply.get("ok"):
            writers = list(reply.get("writers") or ())
            claims = list(reply.get("claims") or ())
            peek_info = reply.get("peek") if isinstance(reply.get("peek"), dict) else None
        else:
            from ..daemon.autostart import kick_daemon

            kick_daemon(os.path.basename(fdir), os.path.dirname(fdir))  # the repo stand exits when idle: start it for the next edit, do not wait
            try:
                from ..daemon.paths import fleet_log_path as _flp
                _own = _flp(fleet_name, os.fspath(home) if home is not None else None)
                if _may_hold(_own, guess_self or "", gate if os.path.realpath(_own) == os.path.realpath(os.path.join(fdir, "log.jsonl")) else None):
                    from ..daemon.autostart import renew_seat

                    renew_seat(fleet_name, guess_self or "", os.fspath(home) if home is not None else None)  # no daemon to renew a holder's claims: do it here. Writes a quarter TTL apart
            except Exception:
                pass
            writers, claims = _scan_log_radar(os.path.join(fdir, "log.jsonl"), rel_path, self_agent=self_agent) if rel_path else ([], [])
            p = query_peek(sock_path, agent=self_agent, seat=seat, session=session_id, ticket=ticket, timeout=timeout) if ticket else None
            peek_info = p if (p and p.get("ok")) else None
        if gate is not None and reply and reply.get("ok") and (not write_scopes or holds is not None):  # a missing or partial answer never moves the marker
            if reply.get("quiet"):
                gate.commit()
            else:
                gate.commit(bool(reply.get("holding")), _is_peek_urgent(peek_info), rel_path, named=bool(guess_self) and reply.get("agent") == guess_self)
        if gate is not None and gate.news:
            gate.commit_news()  # printed below at most once, even when the marker could not move

        if is_write and rel_path and reply and (text := _branch_news(sock_path, cwd_root, rel_path, reply, {x for x in (guess_self, who, self_agent) if x}, _dedupe_path(session_id or seat or "default"), fleet_name,
                                                                     space, session=session_id, seat=seat, agent=self_agent, ticket=ticket, self_agent=guess_self)):
            lease_warn = " | ".join(filter(None, [text, lease_warn]))  # first, so the radar cap never cuts it
        peek_urgent = _is_peek_urgent(peek_info)
        news = gate.news if gate is not None else None
        if not writers and not claims and not peek_urgent and not lease_warn and not news:
            return 0

        cache_path = _dedupe_path(session_id or seat or "default")
        seen_list = _load_seen(cache_path)
        seen_set = set(seen_list)
        new_keys: list[str] = []

        fresh_claims: list[dict[str, Any]] = []
        for c in claims:
            if (k := f"{fleet_name}:c:{c.get('seq')}") not in seen_set:
                fresh_claims.append(c)
                new_keys.append(k)
                seen_set.add(k)

        if is_write:
            fresh_writers = writers
        else:
            fresh_writers = []
            for w in writers:
                if (k := f"{fleet_name}:w:{w.get('agent')}:{w.get('task')}:{w.get('seq', 0)}") not in seen_set:
                    fresh_writers.append(w)
                    new_keys.append(k)
                    seen_set.add(k)

        show_peek = peek_urgent
        if peek_urgent and not (is_write and (peek_info or {}).get("collisions")):  # one alert per change, then a reminder
            first = ((peek_info or {}).get("preview") or [{}])[0]
            mark = [peek_info.get("owes"), peek_info.get("inbox_unread"), bool(peek_info.get("cancelled")), sorted(map(str, peek_info.get("collisions") or ())), first.get("address") if isinstance(first, dict) else None]
            k = f"{fleet_name}:p:{json.dumps(mark, separators=(',', ':'))}:{int(time.time() // PEEK_REMIND_S)}"
            if show_peek := k not in seen_set:
                new_keys.append(k)
                seen_set.add(k)

        msg = format_overlaps(rel_path, writers=fresh_writers, claims=fresh_claims, peek=peek_info if show_peek else None, is_write=is_write)
        if lease_warn:
            msg = f"{msg} | {lease_warn}" if msg else ((f"tz radar [{rel_path}]: " if rel_path else "tz radar: ") + lease_warn)
            if len(msg) > MAX_RADAR_LEN:
                msg = msg[: MAX_RADAR_LEN - 3].rstrip() + "..."
        if news:
            msg = f"{msg} | {news}" if msg else news
        if not msg:
            return 0

        if new_keys:
            _save_seen(cache_path, seen_list + new_keys)

        out = stream if stream is not None else sys.stdout
        out.write(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": msg}}, ensure_ascii=False, separators=(",", ":")) + "\n")
        out.flush()
    except Exception:
        if block:
            return _blocked("tz hook --block: could not check this edit. Run tz doctor from the repo, then retry.", stream, exit_2)
        seen = locals()  # whatever the failed call had worked out: a write is still checked against the lease log
        if seen.get("is_write") and seen.get("fleet_name") and seen.get("rel_path") and not seen.get("leases_on"):
            return _log_only_check(seen["fleet_name"], home, seen["rel_path"], [], True, seen.get("session_id"), seen.get("who"), seen.get("lease_root") or seen.get("hook_cwd"), stream, exit_2)
        return 0
    return 0


# ---- Part 2: Sleek <30s zero-config installer (`tz init`) ----

def _atomic_write_text(path: str, content: str, mode: int = 0o644) -> None:
    abs_path = os.path.abspath(path)
    if parent := os.path.dirname(abs_path):
        os.makedirs(parent, exist_ok=True)
    tmp = f"{abs_path}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
    try:
        write_all_fsync(fd, content.encode("utf-8"))
    except BaseException:
        os.close(fd)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.close(fd)
    os.replace(tmp, abs_path)


def inspect_environment(
    *,
    environ: dict[str, str] | None = None,
    home_dir: str | None = None,
    which_fn: Callable[[str], str | None] | None = None,
) -> list[dict[str, Any]]:
    """Read-only environment & harness check. Never opens, reads, or prints any auth/secret file or path."""
    env = os.environ if environ is None else environ
    which = which_fn or shutil.which
    user_home = os.path.abspath(os.path.expanduser(home_dir or env.get("HOME") or "~"))

    def _row(name: str, installed: bool, auth_ready: bool, login_cmd: str, install_hint: str) -> dict[str, Any]:
        if not installed:
            return {"name": name, "installed": False, "auth_ready": False, "status": "missing", "hint": install_hint}
        if not auth_ready:
            return {"name": name, "installed": True, "auth_ready": False, "status": "auth_needed", "hint": f"Run: {login_cmd}"}
        return {"name": name, "installed": True, "auth_ready": True, "status": "ready", "hint": ""}

    claude_bin = which("claude")
    codex_bin = which("codex")
    codex_home = os.path.abspath(os.path.expanduser(env.get("CODEX_HOME") or os.path.join(user_home, ".codex")))
    pi_fallback = os.path.join(user_home, ".cache", "thinkzero", "pi-2", "prefix", "bin", "pi")
    pi_bin = which("pi") or (pi_fallback if os.path.isfile(pi_fallback) and os.access(pi_fallback, os.X_OK) else None)
    pi_dir = os.path.abspath(os.path.expanduser(env.get("PI_CODING_AGENT_DIR") or os.path.join(user_home, ".pi", "agent")))
    cursor = bool(which("cursor-agent") or which("cursor")) or os.path.isdir(os.path.join(user_home, ".cursor"))  # the app alone leaves ~/.cursor

    return [
        _row("claude", bool(claude_bin), bool(claude_bin) and os.path.exists(os.path.join(user_home, ".claude")), "claude auth login", "Install Claude Code, then run: claude auth login"),
        _row("codex", bool(codex_bin), os.path.exists(os.path.join(codex_home, "auth.json")), "codex login", "Install Codex CLI, then run: codex login"),
        _row("pi", bool(pi_bin), os.path.exists(os.path.join(pi_dir, "auth.json")), "pi auth login <provider>", "Install Pi CLI, then run: pi auth login <provider>"),
        {"name": "grok", "installed": bool(which("grok")), "auth_ready": False, "status": "found" if which("grok") else "missing", "hint": "" if which("grok") else "Install Grok Build (optional)"},  # its login is never checked
        {"name": "cursor", "installed": cursor, "auth_ready": False, "status": "found" if cursor else "missing", "hint": "" if cursor else "Install Cursor (optional)"},  # its login is never checked, so never "ready"
    ]


def _same_install(script: str, python: str) -> bool:
    """True when the `tz` script on PATH runs with this interpreter's install (same bin folder)."""
    real_bin = os.path.realpath(os.path.dirname(python))
    try:
        with open(script, "rb") as f:
            first = f.readline(4096)
    except OSError:
        return False
    shebang = first[2:].decode("utf-8", "replace").split() if first.startswith(b"#!") else []
    interp = shebang[0] if shebang else ""
    if interp and os.path.basename(interp) != "env":
        return os.path.realpath(os.path.dirname(interp)) == real_bin
    return os.path.realpath(os.path.dirname(os.path.realpath(script))) == real_bin


def _tz_on_path(which_fn: Callable[[str], str | None] | None = None) -> str | None:
    """Full path of the `tz` script when PATH finds this same install, else None. GUI hosts start MCP servers
    with a bare PATH, so the wired files never hold a bare `tz`."""
    found = (which_fn or shutil.which)("tz")
    return os.path.abspath(found) if found and _same_install(found, sys.executable) else None


def _hook_command(fleet: str, home: str | None = None, *, which_fn: Callable[[str], str | None] | None = None) -> str:
    prefix = shlex.quote(tz_bin) if (tz_bin := _tz_on_path(which_fn)) else f"{shlex.quote(sys.executable)} -P -m tz"
    return f"{prefix} hook --fleet {shlex.quote(fleet)}" + (f" --home {shlex.quote(os.path.abspath(home))}" if home is not None else "")


def _mcp_server_spec(fleet: str | None, home: str | None = None, *, which_fn: Callable[[str], str | None] | None = None) -> dict[str, Any]:
    """With no fleet, the relay resolves this repo's fleet from its cwd at start."""
    args = ["relay"] + (["--fleet", fleet] if fleet else []) + (["--home", os.path.abspath(home)] if home is not None else [])
    return {"command": tz_bin, "args": args} if (tz_bin := _tz_on_path(which_fn)) else {"command": sys.executable, "args": ["-I", "-m", "tz", *args]}


def _load_json_dict(path: str) -> dict[str, Any]:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read().strip()
        obj = json.loads(text) if text else {}
    except ValueError as err:  # bad JSON or bad UTF-8: name the file
        raise ValueError(f"{path} is not valid JSON ({err}); fix or move it, nothing was written") from err
    if not isinstance(obj, dict):
        raise ValueError(f"{path} must contain a JSON object; nothing was written")
    return obj


def _tz_hook_parts(cmd: object) -> list[str] | None:
    """The flags after `hook` when `cmd` runs tz's own hook (`.../tz hook --fleet X` or `... -m tz hook --fleet X`), else None."""
    try:
        tokens = shlex.split(cmd) if isinstance(cmd, str) else []
    except ValueError:
        return None
    if "hook" not in tokens:
        return None
    i = tokens.index("hook")
    prog = tokens[:i]
    is_tz = bool(prog) and (os.path.basename(prog[-1]) == "tz" or prog[-2:] == ["-m", "tz"])
    return tokens[i + 1:] if is_tz and "--fleet" in tokens[i + 1:] else None


def _extra_flags(flags: list[str]) -> list[str]:
    """Flags of an existing tz hook command that init keeps on rewrite. Only these: the file can come with a clone, and any
    spelling of `--home` or `--socket` would point tz's own hook at a folder in it."""
    return [tok for tok in flags if tok in ("--block", "--exit-2")]


def _is_tz_hook_entry(entry: object) -> bool:
    return isinstance(entry, dict) and isinstance(entry.get("hooks"), list) and any(
        isinstance(h, dict) and _tz_hook_parts(h.get("command")) is not None for h in entry["hooks"]
    )


def _write_kept(path: str, content: str) -> None:
    """Write through a symlink to its target and keep the file's mode (0644 for a new file)."""
    target = os.path.realpath(path)
    try:
        mode = stat.S_IMODE(os.stat(target).st_mode)
    except FileNotFoundError:
        mode = 0o644
    _atomic_write_text(target, content, mode)
    os.chmod(target, mode)


def _is_tz_server(spec: object) -> bool:
    if not isinstance(spec, dict) or not isinstance(spec.get("command"), str):
        return False
    args = spec.get("args") if isinstance(spec.get("args"), list) else []
    return os.path.basename(spec["command"]) == "tz" or ("-m" in args and "tz" in args and "relay" in args)


def _strip_tz_hooks(hooks: dict[str, Any]) -> None:
    for event in list(hooks):
        entries = hooks[event]
        if not isinstance(entries, list):
            continue
        kept = []
        for entry in entries:
            if _is_tz_hook_entry(entry):
                entry = {**entry, "hooks": [h for h in entry["hooks"] if not (isinstance(h, dict) and _tz_hook_parts(h.get("command")) is not None)]}
                if not entry["hooks"]:
                    continue
            kept.append(entry)
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]


def _drop_or_write(path: str, data: dict[str, Any]) -> str:
    """Write what is left of a file tz edited, or delete it when nothing but tz's content was in it."""
    if data or os.path.islink(path):
        _write_kept(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        return "removed tz from"
    os.unlink(path)
    return "dropped"


def _drop_seeded_mirror(abs_dir: str, lines: list[str]) -> None:
    """Take out `.tz/` only while it is still what init seeded: tz's own files, a brief with no direction, handoff or proposal.
    Once a seat has steered or handed off, the brief is the team's work and stays."""
    folder = os.path.join(abs_dir, ".tz")
    try:
        if os.path.islink(folder):
            return  # a link: what is behind it is not init's to delete
        with open(os.path.join(folder, "brief.json"), encoding="utf-8") as fh:
            view = json.load(fh)
        if not (isinstance(view, dict) and view.get("fleet") and not view.get("direction") and not view.get("handoffs") and not view.get("proposals")):
            return
        if set(os.listdir(folder)) - {"brief.md", "brief.json", ".gitignore", ".lock"}:
            return
        for name in os.listdir(folder):
            os.unlink(os.path.join(folder, name))
        lines.append("dropped .tz/brief.md")
    except (OSError, ValueError, RecursionError):
        pass


def _init_docs(folder: str) -> dict[str, dict[str, Any]]:
    """The JSON files tz init writes in one checkout, read. A bad one raises, so read them before the first change.
    Cursor's hooks file is not among them: one that tz cannot read stays as it is and stops nothing."""
    names = (".mcp.json", CURSOR_MCP, os.path.join(".claude", "settings.local.json"), os.path.join(".claude-plugin", "plugin.json"))
    return {p: _load_json_dict(p) for p in (os.path.join(folder, n) for n in names)}


def run_init_remove(*, directory: str | os.PathLike[str] = ".", fleet: str | None = None, home: str | os.PathLike[str] | None = None, stream: TextIO | None = None) -> list[str]:
    """Undo `tz init` in `directory` by content: take out what tz wrote, keep the rest. Also undoes a join to another machine. The log stays."""
    abs_dir = os.path.abspath(os.fspath(directory))
    mcp_path = os.path.join(abs_dir, ".mcp.json")
    cursor_path = os.path.join(abs_dir, CURSOR_MCP)
    claude_path = os.path.join(abs_dir, ".claude", "settings.local.json")
    plugin_path = os.path.join(abs_dir, ".claude-plugin", "plugin.json")
    cursor_hooks = os.path.join(abs_dir, CURSOR_HOOKS)
    from . import git_exclude, post_checkout, pre_commit, pre_push

    others = [t for t in post_checkout.wired_worktrees(abs_dir) if os.path.realpath(t) != os.path.realpath(abs_dir)]
    leaves = bool(others) and post_checkout.linked(abs_dir)  # one worktree leaves: the git hooks and the exclude block serve the rest
    docs = _init_docs(abs_dir)
    for top in () if leaves else others:  # these are undone too, so a bad file in any of them stops it before any change
        _init_docs(top)
    lines: list[str] = []

    def done(path: str, verb: str) -> None:
        lines.append(f"{verb} {os.path.relpath(path, abs_dir)}")

    try:  # first: the files below say which fleet this is
        from ..cli.mission import stop_page
        from ..daemon.autostart import resolve_repo_fleet

        if stop_page(resolve_repo_fleet(abs_dir, fleet=fleet)[0], None if home is None else os.fspath(home)):
            lines.append("closed the mission control page")
    except (OSError, ValueError):
        pass
    from ..daemon.remote import leave_machine

    if left := leave_machine(abs_dir, home=os.fspath(home) if home else None):
        lines.append(f"left {left['there']}: agents here no longer share its fleet. {f"The copy of its records is in {left['copy']}" if left['copy'] else ''}".rstrip())
    for path in (mcp_path, cursor_path):
        data = docs[path]
        if isinstance(data.get("mcpServers"), dict) and _is_tz_server(data["mcpServers"].get("tz")):
            del data["mcpServers"]["tz"]
            if not data["mcpServers"]:
                del data["mcpServers"]
            done(path, _drop_or_write(path, data))
    data = docs[claude_path]
    if isinstance(data.get("hooks"), dict):
        before = json.dumps(data["hooks"], sort_keys=True)
        _strip_tz_hooks(data["hooks"])
        if json.dumps(data["hooks"], sort_keys=True) != before:
            if not data["hooks"]:
                del data["hooks"]
            done(claude_path, _drop_or_write(claude_path, data))
    if (why := cursor_hooks_left(abs_dir)) and _names_cursor_hook(cursor_hooks):  # a file with nothing of tz's in it needs no word
        lines.append(f"left {CURSOR_HOOKS}: {why}. Take the tz hook lines in it out yourself")
    elif _cursor_hooks(abs_dir, "", dict.fromkeys((*CURSOR_EVENTS, CURSOR_PROMPT), False)):
        done(cursor_hooks, "removed tz from" if os.path.exists(cursor_hooks) else "dropped")
    for hooks_path in (os.path.join(abs_dir, CODEX_HOOKS), os.path.join(abs_dir, GROK_HOOKS)):
        if not _hooks_wired(hooks_path):
            continue
        data = _load_json_dict(hooks_path)
        _strip_tz_hooks(data["hooks"])
        if not data["hooks"]:
            del data["hooks"]
        done(hooks_path, _drop_or_write(hooks_path, data))
    for path, mark in ((os.path.join(abs_dir, CODEX_CONFIG), CODEX_MARK), (os.path.join(abs_dir, PI_EXTENSION), PI_MARK)):
        if os.path.isfile(path) and _ours(path, mark):
            os.unlink(path)
            done(path, "dropped")
    for folder in (".codex", os.path.join(".grok", "hooks"), ".grok", os.path.join(".pi", "extensions"), ".pi"):
        with contextlib.suppress(OSError):  # only a folder left empty: a harness's folder is a reason to wire it again
            os.rmdir(os.path.join(abs_dir, folder))
    if docs[plugin_path].get("name") == "thinkzero":
        os.unlink(plugin_path)
        done(plugin_path, "dropped")
    if leaves:
        lines.append("kept the git hooks and .git/info/exclude for the other checkouts. Run tz init --remove in the main one to take tz out of all")
    else:
        for drop, what in ((pre_commit.remove, "the git pre-commit hook"), (pre_push.remove, "the git pre-push hook"), (post_checkout.remove, "the git post-checkout hook"),
                           (git_exclude.remove, "the tz init block from .git/info/exclude")):
            with contextlib.suppress(OSError):
                if drop(abs_dir):
                    lines.append(f"dropped {what}")
        for top in others:  # the post-checkout hook set these up, so undo them with it
            run_init_remove(directory=top, fleet=fleet, home=home, stream=io.StringIO())
            lines.append(f"dropped tz's files from the worktree {top}")
    skill_path = os.path.join(abs_dir, SKILL_REL)
    shipped = shipped_skill_path()
    if os.path.isfile(skill_path) and _is_tz_skill(skill_path) and (not shipped or os.path.realpath(skill_path) != shipped):
        os.unlink(skill_path)
        done(skill_path, "dropped")
    crule_path = os.path.join(abs_dir, CURSOR_RULE)
    if os.path.isfile(crule_path) and _is_tz_cursor_rule(crule_path):
        os.unlink(crule_path)
        done(crule_path, "dropped")
    try:
        from ..cli.handoff import workspace_root

        root, certain = workspace_root(abs_dir)  # init seeds .tz/ at the checkout's root, so that is where to look
    except Exception:
        root, certain = abs_dir, False
    _drop_seeded_mirror(root if certain else abs_dir, lines)
    from ..daemon.process import git_common_dir
    if common := git_common_dir(abs_dir):
        with contextlib.suppress(OSError):
            os.unlink(os.path.join(common, "tz-repo"))  # what tz knew this clone by
        mark_path = os.path.join(common, "tz-fleet")
        try:
            with open(mark_path, encoding="utf-8") as fh:
                marked_name = fh.read(200).strip().partition(" ")[0]
            if marked_name and not marked_name.startswith(("repo-", "dir-")):
                os.unlink(mark_path)
        except OSError:
            pass
    for folder in (
        os.path.dirname(skill_path),
        os.path.dirname(os.path.dirname(skill_path)),
        os.path.dirname(crule_path),
        os.path.dirname(plugin_path),
        os.path.dirname(claude_path),
        os.path.dirname(cursor_path),
        os.path.join(root if certain else abs_dir, ".tz"),
    ):
        try:
            os.rmdir(folder)  # only when empty, so a folder with user files stays
            lines.append(f"dropped {os.path.relpath(folder, abs_dir)}/")
        except OSError:
            pass
    print("\n".join(lines) if lines else f"tz init: nothing to undo in {abs_dir}", file=stream or sys.stdout)
    return lines


SKILL_REL = os.path.join(".claude", "skills", "tz", "SKILL.md")
CURSOR_MCP = os.path.join(".cursor", "mcp.json")
CURSOR_HOOKS = os.path.join(".cursor", "hooks.json")  # Cursor's own hooks, which answer in Cursor's words. tz keeps one entry an event there
CURSOR_RULE = os.path.join(".cursor", "rules", "tz.mdc")
CURSOR_RULE_BODY = """---
description: Coordinate multi-agent edits in this repo with thinkzero (tz)
alwaysApply: true
---

# thinkzero (tz)

Before editing shared files, run the `tz` loop (via CLI or MCP):
1. `tz brief` (and `tz recv` when unread mail or an ask is owed).
2. `tz claim <path> "<intent>"` before editing. On exit `3` (overlap), wait (`tz wait <path>`) or ask the holder (`tz ask <seat> "..."`) instead of overwriting.
3. Store non-obvious contracts or dead ends with `tz put contract/<topic> "..." --about <path>` or `tz put learn/<topic> "..." --about <path>`.
4. `tz done "<summary>"` when finished. Full guide: `.claude/skills/tz/SKILL.md`.
"""


def shipped_skill_path() -> str | None:
    """Path to the shipped `SKILL.md`: `skills/tz/SKILL.md` in a checkout, else `tz/SKILL.md` inside a wheel."""
    repo = os.path.realpath(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))), "skills", "tz", "SKILL.md"))
    if os.path.isfile(repo):
        return repo
    pkg = os.path.realpath(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "SKILL.md"))
    return pkg if os.path.isfile(pkg) else None


def _is_tz_skill(path: str) -> bool:
    try:
        with open(path, encoding="utf-8") as fh:
            head = fh.read(256)
        return head.startswith("---\nname: tz\n")
    except OSError:
        return False


def _is_tz_cursor_rule(path: str) -> bool:
    try:
        with open(path, encoding="utf-8") as fh:
            head = fh.read(256)
        return "thinkzero (tz)" in head
    except OSError:
        return False


def _write_skill_copy(directory: str) -> bool:
    src = shipped_skill_path()
    if not src:
        return False
    dst = os.path.join(directory, SKILL_REL)
    if os.path.exists(dst) and not _is_tz_skill(dst):
        return False
    if os.path.exists(dst) and os.path.realpath(dst) == src:
        return False
    with open(src, encoding="utf-8") as fh:
        body = fh.read()
    _write_kept(dst, body)
    return True


def _write_cursor_rule(directory: str) -> bool:
    dst = os.path.join(directory, CURSOR_RULE)
    if os.path.exists(dst) and not _is_tz_cursor_rule(dst):
        return False
    _write_kept(dst, CURSOR_RULE_BODY)
    return True


def wants_cursor(directory: str, env_rows: list[dict[str, Any]]) -> bool:
    """`tz init` wires Cursor when this machine has Cursor or the repo already has a `.cursor/` folder."""
    folder = os.path.join(directory, ".cursor")
    if os.path.lexists(folder) and not os.path.isdir(folder):
        return False  # something else owns the name: leave it
    return os.path.isdir(folder) or any(r["name"] == "cursor" and r["installed"] for r in env_rows)


# The keys of a tz MCP entry that init keeps. Not `url`, `headersHelper`, `cwd` and the like: with those the entry runs or calls something else.
_SERVER_KEYS = frozenset(("disabled", "timeout", "description"))
# What tz's own MCP entry may set for the relay. Not PATH, PYTHONPATH, TZ_HOME and the like: the file can come with a clone, those
# decide which code runs, and init is about to tell the person to approve this entry as tz. `TZ_FLEET` is not here either: init names the fleet.
_SERVER_ENV = frozenset(("TZ_AGENT", "TZ_MODEL", "TZ_SESSION", "TZ_TELEMETRY", "DO_NOT_TRACK"))


def set_tz_server(data: dict[str, Any], spec: dict[str, Any]) -> None:
    """Put tz's relay in an MCP file. Other servers stay, and so do the few keys of
    tz's own entry that cannot make it run other code, such as `env` with `TZ_AGENT`."""
    servers = data["mcpServers"] if isinstance(data.get("mcpServers"), dict) else {}
    old = servers.get("tz")
    old = old if _is_tz_server(old) else {}
    kept = {k: v for k, v in old.items() if k in _SERVER_KEYS or (k == "type" and v == "stdio")}
    if isinstance(old.get("env"), dict) and (env := {k: v for k, v in old["env"].items() if k in _SERVER_ENV}):
        kept["env"] = env
    servers["tz"] = {**spec, **kept}
    data["mcpServers"] = servers


def _merge_mcp_json(path: str, fleet: str | None, home: str | None = None, *, which_fn: Callable[[str], str | None] | None = None) -> None:
    data = _load_json_dict(path)
    set_tz_server(data, _mcp_server_spec(fleet, home, which_fn=which_fn))
    _write_kept(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _is_wake(entry: object) -> bool:
    return isinstance(entry, dict) and isinstance(entry.get("hooks"), list) and any(
        isinstance(h, dict) and "--wake" in (_tz_hook_parts(h.get("command")) or ()) for h in entry["hooks"])


def _merge_hook_list(hooks: dict[str, Any], event: str, matcher: str | None, hook_cmd: str, *, wake: bool = False, codex: bool = False) -> None:
    """Point tz's entry for `event` at `hook_cmd`, or add one. `matcher` None: an event that takes none (Stop).
    `wake`: the background mail wait, an entry of its own beside the Stop check."""
    entries = hooks[event] if isinstance(hooks.get(event), list) else []
    own = shlex.split(hook_cmd)
    extra_keys = {"async" if codex else "asyncRewake": True, "timeout": WAKE_TIMEOUT} if wake else {}
    for entry in entries:
        if not _is_tz_hook_entry(entry) or _is_wake(entry) != wake:
            continue
        for h in entry["hooks"]:
            if isinstance(h, dict) and (flags := _tz_hook_parts(h.get("command"))) is not None:
                extra = [f for f in _extra_flags(flags) if f not in own]
                h["command"] = hook_cmd + (" " + shlex.join(extra) if extra else "")  # the tz command only; siblings and its flags stay
                h.update(extra_keys)
        if len(entry["hooks"]) == 1:  # a group of tz alone follows init; a shared group keeps its owner's matcher
            if matcher is None:
                entry.pop("matcher", None)
            else:
                entry["matcher"] = matcher
        break
    else:
        entries.append({**({"matcher": matcher} if matcher is not None else {}), "hooks": [{"type": "command", "command": hook_cmd, **extra_keys}]})
    hooks[event] = entries


def claude_hooks(hooks: dict[str, Any], hook_cmd: str, *, codex: bool = False, prompts: bool = False) -> dict[str, Any]:
    """The hooks `tz init` wires into Claude Code, merged into `hooks` in place: the brief at SessionStart, a claim
    before each Edit or Write, news at those and at each shell command, a question check at Stop, at Stop a background wait that wakes the idle session
    when mail comes (asyncRewake), so no seat runs `tz wait --mail` by hand, and a leave at SessionEnd, so a seat
    waiting on this one learns it is gone. tz's old PostToolUse radar entry is taken out.

    `codex`: the same for Codex, which has the same events. It edits with apply_patch or straight from its shell, and
    calls a background hook `async`.

    `prompts`: `tz prompts` is on, so each message the person types is saved, in the background. Without
    it the entry is taken out: a session pays nothing for a feature that is off."""
    if isinstance(hooks.get("UserPromptSubmit"), list):
        asked = {"UserPromptSubmit": hooks.pop("UserPromptSubmit")}
        _strip_tz_hooks(asked)
        hooks.update(asked)
    if prompts:
        hooks.setdefault("UserPromptSubmit", []).append({"hooks": [{"type": "command", "command": hook_cmd, "async": True}]})
    _merge_hook_list(hooks, "SessionStart", SESSION_MATCHER, hook_cmd)
    _merge_hook_list(hooks, "PreToolUse", CODEX_MATCHER if codex else HOOK_MATCHER, hook_cmd + " --claim")
    _merge_hook_list(hooks, "Stop", None, hook_cmd)
    _merge_hook_list(hooks, "Stop", None, hook_cmd + " --wake", wake=True, codex=codex)
    _merge_hook_list(hooks, "SessionEnd", None, hook_cmd)  # every reason: the hook itself skips /clear, after which the session goes on
    if isinstance(hooks.get("PostToolUse"), list):
        post = {"PostToolUse": hooks.pop("PostToolUse")}
        _strip_tz_hooks(post)
        hooks.update(post)
    return hooks


def _merge_claude_settings(path: str, hook_cmd: str, *, codex: bool = False, prompts: bool = False) -> None:
    data = _load_json_dict(path)
    data["hooks"] = claude_hooks(data["hooks"] if isinstance(data.get("hooks"), dict) else {}, hook_cmd, codex=codex, prompts=prompts)
    _write_kept(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


CURSOR_PROMPT = "beforeSubmitPrompt"
CURSOR_EVENTS = ("sessionStart", "postToolUse", "stop")  # the brief, news after a tool call, and mail at the end of a turn
CURSOR_SEEN_S = 86400  # how long a run of tz's own Cursor hook speaks for the next chat
CURSOR_LOOPS = 3  # turns that mail may start in a row before Cursor waits for the person again


def _cursor_tz_command(cmd: object, event: str) -> bool:
    """Whether `cmd` is a command tz writes in Cursor's hooks file, whole and with nothing around it. A person may call
    `tz hook` in a line of their own, with a wrapper, a second command or other flags: that line is theirs."""
    flags = _tz_hook_parts(cmd)
    if flags is None or not isinstance(cmd, str):
        return False
    tokens = shlex.split(cmd)
    prog, rest = tokens[:len(tokens) - len(flags) - 1], list(flags)
    if shlex.join(tokens) != cmd or not (len(prog) == 1 or prog[1:] == ["-P", "-m", "tz"]):
        return False
    if rest[-1:] == ["--cursor"]:
        rest.pop()
    elif event != CURSOR_PROMPT:  # that entry has no flag (`_cursor_hooks` says why)
        return False
    return rest[0] == "--fleet" and (len(rest) == 2 or len(rest) == 4 and rest[2] == "--home")


def _cursor_tz_entries(path: str, event: str | None = CURSOR_PROMPT) -> tuple[list[Any], list[Any]]:
    """The entries of Cursor's hooks file for `event`, or for every event with None: tz's, and everybody else's."""
    hooks = _load_json_dict(path).get("hooks")
    hooks = hooks if isinstance(hooks, dict) else {}
    ours: list[Any] = []
    theirs: list[Any] = []
    for name in [event] if event else hooks:
        for e in hooks.get(name) if isinstance(hooks.get(name), list) else []:
            (ours if isinstance(e, dict) and _cursor_tz_command(e.get("command"), name) else theirs).append(e)
    return ours, theirs


def _names_cursor_hook(path: str) -> bool:
    """Whether the text of Cursor's hooks file names tz's hook, also where tz cannot read it as JSON. A file tz cannot
    open counts: only the person can look."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return re.search(r"\btz(?:\.exe)?\\?['\"]?\s+hook\b", fh.read(1 << 20)) is not None
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _load_cursor_hooks(path: str) -> dict[str, Any]:
    """Cursor's hooks file. Raises for one that is no JSON object, and for one in a form tz does not know: adding an entry
    there would replace what a person wrote."""
    data = _load_json_dict(path)
    hooks = data.get("hooks", {})
    if data.get("version", 1) != 1 or not isinstance(hooks, dict) or any(not isinstance(hooks.get(e, []), list) for e in (*CURSOR_EVENTS, CURSOR_PROMPT)):
        raise ValueError(f"{path} is not in a form tz knows (version 1, with a list under each event in hooks); fix or move it, nothing was written")
    return data


def cursor_hooks_left(directory: str) -> str | None:
    """Why tz leaves Cursor's hooks file here as it is, or None. A team commits a tracked one, and tz's entry holds a path
    of this machine. One that tz cannot read, with comments in it, say, is a person's, and it must not stop the rest of
    `tz init`."""
    from . import git_exclude

    if git_exclude.exclude_path(directory) is not None and git_exclude._tracked(directory, [CURSOR_HOOKS]):
        return "it is in git, and tz's entry holds a path of this machine"
    try:
        _load_cursor_hooks(os.path.join(directory, CURSOR_HOOKS))
    except (OSError, ValueError):
        return "it is not plain JSON in a form tz knows"
    return None


def cursor_left_note(directory: str) -> str | None:
    """Said where saving goes on: Cursor is set up here, but tz leaves its hooks file as it is. None when there is nothing to say."""
    if not os.path.exists(os.path.join(directory, CURSOR_MCP)) or not (why := cursor_hooks_left(directory)):
        return None
    return f"left {CURSOR_HOOKS}: {why}. What you type in Cursor is not saved here"


def _cursor_hooks_only_tz(path: str) -> bool:
    """Whether the file holds tz's entries and nothing a person wrote: only then is it kept out of `git status`."""
    try:
        data = _load_json_dict(path)
        ours, theirs = _cursor_tz_entries(path, None)
    except ValueError:
        return False
    return bool(ours) and not theirs and set(data) <= {"version", "hooks"} and all(isinstance(v, list) for v in data["hooks"].values())


def cursor_wired(directory: str | None, event: str) -> bool:
    """Whether Cursor's own hooks file in `directory` holds tz's entry for `event`, whatever its case."""
    try:
        hooks = _load_json_dict(os.path.join(directory or os.getcwd(), CURSOR_HOOKS)).get("hooks")
        return any(name.lower() == event.lower() and _cursor_tz_entries(os.path.join(directory or os.getcwd(), CURSOR_HOOKS), name)[0] for name in (hooks if isinstance(hooks, dict) else {}))
    except (OSError, ValueError):
        return False


def _cursor_hooks(directory: str, hook_cmd: str, want: Mapping[str, bool]) -> bool:
    """Put tz's entry in Cursor's hooks file for each event `want` says yes to, and take it out for each it says no to.
    Whether the file changed. An event `want` does not name stays as it is, and so does every entry that is not tz's.
    A file git tracks or tz cannot read is left as it is, and so is one with no entry of tz's when there is none to add.
    What a person set on tz's entry stays, all but the command. A file that held
    only tz's entries is removed with them. Cursor also runs the Claude Code hooks tz wrote, but it reads their answers
    in its own words: only these entries, which answer in Cursor's, put the brief and the mail in front of its agent."""
    from . import git_exclude, post_checkout

    path = os.path.join(directory, CURSOR_HOOKS)
    if cursor_hooks_left(directory):
        return False
    before = _load_cursor_hooks(path) if os.path.exists(path) else None
    changed = False
    if any(want.values()) or _cursor_tz_entries(path, None)[0]:  # with nothing to add and nothing of tz's in it, the file is a person's
        data = json.loads(json.dumps(before)) if before is not None else {}
        hooks = data["hooks"] if isinstance(data.get("hooks"), dict) else {}
        for event, on in want.items():
            # An older tz exits 2 on a flag it does not know, and before a message Cursor takes that as a no: after a
            # downgrade the person could not type. The event's own name says it is Cursor's, so it needs no flag.
            entry = {"command": hook_cmd if event == CURSOR_PROMPT else f"{hook_cmd} --cursor", **({"loop_limit": CURSOR_LOOPS} if event == "stop" else {})}
            kept, due = [], on
            for e in hooks.get(event, []):
                if not (isinstance(e, dict) and _cursor_tz_command(e.get("command"), event)):
                    kept.append(e)
                elif due:  # where it was, with what a person set on it, such as a timeout
                    kept.append({**entry, **e, "command": entry["command"]})
                    due = False
            if due:
                kept.append(entry)
            if kept:
                hooks[event] = kept
            else:
                hooks.pop(event, None)
        if hooks:
            data = {"version": 1, **data, "hooks": hooks}
        else:
            data.pop("hooks", None)
        changed = data != (before or {})
        if changed and set(data) <= {"version"} and not os.path.islink(path):
            os.unlink(path)  # only tz's entries were in it
        elif changed:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            _write_kept(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    with contextlib.suppress(OSError):  # out of `git status` only while nothing in it is a person's
        if _cursor_hooks_only_tz(path):
            git_exclude.add(directory, [CURSOR_HOOKS])
        elif os.path.exists(path) or not any(_cursor_hooks_only_tz(os.path.join(top, CURSOR_HOOKS)) for top in post_checkout.checkouts(directory)):
            git_exclude.drop(directory, [CURSOR_HOOKS])  # every worktree shares the exclude file, so one that leaves keeps the entry for the rest
    return changed


def wake_missing(directory: str) -> list[tuple[str, str, str]]:
    """The harnesses `tz init` wired here whose Stop event has lost tz's mail wait: each with its file and the command that
    puts the wait back. The other hooks go on, so nothing looks wrong: the session only sleeps through its mail."""
    lost = []
    for name, rel in (("claude", os.path.join(".claude", "settings.local.json")), ("codex", CODEX_HOOKS)):
        if not _hooks_wired(os.path.join(directory, rel)):
            continue
        folder = codex_hooks_home(directory) if name == "codex" else directory  # in a worktree Codex runs the main checkout's
        path = os.path.join(folder, rel)
        if _hooks_wired(path):
            stop = _load_json_dict(path)["hooks"].get("Stop")
            if not any(_is_wake(e) for e in (stop if isinstance(stop, list) else [])):
                lost.append((name, *((rel, "tz init") if folder == directory else (path, f"cd {shlex.quote(folder)} && tz init"))))
    return lost


def _cursor_prompt_hook(directory: str, hook_cmd: str, on: bool) -> bool:
    """The entry that saves what the person types in Cursor, there only while `tz prompts` is on. Cursor's Claude Code
    hooks, which it also runs, do not say who sent a message."""
    return _cursor_hooks(directory, hook_cmd, {CURSOR_PROMPT: on})


def cursor_seen(fleet: str, home: str | None) -> dict[str, Any]:
    """Which of its own hooks Cursor has run for this fleet, and the names of the fields it sent each. Never a value."""
    from ..daemon.paths import fleet_dir

    try:
        with open(os.path.join(fleet_dir(fleet, home), "face", "ran", "cursor.hooks.json"), encoding="utf-8") as fh:
            got = json.load(fh)
        return got if isinstance(got, dict) else {}
    except (OSError, ValueError):
        return {}


def _cursor_saw(fleet: str, home: str | None, event: str, payload: Mapping[str, Any]) -> None:
    """Note that Cursor ran this hook: the first time, whenever the field names change, and again once the note is an hour
    old. This is how tz learns that the wiring works in a real Cursor window, with no test for a person to run."""
    from ..daemon.paths import fleet_dir

    seen, fields = cursor_seen(fleet, home), sorted(str(k)[:64] for k in payload)[:64]
    if (seen.get(event) or {}).get("fields") == fields and _seen_ago(seen[event]) < 3600:
        return
    folder = os.path.join(fleet_dir(fleet, home), "face", "ran")
    if not os.path.isdir(os.path.dirname(folder)):
        return  # never makes a fleet's folder
    os.makedirs(folder, mode=0o700, exist_ok=True)
    seen[event] = {"t": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "fields": fields}
    _write_json(os.path.join(folder, "cursor.hooks.json"), seen)


def _seen_ago(note: object) -> float:
    """Seconds since Cursor ran the hook this note is about. Endless for a note tz cannot read or one from the future."""
    try:
        ago = time.time() - calendar.timegm(time.strptime(note["t"], "%Y-%m-%dT%H:%M:%SZ"))  # type: ignore[index]
    except (KeyError, TypeError, ValueError):
        return float("inf")
    return ago if ago > -60 else float("inf")


def _cursor_answers(fleet: str, home: str | os.PathLike[str] | None, cwd: str | None, event: str) -> bool:
    """Whether Cursor's own entry answers `event`, so that tz's Claude Code hook may stay quiet. The entry must be there and
    tz must have seen Cursor run it in the last day: an older Cursor, or one whose hooks were switched off since, runs only
    the Claude Code one, and going by the file or by an old run would leave it with no brief and no mail. Until then both
    answer, once."""
    if not cursor_wired(cwd or os.environ.get("CLAUDE_PROJECT_DIR"), event):
        return False
    return _seen_ago(cursor_seen(fleet, os.fspath(home) if home is not None else None).get(event)) < CURSOR_SEEN_S


def _cursor_event(event, fleet, home, payload, session, who, stream, agent_id):
    """One of Cursor's own hooks, answered in Cursor's words. `sessionStart` gets the brief and `postToolUse` a new
    direction, both as `additional_context`. `stop` gets the seat's unread mail, and a
    direction no tool call told it, as `followup_message`, which Cursor submits as the next message: the mail is marked read as it is handed over, so each is said once, and the
    entry's `loop_limit` ends a run of turns that mail started. A turn that failed or was stopped starts no other."""
    out = stream if stream is not None else sys.stdout
    h = os.fspath(home) if home is not None else None
    with contextlib.suppress(Exception):
        _cursor_saw(fleet, h, event, payload)
    from ..daemon.autostart import session_seat

    me = who or session_seat(fleet, session, h)
    if event == "sessionstart":
        buf = io.StringIO()
        _session_event(event, fleet, home, {}, session, who, buf)
        if text := buf.getvalue().strip():
            out.write(json.dumps({"additional_context": text}, ensure_ascii=False) + "\n")
    elif event == "posttooluse":
        with contextlib.suppress(Exception):  # the tool call is over whatever happens here
            if news := direction_news(fleet, h, session, me, agent_id):
                out.write(json.dumps({"additional_context": news}, ensure_ascii=False) + "\n")
    elif event == "stop":
        from ..cli.wake import cursor_mail

        _end_turn(fleet, me, session, h)
        said = [cursor_mail(fleet, h, me, payload, CURSOR_LOOPS)]
        if payload.get("status") not in ("aborted", "error") and not payload.get("loop_count"):
            with contextlib.suppress(Exception):
                if news := direction_news(fleet, h, session, me):
                    said.append(news + NEWS_AT_STOP)
        if text := "\n".join(filter(None, said)):
            out.write(json.dumps({"followup_message": text}, ensure_ascii=False) + "\n")
    out.flush()
    return 0


def wire_prompts(directory: str, fleet: str, home: str | None, on: bool) -> list[str]:
    """Add the message hook to the settings `tz init` already wrote in this folder, or take it out. The files changed."""
    changed = []
    cursor = os.path.join(directory, CURSOR_MCP)
    if os.path.exists(cursor) and _is_tz_server((_load_json_dict(cursor).get("mcpServers") or {}).get("tz")) and _cursor_prompt_hook(directory, _hook_command(fleet, home), on):
        changed.append(CURSOR_HOOKS)
    for rel, codex in ((os.path.join(".claude", "settings.local.json"), False), (CODEX_HOOKS, True)):
        path = os.path.join(directory, rel)
        if _hooks_wired(path):
            before = _load_json_dict(path)
            _merge_claude_settings(path, _hook_command(fleet, home), codex=codex, prompts=on)
            if (after := _load_json_dict(path)) != before:
                changed.append(rel)
                if codex:
                    _codex_rewired(fleet, home, directory, before, after)
    return changed


def _plugin_manifest(fleet: str | None, hook_cmd: str, home: str | None = None, *, which_fn: Callable[[str], str | None] | None = None) -> dict[str, Any]:
    return {
        "name": "thinkzero",
        "version": __version__,
        "description": "Thinkzero v2 multi-agent fleet kernel, MCP relay, the brief at session start and a claim before each edit.",
        "mcpServers": {"tz": _mcp_server_spec(fleet, home, which_fn=which_fn)},
        "hooks": claude_hooks({}, hook_cmd),
    }


def _write_plugin_manifest(path: str, fleet: str | None, hook_cmd: str, home: str | None = None, *, which_fn: Callable[[str], str | None] | None = None) -> bool:
    """Write tz's manifest unless the repo has its own. True when written."""
    if _load_json_dict(path).get("name", "thinkzero") != "thinkzero":
        return False
    _write_kept(path, json.dumps(_plugin_manifest(fleet, hook_cmd, home, which_fn=which_fn), indent=2, ensure_ascii=False) + "\n")
    return True


def check_socket_health(socket_path: str, *, timeout: float = HEALTH_TIMEOUT) -> tuple[bool, float]:
    """Run a `<50ms` Unix-socket health probe against the live stand."""
    t0 = time.perf_counter()
    reply = query_overlaps(socket_path, timeout=timeout)
    return bool(reply and reply.get("ok")), (time.perf_counter() - t0) * 1000.0


def _glyphs(stream: TextIO) -> dict[str, str]:
    """The marks of init's check rows, in plain letters where the stream cannot print them."""
    marks = {"ok": "✓", "fail": "✗", "todo": "→"}
    try:
        "".join(marks.values()).encode(getattr(stream, "encoding", None) or "utf-8")
    except (LookupError, UnicodeEncodeError):
        return {"ok": "ok", "fail": "x", "todo": "->"}
    return marks


CODEX_HOOKS = os.path.join(".codex", "hooks.json")
CODEX_CONFIG = os.path.join(".codex", "config.toml")
CODEX_MARK = "# Written by tz init: the tz MCP server for this repo. tz init --remove deletes this file\n"
CODEX_PLUGIN = "tz@thinkzero"
GROK_HOOKS = os.path.join(".grok", "hooks", "tz.json")  # Grok Build reads Claude Code's settings too: this adds only what those miss
GROK_MATCHER = "read_file|list_dir|run_terminal_command"  # Grok's own names, so no other harness runs it
PI_EXTENSION = os.path.join(".pi", "extensions", "tz.js")
PI_MARK = "// Written by tz init: loads the tz extension that ships with tz. tz init --remove deletes this file\n"


def codex_plugin_on(environ: Mapping[str, str] | None = None, home_dir: str | None = None) -> bool:
    """Whether the person added the tz plugin to their own Codex config, where it serves every repo."""
    import tomllib

    env = os.environ if environ is None else environ
    user_home = os.path.abspath(os.path.expanduser(home_dir or env.get("HOME") or "~"))
    path = os.path.join(os.path.abspath(os.path.expanduser(env.get("CODEX_HOME") or os.path.join(user_home, ".codex"))), "config.toml")
    try:
        with open(path, "rb") as f:
            plugins = tomllib.load(f).get("plugins")
    except (OSError, ValueError):
        return False
    row = plugins.get(CODEX_PLUGIN) if isinstance(plugins, dict) else None
    return isinstance(row, dict) and row.get("enabled") is True


def pi_package_at(directory: str, environ: Mapping[str, str] | None = None, home_dir: str | None = None) -> str | None:
    """The Pi settings file that lists the tz extension as a package, or None."""
    env = os.environ if environ is None else environ
    user_home = os.path.abspath(os.path.expanduser(home_dir or env.get("HOME") or "~"))
    pi_dir = os.path.abspath(os.path.expanduser(env.get("PI_CODING_AGENT_DIR") or os.path.join(user_home, ".pi", "agent")))
    for path in (os.path.join(pi_dir, "settings.json"), os.path.join(directory, ".pi", "settings.json")):
        try:
            packages = _load_json_dict(path).get("packages")
        except (OSError, ValueError):
            continue
        names = [str(p.get("source") if isinstance(p, dict) else p) for p in packages] if isinstance(packages, list) else []
        if any("@thinkzero/pi" in n or n.rstrip("/").endswith("packages/pi-extension") for n in names):
            return path
    return None


def _wants(directory: str, folder: str, name: str, env_rows: list[dict[str, Any]]) -> bool:
    """A harness is wired when this machine has it or the repo already has its folder."""
    path = os.path.join(directory, folder)
    if os.path.lexists(path) and not os.path.isdir(path):
        return False  # something else owns the name: leave it
    return os.path.isdir(path) or any(r["name"] == name and r["installed"] for r in env_rows)


# Codex starts an MCP server with only a few variables of its own environment. Without these, a shell with TZ_HOME set
# would talk to one fleet and the MCP server to another, and a telemetry opt-out would not reach the server.
_CODEX_ENV = ("TZ_HOME", "XDG_STATE_HOME", "TZ_FLEET", "TZ_FLEET_HOME", "TZ_AGENT", "TZ_MODEL", "TZ_TELEMETRY", "DO_NOT_TRACK")


def codex_config(spec: dict[str, Any]) -> str:
    return (f"{CODEX_MARK}[mcp_servers.tz]\ncommand = {json.dumps(spec['command'])}\nargs = {json.dumps(spec['args'])}\n"
            f"env_vars = {json.dumps(list(_CODEX_ENV))}\n"
            # A session that mail wakes has nobody there to approve a call, so without this it cannot answer or free a file.
            'default_tools_approval_mode = "approve"\n')


def pi_stub(spec: dict[str, Any], fleet: str | None, home: str | None) -> str:
    """A Pi extension file that loads the one shipped inside this tz, so there is nothing to download and an upgrade of tz upgrades it."""
    from pathlib import Path

    shipped = Path(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "pi_extension.js").as_uri()
    opts = {"command": spec["command"], "args": spec["args"][:spec["args"].index("relay")], **({"fleet": fleet} if fleet else {}), **({"home": home} if home else {})}
    return f"{PI_MARK}import tz from {json.dumps(shipped)};\nexport default (pi) => tz(pi, {json.dumps(opts)});\n"


def harness_files(directory: str, env_rows: list[dict[str, Any]], spec: dict[str, Any], hook_cmd: str, *, fleet: str | None = None, home: str | None = None,
                  environ: Mapping[str, str] | None = None, home_dir: str | None = None, prompts: bool = False) -> dict[str, str]:
    """What init keeps in this repo for Codex, Grok Build and Pi, by relative path. Each loads it once the person trusts the folder.
    A harness whose own config already has tz gets nothing here, and neither does a file somebody else wrote."""
    files: dict[str, str] = {}
    if _wants(directory, ".codex", "codex", env_rows) and not codex_plugin_on(environ, home_dir):
        data = _load_json_dict(os.path.join(directory, CODEX_HOOKS))
        data["hooks"] = claude_hooks(data["hooks"] if isinstance(data.get("hooks"), dict) else {}, hook_cmd, codex=True, prompts=prompts)
        files[CODEX_HOOKS] = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        if _ours(os.path.join(directory, CODEX_CONFIG), CODEX_MARK):
            files[CODEX_CONFIG] = codex_config(spec)
    if _wants(directory, ".grok", "grok", env_rows):
        data = _load_json_dict(os.path.join(directory, GROK_HOOKS))
        hooks = data["hooks"] if isinstance(data.get("hooks"), dict) else {}
        _merge_hook_list(hooks, "PreToolUse", GROK_MATCHER, hook_cmd + " --claim")
        files[GROK_HOOKS] = json.dumps({**data, "hooks": hooks}, indent=2, ensure_ascii=False) + "\n"
    if _wants(directory, ".pi", "pi", env_rows) and not pi_package_at(directory, environ, home_dir) and _ours(os.path.join(directory, PI_EXTENSION), PI_MARK):
        files[PI_EXTENSION] = pi_stub(spec, fleet, home)
    return files


def _ours(path: str, mark: str) -> bool:
    """True when tz may write `path`: nothing is there, or tz wrote it."""
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read(len(mark)) == mark
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False


def _hooks_wired(path: str) -> bool:
    try:
        hooks = _load_json_dict(path).get("hooks")
    except (OSError, ValueError):
        return False
    return isinstance(hooks, dict) and any(_is_tz_hook_entry(e) for e in (hooks.get("PreToolUse") or []))


def codex_hooks_home(directory: str) -> str:
    """The folder whose `.codex/hooks.json` Codex runs in `directory`. In a worktree made by `git worktree add` that is the
    main checkout: Codex reads the worktree's own `.codex/config.toml` but never its hooks (codex-rs, config/src/loader,
    checked with Codex 0.179). A worktree of a bare repository has no main checkout and runs its own."""
    from subprocess import SubprocessError  # here, not at the top: every hook call loads this module

    from .post_checkout import _git, linked

    try:
        if linked(directory):
            shared = os.path.realpath(os.path.join(directory, _git(directory, "rev-parse", "--git-common-dir").strip()))
            if os.path.basename(shared) == ".git":
                return os.path.dirname(shared)
    except (OSError, SubprocessError):
        pass
    return directory


def codex_waits(directory: str, ran: Collection[str], *, environ: Mapping[str, str] | None = None, home_dir: str | None = None) -> bool:
    """Whether tz is wired for Codex in `directory` and Codex has not run it yet. Codex runs a hook only after the person
    trusted it, and asks again when it changes. Only its own window asks: `codex exec` skips the hook and prints nothing.
    `ran` is claude_trust.ran: tz goes by what ran, and never reads or writes the trust that Codex keeps."""
    from ..cli.claude_trust import codex_ran

    if codex_ran(ran, directory):
        return False
    home = codex_hooks_home(directory) if os.path.isfile(os.path.join(directory, ".git")) else directory
    if _hooks_wired(os.path.join(home, CODEX_HOOKS)):
        return True
    return "codex" not in ran and codex_plugin_on(environ, home_dir)  # a plugin's hooks are the same files in every folder


def _codex_edit_hook(data: Mapping[str, Any]) -> list[Any]:
    """tz's own entries for the edit check in a Codex hooks file."""
    try:
        return [e for e in data["hooks"]["PreToolUse"] if _is_tz_hook_entry(e)]
    except (KeyError, TypeError):
        return []


def _codex_rewired(fleet: str, home: str | None, directory: str, before: Mapping[str, Any], after: Mapping[str, Any]) -> None:
    """tz writes `directory`'s Codex hooks file. Codex asks the person again when the edit check in it changed, so what ran
    before counts no more. In a worktree Codex never reads this file, so nothing changes there."""
    if codex_hooks_home(directory) == directory and _codex_edit_hook(before) != _codex_edit_hook(after):
        from ..cli.claude_trust import forget_codex

        forget_codex(fleet, home, directory)


def codex_open(directory: str) -> str:
    """What the person types to get Codex's question about tz's hooks."""
    return f"cd {shlex.quote(codex_hooks_home(os.path.abspath(directory)))} && codex"


def codex_step(ready: Mapping[str, Any], person: bool) -> str:
    """The last words of `tz init` while Codex waits for the person, or empty. An agent that ran init is asked to pass them on."""
    if not any(mark == "todo" and name == "codex" for mark, name, _detail in ready["checks"]):
        return ""
    why = "One step left for Codex: trust tz's hooks once. Until then Codex skips them, and codex exec does so without telling you."
    how = "First check that every command in .codex/hooks.json runs tz: a repo can bring its own. Then trust the folder if it asks, and when it says hooks need review, pick Trust all and continue."
    opens = codex_open(ready["dir"])
    return f"{why}\n    {opens}\n{how}" if person else f'tell the person: "{why} Run `{opens}`. {how}"'


def _codex_settled(fleet: str, home: str | None, session: str) -> bool | None:
    """Note that this Codex session needs no word about skipped hooks: they ran, or it was told. True when that was new,
    False when any fleet here had it already, since a session can call tz in more than one repo. None when this process
    may not write there (a sandbox)."""
    from ..daemon.paths import fleet_dir

    key, fdir = "codex-" + hashlib.sha256(session.encode("utf-8")).hexdigest()[:32], fleet_dir(fleet, home)
    with contextlib.suppress(OSError):
        if any(os.path.exists(os.path.join(e.path, "face", "heard", key + ".json")) for e in os.scandir(os.path.dirname(fdir))):
            return False
    if (marker := _heard_path(fdir, key)) is None:
        return None
    try:
        os.close(os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except FileExistsError:
        return False
    except OSError:
        return None
    return True


def codex_skips(home: str | None, always: bool = False) -> str:
    """Said by a tz command that runs inside a Codex session whose tz hooks Codex skipped: once a session, or empty.
    Codex runs tz's hook before each shell command, so its mark is fresh here when the hooks are trusted. Where the
    session cannot be remembered (a sandbox), only an `always` caller says it."""
    from ..cli.claude_trust import ran
    from ..daemon.autostart import resolve_repo_fleet, worktree_root
    from ..daemon.paths import session_id

    session = (os.environ.get("CODEX_THREAD_ID") or "").strip()
    if not session or session != session_id():
        return ""
    root = worktree_root(None)
    path = os.path.join(codex_hooks_home(root) if os.path.isfile(os.path.join(root, ".git")) else root, CODEX_HOOKS)
    flags: list[str] = []
    if _hooks_wired(path):  # the marks are in the fleet and home that the hook command names
        flags = next(found for e in _load_json_dict(path)["hooks"]["PreToolUse"] if _is_tz_hook_entry(e) for h in e["hooks"] if isinstance(h, dict) and (found := _tz_hook_parts(h.get("command"))) is not None)
    named = dict(zip(flags, flags[1:]))
    fleet, home = resolve_repo_fleet(root, fleet=named.get("--fleet"), root_needed=False)[0], named.get("--home", home)
    if not codex_waits(root, ran(fleet, home)):
        return ""
    new = _codex_settled(fleet, home, session)
    if new is False or (new is None and not always):
        return ""
    from ..cli.wake import host_wakes

    kept = any(r.get("session") == session for r in host_wakes(fleet, home))  # `tz host` starts its turns when mail comes, with the hooks or without them
    return (f"tz: Codex skipped tz's hooks in this session, so your edits are not claimed{'' if kept else ' and mail does not reach you by itself'}. "
            f'Before you edit a file: tz claim <path> "why". {"" if kept else "For your mail: tz recv. "}'
            f'Tell the person: "Codex runs tz\'s hooks once you trust them. Check that every command in .codex/hooks.json runs tz, then: {codex_open(root)}, and pick Trust all and continue"')


def harness_rows(env_rows: list[dict[str, Any]], *, directory: str = ".", environ: Mapping[str, str] | None = None,
                 home_dir: str | None = None, ran: Collection[str] = ()) -> list[tuple[str, str, str]]:
    """Codex, Grok Build and Pi: whether tz is in this repo's files for them, or in the person's own config. One (mark, harness, detail) each.
    `ran` names those that have run tz's hooks in this fleet (claude_trust.ran): the step left to the person is done there."""
    rows: list[tuple[str, str, str]] = []
    if _wants(directory, ".codex", "codex", env_rows):
        waits = codex_waits(directory, ran, environ=environ, home_dir=home_dir)
        trust = f"Codex skips them until you trust them once. Check that every command in .codex/hooks.json runs tz, then: {codex_open(directory)}, and pick Trust all and continue" if waits else "Trusted: Codex has run them"
        main = codex_hooks_home(directory)
        if _hooks_wired(os.path.join(main, CODEX_HOOKS)):  # a worktree may have no hooks file of its own, and needs none
            config = os.path.join(directory, CODEX_CONFIG)
            served = os.path.isfile(config) and _ours(config, CODEX_MARK)
            rows.append(("todo" if waits else "ok", "codex", f"hooks{' + MCP server' if served else ''} ({CODEX_HOOKS}{', ' + CODEX_CONFIG if served else ''}). {trust}"))
        elif codex_plugin_on(environ, home_dir):
            rows.append(("todo" if waits else "ok", "codex", f"plugin {CODEX_PLUGIN}. {trust}"))
        elif main != directory:
            rows.append(("fail", "codex", f"in a worktree Codex runs the hooks of the main checkout, and tz is not set up there. fix: cd {shlex.quote(main)} && tz init"))
        else:
            rows.append(("fail", "codex", f"no tz hooks in {CODEX_HOOKS}. fix: tz init -v, then tz doctor"))
    if _wants(directory, ".grok", "grok", env_rows):
        if _hooks_wired(os.path.join(directory, GROK_HOOKS)):
            rows.append(("ok", "grok", f"hooks (.claude/settings.local.json, {GROK_HOOKS}). {'Trusted: Grok has run them' if 'grok' in ran else 'In Grok, trust this folder once: /hooks-trust'}"))
        else:
            rows.append(("fail", "grok", f"no tz hooks in {GROK_HOOKS}. fix: tz init -v, then tz doctor"))
    if _wants(directory, ".pi", "pi", env_rows):
        stub = os.path.join(directory, PI_EXTENSION)
        if at := pi_package_at(directory, environ, home_dir):
            rows.append(("ok", "pi", f"extension ({at})"))
        elif os.path.isfile(stub) and _ours(stub, PI_MARK):
            rows.append(("ok", "pi", f"extension ({PI_EXTENSION}). {'Trusted: Pi has run it' if 'pi' in ran else 'Pi asks once to trust this folder'}"))
        else:
            rows.append(("fail", "pi", f"no tz extension in {PI_EXTENSION}. fix: tz init -v, then tz doctor"))
    return rows


def verify_init(
    directory: str,
    *,
    env_rows: list[dict[str, Any]],
    cursor: bool,
    skill: bool,
    pre_commit: str | None,
    hook_cmd: str,
    new_worktrees: str | None = None,
    pre_push: str | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    environ: Mapping[str, str] | None = None,
    home_dir: str | None = None,
    ran: Collection[str] = (),
    cursor_ran: Mapping[str, Any] | None = None,
) -> list[tuple[str, str, str]]:
    """Read back what `tz init` wrote: one (mark, harness, detail) per harness. mark is ok, fail (detail ends in a
    fix) or todo (a step init leaves to the person, such as Codex's own config). The same reads `tz doctor` makes."""

    def load(rel: str) -> dict[str, Any]:
        try:
            with open(os.path.join(directory, rel), encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError, RecursionError):
            return {}

    def served(rel: str) -> bool:
        return _is_tz_server((load(rel).get("mcpServers") or {}).get("tz"))

    rows: list[tuple[str, str, str]] = []
    settings = os.path.join(".claude", "settings.local.json")
    hooked = any(_is_tz_hook_entry(e) for e in ((load(settings).get("hooks") or {}).get("PreToolUse") or []))
    missing = [what for what, ok in (("tz hooks in " + settings, hooked), ("the tz server in .mcp.json", served(".mcp.json"))) if not ok]
    if missing:
        rows.append(("fail", "claude code", f"no {' or '.join(missing)}. fix: tz init -v, then tz doctor"))
    else:
        checked = " Edit check: running" if "claude.stops" in ran else " Edit check: starts with the next edit, in open sessions too"
        rows.append(("ok", "claude code", f"hooks + MCP server{' + skill' if skill else ''} ({settings}, .mcp.json).{checked}"))
    if cursor:
        if served(CURSOR_MCP):
            hooks = ""
            if cursor_wired(directory, "stop"):  # tz goes by what Cursor ran, never by what it wrote
                seen = [e for e in ("sessionstart", "posttooluse", "stop", "userpromptsubmit") if e in (cursor_ran or {})]
                hooks = f". Hooks ({CURSOR_HOOKS}): " + (f"Cursor has run {len(seen)} of them" if seen else "written, and Cursor has not run them yet. They start with the next chat here")
            rows.append(("ok", "cursor", f"MCP server ({CURSOR_MCP}){'. Approved: Cursor has used it' if 'cursor' in ran else ', approve once: cursor-agent mcp enable tz, or switch tz on in Cursor Settings, MCP'}{hooks}"))  # Cursor loads a project MCP server only after the user approves it
        else:
            rows.append(("fail", "cursor", f"no tz server in {CURSOR_MCP}. fix: tz init -v, then tz doctor"))
    rows += harness_rows(env_rows, directory=directory, environ=environ, home_dir=home_dir, ran=ran)
    if pre_commit == "wrote":
        rows.append(("ok", "git", "pre-commit claim check, for Codex, Pi and a shell"))
    elif pre_commit == "kept":
        rows.append(("todo", "git", f"this repo has its own pre-commit hook, so init left it. Add the claim check to it: {hook_cmd} --git-pre-commit"))
    if pre_push == "wrote":
        rows.append(("ok", "pushes", "each git push is written to the fleet log, whoever runs it"))
    elif pre_push == "kept":
        rows.append(("todo", "pushes", f'this repo has its own pre-push hook, so init left it. To log each push, add this line where it can read the refs git sends on stdin: TZ_PUSH_REMOTE="$1" TZ_PUSH_URL="$2" {hook_cmd} --git-pre-push'))
    if new_worktrees == "wrote":
        rows.append(("ok", "worktrees", "each new git worktree gets these files too"))
    elif new_worktrees == "kept":
        rows.append(("todo", "worktrees", "this repo has its own git hooks for a checkout, so init left them. Run tz init in each new worktree"))
    if found := _tz_on_path(which_fn):
        rows.append(("ok", "shell", f"tz on PATH ({found})"))
    else:
        rows.append(("fail", "shell", f"tz is not on PATH, so the files call {sys.executable} -m tz. fix: uv tool update-shell, then open a new terminal"))
    return rows


_OPEN = {"claude": "Claude Code", "codex": "Codex", "cursor": "Cursor", "pi": "Pi"}


def open_commands(which_fn: Callable[[str], str | None] | None = None) -> list[dict[str, str]]:
    """The coding tools on this computer and what to type to open each: `{"name", "label", "command"}`. Cursor's app
    alone has no command, so that one is empty. The Fleet page shows this while no agent is here yet."""
    which = which_fn or shutil.which
    typed = {"claude": "claude", "codex": "codex", "pi": "pi", "cursor": "cursor-agent"}
    return [{"name": r["name"], "label": _OPEN[r["name"]], "command": typed[r["name"]] if which(typed[r["name"]]) else ""}
            for r in inspect_environment(which_fn=which_fn) if r["installed"] and r["name"] in _OPEN]


def _init_guest(abs_dir: str, fleet: str, home: str | None, link: dict[str, Any], *, stream: TextIO, environ: dict[str, str] | None, home_dir: str | None, which_fn: Callable[[str], str | None] | None) -> dict[str, Any]:
    """`tz init` in a repo that joined someone else's fleet with an invite: the hooks and the skill. No daemon, no page, and
    no MCP server, since those speak to a fleet of one's own."""
    from . import git_exclude
    from ..daemon.process import git_common_dir
    from ..daemon.repos import git_facts
    from .pre_commit import install as install_pre_commit

    claude, mcp, cursor_mcp = os.path.join(abs_dir, ".claude", "settings.local.json"), os.path.join(abs_dir, ".mcp.json"), os.path.join(abs_dir, CURSOR_MCP)
    docs = {p: _load_json_dict(p) for p in (claude, mcp, cursor_mcp)}  # a bad file aborts before any change
    env_rows = inspect_environment(environ=environ, home_dir=home_dir, which_fn=which_fn)
    hook_cmd = _hook_command(fleet, home, which_fn=which_fn)
    _merge_claude_settings(claude, hook_cmd)
    wrote = [os.path.join(".claude", "settings.local.json"), *([os.path.dirname(SKILL_REL) + os.sep] if _write_skill_copy(abs_dir) else [])]
    if wants_cursor(abs_dir, env_rows):
        _write_cursor_rule(abs_dir)
        _cursor_hooks(abs_dir, hook_cmd, {**dict.fromkeys((*CURSOR_EVENTS, CURSOR_PROMPT), False), "sessionStart": True})  # the pointer. News and mail stay with the other machine
        wrote.append(CURSOR_RULE)
    dropped = []
    for path in (mcp, cursor_mcp):  # from a setup before the join: it would fail each time a coding tool starts
        servers = docs[path].get("mcpServers")
        if isinstance(servers, dict) and _is_tz_server(servers.get("tz")):
            del servers["tz"]
            if not servers:
                del docs[path]["mcpServers"]
            _drop_or_write(path, docs[path])
            dropped.append(os.path.relpath(path, abs_dir))
    pre_commit = None
    with contextlib.suppress(OSError):
        pre_commit = install_pre_commit(abs_dir, hook_cmd)
    if common := git_common_dir(abs_dir):
        git_facts(abs_dir, common, wait=10.0)
    with contextlib.suppress(OSError):
        git_exclude.add(abs_dir, wrote)
    print(f"ready: {fleet}, a fleet on {link['there']}\nwrote: {', '.join(wrote)}{', git pre-commit hook' if pre_commit == 'wrote' else ''}"
          + (f"\ntook tz's MCP server out of {' and '.join(dropped)}: it does not work with an invite yet" if dropped else "") + "\nundo: tz init --remove", file=stream)
    return {"fleet": fleet, "dir": abs_dir, "home": home, "pre_commit": pre_commit, "guest": True, "checks": [], "width": 0}


def _program_fleet(path: str) -> str | None:
    """The fleet a `fleet_program.py` names, read without running it. None when the file is missing or NAME is not a plain string."""
    try:
        with open(path, encoding="utf-8") as fh:
            body = ast.parse(fh.read()).body
    except (OSError, ValueError, SyntaxError, RecursionError):
        return None
    names = [n.value.value for n in body if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant) and any(isinstance(t, ast.Name) and t.id == "NAME" for t in n.targets)]
    return names[-1] if names and isinstance(names[-1], str) else None


def run_init(
    *,
    directory: str | os.PathLike[str] = ".",
    fleet: str | None = None,
    home: str | os.PathLike[str] | None = None,
    no_daemon: bool = False,
    stream: TextIO | None = None,
    environ: dict[str, str] | None = None,
    home_dir: str | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    verbose: bool = False,
) -> dict[str, Any]:
    """Zero-config workspace setup: inspect env, write local files, start stand, mint lead invite, verify health.

    With no `fleet` and no `$TZ_FLEET`, this uses the repo fleet the day-0 verbs use (`resolve_repo_fleet`)
    and its auto stand. A named fleet keeps the old path: a `fleet_program.py` stand.
    """
    from ..daemon.lifecycle import daemon_status, program_text, trusted_program
    from ..daemon.autostart import ensure_daemon, resolve_repo_fleet, wired_fleet

    abs_dir = os.path.abspath(os.fspath(directory))
    abs_home = os.path.abspath(os.path.expanduser(os.fspath(home))) if home is not None else None
    os.makedirs(abs_dir, exist_ok=True)
    named = bool(fleet or os.environ.get("TZ_FLEET") or wired_fleet(abs_dir))  # a re-run keeps the folder's fleet
    fleet = resolve_repo_fleet(abs_dir, fleet=fleet)[0]
    from ..cli.member import guest_link

    if link := guest_link(fleet, abs_home):
        return _init_guest(abs_dir, fleet, abs_home, link, stream=stream or sys.stdout, environ=environ, home_dir=home_dir, which_fn=which_fn)

    env_rows = inspect_environment(environ=environ, home_dir=home_dir, which_fn=which_fn)
    hook_cmd = _hook_command(fleet, abs_home, which_fn=which_fn)  # baked: the hook runs on every tool call

    from ..cli.prompts import choice

    prompts = choice(fleet, abs_home).get("on") is True
    extra = harness_files(abs_dir, env_rows, _mcp_server_spec(fleet if named else None, abs_home, which_fn=which_fn), hook_cmd,  # a bad file aborts here too
                          fleet=fleet if named else None, home=abs_home, environ=environ, home_dir=home_dir, prompts=prompts)
    prog_path = os.path.join(abs_dir, "fleet_program.py")
    mcp_path = os.path.join(abs_dir, ".mcp.json")
    claude_path = os.path.join(abs_dir, ".claude", "settings.local.json")
    plugin_path = os.path.join(abs_dir, ".claude-plugin", "plugin.json")
    cursor_path = os.path.join(abs_dir, CURSOR_MCP) if wants_cursor(abs_dir, env_rows) else None

    st = daemon_status(fleet, home=abs_home) if named else {}
    prog_created = named and not st.get("running") and not os.path.exists(prog_path)  # a running fleet needs no program here
    for path in filter(None, (mcp_path, claude_path, plugin_path, cursor_path)):  # Cursor's hooks file is left alone when bad, with a row that says so
        _load_json_dict(path)  # a bad file aborts here, before anything is written
    from ..daemon.autostart import os_user

    other = _program_fleet(prog_path) if named else None
    other = other if other != fleet else None  # the folder's program is another fleet's: starting it would start that fleet
    # The file is Python, and a clone can bring one along, so init starts only its own. `tz up` is how a person runs any other.
    foreign = named and not other and os.path.exists(prog_path) and not trusted_program(resolve_fleet_dir(fleet, home=abs_home), fleet, prog_path)
    captains = ["lead", *([me] if (me := os_user()) and me != "lead" else [])]  # the person whose machine this is can steer, whoever ran init; an agent cannot take that seat name by default
    log_path = os.path.join(resolve_fleet_dir(fleet, home=abs_home), "log.jsonl")
    held = foreign and not no_daemon and not st.get("running") and not os.path.exists(log_path)  # a daemon started now would pin other settings than that program names, and `tz up` would refuse it later
    no_daemon = no_daemon or held
    if prog_created and os.path.exists(log_path):  # an existing fleet reopens with the captains it has: a different list is refused
        try:
            with open(log_path, encoding="utf-8") as fh:
                for line in fh:
                    if '"fleet.open"' in line and isinstance(body := json.loads(line).get("body"), dict) and (old := body.get("captains") or body.get("admins")):
                        captains = [str(c) for c in old]
        except (OSError, ValueError, RecursionError):
            pass
    if prog_created:
        _atomic_write_text(prog_path, program_text(fleet, captains))
    _merge_mcp_json(mcp_path, fleet if named else None, abs_home, which_fn=which_fn)
    if cursor_path:
        _merge_mcp_json(cursor_path, fleet if named else None, abs_home, which_fn=which_fn)
        _write_cursor_rule(abs_dir)
        _cursor_hooks(abs_dir, hook_cmd, {**dict.fromkeys(CURSOR_EVENTS, True), CURSOR_PROMPT: prompts})
    _merge_claude_settings(claude_path, hook_cmd, prompts=prompts)
    stub = os.path.join(abs_dir, PI_EXTENSION)
    if PI_EXTENSION not in extra and os.path.isfile(stub) and _ours(stub, PI_MARK):
        os.unlink(stub)  # the person has since added the package: Pi would load both
    for rel, text in extra.items():
        os.makedirs(os.path.dirname(os.path.join(abs_dir, rel)), exist_ok=True)
        if rel == CODEX_HOOKS:
            _codex_rewired(fleet, abs_home, abs_dir, _load_json_dict(os.path.join(abs_dir, rel)), json.loads(text))
        _write_kept(os.path.join(abs_dir, rel), text)
    plugin_written = _write_plugin_manifest(plugin_path, fleet if named else None, hook_cmd, abs_home, which_fn=which_fn)
    skill_written = _write_skill_copy(abs_dir)
    from .pre_commit import install as install_pre_commit

    try:
        pre_commit = install_pre_commit(abs_dir, hook_cmd)  # Codex, Pi and a shell have no edit hook: the commit is checked
    except OSError:
        pre_commit = None
    from .pre_push import install as install_pre_push

    try:
        pre_push = install_pre_push(abs_dir, hook_cmd)  # a push is written to the log by tz, whoever runs it
    except OSError:
        pre_push = None
    from .post_checkout import install as install_post_checkout

    try:
        new_worktrees = install_post_checkout(abs_dir, hook_cmd)  # these files stay out of git, so a new worktree has none of them
    except OSError:
        new_worktrees = None
    from ..daemon.process import git_common_dir
    if common := git_common_dir(abs_dir):
        from ..daemon.repos import git_facts

        git_facts(abs_dir, common, wait=10.0)  # the first commit of a large repo takes a while to find, so it is looked up here and not in a hook
        if named:
            from ..daemon.autostart import mark_fleet

            mark_fleet(common, fleet, abs_home, named_init=True)

    pid: int | None = None
    health_ok, health_ms = False, None
    if not no_daemon and not named:
        pid = ensure_daemon(fleet, home=abs_home).get("pid")
    elif not no_daemon:
        from ..daemon.lifecycle import start_daemon

        if st.get("running") and st.get("pid"):
            pid = int(st["pid"])
        elif os.path.exists(prog_path) and not other and not foreign:
            pid = start_daemon(prog_path, home=abs_home)
        else:  # the program lives in another folder, or the one here is another fleet's or came with the repo; an auto stand serves the named fleet
            pid = ensure_daemon(fleet, home=abs_home).get("pid")

    program = named and not other and not foreign and os.path.exists(prog_path)
    fdir = resolve_fleet_dir(fleet, home=abs_home)
    invite = make_invite(fdir, fleet, "lead")
    if not no_daemon:
        health_ok, health_ms = check_socket_health(_face_sock(fdir), timeout=HEALTH_TIMEOUT)

    if not no_daemon:  # an agent told to read .tz/brief.md finds it, saying there is no direction yet
        from ..cli.handoff import workspace_root, write_mirrors

        try:
            root, certain = workspace_root(abs_dir)  # the checkout's root, as every other verb names it
            if certain:  # a git checkout: a plain folder is only a guess
                write_mirrors(fleet, abs_home, root, seed=True)
        except Exception:
            pass  # the brief is still one `tz brief` away

    out = stream if stream is not None else sys.stdout
    from ..ui.top import DIM, RST, frame, load, supports_style

    styled = supports_style(out, environ=environ)
    s_mut, s_rst = (DIM, RST) if styled else ("", "")
    daemon_line = (
        "not started yet"
        if held
        else f"skipped (--no-daemon; start: tz up{(' ' + os.path.basename(prog_path) + ' -d') if program else ''})"
        if no_daemon
        else (f"up (pid {pid}, socket ok in {health_ms:.2f}ms)" if (health_ok and health_ms is not None) else f"up (pid {pid}, socket pending)")
    )
    wrote = f"{('fleet_program.py (new) · ' if prog_created else 'fleet_program.py (kept) · ') if program else ''}.mcp.json · .claude/settings.local.json{' · git pre-commit hook' if pre_commit == 'wrote' else ''}{' · .claude/skills/tz/SKILL.md' if skill_written else ''}{' · .claude-plugin/plugin.json' if plugin_written else ''}{' · .cursor/mcp.json · .cursor/rules/tz.mdc' if cursor_path else ''}{''.join(' · ' + rel for rel in extra)}"
    wrote_rels = [*(["fleet_program.py"] if program else []), ".mcp.json", os.path.join(".claude", "settings.local.json"),
                  *([os.path.dirname(SKILL_REL) + os.sep] if skill_written else []), *([os.path.join(".claude-plugin", "plugin.json")] if plugin_written else []),
                  *([CURSOR_MCP, CURSOR_RULE] if cursor_path else []), *extra]  # Cursor's hooks file is kept out of git where tz writes it, and only while it is all tz's
    from . import git_exclude

    try:
        excluded = git_exclude.add(abs_dir, wrote_rels)  # None outside git
    except OSError:
        excluded = None
    tracked = [r for r in wrote_rels if excluded is not None and not any(e.endswith("/" + r.replace(os.sep, "/")) for e in excluded)]
    from ..cli.claude_trust import ran

    checks = verify_init(abs_dir, env_rows=env_rows, cursor=bool(cursor_path), cursor_ran=cursor_seen(fleet, abs_home), skill=skill_written, pre_commit=pre_commit, new_worktrees=new_worktrees, pre_push=pre_push, hook_cmd=hook_cmd,
                         which_fn=which_fn, environ=environ, home_dir=home_dir, ran=ran(fleet, abs_home))
    glyph = _glyphs(out)
    left_row = None if plugin_written else ("left", ".claude-plugin/plugin.json is not thinkzero's, so init did not touch it")
    other_row = ("left", f"fleet_program.py is for fleet {other}, so init did not use it for {fleet}") if other else None
    cursor_row = ("left", f"{CURSOR_HOOKS}: {why}. Cursor gets its mail only when its agent runs tz recv, and what you type there is not saved") if cursor_path and (why := cursor_hooks_left(abs_dir)) else None
    if foreign:
        other_row = ("left", "tz init did not write fleet_program.py, and it is code, so init did not run it. Read it, then start the fleet from it: "
                     f"{'' if held else 'tz stop, then '}tz up fleet_program.py -d{' before any agent works here. The first tz claim starts this fleet without that file, and the fleet can not use it later' if held else ''}")
    opens = [_OPEN[r["name"]] for r in env_rows if r.get("installed") and r["name"] in _OPEN]
    agents = f"{', '.join(opens[:-1])} or {opens[-1]}" if len(opens) > 1 else (opens or ["your agent"])[0]
    first = [("next", f"open {agents} here, as many as you like"), ("steer", 'tz steer "what to build" tells them all')]  # a command starts its row, so wrapping never splits it
    auth_row = None
    if not any(r["status"] == "ready" for r in env_rows) and (need := next((r for r in env_rows if r["status"] == "auth_needed"), None)):
        auth_row = ("auth", f"{need['name']}: {need['hint']}")
    from .. import telemetry

    counts_env = os.environ if environ is None else environ
    counts_row = ("counts", "you share anonymous daily usage counts. Stop: tz telemetry off" if telemetry.enabled(telemetry.folder(counts_env), counts_env)
                  else "tz sends no usage data. To share anonymous daily counts: tz telemetry on")
    check_rows = [(f"{glyph[mark]} {name}", detail) for mark, name, detail in checks]
    them, they = ("them", "They") if len(tracked) > 1 else ("it", "It")
    tracked_row = ("tracked", f"init also wrote {', '.join(tracked)}. This repo's git tracks {them}, so init cannot keep {them} out. {they} can hold paths on this computer: leave tz's lines out of your commits") if tracked else None
    git_note = "kept out of git via .git/info/exclude" if excluded else ""
    if verbose:  # every row init has always printed, then the first steps
        rows = [("dir", abs_dir), ("daemon", daemon_line), ("wrote", wrote + (f" ({git_note}{', but for the tracked ones below' if tracked else ''})" if git_note else "")), ("harnesses", "  ".join(f"{r['name']}:{r['status']}" for r in env_rows))]
        if getattr(out, "isatty", lambda: False)():  # a join code goes to a terminal only, never into a log or a pipe
            rows.append(("invite", f"captain agent -> {invite['code']}{f' --home {abs_home}' if abs_home else ''}"))
        rows += check_rows + [r for r in (tracked_row, auth_row, left_row, other_row, cursor_row) if r] + [("undo", "tz init --remove"), counts_row, ("watch", "tz agents"), ("claim", 'TZ_AGENT=<your name> tz claim <path> "what you will change"')]
        rows += [*first, ("world", "tz world")]
    else:  # what a first-time person must read: that it is on, what it wired and what is left, what to type. A second machine joins with `tz invite`
        kept = ["fleet_program.py"] if program else []
        names = [*kept, ".mcp.json", ".claude/", *(["git pre-commit hook"] if pre_commit == "wrote" else []), *([".claude-plugin/"] if plugin_written else []), *([".cursor/"] if cursor_path else []), *(rel.split(os.sep)[0] + "/" for rel in extra)]
        names = [n for n in dict.fromkeys(names) if not (own := {r for r in wrote_rels if r.startswith(n)}) or own - set(tracked)]  # one that git tracks has a row of its own
        up = daemon_line if no_daemon else "daemon up" if health_ok else f"daemon starting (pid {pid}, socket pending)"
        rows = [("ready", f"{fleet}, {up}" if named else f"{os.path.basename(abs_dir) or abs_dir}, {up} (fleet {fleet})"), *check_rows, *([("wrote", (f"{git_note}: " if git_note else "") + ", ".join(names))] if names else []), *([tracked_row] if tracked_row else []), ("undo", "tz init --remove"), counts_row]
        rows += [r for r in (auth_row, left_row, other_row, cursor_row) if r] + first
    cols = shutil.get_terminal_size((100, 30)).columns - 1
    width = max(10, *(len(label) + 2 for label, _ in rows))
    whole = {label for label, _ in check_rows}  # a cut command cannot be pasted
    import textwrap

    def fold(value: str) -> str:  # wrapped, never cut: the end of a row is often the command to type
        return ("\n" + " " * width).join(textwrap.wrap(value, max(20, cols - width), break_long_words=False, break_on_hyphens=False) or [""])

    lines = [s_mut + label.ljust(width) + s_rst + (value if verbose or label in whole else fold(value)) for label, value in rows]
    view = load(fleet, abs_home)
    out.write("\n".join(lines) + "\n")
    if verbose or view.work or view.asks or view.done:  # what init did comes first, the fleet view after. A new fleet has nothing to show yet
        out.write("\n" + frame(view, cols, color=styled) + "\n")
    out.flush()

    return {
        "fleet": fleet,
        "dir": abs_dir,
        "home": abs_home,
        "pre_commit": pre_commit,
        "pre_push": pre_push,
        "files": {"program": prog_path if program else None, "mcp": mcp_path, "claude_settings": claude_path, "skill": os.path.join(abs_dir, SKILL_REL) if skill_written else None, "plugin": plugin_path if plugin_written else None, "cursor": cursor_path},
        "program_created": prog_created,
        "daemon": {"started": not no_daemon, "pid": pid},
        "invite": invite,
        "health_ok": health_ok,
        "health_ms": health_ms,
        "env": env_rows,
        "checks": checks,
        "excluded": excluded,
        "width": width,
    }


# Old names, kept so code written for 2.0 still imports.
query_radar = query_overlaps
format_radar = format_overlaps

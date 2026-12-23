"""Seat cards. A card is what a seat says about itself, kept as the fleet note `seat/<name>`: one `key: value` per line.

tz fills in what it can see (harness, model, worktree, branch, parent). The seat sets the rest with `tz me key=value`.
Any key is allowed, so a harness, a team or an agent can add its own. Readers keep keys they do not know.
A card counts only when the seat it names wrote it.
The `agent` key is a mark the seat sets on itself (`tz me agent=yes`). Hooks, join, and `tz me` with no args never set it.
Harness on the card is not that mark.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sys
from datetime import datetime
from typing import Any, Mapping, TextIO

from ..ui.text import clean_line, safe_json

PREFIX = "seat/"
FIRST = ("harness", "harness_version", "model", "parent", "machine", "worktree", "branch", "plan", "touches")  # printed in this order; other keys follow in the order written
MODEL_RE = re.compile(r"[A-Za-z0-9][\w.:/@+\[\]-]{1,79}")  # a model id, as a harness writes one
KEY_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")
MAX_VALUE = 240
PLAN_WINDOW_S = 3600.0  # another seat's plan shows in a brief while that seat made a tz call this recently


def parse(text: object) -> dict[str, str]:
    """Pure. `key: value` lines to a dict. A line of any other shape is left out."""
    card: dict[str, str] = {}
    for line in str(text or "").splitlines():
        key, sep, value = line.partition(":")
        cleaned = clean_line(value) if sep else ""
        if sep and KEY_RE.fullmatch(key.strip()) and cleaned:
            card[key.strip()] = cleaned
    return card


def dump(card: Mapping[str, str]) -> str:
    keys = [k for k in FIRST if k in card] + [k for k in card if k not in FIRST]
    return "\n".join(f"{k}: {clean_line(card[k])}" for k in keys)


def parent_of(name: str, card: Mapping[str, str], known: set[str] | frozenset[str] | None = None) -> str | None:
    """The seat that started this one: the card's `parent`, else the labels after the first dot of `<child>.<parent>`.

    With `known`, a dotted name counts only when that parent is a seat, so `gpt-5.5` is not a child of `5`.
    """
    if card.get("parent"):
        return card["parent"]
    rest = name.split(".", 1)[1] if "." in name else None
    return rest if rest and (known is None or rest in known) else None


def cards_from(events: list[dict[str, Any]], squatted: set[str] | None = None) -> dict[str, dict[str, str]]:
    """Pure. The latest card of each seat. A `seat/<name>` note from any other writer is not a card.

    `squatted` collects the seats whose key was last written by someone else, so the seat can write it back.
    """
    out: dict[str, dict[str, str]] = {}
    for ev in events:
        body = ev.get("body") if isinstance(ev.get("body"), dict) else {}
        key = body.get("key")
        if ev.get("kind") != "claim" or not isinstance(key, str) or not key.startswith(PREFIX) or body.get("board") is not None:
            continue
        name = key[len(PREFIX) :]
        if ev.get("agent") != name:
            if squatted is not None:
                squatted.add(name)
            continue
        if squatted is not None:
            squatted.discard(name)
        text = body.get("body")
        if text is None:
            out.pop(name, None)
        else:
            out[name] = parse(text)
    return out


def plans(events: list[dict[str, Any]], me: str, now: float) -> list[dict[str, Any]]:
    """Pure. What each other open seat says it is doing, from its card's `plan`, the most recent first. A seat that
    closed, or made no tz call in PLAN_WINDOW_S, is left out, since its plan may be done. `acted_s` is seconds since its
    last call. A plan is not a claim: work with no file, like a release, still takes a topic claim."""
    last: dict[str, float] = {}
    closed: dict[str, bool] = {}
    for ev in events:
        who, kind = ev.get("agent"), ev.get("kind")
        body = ev.get("body") if isinstance(ev.get("body"), dict) else {}
        if kind == "seat.join":
            closed[str(body.get("agent") or who)] = False
        elif kind == "seat.gone":
            if body.get("closed"):
                closed[str(body.get("agent") or who)] = True
            continue  # a close is not the seat acting: a captain or the daemon may write it
        if isinstance(who, str):
            try:
                last[who] = datetime.fromisoformat(str(ev.get("t"))).timestamp()
            except ValueError:
                pass
    rows = [{"seat": seat, "plan": card["plan"], "acted_s": max(0, round(now - last[seat]))}
            for seat, card in cards_from(events).items()
            if seat != me and card.get("plan") and not closed.get(seat) and seat in last and now - last[seat] <= PLAN_WINDOW_S]
    return sorted(rows, key=lambda r: (r["acted_s"], r["seat"]))


def _git_where(cwd: str) -> dict[str, str]:
    """Worktree and branch of `cwd`, read from `.git` with no git call. Empty outside a repo."""
    from ..daemon.autostart import git_top

    top = git_top(cwd)
    if not top:
        return {}
    dot, common = os.path.join(top, ".git"), None
    try:
        if os.path.isfile(dot):  # a worktree: `.git` is a file that points into the main checkout's `.git/worktrees/<name>`
            with open(dot, encoding="utf-8") as f:
                dot = os.path.normpath(os.path.join(top, f.read().strip().removeprefix("gitdir:").strip()))
            with open(os.path.join(dot, "commondir"), encoding="utf-8") as f:
                common = os.path.normpath(os.path.join(dot, f.read().strip()))
        with open(os.path.join(dot, "HEAD"), encoding="utf-8") as f:
            head = f.read().strip()
    except OSError:
        return {}
    base = os.path.dirname(os.path.dirname(common or dot))  # the folder that holds the main checkout
    rel = os.path.relpath(top, base)
    where = rel if not rel.startswith("..") else os.path.basename(top)
    return {"worktree": where, "branch": head.removeprefix("ref: refs/heads/") if head.startswith("ref: ") else f"detached {head[:7]}"}


def detect(env: Mapping[str, str], cwd: str) -> tuple[dict[str, str], dict[str, str]]:
    """What tz can see without asking the seat, as `(seen, hints)`. A field it cannot see is left out, never guessed.

    `seen` is fact (harness, worktree, branch, and the model when a hook was told it) and replaces the card's value. `hints` (model, parent) only fill
    a field the seat has not set, so `tz me model=...` is never undone by an environment variable.
    """
    from ..mcp.detect_harness import clean_harness, detect_harness

    seen: dict[str, str] = {}
    tag = env.get("AI_AGENT", "").split("_")  # Claude Code sets `claude-code_2-1-340_agent`
    harness = detect_harness(tag[0], env)  # the same label `seat.join` records: claude, codex, pi or what TZ_HARNESS names
    if harness == "unknown" and len(tag) > 1:
        harness = clean_harness(tag[0])  # a harness tz has no marker for still names itself here
    if harness != "unknown":
        seen["harness"] = harness
    if "harness" in seen and len(tag) > 1 and tag[1][:1].isdigit():
        seen["harness_version"] = tag[1].replace("-", ".")
    seen.update(_git_where(cwd))
    hints = {"model": env.get("TZ_MODEL") or env.get("ANTHROPIC_MODEL") or "", "parent": env.get("TZ_PARENT") or ""}
    tidy = lambda d: {k: " ".join(v.split())[:MAX_VALUE] for k, v in d.items() if v.strip()}  # noqa: E731
    return tidy(seen), tidy(hints)


def _here(fleet: str, home: str | None, cwd: str, me: str) -> tuple[dict[str, str], dict[str, str]]:
    """`detect` for this process, plus the model its harness named to a hook, and `machine` when this fleet lives on another one (`tz join you@host:path`)."""
    from ..daemon.paths import fleet_dir
    from ..daemon.remote import link_of

    seen, hints = detect(os.environ, cwd)
    note = _model_note(fleet, me)
    if note and not note.get("off") and note.get("session") == _session():
        seen["model"] = note["model"]
    if link := link_of(fleet_dir(fleet, home)):
        seen["machine"] = link["here"]
    return seen, hints


def _stored(fleet: str, home: str | None, me: str) -> tuple[dict[str, str], bool]:
    """This seat's card from the log, and whether another seat wrote over its key last. It parses only the lines that name
    the card: a claim waits for this, and Pi gives a claim 300 ms, which a long log parsed whole would use up."""
    from ..daemon.paths import fleet_log_path

    key, rows, squatted = json.dumps({"key": PREFIX + me}, ensure_ascii=False, separators=(",", ":"))[1:-1].encode("utf-8"), [], set()
    with contextlib.suppress(FileNotFoundError), open(fleet_log_path(fleet, home), "rb") as f:
        data = f.read()
        for line in data.split(b"\n") if key in data else ():  # a new seat has no card yet
            if key in line:
                with contextlib.suppress(ValueError, RecursionError):  # a damaged line is not a card
                    if isinstance(ev := json.loads(line), dict):
                        rows.append(ev)
    return cards_from(rows, squatted).get(me, {}), me in squatted


def _write(fleet: str, home: str | None, me: str, card: Mapping[str, str]) -> None:
    from .verbs import _ok, _rpc

    _ok(_rpc(fleet, home, [("publish", {"claim": {"kind": "evidence", "priority": "low", "body": dump(card)}, "key": PREFIX + me})])[0])


def _log_id(fleet: str, home: str | None) -> str | None:
    """A short name for this fleet's log: the hash of its first line. None when there is no log yet."""
    from ..daemon.paths import fleet_log_path

    try:
        with open(fleet_log_path(fleet, home), "rb") as f:
            return hashlib.sha256(f.readline()).hexdigest()[:16]
    except OSError:
        return None


def _memo_path(fleet: str, me: str) -> str:
    from .client import _safe, _tmp_file

    return _tmp_file("card", fleet, _safe(me)[:64])


def _memo_load(fleet: str, me: str, log_id: str) -> dict[str, Any]:
    """What this seat last detected, kept so a claim costs one small read. Another fleet's or a wiped log's memo is not used."""
    try:
        with open(_memo_path(fleet, me), encoding="utf-8") as f:
            memo = json.load(f)
        return memo if isinstance(memo, dict) and memo.get("log") == log_id else {}
    except (OSError, ValueError):
        return {}


def _memo_save(fleet: str, me: str, log_id: str | None, seen: Mapping[str, str]) -> None:
    if log_id is None:
        return
    path = _memo_path(fleet, me)
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"log": log_id, "seen": dict(seen)}, f)
        os.replace(tmp, path)  # never written through a link left at the path
    except OSError:
        pass


def _model_path(fleet: str, me: str) -> str:
    from .client import _safe, _tmp_file

    return _tmp_file("model", fleet, _safe(me)[:64])


def note_model(fleet: str, me: str, payload: Mapping[str, Any], session: str) -> None:
    """Keep the model a harness names in what it hands its hooks: Claude Code, Codex, Cursor and Pi do. The seat's next claim
    or brief puts it on the card, so the hook itself writes nothing to the log. Cursor's `model` can be an old id with the
    settings in it, and its `model_id` is the plain one. It runs with each hook, so it never raises and mostly only reads."""
    raw = payload.get("model_id") or payload.get("model")
    if not isinstance(raw, str) or not MODEL_RE.fullmatch(raw):
        return
    was = _model_note(fleet, me)
    if (was.get("model"), was.get("session")) != (raw, session):
        _save_note(fleet, me, {"model": raw, "session": session})


def _save_note(fleet: str, me: str, note: Mapping[str, Any]) -> None:
    path = _model_path(fleet, me)
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "w", encoding="utf-8") as f:
            json.dump(note, f)
        os.replace(tmp, path)
    except OSError:
        pass


def _model_note(fleet: str, me: str) -> dict[str, Any]:
    """What a hook last heard: `model`, the `session` it is true for, and `off` once the seat said another with `tz me model=`."""
    try:
        fd = os.open(_model_path(fleet, me), os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, encoding="utf-8") as f:
            raw = json.load(f) if not hasattr(os, "getuid") or os.fstat(fd).st_uid == os.getuid() else None
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) and isinstance(raw.get("model"), str) and MODEL_RE.fullmatch(raw["model"]) else {}


def _session() -> str | None:
    """The harness session this runs in. A terminal tab is not one: no hook is told its id."""
    from ..daemon.paths import session_id

    return session_id({k: v for k, v in os.environ.items() if k != "TERM_SESSION_ID"})


def _kept(fleet: str, me: str, old: Mapping[str, str]) -> dict[str, str]:
    """The card as it was, without a model that a hook named in another session: seat names are used again, and this one may run another model."""
    note, here = _model_note(fleet, me), _session()
    stale = here and note and not note.get("off") and note.get("session") != here and old.get("model") == note["model"]
    return {k: v for k, v in old.items() if not (stale and k == "model")}


def touch(fleet: str, home: str | None, me: str, cwd: str | None = None) -> None:
    """Keep the card's detected fields current. Called from `tz claim` and `tz brief`.

    It never raises and never starts a fleet or its daemon. With nothing changed it reads one small file.
    A changed field costs one log read and one write.
    """
    try:
        from .client import held_ticket

        if (log_id := _log_id(fleet, home)) is None:
            return  # no fleet yet: a read like tz brief must not make one
        if not os.environ.get("TZ_AGENT") and held_ticket(fleet).get("agent") != me:
            return  # not joined as this seat yet: the card would land under the wrong name
        seen, hints = _here(fleet, home, cwd or os.getcwd(), me)
        memo = _memo_load(fleet, me, log_id)
        if memo.get("seen") == seen:
            return
        old, squatted = _stored(fleet, home, me)  # from the log, never the memo: the seat may have set a field from another shell or through MCP
        new = hints | _kept(fleet, me, old) | seen
        if new != old or squatted:
            from ..ui.top import daemon_up

            if not daemon_up(fleet, home):
                return  # a write would start the daemon, and a view like tz brief must not. The next verb that starts it writes the card
            _write(fleet, home, me, new)
        _memo_save(fleet, me, log_id, seen)
    except Exception:  # a card is a courtesy: it must not fail the claim it rides on
        return


def run_me(fleet: str | None, home: str | None, sets: list[str], *, json_out: bool = False, out: TextIO | None = None) -> int:
    """`tz me`: print this seat's card. `tz me key=value ...` sets fields, `key=` drops one."""
    from ..daemon.autostart import auto_join
    from .client import held_ticket
    from .output import fail, next_step
    from .verbs import _held_agent, _rpc

    w = out or sys.stdout
    asked: dict[str, str] = {}
    for word in sets:
        key, sep, value = word.partition("=")
        if not sep or not KEY_RE.fullmatch(key):
            return fail("me", f"{word!r} is not key=value. A key is lower case letters, digits, - and _", 'tz me model=<model id> plan="what you are doing" touches=src/area/', out)
        asked[key] = clean_line(value)[:MAX_VALUE]
    try:
        name = auto_join(fleet, home)  # join first: the seat's name is the one it joined with
        if not os.environ.get("TZ_AGENT") and not held_ticket(name).get("agent"):
            _rpc(name, home, [("find", {"key": PREFIX, "limit": 1})])  # a join code joins on the first call, and only then is the name known
        me = _held_agent(name, home)
        (old, squatted), (seen, hints) = _stored(name, home, me), _here(name, home, os.getcwd(), me)
        new = {k: v for k, v in (hints | _kept(name, me, old) | seen | asked).items() if v}
        if new != old or squatted:  # another seat wrote over the key: put the real card back
            _write(name, home, me, new)
        if "model" in asked and (note := _model_note(name, me)):  # the seat's own word holds until its harness names another model
            _save_note(name, me, note | {"off": True})
            seen.pop("model", None)
        _memo_save(name, me, _log_id(name, home), seen)
    except Exception as err:
        return fail("me", err, "tz doctor", out)
    if json_out:
        print(safe_json({"fleet": name, "seat": me, "card": new}), file=w)
        return 0
    print(f"{PREFIX}{me}" + (f"\n{dump(new)}" if new else "  (empty)"), file=w)
    missing = [k for k in ("model", "plan") if k not in new]
    if missing:
        next_step("tz me " + " ".join({"model": "model=<your model id>", "plan": 'plan="what you are doing"'}[k] for k in missing))
    else:
        next_step(f"tz agents --tree. A subagent you start takes the name <label>.{me}")
    return 0

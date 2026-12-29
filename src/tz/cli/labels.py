"""What a person sees beside a seat's short name: its tool and its topic, like `gigen · claude · one-piece work loop`.

Nobody is renamed: every command, key and record takes the short name. The topic is the first of these a seat has: `thread`
on its card, the title its harness gave the session, `title` or `plan` on its card, the file it holds, its worktree.

Claude Code writes a session's title in its own session file, and a hook copies it to `prompts/titles/` in the fleet's folder.
A title is made from what the person typed, so it follows the rules of the saved messages (prompts.py): it stays on this machine,
never goes in the fleet log, is not kept while `tz prompts` is off, and `tz prompts clear` deletes it.
"""

from __future__ import annotations

import contextlib
import json
import os
from typing import Any, Iterable, Mapping

from ..ui.text import clean_line

TOPIC = 48  # characters of a topic in a list
TAIL = 1_000_000  # bytes read from the end of a session file, under 1 ms. Claude Code writes the title again every few hundred KB
_MARKS = (("custom-title", "customTitle"), ("ai-title", "aiTitle"))  # the name the person gave the session comes first
DOT = " · "


def _folder(fleet: str, home: str | None) -> str:
    from .prompts import _folder as prompts_folder

    return os.path.join(prompts_folder(fleet, home), "titles")


def _file(fleet: str, home: str | None, seat: str) -> str:
    from .client import _safe

    return os.path.join(_folder(fleet, home), _safe(seat)[:100] + ".json")


def _load(path: str) -> dict[str, str]:
    try:
        with open(path, encoding="utf-8") as f:
            row = json.load(f)
    except (OSError, ValueError, RecursionError):
        return {}
    return row if isinstance(row, dict) and all(isinstance(row.get(k), str) for k in ("seat", "session", "title")) else {}


def session_title(path: str, session: str) -> str:
    """The title Claude Code wrote last in this session's file, or "". Only a whole line of its own counts, so a title
    quoted in a message does not."""
    try:
        with open(path, "rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - TAIL))
            data = b"\n" + f.read()
    except (OSError, ValueError):
        return ""
    for kind, key in _MARKS:
        at = data.rfind(b'\n{"type":"' + kind.encode() + b'"')
        if at >= 0:
            with contextlib.suppress(ValueError, RecursionError):
                row = json.loads(data[at + 1 :].split(b"\n", 1)[0])
                if row.get("sessionId") == session and isinstance(row.get(key), str) and (title := clean_line(row[key])):
                    return title[:240]
    return ""


def note_title(fleet: str, home: str | None, seat: str, payload: Mapping[str, Any], session: str) -> None:
    """Keep the session's title for the views on this machine. It runs with each hook, so it never raises and mostly only reads."""
    try:
        from .prompts import enabled

        path = payload.get("transcript_path")
        if not isinstance(path, str) or not enabled(fleet, home):
            return
        title, file = session_title(path, session), _file(fleet, home, seat)
        was = _load(file)
        if not title:
            if was and was["session"] != session:  # seat names are used again: the last session's title is not this one's
                os.unlink(file)
        elif (was.get("title"), was.get("session"), was.get("seat")) != (title, session, seat):
            os.makedirs(os.path.dirname(file), mode=0o700, exist_ok=True)
            tmp = f"{file}.{os.getpid()}.tmp"
            with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
                json.dump({"seat": seat, "session": session, "title": title}, f, ensure_ascii=False)
            os.replace(tmp, file)
    except Exception:
        return


def titles(fleet: str, home: str | None) -> dict[str, str]:
    """The kept titles by seat. None while saving is off, or for a seat that joined with a code: they are not its to read."""
    from .client import held_ticket, is_joined
    from .prompts import enabled

    if not enabled(fleet, home) or is_joined(held_ticket(fleet)):
        return {}
    try:
        names = os.listdir(_folder(fleet, home))
    except OSError:
        return {}
    rows = [_load(os.path.join(_folder(fleet, home), n)) for n in names if n.endswith(".json")]
    return {r["seat"]: r["title"] for r in rows if r}


def clear(fleet: str, home: str | None) -> None:
    folder = _folder(fleet, home)
    with contextlib.suppress(FileNotFoundError):
        for name in os.listdir(folder):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(os.path.join(folder, name))


def topic(card: Mapping[str, str], title: str = "", held: str = "") -> str:
    """Pure. What the seat works on, whole, or "" when nothing says."""
    base = lambda path: clean_line(path).rstrip("/").rsplit("/", 1)[-1]  # noqa: E731
    for text in (card.get("thread"), title, card.get("title"), card.get("plan"), base(held), base(card.get("worktree") or "")):
        if said := clean_line(text or ""):
            return said
    return ""


def label(seat: str, harness: object, about: str) -> str:
    """Pure. `seat · tool · topic`, with the parts nobody knows left out."""
    from ..ui.top import cut

    return DOT.join(x for x in (clean_line(seat), clean_line(harness or ""), cut(about, TOPIC)) if x)


def add_labels(rows: list[dict[str, Any]], work: Iterable[Any], named: Mapping[str, str]) -> None:
    """Gives every row of `tz agents` its `topic` and `label`."""
    from ..ui.top import short

    held: dict[str, tuple[float, str]] = {}
    for w in work:
        if w.live and not w.target.startswith("read:"):
            held[w.seat] = max(held.get(w.seat, (0.0, "")), (w.ts, w.target))  # the file it took last
    for r in rows:
        r["topic"] = topic(r["card"], named.get(r["seat"], ""), held.get(short(r["seat"]), (0.0, ""))[1])
        r["label"] = label(short(r["seat"]), r.get("harness"), r["topic"])


def named(row: Mapping[str, Any]) -> str:
    """Pure. The row's label, or what a row nobody labeled still says."""
    from ..ui.top import short

    return str(row.get("label") or label(short(row["seat"]), row.get("harness"), ""))


def plan_of(row: Mapping[str, Any]) -> str:
    """Pure. The seat's plan, or "" when its label already says all of it."""
    plan = clean_line((row.get("card") or {}).get("plan") or "")
    return "" if plan == row.get("topic") and len(plan) <= TOPIC else plan


def known_as(rows: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """Each seat with its topic, for a line about two of them: `ada (Freehand chat)`."""
    from ..ui.top import cut, short

    return {short(r["seat"]): f"{clean_line(short(r['seat']))} ({cut(r['topic'], TOPIC)})" for r in rows if r.get("topic")}

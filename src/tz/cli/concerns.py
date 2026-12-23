"""Whom a `tz done` concerns: its text names a file another seat holds, or the seat itself.

The one who finishes often writes the thing that matters most to a teammate, "invoice.py still calls it the old way", and
the teammate, busy in that file, never reads the record. So `tz done` works out here who that is and keeps the names in the
record. The teammate's own hooks and tz commands find them in the log and say it once (`hooks.install.direction_news`).
It is text matching, on purpose: nothing is guessed from what the code means, and nobody is refused or woken for it.
"""
from __future__ import annotations

import os
import re
from typing import Any

_LEFT, _RIGHT = r"(?<![\w./-])(?:\./)?", r"(?![\w/-]|\.\w)"  # `api/x.py` in "see api/x.py." but not in "web/api/x.py" or "api/x.pyi"


def _names_path(text: str, path: str, root: str) -> bool:
    """Whether `text` names this held file or folder: in full, or by its last parts when only one file in the repo ends that way."""
    from ..daemon.process import git_text

    if path.startswith("read:") or path.strip("./") == "":
        return False  # interest in a file, or a claim on the whole repo, which every file would meet
    if path.endswith("/") or os.path.isdir(os.path.join(root, path)):
        folder = path.rstrip("/")
        return bool(re.search(_LEFT + re.escape(folder) + "/", text) or ("/" in folder and re.search(_LEFT + re.escape(folder) + _RIGHT, text)))
    if re.search(_LEFT + re.escape(path) + _RIGHT, text):
        return True
    parts = path.split("/")
    for n in range(1, len(parts)):
        tail = "/".join(parts[n:])
        if ("." in tail or "/" in tail) and re.search(_LEFT + re.escape(tail) + _RIGHT, text):
            glob = re.sub(r"([*?\[\]\\])", r"\\\1", tail)  # app/[id].tsx is a name, not a pattern
            same = {f for f in git_text(root, ["ls-files", "-z", "--", f":(top,glob)**/{glob}"]).split("\0") if f}
            return same == {path} or (not same and bool(re.search(r"\.[A-Za-z]\w*$", tail)))  # a new file; not the 2.6.0 of release/2.6.0
    return False


def concerned(fleet: str, home: str | None, agent: str, work: str, text: str) -> dict[str, str]:
    """The other seats a done text names, each with the file of theirs it names, or "" when it names the seat. Only seats
    that hold something: one that finished or left has nothing the text could still change."""
    from ..daemon.leases import LeaseStore
    from ..daemon.process import git_text
    from ..daemon.remote import repo_facts
    from ..daemon.repos import same_clone

    if not text.strip():
        return {}
    store = LeaseStore(fleet, home=home)
    rows = [r for r in store.reap().get("leases", {}).values() if isinstance(r.get("seat"), str) and r["seat"] not in ("", agent)]
    if not rows:
        return {}
    root = git_text(work, ["rev-parse", "--show-toplevel"]).strip() or work
    facts = repo_facts(root, store.link)
    for top in sorted({root, os.path.realpath(root), work}, key=len):  # an editor shows a path from the root of the disk
        text = text.replace(top + "/", "") if top.strip("/") else text
    found: dict[str, str] = {}
    for row in sorted(rows, key=lambda r: str(r["seat"])):
        seat = row["seat"]
        here = row.get("any_root") or (same_clone(facts, row["known"]) if facts and row.get("known") else row.get("repo") == (facts or {}).get("name"))
        if hit := next((p for p in row.get("paths") or () if here and isinstance(p, str) and _names_path(text, p, root)), None):
            found[seat] = found.get(seat) or hit
        elif seat not in found and re.search(r"(?<![\w./:-])@?" + re.escape(seat) + r"(?![\w-]|[./]\w)", text):
            found[seat] = ""
    return found


def names_of(fleet: str, home: str | None, agent: str, work: str, text: str) -> dict[str, dict[str, str]]:
    """`concerned` as the `names` field of a done record: absent when there is nobody, and when it could not be worked out."""
    try:
        found = concerned(fleet, home, agent, work, text)
    except Exception:
        return {}  # a done is never lost for this
    return {"names": found} if found else {}


def said_line(names: dict[str, str]) -> str:
    from .output import _clean

    who = ", ".join(_clean(s, 40) + (f" (holds {_clean(p, 80)})" if p else "") for s, p in list(names.items())[:5])
    return f"names: {who}{f' and {len(names) - 5} more' if len(names) > 5 else ''}. tz shows them this text at their next edit, tz command or stop"


def named_for(body: Any, me: str | None) -> str | None:
    """The file of `me`'s a done record names, "" when it names the seat, None when it does not concern it."""
    names = body.get("names") if isinstance(body, dict) else None
    hit = names.get(me) if isinstance(names, dict) and me else None
    return hit if isinstance(hit, str) else None

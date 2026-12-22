"""`tz history --check`: what the log saw of the files each `tz done` names.

A model may say that it changed a file when its edit was refused, or never made. The log can tell: a claim keeps the
file's hash when it is taken, and its release keeps the hash when it ends. This only reads the log. It cannot see an edit
that no claim covers, such as one from a shell command, so it says `no claim seen` and not that the file is untouched.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Iterable

# A word of a summary counts as a file when it has a folder or one of these endings. Else `2.6.3` and `e.g.` would.
_ENDINGS = ("c cc cfg cpp cs css csv go h hpp html ini ipynb java js json jsx kt lock lua md mjs php pl proto py rb rs scss sh sql "
            "svelte swift tf toml ts tsx txt vue xml yaml yml zig").split()
_WORD = re.compile(r"(?<![\w/.:@-])(?:\.{1,2}/)?(?:[\w@.-]+/)*[\w@-][\w@.-]*\.(?:%s)(?![\w/])" % "|".join(_ENDINGS))
CHANGED, SAME, HELD, UNKNOWN, UNSEEN = "changed", "unchanged", "still held", "no hash", "no claim seen"


def named_files(summary: str) -> list[str]:
    """The files a summary names, in its order."""
    return list(dict.fromkeys(os.path.normpath(word) for word in _WORD.findall(re.sub(r"\w+://\S+", " ", summary))))


def _sha(value: object) -> str | None:
    return value.removeprefix("sha256:") if isinstance(value, str) and value else None


def checks(events: Iterable[dict[str, Any]], seat: str = "") -> list[dict[str, Any]]:
    """One row a done record, oldest first: its seat, time and summary, and what became of each file it held or names.

    A seat's work since its last done record is what the next one answers for. `tz done` writes its record first and
    frees the files after it, so a row is filled in once the seat does anything else or the log ends."""
    grants: dict[str, dict[str, Any]] = {}
    work: dict[str, dict[str, dict[str, Any]]] = {}  # seat -> path -> its grant, since the seat's last done record
    rows: list[dict[str, Any]] = []
    for ev in events:
        body = ev.get("body")
        if not isinstance(body, dict):
            continue
        if ev.get("kind") == "resource.tx":
            op, sha = body.get("op"), _sha((body.get("meta") or {}).get("sha")) if isinstance(body.get("meta"), dict) else None
            if op == "acquire" and isinstance(body.get("scope"), str) and isinstance(body.get("holder"), str):
                grant = grants[str(body.get("id"))] = {"holder": body["holder"], "path": body["scope"], "before": sha, "now": sha, "over": False}
                kept = work.setdefault(grant["holder"], {}).get(grant["path"])
                if kept is not None:  # taken again: the work began at the first claim
                    grant["before"] = kept["before"]
                work[grant["holder"]][grant["path"]] = grant
            elif (grant := grants.get(str(body.get("id")))) is not None:
                if op == "renew":  # an edit renews its claim, and that hash is from just before the edit
                    grant["now"] = sha or grant["now"]
                    work.setdefault(grant["holder"], {}).setdefault(grant["path"], grant)
                elif op == "release":
                    grant["now"], grant["over"] = _sha(body.get("etag")) or grant["now"], True
        elif ev.get("kind") == "claim" and str(body.get("key") or "").startswith("done/") and str(body["key"]).split("/")[1] == ev.get("agent"):
            agent = str(ev["agent"])
            held = work.pop(agent, {})
            if not agent.startswith(seat):
                continue
            try:
                said = json.loads(body["body"]) if isinstance(body.get("body"), str) else body.get("body")
            except ValueError:
                said = {"summary": body["body"]}
            summary = str(said.get("summary") or "") if isinstance(said, dict) else str(said or "")
            rows.append({"seq": ev.get("seq"), "t": ev.get("t"), "seat": agent, "summary": summary, "held": held})
    for row in rows:
        held, files = row.pop("held"), []
        for path, grant in held.items():
            if grant["before"] is None and grant["now"] is None:
                state = UNKNOWN  # a topic, or a file tz could not read
            else:
                state = CHANGED if grant["now"] != grant["before"] else SAME if grant["over"] else HELD
            files.append({"path": path, "state": state, "named": False})
        for name in named_files(row["summary"]):
            match = [f for f in files if f["path"] == name or f["path"].endswith("/" + name) or name.endswith("/" + f["path"])]
            for f in match:
                f["named"] = True
            if not match:
                files.append({"path": name, "state": UNSEEN, "named": True})
        row["files"] = files
        row["ok"] = not any(f["named"] and f["state"] in (SAME, UNSEEN) for f in files)
    return rows


def lines(row: dict[str, Any]) -> list[str]:
    """A row for a person: the summary, then each file worth a look."""
    from .history import _safe

    head = f"{'ok   ' if row['ok'] else 'check'}  {row['seat']}  {_safe(' '.join(row['summary'].split()))[:160]}"
    return [head, *(f"       {f['state']:<13}  {_safe(f['path'])}" for f in row["files"] if f["named"] or f["state"] in (SAME, HELD))]

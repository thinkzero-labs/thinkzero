"""Unmerged branches: a claim ends at `tz done`, but the branch lives until it merges.

    tz done on a branch ─► branch/<seat>/<branch>  {sha, base, ref, repo, paths}  about=paths
    tz claim <file>     ─► other seats' branch/ records about <file> ─► drop the merged ones ─► "unmerged: ..."

The paths are every file the branch changed since it left the default branch, claimed or not.
Whether a sha is merged is asked of git in the claimer's checkout, so a fetch there is what makes it current.
"""
from __future__ import annotations

import json
import time
from typing import Any, TextIO

from ..daemon.leases import repo_id
from ..daemon.process import git_text

_REFS = ("origin/HEAD", "origin/main", "origin/master", "main", "master")
_MAX_PATHS = 64


def default_ref(work: str) -> str | None:
    """The branch work merges into: origin's default branch when known, else main or master."""
    for ref in _REFS:
        name = git_text(work, ["rev-parse", "--abbrev-ref", "--verify", "-q", ref]).strip()
        if name:
            return name
    return None


def footprint(work: str) -> dict[str, Any] | None:
    """The branch's unmerged commits and the files they change, or None on the default branch or with nothing ahead."""
    branch = git_text(work, ["rev-parse", "--abbrev-ref", "HEAD"]).strip()
    ref = default_ref(work)
    if not branch or branch == "HEAD" or not ref or ref.split("/")[-1] == branch:
        return None
    sha = git_text(work, ["rev-parse", "HEAD"]).strip()
    base = git_text(work, ["merge-base", "HEAD", ref]).strip()
    if not sha or not base or sha == base:
        return None
    paths = [p for p in git_text(work, ["diff", "--name-only", base, sha]).splitlines() if p.strip()]
    if not paths:
        return None
    return {"branch": branch, "sha": sha, "base": base, "ref": ref, "repo": repo_id(git_text(work, ["rev-parse", "--show-toplevel"]).strip() or work),
            "paths": paths[:_MAX_PATHS], "more": max(0, len(paths) - _MAX_PATHS)}


def record(fleet: str, home: str | None, agent: str, work: str, rpc: Any) -> dict[str, Any] | None:
    """Write branch/<agent>/<branch> when this checkout is on an unmerged branch. Best effort: a failure here never fails tz done."""
    try:
        foot = footprint(work)
        if foot is None:
            return None
        body = json.dumps(foot, ensure_ascii=False, separators=(",", ":"))
        rpc(fleet, home, [("publish", {"claim": {"kind": "evidence", "priority": "low", "body": body},
                                       "key": f"branch/{agent}/{foot['branch']}", "about": foot["paths"]})])
        return foot
    except Exception:
        return None


def merged(work: str, sha: str, ref: str) -> bool | None:
    """True when `sha` is in `ref` here, False when it is not, None when this checkout does not know the sha."""
    if not git_text(work, ["rev-parse", "--verify", "-q", f"{sha}^{{commit}}"]).strip():
        return None
    return git_text(work, ["merge-base", sha, ref]).strip() == sha


def lines(agent: str, work: str, targets: list[str], rows_about: Any, bodies: Any, now: float | None = None) -> list[str]:
    """One line per other seat's unmerged branch that changed a claimed file. `rows_about(path)` finds records, `bodies(rows)` reads them."""
    ref = default_ref(work)
    if not ref:
        return []
    here = repo_id(git_text(work, ["rev-parse", "--show-toplevel"]).strip() or work)
    hits: dict[str, dict[str, Any]] = {}
    for target in targets:
        try:
            rows = [r for r in rows_about(target) if str(r.get("key") or "").startswith("branch/") and not str(r.get("key")).startswith(f"branch/{agent}/")]
        except Exception:
            continue
        for row in rows:
            hits.setdefault(str(row.get("address")), {"row": row, "paths": []})["paths"].append(target)
    if not hits:
        return []
    try:
        read = bodies([h["row"] for h in hits.values()])
    except Exception:
        return []
    out: list[str] = []
    clock = time.time() if now is None else now
    for item in read:
        hit = hits.get(str(item.get("address")))
        raw = item.get("body")
        try:
            foot = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            continue
        if not hit or not isinstance(foot, dict) or not isinstance(foot.get("sha"), str):
            continue
        if foot.get("repo") and here and foot["repo"] != here:
            continue
        if merged(work, foot["sha"], ref) is not False:  # merged, or a sha this checkout has never seen
            continue
        key = str(item.get("key") or hit["row"].get("key") or "")
        seat = str(hit["row"].get("agent") or (key.split("/")[1] if key.count("/") >= 2 else "another seat"))
        when = item.get("t") or hit["row"].get("t")
        age = ""
        if isinstance(when, (int, float)):
            age = f", {_age(clock - (when / 1000 if when > 1e11 else when))} ago"
        paths = ", ".join(dict.fromkeys(hit["paths"]))
        out.append(f"unmerged: {seat} changed {paths} on branch {foot.get('branch')} ({foot['sha'][:7]}{age}), not in {ref} here. "
                   f"Expect a merge conflict. Ask: tz ask {seat} \"when does {foot.get('branch')} merge?\"")
    return out


def _age(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s // 86400}d" if s >= 86400 else f"{s // 3600}h" if s >= 3600 else f"{s // 60}m" if s >= 60 else f"{s}s"


def print_lines(agent: str, work: str, targets: list[str], rows_about: Any, bodies: Any, w: TextIO) -> int:
    found = lines(agent, work, targets, rows_about, bodies)
    for line in found:
        print(line, file=w)
    return len(found)

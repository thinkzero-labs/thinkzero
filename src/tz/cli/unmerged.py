"""Unmerged branches: a claim ends at `tz done`, but the branch lives until it merges.

    tz done on a branch ─► branch/<seat>/<branch>  {sha, base, ref, repo, paths}  about=paths
    tz claim <file>     ─► other seats' branch/ records about <file> ─► drop the merged ones ─► "unmerged: ..."
    first edit of <file> ─► the radar reply's branches ─► the same line, once per record per session
    tz brief            ─► branch/ records in the log about files this seat holds ─► "unmerged: ..."

The paths are every file the branch changed since it left the default branch, claimed or not.
Whether a sha is merged is asked of git in the claimer's checkout, so a fetch there is what makes it current.
"""
from __future__ import annotations

import json
import subprocess
import time
from datetime import datetime
from typing import Any, TextIO

from ..daemon.leases import repo_id
from ..daemon.process import git_text
from ..daemon.remote import repo_facts
from ..daemon.repos import same_clone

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
    return {"branch": branch, "sha": sha, "base": base, "ref": ref, **_repo_part(_here(work)),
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
    """True when `sha` is in `ref` here or was squash merged, False when it is not, None when this checkout does not know the sha."""
    if not git_text(work, ["rev-parse", "--verify", "-q", f"{sha}^{{commit}}"]).strip():
        return None
    if git_text(work, ["merge-base", sha, ref]).strip() == sha:
        return True
    tree = git_text(work, ["merge-tree", "--write-tree", ref, sha]).splitlines()  # squash merged: merging it again changes nothing
    if tree and tree[0] == git_text(work, ["rev-parse", f"{ref}^{{tree}}"]).strip():
        return True
    return _squashed(work, sha, ref)


def _squashed(work: str, sha: str, ref: str) -> bool:
    """The branch's whole change is one commit on `ref` since they split: squash merged, even after `ref` edited the same
    lines again, which makes merging it again conflict. Patch ids ignore line numbers, so a squash onto a later main still matches."""
    base = git_text(work, ["merge-base", sha, ref]).strip()
    if not base or not (mine := _patch_ids(work, git_text(work, ["diff", base, sha]))):
        return False
    landed = git_text(work, ["log", "-p", "--no-merges", "--format=commit %H", "-n", "300", f"{base}..{ref}"], timeout=5.0)
    return bool(mine & _patch_ids(work, landed))


def _patch_ids(work: str, diff: str) -> set[str]:
    if not diff:
        return set()
    try:
        proc = subprocess.run(["git", "-C", work, "patch-id", "--stable"], input=diff, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5.0)
    except (OSError, subprocess.TimeoutExpired):
        return set()
    return {line.split()[0] for line in proc.stdout.splitlines() if line.strip()}


def _here(work: str) -> dict[str, Any]:
    root = git_text(work, ["rev-parse", "--show-toplevel"]).strip() or work
    return {**(repo_facts(root) or {}), "name": repo_id(root)}  # on a joined machine: the folder `tz join` paired it with


def _repo_part(repo: dict[str, Any]) -> dict[str, Any]:
    """How the record names its repo: the folder here, and what a clone on another machine shares with it."""
    git = {k: repo[k] for k in ("url", "roots") if repo.get(k)}
    return {"repo": repo.get("name"), **({"git": git} if git else {})}


def _elsewhere(foot: dict[str, Any], here: dict[str, Any]) -> bool:
    git = foot.get("git") if isinstance(foot.get("git"), dict) else {}
    return bool(foot.get("repo") and here) and not same_clone(here, {"names": [foot["repo"]], "urls": [git["url"]] if git.get("url") else [], "roots": git.get("roots") or []})


def judge(work: str, seat: str, raw: object, paths: list[str], when: object = None, *,
          ref: str | None = None, here: dict[str, Any] | None = None, now: float | None = None) -> tuple[str | None, bool]:
    """The unmerged: line for one branch/ record, and whether the answer is settled (merged, or another repo).
    An unknown sha is not settled: a fetch here may bring it."""
    try:
        foot = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return None, True
    if not isinstance(foot, dict) or not isinstance(foot.get("sha"), str):
        return None, True
    ref = ref or default_ref(work)
    if not ref:
        return None, False
    here = here if here is not None else _here(work)
    if _elsewhere(foot, here):
        return None, True
    state = merged(work, foot["sha"], ref)
    if state is not False:
        return None, state is True
    from ..ui.text import clean_line

    age = f", {_age((time.time() if now is None else now) - at)} ago" if (at := _epoch(when)) is not None else ""
    shown = ", ".join(clean_line(p) for p in dict.fromkeys(paths))
    who = clean_line(seat)
    branch = clean_line(foot.get("branch"))
    sha = clean_line(foot["sha"][:7])
    ref_s = clean_line(ref)
    return (f"unmerged: {who} changed {shown} on branch {branch} ({sha}{age}), not in {ref_s} here. "
            f"Expect a merge conflict. Ask: tz ask {who} \"when does {branch} merge?\""), True


def _seat(key: str, agent: object) -> str:
    return str(agent or (key.split("/")[1] if key.count("/") >= 2 else "another seat"))


def lines(agent: str, work: str, targets: list[str], rows_about: Any, bodies: Any, now: float | None = None) -> list[str]:
    """One line per other seat's unmerged branch that changed a claimed file. `rows_about(path)` finds records, `bodies(rows)` reads them."""
    ref = default_ref(work)
    if not ref:
        return []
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
    here = _here(work)
    out: list[str] = []
    for item in read:
        if not (hit := hits.get(str(item.get("address")))):
            continue
        key = str(item.get("key") or hit["row"].get("key") or "")
        line, _ = judge(work, _seat(key, hit["row"].get("agent")), item.get("body"), hit["paths"], item.get("t") or hit["row"].get("t"), ref=ref, here=here, now=now)
        if line:
            out.append(line)
    return out


def hook_lines(work: str, path: str, branches: list[dict[str, Any]], me: set[str], seen: set[str], fleet: str) -> tuple[list[str], list[str]]:
    """The edit hook's lines for the branch/ records the radar returned for `path`, and the seen keys to save.
    A record is judged once per session: shown while unmerged, then quiet. One that is merged or from another repo is never judged again."""
    out: list[str] = []
    done: list[str] = []
    ref: str | None = None
    for b in branches:
        key, seat = str(b.get("key") or ""), _seat(str(b.get("key") or ""), b.get("agent"))
        mark = f"{fleet}:b:{b.get('seq')}"
        if mark in seen or seat in me or not key.startswith("branch/"):
            continue
        ref = ref or default_ref(work)
        if not ref:
            break
        line, settled = judge(work, seat, b.get("body"), [path], b.get("t"), ref=ref)
        if line or settled:
            done.append(mark)
        if line:
            out.append(line)
    return out, done


def held_lines(me: str, held: list[tuple[str, str]], events: list[dict[str, Any]], now: float | None = None) -> list[str]:
    """`tz brief`: one line per other seat's unmerged branch that changed a file this seat holds.
    `held` is (worktree root, path) per live claim. Read from the log, no daemon; git asks each claim's own worktree."""
    if not held:
        return []
    from ..core.types import overlap_scope

    latest: dict[str, dict[str, Any]] = {}
    for ev in events:
        body = ev.get("body") if ev.get("kind") == "claim" else None
        if isinstance(body, dict) and isinstance(k := body.get("key"), str) and k.startswith("branch/") and body.get("board") is None:
            latest[k] = ev
    out: list[str] = []
    for key, ev in latest.items():
        seat = _seat(key, ev.get("agent"))
        if seat == me or ev["body"].get("body") is None:
            continue
        about = [a for a in ev["body"].get("about") or () if isinstance(a, str)]
        by_root: dict[str, list[str]] = {}
        for root, p in held:
            if root and any(overlap_scope(p, a) for a in about):
                by_root.setdefault(root, []).append(p)
        for root, paths in by_root.items():
            line, _ = judge(root, seat, ev["body"].get("body"), paths, ev.get("t"), now=now)
            if line:
                out.append(line)
                break
    return out


def _epoch(when: object) -> float | None:
    """Seconds since 1970 from a log time: an ISO string like 2026-12-19T19:49:28.264Z, or a number in s or ms."""
    if isinstance(when, bool):
        return None
    if isinstance(when, (int, float)):
        return when / 1000 if when > 1e11 else float(when)
    if isinstance(when, str):
        try:
            return datetime.fromisoformat(when.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _age(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s // 86400}d" if s >= 86400 else f"{s // 3600}h" if s >= 3600 else f"{s // 60}m" if s >= 60 else f"{s}s"


def print_lines(agent: str, work: str, targets: list[str], rows_about: Any, bodies: Any, w: TextIO) -> int:
    found = lines(agent, work, targets, rows_about, bodies)
    for line in found:
        print(line, file=w)
    return len(found)

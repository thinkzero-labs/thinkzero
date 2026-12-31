"""Worktrees: inbox 0 = worktrees 0, and every checkout on the latest main.

    tz wt            each worktree of this repo: branch, behind and ahead of main, uncommitted files, merged or not
    tz wt sync       fetch, fast-forward a clean main checkout, rebase this worktree's branch when it was never pushed
    tz wt sync --all the same for every worktree of every repo in the folder: the human's sweep
    tz wt retire     remove clean merged worktrees. The branch stays, so nothing is lost

A squash merge leaves the branch tip out of main, so "merged" means: merging the branch into main changes nothing.
A worktree folder moved by hand (into .trash, say) stays registered with git. `retire --moved` unregisters it and keeps its files.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from typing import Any, TextIO

from .unmerged import default_ref


def git(cwd: str, *args: str, timeout: float = 60.0) -> tuple[int, str]:
    """Exit code and stdout+stderr of `git -C cwd args`. 128 when git cannot run."""
    try:
        p = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                           env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_EDITOR": "true"})
    except (OSError, subprocess.TimeoutExpired) as err:
        return 128, str(err)
    return p.returncode, (p.stdout + p.stderr).strip()


def out(cwd: str, *args: str) -> str:
    rc, text = git(cwd, *args)
    return text if rc == 0 else ""


def listed(repo: str) -> list[dict[str, Any]]:
    """`git worktree list --porcelain` as dicts. The first is the main checkout."""
    rows: list[dict[str, Any]] = []
    for block in out(repo, "worktree", "list", "--porcelain").split("\n\n"):
        row: dict[str, Any] = {}
        for line in block.splitlines():
            key, _, val = line.partition(" ")
            row[key] = val or True
        if row.get("worktree"):
            rows.append({"path": row["worktree"], "head": row.get("HEAD", ""), "branch": str(row.get("branch", "")).removeprefix("refs/heads/") or None,
                         "bare": bool(row.get("bare")), "prunable": bool(row.get("prunable"))})
    return rows


def merged(cwd: str, ref: str) -> bool:
    """True when HEAD adds nothing to `ref`: in it already, or squash or rebase merged."""
    if out(cwd, "merge-base", "HEAD", ref) == out(cwd, "rev-parse", "HEAD"):
        return True
    rc, tree = git(cwd, "merge-tree", "--write-tree", ref, "HEAD")
    return rc == 0 and tree.splitlines()[0] == out(cwd, "rev-parse", f"{ref}^{{tree}}")


def inspect(row: dict[str, Any], ref: str, main: bool) -> dict[str, Any]:
    """Facts about one worktree, read from git. No network."""
    path = row["path"]
    r = dict(row, main=main, moved="/.trash/" in path + "/", exists=os.path.isdir(path))
    if not r["exists"] or r["bare"] or r["moved"]:  # nothing to ask git: it is to be unregistered
        return r
    status = out(path, "status", "--porcelain").splitlines()
    r["changed"] = sum(1 for s in status if not s.startswith("??"))
    r["untracked"] = sum(1 for s in status if s.startswith("??"))
    lr = out(path, "rev-list", "--left-right", "--count", f"{ref}...HEAD").split()
    r["behind"], r["ahead"] = (int(lr[0]), int(lr[1])) if len(lr) == 2 else (0, 0)
    up = out(path, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    r["upstream"] = up or None
    r["unpushed"] = int(out(path, "rev-list", "--count", f"{up}..HEAD") or 0) if up else r["ahead"]
    r["fresh"] = r["ahead"] == 0 and _fresh(path, r["branch"])
    r["merged"] = not main and bool(r["branch"]) and not r["fresh"] and (r["ahead"] == 0 or merged(path, ref))
    return r


def _fresh(path: str, branch: str | None) -> bool:
    """A branch with no commit of its own yet: its tip is where it was created. Such a worktree is about to be used, not merged."""
    if not branch:
        return False
    log = out(path, "reflog", "show", "--format=%H", f"refs/heads/{branch}").split()
    return not log or log[-1] == out(path, "rev-parse", "HEAD")


def _held(repo: str, sha: str, ref: str) -> str:
    """A local branch, or `ref`, that holds this commit, or "". Another remote branch does not count: the next fetch --prune can drop it."""
    return out(repo, "for-each-ref", "--count=1", "--format=%(refname:short)", "--contains", sha, "refs/heads", f"refs/remotes/{ref}")


def advise(r: dict[str, Any], ref: str) -> tuple[str, str]:
    """(action, why) for one worktree. Actions: ok, sync, retire, unregister, look."""
    short = ref.split("/")[-1]
    if r["bare"]:
        return "ok", "bare"
    if not r["exists"]:
        return "unregister", "folder is gone: git worktree prune"
    if r["moved"]:
        return "unregister", "moved by hand, still registered"
    if r["main"]:
        if r["branch"] != short:
            return "look", f"main checkout is on {r['branch'] or 'a detached head'}, not {short}. Work in a worktree"
        if r["changed"]:
            return "look", f"main checkout has {r['changed']} uncommitted change{'s' * (r['changed'] != 1)}. Move them to a worktree"
        if r["ahead"]:
            return "look", f"main checkout has {r['ahead']} local commit{'s' * (r['ahead'] != 1)} not on {ref}"
        return ("sync", f"{r['behind']} behind: fast-forward") if r["behind"] else ("ok", "on latest")
    if r["merged"]:
        if r["changed"] or r["untracked"]:
            return "look", f"merged, but {r['changed'] + r['untracked']} files are not committed"
        return "retire", "merged"
    if r["fresh"]:
        return ("sync", f"{r['behind']} behind, no commits yet: fast-forward") if r["behind"] and not r["changed"] else ("ok", "no commits yet")
    if r["behind"]:
        if r["changed"]:
            return "look", f"{r['behind']} behind, {r['changed']} uncommitted: commit, then tz wt sync"
        if r["upstream"] and r["ahead"] and not r["unpushed"]:
            return "look", f"{r['behind']} behind and pushed: rebase it and push again"
        return "sync", f"{r['behind']} behind: rebase"
    return "ok", "on latest"


def scan(repo: str, only: set[str] | None = None) -> tuple[str | None, list[dict[str, Any]]]:
    """Every worktree, or with `only` (real paths) the main checkout and those: git is asked about six things in each, so a hundred take 10 s."""
    rows = listed(repo)
    if not rows:
        return None, []
    ref = default_ref(rows[0]["path"])
    if not ref:
        return None, []
    found = [inspect(row, ref, i == 0) for i, row in enumerate(rows) if only is None or i == 0 or os.path.realpath(row["path"]) in only]
    for r in found:
        r["action"], r["why"] = advise(r, ref)
    return ref, found


def repos(cwd: str, every: bool) -> list[str]:
    """This checkout's main checkout, or with `every` each repo in the folder that holds it."""
    top = out(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if top:
        main = os.path.dirname(top) if os.path.basename(top) == ".git" else top
        if not every:
            return [main]
        root = os.path.dirname(main)
    elif every:
        root = os.path.abspath(cwd)
    else:
        return []
    seen: dict[str, str] = {}  # one row per repo, even when a symlink names it twice
    for name in sorted(os.listdir(root)):
        if os.path.isdir(os.path.join(p := os.path.join(root, name), ".git")):
            seen.setdefault(os.path.realpath(p), p)
    return sorted(seen.values())


def _label(path: str, base: str) -> str:
    rel = os.path.relpath(path, base)
    return path if rel.startswith("../..") else rel


def _rows(repo: str, ref: str, found: list[dict[str, Any]], base: str, w: TextIO, show_ok: bool) -> None:
    w.write(f"{os.path.basename(repo)} ({ref})\n")
    gone = [r for r in found if r["action"] == "unregister"]
    for r in found:
        if (r["action"] == "ok" and not show_ok and not r["main"]) or (r["action"] == "unregister" and len(gone) > 3):
            continue
        mark = {"ok": " ", "sync": "↻", "retire": "✓", "unregister": "×", "look": "!"}[r["action"]]
        w.write(f"  {mark} {(r['branch'] or 'detached'):<22} {_label(r['path'], base):<44} {r['why']}\n")
    if len(gone) > 3:
        w.write(f"  × {len(gone)} worktrees moved by hand (into .trash) or deleted, still registered with git: tz wt retire --moved\n")


def summary(found: list[dict[str, Any]]) -> dict[str, int]:
    open_ = [r for r in found if not r["main"] and r["action"] != "unregister"]
    return {"open": len(open_), "retire": sum(r["action"] == "retire" for r in found), "sync": sum(r["action"] == "sync" for r in found),
            "unregister": sum(r["action"] == "unregister" for r in found), "look": sum(r["action"] == "look" for r in found)}


def run_list(cwd: str, *, every: bool = False, json_out: bool = False, show_ok: bool = True, w: TextIO | None = None) -> int:
    w = w or sys.stdout
    base = os.path.dirname(repos(cwd, False)[0]) if repos(cwd, False) else cwd
    total = {"open": 0, "retire": 0, "sync": 0, "unregister": 0, "look": 0}
    report = []
    for repo in repos(cwd, every):
        ref, found = scan(repo)
        if not ref:
            continue
        report.append({"repo": repo, "ref": ref, "worktrees": found})
        for k, v in summary(found).items():
            total[k] += v
        if not json_out:
            _rows(repo, ref, found, base, w, show_ok)
    if json_out:
        w.write(json.dumps({"repos": report, "total": total}, ensure_ascii=False) + "\n")
        return 0
    if not report:
        w.write("tz wt: not in a git repo. Run it from a checkout, or tz wt --all from the folder that holds them\n")
        return 1
    w.write(_tally(total) + "\n")
    return 0


def _tally(t: dict[str, int]) -> str:
    todo = [f"{t['sync']} to sync: tz wt sync" if t["sync"] else "", f"{t['retire']} merged: tz wt retire --merged" if t["retire"] else "",
            f"{t['unregister']} moved by hand or gone: tz wt retire --moved" if t["unregister"] else "", f"{t['look']} need a look (!)" if t["look"] else ""]
    head = f"{t['open']} worktree{'s' * (t['open'] != 1)} open"
    return head + (". " + ". ".join(x for x in todo if x) if any(todo) else ". Nothing to do")


def _top(cwd: str) -> str:
    return os.path.realpath(out(cwd, "rev-parse", "--show-toplevel") or cwd)


def brief_line(cwd: str) -> str | None:
    """One line for tz brief about the main checkout and the worktree you are in, or None when neither has anything to do.
    Reads git only, no fetch. The others are for `tz wt`: whoever works there gets this line, and asking git about each is slow."""
    try:
        found = repos(cwd, False)
        ref, rows = scan(found[0], {_top(cwd)}) if found else (None, [])
        todo = [(r["action"], r["why"] if r["main"] and r["action"] == "look" else f"{'main checkout' if r['main'] else 'this worktree'} {r['why']}")
                for r in rows if ref and r["action"] in ("sync", "retire", "look")]
        if not todo:
            return None
        run = " and ".join(dict.fromkeys({"sync": "tz wt sync", "retire": f"tz wt retire {_top(cwd)}"}[a] for a, _ in todo if a != "look"))
        return "wt: " + ". ".join(why for _, why in todo) + (f". Run: {run}" if run else "")
    except Exception:
        return None


def run_sync(cwd: str, *, every: bool = False, w: TextIO | None = None) -> int:
    """Fetch, fast-forward a clean main checkout, rebase a clean branch that was never pushed. Stop a rebase that conflicts.
    Without `every`: the main checkout and the worktree you are in. With it: every worktree of every repo in the folder."""
    w = w or sys.stdout
    failed = 0
    mine = _top(cwd)
    for repo in repos(cwd, every):
        rc, text = git(repo, "fetch", "--prune", "origin", timeout=120)
        if rc:
            w.write(f"{os.path.basename(repo)}: fetch failed ({text.splitlines()[-1] if text else rc}). Showing what is known\n")
            failed += 1
        ref, found = scan(repo, None if every else {mine})
        if not ref:
            continue
        for r in found:
            if r["action"] != "sync" or not (every or r["main"] or os.path.realpath(r["path"]) == mine):
                continue
            name = f"{os.path.basename(repo)} {r['branch']}"
            if r["main"]:
                rc, text = git(r["path"], "merge", "--ff-only", ref)
                w.write(f"{name}: " + (f"fast-forwarded {r['behind']} commit{'s' * (r['behind'] != 1)} to {ref}" if rc == 0 else f"could not fast-forward: {text.splitlines()[-1] if text else rc}") + "\n")
            else:
                rc, text = git(r["path"], "rebase", ref)
                if rc:
                    git(r["path"], "rebase", "--abort")
                    w.write(f"{name}: rebase onto {ref} conflicts. Left as it was. Rebase it by hand: git -C {shlex.quote(r['path'])} rebase {shlex.quote(ref)}\n")
                else:
                    w.write(f"{name}: rebased {r['ahead']} commit{'s' * (r['ahead'] != 1)} onto {ref}\n")
            failed += rc != 0
        ref, found = scan(repo, None if every else {mine})
        rest = [r for r in found if r["action"] in ("look", "retire") and (every or r["main"] or os.path.realpath(r["path"]) == mine)]
        for r in rest:
            w.write(f"{os.path.basename(repo)} {r['branch'] or 'detached'}: {r['why']}\n")
    return 1 if failed else 0


def run_retire(cwd: str, paths: list[str], *, merged_only: bool = False, moved: bool = False, unmerged: bool = False, every: bool = False, w: TextIO | None = None) -> int:
    """Remove clean merged worktrees (the branch stays), or unregister ones moved by hand (their files stay)."""
    w = w or sys.stdout
    wanted = {os.path.realpath(p) for p in paths}
    paths_real = set(wanted)
    done, refused = 0, 0
    here = repos(cwd, every)
    named = [r for p in paths if os.path.isdir(p) for r in repos(p, False)]  # a workspace holds repos beside it: a named folder says its own
    known = {os.path.realpath(r) for r in here}
    for repo in [*here, *dict.fromkeys(r for r in named if os.path.realpath(r) not in known)]:
        if repo not in here:
            merged_only = moved = False  # those sweep only the repo you are in
        ref, found = scan(repo, None if merged_only or moved else paths_real)
        if not ref:
            continue
        for r in found:
            real = os.path.realpath(r["path"])
            if r["main"] or not (real in wanted or (merged_only and r["action"] == "retire") or (moved and r["action"] == "unregister")):
                continue
            wanted.discard(real)
            clean = unmerged and real in paths_real and not r.get("changed") and not r.get("untracked")
            held = r["branch"] or (_held(repo, r["head"], ref) if clean and r["action"] != "unregister" else "")
            if r["action"] == "unregister":
                gitfile = os.path.join(r["path"], ".git")
                if r["exists"] and os.path.isfile(gitfile):
                    os.replace(gitfile, gitfile + "-retired")  # git now sees the folder as gone. Every file in it stays
                git(repo, "worktree", "prune")
                w.write(f"unregistered {r['path']} ({r['branch'] or 'detached ' + r['head'][:7]}). Its files stay where they are\n")
                done += 1
            elif r["action"] == "retire" or (clean and held):
                rc, text = git(repo, "worktree", "remove", r["path"])
                if rc:
                    w.write(f"tz wt retire: {r['path']}: {text.splitlines()[-1] if text else rc}\n")
                    refused += 1
                else:
                    state = f"merged into {ref}" if r["merged"] else f"not merged: {r['ahead']} commit{'s' * (r['ahead'] != 1)} only on {r['branch']}" if r["branch"] else f"its commit is on {held}"
                    at = shlex.quote(r["branch"]) if r["branch"] else f"--detach {r['head']}"
                    w.write(f"retired {r['path']} ({r['branch'] or 'detached'} at {r['head'][:7]}, {state}). Bring it back: git -C {shlex.quote(repo)} worktree add {shlex.quote(r['path'])} {at}\n")
                    done += 1
            else:
                why = r["why"] if held or not clean else f"no branch holds {r['head'][:7]}. Keep it first: git -C {shlex.quote(repo)} branch <name> {r['head'][:7]}"
                w.write(f"tz wt retire: kept {r['path']}: {why}\n")
                refused += 1
    for p in sorted(wanted):
        w.write(f"tz wt retire: {p} is not a worktree of this repo. List them: tz wt\n")
        refused += 1
    if not done and not refused:
        w.write("nothing to retire. List: tz wt\n")
    return 1 if refused else 0

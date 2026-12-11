"""Event-driven git post-commit hook publishing keyed `head/<branch>` claims (`standing` ONLY on `main`)."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
from typing import Any, Callable

from ..core.types import RIGHTS, Caller, head_line, valid_name

HOOK_MARKER = "# tz post-commit hook"


def _git(repo_dir: str, *args: str) -> str:
    return subprocess.run(["git", "-C", repo_dir, *args], capture_output=True, text=True, encoding="utf-8", errors="replace", check=True).stdout


def extract_commit_info(repo_dir: str) -> dict[str, Any]:
    """Extract `{branch, sha, parent_sha, files_changed}` from HEAD using `git show --stat --format=...`."""
    abs_repo = os.path.abspath(repo_dir)
    branch = _git(abs_repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
    raw = _git(abs_repo, "show", "-m", "--first-parent", "--stat", "--stat-width=4096", "--stat-name-width=4096", "--format=%H%x1f%P%x1f%s", "HEAD")
    lines = raw.splitlines()
    if not lines:
        raise RuntimeError(f"git show returned empty output in {abs_repo}")
    parts = lines[0].split("\x1f")
    sha = parts[0].strip()
    parents = parts[1].strip().split() if len(parts) > 1 and parts[1].strip() else []
    subject = parts[2].strip() if len(parts) > 2 else ""
    files = [line.split(" | ", 1)[0].strip() for line in lines[1:] if " | " in line and line.split(" | ", 1)[0].strip()]
    return {"branch": branch, "sha": sha, "parent_sha": parents[0] if parents else None, "files_changed": files, "subject": subject}


def _spool(folder: str, payload: dict[str, Any]) -> str:
    sdir = os.path.join(folder, "spool")
    os.makedirs(sdir, mode=0o700, exist_ok=True)
    target = os.path.join(sdir, f"commit-{time.time_ns():020d}-{str(payload.get('sha') or 'head')[:12]}.json")
    tmp = f"{target}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, target)
    return target


def emit_post_commit(
    fleet_name: str,
    repo_dir: str,
    home: str | None = None,
    *,
    publisher: Callable[[dict[str, Any]], Any] | Any = None,
) -> dict[str, Any]:
    """Publish/record `key="head/main"` (`standing`) or `key=f"head/{branch}"` (`low`) from HEAD."""
    from ..daemon.paths import fleet_dir

    if not valid_name(fleet_name):
        raise ValueError(f"invalid fleet name: {fleet_name!r}")
    info = extract_commit_info(repo_dir)
    branch = info["branch"]
    key = "head/main" if branch == "main" else f"head/{branch}"
    priority = "standing" if branch == "main" else "low"
    val = {"branch": branch, "sha": info["sha"], "parent_sha": info["parent_sha"], "files_changed": info["files_changed"]}
    claim_body = {
        "kind": "evidence",
        "priority": priority,
        "key": key,
        "about": info["files_changed"][:50],
        "head": head_line(f"{branch}@{info['sha'][:7]} ({len(info['files_changed'])} files) {info['subject']}"),
        "value": val,
    }
    commit_body = {**val, "key": key, "priority": priority}

    if publisher is not None:
        publisher.publish(claim_body, key=key, about=info["files_changed"][:50]) if hasattr(publisher, "publish") else publisher(claim_body)
        recorded = "publisher"
    else:
        # Always spool. The hook never writes the log: the daemon owns it and ingests the spool through `publish`.
        _spool(fleet_dir(fleet_name, home), {"fleet": fleet_name, "sha": info["sha"], "commit": commit_body, "claim": claim_body})
        recorded = "spool"

    return {"fleet": fleet_name, **val, "key": key, "priority": priority, "recorded": recorded}


def ingest_spool(fleet: Any, folder: str) -> int:
    """Publish each spooled commit through the fleet, oldest first. Bad files move to `spool/bad/`. Returns the count."""
    sdir, done = os.path.join(folder, "spool"), 0
    try:
        names = sorted(n for n in os.listdir(sdir) if n.startswith("commit-") and n.endswith(".json"))
    except OSError:
        return 0
    caller = Caller("git-hook", program=True, rights=frozenset(RIGHTS))
    for name in names:
        if getattr(getattr(fleet, "log", None), "_fd", True) is None:
            break  # fleet closed: leave the rest for the next start
        path = os.path.join(sdir, name)
        try:
            with open(path, "r", encoding="utf-8") as f:
                item = json.load(f)
            commit, claim = item["commit"], item["claim"]
            fleet.record_commit(commit["branch"], commit["sha"], commit.get("files_changed") or (), agent="git-hook")
            fleet.publish(claim, key=claim["key"], about=claim.get("about") or (), _caller=caller)
        except Exception:
            os.makedirs(os.path.join(sdir, "bad"), mode=0o700, exist_ok=True)
            os.replace(path, os.path.join(sdir, "bad", name))
            continue
        os.unlink(path)
        done += 1
    return done


def install_post_commit_hook(repo_dir: str, fleet_name: str, *, home: str | None = None, force: bool = False) -> str:
    """Write a safe 5-line `.git/hooks/post-commit` (or worktree hook) invoking `tz.stand.git_hook`."""
    if not valid_name(fleet_name):
        raise ValueError(f"invalid fleet name: {fleet_name!r}")
    abs_repo = os.path.abspath(repo_dir)
    rel = _git(abs_repo, "rev-parse", "--git-path", "hooks/post-commit").strip()
    hook = rel if os.path.isabs(rel) else os.path.normpath(os.path.join(abs_repo, rel))
    os.makedirs(os.path.dirname(hook), exist_ok=True)
    if os.path.exists(hook) and not force:
        with open(hook, "r", encoding="utf-8", errors="ignore") as f:
            if HOOK_MARKER not in f.read():
                raise FileExistsError(f"{hook} exists and is not managed by tz (pass force=True to replace)")
    home_arg = f" --home {shlex.quote(os.path.abspath(home))}" if home is not None else ""
    script = "\n".join([
        "#!/bin/sh",
        f"{HOOK_MARKER} (fleet: {fleet_name})",
        f"FLEET={shlex.quote(fleet_name)}",
        'REPO=$(git rev-parse --show-toplevel 2>/dev/null || pwd)',
        # the Python that has tz: a bare python3.12 is another install under uv tool or pipx, and the hook died unseen
        f'{shlex.quote(sys.executable)} -P -m tz.stand.git_hook "$FLEET" "$REPO"{home_arg} >/dev/null 2>&1 || true',
    ]) + "\n"
    tmp = f"{hook}.{os.getpid()}.{time.monotonic_ns()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o755)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(script)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o755)
    os.replace(tmp, hook)
    return hook


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tz-git-hook", description="Emit or install tz post-commit hook")
    p.add_argument("fleet")
    p.add_argument("repo", nargs="?", default=".")
    p.add_argument("--home", default=None)
    p.add_argument("--install", action="store_true")
    p.add_argument("--force", action="store_true")
    args = p.parse_args(argv)
    if args.install:
        print(install_post_commit_hook(args.repo, args.fleet, home=args.home, force=args.force))
    else:
        print(json.dumps(emit_post_commit(args.fleet, args.repo, home=args.home), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

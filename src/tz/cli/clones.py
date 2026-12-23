"""`tz join ../app`: this clone shares the fleet of another clone of the same repo on this machine.

Worktrees of a repo share one fleet by themselves. A second clone gets its own, so agents in the two would never see each
other, and nothing would say so. `tz init` looks for the other clone and asks the person. It never joins one unasked.
"""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import shutil
import sys
import time
from typing import Any

LOOK_S = 2.0  # newest fleet first, then stop: a machine that has seen hundreds of repos still sets one up at once
_OWN = ".own"  # beside a clone's fleet mark while it shares another's: the mark it had


def _one_repo(a: str, b: str) -> bool:
    """Whether two git dirs are clones of one repo, by the rule claims go by."""
    from ..daemon.repos import git_facts, same_clone

    x, y = (git_facts(d, d, wait=2.0) for d in (a, b))
    return same_clone(x, {"urls": [y["url"]] if y.get("url") else [], "roots": y.get("roots") or []})


def _own(directory: str) -> tuple[str, str]:
    """(git dir, fleet) of the clone at `directory`. ("", "") outside git, or where a name is set: the person chose that one."""
    from ..daemon.autostart import resolve_repo_fleet, wired_fleet
    from ..daemon.process import git_common_dir

    here = os.path.realpath(directory)
    if os.environ.get("TZ_FLEET") or wired_fleet(here) or not (common := git_common_dir(here)):
        return "", ""
    return common, resolve_repo_fleet(here)[0]


def _checkouts(folder: str) -> list[str]:
    """The checkouts a fleet was set up in or used from."""
    try:
        with open(os.path.join(folder, "workspaces.json"), encoding="utf-8") as fh:
            got = json.loads(fh.read(1_048_576))
        return list(got) if isinstance(got, dict) else []
    except (OSError, ValueError):
        return []


def _followers(fleet: str, common: str, home: str | None) -> list[str]:
    """Other clones that joined the fleet of the clone at git dir `common`."""
    from ..daemon.autostart import marked_fleet
    from ..daemon.paths import fleet_dir
    from ..daemon.process import git_common_dir

    dirs = {git_common_dir(path): path for path in _checkouts(fleet_dir(fleet, home)) if os.path.isdir(path)}
    return [path for theirs, path in dirs.items() if theirs and theirs != common and marked_fleet(theirs) == fleet]


def other(directory: str, home: str | None) -> str | None:
    """The folder of another clone of this repo that has a fleet on this machine, when this one has none yet."""
    from ..daemon.autostart import resolve_repo_fleet
    from ..daemon.paths import default_home, fleet_log_path
    from ..daemon.process import git_common_dir
    from ..daemon.remote import link_of

    common, mine = _own(directory)
    if not common or os.path.isfile(fleet_log_path(mine, home)):
        return None
    base = os.path.abspath(home or default_home())
    logs = []
    for name in os.listdir(base) if os.path.isdir(base) else ():
        try:
            logs.append((os.stat(os.path.join(base, name, "log.jsonl")).st_mtime, name))
        except OSError:
            continue
    same, late = {common: False}, time.monotonic() + LOOK_S  # git dir -> is it a clone of this repo. Its worktrees need no second look
    for _t, name in sorted(logs, reverse=True):
        for path in [] if link_of(os.path.join(base, name)) else _checkouts(os.path.join(base, name)):
            if time.monotonic() > late:
                return None
            try:
                if not (theirs := git_common_dir(path) if os.path.isdir(path) else None):
                    continue
                if theirs not in same:
                    same[theirs] = _one_repo(common, theirs)
                if same[theirs] and resolve_repo_fleet(path)[0] == name:
                    return path
            except (OSError, ValueError):
                continue
    return None


def join(target: str, *, directory: str = ".", home: str | None = None) -> dict[str, Any]:
    """Point this clone at the fleet of the clone at `target`. Its own earlier records stay where they are."""
    from ..daemon.autostart import _FLEET_MARK, git_top, mark_fleet, resolve_repo_fleet
    from ..daemon.paths import fleet_dir, fleet_log_path
    from ..daemon.process import git_common_dir
    from ..daemon.remote import link_of
    from ..hooks.post_checkout import linked

    here, there = (os.path.realpath(os.path.expanduser(p)) for p in (directory, target))
    here, there = git_top(here) or here, git_top(there) or there
    ours, theirs = git_common_dir(here), git_common_dir(there)
    if not theirs:
        raise ValueError(f"{there} is not a git repo")
    if not ours:
        raise ValueError(f"{here} is not a git repo. Run this inside your clone")
    if ours == theirs:
        raise ValueError(f"{there} is this same repo, so agents there and here share a fleet already")
    if not _one_repo(ours, theirs):
        raise ValueError(f"{here} and {there} are not clones of one repo, so there is nothing to share")
    common, mine = _own(here)
    if not common:
        raise ValueError(f"this clone is set to a named fleet. First run: {'unset TZ_FLEET' if os.environ.get('TZ_FLEET') else 'tz init --remove'}")
    fleet = resolve_repo_fleet(there)[0]
    if link := link_of(fleet_dir(fleet, home)):
        raise ValueError(f"{there} shares a fleet on another machine. Join that one here too: tz join {link['host']}:{link['there']}")
    if link_of(fleet_dir(mine, home)):
        raise ValueError("this clone shares a fleet on another machine. First run: tz init --remove")
    if mine != fleet:
        if had := shares(here, home):
            main = os.path.dirname(ours) if linked(here) else here  # taking tz out of one worktree leaves the clone joined
            raise ValueError(f"this clone shares the fleet of {had}. First run{f', in {main}' if main != here else ''}: tz init --remove")
        if left := _followers(mine, ours, home):
            raise ValueError(f"{left[0]} shares this clone's fleet and would be left behind. First run there: tz init --remove, then tz join {shlex.quote(there)}")
        mark = os.path.join(ours, _FLEET_MARK)
        if os.path.exists(mark):
            shutil.copyfile(mark, mark + _OWN)
        mark_fleet(ours, fleet, home, named_init=True)
        if resolve_repo_fleet(here)[0] != fleet:
            raise ValueError(f"tz could not write in {ours}, so nothing changed")
    os.makedirs(fleet_dir(fleet, home), mode=0o700, exist_ok=True)  # so the other clone owns it, also when it was never set up
    mark_fleet(theirs, fleet, home)
    aside = fleet_dir(mine, home) if mine != fleet and os.path.isfile(fleet_log_path(mine, home)) else None
    return {"fleet": fleet, "dir": here, "there": there, "aside": aside, "ready": os.path.isfile(fleet_log_path(fleet, home)), "new": mine != fleet}


def shares(directory: str, home: str | None) -> str | None:
    """The other clone whose fleet this one joined, else None."""
    from ..daemon.autostart import fleet_owner, marked_fleet
    from ..daemon.paths import fleet_dir
    from ..daemon.process import git_common_dir
    from ..daemon.remote import link_of

    common = git_common_dir(os.path.realpath(directory))
    fleet = marked_fleet(common) if common else None
    if not common or not fleet or link_of(fleet_dir(fleet, home)):
        return None
    ino, path = fleet_owner(fleet, home)
    return os.path.dirname(path) if path and ino != str(os.stat(common).st_ino) else None


def leave(directory: str, home: str | None, *, undo: bool = False) -> str | None:
    """Undo `join`, as part of `tz init --remove`: this clone goes back to a fleet of its own. Returns the other clone.
    With `undo`, for a join that just failed, a linked worktree takes the clone back too."""
    from ..daemon.autostart import _FLEET_MARK
    from ..daemon.process import git_common_dir
    from ..hooks.post_checkout import linked

    there = None if linked(directory) and not undo else shares(directory, home)  # one worktree leaves: the clone stays for the rest
    if there and (common := git_common_dir(os.path.realpath(directory))):
        mark = os.path.join(common, _FLEET_MARK)
        os.unlink(mark)
        with contextlib.suppress(OSError):
            os.replace(mark + _OWN, mark)
    return there


def hint(there: str) -> str:
    """What `tz init` prints when it found another clone and nobody was there to ask."""
    return f"ask the person: \"{there} is another clone of this repo. Should agents there and here see each other's claims and mail?\" If yes: tz join {shlex.quote(there)}"


def offer(directory: str, home: str | None) -> str | None:
    """The start of `tz init` in a second clone: ask a person at a terminal if the two should share. Returns the other clone
    when nobody was there to ask. Never raises: a second clone without the question still works."""
    from ..daemon.autostart import person_name

    try:
        if (there := other(directory, home)) is None or person_name() is None or not sys.stdout.isatty():
            return there
        print(f"Another clone of this repo is set up on this machine: {there}")
        try:
            said = input("Should agents there and here see each other's claims and mail? [Y/n] ").strip().lower()
        except EOFError:
            return there
        if said in ("", "y", "yes"):
            join(there, directory=directory, home=home)
            print("ok: the two share one fleet. To undo this: tz init --remove")
        else:
            print(f"ok: this clone gets its own fleet. To share later: tz join {shlex.quote(there)}")
    except (OSError, ValueError) as err:
        print(f"tz init: this clone gets its own fleet: {err}", file=sys.stderr)
    return None

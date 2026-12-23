"""Which repo a claim is about, and how its paths are spelled, the same on every machine of a fleet.

A clone is known by up to three things: the folder of its git dir, its origin URL, and its first commits. None of them
is enough alone. A folder means nothing on another machine, a new repo has no origin, and a shallow clone has no first
commit. So the machine the fleet lives on keeps, for each repo space in its log, everything a clone of it was seen by,
and a clone that matches one of them is in that space.

Reads files only. Git is asked once per clone, and again when its config changes.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import subprocess
import time
import unicodedata
import weakref
from itertools import islice
from typing import Any

FACTS = "tz-repo"  # in a git common dir: its origin URL and first commits, with what they were read from
_ROOTS = 4
_known: weakref.WeakKeyDictionary[Any, tuple[int, dict[str, dict[str, list[str]]]]] = weakref.WeakKeyDictionary()  # resource store -> (grants read, space -> what its clones are known by)


def origin_url(url: str) -> str:
    """`git@host:a/b.git` and `https://host/a/b` as one string. A folder on this machine as "": it names no repo elsewhere."""
    if url.startswith(("/", ".", "~", "file:")) or re.match(r"[A-Za-z]:[\\/]", url):
        return ""
    m = re.fullmatch(r"(?:[a-z+]+://)?(?:[^@/]+@)?([^:/]+)(?::\d+/|[:/])/*(.+?)/*(?:\.git)?/*", url)
    return f"{m[1]}/{m[2]}".lower() if m else url


def _stamp(common: str) -> list[Any]:
    """What the facts were read from. The branch folder counts too: a repo with no first commit yet gets one."""
    st = os.stat(os.path.join(common, "config"))
    try:
        heads = os.stat(os.path.join(common, "refs", "heads")).st_mtime_ns
    except OSError:
        heads = 0
    return [os.stat(common).st_ino, st.st_mtime_ns, st.st_size, os.path.exists(os.path.join(common, "shallow")), heads]


def git_facts(root: str, common: str, *, wait: float = 1.0) -> dict[str, Any]:
    """`{"url", "roots"}` of a clone, each left out when there is none. Kept in its git dir. {} when that cannot be written:
    asking git on every call would cost more than it tells."""
    path = os.path.join(common, FACTS)
    try:
        now = _stamp(common)
        try:
            with open(path, encoding="utf-8") as fh:
                got = json.loads(fh.read(4096))
            old = got["of"] if isinstance(got["of"], list) and len(got["of"]) == 5 else [None] * 5
            # commits are only added, so first commits once read stay right. A walk that ran out of time is tried again only by a caller with more
            if old[:4] == now[:4] and (got["roots"] or old[4] == now[4] or got.get("slow", 0) >= wait):
                return {k: got[k] for k in ("url", "roots") if got[k]}
        except (OSError, ValueError, KeyError, TypeError):
            pass
        if not os.access(common, os.W_OK):
            return {}
        url, _ = _git(root, ["remote", "get-url", "origin"], wait)
        roots, slow = ("", False) if now[3] else _git(root, ["rev-list", "--max-parents=0", "HEAD"], wait)  # a shallow clone's oldest commit is not its first
        got = {"of": now, "url": origin_url(url.strip())[:300], "roots": sorted(roots.split()[-_ROOTS:]), **({"slow": wait} if slow else {})}
        tmp = f"{path}.{os.getpid()}"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(got, fh)
            os.replace(tmp, path)
        except OSError:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
        return {k: got[k] for k in ("url", "roots") if got[k]}
    except OSError:
        return {}


def _git(root: str, args: list[str], wait: float) -> tuple[str, bool]:
    """(what git said, whether it ran out of time)."""
    try:
        proc = subprocess.run(["git", "-C", root, *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=wait)
    except subprocess.TimeoutExpired:
        return "", True
    except OSError:
        return "", False
    return (proc.stdout if proc.returncode == 0 else ""), False


def same_clone(repo: dict[str, Any], seen: dict[str, list[str]]) -> bool:
    """Whether the clone `repo` (`name`, `url`, `roots`) is one of those `seen` (`names`, `urls`, `roots`).

    Same folder, or same origin, or same first commit. Two clones with the same first commit and origins that end in
    different names are apart: many projects start as a copy of one template. The same name on another host is one repo
    seen through an SSH alias, a mirror or a fork."""
    url, urls, names = repo.get("url"), seen.get("urls") or [], seen.get("names") or ()
    top, leaf = os.path.split(repo.get("name") or "")
    if repo.get("name") in names or (leaf == ".git" and top in names) or (url and url in urls):  # a folder claimed before `git init` is the same clone after it
        return True
    return bool(set(repo.get("roots") or ()) & set(seen.get("roots") or ())) and (not url or not urls or any(url.rpartition("/")[2] == u.rpartition("/")[2] for u in urls))


def _one_repo(a: dict[str, list[str]], b: dict[str, list[str]]) -> bool:
    """Whether two spaces hold clones of one repo, by the rule of `same_clone`. A folder is no reason here: it can be used again."""
    return any(same_clone({"url": url, "roots": b["roots"]}, {**a, "names": []}) for url in b["urls"] or [""])


def space_name(repo: str | None) -> str | None:
    """The space a repo gets when its first claim is written. After that the space is only a label: see `space_of`."""
    return hashlib.sha256(repo.encode()).hexdigest()[:16] if repo else None


def _learn(seen: dict[str, dict[str, list[str]]], space: str, repo: dict[str, Any]) -> bool:
    row, new = seen.setdefault(space, {"names": [], "urls": [], "roots": []}), False
    for key, vals in (("names", [repo.get("name")]), ("urls", [repo.get("url")]), ("roots", repo.get("roots") or [])):
        for val in vals:
            if isinstance(val, str) and val and val not in row[key]:
                row[key].append(val)
                new = new or key != "names"
    return new


def _meet(store: Any, seen: dict[str, dict[str, list[str]]], space: str) -> None:
    """`space` just learned something. When that makes it the repo of another space, the two are one from here on.

    Two clones have a space each when neither said more than its folder at first: that is how a tz from before 2.6.3 claims."""
    row = seen[space]
    for other, had in seen.items():
        if had is not row and _one_repo(had, row):
            joined = [s for s, r in seen.items() if r is had or r is row]
            one = {key: list(dict.fromkeys(v for s in joined for v in seen[s][key])) for key in had}
            seen.update(dict.fromkeys(joined, one))
            store.one.update(dict.fromkeys(joined, joined[0]))
            return _meet(store, seen, space)  # what the two know together can match a third


def seen_repos(store: Any) -> dict[str, dict[str, list[str]]]:
    """Per repo space, everything its clones were known by when they claimed. Read from the grants, each grant once."""
    at, seen = _known.get(store) or (0, {})
    for g in islice(store.grants.values(), at, None):
        meta = g.get("meta") or {}
        if g.get("space") and isinstance(meta.get("repo"), str):
            git = meta.get("git") if isinstance(meta.get("git"), dict) else {}
            if _learn(seen, g["space"], {"name": meta["repo"], "url": git.get("url"), "roots": git.get("roots") if isinstance(git.get("roots"), list) else []}):
                _meet(store, seen, g["space"])
    _known[store] = (len(store.grants), seen)
    return seen


def space_of(store: Any, repo: dict[str, Any] | None) -> str | None:
    """The space of a clone: the one a clone of the same repo already has, else a new one named by its folder."""
    if not repo or not isinstance(repo.get("name"), str):
        return None
    seen = seen_repos(store)
    first = space_name(repo["name"])
    if first in seen:
        return first
    if space := next((space for space, row in seen.items() if repo["name"] in row["names"]), None) or next((space for space, row in seen.items() if same_clone(repo, row)), None):
        return space
    for space, row in seen.items() if repo.get("url") or repo.get("roots") else ():  # a space from before 2.6.3 is known by its folder alone. When that is on this machine, ask it
        if not (row["urls"] or row["roots"]):
            for name in row["names"]:
                git = git_facts(name, name) if os.path.isabs(name) and os.path.isdir(name) else {}
                if git and same_clone(repo, {"names": [], "urls": [git["url"]] if git.get("url") else [], "roots": git.get("roots") or []}):
                    return space
    return guest_space(store, repo.get("roots") or [], held=True) or first


def guest_space(store: Any, roots: list[str], *, held: bool = False) -> str | None:
    """The space for a repo only invited machines have claimed in so far, named by its first commit, so two guests with
    clones of one repo meet, and so does this machine's own first claim there. `held`: only when a guest holds a claim in it now.
    A guest never teaches `seen_repos` anything: naming commits it does not have cannot join two repos of this machine."""
    names = [str(space_name(f"commit:{r}")) for r in sorted(r for r in roots if isinstance(r, str))]
    live = {g["space"] for g in store.active(now_ms=int(time.time() * 1000))} if names else set()
    return next((n for n in names if n in live), None if held or not names else names[0])


def news_of(store: Any, space: str | None, repo: dict[str, Any] | None) -> dict[str, Any] | None:
    """What the log does not say yet about the clones in `space`: goes on the grant about to be written. None when nothing is new."""
    git = {k: repo[k] for k in ("url", "roots") if repo.get(k)} if repo else {}
    seen = seen_repos(store)
    if not (git and space and _learn(seen, space, repo)):  # type: ignore[arg-type]
        return None
    _meet(store, seen, space)
    return git


def spell(root: str, rel: str) -> str:
    """A path under `root` as the disk spells it. On a disk that ignores case (macOS, Windows) `readme.md` is `README.md`,
    and a claim has to say the name other machines see. Accents are written one way (NFC), as git does."""
    if not rel.isascii():
        rel = unicodedata.normalize("NFC", rel)
    if "://" in rel or os.path.isabs(rel) or not (os.path.lexists(os.path.join(root, ".GIT")) and os.path.lexists(os.path.join(root, ".git"))):
        return rel
    at, out = root, []
    parts = rel.split("/")
    for n, part in enumerate(parts):
        if part not in ("", ".", ".."):
            try:
                names = os.listdir(at)
            except OSError:
                return "/".join([*out, *parts[n:]])
            if part not in names:
                want = _fold(part)
                part = next((unicodedata.normalize("NFC", name) for name in names if _fold(name) == want), part)
        out.append(part)
        at = os.path.join(at, part)
    return "/".join(out)


def _fold(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()

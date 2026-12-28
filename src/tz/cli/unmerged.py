"""Unmerged branches: a claim ends at `tz done`, but the branch lives until it merges.

    tz done on a branch ─► branch/<seat>/<branch>  {sha, base, ref, repo, paths}  about=paths
    tz claim <file>     ─► other seats' branch/ records about <file> ─► drop the merged ones ─► "unmerged: ..."
    first edit of <file> ─► the radar reply's branches ─► the same line, once per record per session
    tz brief            ─► branch/ records in the log about files this seat holds ─► "unmerged: ..."
    first edit, tz claim, tz done ─► `defs` of every other branch/ record ─► this seat's files that use one ─► "uses: ..."

`defs` are the functions, classes and constants whose signature the branch changed or removed: a hash of the old one and
the text of the new one. Git merges a new signature in one file and an old call in another without a word. The reader is
told only while its own checkout still has the old signature, so a merge, a squash, a rebase and a rewritten trunk all
end the line, and a commit from another machine need not be fetched. A change inside a body is not seen.

The paths are every file the branch changed since it left the default branch, claimed or not.
Whether a sha is merged is asked of git in the claimer's checkout, so a fetch there is what makes it current.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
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
_BRANCHES = 40
_USES_SHOWN = 3
_DEFS_FOR = 7 * 86_400.0  # an older branch is most likely dropped
_BODY_ROOM = 3_800  # a longer body is stored apart, and `tz brief` reads the log without fetching those
_UNSEEN_FOR = 2 * 86_400.0  # a commit this clone never fetched: nothing here can tell when it lands, so its line ends by age
_AGAIN_AFTER = 86_400.0  # a branch record that still stands is written again after this, so work that goes on does not end by age
_OWN_NAME = re.compile(r"\w_\w|[a-z][A-Z]")  # two words or more: hook_claim, readLog, MAX_PATHS
# Only what starts at the left edge: a method or a local called `write` or `all` would match half the repo.
_DEF = re.compile(r"""^(?:export\s+|default\s+|public\s+|private\s+|protected\s+|static\s+|pub(?:\([^)]*\))?\s+|async\s+|abstract\s+|final\s+)*
    (?:(?:def|class|function\*?|func|fn|interface|type|enum|struct|trait)\s+(?:\([^)]*\)\s*)?(\w+)|(?:const|let|var)\s+(\w+)\s*[=:]|([A-Z][A-Z0-9_]{2,})\s*(?::[^=]+)?=[^=])""", re.X)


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
    base = _cut_from(work, branch, base)
    paths = [p for p in git_text(work, ["diff", "--name-only", base, sha]).splitlines() if p.strip()]
    if not paths:
        return None
    foot = {"branch": branch, "sha": sha, "base": base, "ref": ref, **_repo_part(_here(work)),
            "paths": paths[:_MAX_PATHS], "more": max(0, len(paths) - _MAX_PATHS)}
    room, defs = _BODY_ROOM - len(json.dumps(foot, ensure_ascii=False).encode()), {}
    for path, names in changed_defs(work, base, sha, paths[:_MAX_PATHS]).items():
        for name, change in names.items():
            room -= len(json.dumps([path, name, change], ensure_ascii=False).encode())
            if room > 0:
                defs.setdefault(path, {})[name] = change
    return {**foot, **({"defs": defs} if defs else {})}


def _cut_from(work: str, branch: str, base: str) -> str:
    """Where this branch left the one it was made from, or `base`. Git notes that branch's name when it makes a new one.
    It may be a local trunk ahead of main, or a branch this one is stacked on: counting from main would call its work this branch's."""
    made = git_text(work, ["reflog", "show", "--format=%gs", f"refs/heads/{branch}", "--"]).strip().rpartition("\n")[2]
    source = made.removeprefix("branch: Created from ")
    if source == made or source == "HEAD" or source.startswith("-"):
        return base
    fork = git_text(work, ["merge-base", "HEAD", source]).strip()
    return fork if fork and git_text(work, ["merge-base", fork, base]).strip() == base else base


def _family(path: str) -> str:
    """Files that can use each other's names: one language. A name in prose or in another language is only a word."""
    ext = os.path.splitext(path)[1].lower()
    return "js" if ext in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts", ".vue", ".svelte") else "" if ext in ("", ".md", ".mdx", ".txt", ".rst") else ext


def signatures(text: str) -> dict[str, str]:
    """{name: signature} for each top-level definition, spaces collapsed: `def f(` to its closing bracket, or `LIMIT = 3`."""
    out: dict[str, str] = {}
    lines = text.splitlines()
    for at, line in enumerate(lines):
        if not (m := _DEF.match(line)) or len(name := next(g for g in m.groups() if g)) < 3 or name.startswith(("test_", "__")):
            continue
        sig = ""
        for part in lines[at:at + 20]:
            sig = f"{sig} {part.strip()}".strip()
            if sum(map(sig.count, "([{")) <= sum(map(sig.count, ")]}")) + sig.endswith("{"):
                break
        out[name] = f"{out[name]} {sig}" if name in out else sig  # overloads and platform branches count as one
    return out


def _mark(signature: str) -> str:
    return hashlib.sha256(signature.encode("utf-8", "replace")).hexdigest()[:8]


def changed_defs(work: str, base: str, sha: str, paths: list[str]) -> dict[str, dict[str, list[str]]]:
    """{file: {name: [hash of the old signature, new signature or ""]}} for what `paths` defined at `base` and define differently at `sha`."""
    code = [p for p in paths if _family(p) and "\n" not in p]
    texts = _blobs(work, [f"{rev}:{p}" for p in code for rev in (base, sha)])
    out: dict[str, dict[str, list[str]]] = {}
    for path, old, new in zip(code, texts[::2], texts[1::2]):
        after = signatures(new)
        if changed := {n: [_mark(sig), after.get(n, "")[:100]] for n, sig in signatures(old).items() if after.get(n) != sig}:
            out[path] = changed
    return out


def _blobs(work: str, specs: list[str]) -> list[str]:
    """The text of each `rev:path`, in one git call. "" for one that does not exist."""
    if not specs:
        return []
    try:
        data = subprocess.run(["git", "-C", work, "cat-file", "--batch"], input="\n".join(specs).encode() + b"\n", capture_output=True, timeout=5.0).stdout
    except (OSError, subprocess.TimeoutExpired):
        return [""] * len(specs)
    out, at = [], 0
    for _ in specs:
        end = data.find(b"\n", at)
        head = data[at:end].split()
        if end < 0 or len(head) != 3 or head[1] != b"blob":
            out.append("")
            at = end + 1 if end >= 0 else len(data)
            continue
        size = int(head[2])
        out.append(data[end + 1:end + 1 + size].decode("utf-8", "replace") if size <= 1_000_000 else "")
        at = end + 2 + size
    return out


def branch_rows(fleet: str, home: str | None, agent: str, rpc: Any) -> list[dict[str, Any]]:
    """Other seats' recent branch/ records with their bodies, from the daemon: {key, agent, t, body}."""
    found = rpc(fleet, home, [("find", {"kind": "claim", "key": "branch", "limit": _BRANCHES * 2})])[0].get("ok") or []
    rows = [r for r in found if str(r.get("key")).startswith("branch/") and _seat(r["key"], r.get("agent")) != agent][:_BRANCHES]
    if not rows:
        return []
    read = rpc(fleet, home, [("read", {"address": r["address"], "limit": 65_536}) for r in rows])
    return [{**r, **{k: (got.get("ok") or {}).get(k) for k in ("body", "t")}} for r, got in zip(rows, read)]


def changed_uses(work: str, agent: str, files: list[str], records: list[dict[str, Any]], now: float | None = None) -> list[tuple[str, str]]:
    """(what changed, the line that says so) per definition that another seat's branch changed, that one of `files` uses, and that this checkout still has
    as it was. `records` are {key, agent, t, body}. Git is asked twice at most, however many records there are."""
    if not files:
        return []
    from ..ui.text import clean_line

    now, here, top = time.time() if now is None else now, None, ""
    changed: dict[tuple[str, str], tuple[str, str, str]] = {}  # (file, name) -> seat, branch, new signature
    mine: dict[str, dict[str, str]] = {}
    for row in sorted(records, key=lambda r: _epoch(r.get("t")) or 0):  # the first to change it is named, not the branches cut from that one
        try:
            foot = json.loads(row.get("body") or "null")
        except (TypeError, ValueError):
            continue
        seat, at = _seat(str(row.get("key") or ""), row.get("agent")), _epoch(row.get("t"))
        if seat == agent or not isinstance(foot, dict) or not isinstance(foot.get("defs"), dict) or at is None or now - at > _DEFS_FOR:
            continue
        if here is None:
            here, top = _here(work), git_text(work, ["rev-parse", "--show-toplevel"]).strip()
        if not top or _elsewhere(foot, here):
            continue
        for path, names in foot["defs"].items():
            if path not in mine:
                mine[path] = signatures(_text(top, path))
            for name, change in names.items() if isinstance(names, dict) else ():
                if name in mine[path] and isinstance(change, list) and len(change) == 2 and change[0] == _mark(mine[path][name]):
                    changed.setdefault((path, name), (seat, str(foot.get("branch")), str(change[1])))
    out: list[tuple[str, str]] = []
    for (path, name), used in uses(work, list(changed), files).items():
        seat, branch, sig = changed[path, name]
        more = f" (+{len(used) - 1} more files)" if len(used) > 1 else ""
        out.append((f"{path}:{name}:{_mark(sig)}", f"uses: {clean_line(used[0])}{more} uses {clean_line(name)}, which {clean_line(seat)} {f'changed to `{clean_line(sig)}`' if sig else 'removed'} in {clean_line(path)} on branch {clean_line(branch)}. "
                   "Git merges that without a conflict, so run your tests with both branches"))
    return out


def users(work: str, agent: str, files: list[str], records: list[dict[str, Any]], now: float | None = None) -> list[str]:
    """The `uses:` lines for `files`, the first few in full."""
    out = [line for _, line in changed_uses(work, agent, files, records, now)]
    return out if len(out) <= _USES_SHOWN else [*out[:_USES_SHOWN], f"uses: and {len(out) - _USES_SHOWN} more definitions that other branches changed"]


def hook_uses(work: str, path: str, newest: int, me: set[str], seen: list[str], fleet: str, ask: Any) -> tuple[str | None, list[str]]:
    """The edit hook's `uses:` line for `path`, and the seen keys to keep. `ask(seq)` reads the branch/ records after `seq`: it is
    called on the first edit of a file in a session, and after that only when a branch changed a definition since."""
    judged, tail = f"{fleet}:u:", f":{path}"
    old = [k for k in seen if k.startswith(judged) and k.endswith(tail) and k[len(judged):-len(tail)].isdigit()]
    last = max((int(k[len(judged):-len(tail)]) for k in old), default=0)
    if newest <= last or not isinstance(rows := ask(last), list):
        return None, seen
    rows = [r for r in rows if _seat(str(r.get("key") or ""), r.get("agent")) not in me]
    found = [(f"{fleet}:d:{path}:{mark}", line) for mark, line in changed_uses(work, "", [path], rows)]
    fresh = [(k, line) for k, line in found if k not in seen]
    keep = [*(k for k in seen if k not in old), f"{judged}{newest}{tail}", *(k for k, _ in fresh)]
    if not fresh:
        return None, keep
    return fresh[0][1] + (f". {len(fresh) - 1} more: tz claim {shlex.quote(path)}" if len(fresh) > 1 else ""), keep


def _text(top: str, path: str) -> str:
    try:
        full = os.path.join(top, path)
        if os.path.isabs(path) or ".." in path.split("/") or os.path.getsize(full) > 1_000_000:
            return ""
        with open(full, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except (OSError, ValueError):
        return ""


def uses(work: str, defs: list[tuple[str, str]], files: list[str]) -> dict[tuple[str, str], list[str]]:
    """{(defining file, name): [file]} for those of `files` in this working tree that use a definition.
    `key` or `open` is also a common local name, so a plain word counts only in a file that imports it."""
    if not defs or not files:
        return {}
    where = ["--", *(f":(top,literal){f}" for f in files)]
    at: dict[str, list[str]] = {}
    for line in git_text(work, ["grep", "--untracked", "-owIF", "--full-name", "--no-color", *(x for n in sorted({n for _, n in defs}) for x in ("-e", n)), *where], timeout=5.0).splitlines():
        path, _, name = line.rpartition(":")
        if path not in at.setdefault(name, []):
            at[name].append(path)
    top = git_text(work, ["rev-parse", "--show-toplevel"]).strip() if any(n in at and not _OWN_NAME.search(n) for _, n in defs) else ""
    texts: dict[str, str] = {}

    def brought(path: str, stem: str, name: str) -> bool:
        text = texts.setdefault(path, _text(top, path))
        s, n = re.escape(stem), re.escape(name)
        lines = _import_lines(text)
        return any(re.search(rf"\b{s}\b", ln) for ln in lines) and (
            any(re.search(rf"\b{n}\b", ln) for ln in lines) or bool(re.search(rf"\b{s}(?:\.|::){n}\b|\bimport\s*(?:type\s*)?[({{][^)}}]*\b{n}\b", text)))

    out = {(p, n): [f for f in at.get(n, ()) if f != p and _family(f) == _family(p) and (_OWN_NAME.search(n) or brought(f, _stem(p), n))] for p, n in defs}
    return {d: found for d, found in out.items() if found}


def _import_lines(text: str) -> list[str]:
    """Lines that bring in another file: the keyword opens the line, or it is a call or a `from "..."`. Prose that says "import" is left out."""
    return re.findall(r"""^(?:\s*(?:import|from|use|pub use|require|include|require_relative|\#\s*include)\b.*|.*\b(?:require|import|include)\s*\(.*|.*\bfrom\s*['"].*)$""", text, re.M)


def contracts(work: str, agent: str, files: list[str], rows: list[dict[str, Any]]) -> list[str]:
    """One line per contract another seat stored about a file that one of `files` imports. The claim already prints those about the file itself."""
    from ..ui.text import clean_line

    top = git_text(work, ["rev-parse", "--show-toplevel"]).strip()
    brings = {f: "\n".join(_import_lines(text)) for f in files[:20] if top and (text := _text(top, f))}
    out: list[str] = []
    for row in rows:
        about = [a for a in row.get("about") or [] if isinstance(a, str) and a not in files and _stem(a) and os.path.isfile(os.path.join(top, a))]
        if not brings or not about or row.get("agent") == agent:
            continue
        if hit := next(((a, f) for a in about for f, text in brings.items() if _family(a) == _family(f) and re.search(rf"\b{re.escape(_stem(a))}\b", text)), None):
            out.append(clean_line(f"{row.get('key')}, about {hit[0]}, which {hit[1]} imports: {row.get('head') or ''}"))
    return out[:3]


def _stem(path: str) -> str:
    """What an import of `path` calls it: the file's name, or its folder's for __init__.py and index.js."""
    folder, name = os.path.split(os.path.splitext(path)[0])
    return os.path.basename(folder) if name in ("__init__", "index", "mod") and folder else name


def _latest(events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The newest branch/ record of each key, withdrawn ones left out."""
    out: dict[str, dict[str, Any]] = {}
    for ev in events:
        body = ev.get("body") if ev.get("kind") == "claim" else None
        if isinstance(body, dict) and isinstance(k := body.get("key"), str) and k.startswith("branch/") and body.get("board") is None:
            out[k] = ev
    return {k: ev for k, ev in out.items() if ev["body"].get("body") is not None}


def record(fleet: str, home: str | None, agent: str, work: str, rpc: Any) -> dict[str, Any] | None:
    """Write branch/<agent>/<branch> when this checkout is on an unmerged branch. Best effort: a failure here never fails tz done.
    A seat that frees its files one by one gets here each time. The same commit and paths again are not written again: every
    new record makes the other seats judge the branch anew."""
    try:
        foot = footprint(work)
        if foot is None:
            return None
        body = json.dumps(foot, ensure_ascii=False, separators=(",", ":"))
        key = f"branch/{agent}/{foot['branch']}"
        if not _stands(fleet, home, key, body):
            rpc(fleet, home, [("publish", {"claim": {"kind": "evidence", "priority": "low", "body": body}, "key": key, "about": foot["paths"]})])
        return foot
    except Exception:
        return None


def _stands(fleet: str, home: str | None, key: str, body: str, now: float | None = None) -> bool:
    """Whether the live record under `key` already says exactly `body` and is under a day old. False when tz cannot tell: then it is written."""
    from .verbs import _find, _read_bodies

    try:
        rows = [r for r in _find(fleet, home, {"key": key, "limit": 12}) if r.get("key") == key]
        live = [r for r in _read_bodies(fleet, home, rows, full=True) if r.get("body") == body and r.get("active") is True]
        return any((now or time.time()) - (_epoch(r.get("t")) or 0) < _AGAIN_AFTER for r in live)
    except Exception:
        return False


def merged(work: str, sha: str, ref: str) -> bool | None:
    """True when `sha` is in `ref` here or was squash merged, False when it is not, None when this checkout does not know the sha."""
    if not git_text(work, ["rev-parse", "--verify", "-q", f"{sha}^{{commit}}"]).strip():
        return None
    if any(git_text(work, ["merge-base", sha, r]).strip() == sha for r in (ref, "HEAD")):  # HEAD: a trunk that is not the default branch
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
    if not isinstance(foot, dict) or not re.fullmatch(r"[0-9a-f]{7,64}", str(foot.get("sha"))):  # another seat wrote it, and it becomes a git argument
        return None, True
    ref = ref or default_ref(work)
    if not ref:
        return None, False
    here = here if here is not None else _here(work)
    if _elsewhere(foot, here):
        return None, True
    state = merged(work, foot["sha"], ref)
    old = (time.time() if now is None else now) - at if (at := _epoch(when)) is not None else None
    if state or (state is None and (old is None or old > _UNSEEN_FOR)):
        return None, state is True
    if state is False and (base := git_text(work, ["merge-base", "HEAD", foot["sha"]]).strip()):  # the record counts from main: drop what this checkout's trunk has too
        since = set(git_text(work, ["diff", "--name-only", base, foot["sha"]]).splitlines())
        paths = [p for p in paths if p in since or any(f.startswith(p.rstrip("/") + "/") for f in since) or p == "."]
        paths = [p for p in paths if git_text(work, ["diff", "--name-only", "HEAD", foot["sha"], "--", f":(top,literal){p}"]).strip()]  # the same text here: it landed under another commit
        if not paths:
            return None, True
    from ..ui.text import clean_line

    age = f", {_age(old)} ago" if old is not None else ""
    shown = ", ".join(clean_line(p) for p in dict.fromkeys(paths))
    who = clean_line(seat)
    branch = clean_line(foot.get("branch"))
    sha = clean_line(foot["sha"][:7])
    ref_s = clean_line(ref)
    if state is None:  # another machine or clone: say it, and judge it again once it is fetched
        return f"unmerged: {who} changed {shown} on branch {branch} ({sha}{age}). Its commit is not in this clone, so git cannot compare yet. Ask: tz ask {who} \"how can I get {branch} here?\"", False
    clash = conflicts(work, foot["sha"])
    here_too = [c for c in clash or [] if any(c == p or p == "." or c.startswith(p.rstrip("/") + "/") for p in paths)]
    verdict = ("Expect a merge conflict." if clash is None else "Git merges it with your branch cleanly." if not clash else
               f"It conflicts with your branch in {_some(here_too)}." if here_too else
               f"Git merges {'that' if len(paths) == 1 else 'those'} cleanly, but not {_some(clash)}.")
    return (f"unmerged: {who} changed {shown} on branch {branch} ({sha}{age}), not in {ref_s} here. "
            f"{verdict} Ask: tz ask {who} \"when does {branch} merge?\""), True


def _some(paths: list[str]) -> str:
    from ..ui.text import clean_line

    return ", ".join(clean_line(p) for p in paths[:2]) + (f" and {len(paths) - 2} more files" if len(paths) > 3 else f" and {clean_line(paths[2])}" if len(paths) == 3 else "")


def conflicts(work: str, sha: str) -> list[str] | None:
    """The files git cannot merge between this checkout's HEAD and `sha`. Nothing is checked out. None when git cannot say."""
    try:
        proc = subprocess.run(["git", "-C", work, "merge-tree", "--write-tree", "--name-only", "--no-messages", "HEAD", sha],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5.0)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return None if proc.returncode not in (0, 1) else [p for p in proc.stdout.splitlines()[1:] if p] if proc.returncode else []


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

    out: list[str] = []
    for key, ev in _latest(events).items():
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


def held_users(me: str, held: list[tuple[str, str]], events: list[dict[str, Any]]) -> list[str]:
    """`tz brief`: the `uses:` lines for the files this seat holds, each asked of its own worktree."""
    rows = [{"key": k, "agent": ev.get("agent"), "t": ev.get("t"), "body": ev["body"].get("body")} for k, ev in _latest(events).items()]
    roots = {root for root, _ in held if root} if rows else ()
    return [line for root in sorted(roots) for line in users(root, me, [p for r, p in held if r == root], rows)]


def print_users(fleet: str, home: str | None, agent: str, work: str, files: list[str], rpc: Any, w: TextIO) -> None:
    """Best effort: a failure here never fails the claim or the done that asked."""
    try:
        for line in users(work, agent, files, branch_rows(fleet, home, agent, rpc)):
            print(line, file=w)
    except Exception:
        pass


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

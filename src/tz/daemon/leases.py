"""Path leases as resource grants in the one log. There is no `leases.json`.

    tz claim ──┐
    edit hook ─┼─► daemon socket ─► apply() ─► Fleet ─► log.jsonl  (resource.tx)
    worker MCP ┘    (no daemon: this process takes the log for one call)

One grant per path. `meta` holds what only this machine knows: checkout root, repo, pid, file hash, label.
A seat on a joined machine (see `remote`) writes its folders as `host:/path` and no pid, which means nothing elsewhere.
A grant's `space` is its repo. Which clones share one is worked out here, where the log is written (see `repos`).
Reads fold the log and need no daemon.
"""
from __future__ import annotations

import hashlib
import json
import os
import socket
import time
from typing import Any

from ..core.log import read_log
from ..core.resources import ResourceStore, _hits, _iso_to_ms
from ..core.types import PROGRAM_CALLER, Busy, Caller, Refused
from .paths import fleet_dir, fleet_log_path
from ..core.types import valid_name
from .autostart import _file_sha, _paths_hit, _pid_alive, given_names, is_auto_name, worktree_root
from .auth import TicketError, sock_path, verify_ticket
from .remote import WAIT, link_of, linked_repo, repo_facts, skew_of
from .repos import news_of, seen_repos, space_of

_LEASE_PATHS = 64
_STALE_KEEP_S = 86_400.0  # a lapsed grant nobody closed stops showing after a day
_LAPSED_KEEP_MS = 600_000  # a claim lapsed this long is not coming back: the sweep releases it
_IDLE_CLOSE_MS = 3_600_000  # a seat tz named for a session, quiet this long with no live claim, is closed
_SWEEP_EVERY_MS = 60_000
_swept: dict[str, int] = {}  # fleet folder -> when this process last swept it
_KINDS = ("resource.policy", "resource.tx")
MODES = ("advisory", "exclusive", "quota")


class LeaseFileError(OSError):
    """The lease log could not be read or written. Overlap is unknown, so callers must not treat it as clear."""


class LogBusyError(LeaseFileError):
    """No daemon listens and another process holds the log, so this call recorded nothing."""


class OldDaemonError(LeaseFileError):
    """A 2.0 daemon holds the log. It cannot record a grant, and this process may not write past it."""

    overlaps: list[dict[str, Any]] = []


def legacy_rows(folder: str, now: float | None = None) -> dict[str, dict[str, Any]]:
    """Live leases a 2.0 daemon left in `leases.json`. Read only, for the hours after an upgrade: nothing writes that file now."""
    try:
        with open(os.path.join(folder, "leases.json"), "rb") as handle:
            leases = json.loads(handle.read(1_048_577)).get("leases")
    except (OSError, ValueError, AttributeError):
        return {}
    clock = time.time() if now is None else now
    out: dict[str, dict[str, Any]] = {}
    for lid, rec in leases.items() if isinstance(leases, dict) else ():
        if not isinstance(rec, dict) or rec.get("status") == "stale" or not isinstance(rec.get("seat"), str) or not isinstance(rec.get("paths"), list):
            continue
        ttl, updated, pid = rec.get("ttl"), rec.get("updated_t"), rec.get("pid")
        if not all(type(n) in (int, float) for n in (ttl, updated)) or clock - updated > ttl or (pid is not None and not _pid_alive(pid)):
            continue
        out[f"old-{lid}"] = {**rec, "paths": [p for p in rec["paths"] if isinstance(p, str)], "status": "live"}
    return out


def legacy_drop(folder: str, seat: str, paths: list[str] | None, root: str | None) -> list[str]:
    """Close this seat's pre-upgrade leases in `leases.json`, so `tz done` frees them now and not at the old TTL."""
    path = os.path.join(folder, "leases.json")
    try:
        with open(path, "rb") as handle:
            data = json.loads(handle.read(1_048_577))
        leases = data["leases"]
        assert isinstance(leases, dict)
    except (OSError, ValueError, KeyError, TypeError, AssertionError):
        return []
    want = None if paths is None else {_norm(p) for p in paths}
    keep: dict[str, Any] = {}
    gone: list[str] = []
    for lid, rec in leases.items():
        rec_root = rec.get("root") if isinstance(rec, dict) else None
        if not isinstance(rec, dict) or rec.get("seat") != seat or not isinstance(rec.get("paths"), list) or (root and isinstance(rec_root, str) and os.path.realpath(rec_root) != os.path.realpath(root)):
            keep[lid] = rec
            continue
        left = [] if want is None else [p for p in rec["paths"] if not isinstance(p, str) or _norm(p) not in want]
        if len(left) == len(rec["paths"]):
            keep[lid] = rec
            continue
        gone.append(f"old-{lid}")
        if left:
            keep[lid] = {**rec, "paths": left}
    if gone:
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as handle:
            json.dump({**data, "leases": keep}, handle)
        os.replace(tmp, path)
    return gone


def repo_id(root: str | None) -> str | None:
    """The shared `.git` folder of a checkout, so two worktrees of one repo compare equal. Stat and read only."""
    if not root:
        return None
    dot = os.path.join(root, ".git")
    try:
        if os.path.isdir(dot):
            return linked_repo(os.path.realpath(dot))
        with open(dot, encoding="utf-8") as handle:
            gitdir = handle.read(4096).strip().removeprefix("gitdir:").strip()
        gitdir = gitdir if os.path.isabs(gitdir) else os.path.join(root, gitdir)
        with open(os.path.join(gitdir, "commondir"), encoding="utf-8") as handle:
            return linked_repo(os.path.realpath(os.path.join(gitdir, handle.read(4096).strip())))
    except (OSError, UnicodeDecodeError):
        return os.path.realpath(root)


def _norm(scope: str) -> str:
    return scope if "://" in scope else os.path.normpath(scope)


def _alive(grant: dict[str, Any], now_ms: int) -> bool:
    pid = (grant.get("meta") or {}).get("pid")
    return grant["released_seq"] is None and grant["expires_ms"] > now_ms and (pid is None or _pid_alive(pid))


def _first(grant: dict[str, Any]) -> int:
    """The log line this seat's hold began on. A claim that replaced an earlier one keeps its place."""
    first = (grant.get("meta") or {}).get("first")
    return first if type(first) is int else grant["fence"]


def _inside(scope: str, folder: str) -> bool:
    """Whether `scope` is something under `folder`. Holding one file of a folder gives no place in line for the rest."""
    scope, folder = (p.removesuffix("/*").rstrip("/") for p in (scope, folder))  # `src/*` is `src`
    return scope != folder and "://" not in scope and (folder == "." or scope.startswith(folder + "/"))


def _since(held: list[dict[str, Any]], seat: str, path: str) -> int | None:
    """The log line since which `seat` has held all of `path`, None when it does not."""
    return min((_first(g) for g in held if g["holder"] == seat and not _inside(g["scope"], path)), default=None)


def lease_rows(grants: Any, now: float | None = None, known: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """Open grants as lease records, one per grant. `live` holds the path now; `stale` lapsed and was never closed. `known` is `seen_repos`."""
    clock = time.time() if now is None else now
    out: dict[str, dict[str, Any]] = {}
    for g in sorted(grants, key=lambda row: row["fence"]):
        if g["released_seq"] is not None or clock - g["expires_ms"] / 1000 > _STALE_KEEP_S:
            continue
        meta, scope, ttl = g.get("meta") or {}, g["scope"], g["ttl_ms"] / 1000
        rec: dict[str, Any] = {
            "seat": g["holder"],
            "pid": meta.get("pid"),
            "paths": [scope],
            "intent": g.get("note") or "",
            "updated_t": g["expires_ms"] / 1000 - ttl,
            "ttl": ttl,
            "file_hashes": {scope: meta["sha"]} if isinstance(meta.get("sha"), str) else {},
            "status": "live" if _alive(g, int(clock * 1000)) else "stale",
            "mode": g["mode"],
            "first": _first(g),
            "since_t": g["acquired_ms"] / 1000,
        }
        if isinstance(meta.get("root"), str):
            rec["root"], rec["cwd"] = meta["root"], meta.get("cwd") or meta["root"]
            if isinstance(meta.get("repo"), str):
                rec["repo"] = meta["repo"]
                if known and (seen := known.get(g.get("space"))) and (seen["urls"] or seen["roots"]):
                    rec["known"] = seen  # every clone of it the log has seen: `repos.same_clone` tells whether this checkout is one
        else:
            rec["any_root"] = True  # a daemon-side scope names no checkout, so it meets every repo
        if isinstance(meta.get("member"), str):
            rec["machine"] = meta["member"]  # an invited machine's claim: across machines it is a note, never a stop
        if isinstance(meta.get("hook"), str):
            rec["hook"] = meta["hook"]
        if isinstance(meta.get("label"), str):
            rec["labels"] = {scope: meta["label"]}
        if g["mode"] == "exclusive":
            rec["exclusive"] = [scope]
        out[g["id"]] = rec
    return out


def _as_here(root: Any, link: dict[str, Any]) -> Any:
    """A checkout root from the log as this joined machine reads it: its own ones plain, the others with their host."""
    if not isinstance(root, str):
        return root
    return root.removeprefix(link["here"] + ":") if root.startswith(link["here"] + ":") else f"{link['there']}:{root}" if os.path.isabs(root) else root


def _row_here(row: dict[str, Any], link: dict[str, Any], ahead: float) -> dict[str, Any]:
    """A lease record or an overlap as this joined machine reads it: whose folder it is, and times on this machine's clock."""
    out = {**row, **{k: _as_here(row[k], link) for k in ("root", "cwd", "within") if k in row},
           **{k: [_as_here(p, link) for p in row[k]] for k in ("paths", "exclusive") if isinstance(row.get(k), list)},
           **{k: {_as_here(p, link): v for p, v in row[k].items()} for k in ("labels", "file_hashes") if isinstance(row.get(k), dict)}}
    return {**out, **{k: row[k] - ahead for k in ("updated_t", "since_t", "until_t") if ahead and type(row.get(k)) in (int, float)}}


def _no_pids(grants: Any) -> list[dict[str, Any]]:
    """Grants without their pid: on a joined machine it is another machine's, so only the TTL says a holder is gone."""
    return [{**g, "meta": {k: v for k, v in (g.get("meta") or {}).items() if k != "pid"}} for g in grants]


def rows_from_events(fleet: str, events: Any, now: float | None = None, home: str | None = None) -> dict[str, dict[str, Any]]:
    """Lease records folded from log events already in hand."""
    store = ResourceStore(fleet)
    for ev in events:
        if ev.get("kind") in _KINDS:
            store.fold(ev)
    link = link_of(folder := fleet_dir(fleet, home))
    if link is None:
        return lease_rows(store.grants.values(), now, seen_repos(store))
    ahead = skew_of(folder)  # a claim lapses by the clock of the machine that writes the log
    return {lid: _row_here(r, link, ahead) for lid, r in lease_rows(_no_pids(store.grants.values()), (time.time() if now is None else now) + ahead, seen_repos(store)).items()}


def _caller(fl: Any, seat: str) -> Caller:
    role = fl.state.seats.agents.get(seat, {}).get("role")
    return Caller(seat, role=role, rights=fl.state.rights(seat, role))


def _machines_apart(fl: Any, other: dict[str, Any], seat: str) -> bool:
    """Whether another seat's claim was made on another machine than this seat's: one is an invited machine's and the
    other is not, or two invited machines. Each edits its own copy, so across machines a claim is a note, never a stop."""
    ms = getattr(fl.state, "members", {})
    return ms.get(other["holder"]) != ms.get(seat)


def _case_twins(fl: Any, live: list[dict[str, Any]], path: str, seat: str, met: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Another machine's claims on this path spelled with other case or another Unicode form (Notes.md, notes.md):
    macOS and Windows keep one file under both, Linux two. Across machines a claim is only a note, so it says so."""
    if not getattr(fl.state, "members", None):  # no invited machine: nothing to fold
        return []
    from .member_ops import _folded

    want, seen = _folded(path), {g["id"] for g in met}
    return [g for g in live if g["id"] not in seen and g["holder"] != seat and g["board"] is None and g["scope"] != path
            and _folded(g["scope"]) == want and _machines_apart(fl, g, seat)]


def _apart(other: dict[str, Any], root: str | None, exists: bool) -> bool:
    """Whether another seat's shared claim is on its own copy of a file this seat has too, in another worktree or on another
    machine. Nothing it writes reaches this copy, and git merges the two, so it is worth a note and never a refusal. A name
    that is no file here (`topic/x`, a file both plan to create) and an exclusive claim still meet in every worktree."""
    theirs = other["meta"].get("root")
    return bool(exists and root and theirs and theirs != root and other["mode"] == "advisory" and "://" not in other["scope"])


def _log_overlap(fl: Any, who: Caller, root: str | None, rows: list[dict[str, Any]], fresh: set[str]) -> bool:
    """Put a new meeting of claims on the log, about each file, so any agent can look it up: `tz find claim.overlap --about FILE`.
    Written once, when a seat first takes the path, whether an agent or an edit hook claimed it and whether or not it was told.
    False when the log refused it: the grants are made by now, so a lost record must not fail the claim."""
    met = [{"seat": r["seat"], "paths": hit, **({"within": r["within"]} if r.get("within") else {}), **({"where": r["root"]} if r.get("root") else {}), **({"apart": True} if r["apart"] else {})}
           for r in rows if (hit := [p for p in r["paths"] if p in fresh])]
    if not met:
        return True
    about = {p for r in met for p in r["paths"]}
    try:
        fl.publish({"kind": "evidence", "priority": "low", "body": {"observation": "claim.overlap", "warnings": met, **({"where": root} if root else {})}},
                   about=sorted(about | {p[5:] for p in about if p.startswith("read:") and p[5:]})[:64], _caller=who)  # 64: the most one record may name
    except Exception:
        return False
    return True


def _acquire(fl: Any, who: Caller, req: dict[str, Any], now: int) -> dict[str, Any]:
    rs, seat = fl.state.resources, who.agent
    paths, labels, hashes = req["paths"], req.get("labels") or {}, req.get("hashes") or {}
    here = set(req.get("here") or ())  # the paths that exist in this checkout. An older client sends none and is told as before
    root, repo, intent, soft = req.get("root"), _repo_of(req), str(req.get("intent") or "")[:200], bool(req.get("soft"))
    mode, deps, ttl_ms = req.get("mode"), req.get("depends_on") or {}, int(float(req["ttl"]) * 1000) if req.get("ttl") else None  # None: the scope's policy sets it
    sub = req.get("sub") if isinstance(req.get("sub"), str) and req.get("sub") else None  # TZ_HOLDER: one editor under this seat
    mine = {g["scope"]: g for g in rs.active(now_ms=now) if g["holder"] == seat and g.get("sub") == sub and (g["meta"].get("root") == root)}
    space = space_of(rs, repo or ({"name": root} if root else None))
    news = news_of(rs, space, repo)  # what this clone tells about its repo that the log does not have yet
    for path in paths if req.get("solo") else ():  # checked under the log's lock, so of two seats that both found a file free, one gets it
        held = rs.active(path, now_ms=now, space=space)
        since = _since(held, seat, path)
        ahead = min((g for g in held if g["holder"] != seat and (since is None or _first(g) < since) and not _apart(g, root, path in here) and not _machines_apart(fl, g, seat)), key=_first, default=None)
        if ahead is not None:
            shown = {**_span(ahead), "intent": ahead.get("note") or ""} if ahead["board"] is None else {}  # a board's note stays on the board
            return {"ok": False, "holder": ahead["holder"], "paths": [labels.get(path, path)], "outcome": "busy", "reason": "exclusive conflict" if ahead["mode"] == "exclusive" else "claimed first", **({"quota": True} if any(g["mode"] == "quota" and g["holder"] != seat for g in held) else {}), **shown}
    made: list[str] = []
    fresh: set[str] = set()  # labels met on a path this seat did not hold a moment ago
    grants: list[dict[str, Any]] = []
    stale_inputs: list[dict[str, Any]] = []
    by_holder: dict[tuple[Any, ...], dict[str, Any]] = {}
    drift: list[dict[str, Any]] = []
    lapsed: list[Any] = []
    for path in paths:
        old = mine.get(path)
        others = [g for g in rs.active(path, now_ms=now, space=space) if (g["holder"], g.get("sub")) != (seat, sub)]
        others += _case_twins(fl, rs.active(now_ms=now, space=space), path, seat, others)
        if old is not None and mode in (None, old["mode"]) and not deps and (soft or not intent or intent == old["note"]):
            keep = max(ttl_ms or 0, old["ttl_ms"])  # a hook's 120 s must not cut a longer claim short
            moved = {"sha": hashes[path]} if hashes.get(path) and hashes[path] != old["meta"].get("sha") else None  # the holder's own edit is the new baseline
            if news:
                moved, news = {**(moved or {}), "git": news}, None
            held_by = old["meta"].get("pid")  # alive: a holder whose process died was let go before this
            if old["meta"].get("hook") and (not soft or (req.get("hook") and held_by is not None and req.get("pid") != held_by)):
                moved = {**(moved or {}), "pid": None, **({} if soft else {"hook": None})}  # the agent claims it itself now, or a second live window of this seat edits it: no one window's end may free it
            if not soft or moved or now - (old["expires_ms"] - old["ttl_ms"]) >= old["ttl_ms"] / 4:
                old = fl.renew_resource(old["id"], ttl_ms=keep, now_ms=now, meta=moved, _caller=who)
            grants.append(old)
        else:
            meta = {"root": root, "repo": repo["name"] if repo else None, "git": news, "cwd": req.get("cwd") if req.get("cwd") != root else None, "pid": req.get("pid"), "sha": hashes.get(path), "label": labels.get(path), "harness": req.get("harness") if isinstance(req.get("harness"), str) else None,
                    "first": None if old is None else _first(old),  # a new intent does not lose the seat its place
                    **({"hook": req["hook"][:64]} if isinstance(req.get("hook"), str) else {})}
            news = None
            rid = req.get("request_id")
            keep_mode = mode or (old["mode"] if old is not None else None)  # a new intent on a held path keeps its mode unless one is named
            try:
                res = fl.acquire_resource(path, mode=keep_mode, capacity=req.get("capacity") or (old["capacity"] if old is not None and keep_mode == old["mode"] else None), space=space, request_id=(rid if len(paths) == 1 else f"{rid}-{hashlib.sha256(path.encode()).hexdigest()[:8]}") if rid else None, ttl_ms=ttl_ms if ttl_ms is not None or old is None else old["ttl_ms"], depends_on=deps or None, note=intent, meta={k: v for k, v in meta.items() if v is not None}, now_ms=now, sub=sub, _caller=who)
            except Exception:  # a refused path must not leave the earlier ones held
                for gid in made:
                    fl.release_resource(gid, note="rolled back", _caller=who)
                raise
            if res["status"] == "busy":
                for gid in made:  # all or nothing
                    fl.release_resource(gid, note="rolled back", _caller=who)
                first = (res.get("holders") or [{}])[0]
                when = {**_span(first), "intent": first.get("note") or ""} if first else {}
                return {"ok": False, "holder": first.get("holder") or "others", "paths": [labels.get(path, path)], "outcome": "busy", "reason": res.get("reason") or "busy",
                        **({"quota": True} if keep_mode == "exclusive" and any(h.get("mode") == "quota" for h in res.get("holders") or ()) else {}), **when}  # `quota`: a wait for a place is not enough, this claim needs them all gone
            if not res.get("idempotent"):  # a retry with the same request id got its own live grant back: nothing new to roll back or replace
                made.append(res["grant"]["id"])
            grants.append(res["grant"])
            stale_inputs.extend(res.get("stale_inputs") or [])
            if old is not None and old["id"] != res["grant"]["id"]:
                fl.release_resource(old["id"], _caller=who)  # the new grant replaces it
        since = _since(rs.active(path, now_ms=now, space=space), seat, path)
        for other in others:
            om = other["meta"]
            if other["space"] is None and root is not None and om.get("root") is not None and (om.get("repo") or om["root"]) != (repo["name"] if repo else root):
                continue  # the same relative path in another repo is another file
            hit = other["scope"] if other["scope"] != "." and (path == "." or other["scope"].startswith(path.rstrip("/") + "/")) else path  # a claim on a folder meets the file the holder has, not the folder
            label = om["label"] if hit == other["scope"] and isinstance(om.get("label"), str) else labels.get(hit, hit)
            off_board = other["board"] is not None and not (who.agent in (m := fl.state._boards.get(other["board"], frozenset())) or who.role in m)  # the seat learns who holds the file, not a board's note
            base = other["scope"][:-2] if other["scope"].endswith("/*") else other["scope"].rstrip("/")
            covers = not off_board and "://" not in base and base != path and (base == "." or path.startswith(base + "/"))  # the holder claimed a folder above this path
            above = None if not covers else "." if base == "." else om["label"] if isinstance(om.get("label"), str) and not other["scope"].endswith("/*") else base
            row = by_holder.setdefault((other["holder"], other.get("sub"), om.get("root"), above), {"seat": other["holder"], **({"sibling": other.get("sub") or ""} if other["holder"] == seat else {}), "pid": om.get("pid"), "paths": [], "intent": "" if off_board else other.get("note") or "", "root": om.get("root"), "elsewhere": om.get("root") != root, "updated_t": (other["expires_ms"] - other["ttl_ms"]) / 1000, **_span(other)})
            if above is not None:
                row["within"] = above
            row["apart"] = row.get("apart", True) and (_apart(other, root, path in here) or _machines_apart(fl, other, seat))
            if _machines_apart(fl, other, seat):
                row["machine"] = getattr(fl.state, "members", {}).get(other["holder"]) or "the hub"  # its note names how to reach them, which is not tz ask
            row["later"] = row.get("later", True) and other["holder"] != seat and since is not None and since < _first(other)  # it came after this seat on every path: told, but not a reason to wait
            if label not in row["paths"]:
                row["paths"].append(label)
            if old is None and grants[-1]["mode"] != "quota":
                fresh.add(label)
        now_hash = hashes.get(path)
        for g in rs.grants.values() if now_hash else ():
            was = g["meta"].get("sha")
            live = _alive(g, now)
            if g["released_seq"] is not None or g["meta"].get("root") != root or not isinstance(was, str):
                continue  # another worktree's hash is from its own checkout, so it says nothing about drift here
            own = g["holder"] == seat and not live
            if (g["scope"] == path or _hits(g["scope"], path, tails=root is None)) and g["id"] not in made:
                if was != now_hash:
                    drift.append({"kind": "drift", "path": labels.get(path, path), "was": was, "now": now_hash, "seat": g["holder"], "intent": g.get("note") or "", "stale": not live, **({"own": True} if own else {})})
                if own:
                    lapsed.append(g["id"])  # said once: the seat has the file again, so its old claim is closed and does not warn on every later claim
    for gid in dict.fromkeys(lapsed):
        fl.release_resource(gid, note="lapsed, claimed again", _caller=who)
    logged = _log_overlap(fl, who, root, list(by_holder.values()), fresh)
    if soft:
        _renew(fl, who, {}, now)  # an edit keeps every claim of the seat live, not only the file it touched
    lease = {"lease_id": grants[0]["id"], "grants": [g["id"] for g in grants], "seat": seat, "paths": list(paths), "ttl": max(g["ttl_ms"] for g in grants) / 1000, "mode": grants[0]["mode"], "fence": grants[0]["fence"]}
    return {"ok": True, "lease": lease, "overlaps": [*by_holder.values(), *drift], "stale_inputs": stale_inputs, "logged": logged, **({"unknown_inputs": new} if (new := [d for d in deps if (None, d) not in rs.etags]) else {})}  # `unknown_inputs`: nobody has recorded a version of these, so nothing was compared


def _repo_of(req: dict[str, Any]) -> dict[str, Any] | None:
    """The repo a request names: `repo`, the folder of its git dir, and in `git` what else tells it. An older tz sends no `git`,
    and an older daemon does not read it, so either side can be upgraded first."""
    repo, git = req.get("repo"), req.get("git") if isinstance(req.get("git"), dict) else {}
    if not isinstance(repo, str) or not repo:
        return None
    url, roots = git.get("url"), git.get("roots")
    return {"name": repo[:1024], **({"url": url[:300]} if isinstance(url, str) and url else {}),
            **({"roots": roots} if isinstance(roots, list) and 0 < len(roots) <= 8 and all(isinstance(r, str) and len(r) <= 64 for r in roots) else {})}


def _release(fl: Any, who: Caller, req: dict[str, Any], now: int, *, far: bool = False) -> dict[str, Any]:
    real = (lambda p: p) if far else os.path.realpath  # a member's folder is not on this machine: compare it as written
    want_root = real(req["root"]) if isinstance(req.get("root"), str) else None
    selected = None if req.get("paths") is None else {_norm(p) for p in req["paths"]}
    gone: list[str] = []
    etags: dict[str, str] = {}
    stale: list[dict[str, Any]] = []
    moved: dict[tuple[str | None, str], str] = {}
    shared: set[tuple[str | None, str]] = set()  # moved by a claim on no board: only these are named to a holder that did not name them
    for g in list(fl.state.resources.grants.values()):
        root = g["meta"].get("root")
        if g["released_seq"] is not None or g["holder"] != who.agent or g.get("sub") != (req.get("sub") or None):  # one editor's done leaves a sibling's claims
            continue
        if want_root is not None and isinstance(root, str) and real(root) != want_root:
            continue
        if selected is not None and _norm(g["scope"]) not in selected:
            continue
        etag = req.get("etag")
        if etag is None and not far and isinstance(root, str) and (sha := _file_sha(root, g["scope"])):
            etag = f"sha256:{sha}"  # the file as it stands at done: the version later work can depend on
        elif etag is None and isinstance(sha := (req.get("hashes") or {}).get(g["scope"]), str):
            etag = f"sha256:{sha}"  # the file is on a joined machine, which read it
        made = [g["scope"], *(req.get("produces") or ())]
        was = {sc: (fl.state.resources.etags.get((g["board"], sc)) or {}).get("etag") for sc in made}
        done = fl.release_resource(g["id"], etag=etag, produces=req.get("produces") or (), finished=True, _caller=who)
        stale += [i for i in done.get("stale_inputs") or () if i not in stale]  # two claims built on one input say it once
        gone.append(g["id"])
        if etag:
            etags[g["scope"]] = etag
            new = {_dep_key(g.get("space"), sc): etag for sc in made if was[sc] != etag}  # a done that leaves the version as it was moves nothing
            moved.update(new)
            if g["board"] is None:
                shared.update(new)
            else:
                shared.difference_update(new)
    _tell_dependents(fl, who, moved, shared, now)
    return {"ok": True, "released": gone, "etags": etags, **({"stale_inputs": stale} if stale else {})}


def _dep_key(space: str | None, scope: str) -> tuple[str | None, str]:
    return (None if "://" in scope else space, scope)  # a named resource is one thing in every repo; a path is a file of one repo


def _built_on(rs: Any, moved: dict[tuple[str | None, str], str], shared: set[tuple[str | None, str]]) -> tuple[dict[tuple[str | None, str], tuple[str | None, str]], dict[tuple[str | None, str], set[str]]]:
    """What sits on an input that just moved, through any chain of recorded inputs: its key -> the key of the moved input.
    Also every version each scope has shipped, so a claim on a version nobody shipped is left alone.

    The link is the claim that made a scope's version and the inputs that claim named. A version made on the new
    version already is current. Links and moved inputs on a board are left out: a chain must not name them to a seat off it.
    """
    made: dict[tuple[str | None, str], dict[str, Any]] = {}
    shipped: dict[tuple[str | None, str], set[str]] = {}
    for g in sorted((g for g in rs.grants.values() if g["etag"] and g["board"] is None), key=lambda g: g["released_seq"]):
        for sc in (g["scope"], *g["produces"]):
            k = _dep_key(g.get("space"), sc)
            shipped.setdefault(k, set()).add(g["etag"])
            if g["depends_on"] or made.get(k, g)["etag"] != g["etag"]:  # a done that names no inputs and leaves the version as it was keeps the record of what it was built on
                made[k] = g
    users: dict[tuple[str | None, str], list[tuple[str | None, str]]] = {}
    for k, g in made.items():
        for dep, had in g["depends_on"].items():
            dk = _dep_key(g.get("space"), dep)
            if moved.get(dk) != had:
                users.setdefault(dk, []).append(k)
    out: dict[tuple[str | None, str], tuple[str | None, str]] = {}
    todo = [(k, k) for k in moved if k in shared]
    while todo:
        k, root = todo.pop()
        for user in users.get(k, ()):
            if user not in out and user not in moved:
                out[user] = root
                todo.append((user, root))
    return out, shipped


_NAMED = 8  # stale inputs one mail names before it counts the rest


def _tell_dependents(fl: Any, who: Caller, moved: dict[tuple[str | None, str], str], shared: set[tuple[str | None, str]], now: int) -> None:
    """A claim built on an input that just moved, or on an input that sits on one: tell its holder now, not at its next claim.

    A lapsed claim is told too, until the sweep releases it or its holder claims the scope again: the seat that went
    quiet is the one that most needs it. Same repo only, any worktree.
    """
    rs = fl.state.resources
    held = [g for g in rs.grants.values() if g["released_seq"] is None and g["holder"] != who.agent] if moved else []
    spot = lambda g: (g["holder"], g["board"], *_dep_key(g.get("space"), g["scope"]))  # noqa: E731
    newest: dict[tuple[Any, ...], int] = {}
    for g in held:
        newest[spot(g)] = max(newest.get(spot(g), 0), g["fence"])
    rows = [(g, [(dep, had, _dep_key(g.get("space"), dep)) for dep, had in g["depends_on"].items()]) for g in held
            if g["depends_on"] and (g["expires_ms"] > now or g["fence"] == newest[spot(g)])]  # a lapsed claim speaks only if its holder has not claimed the scope again
    via, shipped = _built_on(rs, moved, shared) if any(dk not in moved for _, deps in rows for _, _, dk in deps) else ({}, {})  # no walk unless some claim names an input that did not move itself
    mails: list[tuple[str, str]] = []
    told: set[tuple[str, str]] = set()
    chained: dict[tuple[str, tuple[str | None, str]], dict[str, str]] = {}
    for g, deps in rows:
        direct = {dk for _, had, dk in deps if moved.get(dk) not in (None, had)}
        for dep, had, dk in deps:
            if dk in direct and (g["holder"], dep) not in told:  # one mail per holder and input, as before
                told.add((g["holder"], dep))
                mails.append((g["holder"], f"{who.agent} changed {dep}, now {moved[dk]}. Your claim on {g['scope']} was built on {had}. Read {dep} again, then: tz claim {g['scope']} --depends-on {dep}={moved[dk]}"))
            elif dk not in moved and via.get(dk) not in (None, *direct) and had in shipped.get(dk, ()):
                # not for a claim that names the moved input itself, nor for one on a version nobody has shipped: that one may be ahead
                chained.setdefault((g["holder"], via[dk]), {}).setdefault(dep, g["scope"])
    for (holder, root), stale in chained.items():
        names = [f"{dep} (an input of your claim on {scope})" for dep, scope in stale.items()]
        more = f" and {len(names) - _NAMED} more" if len(names) > _NAMED else ""
        mails.append((holder, f"{who.agent} changed {root[1]}, now {moved[root]}. Built on an older {root[1]}: {', '.join(names[:_NAMED])}{more}. Rebuild {'it' if len(names) == 1 else 'each'} on the new one before you ship."))
    for holder, text in mails:
        try:
            fl.send(holder, text, notice=True, _caller=who)  # a notice: it answers no ask the holder is owed
        except Refused:
            pass  # mail is a courtesy here; the next claim still warns


def _renew(fl: Any, who: Caller, req: dict[str, Any], now: int) -> int:
    ttl = req.get("ttl")
    mine = [g for g in fl.state.resources.active(now_ms=now) if g["holder"] == who.agent]
    if ttl is None and not req.get("force") and not any(now - (g["expires_ms"] - g["ttl_ms"]) >= g["ttl_ms"] / 4 for g in mine):
        return 0  # a quarter TTL between log lines: the heartbeat must not flood the log
    by_ttl: dict[int, list[str]] = {}
    for g in mine:
        by_ttl.setdefault(int(float(ttl) * 1000) if ttl is not None else g["ttl_ms"], []).append(g["id"])
    for ttl_ms, ids in by_ttl.items():
        fl.renew_resource(ids[0], ttl_ms=ttl_ms, now_ms=now, also=ids[1:], _caller=who)
    return len(mine)


def _span(g: dict[str, Any]) -> dict[str, float]:
    """When a grant was taken and when it lapses, in seconds."""
    return {"since_t": g["acquired_ms"] / 1000, "until_t": g["expires_ms"] / 1000}


def sweep(fl: Any, now: int) -> dict[str, list[str]]:
    """Release claims lapsed over 10 min, close session seats quiet for 1 h with no live claim, and close asks the log shows are moot. Run under the fleet's lock.

    A named seat, a captain, a seat with rights of its own or one holding a task is never closed, only shown stale.
    Nor is one that waits for mail: asleep, it makes no call, but mail still reaches it.
    Closing returns the asks it owes to their senders, and its next call opens it again.
    """
    rs, st = fl.state.resources, fl.state
    released = [g["id"] for g in list(rs.grants.values()) if g["released_seq"] is None and now - g["expires_ms"] >= _LAPSED_KEEP_MS]
    for gid in released:
        fl.release_resource(gid, note="lapsed", _caller=PROGRAM_CALLER)
    from .asks import expire, listening, release_quiet_asks
    live, given, closed = {g["holder"] for g in rs.active(now_ms=now)}, given_names(os.path.dirname(fl.folder)), []
    waits: set[str] | None = None  # read once, and only when a seat looks idle
    for name, ag in list(st.seats.agents.items()):
        if ag.get("closed") or not ag.get("seat") or name in live or name in st.captains or name in st._rights or st.tasks.open_held.get(name) or not is_auto_name(name, given):
            continue
        if (heard := st.heard.get(name)) is None or now - _iso_to_ms(heard) < _IDLE_CLOSE_MS:
            continue
        waits = listening(fl) if waits is None else waits
        if name in waits:
            continue
        try:
            fl.leave(name, "quiet 1h with no live claim", _caller=PROGRAM_CALLER)
            closed.append(name)
        except (Refused, ValueError):
            pass  # a name that never took a seat has nothing to close
    closed.extend(release_quiet_asks(fl, now, given))  # auto or self-marked name, unread ask itself 15 min old
    return {"released": released, "closed": closed, "asks": expire(fl, now)}


def cut_off(fl: Any) -> set[str]:
    """Invited machines whose seats hold nothing now: removed (`tz invite --revoke`), missing from the hub's list, or
    shut out by `tz invite --close`. A list the hub cannot read cuts off every machine, as it refuses their calls."""
    ms = getattr(fl.state, "members", {})
    if not ms:
        return set()
    from . import listen
    from .members import Refused as Unlisted, strict_members

    machines = set(ms.values())
    try:
        listed = strict_members(fl.folder)
    except Unlisted:
        return machines
    if listen.saved(fl.folder).get("open") is False:
        return machines
    return {m for m in machines if (rec := listed.get(m)) is None or rec.get("revoked")}


def _end_cut_off(fl: Any, now: int) -> None:
    """Release every claim of a cut-off machine, so a hub seat's edit is not held by a machine that can no longer
    renew or release it."""
    ms = getattr(fl.state, "members", {})
    held = [g for g in fl.state.resources.active(now_ms=now) if g["holder"] in ms]
    if held and (gone := cut_off(fl)):
        for g in held:
            if ms[g["holder"]] in gone:
                fl.release_resource(g["id"], note=f"machine {ms[g['holder']]} is out of the fleet", _caller=PROGRAM_CALLER)


def apply(fl: Any, req: dict[str, Any], *, key: bytes | None = None, far: bool = False) -> Any:
    """Run one lease request on an open fleet, under its lock. With `key`, a ticket that is sent must name the seat.
    `far`: a member machine's claim (`member_ops` passed it). Its folders are on that machine, so the hub opens
    no file and checks no pid of its own for it."""
    from ..core.fleet import writing
    from .paths import clean_trace

    op, seat = req.get("op"), req.get("seat")
    with fl._lock, writing(seat if isinstance(seat, str) else None, None if far else clean_trace(req.get("trace"))):
        now = int(round(time.time() * 1000))
        rs = fl.state.resources
        if op == "leases":  # every open lease, from memory, so a client need not parse the whole log. A read: it does not sweep
            return lease_rows(rs.grants.values(), known=seen_repos(rs))
        fl.state.tasks.free(fl, lambda name: is_auto_name(name, given_names(os.path.dirname(fl.folder))))  # every `tz` call renews its seat here first, so a task whose seat left is in the log before `tz brief` reads it or `tz take` asks
        if now - _swept.get(fl.folder, -_SWEEP_EVERY_MS) >= _SWEEP_EVERY_MS:  # at most once a minute in a daemon. With no daemon each call is a new process and sweeps
            _swept[fl.folder] = now
            sweep(fl, now)
        _end_cut_off(fl, now)  # each call, not once a minute: a hub seat's edit must not wait on a removed machine
        if op == "drop":  # forget lapsed grants that have nothing left to hand over
            for gid in req.get("ids") or []:
                g = rs.grants.get(gid)
                if g is not None and g["released_seq"] is None and not _alive(g, now):
                    fl.release_resource(gid, note="lapsed", _caller=PROGRAM_CALLER)
            return True
        if not (isinstance(seat, str) and valid_name(seat)) or op not in ("acquire", "release", "renew"):
            raise ValueError("lease request needs a valid seat and op")
        if op == "acquire" and not (isinstance(ps := req.get("paths"), list) and 1 <= len(ps) <= _LEASE_PATHS and all(isinstance(p, str) and p.strip() and len(p) <= 512 for p in ps)):
            raise ValueError(f"lease requires 1..{_LEASE_PATHS} valid paths")  # the client checks this too. The door must not trust it: 3,000 paths held every caller for 9 s
        if key is not None and req.get("ticket") is not None and verify_ticket(key, req["ticket"], fl.name, check_exp=True)["agent"] != seat:
            raise ValueError("agent mismatch")
        if req.get("pid") is not None and not _pid_alive(req["pid"]):
            req = {**req, "pid": None}  # a process this side cannot see, as in a container: it would look dead at once
        for g in rs.active(now_ms=now):  # a holder whose process died stops holding now, not at its TTL
            if not _alive(g, now):
                fl.expire_resource(g["id"], now_ms=now, _caller=PROGRAM_CALLER)
        if far:
            return _release(fl, _caller(fl, seat), req, now, far=True) if op == "release" else {"acquire": _acquire, "renew": _renew}[op](fl, _caller(fl, seat), {**req, "pid": None}, now)
        return {"acquire": _acquire, "release": _release, "renew": _renew}[op](fl, _caller(fl, seat), req, now)


def _ask(path: str, req: dict[str, Any], timeout: float) -> dict[str, Any] | None:
    """One line each way on the daemon socket. None when no daemon listens. TimeoutError when one is there but slow."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        try:
            sock.connect(path)
        except OSError:
            return None
        sock.sendall((json.dumps(req, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
        buf = bytearray()
        while len(buf) < 1_048_576 and (chunk := sock.recv(65536)):
            buf.extend(chunk)
            if b"\n" in chunk:
                break
    except socket.timeout:
        raise TimeoutError("the daemon did not answer the lease call in time") from None
    except OSError:
        return None
    finally:
        sock.close()
    try:
        reply = json.loads(bytes(buf).split(b"\n", 1)[0].decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return reply if isinstance(reply, dict) else None


class LeaseStore:
    """Leases of one fleet. `live` is an open Fleet (inside the daemon); without it writes go to the daemon socket."""

    def __init__(self, fleet: str, home: str | None = None, *, live: Any = None, timeout: float = 5.0) -> None:
        if not valid_name(fleet):
            raise ValueError(f"invalid fleet name: {fleet!r}")
        self.fleet, self.home, self.live, self.timeout = fleet, home, live, timeout
        self.folder = fleet_dir(fleet, home)
        self.path = fleet_log_path(fleet, home)
        self.link = None if live is not None else link_of(self.folder)  # the fleet lives on another machine
        if self.link:
            self.timeout = max(timeout, WAIT)

    def _far_root(self, path: Any) -> Any:
        return f"{self.link['here']}:{path}" if self.link and isinstance(path, str) else path

    def _far_scope(self, path: str) -> str:
        """A scope as the log has it. A file outside git is claimed by its full path, which on a joined machine is a file of that machine only."""
        return self._far_root(path) if os.path.isabs(path) else path

    def grants(self, events: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        """Open grants. A caller that has just read the log passes its `events`, so a large log is parsed once."""
        if self.live is not None:
            with self.live._lock:
                return [dict(g) for g in self.live.state.resources.grants.values()]
        store = self._folded(events)
        return _no_pids(store.grants.values()) if self.link else list(store.grants.values())

    def _folded(self, events: list[dict[str, Any]] | None = None) -> ResourceStore:
        store = ResourceStore(self.fleet)
        if events is None and not os.path.isfile(self.path):
            return store
        try:
            for ev in read_log(self.path)[0] if events is None else events:
                if ev.get("kind") in _KINDS:
                    store.fold(ev)
        except (OSError, ValueError, KeyError, TypeError) as err:
            raise LeaseFileError(f"{self.path} is unreadable ({err}); run tz doctor") from None
        return store

    def etags(self) -> dict[str, str]:
        """The version each scope was left at by its last `done`."""
        return {scope: etag for scope, (etag, _root) in self.versions().items()}

    def versions(self) -> dict[str, tuple[str, str | None]]:
        """The version each scope was left at by its last `done`, and the checkout that `done` ran in."""
        def rows(store: ResourceStore) -> dict[str, tuple[str, str | None]]:
            return {scope: (row["etag"], store.grants[row["grant_id"]]["meta"].get("root")) for (board, scope), row in store.etags.items() if board is None}

        if self.live is not None:
            with self.live._lock:
                return rows(self.live.state.resources)
        store = ResourceStore(self.fleet)
        for ev in read_log(self.path)[0] if os.path.isfile(self.path) else ():
            if ev.get("kind") in _KINDS:
                store.fold(ev)
        return rows(store)

    def reap(self, events: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """Every open lease, live or stale. Reads only. A running daemon answers from memory, so `tz done`
        does not parse the whole log on each call (0.4 s at 80,000 events). Without one the log is read."""
        rows = self._served() if events is None and self.live is None else None
        ahead = skew_of(self.folder) if self.link else 0.0
        if rows is None and self.live is not None:
            with self.live._lock:
                rows = lease_rows(self.live.state.resources.grants.values(), known=seen_repos(self.live.state.resources))
        elif rows is None:
            store = self._folded(events)
            rows = lease_rows(_no_pids(store.grants.values()) if self.link else store.grants.values(), time.time() + ahead, seen_repos(store))
        if self.link:
            rows = {lid: _row_here(r, self.link, ahead) for lid, r in rows.items()}
        return {"leases": {**legacy_rows(self.folder), **rows}}

    def _served(self) -> dict[str, dict[str, Any]] | None:
        """Open leases as the daemon holds them. None when no daemon listens, it is older, or the answer is not whole."""
        try:
            reply = _ask(sock_path(self.folder), {"tz": 2, "lease": {"op": "leases"}}, self.timeout)
        except TimeoutError:
            return None
        rows = reply.get("result") if reply and reply.get("ok") and reply.get("lease") is True else None
        return rows if isinstance(rows, dict) else None

    def _do(self, req: dict[str, Any]) -> Any:
        from .paths import trace_id

        if self.live is None and (trace := trace_id()):  # the daemon runs with the environment of the session that started it, which is not the caller's
            req = {**req, "trace": trace}
        try:
            if self.live is not None:
                return apply(self.live, req)
            held = None
            if req.get("seat") and req.get("ticket") is None:
                from ..cli.client import held_ticket

                held = held_ticket(self.fleet, agent=req["seat"]).get("ticket")
                req = {**req, "ticket": held}
            reply = _ask(sock_path(self.folder), {"tz": 2, "lease": req}, self.timeout)
            if held and reply is not None and not reply.get("ok") and "invalid ticket signature" in str(reply.get("error")):
                # Seat files are named by fleet, session and agent, not by home. A fleet of the same name in another home
                # (a scratch copy) left its ticket there. It proves nothing here, so send none, as a seat with no file does
                reply = _ask(sock_path(self.folder), {"tz": 2, "lease": {**req, "ticket": None}}, self.timeout)
            if reply is not None:
                if reply.get("lease") is not True:
                    raise OldDaemonError("the running daemon is older than this tz and cannot record leases. Stop it, and the next call starts the new one")
                if not reply.get("ok"):
                    raise LeaseFileError(str(reply.get("error") or "the daemon refused the lease call"))
                return reply.get("result")
            if self.link:  # the log here is a copy: a line written to it would exist nowhere else
                raise LogBusyError(f"this fleet lives on {self.link['host']}, which does not answer. Nothing was written")
            from ..core import Fleet

            req = {k: v for k, v in req.items() if k != "ticket"}
            tries = 1 if self.timeout < 1 else 20  # no daemon: take the log for this one call. A hook does not wait for it
            for left in range(tries - 1, -1, -1):
                try:
                    fl = Fleet(self.fleet, home=os.path.dirname(self.folder))
                    __import__("tz.proof.receipts", fromlist=["attach"]).attach(fl)
                    break
                except Busy as err:  # another one-call writer; it is gone in well under a second
                    if not left:
                        raise LogBusyError(f"{err}. Try again, or run tz doctor") from None
                    time.sleep(0.05)
                except (OSError, ValueError) as err:
                    raise LeaseFileError(f"{self.path} is unreadable ({err}); run tz doctor") from None
            try:
                return apply(fl, req)
            finally:
                fl.log.close()
        except (Refused, TicketError) as err:
            raise LeaseFileError(str(err)) from None

    def acquire(
        self,
        seat: str,
        pid: int | None,
        paths: list[str],
        intent: str,
        cwd: str,
        *,
        ttl: float | None = None,
        sync: bool = True,
        labels: dict[str, str] | None = None,
        exclusive: bool = False,
        observe_files: bool = True,
        mode: str | None = None,
        depends_on: dict[str, str] | None = None,
        soft: bool = False,
        ticket: str | None = None,
        capacity: int | None = None,
        request_id: str | None = None,
        solo: bool = False,
        harness: str | None = None,
        hook: str | None = None,
    ) -> dict[str, Any]:
        """Hold `paths` for `seat`. `mode` None follows the fleet's policy for the scope, else advisory.

        `observe_files` False names no checkout (a worker or a URI scope). `soft` is the hook: it renews quietly.
        `solo` takes nothing while another seat held a path first. `harness` is for a hook, which claims without joining.
        `hook` marks a claim the edit hook made, with the session it made it for.
        """
        clean = list(dict.fromkeys(paths))
        if not clean or len(clean) > _LEASE_PATHS or not all(isinstance(p, str) and p.strip() and len(p) <= 512 for p in clean):
            raise ValueError("lease requires 1..64 valid paths")
        if mode is not None and mode not in MODES:
            raise ValueError(f"mode must be one of {', '.join(MODES)}")
        req: dict[str, Any] = {"op": "acquire", "seat": seat, "pid": pid, "paths": clean, "intent": (intent or "")[:200], "ttl": None if ttl is None else float(ttl),
                               "mode": "exclusive" if exclusive else mode, "soft": soft, "ticket": ticket, "capacity": capacity, "request_id": request_id, "solo": solo,
                               "labels": {k: v for k, v in (labels or {}).items() if isinstance(k, str) and isinstance(v, str) and v and v != k},
                               "depends_on": dict(depends_on or {}), **({"harness": harness} if harness else {}), **({"hook": hook} if hook else {}), **({"sub": os.environ["TZ_HOLDER"]} if os.environ.get("TZ_HOLDER") else {})}
        root = None
        if observe_files:
            base = os.path.abspath(cwd or os.getcwd())
            root = worktree_root(base)
            facts = repo_facts(root, self.link) or {}
            req.update(cwd=self._far_root(base), root=self._far_root(root), repo=facts.pop("name", None), git=facts, hashes={self._far_scope(p): sha for p in clean if (sha := _file_sha(base, p))},
                       here=[self._far_scope(p) for p in clean if "://" not in p and os.path.exists(os.path.join(base, p))])
        if self.link:
            req.update(pid=None, paths=[self._far_scope(p) for p in clean], labels={self._far_scope(p): v for p, v in req["labels"].items()},
                       depends_on={self._far_scope(p): v for p, v in req["depends_on"].items()})
        old: list[dict[str, Any]] = []
        for rec in legacy_rows(self.folder).values():  # claims taken before the upgrade still count until they lapse
            rec_root = rec.get("root") if isinstance(rec.get("root"), str) else None
            apart = req.get("root") and rec_root and not rec.get("any_root") and repo_id(rec_root) != repo_id(root)
            if rec["seat"] == seat or apart or not (hit := _paths_hit(clean, rec["paths"])):
                continue
            shown = [req["labels"].get(p, p) for p in hit]
            if req["mode"] == "exclusive" or _paths_hit(clean, [p for p in rec.get("exclusive") or [] if isinstance(p, str)]):
                return {"ok": False, "holder": rec["seat"], "paths": shown, "outcome": "busy", "reason": "exclusive conflict"}
            old.append({"seat": rec["seat"], "pid": rec.get("pid"), "paths": shown, "intent": rec.get("intent") or "", "root": rec_root, "elsewhere": rec_root != req.get("root"), "updated_t": rec.get("updated_t")})
        try:
            res = self._do(req)
        except OldDaemonError as err:
            err.overlaps = old
            raise
        if res.get("ok"):
            if self.link:
                res = {**res, "lease": _row_here(res["lease"], self.link, 0.0), "overlaps": [_row_here(o, self.link, skew_of(self.folder)) for o in res["overlaps"]]}
            res["overlaps"] = [*old, *res["overlaps"]]
        elif self.link:
            res = _row_here(res, self.link, skew_of(self.folder))
        return res

    def release(self, seat: str, paths: list[str] | None = None, *, root: str | None = None, etag: str | None = None, produces: list[str] | None = None) -> dict[str, Any]:
        """Close this seat's leases, stale ones too. With `paths`, only those. A file's hash becomes its etag unless one is given."""
        old = legacy_drop(self.folder, seat, paths, root)
        far = {}
        if self.link:
            far = {"hashes": {self._far_scope(p): sha for r in self.reap()["leases"].values() if r.get("seat") == seat and os.path.isabs(str(r.get("root"))) and root in (None, r["root"])
                              for p in r["paths"] if (sha := _file_sha(r["root"], p))}}
        res = self._do({**far, "op": "release", "seat": seat, "paths": None if paths is None else [self._far_scope(p) for p in paths], "root": self._far_root(root), "etag": etag, "produces": [self._far_scope(p) for p in produces or ()], **({"sub": os.environ["TZ_HOLDER"]} if os.environ.get("TZ_HOLDER") else {})})
        res["released"] = [*old, *res["released"]]
        if self.link:
            res["etags"] = {_as_here(scope, self.link): tag for scope, tag in res["etags"].items()}
        return res

    def renew(self, seat: str, *, every: float | None = None, ttl: float | None = None) -> int:
        """Keep this seat's live leases. Writes only when one is a quarter TTL old, or when `ttl` or `every=0` forces it."""
        return int(self._do({"op": "renew", "seat": seat, "ttl": ttl, "force": every == 0}))

    def drop(self, lids: list[str]) -> None:
        """Forget stale leases that have nothing left to hand over."""
        if lids:
            self._do({"op": "drop", "ids": list(lids)})

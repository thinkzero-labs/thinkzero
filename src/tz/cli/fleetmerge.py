"""`tz fleet merge <other>`: bring a second fleet's records into this one, on the machine that writes this fleet's log.

The other log is read, its hash chain checked, and a byte copy kept at `merged/<id>.jsonl` in this fleet's folder, so
its whole history stays verifiable on its own. Its current notes come in as new records written by the seat that runs
the merge, each citing `origin:<id>:<seq>:<agent>`, as plain notes: kind `evidence` (a finding stays one), priority
low, every cite of theirs kept as `was:<cite>`. They are data here until a seat of this fleet writes its own record
citing one, so a merge never brings in direction, a standing rule, or anything that closes or opens work here.

A key both fleets hold with different values keeps this fleet's value and gets a `conflict/<id8>/<key>` record with
both. One `merged/<id>` record names both chain heads and how far the other log was read, so running the merge again
brings in only what is newer. Seats, leases, mail and tasks stay behind: they belong to the machine that made them, and
the copy keeps them. So do the other fleet's direction (`steer/`), records keyed to a seat (`proposal/steer-`, `seat/`,
`watch/`, `watch-fired/`, `handoff/`), which would steer this fleet or act for a seat of the same name here, and every
record written by a seat the other fleet marked as an invited machine's (`member/<seat>`).
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from typing import Any, TextIO

from ..core.log import Chain, scan_bytes
from ..core.values import is_ref
from .output import EXIT_ERR, EXIT_OK, EXIT_OVERLAP, fail

ORIGIN = "origin:"
_BATCH = 50
# Keys that steer or act for the seat they name: the other fleet's direction, a seat's proposal, card, subscription or
# handoff. Here they would steer this fleet or act for a seat of the same name, so they stay in the kept copy.
SEAT_KEYS = ("steer/", "rule/", "contract/direction", "proposal/steer-", "seat/", "watch/", "watch-fired/", "handoff/", "allow/")


class MergeError(Exception):
    pass


def _read(path: str) -> tuple[bytes, list[dict[str, Any]], Chain]:
    """The log's bytes up to its last whole record, its records, and its chain. A changed log is refused."""
    with open(path, "rb") as f:
        data = f.read()
    chain = Chain()
    events, torn, used, _ = scan_bytes(data, final=False, chain=chain)
    if chain.broken is not None:
        raise MergeError(f"{path}: records {chain.broken[0]} to {chain.broken[1]} changed after they were written")
    if torn:
        raise MergeError(f"{path}: {torn} damaged line{'s' if torn != 1 else ''}; run tz verify on that fleet first")
    return data[:used], events, chain


def fleet_id(events: list[dict[str, Any]]) -> str:
    """A fleet's id, the same on every machine that holds a copy: the daemon's `log_id`, from the salt in `fleet.open`."""
    salt = next((str(e["body"].get("salt") or "") for e in events if e["kind"] == "fleet.open"), "")
    return hashlib.sha256(salt.encode()).hexdigest()[:24] if salt else ""


def _find_log(source: str, home: str | None) -> str:
    if os.path.isfile(source):
        return source
    if os.path.isfile(inside := os.path.join(source, "log.jsonl")):
        return inside
    from ..daemon.paths import fleet_log_path

    try:
        path = fleet_log_path(source, home)
    except ValueError:
        path = ""
    if not os.path.isfile(path):
        raise MergeError(f"no fleet log at {source}: give a log.jsonl, a fleet folder or a fleet name")
    return path


def _claims(name: str, events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Active claims with no board, by key (unkeyed ones under their address)."""
    from ..core.fleet import State

    state = State.from_events(name, events)
    return {c["key"] if c["key"] is not None else c["address"]: c for c in state.claims.claims.values() if c["active"] and c["board"] is None}


def _open_counts(name: str, events: list[dict[str, Any]]) -> dict[str, int]:
    from ..core.fleet import State
    from ..core.types import FINAL_STATUSES

    state = State.from_events(name, events)
    return {"tasks": sum(t["status"] not in FINAL_STATUSES for t in state.tasks.tasks.values()), "boards": sum(c["active"] and c["board"] is not None for c in state.claims.claims.values())}


def _value(body: Any, folder: str) -> Any:
    """A claim's whole value: a body too big for the log is read from its fleet's value store."""
    if not is_ref(body):
        return body
    with open(os.path.join(folder, "values", str(body.get("sha"))), "rb") as f:
        raw = f.read()
    if hashlib.sha256(raw).hexdigest() != body.get("sha"):
        raise MergeError(f"value {body.get('sha')} in {folder} failed its hash check")
    return json.loads(raw.decode("utf-8"))


def _same(a: Any, b: Any) -> bool:
    if is_ref(a) and is_ref(b):
        return a.get("sha") == b.get("sha")
    return not is_ref(a) and not is_ref(b) and a == b


def _origin_of(claim: dict[str, Any], oid: str) -> bool:
    return any(isinstance(c, str) and c.startswith(f"{ORIGIN}{oid}:") for c in claim.get("cites") or ())


def _cites(claim: dict[str, Any], oid: str) -> list[str]:
    """The claim's own cites kept as text (`was:<cite>`), then where it came from. A cite such as `ask/ann/bob-1` names
    a record of the other fleet: left as it was, it would close the ask of that key here."""
    out = [f"was:{c}" for c in claim.get("cites") or () if isinstance(c, str) and c]
    return [*out, f"{ORIGIN}{oid}:{claim['seq']}:{claim['agent'] or '-'}"]


def plan(hub: dict[str, dict[str, Any]], other: dict[str, dict[str, Any]], oid: str, upto: int, other_folder: str, at: int = 0) -> dict[str, Any]:
    """What a merge writes: a pure function of both fleets' active claims, so a dry run shows exactly what lands.
    `at` is the last record of this fleet that was read: a key a seat wrote after it is refused, not replaced."""
    calls: list[tuple[str, dict[str, Any]]] = []
    tally = {"new": 0, "updated": 0, "same": 0, "conflicts": 0, "older": 0, "asks": 0, "seat_records": 0, "member_records": 0}
    conflicts: list[str] = []
    members = {k[7:] for k, c in other.items() if k.startswith("member/") and c["agent"] == "_tz"}  # the other fleet's invited seats
    came = {cite.split(":")[2] for c in hub.values() for cite in c.get("cites") or () if isinstance(cite, str) and cite.startswith(f"{ORIGIN}{oid}:")}
    for key, c in sorted(other.items(), key=lambda kv: kv[1]["seq"]):
        if key.startswith(("merged/", "conflict/", "member/")):
            continue
        if key.startswith("ask/") and c["kind"] == "question":
            tally["asks"] += 1  # an open ask would be owed mail here and could wake a seat of the same name: it stays history
            continue
        if key.startswith(SEAT_KEYS):
            tally["seat_records"] += 1  # steer/ and rule/ too: every brief here shows rule/ as standing, whatever its kind
            continue
        if c["agent"] in members:
            tally["member_records"] += 1  # an invited machine's words: data there, and not this seat's words here
            continue
        if c["seq"] <= upto or (c["key"] is None and str(c["seq"]) in came):
            tally["older"] += 1  # read before, or an unkeyed record already here from a run that stopped short of merged/<id>
            continue
        mine = hub.get(key) if c["key"] is not None else None
        if mine is not None and _same(mine["body"], c["body"]):
            tally["same"] += 1
            continue
        kind = "finding" if c["kind"] == "finding" else "evidence"  # never a decision, standing rule or question here
        claim = {"kind": kind, "priority": "low", "body": _value(c["body"], other_folder), "cites": _cites(c, oid)}
        if mine is None or _origin_of(mine, oid):
            tally["updated" if mine is not None else "new"] += 1
            calls.append(("publish", {"claim": claim, **({"key": key, "if_seq": at} if c["key"] is not None else {}), **({"about": c["about"]} if c["about"] else {})}))
            continue
        tally["conflicts"] += 1
        ck = f"conflict/{oid[:8]}/{key}"[:256]
        conflicts.append(ck)
        body = {"key": key, "kept": {"value": mine["body"], "agent": mine["agent"], "seq": mine["seq"], "address": mine["address"]},
                "other": {"value": claim["body"], "agent": c["agent"], "seq": c["seq"], "fleet": oid}}
        calls.append(("publish", {"claim": {"kind": "evidence", "priority": "high", "body": body, "cites": [mine["address"], claim["cites"][-1]]}, "key": ck}))
    return {"calls": calls, "tally": tally, "conflicts": conflicts}


def run_merge(fleet: str | None, home: str | None, source: str, *, dry_run: bool = False, json_out: bool = False, cwd: str | None = None, out: TextIO | None = None) -> int:
    from ..daemon.autostart import resolve_repo_fleet
    from ..daemon.paths import fleet_dir
    from .verbs import _ok, _rpc

    out = out or sys.stdout
    try:
        name, _root = resolve_repo_fleet(cwd, fleet=fleet)
        folder = fleet_dir(name, home)
        hub_log = os.path.join(folder, "log.jsonl")
        if os.path.exists(os.path.join(folder, "link.json")):
            raise MergeError(f"this machine holds a copy of fleet {name}; run the merge on the machine that writes its log")
        other_log = _find_log(source, home)
        if os.path.realpath(other_log) == os.path.realpath(hub_log):
            raise MergeError("that is this fleet's own log")
        data, events, chain = _read(other_log)
        if not events:
            raise MergeError(f"{other_log} has no records")
        oid, oname = fleet_id(events), str(events[0].get("fleet") or "?")
        if not oid:
            raise MergeError(f"{other_log} has no fleet.open record, so it has no fleet id")
        _hub_data, hub_events, hub_chain = _read(hub_log) if os.path.isfile(hub_log) else (b"", [], Chain())
        if fleet_id(hub_events) == oid:
            raise MergeError(f"{other_log} is a copy of this fleet's own log")
        hub = _claims(name, hub_events)
        prev = hub.get(f"merged/{oid}")
        upto = int(prev["body"].get("upto") or 0) if prev and isinstance(prev.get("body"), dict) else 0
        p = plan(hub, _claims(oname, events), oid, upto, os.path.dirname(os.path.abspath(other_log)), hub_chain.seq)
    except (MergeError, OSError, ValueError) as err:
        return fail("fleet merge", err, "tz verify on both fleets, then try again")
    left = _open_counts(oname, events)
    copy = os.path.join("merged", f"{oid}.jsonl")
    summary = {"from": oname, "id": oid, "upto": chain.seq, "head": chain.head.hex(), "into": name, "hub": f"{hub_chain.seq}:{hub_chain.head.hex()}",
               **p["tally"], "copy": copy, "left": {"open_tasks": left["tasks"], "on_boards": left["boards"]}}
    fresh = p["calls"] or chain.seq > upto
    if not dry_run and fresh:
        _keep_copy(os.path.join(folder, copy), data)
        refused: list[str] = []
        for i in range(0, len(p["calls"]), _BATCH):
            batch = p["calls"][i:i + _BATCH]
            for (_, args), res in zip(batch, _rpc(name, home, batch)):
                try:
                    _ok(res)
                except RuntimeError as err:
                    refused.append(f"{args.get('key') or '(no key)'}: {err}. Not offered again: it stays in the kept copy")
        summary["refused"] = [line.split(". The log can't take it back")[0] for line in refused]  # the record keeps no id of a key-like text
        try:
            _ok(_rpc(name, home, [("publish", {"claim": {"kind": "evidence", "priority": "low", "body": summary}, "key": f"merged/{oid}"})])[0])
        except RuntimeError as err:
            for line in refused:
                print(f"  refused {line}", file=sys.stderr)
            owner = str(prev.get("agent") or "") if prev else ""
            again = f'tz ask {owner} "run tz fleet merge {source}"' if owner and any(w in str(err) for w in ("rights", "steer")) else "run the same tz fleet merge again"
            return fail("fleet merge", f"records came in but merged/{oid} was not written: {err}", again)
    if json_out:
        print(json.dumps({**summary, "dry_run": dry_run, "conflict_keys": p["conflicts"]}, ensure_ascii=False, sort_keys=True), file=out)
        return EXIT_OVERLAP if p["conflicts"] else EXIT_OK
    t = p["tally"]
    if not fresh:
        print(f"ok nothing new from fleet {oname} ({oid}) since seq {upto}", file=out)
        return EXIT_OK
    verb = "would merge" if dry_run else "merged"
    print(f"ok {verb} fleet {oname} ({oid}) up to seq {chain.seq} into {name}: {t['new']} new, {t['updated']} updated, {t['same']} same, {t['conflicts']} conflicts", file=out)
    print(f"  heads: {oname} {chain.seq}:{chain.head.hex()[:16]}, {name} {hub_chain.seq}:{hub_chain.head.hex()[:16]}", file=out)
    for ck in p["conflicts"][:10]:
        print(f"  conflict {ck}: this fleet's value kept, both in the record", file=out)
    if len(p["conflicts"]) > 10:
        print(f"  and {len(p['conflicts']) - 10} more conflicts: tz get conflict/{oid[:8]}/", file=out)
    for line in refused if fresh and not dry_run else ():
        print(f"  refused {line}", file=out)
    stay = [f"{n} {w}" for n, w in ((t["asks"], "open asks"), (t["seat_records"], "seat records"), (t["member_records"], "invited machines' records"),
                                     (left["tasks"], "open tasks"), (left["boards"], "records on boards")) if n]
    print(f"  stayed behind: seats, leases, mail{', ' + ', '.join(stay) if stay else ''}. The whole log is kept at {os.path.join(folder, copy)}", file=out)
    if dry_run:
        print(f"next: tz fleet merge {source} to write it", file=out)
    elif p["conflicts"]:
        print(f"next: tz get conflict/{oid[:8]}/ and settle each with tz put <key>", file=out)
    else:
        print(f"next: tz get merged/{oid}", file=out)
    return EXIT_OVERLAP if p["conflicts"] else EXIT_OK


def _keep_copy(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def main_merge(args: Any) -> int:
    if args.action != "merge" or not args.source:
        why = "tz fleet merge needs the other fleet" if args.action == "merge" else f"unknown: tz fleet {args.action or ''}".strip()
        return fail("fleet", why, "tz fleet merge <other fleet, folder or log.jsonl>")
    return run_merge(args.fleet, args.home, args.source, dry_run=args.dry_run, json_out=args.json)

"""Single-log replayable TTL resource grants (advisory/exclusive/quota) and causal etag dependencies."""
from datetime import datetime
import hashlib
import time
from typing import Any, Iterable
from .claims import check_board_access, clean_board
from .types import NOT_YOURS, Caller, _plain, check_json, overlap_scope, require, valid_key

RESOURCE_MODES = ("advisory", "exclusive", "quota")
DEFAULT_TTL_MS = 120_000
MAX_TTL_MS = 86_400_000  # 24 h: the CLI's own --ttl ceiling (86_400 s)
_STRICT = ("advisory", "quota", "exclusive")  # loosest first


def _iso_to_ms(ts: str) -> int:
    return int(round(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() * 1000))


def _now_ms(now_ms: int | None = None) -> int:
    return int(round(time.time() * 1000)) if now_ms is None else int(now_ms)


def _clean_scope(scope: object) -> str:
    require(isinstance(scope, str) and 0 < len(scope.strip()) <= 512, "resource scope must be a non-empty string up to 512 chars")
    return str(scope).strip()


def _hits(a: str, b: str, *, tails: bool = True) -> bool:
    """Scopes meet. A bare `.` is the whole tree: it meets every plain path, and no URI."""
    return overlap_scope(a, b, tails=tails) or ("." in (_plain(a), _plain(b)) and "://" not in a + b)


def _within(inner: str, outer: str) -> bool:
    """`inner` lies strictly inside `outer`: a file or symbol in that folder, file or tree. Two spellings of one path, and
    paths that meet only by their tails, are one scope and not inside each other."""
    i, o = (p[:-2] if p.endswith("/*") else p for p in (_plain(inner), _plain(outer)))
    return i != o and (o == "." or i.startswith((o + "/", o + "#")))


def _seen(rows: Iterable[dict[str, Any]], caller: Caller, boards: dict[str, frozenset[str]] | None = None) -> list[dict[str, Any]]:
    """`meta` is the holder's own machine (paths, pid). Other agents get the grant without it.
    A grant on a board the caller is not on shows who holds the scope and until when, never the board or its note."""
    def on(g: dict[str, Any]) -> bool:
        return boards is None or g["board"] is None or caller.agent in (m := boards.get(g["board"], frozenset())) or caller.role in m
    return [g if caller.program or g["holder"] == caller.agent else {**g, "meta": {}} if on(g) else {**g, "meta": {}, "board": None, "note": "", "depends_on": {}} for g in rows]



class ResourceStore:
    """Fold-only replayable resource leases, policies, fences, and etag lineage inside log.jsonl."""

    def __init__(self, fleet_name: str) -> None:
        self.fleet_name = fleet_name
        self.policies: dict[tuple[str | None, str], dict[str, Any]] = {}
        self.grants: dict[str, dict[str, Any]] = {}
        self.by_request: dict[tuple[str, str | None, str], str] = {}
        self.etags: dict[tuple[str | None, str], dict[str, Any]] = {}
        self.one: dict[str, str] = {}  # spaces found to be one repo -> the first of them, set by the daemon
        self.refused: set[tuple[str, str]] = set()  # (asker, the grant in its way): one log line each, however often it retries

    def _busy(self, fleet: Any, caller: Caller, scope: str, board: str | None, reason: str, others: list[dict[str, Any]], deps: dict[str, str], **extra: Any) -> dict[str, Any]:
        """A refused acquire. It takes nothing, but it leaves one `refuse` line so the log can count conflicts avoided."""
        if (caller.agent, others[0]["id"]) not in self.refused:
            fleet._append("resource.tx", {"id": others[0]["id"], "op": "refuse", "scope": scope, "board": board, "holder": caller.agent, "held_by": sorted({g["holder"] for g in others}), "reason": reason}, agent=caller.agent)
        return {"status": "busy", "reason": reason, "scope": scope, **extra, "holders": _seen(others, caller, fleet.state._boards), "wait_on": scope, "stale_inputs": self.stale_inputs(deps, board=board)}

    def _effective_policy(self, scope: str, board: str | None) -> dict[str, Any]:
        """The nearest policy on the scope or a parent rules. A stricter policy below the scope lifts `floor`: whoever takes src takes src/locked too."""
        hits = [pol for (pb, ps), pol in self.policies.items() if pb == board and _hits(ps, scope)]
        over = [p for p in hits if len(_plain(p["scope"])) <= len(_plain(scope))]
        best = max(over, key=lambda p: len(p["scope"]), default=None) or {"scope": scope, "board": board, "mode": "advisory", "capacity": 1, "default_ttl_ms": DEFAULT_TTL_MS}
        return {**best, "floor": max([best["mode"], *(p["mode"] for p in hits if p not in over)], key=_STRICT.index)}

    def active(self, scope: str | None = None, *, board: str | None = None, now_ms: int | None = None, space: str | None = None) -> list[dict[str, Any]]:
        t = _now_ms(now_ms)
        out = []
        here = self.one.get(space or "", space)
        for g in self.grants.values():
            if g["released_seq"] is not None or g["expires_ms"] <= t:
                continue
            if board is not None and g["board"] != board:
                continue
            if space is not None and self.one.get(g["space"], g["space"]) not in (None, here):
                continue
            if scope is None or _hits(g["scope"], scope, tails=space is None or g["space"] is None):
                out.append(dict(g))
        out.sort(key=lambda r: r["fence"])
        return out

    def has_place(self, scope: str, agent: str, live: list[dict[str, Any]], board: str | None = None, *, members: dict[str, str]) -> bool:
        """May this agent join the quota that holds the scope now? The same count `acquire` makes, so a waiter wakes when a claim would pass:
        a holder on another machine takes no place here. `members` names the machine of each seat that is not on this one."""
        quota, live = self._in_quota(scope, live), [g for g in live if members.get(g["holder"]) == members.get(agent)]
        if quota and not live:
            return True  # every holder is on another machine, and one of them holds a quota
        pol, modes = self._effective_policy(scope, board), {g["mode"] for g in live}
        if "exclusive" in (pol["floor"], *modes) or not (pol["floor"] == "quota" or self._in_quota(scope, live)):
            return False
        cap, placed = self._places(scope, live, pol)
        return any(g["holder"] == agent for g in live) or len(placed) < cap

    @staticmethod
    def _in_quota(scope: str, grants: list[dict[str, Any]]) -> bool:
        """A quota grant is on this scope or on a folder around it. One on a file inside the scope meets a claim on the scope
        and leaves it plain: or one quota file would turn a claim on its folder, and then every claim under that, into a quota."""
        return any(g["mode"] == "quota" and not _within(g["scope"], scope) for g in grants)

    @staticmethod
    def _places(scope: str, live: list[dict[str, Any]], pol: dict[str, Any], asked: int | None = None) -> tuple[int, set[str]]:
        """A quota's size and who has a place in it. A policy sets the size. With none it is the smallest that any quota grant
        meeting the scope carries, also one inside it, so a quota on a folder cannot overfill a quota on a file in it. A place
        is held by each holder of a quota grant and of any grant on this very scope. A plain claim on a folder around the
        scope or on a file inside it is told as an overlap and holds no place."""
        sizes = [g["capacity"] for g in live if g["mode"] == "quota" and g.get("capacity")]
        cap = pol["capacity"] if pol["mode"] == "quota" else min([*sizes, *([asked] if asked else [])], default=1)
        return cap, {g["holder"] for g in live if g["mode"] == "quota" or not (_within(g["scope"], scope) or _within(scope, g["scope"]))}

    def stale_inputs(self, depends_on: dict[str, str], *, board: str | None = None) -> list[dict[str, Any]]:
        stale = []
        for dep_scope, expected in depends_on.items():
            cur = self.etags.get((board, dep_scope))
            if cur is not None and cur["etag"] != expected:
                stale.append({"scope": dep_scope, "expected": expected, "current": cur["etag"], "by": cur["holder"], "seq": cur["seq"]})
        return stale

    def set_policy(self, fleet: Any, caller: Caller, scope: str, *, mode: str = "advisory", capacity: int = 1, default_ttl_ms: int = DEFAULT_TTL_MS, board: str | None = None) -> dict[str, Any]:
        require(caller.may("steer"), "resource policy requires steer right")
        sc = _clean_scope(scope)
        require(mode in RESOURCE_MODES, f"invalid resource mode {mode!r}")
        require(type(capacity) is int and capacity >= 1, "capacity must be an integer >= 1")
        require(type(default_ttl_ms) is int and 100 <= default_ttl_ms <= MAX_TTL_MS, f"default_ttl_ms must be between 100 and {MAX_TTL_MS}")
        bname = clean_board(board)
        check_board_access(caller, bname, fleet.state._boards)
        body = {"scope": sc, "board": bname, "mode": mode, "capacity": capacity, "default_ttl_ms": default_ttl_ms}
        fleet._append("resource.policy", body, agent=caller.agent)
        return dict(self.policies[(bname, sc)])

    def acquire(self, fleet: Any, caller: Caller, scope: str, *, mode: str | None = None, capacity: int | None = None, ttl_ms: int | None = None, request_id: str | None = None, board: str | None = None, depends_on: dict[str, str] | None = None, note: str = "", meta: dict[str, Any] | None = None, space: str | None = None, now_ms: int | None = None, sub: str | None = None) -> dict[str, Any]:
        """`sub` names one editor under the seat (a child agent): two subs of one holder still conflict.
        `space` names the tree a scope lives in (one repo). Grants in two spaces meet only when `one` joins them; a grant with none meets all."""
        sc = _clean_scope(scope)
        bname = clean_board(board)
        check_board_access(caller, bname, fleet.state._boards)
        require(request_id is None or valid_key(request_id), "invalid request_id")
        deps = dict(depends_on or {})
        require(all(isinstance(k, str) and isinstance(v, str) and k and v for k, v in deps.items()), "depends_on must map non-empty strings to non-empty etag strings")
        require(meta is None or (isinstance(meta, dict) and len(check_json(meta)) <= 2048), "meta must be a JSON object up to 2048 bytes")
        require(space is None or (isinstance(space, str) and 0 < len(space) <= 128), "space must be a string up to 128 chars")
        require(sub is None or valid_key(sub), "sub must be a string up to 256 chars")
        pol = self._effective_policy(sc, bname)
        require(mode is None or mode in RESOURCE_MODES, f"invalid resource mode {mode!r}")
        eff_mode = max(mode or pol["floor"], pol["floor"], key=_STRICT.index)  # the policy is a floor: a caller may ask for stricter, never looser
        eff_ttl = pol["default_ttl_ms"] if ttl_ms is None else int(ttl_ms)
        require(100 <= eff_ttl <= MAX_TTL_MS, f"ttl_ms must be between 100 and {MAX_TTL_MS} (24 h)")
        t = _now_ms(now_ms)
        if request_id is not None and (prev_id := self.by_request.get((caller.agent, sub, request_id))):
            prev = self.grants[prev_id]
            if prev["released_seq"] is None and prev["expires_ms"] > t:  # once that grant is gone the id is free again
                require(_plain(prev["scope"]) == _plain(sc) and prev["board"] == bname and prev["space"] == space, f"request_id {request_id!r} holds {prev['scope']!r}. Use a new request_id for another scope")
                return {"status": "granted", "idempotent": True, "grant": dict(prev), "overlaps": [], "stale_inputs": self.stale_inputs(deps, board=bname)}
        live = self.active(sc, now_ms=t, space=space)  # every board: a file is one file whichever board claims it
        others = [g for g in live if (g["holder"], g.get("sub")) != (caller.agent, sub)]
        ms = getattr(fleet.state, "members", {})
        stops = [g for g in others if ms.get(g["holder"]) == ms.get(caller.agent)]  # across machines a claim warns and never stops, either way
        if eff_mode == "advisory" and self._in_quota(sc, stops):
            eff_mode = "quota"  # a plain claim on a quota scope, or under a quota folder, takes a place in it
        if eff_mode == "exclusive" or any(g["mode"] == "exclusive" for g in stops):
            if stops:
                return self._busy(fleet, caller, sc, bname, "exclusive conflict", stops, deps)
        cap = None
        require(capacity is None or (type(capacity) is int and capacity >= 1), "capacity must be an integer >= 1")
        if eff_mode == "quota":  # a quota policy sets the size; with none, the first holder does, and a later caller can only ask for less
            here = [g for g in live if ms.get(g["holder"]) == ms.get(caller.agent)]  # a holder on another machine takes no place from this one, and its quota sets no size here
            cap, placed = self._places(sc, here, pol, capacity)
            if len(placed) >= cap and not any(g["holder"] == caller.agent for g in here):
                return self._busy(fleet, caller, sc, bname, f"quota ({cap}) full", [g for g in stops if g["holder"] in placed], deps, capacity=cap)
        gid = hashlib.sha256(f"{fleet.state.salt}:{fleet.log.seq + 1}:{caller.agent}:{bname}:{sc}:{request_id}".encode()).hexdigest()[:16]
        body = {"id": gid, "op": "acquire", "scope": sc, "board": bname, "mode": eff_mode, "capacity": cap, "holder": caller.agent, "seat": caller.seat, "expires_ms": t + eff_ttl, "ttl_ms": eff_ttl, "request_id": request_id, "depends_on": deps, "note": str(note)[:256], "meta": dict(meta or {}), "space": space, **({"sub": sub} if sub else {})}
        ev = fleet._append("resource.tx", body, agent=caller.agent)
        return {"status": "granted", "idempotent": False, "grant": dict(self.grants[gid]), "overlaps": _seen(others, caller, fleet.state._boards), "stale_inputs": self.stale_inputs(deps, board=bname), "seq": ev["seq"]}

    def renew(self, fleet: Any, caller: Caller, grant_id: str, *, ttl_ms: int = DEFAULT_TTL_MS, now_ms: int | None = None, also: Iterable[str] = (), meta: dict[str, Any] | None = None) -> dict[str, Any]:
        """Push the expiry out. `also` renews more grants in the same log line. `meta` updates keys on this one. A lapsed or released grant is refused."""
        ttl_ms = DEFAULT_TTL_MS if ttl_ms is None else ttl_ms  # the MCP schema lets a caller send null
        require(100 <= int(ttl_ms) <= MAX_TTL_MS, f"ttl_ms must be between 100 and {MAX_TTL_MS} (24 h)")
        require(meta is None or (isinstance(meta, dict) and len(check_json(meta)) <= 2048), "meta must be a JSON object up to 2048 bytes")
        t, ids = _now_ms(now_ms), list(dict.fromkeys([grant_id, *also]))
        for gid in ids:
            g = self.grants.get(gid)
            require(g is not None and (caller.may("steer") or g["holder"] == caller.agent), NOT_YOURS)
            require(g["released_seq"] is None, "grant is already released")  # type: ignore[index]
            require(g["expires_ms"] > t, "grant has expired; acquire it again")  # type: ignore[index]
        fleet._append("resource.tx", {"id": grant_id, "op": "renew", "expires_ms": t + int(ttl_ms), "ttl_ms": int(ttl_ms), **({"also": ids[1:]} if ids[1:] else {}), **({"meta": dict(meta)} if meta else {})}, agent=caller.agent)
        return _seen([dict(self.grants[grant_id])], caller, fleet.state._boards)[0]

    def expire(self, fleet: Any, caller: Caller, grant_id: str, *, now_ms: int | None = None) -> dict[str, Any]:
        """End a grant now without releasing it: it stays on record as lapsed, for a hand-over."""
        g = self.grants.get(grant_id)
        require(g is not None and (caller.may("steer") or g["holder"] == caller.agent), NOT_YOURS)
        t = _now_ms(now_ms)
        if g["released_seq"] is None and g["expires_ms"] > t:  # type: ignore[index]
            fleet._append("resource.tx", {"id": grant_id, "op": "expire", "expires_ms": t}, agent=caller.agent)
        return _seen([dict(self.grants[grant_id])], caller, fleet.state._boards)[0]

    def release(self, fleet: Any, caller: Caller, grant_id: str, *, etag: str | None = None, produces: Iterable[str] = (), note: str = "", finished: bool = False) -> dict[str, Any]:
        """`finished`: the seat let go of the scope, and no new grant of its own replaces this one. Inputs that others moved under it go in the same log line."""
        g = self.grants.get(grant_id)
        require(g is not None and (caller.may("steer") or g["holder"] == caller.agent), NOT_YOURS)
        prod = [_clean_scope(p) for p in produces]
        require(etag is None or (isinstance(etag, str) and 0 < len(etag) <= 256), "invalid etag")
        moved: list[dict[str, Any]] = []
        if g["released_seq"] is None:  # type: ignore[index]
            moved = [i for i in self.stale_inputs(g["depends_on"], board=g["board"]) if i["by"] != g["holder"]] if finished else []  # type: ignore[index]
            fleet._append("resource.tx", {"id": grant_id, "op": "release", "etag": etag, "produces": prod, "note": str(note)[:256], **({"stale_inputs": moved} if moved else {})}, agent=caller.agent)
        return {**_seen([dict(self.grants[grant_id])], caller, fleet.state._boards)[0], **({"stale_inputs": moved} if moved else {})}

    def fold(self, ev: dict[str, Any]) -> None:
        kind, body, seq = ev["kind"], ev["body"], ev["seq"]
        if kind == "resource.policy":
            rec = {"scope": body["scope"], "board": body.get("board"), "mode": body["mode"], "capacity": int(body.get("capacity", 1)), "default_ttl_ms": int(body.get("default_ttl_ms", DEFAULT_TTL_MS)), "seq": seq}
            self.policies[(rec["board"], rec["scope"])] = rec
            return
        op, gid = body["op"], body["id"]
        if op == "refuse":  # nothing was granted: `id` is the grant that was in the way
            self.refused.add((body["holder"], gid))
        elif op == "acquire":
            # The grant starts on the clock that set its expiry. The log can arrive later.
            start = int(body["expires_ms"]) - int(body["ttl_ms"]) if body.get("ttl_ms") else _iso_to_ms(ev["t"])
            g = self.grants[gid] = {"id": gid, "scope": body["scope"], "board": body.get("board"), "mode": body["mode"], "capacity": body.get("capacity"), "holder": body["holder"], "seat": body.get("seat"), "fence": seq, "expires_ms": int(body["expires_ms"]), "request_id": body.get("request_id"), "depends_on": dict(body.get("depends_on", {})), "note": body.get("note", ""), "meta": dict(body.get("meta") or {}), "space": body.get("space"), "sub": body.get("sub"), "ttl_ms": int(body.get("ttl_ms") or DEFAULT_TTL_MS), "released_seq": None, "etag": None, "produces": [], "acquired_t": ev["t"], "acquired_ms": start}
            if g["request_id"]:
                self.by_request[(g["holder"], g["sub"], g["request_id"])] = gid
        elif op == "renew":
            for g in filter(None, map(self.grants.get, [gid, *body.get("also", ())])):
                g["expires_ms"], g["ttl_ms"] = max(g["expires_ms"], int(body["expires_ms"])), int(body.get("ttl_ms") or g["ttl_ms"])
            if body.get("meta") and gid in self.grants:
                self.grants[gid]["meta"] = {**self.grants[gid]["meta"], **body["meta"]}
        elif op == "expire" and (g := self.grants.get(gid)):
            g["expires_ms"] = min(g["expires_ms"], int(body["expires_ms"]))
        elif op == "release" and (g := self.grants.get(gid)):
            g["released_seq"], g["etag"], g["produces"] = seq, body.get("etag"), list(body.get("produces", ()))
            if body.get("note"):
                g["note"] = body["note"]
            if body.get("etag"):
                for sc in [g["scope"], *g["produces"]]:
                    self.etags[(g["board"], sc)] = {"etag": body["etag"], "holder": g["holder"], "seq": seq, "grant_id": gid}

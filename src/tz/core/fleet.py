"""Fleet kernel: deterministic `State` fold, hard security walls, door `call`/`peek`, and 6+5+6 API."""
from __future__ import annotations
import os, secrets, threading, time
from contextlib import contextmanager
from contextvars import ContextVar
from types import SimpleNamespace
from typing import Any, Callable, Iterable, Iterator
from . import keys
from .claims import ClaimStore, check_board_access, clean_board
from .log import MARK_EVERY, Log, follow_log, read_log
from .messages import MessageStore
from .resources import DEFAULT_TTL_MS, ResourceStore, _seen
from .search import SearchIndex
from .seats import Seat, SeatStore, token_hash
from .sync import Rules, StandingRules, UsageStore, build_agents, build_brief, build_news, build_room, source_hash, stamp
from .tasks import TaskStore
from .types import SYSTEM, SYSTEM_NAMES, DEFAULT_LIMITS, FINAL_STATUSES, NOT_YOURS, PROGRAM_CALLER, RIGHTS, WAIT_MODES, Caller, Refused, check_json, make_address, parse_address, require, valid_name
from .values import ValueStore, is_ref
QUIET_BEAT_S = 300.0  # a seat that only reads still writes one call record this often, so its last act and a count of its calls survive a restart
QUIET_TOOLS = frozenset(("find", "read", "tasks", "agents", "resources", "recv", "room", "wait", "wait_resource"))  # only reads may go unwritten; every act keeps its call record

_WRITER: ContextVar[tuple[str, str] | None] = ContextVar("tz_writer", default=None)

@contextmanager
def writing(agent: str | None, session: str | None) -> Iterator[None]:
    """Every record `agent` writes inside carries `session`, the harness session that asked for it. A record the program or another seat writes meanwhile does not."""
    mark = _WRITER.set((agent, session) if agent and session else None)
    try: yield
    finally: _WRITER.reset(mark)

def _spec(name: str, desc: str, props: dict[str, Any] | None = None, req: tuple[str, ...] = ()) -> dict[str, Any]: return {"name": name, "description": desc, "schema": {"type": "object", "properties": props or {}, **({"required": list(req)} if req else {})}}

_S, _SN, _I, _N, _B, _SL = {"type": "string"}, {"type": ["string", "null"]}, {"type": "integer"}, {"type": "number"}, {"type": "boolean"}, {"type": "array", "items": {"type": "string"}}
_TOOL_SPECS: tuple[dict[str, Any], ...] = tuple(_spec(*row) for row in (
    ("spawn", "Add a task or hand over an open keyed task.", {"objective": {}, "needs": _SL, "needs_any": _SL, "agent": _SN, "key": _SN, "about": _SL, "named": _B, "protect": _B}, ("objective",)),
    ("wait", "Wait for tasks or ask messages.", {"items": _SL, "mode": {"type": "string", "enum": list(WAIT_MODES)}, "k": _I, "timeout": {"type": ["number", "null"]}}, ("items",)),
    ("cancel", "Cancel an open task, message, or withdraw a claim.", {"item": _S}, ("item",)), ("recv", "Receive unread message(s).", {"board": _SN, "wait": _N, "all": _B, "limit": _I}),
    ("send", "Send a message. For direct asks record_ask also creates a numbered question and returns {key,claim,message}.", {"to": _S, "body": {}, "record_ask": _B, "re": _SN, "ask": _B, "wake": _B, "key": _SN, "expires": {"type": ["number", "null"]}, "notice": _B, "thread": _SN}, ("to", "body")),
    ("publish", "Publish or replace a keyed/CAS claim. create_only refuses an active key.", {"claim": {"type": "object"}, "create_only": _B, "board": _SN, "key": _SN, "about": _SL, "if_seq": {"type": ["integer", "null"]}}, ("claim",)),
    ("tasks", "List compact task rows.", {"all": _B, "agent": _SN, "status": _SN}), ("agents", "List per-agent sync and health rows (active/idle by default; all=true includes gone).", {"all": _B}),
    ("find", "Search records. active_public=true selects the active unboarded claim for an exact key before limiting results.", {"active_public": _B, "query": _SN, "kind": _SN, "key": _SN, "about": {}, "agent": _SN, "status": _SN, "since": _I, "limit": _I, "all": _B}),
    ("read", "Read an item or slice a stashed value blob.", {"address": _S, "offset": _I, "limit": _I}, ("address",)), ("room", "Inspect fleet token spend and delivery stats."),
    ("handoff", "Pass your running task or steer a ready offer. Recover exited holders with steer and if_gone_seq.", {"task": _S, "agent": _S, "if_seq": _I, "if_gone_seq": _I, "attempt": _I}, ("task", "agent", "if_seq")),
    ("take", "Claim the next ready task or specify task and if_seq together for an exact offer. Returns the attempt; inputs pins record revisions the finish must still match. Inputs an earlier attempt pinned are pinned again at their current revisions.", {"task": _S, "if_seq": _I, "inputs": {"type": "object"}}), ("fail", "Mark the current or specified task failed.", {"note": {}, "task": _SN, "if_seq": _I, "attempt": _I}, ("note",)),
    ("note", "Update task status and live read/write footprints.", {"text": {}, "task": _SN, "reads": _SL, "writes": _SL, "sha": _SN, "if_seq": _I, "footprint_only": _B, "inputs": {"type": "object"}, "attempt": _I}, ("text",)),
    ("finish", "Complete the current or specified task. attempt fences a stale worker; inputs must match current revisions; a repeated request returns the saved result.", {"result": {}, "task": _SN, "artifacts": _SL, "sha": _SN, "if_seq": _I, "if_current": _S, "inputs": {"type": "object"}, "request": _SN, "attempt": _I}, ("result",)),
    ("resource_policy", "Set the mode, capacity and default TTL for a scope prefix (steer right).", {"scope": _S, "mode": _S, "capacity": _I, "default_ttl_ms": _I, "board": _SN}, ("scope",)),
    ("acquire_resource", "Take a TTL grant on a scope: advisory, exclusive or quota.", {"scope": _S, "mode": _SN, "capacity": {"type": ["integer", "null"]}, "ttl_ms": {"type": ["integer", "null"]}, "request_id": _SN, "board": _SN, "depends_on": {"type": ["object", "null"]}, "note": _S, "sub": _SN}, ("scope",)),
    ("renew_resource", "Push out the expiry of a live grant.", {"grant_id": _S, "ttl_ms": {"type": ["integer", "null"]}}, ("grant_id",)),
    ("release_resource", "Release a grant. An etag names the version left behind; produces lists other scopes it sets.", {"grant_id": _S, "etag": _SN, "produces": _SL, "note": _S}, ("grant_id",)),
    ("resources", "List live grants.", {"scope": _SN, "board": _SN}),
    ("leave", "Close yourself, or with the steer right another agent whose session is over. Asks it owes go back to the asker and asks it sent are cancelled. Its next call opens it again.", {"agent": _SN, "why": _SN}),
    ("wait_resource", "Wait until no other agent holds a scope, or a quota has a free place. alone=true waits until every other holder has left a quota too.", {"scope": _S, "board": _SN, "timeout": {"type": ["number", "null"]}, "alone": _B}, ("scope",)),
))
_SCORE_SPEC = _spec("score", "Run the fleet evaluator and return the score.")

_WHO = {"task.add": ("space",), "resource.tx": ("holder",), "msg": ("to", "target")}  # where a pre-2.1 log names the program "coach"

class State:
    def __init__(self, fleet_name: str) -> None:
        self.fleet_name, self.seq, self.opened, self.closed, self.score_enabled, self.bad = fleet_name, 0, False, False, False, 0
        self.salt, self.rules_hash, self.harness, self.evaluator_hash, self.captains = "", "", None, None, frozenset()
        self._rights, self._boards, self._active_rules, self.limits, self.value_refs = {}, {}, None, dict(DEFAULT_LIMITS), {}
        self.heard: dict[str, str] = {}  # agent -> time of its last event of any kind, so the fleet can tell who went quiet
        self.search, self.seats = SearchIndex(fleet_name), SeatStore(fleet_name)
        self.tasks, self.claims = TaskStore(fleet_name, self.seats, self.search), ClaimStore(fleet_name, self.seats, self.search)
        self.messages, self.usage, self.resources = MessageStore(fleet_name, self.seats, self.tasks, self.search), UsageStore(fleet_name, self.search), ResourceStore(fleet_name)
        self.members: dict[str, str] = {}  # seat of an invited machine -> the machine, from the program's member/<seat> records: their words are data, never direction
        self.messages.members = self.members

    def rights(self, agent: str, role: str | None = None) -> frozenset[str]:
        r = role if role is not None else self.seats.agents.get(agent, {}).get("role")
        return frozenset((set(RIGHTS) if agent in self.captains else set()) | self._rights.get(agent, frozenset()) | (self._rights.get(r, frozenset()) if r else frozenset()))

    def agents(self) -> list[str]: return list(self.seats.agents)
    def boards(self) -> dict[str, frozenset[str]]: return dict(self._boards)
    @classmethod
    def from_log(cls, fleet_name: str, path: str) -> State: return cls.from_events(fleet_name, read_log(path)[0])
    @classmethod
    def from_events(cls, fleet_name: str, events: Iterable[dict[str, Any]]) -> State:
        st = cls(fleet_name)
        for ev in events:  # replay skips and counts a malformed event instead of refusing to open
            try: st.fold(ev)
            except (KeyError, TypeError, ValueError, AttributeError): st.bad += 1
        return st

    def fold(self, ev: dict[str, Any]) -> None:
        who = () if ev["kind"] == "msg" and ev["body"].get("target_kind") != "agent" else _WHO.get(ev["kind"], ())  # a role may be named coach: only a seat name is read as the program
        if "coach" in (ev.get("agent"), *(ev["body"].get(k) for k in who)):
            ev = ev | {"agent": SYSTEM if ev.get("agent") == "coach" else ev.get("agent"), "body": {k: SYSTEM if k in who and v == "coach" else v for k, v in ev["body"].items()}}
        kind, body, self.seq, owner = ev["kind"], ev["body"], ev["seq"], None
        if isinstance(a := ev.get("agent"), str) and kind != "worker.lost" and not (kind == "seat.gone" and body.get("by") not in (None, a)):  # a captain closing a seat is not that seat acting, nor is the daemon noting its driver went silent
            self.heard[a] = ev["t"]
        if kind == "fleet.open":
            self.opened, self.salt, self.harness, self.score_enabled, self.evaluator_hash = True, body["salt"], body.get("harness"), bool(body.get("score")), body.get("evaluator_hash")
            self.captains, self._rights, self._boards = frozenset(body.get("captains", body.get("admins", ()))), {k: frozenset(v) for k, v in body.get("rights", {}).items()}, {k: frozenset(v) for k, v in body.get("boards", {}).items()}
            self.limits, self.rules_hash = dict(DEFAULT_LIMITS) | dict(body.get("limits", {})), body.get("rules_hash", "")
        else:
            self.closed = kind == "fleet.close"
            if kind == "rules" or kind.startswith("seat.") or kind == "call":
                self.rules_hash = body.get("hash", self.rules_hash) if kind == "rules" else self.rules_hash
                self.seats.fold(ev)
                if kind == "call":
                    s = self.seats.seats[body["seat"]]
                    self.messages.advance_inbox_mark(s["agent"], {b for b, m in self._boards.items() if s["agent"] in m or (s["role"] and s["role"] in m)})
            elif kind.startswith("task.") or kind in ("claim", "msg") or kind.startswith("msg."):
                (self.tasks if kind.startswith("task.") else (self.claims if kind == "claim" else self.messages)).fold(ev)
                owner = make_address(self.fleet_name, "task", body["id"] if kind == "task.add" else ev["task"]) if kind.startswith("task.") else (make_address(self.fleet_name, kind, body["id"]) if kind in ("claim", "msg") else None)
                if kind == "claim" and ev.get("agent") == SYSTEM and str(body.get("key")).startswith("member/") and isinstance(body.get("body"), str):
                    self.members[body["key"][7:]] = body["body"]
                if owner and kind in ("claim", "msg") and isinstance(ev.get("trace"), str):  # only where there is one, so a reader of older records sees what it always saw
                    for rec in ((self.claims.claims if kind == "claim" else self.messages.messages)[body["id"]], self.search.docs.get(owner)):
                        if rec is not None: rec["session"] = ev["trace"]
            elif kind in ("usage", "landed", "transcript", "commit", "check.run"):
                self.usage.fold(ev)
            elif kind in ("resource.policy", "resource.tx"):
                self.resources.fold(ev)
        for v in (body.values() if owner else ()):
            self.value_refs.setdefault(v["sha"], set()).add(owner) if is_ref(v) and isinstance(v.get("sha"), str) else None  # type: ignore[arg-type]

    def _key(self) -> tuple[Any, ...]:
        return (self.fleet_name, self.seq, self.opened, self.closed, self.salt, self.harness, self.score_enabled, self.evaluator_hash, self.captains, self._rights, self._boards, self.limits, self.rules_hash, self.value_refs, self.seats.seq_id, self.seats.seats, self.seats.agents, self.seats.roles, self.tasks.seq_id, self.tasks.tasks, self.tasks.requests, list(self.tasks.open_ids), self.tasks.active_writes, self.tasks.collisions, self.claims.claims, self.claims.by_board_key, sorted(self.claims.active_contracts), self.messages.seq_id, self.messages.messages, self.messages.open_asks, self.usage.totals, self.usage.by_agent, self.usage.transcripts, self.usage.commits, self.usage.checks, self.resources.policies, self.resources.grants, self.resources.etags)

    def __eq__(self, other: object) -> bool: return isinstance(other, State) and self._key() == other._key()

class Fleet:
    def __init__(self, name: str, harness: str | None = None, evaluator: Callable[[Any], Any] | None = None, score: bool = False, captains: Iterable[str] = (), rights: dict[str, Iterable[str]] | None = None, boards: dict[str, Iterable[str]] | None = None, seed: Iterable[dict[str, Any]] = (), home: str | None = None, limits: dict[str, int | None] | None = None, rules: Rules | None = None, admins: Iterable[str] = ()) -> None:
        require(valid_name(name), f"invalid fleet name {name!r}")
        self.name, base = name, (home or os.environ.get("TZ_FLEET_HOME") or os.environ.get("TZ_HOME"))
        root = os.path.abspath(os.path.expanduser(base)) if base else os.path.abspath(os.path.join(os.path.expanduser(os.environ.get("XDG_STATE_HOME") or "~/.local/state"), "thinkzero", "fleets"))
        self.folder = self.home_dir = os.path.join(root, name)
        self.log, self.values = Log(os.path.join(self.folder, "log.jsonl")), ValueStore(name, self.folder)
        self.path, self.state, self.log.lines = self.log.path, State.from_events(name, self.log.lines), []
        self._lock = threading.RLock()
        self._cond, self._evaluator, self._rules = threading.Condition(self._lock), evaluator, (rules if rules is not None else StandingRules())
        self.state._active_rules, self._guards, self._gdepth, self._gqueue = self._rules, [], 0, []
        self._quiet: dict[str, dict[str, Any]] = {}  # seat id -> when its last call record was written and the calls left out since, in order
        self.member_check: Callable[[str, str, dict[str, Any]], str | None] | None = None  # set by a hub: (agent, tool or "$record", args) -> why a member machine's seat may not, else None
        try:
            adms, rmap, bmap = sorted({str(c) for c in (*captains, *admins)}), {str(w): sorted({str(r) for r in rs}) for w, rs in (rights or {}).items()}, {}
            require(all(r in RIGHTS for rs in rmap.values() for r in rs), "invalid right name")
            for k, ms in (boards or {}).items():
                require(bool(bn := clean_board(k)) and valid_name(bn), f"invalid board name {k!r}")
                bmap[bn] = sorted({str(m) for m in ms})  # type: ignore[index]
            r_hash = stamp(self._rules)
            if not self.state.opened:
                self._append("fleet.open", {"harness": harness, "score": bool(score), "evaluator_hash": source_hash(evaluator) if evaluator else None, "captains": adms, "rights": rmap, "boards": bmap, "limits": dict(DEFAULT_LIMITS) | dict(limits or {}), "rules_hash": r_hash, "salt": secrets.token_hex(16)}, agent=SYSTEM)
                for item in (it for it in seed if isinstance(it, dict) and ("kind" in it or "objective" in it)):
                    self.publish(item) if "kind" in item else self.spawn(**item)
            else:
                require((boards is None or {k: frozenset(v) for k, v in bmap.items()} == self.state._boards) and (rights is None or {k: frozenset(v) for k, v in rmap.items()} == self.state._rights) and (not adms or frozenset(adms) == self.state.captains), "reopen options conflict with fleet.open")
                if rules is not None and r_hash != self.state.rules_hash:
                    self.use(self._rules)
        except BaseException:
            self.log.close()
            raise

    @property
    def seq(self) -> int: return self.state.seq
    def head(self) -> tuple[int, str]:
        """`(seq, hash)`: the hash names every record up to seq. Two readers with the same pair saw the same history."""
        with self._lock: return self.log.seq, self.log.chain.head.hex()
    def __enter__(self) -> Fleet: return self
    def __exit__(self, *exc: object) -> None: self.close()

    def close(self) -> None:
        with self._lock:
            if self.log._fd is not None:
                self._append("fleet.close", {}, agent=SYSTEM)
                self.log.close()
            self._cond.notify_all()

    def _append(self, kind: str, body: dict[str, Any], *, agent: str | None = None, task: str | None = None, trace: str | None = None) -> dict[str, Any]:
        if trace is None and (w := _WRITER.get()) and w[0] == agent:
            trace = w[1]
        with self._lock:
            require(self.log._fd is not None, "fleet is closed")
            self._no_keys((body, agent, task, trace))
            ev = self.log.append(self.log.make(self.name, kind, body, agent=agent, task=task, trace=trace))
            self.state.fold(ev)
            if self.log.seq - self.log.chain.marked >= MARK_EVERY and kind != "fleet.close":
                self.state.fold(self.log.mark(self.name))
            self._cond.notify_all()
            if self._guards:
                self._gqueue.append(ev)
                if not self._gdepth:
                    self._gdepth = 1
                    try:
                        while self._gqueue:
                            for fn in (cur := self._gqueue.pop(0), list(self._guards))[1]:
                                fn(self, cur)
                    finally:
                        self._gdepth = 0
            return ev

    def _no_keys(self, value: object) -> None:
        keys.refuse(value, lambda i: (None, keys.ALLOW + i) in self.state.claims.by_board_key)

    def _stash(self, value: object, caller: Caller) -> object:
        self._no_keys(value)  # a big value goes to its own file first
        stashed, meta = self.values.stash(value, int(self.state.limits.get("value") or DEFAULT_LIMITS["value"]), self.state.limits.get("body"))
        if meta is not None:
            self._append("fleet.value", meta, agent=caller.agent)
        return stashed

    def _resolve_seat(self, token: str, *, reopen: bool = False, shut_ok: bool = False) -> tuple[dict[str, Any], Caller]:
        require(self.log._fd is not None, "fleet is closed")
        require(isinstance(token, str) and bool(sid := self.state.seats.by_token_hash.get(token_hash(token))), "invalid connection token")
        s = self.state.seats.seats[sid]  # type: ignore[index]
        if reopen and s["phase"] == "gone" and s.get("closed"):  # closed on purpose and calling again: it joins again as the same seat. A connection the daemon gave up on stays gone
            self._append("seat.join", {"seat": sid, "agent": s["agent"], "role": s["role"], "token_hash": s["token_hash"], **({"harness": s["harness"]} if s["harness"] else {}), "reopen": True}, agent=s["agent"])
        require(s["phase"] != "gone" or (shut_ok and bool(s.get("closed"))), f"connection {sid} is gone")
        return s, Caller(s["agent"], seat=sid, role=s["role"], program=False, rights=self.state.rights(s["agent"], s["role"]))

    def _sees(self, caller: Caller, address: str) -> bool:
        if not (p := parse_address(self.name, address)):
            return False
        kind, iid = p
        if kind == "claim":
            return bool(c := self.state.claims.claims.get(iid)) and (c["board"] is None or caller.program or caller.agent in (m := self.state._boards.get(c["board"], frozenset())) or caller.role in m) and self._rules.sees_item(caller, address, self.state)
        if kind == "msg":
            if not (m := self.state.messages.messages.get(iid)):
                return False
            if caller.program or m["from"] == caller.agent:
                return True
            tk, tgt = m["target_kind"], m["target"]
            if tk in ("board", "task"):
                return (caller.agent in (mem := self.state._boards.get(tgt, frozenset())) or caller.role in mem) if tk == "board" else (bool(t := self.state.tasks.tasks.get(tgt)) and caller.agent in (t["holder"], t["agent"], t["creator"]))
            return caller.role == tgt if tk == "role" else (caller.agent == tgt or (tk == "name" and caller.role == tgt and tgt not in self.state.seats.agents))
        if kind == "task":
            if not (t := self.state.tasks.tasks.get(iid)):
                return False
            if caller.program or caller.may("view") or caller.agent in (t["agent"], t["holder"], t["creator"]) or (t["holder"] is None and t["agent"] in (None, caller.role)):
                return True
            owner = t["holder"] or t["agent"]
            return not any(owner in mem and caller.agent not in mem and caller.role not in mem for mem in self.state._boards.values()) and self._rules.sees_item(caller, address, self.state)
        if kind == "value":
            return caller.program or any(self._sees(caller, o) for o in self.state.value_refs.get(iid, ()))
        if kind in ("commit", "check"):
            return bool(rec := (self.state.usage.commits if kind == "commit" else self.state.usage.checks).get(iid)) and (caller.program or caller.may("view") or rec["agent"] == caller.agent)
        return kind == "seat" and iid in self.state.seats.seats and (caller.program or caller.may("view") or caller.seat == iid)

    def wait(self, items: Iterable[str], mode: str = "all", k: int = 1, timeout: float | None = None, *, _caller: Caller = PROGRAM_CALLER) -> dict[str, Any]:
        require(not isinstance(items, str) and mode in WAIT_MODES and type(k) is int and k >= 1 and bool(item_list := list(dict.fromkeys(items))), f"invalid wait args mode={mode!r}, k={k!r}")
        with self._lock:
            parsed = []
            for addr in item_list:
                require(bool(p := parse_address(self.name, addr)) and p[0] in ("task", "msg") and self._sees(_caller, addr), NOT_YOURS)
                require(p[0] != "msg" or self.state.messages.messages[p[1]]["ask"], "can only wait on ask=True messages")  # type: ignore[index]
                require(p[0] != "task" or mode not in ("first_pass", "top_k") or _caller.may("steer") or _caller.agent in ((t := self.state.tasks.tasks[p[1]])["creator"], t["holder"], t["agent"]), f"mode={mode} requires permission to cancel sibling tasks")  # type: ignore[index]
                parsed.append((addr, p[0], p[1]))  # type: ignore[index]
            eff_to = timeout if timeout is not None else self.state.limits.get("wait")
            deadline = None if eff_to is None else time.monotonic() + max(0.0, float(eff_to))
            while True:
                done, winners, open_t, open_n, statuses = [], [], [], 0, {}
                for addr, kind, iid in parsed:
                    st = self.state.tasks.tasks[iid]["status"] if kind == "task" else ("answered" if (m := self.state.messages.messages[iid])["answered_by"] else ("cancelled" if m["cancelled"] else "waiting"))
                    is_done, is_win = (st in FINAL_STATUSES, st == "completed") if kind == "task" else (st != "waiting", st == "answered")
                    statuses[addr] = st
                    if is_done:
                        done.append(addr)
                        winners.extend((addr,) if is_win else ())
                    else:
                        open_n += 1
                        open_t.extend(((addr, iid),) if kind == "task" else ())
                if (mode == "all" and len(done) == len(parsed)) or (mode == "any" and done):
                    return {"done": True, "mode": mode, "winners": winners if mode == "all" else done, "cancelled": [], "items": statuses}
                if mode in ("first_pass", "top_k") and len(winners) >= k:
                    [self._append("task.cancel", {"reason": f"wait {mode} satisfied"}, agent=_caller.agent, task=d) for _, c_tid in open_t for d in self.state.tasks.open_descendants(c_tid)]
                    statuses.update({a: "cancelled" for a, _ in open_t})
                    return {"done": True, "mode": mode, "winners": winners[:k], "cancelled": [a for a, _ in open_t], "items": statuses}
                if (mode in ("first_pass", "top_k") and len(winners) + open_n < k) or self.log._fd is None or (deadline is not None and (rem := deadline - time.monotonic()) <= 0):
                    return {"done": False, "mode": mode, "winners": winners, "cancelled": [], "items": statuses}
                self._cond.wait(0.25 if deadline is None else rem)

    def cancel(self, item: str, *, _caller: Caller = PROGRAM_CALLER) -> dict[str, Any]:
        with self._lock:
            if isinstance(item, str) and not parse_address(self.name, item) and (tid_r := self.state.tasks.resolve_id(item, _caller)):
                item = self.state.tasks.tasks[tid_r]["address"]
            require(bool(p := parse_address(self.name, item)) and self._sees(_caller, item) and p[0] in ("task", "msg", "claim"), NOT_YOURS)
            kind, iid = p  # type: ignore[misc]
            if kind == "task":
                require(_caller.may("steer") or _caller.agent in ((t := self.state.tasks.tasks[iid])["creator"], t["holder"], t["agent"]), "only steer, creator, or holder may cancel this task")
                return {"address": item, "cancelled": [self.state.tasks.tasks[d]["address"] for d in self.state.tasks.open_descendants(iid) if self._append("task.cancel", {"reason": "cancelled"}, agent=_caller.agent, task=d)], "status": self.state.tasks.tasks[iid]["status"]}
            if kind == "msg":
                require(_caller.may("steer") or self.state.messages.messages[iid]["from"] == _caller.agent, "only sender or steer may cancel a message")
                if not self.state.messages.messages[iid]["cancelled"]:
                    self._append("msg.cancel", {"id": iid}, agent=_caller.agent)
                m = self.state.messages.messages[iid]
                for c in self._asks(frm=m["from"]):  # no reply will come, so its ask record closes now
                    if m["address"] in c["cites"]:
                        try: self.state.claims.publish(self, _caller, {"kind": "question", "body": None, "replaces": c["address"]}, board=c["board"], key=c["key"])
                        except Refused: pass
                return {"address": item, "status": "cancelled"}
            c = self.state.claims.claims[iid]
            return {"address": item, "status": "withdrawn", "replaced_by": self.publish({"kind": c["kind"], "priority": c["priority"], "replaces": item, "body": None}, board=c["board"], key=c["key"], _caller=_caller)}

    def spawn(self, objective: object, needs: Iterable[str] = (), needs_any: Iterable[str] = (), agent: str | None = None, key: str | None = None, about: Iterable[str] = (), *, named: bool = False, protect: bool = False, or_any: bool = False, _caller: Caller = PROGRAM_CALLER) -> str:
        with self._lock: return self.state.tasks.spawn(self, _caller, objective, needs, needs_any, agent, key, about, named, protect, or_any)
    def send(self, to: str, body: object, re: str | None = None, ask: bool = False, wake: bool = False, key: str | None = None, expires: float | None = None, notice: bool = False, *, record_ask: bool = False, thread: str | None = None, _caller: Caller = PROGRAM_CALLER) -> str | dict[str, str]:
        with self._lock:
            msgs = self.state.messages
            require(type(record_ask) is bool, 'record_ask must be boolean')
            if record_ask:
                require(ask is True and valid_name(to) and to not in SYSTEM_NAMES and isinstance(body, str) and bool(body.strip())
                        and re is None and key is None and expires is None and not notice, 'record_ask requires a plain named text ask')
                require(to in self.state.seats.agents or to not in self.state.seats.roles, 'ask a seat, not a role')
                # Never recycle a number, even after a reply. Include withdrawn and non-question keys.
                prefix = f'ask/{to}/{_caller.agent}-'
                number = 1
                while ((None, f'{prefix}{number}') in self.state.claims.key_last_seq
                       or (None, f'{prefix}{number}') in self.state.tasks.by_key):
                    number += 1
                question = f'{prefix}{number}'
                # A question is not an implicit answer to a reciprocal question.
                addr = msgs.send(self, _caller, to, body, ask=True, wake=wake, notice=True, thread=thread)
                claim = self.publish({'kind': 'question', 'priority': 'high', 'body': body, 'cites': [addr]}, key=question, _caller=_caller)
                return {'key': question, 'message': addr, 'claim': claim}
            asked = [] if ask else [*msgs.owed(_caller.agent), *((msgs.messages[p[1]],) if re and (p := parse_address(self.state.fleet_name, re)) and p[1] in msgs.messages else ())]
            addr = msgs.send(self, _caller, to, body, re, ask, wake, key, expires, bool(notice), thread)
            for q in {q["id"]: q for q in asked if q["answered_by"] == addr}.values():  # the asks this message answered, as the message layer picked them
                left = any(m["from"] == q["from"] for m in msgs.owed(_caller.agent))
                for c in self._asks(_caller.agent, q["from"]):  # its record cites the ask; a record citing nothing closes once that asker is owed nothing
                    if q["address"] in c["cites"] or not (c["cites"] or left):
                        try: self.state.claims.publish(self, _caller, {"kind": "question", "body": None, "replaces": c["address"]}, board=c["board"], key=c["key"])
                        except Refused: pass  # the message is sent either way
            return addr
    def _asks(self, to: str | None = None, frm: str | None = None) -> list[dict[str, Any]]:
        """Open ask records `ask/<to>/<asker>-<n>`, to one seat or any, from one asker or any."""
        return [c for c in self.state.claims.claims.values() if c["active"] and c["kind"] == "question" and len(k := str(c["key"] or "").split("/")) == 3 and k[0] == "ask" and to in (None, k[1]) and frm in (None, k[2].rsplit("-", 1)[0])]
    def recv(self, board: str | None = None, wait: float = 0, all: bool = False, limit: int = 1, *, _caller: Caller = PROGRAM_CALLER, _inbox_cursor: tuple[int, dict[str, int]] | None = None) -> Any:
        with self._lock: return self.state.messages.recv(self, _caller, board, wait, _inbox_cursor, all=all, limit=limit)
    def publish(self, claim: dict[str, Any], board: str | None = None, key: str | None = None, about: Iterable[str] = (), if_seq: int | None = None, *, create_only: bool = False, _caller: Caller = PROGRAM_CALLER) -> str:
        require(type(create_only) is bool, 'create_only must be boolean')
        if create_only:
            require(isinstance(claim, dict) and not claim.get('replaces') and claim.get('body', claim.get('value')) is not None
                    and isinstance(key, str), 'create_only requires a new keyed claim')
            claim = {**claim, 'create_only': True}
        with self._lock: return self.state.claims.publish(self, _caller, claim, board, key, about, if_seq)
    def resource_policy(self, scope: str, *, mode: str = "advisory", capacity: int = 1, default_ttl_ms: int = DEFAULT_TTL_MS, board: str | None = None, _caller: Caller = PROGRAM_CALLER) -> dict[str, Any]:
        with self._lock: return self.state.resources.set_policy(self, _caller, scope, mode=mode, capacity=capacity, default_ttl_ms=default_ttl_ms, board=board)
    def acquire_resource(self, scope: str, *, mode: str | None = None, capacity: int | None = None, ttl_ms: int | None = None, request_id: str | None = None, board: str | None = None, depends_on: dict[str, str] | None = None, note: str = "", meta: dict[str, Any] | None = None, space: str | None = None, now_ms: int | None = None, sub: str | None = None, _caller: Caller = PROGRAM_CALLER) -> dict[str, Any]:
        with self._lock: return self.state.resources.acquire(self, _caller, scope, mode=mode, capacity=capacity, ttl_ms=ttl_ms, request_id=request_id, board=board, depends_on=depends_on, note=note, meta=meta, space=space, now_ms=now_ms, sub=sub)
    def renew_resource(self, grant_id: str, *, ttl_ms: int = DEFAULT_TTL_MS, now_ms: int | None = None, also: Iterable[str] = (), meta: dict[str, Any] | None = None, _caller: Caller = PROGRAM_CALLER) -> dict[str, Any]:
        with self._lock: return self.state.resources.renew(self, _caller, grant_id, ttl_ms=ttl_ms, now_ms=now_ms, also=also, meta=meta)
    def expire_resource(self, grant_id: str, *, now_ms: int | None = None, _caller: Caller = PROGRAM_CALLER) -> dict[str, Any]:
        with self._lock: return self.state.resources.expire(self, _caller, grant_id, now_ms=now_ms)
    def release_resource(self, grant_id: str, *, etag: str | None = None, produces: Iterable[str] = (), note: str = "", finished: bool = False, _caller: Caller = PROGRAM_CALLER) -> dict[str, Any]:
        with self._lock: return self.state.resources.release(self, _caller, grant_id, etag=etag, produces=produces, note=note, finished=finished)
    def resources(self, scope: str | None = None, *, board: str | None = None, now_ms: int | None = None, _caller: Caller = PROGRAM_CALLER) -> list[dict[str, Any]]:
        with self._lock:
            bname = clean_board(board)
            return _seen([g for g in self.state.resources.active(scope, board=bname, now_ms=now_ms) if g["board"] is None or _caller.program or _caller.agent in self.state._boards.get(g["board"], frozenset()) or _caller.role in self.state._boards.get(g["board"], frozenset())], _caller)
    def wait_resource(self, scope: str, *, board: str | None = None, timeout: float | None = None, alone: bool = False, _caller: Caller = PROGRAM_CALLER) -> dict[str, Any]:
        with self._lock:
            bname = clean_board(board)
            check_board_access(_caller, bname, self.state._boards)
            eff_to = timeout if timeout is not None else self.state.limits.get("wait")
            deadline = None if eff_to is None else time.monotonic() + max(0.0, float(eff_to))
            while True:
                now_ms = int(round(time.time() * 1000))
                live = self.state.resources.active(scope, now_ms=now_ms)
                others = [g for g in live if g["holder"] != _caller.agent]
                if not others or (not alone and self.state.resources.has_place(scope, _caller.agent, live, bname, members=self.state.members)):
                    return {"free": True, "scope": scope, "holders": _seen(others, _caller, self.state._boards), "etag": self.state.resources.etags.get((bname, scope))}
                if self.log._fd is None or (deadline is not None and (rem := deadline - time.monotonic()) <= 0):
                    return {"free": False, "scope": scope, "holders": _seen(others, _caller, self.state._boards), "etag": self.state.resources.etags.get((bname, scope))}
                soonest_exp = min(max(0.01, (g["expires_ms"] - now_ms) / 1000.0) for g in others)
                self._cond.wait(min(soonest_exp, 0.25 if deadline is None else rem))
    def agents(self, all: bool = False, *, _caller: Caller = PROGRAM_CALLER) -> list[dict[str, Any]]:
        with self._lock: return build_agents(self.state, _caller, include_gone=all)
    def room(self, *, _caller: Caller = PROGRAM_CALLER) -> dict[str, Any]:
        with self._lock: return build_room(self.state, _caller)

    def tasks(self, all: bool = False, agent: str | None = None, status: str | None = None, *, _caller: Caller = PROGRAM_CALLER) -> list[dict[str, Any]]:
        with self._lock:
            ids = self.state.tasks.tasks if (all or status in FINAL_STATUSES) else self.state.tasks.open_ids
            return [dict(t) if _caller.program else self.state.tasks.compact_row(t) for tid in ids if (t := self.state.tasks.tasks[tid]) and (status is None or t["status"] == status) and (agent is None or agent in (t["agent"], t["holder"])) and self._sees(_caller, t["address"])]

    def find(self, query: str | None = None, *, kind: str | None = None, key: str | None = None, about: str | list[str] | tuple[str, ...] | None = None, agent: str | None = None, status: str | None = None, since: int = 0, limit: int = 20, all: bool = False, active_public: bool = False, _caller: Caller = PROGRAM_CALLER) -> list[dict[str, Any]]:
        require(type(since) is int and since >= 0 and type(limit) is int and limit >= 1, "since must be >= 0 and limit must be >= 1")
        require(type(active_public) is bool and (not active_public or (isinstance(key, str) and bool(key))), 'active_public requires a key')
        with self._lock:
            if active_public:
                cid = self.state.claims.by_board_key.get((None, key))
                if cid is None: return []
                address = self.state.claims.claims[cid]['address']
            return self.state.search.find(query, kind=kind, key=key, about=about, agent=agent, status=status, since=since, limit=limit, all=all, sees=lambda a: (not active_public or a == address) and self._sees(_caller, a), task_statuses=self.state.tasks.tasks)

    def read(self, address: str, offset: int = 0, limit: int = 65_536, *, _caller: Caller = PROGRAM_CALLER) -> dict[str, Any]:
        require(type(offset) is int and offset >= 0 and type(limit) is int and limit >= 1, "offset must be >= 0 and limit must be >= 1")
        with self._lock:
            require(bool(p := parse_address(self.name, address)) and self._sees(_caller, address), NOT_YOURS)
            kind, iid = p  # type: ignore[misc]
            if kind == "value":
                try:
                    return self.values.read(iid, offset=offset, limit=limit)
                except (FileNotFoundError, ValueError):
                    raise Refused(NOT_YOURS) from None
            if kind in ("claim", "seat"):
                return self.state.claims.read_view(iid) if kind == "claim" else {k: self.state.seats.seats[iid][k] for k in ("id", "agent", "role", "phase")}
            require((store := {"task": self.state.tasks.tasks, "msg": self.state.messages.messages, "commit": self.state.usage.commits, "check": self.state.usage.checks}.get(kind)) is not None, NOT_YOURS)
            return dict(store[iid])  # type: ignore[index]

    def join(self, name: str, role: str | None = None, harness: str | None = None) -> Seat:
        with self._lock:
            require(not (bad := f"agent name {name!r} is reserved. Set TZ_AGENT to another name" if isinstance(name, str) and name in SYSTEM_NAMES else next((f"invalid {k}={v!r}" for k, v in (("agent", name), ("role", role), ("harness", harness)) if not (valid_name(v) or (v is None and k != "agent"))), "")), bad)
            sid, tok = f"s{self.state.seats.seq_id + 1}", secrets.token_urlsafe(24)
            self._append("seat.join", {"seat": sid, "agent": name, "role": role, "token_hash": token_hash(tok), **({"harness": harness} if harness else {})}, agent=name)
            return Seat(sid, name, role, tok, make_address(self.name, "seat", sid), self)

    def _score(self, caller: Caller) -> Any:
        require(self.state.score_enabled and self._evaluator is not None, "score is not enabled on this fleet")
        try:
            res = self._evaluator(SimpleNamespace(tasks=self.tasks, agents=self.agents, find=self.find, read=self.read, room=self.room))  # type: ignore[misc]
            check_json(res)
        except Exception:
            self._append("score", {"seat": caller.seat, "ok": False}, agent=caller.agent)
            raise Refused("score unavailable") from None
        self._append("score", {"seat": caller.seat, "ok": True, "score": res}, agent=caller.agent)
        return res

    def peek(self, token: str) -> dict[str, Any]:
        with self._lock:
            _, caller = self._resolve_seat(token)
            ag = self.state.seats.agents[caller.agent]
            unread = self.state.messages.unread(caller, self.state._boards, ag["inbox_mark"], ag["inbox_ahead"])
            owed, cols, canc = self.state.messages.owed(caller.agent), list(self.state.tasks.collisions.get(caller.agent, {}).values()), self.state.tasks.has_recent_cancel(caller.agent, ag["state_mark"])
            owes, (_, preview) = len(owed), self.state.messages.preview(unread or owed)  # nothing unread: name the ask still owed, `tz recv` does not show it again
            return {"urgent": bool(owes or cols or canc or any(m["wake"] or m["ask"] for m in unread)), "inbox_unread": len(unread), "owes": owes, "collisions": cols, "cancelled": canc, "preview": preview}

    def tools(self, token: str) -> list[dict[str, Any]]:
        with self._lock: return (self._resolve_seat(token, shut_ok=True), [dict(t) for t in (_TOOL_SPECS + ((_SCORE_SPEC,) if self.state.score_enabled else ()))])[1]

    def call(self, token: str, tool: str, args: dict[str, Any] | None = None, *, state_cursor: int | None = None, inbox_cursor: int | None = None, cursor: dict[str, int] | None = None) -> dict[str, Any]:
        require(args is None or isinstance(args, dict), "args must be a dict")
        raw, tool = dict(args or {}), keys.hide(tool) if isinstance(tool, str) else tool
        eff_cur, eff_sc, eff_ic = (cursor if cursor is not None else raw.pop("cursor", None)), (state_cursor if state_cursor is not None else raw.pop("state_cursor", None)), (inbox_cursor if inbox_cursor is not None else raw.pop("inbox_cursor", None))
        require(eff_cur is None or isinstance(eff_cur, dict), "cursor must be a dict")
        has_cur = eff_cur is not None or eff_sc is not None or eff_ic is not None
        with self._lock:
            seat, caller = self._resolve_seat(token, reopen=True)
            prev = seat["calls"]
            sr = int(eff_sc) if eff_sc is not None else (int((eff_cur or {}).get("state", 0)) if has_cur else (seat["last_state_out"] if prev else 0))
            ir = int(eff_ic) if eff_ic is not None else (int((eff_cur or {}).get("inbox", 0)) if has_cur else (seat["last_inbox_out"] if prev else 0))
            sm, sa, im, ia = self.state.seats.project(caller.agent, sr, ir)
            ok, result, err_msg, brief_err, told_inbox = True, None, None, None, []
            try:
                require(not (bad := next((k for k in raw if not isinstance(k, str) or k.startswith("_")), None)), f"invalid argument {bad!r}")
                require(not (tool.endswith("_resource") and (raw.keys() & {"meta", "space"})), "meta and space are set by the daemon, not by a caller")
                require("now_ms" not in raw, "now_ms is the daemon's clock, not set by a caller")
                if self.member_check is not None and (why := self.member_check(caller.agent, tool, raw)):
                    raise Refused(why)
                if tool not in QUIET_TOOLS:  # before the first record, so an act that writes several is refused whole
                    self._no_keys(raw)
                if tool in ("spawn", "wait", "cancel", "send", "publish", "tasks", "agents", "find", "read", "room", "leave", "resource_policy", "acquire_resource", "renew_resource", "expire_resource", "release_resource", "resources", "wait_resource"):
                    result = getattr(self, tool)(**raw, _caller=caller)
                elif tool in ("take", "handoff", "note", "finish", "fail"):
                    result = getattr(self.state.tasks, tool)(self, caller, **raw)
                elif tool in ("recv", "score"):
                    result = self.recv(**raw, _caller=caller, _inbox_cursor=(im, ia)) if tool == "recv" else self._score(caller)
                else:
                    raise Refused(f"unknown tool {tool!r}")
                if tool == "recv" and result:
                    told_inbox = [[m["address"], m["seq"]] for m in (result if isinstance(result, list) else (result,))]
                elif tool == "read" and isinstance(result, dict) and str(result.get("address", "")).startswith(f"tz://{self.name}/msg/"):
                    told_inbox = [[result["address"], result["seq"]]]
            except (TypeError, ValueError, OverflowError, Refused) as exc:
                ok, err_msg = False, (f"invalid arguments for {tool}: {exc}" if isinstance(exc, (TypeError, ValueError, OverflowError)) else str(exc))
                err_msg = keys.hide(err_msg)  # a refusal may quote what was sent
                brief_err = exc.brief if isinstance(exc, keys.KeyShaped) else err_msg
            if not ok:
                self._append("refused", {"seat": seat["id"], "tool": tool, "reason": brief_err}, agent=caller.agent)
            if tool == "send":  # a reply by `re` marks its message read, so count the inbox after it
                im, ia = self.state.seats.project(caller.agent, sr, ir)[2:]
            news, told_state, complete_state, scanned_to = build_news(self.state, self._rules, caller, sm, sa, int(self.state.limits.get("news") or 50), self._sees)
            inbox_unread, inbox_preview = self.state.messages.preview(self.state.messages.unread(caller, self.state._boards, im, ia), {a for a, _ in told_inbox})
            excl = result.get("address") if (ok and tool == "take" and isinstance(result, dict)) else None
            brief = build_brief(self.state, self._rules, caller, self._sees, int(self.state.limits.get("brief") or 200), exclude_task=excl, include_agents=(tool != "agents")) if (not has_cur and prev == 0) else None
            body, ag, now = {"seat": seat["id"], "tool": tool, "ok": ok, "state_receipt": sr, "inbox_receipt": ir, "told_state": told_state, "told_inbox": told_inbox, "complete_state": complete_state, "scanned_to": scanned_to}, self.state.seats.agents[caller.agent], time.time()
            q = self._quiet.setdefault(seat["id"], {"t": 0.0, "n": []})
            if ok and prev and tool in QUIET_TOOLS and not told_state and not told_inbox and brief is None and not (ag["pending_state"] or (0, ()))[1] and ag["pending_inbox"] is None and now - q["t"] < QUIET_BEAT_S:
                # Told nothing and acks nothing: no record and no state change, so a replay of the log still equals this state.
                # The next call scans from the same mark again; the seat's next record lists this call under `quiet` as runs of [tool, n], in order
                if q["n"] and q["n"][-1][0] == tool:
                    q["n"][-1][1] += 1
                else:
                    q["n"].append([tool, 1])
                call_ev = {"seq": seat["last_state_out"]}
            else:
                call_ev, self._quiet[seat["id"]] = self._append("call", body | ({"quiet": q["n"]} if q["n"] else {}), agent=caller.agent), {"t": now, "n": []}
            return {"cursor": {"state": call_ev["seq"], "inbox": call_ev["seq"] if told_inbox else ir}, "at": f"{self.log.seq}:{self.log.chain.head.hex()[:16]}", ("ok" if ok else "refused"): result if ok else err_msg, **({"news": news} if news else {}), **({"inbox_unread": inbox_unread, "inbox_preview": inbox_preview} if inbox_unread else {}), **({"brief": brief} if brief is not None else {})}

    def _log_seat(self, seat: Seat | str | None, kind: str, body: dict[str, Any], *, require_seat: bool = False) -> None:
        with self._lock:
            sid, ag = (seat.id, seat.agent) if isinstance(seat, Seat) else ((seat, self.state.seats.seats[seat]["agent"]) if isinstance(seat, str) and seat in self.state.seats.seats else (None, seat if isinstance(seat, str) else SYSTEM))
            require(not require_seat or sid is not None, f"unknown agent or connection {seat!r}")
            self._append(kind, {"seat": sid, "agent": ag, **body}, agent=ag)

    def gone(self, seat: Seat | str, why: str = "exit") -> bool:
        with self._lock:
            require(bool(sid := seat.id if isinstance(seat, Seat) else (seat if isinstance(seat, str) and seat in self.state.seats.seats else None)), f"unknown agent or connection {seat!r}")
            if self.state.seats.seats[sid]["phase"] == "gone":  # type: ignore[index]
                return False
            self._append("seat.gone", {"seat": sid, "agent": self.state.seats.seats[sid]["agent"], "why": why}, agent=self.state.seats.seats[sid]["agent"])  # type: ignore[index]
            return True

    def leave(self, agent: str | None = None, why: str | None = None, *, _caller: Caller = PROGRAM_CALLER) -> dict[str, Any]:
        """Close an agent on purpose: its connections end and each ask it owes gets a note back. The agent itself may, or a caller with the steer right. Its next call joins it again."""
        with self._lock:
            who, seats, msgs = (_caller.agent if agent is None else agent), self.state.seats, self.state.messages
            require(isinstance(who, str) and who not in SYSTEM_NAMES and who in seats.agents and bool(last := seats.agents[who]["seat"]), f"no agent named {who or '(empty)'}. tz agents --all lists them")
            require(who == _caller.agent or _caller.may("steer"), f"closing {who} takes the steer right. To close yourself: tz leave")
            note = " ".join(str(why or "").split())[:200]
            label = ("left" if who == _caller.agent else f"closed by {_caller.agent}") + (f": {note}" if note else "")
            for sid in [s for s, r in seats.seats.items() if r["agent"] == who and r["phase"] != "gone"] or [last]:
                self._append("seat.gone", {"seat": sid, "agent": who, "why": label, "closed": True, "by": _caller.agent}, agent=who)
            for gid in [g["id"] for g in self.state.resources.grants.values() if g["holder"] == who and g["released_seq"] is None]:
                self.state.resources.release(self, PROGRAM_CALLER, gid, note="closed")  # a closed seat holds nothing. A claim it makes after this is a new one
            told, kept = 0, set()  # askers told, and askers the program's message limit left untold
            for m in msgs.owed(who):
                if m["from"] == SYSTEM or m["from"] in kept:
                    continue
                try:
                    msgs.send(self, PROGRAM_CALLER, m["from"], f"{who} is closed ({label}). Your ask {m['id']} stays in its mail and may get an answer when it is back. It no longer owes one. To get an answer sooner, ask another seat. tz agents lists who is active", re=m["address"])
                    told += 1
                except Refused:
                    kept.add(m["from"])  # the program's message limit: this asker's asks and records stay open
            sent = {i for ids in msgs.open_asks.values() for i in ids} | {i for tids in self.state.tasks.open_held.values() for tid in tids if tid in msgs.by_task for i in msgs.by_task[tid].items}
            mine = sorted((m for i in sent if (m := msgs.messages[i])["from"] == who and m["ask"] and not m["cancelled"] and m["answered_by"] is None), key=lambda m: m["seq"])
            for m in mine:
                self._append("msg.cancel", {"id": m["id"]}, agent=_caller.agent)  # nobody reads the answer: the asked seat owes nothing. Logged as the closer's act, not the closed seat's
            if mine or who != _caller.agent:  # it reads this when it is back
                try:
                    msgs.send(self, PROGRAM_CALLER, who, f"You were closed ({label})." + (f" {len(mine)} open ask{'s' if len(mine) != 1 else ''} you sent {'were' if len(mine) != 1 else 'was'} cancelled. Ask again if you still need the answer: tz ask" if mine else ""))
                except Refused:
                    pass
            owed_open = {c["id"]: c for c in self._asks(who) if c["key"].split("/")[2].rsplit("-", 1)[0] not in kept}  # also a record whose mail was answered already: it owes nothing now
            for c in (owed_open | {c["id"]: c for c in self._asks(frm=who) if c["agent"] == who}).values():
                self.state.claims.publish(self, PROGRAM_CALLER, {"kind": "question", "body": None, "replaces": c["address"]}, board=c["board"], key=c["key"])  # the ask record closes with it
            back = [t for tid in sorted(self.state.tasks.open_held.get(who, ())) if (t := self.state.tasks.tasks[tid])["holder"] == who and t["status"] in ("running", "waiting")]
            for t in back:  # a closed seat holds no task either. The next take gets a new attempt, so the old worker's finish is refused
                self._append("task.hand", {"task": t["id"], "from": who, "to": t["agent"], "why": "closed", **({"named": True} if t.get("named") else {})}, agent=_caller.agent, task=t["id"])
            return {"agent": who, "closed": label, "asks_returned": told, "asks_cancelled": len(mine), **({"tasks_returned": [t["address"] for t in back]} if back else {})}

    def spent(self, seat: Seat | str, tokens: int, input: int = 0, cache_read: int = 0, cache_write: int = 0, output: int = 0, ctx_window: int = 0) -> None: self._log_seat(seat, "usage", {"tokens": int(tokens), "input": int(input), "cache_read": int(cache_read), "cache_write": int(cache_write), "output": int(output), "ctx_window": int(ctx_window)})
    def landed(self, item: str, way: str, seat: Seat | str | None = None) -> None: self._log_seat(seat, "landed", {"item": item, "way": way})
    def transcript(self, seat: Seat | str, where: str) -> None: self._log_seat(seat, "transcript", {"where": where})
    def record_commit(self, branch: str, sha: str, files: Iterable[str], agent: str | None = None, task: str | None = None) -> str: return make_address(self.name, "commit", str(self._append("commit", {"branch": branch, "sha": sha, "files": list(files)}, agent=agent or SYSTEM, task=task)["seq"]))
    def record_check(self, commit: str, check: str, ok: bool, passed: int = 0, failed_ids: Iterable[str] = (), seconds: float = 0.0, agent: str | None = None, task: str | None = None) -> str: return make_address(self.name, "check", str(self._append("check.run", {"commit": commit, "check": check, "ok": bool(ok), "passed": int(passed), "failed_ids": list(failed_ids), "seconds": float(seconds)}, agent=agent or SYSTEM, task=task)["seq"]))
    def watch(self, since: int | Callable[[dict[str, Any]], None] = 0, stop: Callable[[], bool] | None = None, poll: float = 0.02, timeout: float | None = None) -> Any: return self.guard(lambda _fl, ev: since(ev)) if callable(since) else follow_log(self.log.path, since=since, stop=stop, poll=poll, timeout=timeout)
    def guard(self, fn: Callable[[Fleet, dict[str, Any]], None]) -> Callable[[], None]:
        with self._lock: self._guards.append(fn)
        return lambda: self._guards.remove(fn) if fn in self._guards else None
    def use(self, rules: Rules) -> str:
        with self._lock:
            self._rules = self.state._active_rules = rules
            self._append("rules", {"hash": (h := stamp(rules)), "name": type(rules).__name__}, agent=SYSTEM)
            return h

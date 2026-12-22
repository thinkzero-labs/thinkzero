"""Strict/any task DAG, role pools, live footprints, write-collision detection, and seat task ops."""
from __future__ import annotations
import bisect
import hashlib
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any, Callable, Iterable
from .search import SearchIndex
from .seats import SeatStore
from .types import SYSTEM, SYSTEM_NAMES, FINAL_STATUSES, NOT_YOURS, OPEN_STATUSES, PROGRAM_CALLER, Caller, Refused, about_list, check_json, head_line, make_address, parse_address, require, scopes_intersect, valid_key, valid_name

if TYPE_CHECKING:
    from .fleet import Fleet

FREE_EVERY_S = 0.5  # how often the scan below runs, so a busy fleet with many open tasks pays for it rarely
LEFT_S = 900.0  # a task offered by name to a session's seat that closed this long ago is handed to any seat

class TaskStore:
    def __init__(self, fleet_name: str, seats: SeatStore, search: SearchIndex) -> None:
        self.fleet_name, self.seats, self.search, self.seq_id = fleet_name, seats, search, 0
        self.tasks, self.open_ids, self.by_key, self.dependents, self.children = {}, {}, {}, {}, {}
        self.freed_at = 0.0  # this process's clock, not part of the fleet's state
        self.open_held, self.active_writes, self.collisions, self.cancelled_seqs, self.requests = {}, {}, {}, {}, {}

    def resolve_id(self, ref: str, caller: Caller | None = None) -> str | None:
        if (p := parse_address(self.fleet_name, ref)) is not None:
            return p[1] if p[0] == "task" and p[1] in self.tasks else None
        return ref if ref in self.tasks else ((caller and (self.by_key.get((caller.agent, ref)) or self.by_key.get((SYSTEM, ref)))) or self.by_key.get((None, ref)))

    def _deps(self, fleet: Fleet, refs: Iterable[str], caller: Caller) -> list[str]:
        require(not isinstance(refs, str), "dependencies must be a list of task references")
        out: list[str] = []
        for r in refs:
            require(isinstance(r, str) and bool(tid := self.resolve_id(r, caller)) and fleet._sees(caller, self.tasks[tid]["address"]), f"unknown dependency {r!r}" if not (isinstance(r, str) and self.resolve_id(r, caller)) else NOT_YOURS)  # type: ignore[index]
            out.extend((tid,) if tid not in out else ())  # type: ignore[arg-type]
        return out

    def readiness(self, needs: list[str], needs_any: list[str]) -> tuple[str, str | None]:
        if bad := next((u for u in needs if self.tasks[u]["status"] in ("failed", "cancelled")), None):
            return "blocked", f"upstream {self.tasks[bad]['status']}: {self.tasks[bad]['address']}"
        return ("ready", None) if (all(self.tasks[u]["status"] == "completed" for u in needs) and all(self.tasks[u]["status"] in FINAL_STATUSES for u in needs_any)) else ("blocked", "waiting on upstream")

    def spawn(self, fleet: Fleet, caller: Caller, objective: object, needs: Iterable[str] = (), needs_any: Iterable[str] = (), agent: str | None = None, key: str | None = None, about: Iterable[str] = (), named: bool = False, protect: bool = False, or_any: bool = False) -> str:
        require(type(protect) is bool and type(named) is bool and (not named or (agent is not None and key is None)), 'named offers require one agent and no key')
        require(type(or_any) is bool and (named or not or_any), 'or_any goes with an offer to one seat')
        require((agent is None or valid_name(agent)) and valid_key(key), f"invalid spawn args agent={agent!r}, key={str(key)[:80]!r}")
        about_l, space = about_list(about), (SYSTEM if caller.may("steer") else caller.agent)
        if key is not None and (ex_id := self.by_key.get((space, key)) or self.by_key.get((SYSTEM, key)) or (self.by_key.get((None, key)) if caller.may("steer") else None)) and (ex := self.tasks[ex_id])["status"] in ("completed", *OPEN_STATUSES):
            if ex["status"] in OPEN_STATUSES and agent is not None and agent != ex["agent"]:
                require(caller.may("steer"), "handing over an open task requires steer right")
                fleet._append("task.hand", {"task": ex_id, "from": ex["holder"] or ex["agent"], "to": agent}, agent=caller.agent, task=ex_id)
            else:
                require(fleet._sees(caller, ex["address"]), NOT_YOURS)
            return ex["address"]
        pid = pid if (pid := (self.seats.seats[caller.seat]["last_task"] if caller.seat else None)) and self.tasks[pid]["status"] in OPEN_STATUSES else None
        depth, lim = ((self.tasks[pid]["depth"] + 1) if pid else 0), fleet.state.limits
        for name, cur, strict in (("tasks", len(self.tasks), False), ("depth", depth, True), ("children", len(self.children.get(pid or "", ())) if pid else 0, False)):
            require((cap := lim.get(name)) is None or (cur <= cap if strict else cur < cap), f"task {name} limit ({lim.get(name)}) reached")
        tid = f"t{self.seq_id + 1}"
        fleet._append("task.add", {"id": tid, "objective": fleet._stash(objective, caller), "agent": agent, "key": key, "space": space, "about": about_l, **({'named': True} if named else {}), **({'protected': True} if protect else {}), **({'or_any': True} if or_any else {}), "needs": self._deps(fleet, needs, caller), "needs_any": self._deps(fleet, needs_any, caller), "parent": pid, "depth": depth}, agent=caller.agent, task=tid)
        return self.tasks[tid]["address"]

    def rev(self, fleet: Fleet, caller: Caller, ref: str) -> int | None:
        """An input's current revision: a key's last write, or a task's result. None when missing or hidden."""
        if (p := parse_address(self.fleet_name, ref)) is not None:
            return (t.get("end_seq") or t["updated_seq"]) if p[0] == "task" and (t := self.tasks.get(p[1])) and fleet._sees(caller, t["address"]) else None
        c = fleet.state.claims.claims.get(fleet.state.claims.by_board_key.get((None, ref)) or "")  # a withdrawn key is gone, not a revision
        return c["seq"] if c and fleet._sees(caller, c["address"]) else None

    def _pins(self, fleet: Fleet, caller: Caller, inputs: object, now_ok: bool = False) -> dict[str, int]:
        """Every pin must name the current revision. A finished task's own pins are checked too.
        At take or note a null revision pins the one current now: what the worker reads next. A finish names its revisions."""
        require(isinstance(inputs, dict) and len(inputs) <= 64 and all(isinstance(k, str) and (type(v) is int or (now_ok and v is None)) for k, v in inputs.items()), "inputs must map record keys or task addresses to integer revisions")
        inputs = {k: self.rev(fleet, caller, k) if v is None else v for k, v in inputs.items()}  # type: ignore[union-attr]
        todo, seen = [(k, v, None) for k, v in inputs.items()], set()  # type: ignore[union-attr]
        while todo:
            k, v, via = todo.pop()
            if (k, v) in seen:
                continue
            seen.add((k, v))
            if via:  # a result's own inputs, checked as the writer sees them. Name only the result: the input may be hidden from this caller
                require(self.rev(fleet, PROGRAM_CALLER, k) == v, f"input_changed: an input of {via} changed or is gone. Ask for that result to be checked again")
            else:
                require((cur := self.rev(fleet, caller, k)) is not None, f"input_missing: {k} is not a record you can read")
                require(cur == v, f"input_changed: {k} pinned at {v}, now {cur}. Check the new revision, then pin it with note")
            if (p := parse_address(self.fleet_name, k)) and p[0] == "task" and (c := self.tasks.get(p[1])):
                todo.extend((ck, cv, c["address"]) for ck, cv in c.get("inputs", {}).items())
        return dict(inputs)  # type: ignore[arg-type]

    def drift(self, fleet: Fleet, caller: Caller, t: dict[str, Any]) -> list[dict[str, Any]]:
        """Inputs that moved since this result was checked. The old result may still be right."""
        return [{"input": k, "checked": v, "now": cur} for k, v in t.get("inputs", {}).items() if (cur := self.rev(fleet, caller, k)) != v]

    def _fence(self, t: dict[str, Any], attempt: int | None, override: bool = False) -> None:
        require(attempt is None or attempt == t.get("attempt"), f"attempt_ended: attempt {attempt} on {t['address']} ended. Offer your findings to the current holder")
        require(attempt is not None or override or not (t.get("protected") or t.get("pins")), f"{t['address']} is {'protected' if t.get('protected') else 'pinned to inputs'}. Pass the attempt tz take returned")

    def _observed(self, fleet: Fleet, caller: Caller, task: str, if_seq: int) -> dict[str, Any]:
        tid = self.resolve_id(task, caller) if isinstance(task, str) else None
        require(bool(tid) and fleet._sees(caller, self.tasks[tid]["address"]), NOT_YOURS)
        t = self.tasks[tid]
        require(type(if_seq) is int and t["updated_seq"] == if_seq, "task changed; refresh before acting")
        return t

    def gone_seq(self, t: dict[str, Any]) -> int | None:
        """Fence every connection for this holder, including a same-name restart."""
        if t['status'] != 'running' or t['seat'] not in self.seats.seats:
            return None
        sessions = [s for s in self.seats.seats.values() if s['agent'] == t['holder']]
        if sessions and all(s['phase'] == 'gone' for s in sessions):
            return max(s['last_seq'] for s in sessions)
        return None

    def handoff(self, fleet: Fleet, caller: Caller, task: str, agent: str, if_seq: int, if_gone_seq: int | None = None, attempt: int | None = None) -> str:
        t = self._observed(fleet, caller, task, if_seq)
        require(valid_name(agent) and agent in self.seats.agents, f"{agent} has not joined this fleet. Seats on it: tz brief")
        require(agent != (t["holder"] or t["agent"]), f"{t['address']} is already with {agent}")
        if if_gone_seq is not None:
            require(caller.may('steer'), 'recovering work requires the steer right')
            require(type(if_gone_seq) is int and self.gone_seq(t) == if_gone_seq, 'holder sessions changed or still open; refresh before recovering')
            require(any(s['agent'] == agent and s['phase'] != 'gone' for s in self.seats.seats.values()), 'choose a recipient with an open session')
        elif t["status"] == "running":
            require(t["holder"] == caller.agent and t["seat"] == caller.seat, "only the accepting seat can pass running work")
            self._fence(t, attempt)
        else:
            require(t["status"] == "ready" and t["holder"] is None and caller.may("steer"), "redirect requires a ready task and steer right")
        fleet._append("task.hand", {"task": t["id"], "from": t["holder"] or t["agent"], "to": agent, "named": True}, agent=caller.agent, task=t["id"])
        return t["address"]

    def left(self, fleet: Fleet, t: dict[str, Any], auto: Callable[[str], bool]) -> float | None:
        """Seconds the seat a ready task was offered to has been closed on purpose, when the task may go to any seat. None otherwise.

        It may once the seat has been closed for `left_s`, and either the offer said `or_any` or the seat cannot be a person's:
        `auto` says tz made its name for a session, it is no captain, has no rights of its own, and never joined from no known harness."""
        ag = self.seats.agents.get(name := t["agent"]) if isinstance(t["agent"], str) else None
        if not (ag and ag.get("closed")) or not (t.get("or_any") or (auto(name) and name not in fleet.state.captains and name not in fleet.state._rights and not any(s["agent"] == name and s.get("harness") in (None, "unknown") for s in self.seats.seats.values()))):
            return None
        at = (self.seats.seats.get(ag["seat"] or "") or ag)["last_t"]  # its seat's last line is the close itself
        gone = time.time() - datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp()
        return gone if gone >= fleet.state.limits.get("left_s", LEFT_S) else None

    def free(self, fleet: Fleet, auto: Callable[[str], bool]) -> None:
        """Hand each ready task whose named seat left `left_s` ago to any seat, and tell whoever offered it. Each lease request runs this, at most twice a second, so no timer is needed."""
        if (now := time.monotonic()) - self.freed_at < FREE_EVERY_S:
            return
        self.freed_at = now
        for tid in [i for i in self.open_ids if self.tasks[i]["status"] == "ready" and self.tasks[i]["holder"] is None]:
            t = self.tasks[tid]
            if (gone := self.left(fleet, t, auto)) is None:
                continue
            was = t["agent"]
            fleet._append("task.hand", {"task": tid, "from": was, "to": None, "why": "closed"}, agent=SYSTEM, task=tid)
            try:  # whoever offered it learns it is open now, and how to stop that. A notice: it answers no ask
                t["creator"] in SYSTEM_NAMES or fleet.state.messages.send(fleet, PROGRAM_CALLER, t["creator"], f"Your task {tid}, offered to {was}, is open to any seat now: {was} has been closed for {int(gone // 60)}m. To stop it: tz cancel {t['address']}", notice=True)
            except Refused:
                pass

    def take(self, fleet: Fleet, caller: Caller, task: str | None = None, if_seq: int | None = None, inputs: dict[str, int] | None = None) -> dict[str, Any] | None:
        require((mr := fleet.state.limits.get("running")) is None or sum(1 for i in self.open_ids if self.tasks[i]["status"] == "running") < mr, f"running task limit ({mr}) reached")
        if task is not None or if_seq is not None:
            require(task is not None and if_seq is not None, "specify task and if_seq together")
            t = self._observed(fleet, caller, task, if_seq)
            require(t["status"] == "ready" and t["holder"] is None and (t["agent"] in (None, caller.agent) or (not t.get('named') and t['agent'] == caller.role)), "not a ready offer for this seat")
            tid = t["id"]
        else:
            tid = (next((i for i in self.open_ids if self.tasks[i]["status"] in ("ready", "waiting") and caller.agent in (self.tasks[i]["agent"], self.tasks[i]["holder"])), None)
                   or next((i for i in self.open_ids if caller.role and not self.tasks[i].get('named') and self.tasks[i]["status"] == "ready" and self.tasks[i]["holder"] is None and self.tasks[i]["agent"] == caller.role), None)
                   or next((i for i in self.open_ids if self.tasks[i]["status"] == "ready" and self.tasks[i]["holder"] is None and self.tasks[i]["agent"] is None), None))
        if not tid:
            return None
        pins = self._pins(fleet, caller, inputs, now_ok=True) if inputs else {}
        pins = {**{k: r for k in self.tasks[tid].get("input_keys", ()) if (r := self.rev(fleet, caller, k)) is not None}, **pins}  # an earlier attempt's inputs, pinned again as they are now: this attempt checks them itself
        fleet._append("task.take", {"agent": caller.agent, "seat": caller.seat, "role": caller.role, **({"inputs": pins} if pins else {})}, agent=caller.agent, task=tid)
        return {k: v for k, v in self.tasks[tid].items() if k in ("id", "address", "objective", "status", "attempt") or (k in ("key", "agent", "about", "needs", "needs_any", "parent", "note", "reads", "writes", "sha", "pins", "protected") and v)}

    def _target(self, fleet: Fleet, caller: Caller, task: str | None, if_seq: int | None, attempt: int | None = None) -> dict[str, Any]:
        if if_seq is not None:
            require(task is not None, 'an observed revision requires an explicit task')
            t = self._observed(fleet, caller, task, if_seq)
            tid = t['id']
        elif task is not None:
            tid = self.resolve_id(task, caller)
        else:
            require(not self.seats.agents[caller.agent].get('after_hand'), 'task handed off; specify --task or take a new task')
            tid = self.seats.seats[caller.seat]['last_task'] if caller.seat else None
            if not tid:
                held = self.open_held.get(caller.agent, set())
                require(len(held) <= 1, 'multiple tasks held; specify --task')
                tid = next(iter(held), None)
        require(bool(tid) and (task is None or fleet._sees(caller, self.tasks[tid]["address"])), NOT_YOURS if task is not None else "no task taken by this agent. Get one: tz take. Status without a task: tz put status/<name> \"...\"")  # type: ignore[index]
        t = self.tasks[tid]  # type: ignore[index]
        require(t['status'] not in FINAL_STATUSES, f"{t['address']} is {t['status']}")
        # Local workers also have steer. A normal worker call must never imply an override.
        owns = t['holder'] == caller.agent and (not t.get('named') or t['seat'] == caller.seat)
        self._fence(t, attempt, override=not owns)  # first, so a replaced worker reads attempt_ended
        require(owns or (if_seq is not None and caller.may('steer')), f"you do not hold {t['address']}; refresh before acting")
        return t

    def note(self, fleet: Fleet, caller: Caller, text: object, task: str | None = None, reads: Iterable[str] = (), writes: Iterable[str] = (), sha: str | None = None, if_seq: int | None = None, footprint_only: bool = False, inputs: dict[str, int] | None = None, attempt: int | None = None) -> dict[str, Any]:
        require(type(footprint_only) is bool and not (footprint_only and sha is not None), 'footprints cannot change evidence')
        require(not isinstance(reads, str) and not isinstance(writes, str), "reads and writes must be lists of strings")
        t = self._target(fleet, caller, task, if_seq, attempt)
        pins = self._pins(fleet, caller, inputs, now_ok=True) if inputs else {}
        r_l, w_l, holder = [s.strip() for s in reads if isinstance(s, str) and s.strip()], [s.strip() for s in writes if isinstance(s, str) and s.strip()], t["holder"] or caller.agent
        overlaps = [{"task": t["address"], "other_task": o["address"], "agent": holder, "other_agent": o["holder"], "scopes": sh} for otid, ow in self.active_writes.items() if t["status"] == "running" and w_l and otid != t["id"] and (o := self.tasks[otid])["holder"] and o["holder"] != holder and (sh := scopes_intersect(w_l, ow))]
        fleet._append("task.note", {"text": fleet._stash(text, caller), "reads": r_l, "writes": w_l, "sha": sha, "overlaps": overlaps, **({'footprint_only': True} if footprint_only else {}), **({"inputs": pins} if pins else {})}, agent=caller.agent, task=t["id"])
        return {"address": t["address"], "writes": list(t["writes"]), **({"overlaps": overlaps} if overlaps else {})}

    def finish(self, fleet: Fleet, caller: Caller, result: object, task: str | None = None, artifacts: Iterable[str] = (), sha: str | None = None, if_seq: int | None = None, if_current: str | None = None, inputs: dict[str, int] | None = None, request: str | None = None, attempt: int | None = None) -> dict[str, Any]:
        require(not isinstance(artifacts, str) and valid_key(request), "artifacts must be a list of strings and request a key up to 256 chars")
        digest = hashlib.sha256(check_json([result, list(artifacts), sha, inputs or {}])).hexdigest()[:16] if request else None
        if request and (done := self.requests.get((caller.agent, request))):  # a lost reply: the retry gets the saved answer, never new authority
            cur = self.resolve_id(task, caller) if task is not None else (self.seats.seats[caller.seat]["last_task"] if caller.seat else None)
            require(cur in (None, done[0]), f"request {request!r} already finished {self.tasks[done[0]]['address']}. Use a new request id")
            require(done[1] == digest, f"request {request!r} already finished {self.tasks[done[0]]['address']} with other content. Use a new request id")
            return {"address": self.tasks[done[0]]["address"], "status": "completed", "rev": done[2], "retry": True}
        t = self._target(fleet, caller, task, if_seq, attempt)
        require(if_current is None or (task is None and t['address'] == if_current and len(self.open_held.get(caller.agent, ())) == 1), 'current task changed; check tz tasks')
        require(not (miss := sorted(set(t.get("pins", {})) - set(inputs or {}))), f"input_missing: finish must name the pinned inputs {', '.join(miss)}")
        require(not (moved := sorted(k for k, v in t.get("pins", {}).items() if (inputs or {})[k] != v)), f"input_changed: {', '.join(moved)} pinned at {', '.join(str(t['pins'][k]) for k in moved)}. Check the new revision and pin it with note --input before finishing")
        pins = self._pins(fleet, caller, inputs) if inputs else {}
        ev = fleet._append("task.end", {"status": "completed", "result": fleet._stash(result, caller), "artifacts": list(artifacts), "sha": sha, **({"inputs": pins} if pins else {}), **({"request": request, "digest": digest} if request else {}), **({"attempt": t["attempt"]} if t.get("attempt") else {})}, agent=caller.agent, task=t["id"])
        return {"address": t["address"], "status": "completed", "rev": ev["seq"]}

    def fail(self, fleet: Fleet, caller: Caller, note: object, task: str | None = None, if_seq: int | None = None, attempt: int | None = None) -> dict[str, Any]:
        t = self._target(fleet, caller, task, if_seq, attempt)
        fleet._append("task.end", {"status": "failed", "note": fleet._stash(note, caller)}, agent=caller.agent, task=t["id"])
        return {"address": t["address"], "status": "failed"}

    def open_descendants(self, tid: str) -> list[str]:
        out, stack = [], [tid]
        while stack and ((cur := stack.pop()) or True):
            if cur in self.open_ids:
                out.append(cur)
                stack.extend(reversed(self.children.get(cur, ())))
        return out

    def has_recent_cancel(self, agent: str, state_mark: int) -> bool: return bool(s := self.cancelled_seqs.get(agent)) and bisect.bisect_right(s, state_mark) < len(s)

    def _release(self, tid: str, holder: str | None) -> None:
        self.active_writes.pop(tid, None)
        for cols in self.collisions.values():
            for pair in [k for k in cols if self.tasks[tid]["address"] in k]:
                cols.pop(pair, None)
        if holder and holder in self.open_held:
            self.open_held[holder].discard(tid)
            if not self.open_held[holder] and (ag := self.seats.agents.get(holder)) and ag["phase"] != "gone":
                ag["phase"] = "idle"
                if (sid := ag["seat"]) and self.seats.seats.get(sid, {}).get("phase") != "gone":
                    self.seats.seats[sid]["phase"] = "idle"

    def _keep_inputs(self, t: dict[str, Any]) -> None:
        """A handoff or release ends the attempt and its pins, not the task's inputs. The next take pins them again."""
        if t["pins"]:
            t["input_keys"] = sorted({*t.get("input_keys", ()), *t["pins"]})

    def _propagate(self, uid: str, seq: int) -> None:
        for dep_id in self.dependents.get(uid, ()):
            if (dep := self.tasks[dep_id])["status"] == "blocked":
                new_st, dep["why"] = self.readiness(dep["needs"], dep["needs_any"])
                if new_st == "ready":
                    dep.update(status="ready", ready_seq=seq, updated_seq=seq)
                    self.seats.emit(seq, "task.ready", dep["address"], "high", f"unblocked: {head_line(dep['objective'])}", "high", agent=dep["agent"], task=dep_id)

    def fold(self, ev: dict[str, Any]) -> None:
        kind, body, seq = ev["kind"], ev["body"], ev["seq"]
        if kind == "task.add":
            tid, needs, needs_any = body["id"], list(body.get("needs", ())), list(body.get("needs_any", ()))
            self.seq_id, (st, why) = max(self.seq_id, int(tid[1:]) if tid[1:].isdigit() else self.seq_id + 1), self.readiness(needs, needs_any)
            addr, ab, head = make_address(self.fleet_name, "task", tid), list(body.get("about", ())), head_line(body["objective"])
            rec = self.tasks[tid] = {"id": tid, "address": addr, "key": body.get("key"), "space": body.get("space", SYSTEM), "objective": body["objective"], "agent": body.get("agent"), "holder": None, "seat": None, "creator": ev["agent"], "parent": body.get("parent"), "depth": body.get("depth", 0), "needs": needs, "needs_any": needs_any, "about": ab, "status": st, "why": why, "note": None, "reads": [], "writes": [], "sha": None, "result": None, "artifacts": [], "attempt": None, "pins": {}, "seq": seq, "updated_seq": seq, "ready_seq": seq if st == "ready" else None}
            rec.update({k: True for k in ("named", "protected", "or_any") if body.get(k)})
            self.open_ids[tid] = None
            if rec["key"]:
                self.by_key[(rec["space"], rec["key"])] = self.by_key[(None, rec["key"])] = tid
            [self.dependents.setdefault(u, []).append(tid) for u in dict.fromkeys((*needs, *needs_any))]
            self.children.setdefault(rec["parent"], []).append(tid) if rec["parent"] else None
            self.search.put(addr, "task", "task", seq, rec["agent"] or ev["agent"], rec["key"], ab, st, head, rec["objective"])
            self.seats.emit(seq, "task.add", addr, "low", head, agent=rec["agent"], creator=ev["agent"], task=tid) if st == "ready" else None
            return
        tid, t = ev["task"], self.tasks[ev["task"]]
        addr, t["updated_seq"] = t["address"], seq
        if kind == "task.take":
            holder, sid = body["agent"], body.get("seat")
            t.update(status="running", holder=holder, seat=sid, attempt=seq, pins=dict(body.get("inputs") or {}))
            self._keep_inputs(t)
            self.open_held.setdefault(holder, set()).add(tid)
            if t["writes"]:
                self.active_writes[tid] = list(t["writes"])
            self.seats.seats[sid].update(last_task=tid, phase="working") if sid in self.seats.seats else None
            if holder in self.seats.agents:
                self.seats.agents[holder].pop('after_hand', None)
                self.seats.agents[holder]["phase"] = "working"
            self.search.touch(addr, status="running", agent=holder)
        elif kind == "task.note":
            if not body.get('footprint_only'):
                t['note'] = body['text']
            t["pins"].update(body.get("inputs") or {})
            self._keep_inputs(t)
            t.update(**({"sha": body["sha"]} if body.get("sha") is not None else {}), **{k: sorted(set(t[k]) | set(body[k])) for k in ("reads", "writes") if body.get(k)})
            if t["status"] == "running" and t["writes"]:
                self.active_writes[tid] = list(t["writes"])
            self.search.touch(addr, body["text"], body.get("reads") or (), add_about=body.get("writes") or (), head=head_line(t['note'] or t['objective']), seq=seq)
            if overlaps := body.get("overlaps"):
                for ov in overlaps:
                    for ag in (ov["agent"], ov["other_agent"]):
                        self.collisions.setdefault(ag, {})[tuple(sorted((ov["task"], ov["other_task"])))] = {"seq": seq, **ov}
                    self.seats.emit(seq, "collision", addr, "high", f"write collision on {', '.join(ov['scopes'])} ({ov['agent']} vs {ov['other_agent']})", "collision", "high", agents=[ov["agent"], ov["other_agent"]], task=tid, other_task=ov["other_task"], scopes=ov["scopes"])
            else:
                self.seats.emit(seq, "task.note", addr, "low", head_line(body["text"]), agent=ev["agent"], task=tid)
        elif kind == "task.hand":
            old_h = t["holder"]
            if old_h in self.seats.agents:
                self.seats.agents[old_h]['after_hand'] = True
            if body.get('named'):
                t['named'] = True
            else:
                t.pop('named', None)
            if (old_seat := self.seats.seats.get(t["seat"])) and old_seat["last_task"] == tid:
                old_seat["last_task"] = None
            self._release(tid, old_h)
            t.update(agent=body["to"], holder=None, seat=None, attempt=None, pins={}, **({"status": "ready"} if t["status"] in ("running", "waiting") else {}))
            self.search.touch(addr, agent=body["to"], status=t["status"])
            self.seats.emit(seq, "task.hand", addr, "high", f"{'back to ' + (body['to'] or 'any seat') + ' after ' + str(body.get('from')) + ' closed' if body.get('why') == 'closed' else 'handed to ' + str(body['to'])}: {head_line(t['objective'])}", "high", agent=body["to"], from_agent=old_h or body.get("from"), task=tid)
        elif kind in ("task.end", "task.cancel"):
            old_h, t["attempt"] = t["holder"], None
            self.open_ids.pop(tid, None)
            self._release(tid, old_h)
            if kind == "task.end":
                st, val = body["status"], body.get("result") if body["status"] == "completed" else body.get("note")
                if body.get("request"):
                    self.requests[(ev["agent"], body["request"])] = (tid, body.get("digest"), seq)
                t.update(status=st, end_seq=seq, inputs=dict(body.get("inputs") or {}), **({"result": val, "artifacts": list(body.get("artifacts", ())), **({"sha": body["sha"]} if body.get("sha") is not None else {})} if st == "completed" else {"note": val}))
                self.search.touch(addr, val, status=st, **({"head": head_line(val)} if val is not None else {}))
                dep_ags = sorted({d["agent"] for did in self.dependents.get(tid, ()) if (d := self.tasks.get(did)) and d.get("agent")})
                self.seats.emit(seq, "task.end", addr, "high", head_line(val or ""), "high", agent=old_h or ev["agent"], creator=t["creator"], dep_agents=dep_ags, task=tid, status=st)
            else:
                holder = old_h or t["agent"]
                t.update(status="cancelled", why=body.get("reason", "cancelled"))
                if holder:
                    self.cancelled_seqs.setdefault(holder, []).append(seq)
                self.search.touch(addr, status="cancelled")
                self.seats.emit(seq, "task.cancel", addr, "high", f"cancelled: {head_line(t['objective'])}", "high", agent=holder, task=tid)
            self._propagate(tid, seq)

    def compact_row(self, t: dict[str, Any]) -> dict[str, Any]:
        txt = t["result"] if t["status"] == "completed" and t["result"] is not None else (t["note"] or t["objective"])
        return {"address": t["address"], "key": t["key"], "agent": t["agent"], "holder": t["holder"], "status": t["status"], "writes": list(t["writes"]), "head": head_line(txt)}

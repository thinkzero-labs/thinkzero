"""Sync rules (`Rules` + 4 presets), telemetry folding, `agents()`, `room()`, `brief()`, and `news`."""
from __future__ import annotations
import hashlib, inspect, time
from datetime import datetime
from typing import TYPE_CHECKING, Any, Callable
from .search import SearchIndex
from .types import SYSTEM, Caller, head_line, make_address, parse_address

if TYPE_CHECKING:
    from .fleet import State

def source_hash(obj: object) -> str:
    try:
        src = inspect.getsource(obj)  # type: ignore[arg-type]
    except (OSError, TypeError):
        src = repr(getattr(obj, "__code__", obj))
    return hashlib.sha256(src.encode()).hexdigest()

class Rules:
    want_buckets: tuple[str, ...] | None = None
    def include(self, caller: Caller, item: dict[str, Any], state: State) -> bool: return True
    def sees_item(self, caller: Caller, addr: str, state: State) -> bool: return True
    def brief_item(self, caller: Caller, item: dict[str, Any], state: State) -> bool: return True

class StandingRules(Rules):
    want_buckets = ("standing", "high", "collision", "rules")
    def include(self, caller: Caller, item: dict[str, Any], state: State) -> bool:
        k = item["kind"]
        if k in ("collision", "rules"):
            return True if k == "rules" else (caller.agent in item.get("agents", ()) or caller.may("view"))
        if k == "claim":
            return item.get("priority") in ("standing", "high") and item.get("agent") != caller.agent
        if k == "task.end":
            return item.get("agent") != caller.agent and (item.get("creator") == caller.agent or caller.agent in item.get("dep_agents", ()) or (bool(caller.role) and caller.role in item.get("dep_agents", ())) or caller.may("steer"))
        return k in ("task.ready", "task.hand", "task.cancel") and (item.get("agent") in (caller.agent, caller.role) or item.get("from_agent") == caller.agent or caller.may("view"))

class CollisionRules(StandingRules):
    want_buckets = ("standing", "collision", "high", "rules")
    def include(self, caller: Caller, item: dict[str, Any], state: State) -> bool:
        k = item["kind"]
        if k in ("collision", "rules", "task.cancel"):
            return True if k == "rules" else ((caller.agent in item.get("agents", ()) if k == "collision" else item.get("agent") in (caller.agent, caller.role)) or caller.may("view"))
        return k == "claim" and item.get("priority") == "standing" and item.get("agent") != caller.agent

class BatchPoolRules(StandingRules):
    def include(self, caller: Caller, item: dict[str, Any], state: State) -> bool:
        return False if item["kind"] == "task.end" else ((item["kind"] != "task.ready" and caller.agent in (item.get("agent"), item.get("from_agent"))) if item["kind"] in ("task.ready", "task.hand", "task.cancel") else super().include(caller, item, state))

class TournamentRules(Rules):
    want_buckets = ()
    def include(self, caller: Caller, item: dict[str, Any], state: State) -> bool: return False
    def brief_item(self, caller: Caller, item: dict[str, Any], state: State) -> bool: return caller.program or caller.may("view") or item.get("agent") in (caller.agent, SYSTEM, None)
    def sees_item(self, caller: Caller, addr: str, state: State) -> bool:
        if caller.program or caller.may("view") or not (p := parse_address(state.fleet_name, addr)):
            return True
        if p[0] == "claim" and (c := state.claims.claims.get(p[1])):
            return c["agent"] in (caller.agent, SYSTEM) or c["priority"] == "standing"
        return not (p[0] == "task" and (t := state.tasks.tasks.get(p[1]))) or caller.agent in (t["agent"], t["holder"], t["creator"]) or (t["holder"] is None and t["agent"] in (None, caller.role))

def stamp(rules: Rules) -> str:
    cls = type(rules)
    return hashlib.sha256(f"{cls.__qualname__}:{source_hash(cls)}:{sorted((k, repr(v)) for k, v in vars(rules).items() if not k.startswith('_'))}".encode()).hexdigest()

class UsageStore:
    def __init__(self, fleet_name: str, search: SearchIndex) -> None:
        self.fleet_name, self.search = fleet_name, search
        self.by_agent, self.transcripts, self.commits, self.checks = {}, {}, {}, {}
        self.totals = {"tokens": 0, "input": 0, "cache_read": 0, "cache_write": 0, "output": 0}

    def _rec(self, agent: str) -> dict[str, Any]:
        return self.by_agent.setdefault(agent, {**dict.fromkeys(self.totals, 0), "ctx_window": 0, "ways": {}})

    def fold(self, ev: dict[str, Any]) -> None:
        kind, body, seq, ag = ev["kind"], ev["body"], ev["seq"], ev["agent"] or ev["body"].get("agent") or SYSTEM
        if kind == "usage":
            r = self._rec(ag)
            for k in self.totals:
                v = int(body.get(k, 0))
                r[k], self.totals[k] = r[k] + v, self.totals[k] + v
            r.update({"ctx_window": int(body["ctx_window"])} if body.get("ctx_window") else {})
        elif kind == "landed":
            w = self._rec(ag)["ways"]
            w[body["way"]] = w.get(body["way"], 0) + 1
        elif kind == "transcript":
            self.transcripts.setdefault(ag, []).append({"seat": body.get("seat"), "where": body["where"], "seq": seq})
        elif kind in ("commit", "check.run"):
            cid, is_cm = str(seq), kind == "commit"
            addr = make_address(self.fleet_name, "commit" if is_cm else "check", cid)
            (self.commits if is_cm else self.checks)[cid] = {"address": addr, "seq": seq, "t": ev["t"], "agent": ev["agent"], "task": ev["task"], **body}
            files, st = list(body.get("files", ())), ("passed" if body.get("ok") else "failed")
            self.search.put(addr, kind, kind, seq, ev["agent"], body.get("sha" if is_cm else "commit"), files if is_cm else [], None if is_cm else st, f"{body['branch']} {body['sha'][:12]} ({len(files)} files)" if is_cm else f"{body['check']} {st} ({body.get('passed', 0)} passed)", *( (body.get("branch"), body.get("sha"), files) if is_cm else (body.get("check"), body.get("commit"), body.get("failed_ids")) ))

def build_agents(state: State, caller: Caller, *, include_gone: bool = False) -> list[dict[str, Any]]:
    full, now, out = caller.may("view"), time.time(), []
    for name, ag in state.seats.agents.items():
        if not include_gone and ag["phase"] == "gone" and not state.tasks.open_held.get(name):
            continue
        waits = sum(1 for tid in state.tasks.open_ids if state.tasks.tasks[tid]["status"] in ("blocked", "waiting") and name in (state.tasks.tasks[tid]["agent"], state.tasks.tasks[tid]["holder"]))
        active_writes = sorted({w for tid in state.tasks.open_held.get(name, ()) for w in state.tasks.active_writes.get(tid, ())})
        idle = round(max(0.0, now - datetime.fromisoformat(ag["last_t"].replace("Z", "+00:00")).timestamp()), 1) if ag["last_t"] else 0.0
        row: dict[str, Any] = {"name": name, "role": ag["role"], "seat": ag["seat"], "phase": ag["phase"], "waits": waits, **({"closed": c} if (c := ag.get("closed")) else {}), **({"harness": h} if (h := state.seats.seats.get(ag["seat"] or "", {}).get("harness")) else {})}
        if active_writes and type(getattr(state, "_active_rules", None)).__name__ != "TournamentRules":
            row.update(writes=active_writes, idle_s=int(round(idle)))
        if full:
            u, unread = state.usage.by_agent.get(name, {}), state.messages.unread(Caller(name, seat=ag["seat"], role=ag["role"]), state._boards, ag["inbox_mark"], ag["inbox_ahead"], now=now)
            row.update(holds=len(state.tasks.open_held.get(name, ())), owes=len(state.messages.owed(name)), idle=idle, behind=max(0, state.seq - ag["state_mark"]), inbox_unread=len(unread), tokens=u.get("tokens", 0), ctx_window=u.get("ctx_window", 0))
        out.append(row)
    return out

def build_room(state: State, caller: Caller) -> dict[str, Any]:
    agents_out = {name: {**{k: state.usage.by_agent.get(name, {}).get(k, 0) for k in ("tokens", "input", "cache_read", "cache_write", "output", "ctx_window")}, "calls": state.seats.agents[name]["calls"] if name in state.seats.agents else 0, "ways": dict(state.usage.by_agent.get(name, {}).get("ways", {}))} for name in sorted(set(state.seats.agents) | set(state.usage.by_agent)) if caller.may("view") or name == caller.agent}
    return {"fleet": state.fleet_name, "seq": state.seq, "totals": {**state.usage.totals, "calls": sum(a["calls"] for a in state.seats.agents.values())}, "agents": agents_out}

NEW_AGENT_NEWS = 12  # what text `tz brief` shows a new seat. The rest of the backlog stays in find

def build_news(state: State, rules: Rules, caller: Caller, s_mark: int, s_ahead: dict[str, int], limit: int, sees: Callable[[Caller, str], bool]) -> tuple[list[dict[str, Any]], list[list[Any]], bool, int]:
    wb = rules.want_buckets
    if wb == ():
        return [], [], True, state.seq
    seen: set[tuple[int, str, str]] = set()
    fresh = s_mark == 0 and not s_ahead
    cands = state.seats.buckets["all" if wb is None else wb[0]].after(s_mark) if (wb is None or len(wb) == 1) else sorted([it for b in wb for it in state.seats.buckets[b].after(s_mark) if not ((k := (it["seq"], it["kind"], it["address"])) in seen or seen.add(k))], key=lambda x: x["seq"])
    news, told = [], []
    for it in cands:
        addr, seq = it["address"], it["seq"]
        if s_ahead.get(addr, 0) >= seq or (it["kind"] == "collision" and caller.agent not in it.get("agents", ()) and not caller.may("view")) or (it["kind"] not in ("collision", "rules") and not sees(caller, addr)) or (it.get("agent") in state.members and caller.agent not in state.members):
            continue
        if (it["kind"] != "claim" or ((p := parse_address(state.fleet_name, addr)) and state.claims.claims.get(p[1], {}).get("active", False))) and rules.include(caller, it, state):
            news.append(it)
            told.append([addr, seq])
            if len(news) >= limit and not fresh:
                return news, told, False, seq
    if fresh:  # an agent never told anything gets the newest few and is then caught up, not paged through every active record since seq 0
        keep = min(limit, NEW_AGENT_NEWS)
        news, told = news[-keep:], told[-keep:]
    return news, told, True, state.seq

def build_brief(state: State, rules: Rules, caller: Caller, sees: Callable[[Caller, str], bool], limit: int, exclude_task: str | None = None, *, include_agents: bool = True) -> dict[str, Any]:
    tasks = [state.tasks.compact_row(state.tasks.tasks[tid]) for tid in state.tasks.open_ids if (addr := state.tasks.tasks[tid]["address"]) != exclude_task and sees(caller, addr)][:limit]
    standing = [{"address": c["address"], "kind": c["kind"], "key": c["key"], "about": c["about"], "seq": c["seq"], "head": head_line(c["body"])} for c in state.claims.active_contracts.values() if c["priority"] == "standing" and sees(caller, c["address"]) and rules.brief_item(caller, c, state)][:limit]
    cols = list(state.tasks.collisions.get(caller.agent, {}).values())
    return {"fleet": state.fleet_name, "seq": state.seq, "rules": type(rules).__name__, **({"tasks": tasks} if tasks else {}), **({"standing": standing} if standing else {}), **({"collisions": cols} if cols else {}), **({"agents": build_agents(state, caller)} if include_agents else {})}

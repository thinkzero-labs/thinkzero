"""Prime Intellect `verifiers` adapter, GRPO trajectories, and frontier RL trace export."""

from __future__ import annotations

import bisect
import inspect
import json
import math
import os
import tempfile
from types import SimpleNamespace
from typing import Any, Callable, Iterable

from ..core import Fleet, Rules, Seat, TournamentRules, stamp
from ..core.log import read_log
from ..core.types import SYSTEM_NAMES, FINAL_STATUSES, make_address, scopes_intersect
from ..gym.scenarios import SCENARIOS
from ..cli.log_report import analyze_log
from .harbor import (
    DEFAULT_SCENARIOS,
    SCENARIO_META,
    compute_reward_report,
    compute_shaped_reward,
    load_harbor_task,
    publish_seed_claims,
    resolve_rules,
)

try:
    import verifiers as _vf  # type: ignore[import-not-found]

    _BASE_ENV: type = getattr(_vf, "MultiTurnEnv", object)
    HAS_VERIFIERS = True
except ImportError:
    _vf = None
    _BASE_ENV = object
    HAS_VERIFIERS = False

_RACE_PREFIXES = ("first_pass/", "best_of_k/", "top_k/", "race/", "lane/")
_TOURNAMENT_HASH = stamp(TournamentRules())
_QUERY_TOOLS = frozenset(("find", "read"))
_STATE_KINDS = frozenset((
    "claim", "task.add", "task.take", "task.note", "task.end", "task.hand", "task.cancel", "msg", "collision",
))
_TRACE_PREFIXES = ("contract/", "dead-end/", "frontier/")
_USAGE_FIELDS = ("input", "cache_read", "cache_write", "output", "tokens")
_ARG_KIND = {
    "publish": "claim", "note": "task.note", "finish": "task.end", "fail": "task.end",
    "send": "msg", "take": "task.take", "spawn": "task.add",
}
_FRONTIER_SCHEMA = "tz.frontier_trace.v1"
_FRONTIER_SYSTEM = (
    "You are a Thinkzero coordination agent. Read peer claims before you write, "
    "publish a contract only when another agent can use it, and finish the task you were given."
)


class TzRubric:
    """4-component + shaped reward rubric compatible with Prime Intellect `verifiers`."""

    def __init__(self, *, rho: float = 0.0, budget: int = 100_000) -> None:
        self.rho, self.budget = float(rho), int(budget)
        self.funcs: dict[str, Callable[..., float]] = {
            "all_features_pass": lambda *, raw_reward=0.0, **_: 1.0 if float(raw_reward) > 0.0 else 0.0,
            "zero_base_regressions": lambda *, zero_base_regressions=1, **_: 1.0 if bool(zero_base_regressions) else 0.0,
            "parsimony_score": lambda *, msgs_sent=0, rho=None, **_: round(
                max(0.0, 1.0 - (min(0.25, 0.05 * max(0, int(msgs_sent))) if (self.rho if rho is None else float(rho)) == 0.0 else 0.0)), 6
            ),
            "causal_hygiene": lambda *, written_behind=0, **_: round(max(0.0, 1.0 - 0.15 * max(0, int(written_behind))), 6),
            "shaped_reward": lambda *, raw_reward=0.0, tokens=0, msgs_sent=0, written_behind=0, rho=None, budget=None, **_: compute_shaped_reward(
                raw_reward, tokens=tokens, budget=self.budget if budget is None else int(budget),
                rho=self.rho if rho is None else float(rho), msgs_sent=msgs_sent, written_behind=written_behind,
            ),
        }
        self.weights = {"all_features_pass": 1.0, "zero_base_regressions": 1.0, "parsimony_score": 0.25, "causal_hygiene": 0.15, "shaped_reward": 1.0}

    def score(
        self, log_path: str, raw_reward: float, *, rho: float | None = None, budget: int | None = None,
        zero_base_regressions: int | bool = 1, twist_constraint_met: int | bool = 1,
    ) -> dict[str, Any]:
        events, _ = read_log(log_path)
        rep = analyze_log(log_path)
        return compute_reward_report(
            all_features_pass=float(raw_reward) > 0.0, zero_base_regressions=zero_base_regressions,
            twist_constraint_met=twist_constraint_met, tokens=int(rep["tokens"]["tokens"]),
            budget=self.budget if budget is None else int(budget), rho=self.rho if rho is None else float(rho),
            msgs_sent=sum(1 for ev in events if ev.get("kind") == "msg"),
            collisions_detected=int(rep["collisions"]["detected"]),
            written_behind=int(rep["collisions"]["written_behind"]),
        )


def _is_race_group(tasks: list[dict[str, Any]], rules_name: str) -> bool:
    if len(tasks) < 2:
        return False
    if rules_name == "TournamentRules":
        return True
    if any(str(t.get("cancel_reason") or "").startswith(("wait first_pass", "wait top_k")) for t in tasks):
        return True
    if sum(1 for t in tasks if str(t.get("key") or "").startswith(_RACE_PREFIXES)) >= 2:
        return True
    objs = [t.get("objective") for t in tasks if t.get("objective")]
    return len(objs) == len(tasks) and len({repr(o) for o in objs}) == 1


def export_grpo_trajectories(
    log_path: str, reward: float, *, rho: float = 0.0, budget: int = 100_000
) -> list[dict[str, Any]]:
    """Convert a `v: 2` `log.jsonl` into per-agent GRPO / GraphGRPO trajectory records."""
    events, _ = read_log(log_path)
    if not events:
        return []

    rep = analyze_log(log_path)
    fleet_name = rep.get("fleet") or events[0].get("fleet") or ""
    rules_name = ""

    tasks: dict[str, dict[str, Any]] = {}
    seat_order: list[str] = []
    seats: dict[str, dict[str, Any]] = {}
    agent_to_seats: dict[str, list[str]] = {}
    agent_msgs, agent_cols, seat_toks, agent_toks = {}, {}, {}, {}
    last_refused: dict[tuple[str, str], str] = {}

    def ensure_seat(sid: str, ag: str, role: Any = None) -> dict[str, Any]:
        if sid not in seats:
            seat_order.append(sid)
            seats[sid] = {"seat": sid, "agent": ag, "role": role, "calls": [], "task_ids": [], "last_task": None}
            agent_to_seats.setdefault(ag, []).append(sid)
        return seats[sid]

    for ev in events:
        kind, body, agent, seq = ev["kind"], ev["body"], ev.get("agent"), ev["seq"]
        if kind == "fleet.open" and body.get("rules_hash") == _TOURNAMENT_HASH:
            rules_name = "TournamentRules"
        elif kind == "rules":
            rules_name = str(body.get("name") or rules_name)
        elif kind == "seat.join":
            sid = str(body.get("seat") or f"s{seq}")
            ensure_seat(sid, str(agent or body.get("agent") or sid), body.get("role"))
        elif kind == "task.add":
            tid = str(body.get("id") or ev.get("task") or f"t{seq}")
            tasks[tid] = {
                "id": tid, "address": make_address(fleet_name, "task", tid), "key": body.get("key"),
                "agent": body.get("agent"), "holder": None, "parent": body.get("parent"),
                "objective": body.get("objective"), "status": "open", "cancel_reason": None,
            }
        elif kind == "task.take":
            tid, sid, ag = str(ev.get("task") or body.get("id") or ""), body.get("seat"), str(agent or body.get("agent") or "")
            if tid in tasks:
                tasks[tid].update(holder=ag, status="running")
            if isinstance(sid, str) and sid in seats and tid:
                seats[sid]["last_task"] = tid
                if tid not in seats[sid]["task_ids"]:
                    seats[sid]["task_ids"].append(tid)
        elif kind == "task.note":
            for ov in (body.get("overlaps") if isinstance(body.get("overlaps"), list) else ()):
                if isinstance(ov, dict):
                    for ha in {ov.get("agent"), ov.get("other_agent")}:
                        if isinstance(ha, str) and ha:
                            agent_cols[ha] = agent_cols.get(ha, 0) + 1
        elif kind == "collision":
            for ha in body.get("agents") or ([agent] if agent else ()):
                if isinstance(ha, str) and ha:
                    agent_cols[ha] = agent_cols.get(ha, 0) + 1
        elif kind in ("task.end", "task.cancel"):
            tid = str(ev.get("task") or body.get("id") or "")
            if tid in tasks:
                tasks[tid]["status"] = "cancelled" if kind == "task.cancel" else str(body.get("status") or "completed")
                if kind == "task.cancel":
                    tasks[tid]["cancel_reason"] = str(body.get("reason") or "cancelled")
        elif kind == "msg" and isinstance(agent, str) and agent and agent not in SYSTEM_NAMES:
            agent_msgs[agent] = agent_msgs.get(agent, 0) + 1
        elif kind == "usage":
            tok = body.get("tokens")
            tok = int(tok if tok is not None else sum(int(body.get(k) or 0) for k in ("input", "cache_read", "cache_write", "output")))
            if isinstance(sid := body.get("seat"), str) and sid:
                seat_toks[sid] = seat_toks.get(sid, 0) + tok
            if isinstance(ag := (agent or body.get("agent")), str) and ag:
                agent_toks[ag] = agent_toks.get(ag, 0) + tok
        elif kind == "refused":
            last_refused[(str(body.get("seat") or ""), str(body.get("tool") or ""))] = str(body.get("reason") or "")
        elif kind == "call":
            sid, ag, tool = str(body.get("seat") or ""), str(agent or body.get("agent") or ""), str(body.get("tool") or "")
            if sid:
                s = ensure_seat(sid, ag)
                cur_tid = s["last_task"]
                ok = bool(body.get("ok", True))
                for run in body.get("quiet") or ():  # calls left off the log because they told nothing, in order before this one
                    if isinstance(run, list) and len(run) == 2 and isinstance(run[1], int):
                        s["calls"].extend({"seq": seq, "t": ev["t"], "tool": str(run[0]), "ok": True, "task": make_address(fleet_name, "task", cur_tid) if cur_tid else None, "quiet": True} for _ in range(min(run[1], 1000)))
                entry: dict[str, Any] = {
                    "seq": seq, "t": ev["t"], "tool": tool, "ok": ok,
                    "task": make_address(fleet_name, "task", cur_tid) if cur_tid else None,
                    "state_receipt": body.get("state_receipt"), "inbox_receipt": body.get("inbox_receipt"),
                    "told_state": len(body.get("told_state") or ()), "told_inbox": len(body.get("told_inbox") or ()),
                }
                if not ok and (sid, tool) in last_refused:
                    entry["reason"] = last_refused.pop((sid, tool))
                s["calls"].append(entry)

    agent_wb: dict[str, int] = {}
    for row in rep["collisions"].get("written_behind_tasks") or ():
        if isinstance(ag := row.get("agent"), str) and ag:
            agent_wb[ag] = agent_wb.get(ag, 0) + 1

    by_parent: dict[str | None, list[dict[str, Any]]] = {}
    for t in tasks.values():
        by_parent.setdefault(t["parent"], []).append(t)
    race_group = {
        t["id"]: f"race:{pid or 'root'}:{idx}"
        for idx, (pid, g) in enumerate(by_parent.items()) if _is_race_group(g, rules_name) for t in g
    }

    trajectories: list[dict[str, Any]] = []
    traj_groups: list[str | None] = []
    covered_tasks: set[str] = set()

    def add_traj(ag: str, sid: str | None, task_rec: dict[str, Any] | None, calls: list[dict[str, Any]], tok: int, gid: str | None) -> None:
        if task_rec is None or task_rec["status"] == "completed":
            raw = float(reward)
        elif task_rec["status"] in ("failed", "cancelled") or gid is not None:
            raw = 0.0
        else:
            raw = float(reward)
        msgs, cols, wb = agent_msgs.get(ag, 0), agent_cols.get(ag, 0), agent_wb.get(ag, 0)
        trajectories.append({
            "fleet": fleet_name, "agent": ag, "seat": sid,
            "task": task_rec["address"] if task_rec else None, "calls": calls,
            "tokens": int(tok), "msgs_sent": int(msgs), "collisions": int(cols), "written_behind": int(wb),
            "raw_reward": raw,
            "shaped_reward": compute_shaped_reward(raw, tokens=tok, budget=budget, rho=rho, msgs_sent=msgs, written_behind=wb),
            "group_advantage": 0.0,
        })
        traj_groups.append(gid)

    for sid in seat_order:
        s = seats[sid]
        ag = s["agent"]
        if ag in SYSTEM_NAMES:
            continue
        tid = s["task_ids"][-1] if s["task_ids"] else next(
            (i for i, t in tasks.items() if t["holder"] == ag or (t["holder"] is None and t["agent"] == ag)), None
        )
        if tid:
            covered_tasks.add(tid)
        tok = seat_toks.get(sid)
        if tok is None:
            tok = agent_toks.get(ag, 0) if len(agent_to_seats.get(ag, ())) <= 1 else 0
        add_traj(ag, sid, tasks.get(tid) if tid else None, list(s["calls"]), tok, race_group.get(tid) if tid else None)

    for tid, t in tasks.items():
        if tid not in covered_tasks and tid in race_group:
            ag = str(t.get("holder") or t.get("agent") or tid)
            add_traj(ag, None, t, [], agent_toks.get(ag, 0), race_group[tid])

    grouped: dict[str, list[int]] = {}
    for i, gid in enumerate(traj_groups):
        if gid is not None:
            grouped.setdefault(gid, []).append(i)
    for idxs in grouped.values():
        if len(idxs) < 2:
            continue
        vals = [trajectories[i]["shaped_reward"] for i in idxs]
        mean = sum(vals) / len(vals)
        std = math.sqrt(sum((v - mean) ** 2 for v in vals) / len(vals))
        for i, v in zip(idxs, vals):
            trajectories[i]["group_advantage"] = (v - mean) / std if std > 1e-12 else 0.0

    return trajectories


class TzVerifiersEnv(_BASE_ENV):  # type: ignore[misc]
    """Multi-turn coordination RL environment compatible with Prime Intellect `verifiers`."""

    def __init__(
        self, *, scenario: str = "disjoint_noise", rules: str | Rules = "collision",
        budget: int = 100_000, home: str | None = None, max_turns: int = 64, **kwargs: Any,
    ) -> None:
        if HAS_VERIFIERS and _BASE_ENV is not object:
            try:
                params = inspect.signature(_BASE_ENV.__init__).parameters
                accepted = {k: v for k, v in kwargs.items() if k in params}
                if "max_turns" in params:
                    accepted.setdefault("max_turns", max_turns)
                super().__init__(**accepted)
            except Exception:
                pass
        self.default_scenario, self.default_rules, self.default_budget = scenario, rules, int(budget)
        self.home, self.max_turns = home, int(max_turns)
        self.fleet: Fleet | None = None
        self.seats: dict[str, Seat] = {}
        self.task: Any = None
        self.task_addrs: list[str] = []
        self.log_path: str | None = None
        self.work_dir: str | None = None
        self.rho, self.budget, self.step_count = 0.0, int(budget), 0
        self.history: list[dict[str, Any]] = []
        self._own_tmp: tempfile.TemporaryDirectory[str] | None = None

    def __enter__(self) -> TzVerifiersEnv:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self.fleet is not None:
            try:
                self.fleet.close()
            finally:
                self.fleet = None
        self.seats.clear()
        if self._own_tmp is not None:
            self._own_tmp.cleanup()
            self._own_tmp = None

    def reset(self, task: str | dict[str, Any] | None = None) -> dict[str, Any]:
        """Reset environment for a CoordGym scenario name, Harbor task dir, or custom task dict."""
        self.close()
        self.task = self.default_scenario if task is None else task
        self.step_count, self.history, self.task_addrs, self.seats = 0, [], [], {}

        if self.home is None:
            self._own_tmp = tempfile.TemporaryDirectory(dir="/tmp" if os.path.isdir("/tmp") else None, prefix="tzv-")
            base_dir = self._own_tmp.name
        else:
            base_dir = os.path.abspath(os.path.expanduser(self.home))
            os.makedirs(base_dir, exist_ok=True)
        fleet_home = os.path.join(base_dir, "fleets")
        os.makedirs(fleet_home, exist_ok=True)

        if isinstance(self.task, str) and os.path.isfile(os.path.join(self.task, "task.toml")):
            self.work_dir = os.path.join(base_dir, "ws")
            b = load_harbor_task(self.task, work_dir=self.work_dir, home=fleet_home, rules=self.default_rules)
            self.fleet, self.task_addrs = b["fleet"], list(b["tasks"])
            self.rho = float(b["meta"].get("coupling_rho", 0.0))
            self.budget = int(b["meta"].get("equal_token_budget", self.default_budget))
            agents = list(b["agent_order"])
        elif isinstance(self.task, str):
            if self.task not in SCENARIOS:
                raise KeyError(f"unknown scenario {self.task!r}; expected one of {', '.join(sorted(SCENARIOS))}")
            setup_fn, agents_t, rules_cls = SCENARIOS[self.task]
            meta = SCENARIO_META.get(self.task, {})
            self.rho, self.budget = float(meta.get("coupling_rho", 0.0)), int(meta.get("equal_token_budget", self.default_budget))
            self.work_dir = os.path.join(base_dir, f"ws_{self.task}")
            os.makedirs(self.work_dir, exist_ok=True)
            self.fleet = Fleet(self.task, home=fleet_home, captains=["lead"], boards={"runner": []}, score=True, rules=rules_cls())
            self.task_addrs, self.fleet._evaluator = setup_fn(self.work_dir, self.fleet)
            agents = list(agents_t)
        elif isinstance(self.task, dict):
            spec = self.task
            name = str(spec.get("name") or spec.get("id") or "verifiers-env")
            self.rho = float(spec.get("rho", spec.get("coupling_rho", 0.0)))
            self.budget = int(spec.get("budget", spec.get("equal_token_budget", self.default_budget)))
            self.work_dir = os.path.abspath(spec["work_dir"]) if spec.get("work_dir") else os.path.join(base_dir, f"ws_{name}")
            os.makedirs(self.work_dir, exist_ok=True)
            self.fleet = Fleet(
                name, home=fleet_home, captains=spec.get("captains") or spec.get("admins") or ["lead"],
                boards=spec.get("boards") or {"runner": []}, score=True,
                evaluator=spec.get("evaluator"), rules=resolve_rules(spec.get("rules", self.default_rules)),
            )
            publish_seed_claims(self.fleet, spec.get("seed_claims") or ())
            by_key: dict[str, str] = {}
            agents = list(spec.get("agents") or ())
            for t in spec.get("tasks") or ():
                addr = self.fleet.spawn(
                    t["objective"],
                    needs=[by_key.get(n, n) for n in (t.get("needs") or ())],
                    needs_any=[by_key.get(n, n) for n in (t.get("needs_any") or ())],
                    agent=t.get("agent"), key=t.get("key"), about=t.get("about") or (),
                )
                self.task_addrs.append(addr)
                if t.get("key"):
                    by_key[t["key"]] = addr
                if t.get("agent") and t["agent"] not in agents:
                    agents.append(t["agent"])
        else:
            raise TypeError(f"unsupported task type: {type(self.task).__name__}")

        self.log_path = self.fleet.path
        return {"fleet": self.fleet.name, "log_path": self.log_path, "tasks": list(self.task_addrs),
                "work_dir": self.work_dir, "rho": self.rho, "budget": self.budget, "agents": agents}

    def _ensure_seat(self, agent: str, role: str | None = None) -> Seat:
        if self.fleet is None:
            raise RuntimeError("environment is not reset; call reset(task) first")
        seat = self.seats.get(agent)
        if seat is None or self.fleet.state.seats.seats.get(seat.id, {}).get("phase") == "gone":
            seat = self.seats[agent] = self.fleet.join(agent, role=role)
        return seat

    def record_usage(self, agent: str, tokens: int, *, input: int = 0, cache_read: int = 0, cache_write: int = 0, output: int = 0, ctx_window: int = 0) -> None:
        seat = self._ensure_seat(agent)
        assert self.fleet is not None
        self.fleet.spent(seat, tokens, input=input, cache_read=cache_read, cache_write=cache_write, output=output, ctx_window=ctx_window)

    def _is_done(self) -> bool:
        if self.fleet is None:
            return True
        if not self.task_addrs:
            return False
        statuses = {t["address"]: t["status"] for t in self.fleet.tasks(all=True)}
        return all(statuses.get(a) in FINAL_STATUSES for a in self.task_addrs)

    def step(self, agent: str, tool: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        """Execute one agent tool call on the active `Fleet`."""
        seat = self._ensure_seat(agent)
        assert self.fleet is not None
        resp = self.fleet.call(seat.token, tool, dict(args or {}))
        self.step_count += 1
        rec = {
            "agent": agent, "seat": seat.id, "tool": tool, "ok": "ok" in resp,
            "result": resp.get("ok"), "refused": resp.get("refused"), "response": resp,
            "news": resp.get("news", []), "inbox_unread": resp.get("inbox_unread", 0),
            "done": self._is_done() or self.step_count >= self.max_turns,
        }
        self.history.append(rec)
        return rec

    def _evaluate_fleet(self) -> tuple[float, dict[str, Any] | None]:
        assert self.fleet is not None
        if self.fleet._evaluator is not None:
            reads = SimpleNamespace(tasks=self.fleet.tasks, agents=self.fleet.agents, find=self.fleet.find, read=self.fleet.read, room=self.fleet.room)
            verdict = self.fleet._evaluator(reads)
            if isinstance(verdict, dict):
                return float(verdict.get("reward", verdict.get("pass", 0.0))), verdict
            return float(verdict), None
        # No evaluator: an agent's own `finish` is not a verdict, so the episode scores 0.
        return 0.0, {"pass": 0, "reward": 0.0, "fault": "no evaluator or reward_fn for this task"}

    def run_episode(
        self, task: str | dict[str, Any] | None = None,
        policy: Callable[..., Any] | dict[str, Callable[..., Any]] | Iterable[tuple[str, str, dict[str, Any]]] | None = None, *,
        max_steps: int | None = None, wait_mode: str | None = None, k: int = 1,
        reward_fn: Callable[[Fleet, dict[str, Any]], float] | None = None,
    ) -> dict[str, Any]:
        """Run a complete multi-agent episode, score via rubric, and export GRPO trajectories.

        The raw reward comes from `reward_fn` or the task's evaluator, never from the policy itself.
        With neither, the episode scores 0.
        """
        obs = self.reset(task)
        assert self.fleet is not None and self.log_path is not None
        limit = self.max_turns if max_steps is None else int(max_steps)

        if callable(policy):
            out = policy(self, obs)
            if isinstance(out, list):
                for ag, tool, args in out[:limit]:
                    self.step(ag, tool, args)
        elif isinstance(policy, dict):
            for ag, fn in policy.items():
                if self.step_count < limit:
                    fn(self, ag, obs)
        elif policy is not None:
            for ag, tool, args in policy:
                if self.step_count >= limit:
                    break
                self.step(ag, tool, args)

        wait_result = self.fleet.wait(self.task_addrs, mode=wait_mode, k=k, timeout=0.05) if (wait_mode and self.task_addrs) else None
        verdict: dict[str, Any] | None = None
        if reward_fn is not None:
            raw_reward = float(reward_fn(self.fleet, obs))
        else:
            raw_reward, verdict = self._evaluate_fleet()

        rubric_report = self.rubric().score(self.log_path, raw_reward, rho=self.rho, budget=self.budget)
        trajectories = export_grpo_trajectories(self.log_path, raw_reward, rho=self.rho, budget=self.budget)
        return {
            "fleet": self.fleet.name, "log_path": self.log_path, "raw_reward": raw_reward,
            "shaped_reward": rubric_report["reward"], "rubric": rubric_report, "verdict": verdict,
            "wait": wait_result, "trajectories": trajectories, "steps": self.step_count, "done": self._is_done(),
        }

    def rubric(self) -> TzRubric:
        return TzRubric(rho=self.rho, budget=self.budget)

    def format_dataset(self, tasks: Iterable[str | dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        """Format scenarios or custom tasks as Prime Intellect `verifiers` `{prompt, answer, info}` records."""
        records: list[dict[str, Any]] = []
        for item in (DEFAULT_SCENARIOS if tasks is None else tasks):
            if isinstance(item, str) and item in SCENARIOS:
                _, agents, rules_cls = SCENARIOS[item]
                m = SCENARIO_META.get(item, {})
                tid, regime, rho, bud, ags, rname = item, m.get("regime", item), float(m.get("coupling_rho", 0.0)), int(m.get("equal_token_budget", self.default_budget)), list(agents), rules_cls.__name__
                prompt = f"Coordinate multi-agent Thinkzero task `{tid}` (regime={regime}, rho={rho}, agents={ags})."
            elif isinstance(item, dict):
                tid = str(item.get("id") or item.get("name") or "custom")
                regime, rho, bud = str(item.get("regime") or "custom"), float(item.get("rho", item.get("coupling_rho", 0.0))), int(item.get("budget", item.get("equal_token_budget", self.default_budget)))
                ags = list(item.get("agents") or [t.get("agent") for t in item.get("tasks", ()) if t.get("agent")])
                rname, prompt = str(item.get("rules") or "collision"), str(item.get("prompt") or f"Coordinate task `{tid}`.")
            else:
                raise ValueError(f"unsupported dataset item: {item!r}")
            records.append({
                "prompt": [{"role": "user", "content": prompt}], "answer": tid,
                "info": {"task_id": tid, "regime": regime, "coupling_rho": rho, "equal_token_budget": bud, "agents": ags, "rules": rname},
            })
        return records

    def is_completed(self, messages: list[dict[str, Any]], state: dict[str, Any], **kwargs: Any) -> bool:
        return self._is_done() or self.step_count >= self.max_turns

    def env_response(self, messages: list[dict[str, Any]], state: dict[str, Any], **kwargs: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        out = self.step(str(state.get("agent") or "worker"), str(state.get("tool") or "tasks"), state.get("args") if isinstance(state.get("args"), dict) else {})
        return [{"role": "user", "content": str(out["response"])}], {**state, "last_step": out}


def _r(value: float) -> float:
    rounded = round(float(value), 6)
    return 0.0 if rounded == 0.0 else rounded


def _clip(value: float, lo: float, hi: float) -> float:
    return _r(min(hi, max(lo, value)))


def _step(seq: int, agent: str, tool: str, delta: float, reason: str) -> dict[str, Any]:
    return {"seq": int(seq), "agent": agent, "tool": tool, "delta": _r(delta), "reason": reason}


def _fit(steps: list[dict[str, Any]], raw: float, target: float) -> None:
    """Scale step deltas so they sum to the envelope-clipped shaping."""
    if not steps:
        return
    if abs(raw - target) >= 1e-9 and abs(raw) >= 1e-12:
        factor = target / raw
        for step in steps:
            step["delta"] = _r(step["delta"] * factor)
    drift = _r(target - sum(step["delta"] for step in steps))
    if drift:
        steps[-1]["delta"] = _r(steps[-1]["delta"] + drift)


def _between(changes: list[int], left: int, right: int) -> bool:
    idx = bisect.bisect_right(changes, left)
    return idx < len(changes) and changes[idx] < right


def _agent_order(events: list[dict[str, Any]]) -> tuple[list[str], dict[str, dict[str, Any]]]:
    order: list[str] = []
    seen: set[str] = set()
    meta: dict[str, dict[str, Any]] = {}

    def add(name: object) -> None:
        if isinstance(name, str) and name and name not in SYSTEM_NAMES and name not in seen:
            seen.add(name)
            order.append(name)
            meta.setdefault(name, {"role": None, "seat": None})

    for ev in events:
        kind, body = ev["kind"], ev["body"]
        if kind == "seat.join":
            name = body.get("agent") or ev.get("agent")
            add(name)
            if isinstance(name, str) and name in meta:
                meta[name] = {"role": body.get("role"), "seat": body.get("seat")}
        elif kind in ("call", "claim", "msg", "task.note", "task.end"):
            add(ev.get("agent"))
    return order, meta


def _told_claims(told: list[Any], by_addr: dict[str, dict[str, Any]], by_seq: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for item in told:
        addr, seq = "", None
        if isinstance(item, list) and item:
            addr = item[0] if isinstance(item[0], str) else ""
            seq = item[1] if len(item) > 1 and isinstance(item[1], int) else None
        elif isinstance(item, int):
            seq = item
        elif isinstance(item, dict):
            addr = item.get("address") if isinstance(item.get("address"), str) else ""
            seq = item.get("seq") if isinstance(item.get("seq"), int) else None
        rec = by_addr.get(addr) if addr else None
        if rec is None and seq is not None:
            rec = by_seq.get(seq)
        if rec is not None:
            found.append(rec)
    return found


def _query_sig(call: dict[str, Any]) -> tuple[Any, ...]:
    footprint: list[tuple[str, int]] = []
    for item in call["told"]:
        if isinstance(item, list) and item:
            addr = item[0] if isinstance(item[0], str) else ""
            seq = item[1] if len(item) > 1 and isinstance(item[1], int) else 0
            footprint.append((addr, seq))
        elif isinstance(item, int):
            footprint.append(("", item))
    return (call["tool"], tuple(footprint))


def _query_runs(queries: list[dict[str, Any]], changes: list[int]) -> list[list[dict[str, Any]]]:
    runs: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    for call in queries:
        if cur and (call["sig"] != cur[-1]["sig"] or _between(changes, cur[-1]["seq"], call["seq"])):
            runs.append(cur)
            cur = []
        cur.append(call)
    if cur:
        runs.append(cur)
    return runs


def _claim_paths(claim: dict[str, Any]) -> list[str]:
    paths = list(claim["about"])
    if claim["key"]:
        paths.append(claim["key"])
    return paths


def _action_paths(ev: dict[str, Any], tasks: dict[str, dict[str, list[str]]]) -> list[str]:
    body = ev["body"]
    paths = [s for s in (*(body.get("reads") or ()), *(body.get("writes") or ())) if isinstance(s, str) and s]
    task = tasks.get(ev["task"]) if isinstance(ev.get("task"), str) else None
    if task:
        paths.extend(task["about"])
        paths.extend(task["writes"])
    return paths


def _path_hit(peers: list[dict[str, Any]], ev: dict[str, Any], tasks: dict[str, dict[str, list[str]]]) -> bool:
    claim_paths = [p for claim in peers for p in _claim_paths(claim)]
    action_paths = _action_paths(ev, tasks)
    return bool(claim_paths and action_paths and scopes_intersect(claim_paths, action_paths))


def _conflict_free(agent: str, start: int, ev: dict[str, Any], wakes: list[dict[str, Any]], wb_seqs: dict[str, set[int]]) -> bool:
    if ev["kind"] == "task.note" and ev["body"].get("overlaps"):
        return False
    if ev["seq"] in wb_seqs.get(agent, ()):
        return False
    return not any(agent in wake["agents"] and start < wake["seq"] <= ev["seq"] for wake in wakes)


def _is_keyed_contract(body: dict[str, Any]) -> bool:
    key = body.get("key")
    if not isinstance(key, str) or not key.strip():
        return False
    return key.startswith("contract/") or body.get("priority") == "standing" or body.get("kind") == "decision"


def _trace_eligible(claim: dict[str, Any]) -> bool:
    return claim["key"].startswith(_TRACE_PREFIXES) or claim["kind"] in ("evidence", "decision")


def _lookup_cite(cite: str, by_addr: dict[str, dict[str, Any]], by_id: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    if cite in by_addr:
        return by_addr[cite]
    if cite in by_id:
        return by_id[cite]
    if "/claim/" in cite:
        return by_id.get(cite.rsplit("/", 1)[-1])
    return None


def _index_episode(events: list[dict[str, Any]], rep: dict[str, Any]) -> dict[str, Any]:
    """One forward pass over a v2 log: claims, pulls, wakes, and who actually used them."""
    order, meta = _agent_order(events)
    fleet = next((ev["fleet"] for ev in events if ev.get("fleet")), "")
    usage = {name: {k: 0 for k in _USAGE_FIELDS} for name in order}
    usage_seq: dict[str, int] = {}
    tasks: dict[str, dict[str, list[str]]] = {}
    actions: dict[str, list[dict[str, Any]]] = {name: [] for name in order}
    msgs: dict[str, list[dict[str, Any]]] = {name: [] for name in order}
    claims: list[dict[str, Any]] = []
    by_addr: dict[str, dict[str, Any]] = {}
    by_id: dict[str, dict[str, Any]] = {}
    by_seq: dict[int, dict[str, Any]] = {}
    calls: list[dict[str, Any]] = []
    wakes: list[dict[str, Any]] = []
    read_from, read_by = {n: set() for n in order}, {n: set() for n in order}
    citations_in, citations_out = {n: set() for n in order}, {n: set() for n in order}
    pulled: dict[int, set[str]] = {}
    cited: dict[int, set[str]] = {}

    for ev in events:
        kind, body, agent = ev["kind"], ev["body"], ev.get("agent")
        if kind == "usage":
            who = agent or body.get("agent")
            if who in usage:
                parts = [int(body.get(k) or 0) for k in ("input", "cache_read", "cache_write", "output")]
                tok = body.get("tokens")
                usage[who]["tokens"] += int(tok if tok is not None else sum(parts))
                for key, part in zip(("input", "cache_read", "cache_write", "output"), parts):
                    usage[who][key] += part
                usage_seq[who] = ev["seq"]
        elif kind == "task.add":
            tid = ev.get("task") or body.get("id")
            if isinstance(tid, str) and tid:
                tasks[tid] = {"about": [s for s in body.get("about") or () if isinstance(s, str) and s], "writes": []}
        elif kind == "task.note" and isinstance(ev.get("task"), str) and ev["task"] in tasks:
            for path in body.get("writes") or ():
                if isinstance(path, str) and path and path not in tasks[ev["task"]]["writes"]:
                    tasks[ev["task"]]["writes"].append(path)
        if kind in ("task.note", "task.end") and agent in actions:
            actions[agent].append(ev)
        if kind == "msg" and agent in msgs and not body.get("re"):
            msgs[agent].append(ev)
        if kind == "claim":
            cid = str(body.get("id") or "")
            rec = {
                "seq": ev["seq"], "agent": agent or "", "kind": str(body.get("kind") or ""),
                "key": body.get("key") if isinstance(body.get("key"), str) else "",
                "about": [s for s in body.get("about") or () if isinstance(s, str) and s],
                "cites": [s for s in body.get("cites") or () if isinstance(s, str) and s],
                "id": cid, "address": make_address(fleet, "claim", cid) if cid and fleet else "",
                "priority": str(body.get("priority") or ""),
            }
            claims.append(rec)
            by_seq[rec["seq"]] = rec
            if rec["address"]:
                by_addr[rec["address"]] = rec
            if cid:
                by_id[cid] = rec
        elif kind == "call" and agent in usage:
            told = body.get("told_state") if isinstance(body.get("told_state"), list) else []
            for run in body.get("quiet") or ():  # calls the fleet left off the log because they told nothing; same seq, in order
                if isinstance(run, list) and len(run) == 2 and isinstance(run[1], int):
                    calls.extend({"seq": ev["seq"], "agent": agent, "tool": str(run[0]), "ok": True, "told": [], "body": {"tool": str(run[0]), "quiet": True}} for _ in range(min(run[1], 1000)))
            calls.append({"seq": ev["seq"], "agent": agent, "tool": str(body.get("tool") or ""), "ok": bool(body.get("ok", True)), "told": told, "body": body})
        elif kind in ("task.note", "collision"):
            named: set[str] = set()
            if kind == "task.note":
                for ov in body.get("overlaps") or ():
                    if isinstance(ov, dict):
                        named.update(a for a in (ov.get("agent"), ov.get("other_agent")) if isinstance(a, str) and a and a not in SYSTEM_NAMES)
            else:
                named.update(a for a in (body.get("agents") or ()) if isinstance(a, str) and a and a not in SYSTEM_NAMES)
            if named:
                wakes.append({"seq": ev["seq"], "agents": named})

    for call in calls:
        if not (call["ok"] and call["tool"] in _QUERY_TOOLS):
            continue
        call["sig"] = _query_sig(call)
        for claim in _told_claims(call["told"], by_addr, by_seq):
            if claim["agent"] and claim["agent"] != call["agent"]:
                read_from[call["agent"]].add(claim["agent"])
                pulled.setdefault(claim["seq"], set()).add(call["agent"])
                if claim["agent"] in read_by:
                    read_by[claim["agent"]].add(call["agent"])
    for claim in claims:
        for cite in claim["cites"]:
            target = _lookup_cite(cite, by_addr, by_id)
            if target is None or not target["agent"] or target["agent"] == claim["agent"]:
                continue
            if claim["agent"] in citations_in:
                citations_in[claim["agent"]].add(target["address"] or cite)
            if target["agent"] in citations_out and target["address"]:
                citations_out[target["agent"]].add(target["address"])
            cited.setdefault(target["seq"], set()).add(claim["agent"])

    wb_count = {name: 0 for name in order}
    wb_seqs = {name: set() for name in order}
    for row in (rep.get("collisions") or {}).get("written_behind_tasks") or ():
        who = row.get("agent")
        if who in wb_count and isinstance(row.get("seq"), int):
            wb_count[who] += 1
            wb_seqs[who].add(row["seq"])
    overlaps = {name: sum(1 for wake in wakes if name in wake["agents"]) for name in order}
    return {
        "events": events, "order": order, "meta": meta, "fleet": fleet, "usage": usage, "usage_seq": usage_seq,
        "tasks": tasks, "actions": actions, "msgs": msgs, "claims": claims, "by_addr": by_addr, "by_seq": by_seq,
        "calls": calls, "wakes": wakes, "changes": [ev["seq"] for ev in events if ev["kind"] in _STATE_KINDS],
        "read_from": read_from, "read_by": read_by, "citations_in": citations_in, "citations_out": citations_out,
        "pulled": pulled, "cited": cited, "wb_count": wb_count, "wb_seqs": wb_seqs, "overlaps": overlaps,
    }


def _useful_pull(call: dict[str, Any], idx: dict[str, Any]) -> bool:
    peers = [c for c in _told_claims(call["told"], idx["by_addr"], idx["by_seq"]) if c["agent"] and c["agent"] != call["agent"]]
    if not peers:
        return False
    return any(
        ev["seq"] > call["seq"] and _path_hit(peers, ev, idx["tasks"]) and _conflict_free(call["agent"], call["seq"], ev, idx["wakes"], idx["wb_seqs"])
        for ev in idx["actions"].get(call["agent"], ())
    )


def _score_agents(idx: dict[str, Any], *, passed: bool, rho: float, budget: int) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Anchor every agent on the episode outcome, then add bounded coordination shaping."""
    fair = max(1.0, float(budget) / max(1, len(idx["order"])))
    resolvers: dict[str, list[dict[str, Any]]] = {name: [] for name in idx["order"]}
    for ev in idx["events"]:
        who = ev.get("agent")
        if who not in resolvers:
            continue
        if ev["kind"] == "claim" and _is_keyed_contract(ev["body"]):
            resolvers[who].append({"seq": ev["seq"], "tool": "publish"})
        elif ev["kind"] == "task.end" and ev["body"].get("status") == "completed" and not any(s >= ev["seq"] for s in idx["wb_seqs"].get(who, ())):
            resolvers[who].append({"seq": ev["seq"], "tool": "finish"})

    agents: dict[str, dict[str, Any]] = {}
    all_steps: list[dict[str, Any]] = []
    for name in idx["order"]:
        queries = [c for c in idx["calls"] if c["agent"] == name and c["ok"] and c["tool"] in _QUERY_TOOLS]
        for call in queries:
            call.setdefault("sig", _query_sig(call))
        useful: list[dict[str, Any]] = []
        redundant: list[dict[str, Any]] = []
        for run in _query_runs(queries, idx["changes"]):
            if _useful_pull(run[0], idx):
                useful.append(run[0])
            if len(run) > 2:
                redundant.extend(run[2:])
        resolved: list[dict[str, Any]] = []
        for wake in idx["wakes"]:
            if name not in wake["agents"]:
                continue
            later = [hit for hit in resolvers[name] if hit["seq"] > wake["seq"]]
            if later:
                resolved.append(min(later, key=lambda hit: hit["seq"]))
        traced = [
            claim for claim in idx["claims"]
            if claim["agent"] == name and _trace_eligible(claim) and ((idx["pulled"].get(claim["seq"], set()) | idx["cited"].get(claim["seq"], set())) - {name})
        ]
        wb = idx["wb_count"][name]
        if passed:
            conflict_steps = [_step(seq, name, "finish", -0.20, "written_behind") for seq in sorted(idx["wb_seqs"][name])]
            conflict_steps += [_step(hit["seq"], name, hit["tool"], 0.08, "conflict_resolved") for hit in resolved]
            query_steps = [_step(call["seq"], name, call["tool"], 0.05, "useful_query") for call in useful[:3]]
            query_steps += [_step(call["seq"], name, call["tool"], -0.02, "redundant_query") for call in redundant]
            trace_steps = [_step(claim["seq"], name, "publish", 0.06, "trace_used") for claim in traced]
            eff_steps: list[dict[str, Any]] = []
            if rho == 0.0:
                eff_steps.extend(_step(ev["seq"], name, "send", -0.05, "msg_waste") for ev in idx["msgs"][name])
                tokens = idx["usage"][name]["tokens"]
                token_pen = _clip(-0.10 * (tokens / fair), -0.15, 0.0)
                if token_pen:
                    eff_steps.append(_step(idx["usage_seq"].get(name, idx["events"][-1]["seq"]), name, "usage", token_pen, "token_efficiency"))
            conflict = _r(sum(s["delta"] for s in conflict_steps))
            query = _r(sum(s["delta"] for s in query_steps))
            trace = _r(sum(s["delta"] for s in trace_steps))
            efficiency = _r(sum(s["delta"] for s in eff_steps))
            steps = conflict_steps + query_steps + trace_steps + eff_steps
            raw = _r(conflict + query + trace + efficiency)
            target = _clip(raw, -0.45, 0.25)
            outcome = 1.0
        else:
            conflict = _r(-0.15 * wb)
            query = _r(-0.05 * len(redundant))
            trace = efficiency = 0.0
            steps = [_step(seq, name, "finish", -0.15, "written_behind") for seq in sorted(idx["wb_seqs"][name])]
            steps += [_step(call["seq"], name, call["tool"], -0.05, "redundant_query") for call in redundant]
            raw = _r(conflict + query)
            target = _clip(raw, -0.5, 0.0)
            outcome = 0.0
        _fit(steps, raw, target)
        all_steps.extend(steps)
        graph = {
            "read_from_agents": sorted(idx["read_from"][name]),
            "read_by_agents": sorted(idx["read_by"][name]),
            "citations_in": sorted(idx["citations_in"][name]),
            "citations_out": sorted(idx["citations_out"][name]),
            "overlaps": idx["overlaps"][name],
            "written_behind": wb,
        }
        agents[name] = {
            "agent": name, "role": idx["meta"][name]["role"], "seat": idx["meta"][name]["seat"],
            "reward": _r(outcome + target), "outcome_reward": outcome,
            "conflict_credit": conflict, "query_credit": query, "trace_credit": trace, "efficiency_credit": efficiency,
            "shaping_breakdown": {"conflict_credit": conflict, "query_credit": query, "trace_credit": trace, "efficiency_credit": efficiency},
            "written_behind": wb, "redundant_queries": len(redundant), "overlaps": idx["overlaps"][name],
            "usage": dict(idx["usage"][name]), "causal_graph": graph,
        }
    all_steps.sort(key=lambda s: (s["seq"], s["agent"], s["reason"]))
    return agents, all_steps


def compute_decentralized_credits(
    log_path: str, *, global_pass: bool, base_regressions: int = 0, rho: float = 0.0, budget: int = 100_000,
) -> dict[str, Any]:
    """Per-agent and per-step coordination credit from a v2 ``log.jsonl``.

    Passed episodes (`global_pass` and `base_regressions == 0`) pay `1 + shaping`,
    with shaping clipped to [-0.45, +0.25]. Failed episodes pay only
    `clip(-0.15 * written_behind - 0.05 * redundant_queries, -0.5, 0)`, so no agent
    can farm a positive reward from coordination theater.

    Each agent record carries `reward`, the four shaping terms, and `causal_graph`.
    `step_credits` is `{seq, agent, tool, delta, reason}` for step-level GRPO / PPO.
    """
    events, _ = read_log(log_path)
    rep = analyze_log(log_path)
    passed = bool(global_pass) and int(base_regressions) == 0
    agents, steps = _score_agents(_index_episode(events, rep), passed=passed, rho=float(rho), budget=int(budget))
    return {
        "passed": 1 if passed else 0, "global_pass": 1 if global_pass else 0,
        "base_regressions": int(base_regressions), "rho": float(rho), "budget": int(budget),
        "agents": agents, "step_credits": steps,
    }


def _arg_source(buf: list[dict[str, Any]], tool: str) -> dict[str, Any] | None:
    kind = _ARG_KIND.get(tool)
    if not kind:
        return None
    for ev in reversed(buf):
        if ev["kind"] == kind:
            return ev
    return None


def _tool_args(tool: str, src: dict[str, Any] | None) -> dict[str, Any]:
    if src is None:
        return {}
    body = src["body"]
    keep = {
        "publish": ("key", "kind", "priority", "about", "cites"),
        "note": ("text", "reads", "writes"),
        "finish": ("status", "result", "note"),
        "fail": ("status", "result", "note"),
        "send": ("to", "body", "ask", "wake"),
        "take": ("agent", "seat"),
    }.get(tool, ())
    return {k: body[k] for k in keep if k in body and body[k] not in (None, [], "")}


def _tool_obs(ev: dict[str, Any], src: dict[str, Any] | None) -> str:
    body = ev["body"]
    obs: dict[str, Any] = {"ok": bool(body.get("ok", True)), "told_state": body.get("told_state") or []}
    if src is not None:
        obs["effect"] = src["kind"]
        if src["kind"] == "claim":
            obs["id"] = src["body"].get("id")
            obs["key"] = src["body"].get("key")
        elif src["kind"] == "task.end":
            obs["status"] = src["body"].get("status")
        elif src["kind"] == "task.note":
            obs["overlaps"] = src["body"].get("overlaps") or []
    return json.dumps(obs, ensure_ascii=False, separators=(",", ":"), default=str)


def _frontier_turns(events: list[dict[str, Any]], agent: str, prompt: str) -> tuple[list[dict[str, Any]], list[int]]:
    buf: list[dict[str, Any]] = []
    turns: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
    for ev in events:
        if ev.get("agent") != agent:
            continue
        if ev["kind"] == "call":
            turns.append((ev, _arg_source(buf, str(ev["body"].get("tool") or ""))))
            buf = []
        elif ev["kind"] in ("claim", "task.note", "task.end", "task.take", "msg", "task.add"):
            buf.append(ev)
    user = prompt if isinstance(prompt, str) else json.dumps(prompt, ensure_ascii=False, default=str)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _FRONTIER_SYSTEM, "loss_mask": 0},
        {"role": "user", "content": user, "loss_mask": 0},
    ]
    seqs: list[int] = []
    for ev, src in turns:
        tool = str(ev["body"].get("tool") or "")
        call_id = f"call_{ev['seq']}"
        messages.append({
            "role": "assistant", "content": "", "loss_mask": 1,
            "tool_calls": [{"id": call_id, "type": "function", "function": {
                "name": tool, "arguments": json.dumps(_tool_args(tool, src), ensure_ascii=False, separators=(",", ":"), default=str),
            }}],
        })
        messages.append({"role": "tool", "tool_call_id": call_id, "name": tool, "content": _tool_obs(ev, src), "loss_mask": 0})
        seqs.append(ev["seq"])
    return messages, seqs


def _align_step_rewards(seqs: list[int], credits: list[dict[str, Any]], agent: str) -> list[float]:
    if not seqs:
        return []
    buckets = [0.0] * len(seqs)
    for credit in credits:
        if credit["agent"] != agent:
            continue
        idx = next((i for i, seq in enumerate(seqs) if seq >= credit["seq"]), len(seqs) - 1)
        buckets[idx] += credit["delta"]
    return [_r(v) for v in buckets]


def _atomic_jsonl(path: str, rows: list[dict[str, Any]]) -> None:
    dest = os.path.abspath(path)
    parent = os.path.dirname(dest) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tz-frontier-", suffix=".jsonl", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":"), allow_nan=False))
                handle.write("\n")
        os.replace(tmp, dest)
    except BaseException:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
        raise


def export_frontier_traces(
    log_path: str, *, prompt: str, global_pass: bool, task_id: str = "", regime: str = "",
    base_regressions: int = 0, rho: float = 0.0, budget: int = 100_000, out_jsonl: str | None = None,
) -> list[dict[str, Any]]:
    """Export one OpenAI tool-call trajectory per agent (`tz.frontier_trace.v1`).

    The record is the veRL / OpenRLHF / SkyRL / Prime `verifiers` row: `messages`
    with `loss_mask` (1 on assistant turns, 0 on system, user, and tool observations),
    `tool_calls`, the decentralized `reward`, `step_rewards`, and `causal_graph`.
    `group_id` is the episode id shared by the team. `out_jsonl` is replaced atomically.
    """
    events, _ = read_log(log_path)
    scored = compute_decentralized_credits(
        log_path, global_pass=global_pass, base_regressions=base_regressions, rho=rho, budget=budget,
    )
    if not events:
        rows: list[dict[str, Any]] = []
    else:
        fleet = next((ev["fleet"] for ev in events if ev.get("fleet")), "episode")
        episode_id = f"{fleet}:{events[0]['seq']}-{events[-1]['seq']}"
        rows = []
        for name, agent in scored["agents"].items():
            messages, seqs = _frontier_turns(events, name, prompt)
            rows.append({
                "schema": _FRONTIER_SCHEMA, "episode_id": episode_id, "task_id": str(task_id or ""),
                "regime": str(regime or ""), "group_id": episode_id, "agent_id": name,
                "role": agent["role"] or "", "seat_id": agent["seat"] or "", "messages": messages,
                "reward": agent["reward"], "global_pass": 1 if global_pass else 0, "outcome_reward": agent["outcome_reward"],
                "shaping_breakdown": dict(agent["shaping_breakdown"]),
                "step_rewards": _align_step_rewards(seqs, scored["step_credits"], name),
                "causal_graph": dict(agent["causal_graph"]), "usage": dict(agent["usage"]),
            })
    if out_jsonl is not None:
        _atomic_jsonl(out_jsonl, rows)
    return rows

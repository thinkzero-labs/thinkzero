"""Seats, agent sync state, split state/inbox cursors, and O(log N) sequence buckets."""
import bisect, hashlib
from dataclasses import dataclass
from typing import Any
from .types import make_address

def token_hash(token: str) -> str: return hashlib.sha256(token.encode()).hexdigest()

@dataclass(frozen=True, slots=True)
class Seat:
    id: str; agent: str; role: str | None; token: str; address: str; _fleet: Any
    def call(self, tool: str, args: dict[str, Any] | None = None, **kw: Any) -> dict[str, Any]: return self._fleet.call(self.token, tool, args, **kw)
    def peek(self) -> dict[str, Any]: return self._fleet.peek(self.token)
    def tools(self) -> list[dict[str, Any]]: return self._fleet.tools(self.token)

class Bucket:
    __slots__ = ("seqs", "items")
    def __init__(self) -> None: self.seqs, self.items = [], []
    def add(self, seq: int, item: Any) -> None: self.seqs.append(seq); self.items.append(item)
    def after(self, mark: int) -> list[Any]: return self.items[bisect.bisect_right(self.seqs, mark):]

class SeatStore:
    def __init__(self, fleet_name: str) -> None:
        self.fleet_name, self.seq_id = fleet_name, 0
        self.seats, self.by_token_hash, self.agents, self.roles = {}, {}, {}, set()
        self.buckets = {k: Bucket() for k in ("all", "standing", "high", "collision", "rules")}

    def ensure_agent(self, name: str, role: str | None = None) -> dict[str, Any]:
        if (rec := self.agents.get(name)) is None:
            rec = self.agents[name] = {"name": name, "role": role, "seat": None, "phase": "idle", "last_seq": 0, "last_t": None, "state_mark": 0, "state_ahead": {}, "inbox_mark": 0, "inbox_ahead": {}, "pending_state": None, "pending_inbox": None, "calls": 0}
        elif role is not None:
            rec["role"] = role
        if role:
            self.roles.add(role)
        return rec

    def emit(self, seq: int, kind: str, addr: str, priority: str, head: str, *buckets: str, **extra: Any) -> None:
        item = {"address": addr, "kind": kind, "seq": seq, "priority": priority, "head": head, **extra}
        for name in ("all", *buckets):
            self.buckets[name].add(seq, item)

    def project(self, agent: str, sr: int, ir: int) -> tuple[int, dict[str, int], int, dict[str, int]]:
        ag = self.agents[agent]
        sm, sa, im, ia = ag["state_mark"], dict(ag["state_ahead"]), ag["inbox_mark"], dict(ag["inbox_ahead"])
        if (ps := ag["pending_state"]) and sr >= ps[0] > 0:
            for addr, s in ps[1]:
                sa[addr] = max(sa.get(addr, 0), s)
            if (target := max(sr, ps[3]) if ps[2] else ps[3]) > sm:
                sm, sa = target, {a: s for a, s in sa.items() if s > target}
        elif sr > sm and ps is None:
            sm, sa = sr, {a: s for a, s in sa.items() if s > sr}
        if (pi := ag["pending_inbox"]) and ir >= pi[0] > 0:
            for addr, s in pi[1]:
                ia[addr] = max(ia.get(addr, 0), s)
        return sm, sa, im, ia

    def fold(self, ev: dict[str, Any]) -> None:
        kind, body, seq, t = ev["kind"], ev["body"], ev["seq"], ev["t"]
        if kind == "seat.join":
            sid, ag_name, role = body["seat"], body["agent"], body.get("role")
            self.seq_id = max(self.seq_id, int(sid[1:]) if sid[1:].isdigit() else self.seq_id + 1)
            if body.get("reopen") and sid in self.seats:  # the same connection, closed on purpose, calling again
                self.seats[sid].update(phase="idle", last_seq=seq, last_t=t, reopened_seq=seq, gone_why=None, closed=False)
            else:
                for old in self.seats.values():  # a new join: the agent's older closed connections stay gone
                    if old["agent"] == ag_name and old.get("closed"):
                        old["closed"] = False
                self.seats[sid] = {"id": sid, "address": make_address(self.fleet_name, "seat", sid), "agent": ag_name, "role": role, "harness": body.get("harness"), "token_hash": body["token_hash"], "phase": "idle", "joined_seq": seq, "joined_t": t, "last_seq": seq, "last_t": t, "gone_why": None, "last_task": None, "calls": 0, "last_state_out": 0, "last_inbox_out": 0}
            self.by_token_hash[body["token_hash"]] = sid
            self.ensure_agent(ag_name, role).update(seat=sid, phase="idle", last_seq=seq, last_t=t, closed=None)
        elif kind in ("seat.gone", "seat.phase") and (seat := self.seats.get(body.get("seat", ""))):
            phase = "gone" if kind == "seat.gone" else body["phase"]
            shut = kind == "seat.gone" and bool(body.get("closed"))
            again = shut and (seat["phase"] != "gone" or bool(seat.get("closed")))  # its token opens it again only if the close ended it: one the daemon gave up on stays gone
            seat.update(phase=phase, last_seq=seq, last_t=t, **({"gone_why": body.get("why"), "closed": again} if kind == "seat.gone" else {}))
            if (ag := self.agents.get(seat["agent"])) and ag["seat"] == seat["id"]:
                ag["phase"] = phase
            if ag and shut:  # closed on purpose, by itself or a captain: nobody reads its mail until it calls again
                ag["closed"] = body.get("why") or "closed"
        elif kind == "call":
            seat, sr, ir = self.seats[body["seat"]], body.get("state_receipt", 0), body.get("inbox_receipt", 0)
            ag = self.agents[seat["agent"]]
            sm, sa, _, ia = self.project(seat["agent"], sr, ir)
            n = 1 + sum(k for _, k in body.get("quiet", ()))  # a written call also counts the quiet calls left out before it
            ag.update(state_mark=sm, state_ahead=sa, inbox_ahead=ia, calls=ag["calls"] + n, last_seq=seq, last_t=t)
            if ag["pending_inbox"] and ir >= ag["pending_inbox"][0] > 0:
                ag["pending_inbox"] = None
            ag["pending_state"] = (seq, body.get("told_state", []), bool(body.get("complete_state", True)), int(body.get("scanned_to", seq)))
            if told_in := body.get("told_inbox", []):
                ag["pending_inbox"], seat["last_inbox_out"] = (seq, told_in), seq
            elif ir > seat["last_inbox_out"]:
                seat["last_inbox_out"] = ir
            seat.update(last_state_out=seq, calls=seat["calls"] + n, last_seq=seq, last_t=t)
        elif kind == "rules":
            self.emit(seq, "rules", make_address(self.fleet_name, "rules", str(seq)), "standing", f"rules -> {body.get('name', 'custom')}", "rules", "standing", agent=ev["agent"])

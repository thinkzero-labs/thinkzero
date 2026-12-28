"""Private/role/task/board messaging with ask/re threads, batch `recv`, and split inbox cursors."""
from __future__ import annotations
import hashlib
import time
from collections import deque
from datetime import datetime
from typing import TYPE_CHECKING, Any
from .claims import check_board_access, clean_board
from .search import SearchIndex
from .seats import Bucket, SeatStore
from .tasks import TaskStore
from .types import SYSTEM, SYSTEM_NAMES, NOT_YOURS, Caller, head_line, check_json, make_address, parse_address, require, valid_key, valid_name

if TYPE_CHECKING:
    from .fleet import Fleet

def _msg_view(m: dict[str, Any], full: bool) -> dict[str, Any]:
    return dict(m) if full else {k: v for k, v in m.items() if k in ("id", "address", "seq", "t", "from", "to", "body") or (v not in (None, False) and k not in ("target_kind", "target"))}

class MessageStore:
    def __init__(self, fleet_name: str, seats: SeatStore, tasks: TaskStore, search: SearchIndex) -> None:
        self.fleet_name, self.seats, self.tasks, self.search, self.seq_id = fleet_name, seats, tasks, search, 0
        self.messages, self.by_key, self.by_target, self.by_board, self.by_task, self.open_asks, self.sent, self.closes = {}, {}, {}, {}, {}, {}, {}, {}  # closes: a message id to the asks it answered
        self.members: dict[str, str] = {}  # the fleet's member seats, shared with State

    def send(self, fleet: Fleet, caller: Caller, to: str, body: object, re: str | None = None, ask: bool = False, wake: bool = False, key: str | None = None, expires: float | None = None, notice: bool = False, thread: str | None = None) -> str:
        require(valid_key(key), "message key must be a non-empty string of up to 256 chars with no line break, tab or control character")
        require(thread is None or (isinstance(thread, str) and bool(tid := self.tasks.resolve_id(thread, caller)) and fleet._sees(caller, self.tasks.tasks[tid]["address"])), NOT_YOURS)  # a link to a task thread; the audience stays `to`
        if key and (ex := self.by_key.get((caller.agent, key))) and not (old := self.messages[ex])["cancelled"]:  # a retry gets the first answer. Other words are a new message, never dropped in silence
            raw, was = check_json(body), old["body"]
            same = hashlib.sha256(raw).hexdigest() == was["sha"] if isinstance(was, dict) and "$value" in was else raw == check_json(was)
            aim = SYSTEM if isinstance(to, str) and to in SYSTEM_NAMES else to
            require(same and (aim, re, bool(ask), bool(wake)) == (old["to"], old["re"], old["ask"], old["wake"]), f"this key already sent {old['address']}, which is not the same message, so nothing was sent. Use a new key")
            return old["address"]
        lim, win = fleet.state.limits, float(fleet.state.limits.get("wake_window_s") or 3600.0)
        cut, sent = time.time() - win, self.sent.setdefault(caller.agent, deque())
        while sent and sent[0] <= cut:  # a flood guard, not a lifetime cap: only sends inside the window count
            sent.popleft()
        require(lim.get("messages") is None or len(sent) < lim["messages"], f"message limit ({lim.get('messages')} per {win:g} s) per sender reached. Wait and send again")  # type: ignore[operator]
        require(isinstance(to, str) and bool(to.strip()), "message recipient `to` must be a non-empty string")
        if to.startswith("#"):
            tgt, tk = clean_board(to), "board"
            check_board_access(caller, tgt, fleet.state._boards)
        elif (p := parse_address(self.fleet_name, to)) is not None:
            require(p[0] == "task" and p[1] in self.tasks.tasks and fleet._sees(caller, to), NOT_YOURS)
            tk, tgt = "task", p[1]
        else:
            to = SYSTEM if to in SYSTEM_NAMES else to
            require(to != SYSTEM or re is not None or any(m["from"] == SYSTEM for m in self.owed(caller.agent)), f"{SYSTEM} is the program and reads only replies to its own asks. Send to an agent by name: tz agents lists them")
            require(to == SYSTEM or valid_name(to), f"invalid recipient {to!r}")
            shut = None if caller.program else (self.seats.agents.get(to) or {}).get("closed")
            require(not (shut and wake), f"agent {to} is closed ({shut}). A wake would restart a seat closed on purpose. Send without --wake: the mail waits and it reads it when it returns")
            tk, tgt = ("agent" if (to == SYSTEM or to in self.seats.agents) else ("role" if to in self.seats.roles else "name")), to
        require(re is None or (bool(pr := parse_address(self.fleet_name, re)) and pr[0] == "msg" and fleet._sees(caller, re)), NOT_YOURS)
        exp_at, mid = (None if expires is None else (float(expires) if float(expires) > 1e9 else time.time() + float(expires))), f"m{self.seq_id + 1}"
        fleet._append("msg", {"id": mid, "to": to, "target_kind": tk, "target": tgt, "body": fleet._stash(body, caller), "re": re, "ask": bool(ask), "wake": bool(wake), "key": key, "expires_at": exp_at, **({"notice": True} if notice else {}), **({"thread": tid} if thread else {})}, agent=caller.agent, task=tgt if tk == "task" else None)
        return self.messages[mid]["address"]

    def recv(self, fleet: Fleet, caller: Caller, board: str | None = None, wait: float = 0, inbox_cursor: tuple[int, dict[str, int]] | None = None, *, all: bool = False, limit: int = 1) -> Any:
        require(type(limit) is int and limit >= 1, "limit must be >= 1")
        bname, batch = clean_board(board), (bool(all) or limit > 1)
        check_board_access(caller, bname, fleet.state._boards)
        wait_s = min(max(0.0, float(wait)), float(fleet.state.limits.get("wait") or 600))
        deadline = time.monotonic() + wait_s if wait_s > 0 else None
        while True:
            im, ia = inbox_cursor if inbox_cursor is not None else ((ag := self.seats.ensure_agent(caller.agent, caller.role))["inbox_mark"], ag["inbox_ahead"])
            if unread := self.unread(caller, fleet.state._boards, im, ia, board=bname):
                picked = unread if all else unread[:limit]
                for m in (picked if caller.program and inbox_cursor is None else ()):
                    fleet._append("msg.read", {"address": m["address"], "seq": m["seq"]}, agent=caller.agent)
                return [_msg_view(m, caller.program) for m in picked] if batch else _msg_view(picked[0], caller.program)
            if deadline is None or fleet.log._fd is None or (rem := deadline - time.monotonic()) <= 0:
                return [] if batch else None
            fleet._cond.wait(rem)

    def fold(self, ev: dict[str, Any]) -> None:
        kind, body, seq = ev["kind"], ev["body"], ev["seq"]
        if kind == "msg":
            mid, tk, tgt, addr = body["id"], body["target_kind"], body["target"], make_address(self.fleet_name, "msg", body["id"])
            self.seq_id = max(self.seq_id, int(mid[1:]) if mid[1:].isdigit() else self.seq_id + 1)
            rec = self.messages[mid] = {"id": mid, "address": addr, "seq": seq, "t": ev["t"], "from": ev["agent"], "to": body["to"], "target_kind": tk, "target": tgt, "board": tgt if tk == "board" else None, "task": tgt if tk == "task" else None, "body": body["body"], "re": body.get("re"), "ask": bool(body.get("ask")), "wake": bool(body.get("wake")), "key": body.get("key") if isinstance(body.get("key"), str) else None, "expires_at": body.get("expires_at"), "answered_by": None, "cancelled": False, "thread": body.get("thread")}
            ts = datetime.fromisoformat(str(ev["t"])).timestamp() if isinstance(ev.get("t"), str) else time.time()
            self.sent.setdefault(rec["from"], deque()).append(ts)
            if rec["key"]:
                self.by_key[(rec["from"], rec["key"])] = mid
            (self.by_board if tk == "board" else (self.by_task if tk == "task" else self.by_target)).setdefault(tgt, Bucket()).add(seq, mid)
            if rec["ask"] and tk in ("agent", "name"):
                self.open_asks.setdefault(tgt, set()).add(mid)
            p = self.messages.get(pr[1]) if rec["re"] and (pr := parse_address(self.fleet_name, rec["re"])) else None
            rec["thread"] = rec["thread"] or rec["task"] or (p and p["thread"])  # a reply stays in its question's thread
            if p and p["from"] != ev["agent"] and (ag := self.seats.agents.get(ev["agent"])):  # naming it in `re` proves the sender has it: it is read, recv or not
                ag["inbox_ahead"][p["address"]] = p["seq"]
            direct = tk in ("agent", "name") and not body.get("notice") and not (p and p["ask"])  # no `re`, or `re` on a plain message: a direct reply also answers the oldest ask owed to that seat. A notice answers none
            for q in (p, next((m for m in self.owed(rec["from"]) if m["id"] != mid and m["from"] == tgt), None) if direct else None):
                if q and q["answered_by"] is None and not q["cancelled"]:
                    q["answered_by"] = addr
                    self.closes.setdefault(mid, []).append(q["id"])
                    self.open_asks.get(q["target"], set()).discard(q["id"])
            self.search.put(addr, "msg", "msg", seq, ev["agent"], rec["key"], [], "open", head_line(rec["body"]), rec["body"])
        elif kind == "msg.cancel" and (m := self.messages.get(body["id"])) and not m["cancelled"]:
            m["cancelled"] = True
            self.open_asks.get(m["target"], set()).discard(m["id"])
            self.search.drop(m["address"])
        elif kind == "msg.read":
            self.seats.ensure_agent(ev["agent"])["inbox_ahead"][body["address"]] = body["seq"]
            self.advance_inbox_mark(ev["agent"], set())

    def unread(self, caller: Caller, boards: dict[str, frozenset[str]], i_mark: int, i_ahead: dict[str, int], *, board: str | None = None, now: float | None = None) -> list[dict[str, Any]]:
        t_now, cands = time.time() if now is None else now, []
        if board is not None:
            cands.extend(self.by_board[board].after(i_mark) if board in self.by_board else ())
        else:
            for k in (caller.agent, caller.role if caller.role and caller.role != caller.agent and caller.role not in self.seats.agents else None):
                cands.extend(self.by_target[k].after(i_mark) if k in self.by_target else ())
            for tid in self.tasks.open_held.get(caller.agent, ()):
                cands.extend(self.by_task[tid].items if tid in self.by_task else ())
            for bn, mem in (() if caller.program else boards.items()):
                cands.extend(self.by_board[bn].after(i_mark) if (caller.agent in mem or caller.role in mem) and bn in self.by_board else ())
        return sorted([m for mid in dict.fromkeys(cands) if not (m := self.messages[mid])["cancelled"] and m["seq"] > (0 if m["target_kind"] == "task" else i_mark) and m["address"] not in i_ahead and (m["expires_at"] is None or t_now < m["expires_at"]) and not (m["from"] == caller.agent and (m["target_kind"] in ("board", "role") or (m["target_kind"] == "name" and m["target"] != caller.agent))) and self._heeds(caller.agent, m)], key=lambda x: x["seq"])

    def _heeds(self, agent: str, m: dict[str, Any]) -> bool:
        """An invited machine's mail is data for the hub's seats: never in their inbox, never owed, never a wake. The brief lists it."""
        return m["from"] not in self.members or agent in self.members

    def advance_inbox_mark(self, agent: str, member_boards: set[str]) -> None:
        if not (ag := self.seats.agents.get(agent)) or not ag["inbox_ahead"]:
            return
        im, ahead, role, new_mark = ag["inbox_mark"], ag["inbox_ahead"], ag["role"], ag["inbox_mark"]
        buckets = [self.by_target.get(agent), self.by_target.get(role) if role and role not in self.seats.agents else None, *(self.by_board.get(b) for b in member_boards)]
        for mid in sorted({m for b in buckets if b for m in b.after(im)}, key=lambda x: self.messages[x]["seq"]):
            m = self.messages[mid]
            if not (m["cancelled"] or m["address"] in ahead or (m["target_kind"] in ("board", "role") and m["from"] == agent)):
                break
            new_mark = max(new_mark, m["seq"])
        if new_mark > im:
            ag.update(inbox_mark=new_mark, inbox_ahead={a: s for a, s in ahead.items() if s > new_mark or ((p := parse_address(self.fleet_name, a)) and p[1] in self.messages and self.messages[p[1]]["target_kind"] == "task")})

    def owed(self, agent: str) -> list[dict[str, Any]]:
        """Open asks this seat must answer, oldest first: sent to it, or posted on a task it holds."""
        on_tasks = (mid for tid in self.tasks.open_held.get(agent, ()) for mid in (self.by_task[tid].items if tid in self.by_task else ()))
        return sorted((m for i in (*self.open_asks.get(agent, ()), *on_tasks) if (m := self.messages[i])["ask"] and m["from"] != agent and not m["cancelled"] and m["answered_by"] is None and self._heeds(agent, m)), key=lambda m: m["seq"])

    def preview(self, unread: list[dict[str, Any]], exclude: set[str] = frozenset()) -> tuple[int, list[dict[str, Any]]]:
        items = [m for m in unread if m["address"] not in exclude] if exclude else unread
        return len(items), [{"address": m["address"], "from": m["from"], "ask": m["ask"], "head": head_line(m["body"])} for m in items[:5]]

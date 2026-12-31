"""Keyed singleton claims, atomic `if_seq` CAS, `question` claims, cites, and board walls."""
import hashlib
from typing import Any, Iterable
from .values import is_ref
from .search import SearchIndex
from .seats import SeatStore
from .types import CLAIM_KINDS, NOT_YOURS, PRIORITIES, SWITCHES, Caller, about_list, head_line, make_address, parse_address, require, scopes_intersect, valid_key

def clean_board(board: object) -> str | None:
    require(board is None or (isinstance(board, str) and bool(board.strip())), "board must be a non-empty string or None")
    return None if board is None else str(board).lstrip("#")

def check_board_access(caller: Caller, bname: str | None, boards: dict[str, frozenset[str]]) -> None:
    require(bname is None or ((m := boards.get(bname)) is not None and (caller.program or caller.agent in m or caller.role in m)), NOT_YOURS)

class ClaimStore:
    def __init__(self, fleet_name: str, seats: SeatStore, search: SearchIndex) -> None:
        self.fleet_name, self.seats, self.search = fleet_name, seats, search
        self.claims, self.by_board_key, self.key_last_seq, self.active_contracts = {}, {}, {}, {}

    def switchers(self) -> list[str]:
        """The seats that a seat with the steer right let set the two switches: the first line of `rule/switches`, as `seats: dana`."""
        r = self.claims.get(self.by_board_key.get((None, "rule/switches"), ""), {})
        line = r["body"].partition("\n")[0] if r and r["kind"] == "decision" and isinstance(r["body"], str) else ""
        return [n.strip() for n in line[6:].split(",") if n.strip()] if line.startswith("seats:") else []

    def publish(self, fleet: Any, caller: Caller, claim: dict[str, Any], board: str | None = None, key: str | None = None, about: Iterable[str] = (), if_seq: int | None = None) -> str:
        require(isinstance(claim, dict), "claim must be a dict")
        kind, priority = claim.get("kind"), claim.get("priority", "low")
        require(kind in CLAIM_KINDS and priority in PRIORITIES, f"invalid claim kind={kind!r} or priority={priority!r}")
        bname = clean_board(board if board is not None else claim.get("board"))
        check_board_access(caller, bname, fleet.state._boards)
        key_val = key if key is not None else claim.get("key")
        switch = bname is None and key_val in SWITCHES and caller.agent in self.switchers()
        require((kind != "decision" and priority != "standing") or caller.may("steer") or switch, "decision and standing claims require steer right")
        require(bname is not None or not str(key_val or "").startswith("allow/") or caller.may("steer"), f"{key_val} is a person's yes: ask a captain of this fleet to write it")
        body, raw_cites = (claim["body"] if "body" in claim else claim.get("value")), claim.get("cites")
        require(raw_cites is None or (not isinstance(raw_cites, str) and isinstance(raw_cites, (list, tuple))), "cites must be a list of strings")
        cites = list(raw_cites or ())
        require(not (kind == "finding" and body is not None and not cites), "finding claims require non-empty cites")
        for cite in cites:
            require(isinstance(cite, str) and bool(cite) and (not cite.startswith("tz://") or fleet._sees(caller, cite)), NOT_YOURS if isinstance(cite, str) and cite.startswith("tz://") else f"invalid cite {cite!r}")
        require(valid_key(key_val), "claim key must be a non-empty string of up to 256 chars with no line break, tab or control character")
        require(caller.program or not str(key_val).startswith("member/"), "member/ records are written by the hub alone: they mark the seats of invited machines")
        if (check := getattr(fleet, "member_check", None)) is not None and (why := check(caller.agent, "$record", {"kind": kind, "priority": priority, "board": bname, "key": key_val})):
            require(False, why)  # a member machine's seat: checked on the key as parsed, wherever it came from
        require(not str(key_val or "").startswith("handoff/") or bname is not None or key_val == f"handoff/{caller.agent}" or caller.may("steer"), f"{key_val} belongs to seat {str(key_val)[8:]}")
        about_l = about_list(about if about else claim.get("about"))
        pins = claim.get("pins", {})
        require(isinstance(pins, dict) and "$value" not in pins and all(p in about_l and isinstance(h, str) and len(h) in (40, 64) and all(c in "0123456789abcdef" for c in h) for p, h in pins.items()), "invalid about blob pins")
        if (cas := if_seq if if_seq is not None else claim.get("if_seq")) is not None:
            require(type(cas) is int and cas >= 0, "if_seq must be a non-negative integer")
            require(not (key_val is not None and (last := self.key_last_seq.get((bname, key_val))) and last[0] > cas), f"CAS conflict: {(self.key_last_seq.get((bname, key_val)) or (0, ''))[1]} at seq {(self.key_last_seq.get((bname, key_val)) or (0, ''))[0]} > if_seq {cas}")
            if hit := next((c for c in self.active_contracts.values() if about_l and c["board"] == bname and c["seq"] > cas and c["about"] and scopes_intersect(about_l, c["about"])), None):
                require(False, f"CAS conflict: {hit['address']} at seq {hit['seq']} > if_seq {cas}")
        old = None
        replaces = claim.get("replaces")
        if key_val is not None and (ex_cid := self.by_board_key.get((bname, key_val))):
            require(not claim.get('create_only'), f'key {key_val!r} already exists; refresh and retry')
            require(replaces in (None, ex_addr := self.claims[ex_cid]["address"]), f"key {key_val!r} is held by {ex_addr}, not {replaces}")
            replaces = ex_addr
        if replaces is not None:
            require(bool((p := parse_address(self.fleet_name, replaces)) and p[0] == "claim" and p[1] in self.claims and fleet._sees(caller, replaces) and self.claims[p[1]]["board"] == bname), NOT_YOURS)
            old = self.claims[p[1]]  # type: ignore[index]
            asked = body is None and old["kind"] == "question" and str(old["key"] or "").startswith(f"ask/{caller.agent}/")  # the seat an ask names may close it: its reply is the answer
            require(old["replaced_by"] is None and (caller.may("steer") or (switch and old["key"] == key_val) or (old["priority"] != "standing" and old["kind"] != "decision" and old["agent"] == caller.agent) or asked), f"{replaces} is already replaced" if old["replaced_by"] is not None else "insufficient rights to replace claim")
        else:
            require(body is not None, "withdrawing a claim requires replaces or an existing key")
        cid = hashlib.sha256(f"{fleet.state.salt}:{fleet.log.seq + 1}:{caller.agent}:{bname}:{key_val}:{kind}".encode()).hexdigest()[:16]
        fleet._append("claim", {"id": cid, "kind": kind, "priority": priority, "board": bname, "key": key_val, "about": about_l, **({"pins": pins} if pins else {}), "cites": cites, "replaces": replaces, "if_seq": cas, "body": fleet._stash(body, caller) if body is not None else None}, agent=caller.agent, task=self.seats.seats[caller.seat]["last_task"] if caller.seat else None)
        # Closing the record alone leaves the recipient owing a withdrawn question.
        # A citation is not authority: only recall the sender's own direct ask.
        if (body is None and old and bname is None and old["kind"] == "question" and old["agent"] == caller.agent
                and len(old["cites"]) == 1 and (ref := parse_address(self.fleet_name, old["cites"][0])) and ref[0] == "msg"
                and (msg := fleet.state.messages.messages.get(ref[1])) and msg["from"] == caller.agent
                and msg["target_kind"] in ("agent", "name") and msg["ask"] and not msg["cancelled"] and not msg["answered_by"]):
            prefix, _, number = str(old["key"]).rpartition("-")
            if (prefix == f"ask/{msg['to']}/{caller.agent}" and number.isdecimal()
                    and (isinstance(msg['body'], str) or is_ref(msg['body'])) and old['body'] == msg['body']
                    and not any(c['agent'] == caller.agent and c['board'] is None and msg['address'] in c['cites']
                                for c in fleet._asks())):
                fleet._append("msg.cancel", {"id": msg["id"]}, agent=caller.agent)
        return self.claims[cid]["address"]

    def fold(self, ev: dict[str, Any]) -> None:
        body, seq = ev["body"], ev["seq"]
        cid, board, key, replaces, addr = body["id"], body.get("board"), body.get("key"), body.get("replaces"), make_address(self.fleet_name, "claim", body["id"])
        if replaces:
            self.search.drop(replaces)
            if (p := parse_address(self.fleet_name, replaces)) and (old := self.claims.get(p[1])):
                old.update(replaced_by=addr, active=False)
                self.active_contracts.pop(old["id"], None)
                if old["key"] and self.by_board_key.get((old["board"], old["key"])) == old["id"]:
                    self.by_board_key.pop((old["board"], old["key"]), None)
        active = body.get("body") is not None
        rec = self.claims[cid] = {"id": cid, "address": addr, "kind": body["kind"], "priority": body["priority"], "board": board, "key": key, "about": list(body.get("about", ())), "cites": list(body.get("cites", ())), "replaces": replaces, "replaced_by": None, "active": active, "body": body.get("body"), "agent": ev["agent"], "task": ev["task"], "seq": seq, "t": ev["t"]}
        if body.get("pins"):
            rec["pins"] = dict(body["pins"])
        if key is not None:
            self.key_last_seq[(board, key)] = (seq, addr)
            if active: self.by_board_key[(board, key)] = cid
            else: self.by_board_key.pop((board, key), None)
        if active:
            if rec["priority"] == "standing" or rec["kind"] == "decision":
                self.active_contracts[cid] = rec
            head = head_line(rec["body"])
            self.seats.emit(seq, "claim", addr, rec["priority"], head, *((rec["priority"],) if rec["priority"] in ("standing", "high") else ()), subkind=rec["kind"], board=board, key=key, about=rec["about"], agent=ev["agent"])
            self.search.put(addr, "claim", rec["kind"], seq, ev["agent"], key, rec["about"], "active", head, rec["body"], priority=rec["priority"])

    def read_view(self, cid: str) -> dict[str, Any]:
        c = self.claims[cid]
        return {"address": c["address"], "kind": c["kind"], "replaced_by": c["replaced_by"], "seq": c["seq"], "stub": True, **({"session": c["session"]} if "session" in c else {})} if c["replaced_by"] else dict(c)

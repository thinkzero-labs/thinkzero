"""Authenticated worker RPC shared by the Unix and hosted transports."""
from __future__ import annotations

import bisect
import difflib
import hashlib
import hmac
import json
import os
import posixpath
import re
import secrets
import threading
import time
from collections import deque
from datetime import datetime

from ..core.log import read_log
from ..core.types import Caller, Refused, check_json, make_address, whole_folder
from ..core.values import is_ref
from .autostart import _paths_hit
from .leases import MODES, LeaseStore
from ..mcp.detect_harness import clean_harness
from ..mcp.session import PROTOCOL_VERSION, SERVER_INFO, jsonrpc_error, jsonrpc_result, mcp_tool_reply
from .auth import verify_ticket


def spec(name, description, fields, required=()):
    schema = {"type": "object", "properties": {k: {"type": t} for k, t in fields.items()},
              "additionalProperties": False}
    if required:
        schema["required"] = list(required)
    return {"name": name, "description": description, "inputSchema": schema}


TOOLS = [
    spec("tz_claim", "Claim a scope before work. mode: advisory, exclusive or quota. depends_on: {scope: etag} you built on.",
         {"scope": "string", "intent": "string", "mode": "string", "capacity": "integer", "depends_on": "object", "ttl_ms": "integer"}, ["scope"]),
    spec("tz_done", "Release a scope after work. etag names the version you made; produces lists other scopes it also sets.",
         {"scope": "string", "summary": "string", "etag": "string", "produces": "array"}, ["scope"]),
    spec("tz_post", "Post to key:K, ask:A or agent:A.", {"to": "string", "text": "string", "reply_to": "string"}, ["to", "text"]),
    spec("tz_sync", "Read changes, inbox, key:K, find:Q or free:S.", {"selector": "string", "wait_ms": "integer", "ack": "boolean"}),
]
SCHEME = re.compile(r"[a-z][a-z0-9+.-]{0,31}")
SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in TOOLS}
PAGE = 16
TRIES = 3  # failed resumes of the same mail before a driver stops being offered it
IDLE, BUSY = 45, 15  # seconds a driver is believed alive after its last call: while it waits, and while its command runs


def harness_of(fleet, agent):
    """The harness of `agent`, from its current seat. Missing or unsafe names are `unknown`."""
    seats = fleet.state.seats
    seat = seats.seats.get((seats.agents.get(agent) or {}).get("seat") or "") or {}
    return clean_harness(seat.get("harness"))


def window_s(limits):
    return float((limits or {}).get("wake_window_s") or 3600.0)


def check_harness_wakes(limits):
    """Refuse a harness_wakes table that is not harness -> non-negative int or null."""
    table = (limits or {}).get("harness_wakes")
    if table is None:
        return
    check(isinstance(table, dict), "harness_wakes must be an object of harness to cap")
    named: dict[str, str] = {}
    for name, cap in table.items():
        harness = clean_harness(name)
        check(harness != "unknown" or name == "unknown", f"harness_wakes: {name!r} is not a harness name")
        check(harness not in named, f"harness_wakes names {harness} twice: {named.get(harness)!r} and {name!r}")
        named[harness] = name
        check(cap is None or (type(cap) is int and cap >= 0), f"harness_wakes[{name!r}] must be a non-negative integer or null")


def cap_for(limits, harness):
    """Wakes this harness may offer in one window. None means no cap. Only harness_wakes sets a cap."""
    check_harness_wakes(limits)
    table = (limits or {}).get("harness_wakes")
    name = clean_harness(harness)
    return next((cap for key, cap in (table or {}).items() if clean_harness(key) == name), None)


def check(ok, message):
    if not ok:
        raise ValueError(message)


def scope_name(raw):
    scheme, sep, rest = raw.partition("://") if isinstance(raw, str) else ("", "", "")
    if sep:  # a resource that is not a file: gpu://host/0, branch://main
        check(len(raw) <= 512 and SCHEME.fullmatch(scheme) and rest and not any(c in rest for c in ("\x00", "\\", "://"))
              and ".." not in rest.split("/"), "scope must be a workspace-relative path or scheme://name")
        return whole_folder(raw)
    check(isinstance(raw, str) and 0 < len(raw) <= 512 and not raw.startswith("/")
          and not any(c in raw for c in ("\x00", "\\")) and ".." not in raw.split("/"),
          "scope must be a workspace-relative path or scheme://name")
    return posixpath.normpath(whole_folder(raw))


def closest(keys, target):
    return difflib.get_close_matches(target, sorted(set(keys)), n=3, cutoff=0.45)


def bounded_ms(value):
    check(type(value) is int and 0 <= value <= 600_000, "timeout_ms must be 0..600000")
    return value / 1000


def ttl_seconds(value):
    check(type(value) is int and 100 <= value <= 86_400_000, "ttl_ms must be 100..86400000")
    return value / 1000


class WorkerWorld:
    """All checks, effects and receipts serialize on the existing fleet writer lock."""

    def __init__(self, fleet, key):
        self.fleet, self.key = fleet, key
        self.log_id = hashlib.sha256(fleet.state.salt.encode()).hexdigest()[:24]
        self.changed = threading.Condition(fleet._lock)
        self.leases_changed = threading.Condition(fleet._lock)
        self.waits = {}
        self.early_cancels = {}
        self.wait_context = threading.local()
        self.store = LeaseStore(fleet.name, os.path.dirname(fleet.folder), live=fleet)
        self.seqs, self.items = [], []
        self.requests, self.marks, self.drivers, self.offers, self.landed, self.failed, self.lost = {}, {}, {}, {}, {}, {}, {}
        self.closed, self.since = False, time.monotonic()
        self.offer_times = {}  # harness -> when each wake of that harness was offered to a driver
        self.seat_harness = {}  # agent -> harness at the last seat.join, so replay counts an offer under the harness of that moment
        check_harness_wakes(fleet.state.limits)
        with fleet._lock:
            for event in read_log(fleet.path)[0]:
                self.fold(fleet, event)
            self.detach = fleet.guard(self.fold)
        threading.Thread(target=self.watch, name="tz-wake-watch", daemon=True).start()

    def fold(self, fleet, event):
        kind, b, seq, agent = event["kind"], event["body"], event["seq"], event["agent"]
        if kind == "resource.tx":
            self.leases_changed.notify_all()  # the fleet lock is held: every lease change is a log line
        elif kind in ("msg", "claim"):
            self.seqs.append(seq)
            self.items.append((kind, b["id"], b.get("key")))
        elif kind == "worker.intent":
            self.requests[agent, b["id"]] = (b["digest"], None)
        elif kind == "worker.result":
            self.requests[agent, b["id"]] = (b["digest"], b["result"])
        elif kind == "worker.ack":
            self.marks[agent] = max(self.marks.get(agent, 0), b["next"])
        elif kind == "seat.join":
            if b.get("agent"):
                self.seat_harness[b["agent"]] = clean_harness(b.get("harness"))
        elif kind == "worker.offer":
            self.offers[agent] = b
            harness = self.seat_harness.get(agent) or harness_of(fleet, agent)
            if cap_for(fleet.state.limits, harness) is not None:
                when = datetime.fromisoformat(str(event["t"])).timestamp() if isinstance(event.get("t"), str) else time.time()
                times = self.offer_times.setdefault(harness, deque())
                times.append(when)
                cut = time.time() - window_s(fleet.state.limits)
                while times and times[0] <= cut:
                    times.popleft()
        elif kind == "worker.lost":  # its driver went silent. The offer stays open
            self.lost[agent] = b["id"]
        elif kind == "worker.landed":
            self.offers.pop(agent, None)
            self.failed.pop(agent, None)
            self.landed[agent] = b["through"]
        elif kind == "worker.release":  # the resume failed: the offer is closed and its mail waits again
            self.offers.pop(agent, None)
            through, tries = self.failed.get(agent, (0, 0))
            self.failed[agent] = (b["through"], tries + 1 if through == b["through"] else 1)
        else:
            if kind not in ("msg.cancel", "msg.read", "seat.gone", "fleet.close"):
                return
        self.changed.notify_all()

    def close(self):
        with self.changed:
            self.closed = True
            self.changed.notify_all()
            self.leases_changed.notify_all()
            self.detach()

    def watch(self):
        """Log once that the driver of an open offer stopped calling. A reader of the log cannot otherwise tell a long task from a dead driver."""
        with self.changed:
            while not self.closed:
                now, due = time.monotonic(), None
                for agent, offer in list(self.offers.items()):
                    if self.lost.get(agent) == offer["id"]:
                        continue
                    until = self.drivers.get(agent, (None, self.since + BUSY))[1]  # no driver on record: the daemon restarted
                    if until <= now:
                        try:
                            self.event("worker.lost", offer, agent)
                            continue
                        except (OSError, Refused, ValueError):  # a full disk, a closing fleet: try again later, keep watching
                            until = now + BUSY
                    due = until if due is None else min(due, until)
                self.changed.wait(None if due is None else due - now)

    def event(self, kind, body, agent):
        self.fleet._append(kind, body, agent=agent)
        os.fsync(self.fleet.log._fd)

    def _visible_item(self, caller, index):
        kind, iid, key = self.items[index]
        addr = make_address(self.fleet.name, kind, iid)
        if not self.fleet._sees(caller, addr):
            return None
        if kind == "msg":
            m = self.fleet.state.messages.messages[iid]
            if m["from"] == caller.agent or m["cancelled"]:
                return None
            return [self.seqs[index], "ask" if m["ask"] and not m["answered_by"] else "mail", addr]
        if not key:
            return None
        c = self.fleet.state.claims.claims[iid]
        if c["agent"] == caller.agent or c["replaced_by"]:
            return None
        return [self.seqs[index], "changed" if c["active"] else "withdrawn", key]

    def unread(self, caller):
        s = self.fleet.state
        a = s.seats.ensure_agent(caller.agent, caller.role)
        return s.messages.unread(caller, s._boards, a["inbox_mark"], a["inbox_ahead"])

    def receipt(self, agent, start, end, mail):
        body = [self.log_id, agent, start, end, mail]
        signature = hmac.new(self.key, json.dumps(body).encode(), "sha256").hexdigest()
        return [start, end, mail, signature]

    def ack(self, caller, receipt):
        check(isinstance(receipt, list) and len(receipt) == 4, "invalid receipt")
        start, end, mail, sig = receipt
        check(type(start) is int and type(end) is int and isinstance(sig, str)
              and (mail is None or isinstance(mail, str)), "invalid receipt")
        check(hmac.compare_digest(self.receipt(caller.agent, start, end, mail)[3], sig), "invalid receipt")
        old = self.marks.get(caller.agent, 0)
        check(start <= old, "out-of-order receipt")
        if mail:
            m = next((m for m in self.unread(caller) if m["address"] == mail), None)
            if m:
                self.event("msg.read", {"address": mail, "seq": m["seq"]}, caller.agent)
        # Membership can make an older ask visible after this receipt was issued.
        for m in self.unread(caller):
            if m["ask"] and not m["answered_by"]:
                end = min(end, m["seq"] - 1)
                break
        if end > old:
            self.event("worker.ack", {"next": end}, caller.agent)
        return {"outcome": "acknowledged", "next": self.marks.get(caller.agent, 0)}

    def delta(self, caller, since, delivered=None):
        start = self.marks.get(caller.agent, 0)
        if since is not None:
            check(type(since) is int and 0 <= since <= self.fleet.seq, "invalid since")
            start = min(since, start)
        head = self.fleet.seq
        # Receipt/diagnostic events must never create a stream of empty ACKs.
        end = max(start, self.seqs[-1] if self.seqs else 0)
        items, more = [], False
        for index in range(bisect.bisect_right(self.seqs, start), len(self.seqs)):
            item = self._visible_item(caller, index)
            if item:
                if len(items) == PAGE:
                    end, more = item[0] - 1, True
                    break
                items.append(item)
        for m in self.unread(caller):
            if m["ask"] and not m["answered_by"] and m["address"] != delivered and m["seq"] <= end:
                end = max(start, m["seq"] - 1)
                more = True
                break
        return {"delta": {"from": start, "next": end, "head": head, "more": more, "items": items},
                "receipt": self.receipt(caller.agent, start, end, delivered)}

    def subscribe(self, caller, params):
        until = params.get("until")
        check(isinstance(until, dict) and len(until) == 1, "one wait predicate required")
        kind, target = next(iter(until.items()))
        check(kind in ("free", "topic", "changed", "inbox", "reply") and isinstance(target, str), "invalid predicate")
        since = params.get("since", self.fleet.seq)
        check(type(since) is int and 0 <= since <= self.fleet.seq, "invalid since")
        deadline = time.monotonic() + bounded_ms(params.get("timeout_ms", 120000))
        if kind == "topic":
            # A bare legacy topic means a key unless a lease actually names it.
            path = scope_name(target)
            known = any(_paths_hit([path], r["paths"]) for r in self.store.reap()["leases"].values())
            kind = "free" if known else "changed"
            if not known:
                target = params.get("topic_key", target)
                check(isinstance(target, str), "invalid key")
        condition = self.leases_changed if kind == "free" else self.changed
        while not self.closed:
            self.check_cancelled()
            delay = deadline - time.monotonic()
            if kind == "free":
                real = target.startswith("/") and len(target) <= 512 and "\x00" not in target and ".." not in target.split("/")
                scope = posixpath.normpath(target) if real else scope_name(target)  # a file behind a link is held under its real path; waiting on it reads no file
                held = {lid: r for lid, r in self.store.reap()["leases"].items() if r["status"] == "live" and _paths_hit([scope], r["paths"])}
                holders, rs = [r for r in held.values() if r["seat"] != caller.agent], self.fleet.state.resources
                ready = not holders or (not params.get("alone") and all(lid in rs.grants for lid in held) and rs.has_place(scope, caller.agent, [rs.grants[lid] for lid in held], members=self.fleet.state.members))  # a quota frees one place at a time
                if holders:
                    delay = min(delay, max(0.001, min(r["updated_t"] + r["ttl"] for r in holders) - time.time()))
            elif kind == "inbox":
                ready = bool(self.unread(caller))
            elif kind == "reply":
                msg = self.fleet.read(target, _caller=caller)
                check(msg.get("ask"), "reply predicate needs an ask")
                ready = bool(msg.get("answered_by") or msg.get("cancelled"))
            else:
                start = bisect.bisect_right(self.seqs, since)
                hit = next(((key, self.seqs[start + n]) for n, (typ, iid, key) in enumerate(self.items[start:])
                            if typ == "claim" and key and (key == target or (target.endswith("/") and key.startswith(target)))
                            and self.fleet._sees(caller, make_address(self.fleet.name, "claim", iid))), None)
                ready = hit is not None
                if hit:  # the first key that changed after `since`, so a loop that passes its seq back misses none
                    return {"status": "ready", "reason": kind, "head": self.fleet.seq, "key": hit[0], "seq": hit[1]}
            if ready:
                return {"status": "ready", "reason": kind, "head": self.fleet.seq}
            if delay <= 0:
                return {"status": "timeout", "head": self.fleet.seq}
            condition.wait(delay)
        raise ValueError("daemon closed")

    def reach(self, agent):
        if agent in self.offers:
            return "offered" if self.attached(agent) else "delivery_unknown"
        if self.spent(agent, self.pending(agent)):
            return "resume_failed"
        return "queued" if self.attached(agent) else "queued_no_driver"

    def wake_slot(self, agent):
        """Seconds until this seat's harness may offer another wake, 0 when it may now. A wake starts a session, so the
        limit counts offers to a driver, not mail: every offer in the window, retries and answer wakes too, from any
        daemon that wrote the log. The cap is per harness. No cap is the default."""
        limits = self.fleet.state.limits
        harness = harness_of(self.fleet, agent)
        cap, win = cap_for(limits, harness), window_s(limits)
        if cap is None:
            return 0.0
        times = self.offer_times.setdefault(harness, deque())
        now = time.time()
        while times and times[0] <= now - win:
            times.popleft()
        if len(times) < cap:
            return 0.0
        return max(times[0] + win - now, 0.05) if times else win

    def attached(self, agent):
        driver = self.drivers.get(agent)
        return bool(driver and driver[1] > time.monotonic())

    def pending(self, agent):
        store = self.fleet.state.messages
        bucket = store.by_target.get(agent)
        candidates = (store.messages[mid] for mid in bucket.after(self.landed.get(agent, 0))) if bucket else ()
        return [m for m in candidates if m["target_kind"] in ("agent", "name") and (m["wake"] or self.answers(agent, m))
                and not m["cancelled"] and not m["answered_by"]
                and (m["expires_at"] is None or m["expires_at"] > time.time())]

    def answers(self, agent, m):
        # The message that answers an ask this seat sent with --wake wakes it too. The seat asked to be told, so the one
        # who answers need not add --wake. One ask gives one such wake, and none once the seat has read the answer itself.
        store = self.fleet.state.messages
        if not any(a["wake"] and a["from"] == agent for a in map(store.messages.get, store.closes.get(m["id"], ()))):
            return False
        seat = self.fleet.state.seats.agents.get(agent) or {}
        return m["seq"] > seat.get("inbox_mark", 0) and m["address"] not in seat.get("inbox_ahead", {})

    def spent(self, agent, pending):
        # TRIES resumes failed on this mail. It waits in the inbox, and new mail is offered with it.
        through, tries = self.failed.get(agent, (0, 0))
        return tries >= TRIES and bool(pending) and pending[-1]["seq"] <= through

    def driver(self, agent, method, p):
        # pull driver: only the trusted operator process executes its local argv.
        if method == "status":
            return {"status": self.reach(agent), "offer": self.offers.get(agent)}
        if method == "reconcile":
            offer = self.offers.get(agent)
            check(offer and p.get("offer") == offer["id"] and type(p.get("received")) is bool, "name the open offer and say if it was received")
            check(p["received"] or not self.attached(agent), f"a driver still runs this offer. If it was stopped, try again in {BUSY} seconds")
            self.event("worker.landed" if p["received"] else "worker.release", offer, agent)
            if not p["received"]:
                self.drivers.pop(agent, None)  # the operator says that driver is gone: the next one need not wait out its lease
            return {"outcome": "received" if p["received"] else "released"}
        if method == "register":
            check(agent not in self.offers or self.attached(agent), "an offer is still open: the last driver stopped before it confirmed it")
            check(not self.attached(agent), "a driver is already attached to this seat")
            token = secrets.token_urlsafe(24)
            self.drivers[agent] = (token, time.monotonic() + IDLE)
            return {"driver": token}
        live = self.drivers.get(agent)
        check(live and secrets.compare_digest(live[0], str(p.get("driver", ""))), "unknown driver")
        self.drivers[agent] = (live[0], time.monotonic() + (BUSY if agent in self.offers else IDLE))
        if method == "renew":
            return {"outcome": "renewed"}  # the driver says it is alive while its command runs
        if method in ("ack", "release"):
            offer = self.offers.get(agent)
            check(offer and offer["id"] == p.get("offer"), "wrong offer")
            self.event("worker.landed" if method == "ack" else "worker.release", offer, agent)
            return {"outcome": "received" if method == "ack" else "released"}
        if method == "unregister":
            if agent in self.offers:  # stopped after it was handed the offer and before its command ran: the mail waits
                self.event("worker.release", self.offers[agent], agent)
            self.drivers.pop(agent)
            return {"outcome": "closed"}
        check(method == "next" and agent not in self.offers, "offer outstanding")
        deadline = time.monotonic() + min(30, bounded_ms(p.get("timeout_ms", 30000)))
        coalesce_until = None
        while not self.closed:
            stop = getattr(self.wait_context, "stop", None)
            if stop is not None and stop.is_set():
                if self.drivers.get(agent, (None,))[0] == live[0]:
                    del self.drivers[agent]  # the driver hung up while it waited: it is gone, so the next one need not wait out its lease
                raise ValueError("subscription cancelled")
            check(self.drivers.get(agent, (None,))[0] == live[0] and agent not in self.offers, "driver superseded or busy")
            pending = self.pending(agent)
            if pending and not self.spent(agent, pending):
                if coalesce_until is None:
                    coalesce_until = time.monotonic() + 0.15
                remaining = coalesce_until - time.monotonic()
                if remaining > 0:
                    self.changed.wait(remaining)
                    continue
                wait = self.wake_slot(agent)
                if wait > 0:  # this harness's wakes for this window are spent. The mail is in the inbox and is offered when a slot frees
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return {"status": "timeout"}
                    self.changed.wait(min(wait, remaining))
                    continue
                offer = {"id": secrets.token_hex(12), "through": pending[-1]["seq"], "count": len(pending)}
                self.event("worker.offer", offer, agent)
                self.drivers[agent] = (live[0], time.monotonic() + BUSY)
                return offer
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {"status": "timeout"}
            self.changed.wait(remaining)
        raise ValueError("daemon closed")

    def act(self, caller, name, args):
        if name in ("tz_claim", "tz_done"):
            scope = scope_name(args["scope"])
            if name == "tz_done":
                cap = self.fleet.state.limits.get("body")
                if args.get("summary") and cap is not None:
                    check(len(check_json(args["summary"])) <= cap, "summary exceeds the fleet body limit")
                done = self.store.release(caller.agent, [scope], etag=args.get("etag"), produces=[scope_name(s) for s in args.get("produces", [])])
                closed = done["released"]
                result = {"outcome": "released" if closed else "not_held", "scope": scope, **({"etag": done["etags"][scope]} if scope in done["etags"] else {}),
                          **({"stale_inputs": done["stale_inputs"]} if done.get("stale_inputs") else {})}
                if closed and args.get("summary"):
                    result["summary"] = args["summary"]
                    self.fleet.publish({"kind": "evidence", "body": args["summary"]}, about=[scope], _caller=caller)
                return result
            mode = args.get("mode")  # none: the fleet's policy for the scope decides, else advisory
            check(mode is None or mode in MODES, "mode must be advisory, exclusive or quota")
            deps = {scope_name(k): v for k, v in args.get("depends_on", {}).items()}
            res = self.store.acquire(caller.agent, None, [scope], args.get("intent", ""), self.fleet.folder,
                                     mode=mode, depends_on=deps, observe_files=False, capacity=args.get("capacity"),
                                     **({"ttl": ttl_seconds(args["ttl_ms"])} if args.get("ttl_ms") is not None else {}))
            if not res["ok"]:
                return {"outcome": "busy", "scope": scope, "holder": res["holder"], "reason": res["reason"]}
            return {"outcome": "shared_warning" if res["overlaps"] else "granted", "scope": scope, "mode": res["lease"]["mode"],
                    "lease": res["lease"]["lease_id"], "fence": res["lease"]["fence"],
                    **({"stale_inputs": res["stale_inputs"]} if res["stale_inputs"] else {})}
        prefix, sep, target = args["to"].partition(":")
        check(sep and target, "expected key:K, ask:A or agent:A")
        if prefix == "key":
            address = self.fleet.publish({"kind": "evidence", "body": args["text"]}, key=target, _caller=caller)
            return {"outcome": "posted", "address": address}
        check(prefix in ("ask", "agent"), "expected key:K, ask:A or agent:A")
        ask = prefix == "ask"
        address = self.fleet.send(target, args["text"], re=args.get("reply_to"), ask=ask, wake=ask, _caller=caller)
        return {"outcome": "posted", "address": address, **({"delivery": self.reach(target)} if ask else {})}

    def read_item(self, caller, address):
        row = self.fleet.read(address, _caller=caller)
        ref = row.get("body")
        if is_ref(ref):
            # Resolve the same visibility-checked content a full client can read.
            # Leave large legacy records available by reference on the full profile.
            check(ref["size"] <= 512_000, "body exceeds worker limit; read it with the full profile")
            row["body"] = self.fleet.read(ref["$value"], limit=ref["size"], _caller=caller)["value"]
        return row

    def sync(self, caller, args, since):
        selector = args.get("selector", "")
        if not selector:
            return {"outcome": "synced"}, None
        kind, _, target = selector.partition(":")
        if kind in ("free", "changed", "reply") or selector == "inbox":
            p = {"until": {kind: target if kind != "inbox" else "unread"}, "timeout_ms": args.get("wait_ms", 0)}
            if since is not None:
                p["since"] = since
            res = self.subscribe(caller, p)
            if selector == "inbox" and res["status"] == "ready":
                addr = self.unread(caller)[0]["address"]
                return {"outcome": "mail", "item": self.read_item(caller, addr)}, addr
            return res, None
        check(kind in ("find", "key") and target, "unknown selector")
        if kind == "find":
            return {"items": self.fleet.find(query=target, limit=PAGE, _caller=caller)}, None
        rows = self.fleet.find(key=target, _caller=caller)
        for row in rows:
            if row["key"] == target:
                return {"item": self.read_item(caller, row["address"])}, None
        keys = (c["key"] for c in self.fleet.state.claims.claims.values() if c["active"] and c["key"]
                and self.fleet._sees(caller, c["address"]))
        return {"outcome": "missing", "suggestions": closest(keys, target)}, None

    def worker(self, caller, p):
        name, args = p.get("name"), p.get("arguments", {})
        check(isinstance(name, str) and name in SCHEMAS and isinstance(args, dict), "unknown worker tool")
        schema = SCHEMAS[name]
        check(set(schema.get("required", ())) <= args.keys() <= schema["properties"].keys(), "invalid tool arguments")
        for field, value in args.items():
            typ = schema["properties"][field]["type"]
            valid = {"integer": type(value) is int, "boolean": type(value) is bool,
                     "string": isinstance(value, str) and len(value) <= 32768,
                     "object": isinstance(value, dict) and len(value) <= 64 and all(isinstance(k, str) and isinstance(v, str) and 0 < len(k) <= 512 and 0 < len(v) <= 256 for k, v in value.items()),
                     "array": isinstance(value, list) and len(value) <= 64 and all(isinstance(v, str) and 0 < len(v) <= 512 for v in value)}
            check(valid[typ], "invalid " + field)
        since = p.get("since")
        if since is not None:
            check(type(since) is int and 0 <= since <= self.fleet.seq, "invalid since")
        if name == "tz_sync":
            check(not args.get("ack") or "ack" in p, "echo the delivered receipt to acknowledge")
            result, delivered = self.sync(caller, args, since)
            return {**result, **self.delta(caller, since, delivered)}
        rid = p.get("request_id")
        check(isinstance(rid, str) and 0 < len(rid) <= 128, "mutation requires request_id")
        digest = hashlib.sha256(json.dumps([name, args], sort_keys=True).encode()).hexdigest()
        existing = self.requests.get((caller.agent, rid))
        if existing:
            check(existing[0] == digest, "request_id reused with different arguments")
            result = existing[1] or {"outcome": "unknown", "reason": "reconcile interrupted mutation"}
        else:
            intent = {"id": rid, "digest": digest}
            self.event("worker.intent", intent, caller.agent)
            try:
                result = self.act(caller, name, args)
            except (ValueError, Refused) as exc:
                result = {"outcome": "refused", "reason": str(exc)}
            self.event("worker.result", {**intent, "result": result}, caller.agent)
        return {**result, **self.delta(caller, since)}

    def check_cancelled(self):
        stop = getattr(self.wait_context, "stop", None)
        check(stop is None or not stop.is_set(), "subscription cancelled")

    def interrupt(self, stop):
        stop.set()
        with self.changed:
            self.changed.notify_all()
            self.leases_changed.notify_all()

    def dispatch(self, ticket, request, *, disconnected=None):
        rid = request.get("id")
        registration = None
        try:
            check(isinstance(request.get("method"), str), "missing method")
            identity = verify_ticket(self.key, ticket, self.fleet.name, check_exp=True)
            name, role = identity["agent"], identity["role"]
            method, p = request.get("method"), request.get("params", {})
            check(isinstance(p, dict), "params must be an object")
            with self.changed:
                caller = Caller(name, role=role, rights=self.fleet.state.rights(name, role))
                check(not self.closed, "daemon closed")
                cookie = p.get("_meta", {}).get("wait_id") if method == "tools/call" and isinstance(p.get("_meta", {}), dict) else p.get("wait_id")
                self.wait_context.stop = disconnected
                if cookie is not None or method == "tz/cancel":
                    check(isinstance(cookie, str) and 0 < len(cookie) < 256, "invalid wait id")
                    key = (name, cookie)
                if method == "tz/cancel":
                    if event := self.waits.get(key):
                        self.interrupt(event)
                    else:
                        # The cancellation and long poll use independent connections.
                        now = time.monotonic()
                        while self.early_cancels:
                            oldest = next(iter(self.early_cancels))
                            if self.early_cancels[oldest] > now and len(self.early_cancels) < 1024:
                                break
                            del self.early_cancels[oldest]
                        self.early_cancels.pop(key, None)
                        self.early_cancels[key] = now + 30
                    return jsonrpc_result(rid, {})
                if cookie is not None:
                    check(self.early_cancels.pop(key, 0) <= time.monotonic(), "subscription cancelled")
                    check(key not in self.waits, "duplicate wait id")
                    registration = key
                    self.wait_context.stop = disconnected or threading.Event()
                    self.waits[key] = self.wait_context.stop
                if method == "initialize":
                    result = {"protocolVersion": PROTOCOL_VERSION, "serverInfo": SERVER_INFO,
                              "capabilities": {"tools": {}}, "log_id": self.log_id}
                elif method == "tools/list":
                    result = {"tools": TOOLS}
                elif method == "ping":
                    result = {}
                else:
                    meta = p.get("_meta", {}) if method == "tools/call" else p
                    check(isinstance(meta, dict), "invalid request metadata")
                    check(meta.get("log_id", self.log_id) == self.log_id, "reset_required: different log_id")
                    if "ack" in meta:
                        self.ack(caller, meta["ack"])
                    if method == "tz/ack":
                        check("ack" in meta, "missing receipt")
                        result = {"outcome": "acknowledged"}
                    elif method in ("tools/call", "tz/worker"):
                        params = dict(meta, name=p.get("name"), arguments=p.get("arguments", {}))
                        result = self.worker(caller, params)
                        if method == "tools/call":
                            result = mcp_tool_reply(result, is_error=result.get("outcome") in ("refused", "unknown", "busy"))
                    elif method == "tz/authorize":
                        paths = p.get("scopes")
                        check(isinstance(paths, list) and 0 < len(paths) <= 64, "expected scoped write")
                        result = self.store.acquire(name, None, [scope_name(path) for path in paths],
                                                    "tool write", self.fleet.folder,
                                                    exclusive=p.get("exclusive") is True, observe_files=False)
                        if result["ok"]:
                            result = {"decision": "allow", "overlap": bool(result["overlaps"])}
                        else:
                            result = {"decision": "deny", "reason": "exclusive conflict on " + ", ".join(result["paths"]),
                                      "paths": result["paths"], "holder": result.get("holder")}
                    elif method == "tz/reach":
                        msg = self.fleet.read(p.get("message"), _caller=caller)
                        check(msg.get("from") == name and msg.get("wake"), "wake message from caller required")
                        result = {"delivery": self.reach(msg["target"])}
                    elif method == "tz/subscribe":
                        result = self.subscribe(caller, p)
                    elif method.startswith("tz/driver."):
                        result = self.driver(name, method.split(".")[-1], p)
                    else:
                        return jsonrpc_error(rid, -32601, "unknown worker method")
            return jsonrpc_result(rid, result)
        except (ValueError, TypeError, KeyError, Refused, OSError) as exc:
            return jsonrpc_error(rid, -32602, str(exc))
        finally:
            if registration is not None:
                with self.changed:
                    self.waits.pop(registration, None)
            self.wait_context.stop = None

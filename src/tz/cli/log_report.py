"""Standalone single-pass O(N) Protocol v2 log analyzer (lag, collisions, weighted tokens, health)."""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import time
from datetime import datetime, timezone
from typing import Any

from ..core.log import scan_bytes
from ..core.types import FINAL_STATUSES, V, scopes_intersect

STALE_SECONDS = 60.0
_OWN_KEYS = ("claim/", "done/", "branch/")  # what tz writes beside a claim or a done, not a put of its own
W_INPUT, W_CACHE_WRITE, W_CACHE_READ, W_OUTPUT = 1.0, 1.25, 0.1, 5.0


_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
BOUND_FORMS = "a length of time back from now (90m, 24h, 7d) or an ISO time (2026-12-10T09:00:00Z)"


def _parse_ts(text: str) -> float:
    text = text.strip()
    if len(text) > 1 and text[-1].lower() in _UNITS and text[:-1].isdigit():
        return time.time() - int(text[:-1]) * _UNITS[text[-1].lower()]
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(f"cannot read the time {text!r}. Use {BOUND_FORMS}") from None
    return (dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)).timestamp()


def _parse_bound(bound: float | int | str | None) -> float | None:
    if bound is None:
        return None
    return float(bound) if isinstance(bound, (int, float)) else _parse_ts(bound)


def _tid(ref: Any) -> str:
    if not isinstance(ref, str):
        return ""
    return ref.split("/task/", 1)[1] if ("/" in ref and ref.startswith("tz://") and "/task/" in ref) else ref


def _lag_stats(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "p50": None, "p90": None, "max": None}
    xs = sorted(values)
    return {
        "count": len(xs),
        "p50": round(statistics.median(xs), 3),
        "p90": round(xs[max(0, math.ceil(0.9 * len(xs)) - 1)], 3),
        "max": round(xs[-1], 3),
    }


def _fold_events(
    events: list[dict[str, Any]],
    torn_lines: int,
    lo: float | None,
    hi: float | None,
    *,
    validate_inline: bool,
) -> dict[str, Any]:
    has_bounds = lo is not None or hi is not None
    _fromiso, _utc = datetime.fromisoformat, timezone.utc
    _type, _dict, _list, _int, _str, _len, _float, _V = type, dict, list, int, str, len, float, V
    cache_pfx, cache_base = "", 0.0

    def get_ts(s: str) -> float:
        nonlocal cache_pfx, cache_base
        if _len(s) == 24 and s[23] == "Z" and s[16] == ":":
            pfx = s[:16]
            if pfx != cache_pfx:
                cache_base = _fromiso(pfx + ":00+00:00").timestamp()
                cache_pfx = pfx
            return cache_base + _float(s[17:23])
        dt = _fromiso(s)
        return (dt if dt.tzinfo is not None else dt.replace(tzinfo=_utc)).timestamp()

    fleet, last_seq, seen_events, last_seen_t, expected_seq = "", 0, 0, 0.0, 0
    attached: dict[str, str] = {}
    ever_attached: set[str] = set()
    first_join_t: dict[str, float] = {}
    state_mark: dict[str, int] = {}
    seen_state: dict[str, set[int]] = {}
    seat_to_agent: dict[str, str] = {}
    known_seats: set[str] = set()

    opens = closes = clean_opens = unclean_opens = seats_joined = seats_reattached = seats_gone = 0
    is_open = False

    lags_claim: list[float] = []
    lags_msg: list[float] = []
    lags_task: list[float] = []
    lags_collision: list[float] = []
    state_meta: dict[int, tuple[str, float, str]] = {}
    inbox_meta: dict[int, float] = {}

    p_inbox: dict[str, dict[int, float | None]] = {}
    p_standing: dict[str, dict[int, float | None]] = {}
    p_high: dict[str, dict[int, float | None]] = {}
    p_task: dict[str, dict[int, float | None]] = {}
    p_col: dict[str, dict[int, float | None]] = {}

    active_standing: dict[int, tuple[float, str, str]] = {}
    active_high: dict[int, tuple[float, str, str]] = {}
    keyed_claims: dict[tuple[str | None, str], int] = {}
    claim_id_seq: dict[str, int] = {}
    msg_id_seq: dict[str, int] = {}
    msg_recips: dict[int, str | list[str]] = {}

    task_holder: dict[str, str] = {}
    task_target: dict[str, str] = {}
    task_key: dict[str, str] = {}
    task_add_seq: dict[str, int] = {}
    task_init_writes: dict[str, list[str]] = {}
    running_writes: dict[str, tuple[str, list[str]]] = {}

    acts: dict[str, dict[str, Any]] = {}

    def act(name: Any, what: str, now_t: float) -> None:
        """One claim, put or done: how much waited, untold, for the seat that did it, and how old the oldest of it was."""
        if _type(name) is not _str or name not in p_inbox:
            return
        ages = [now_t - et for q in (p_inbox[name], p_standing[name], p_high[name], p_task[name], p_col[name]) for et in q.values() if et is not None]
        n, oldest = _len(ages), round(max(0.0, max(ages, default=0.0)), 3)
        row = acts.setdefault(name, {"acts": 0, "behind": 0, "late": 0, "max_not_told": 0, "max_age_s": 0.0, "last": {}})
        if (last := row["last"]) and last["what"] == what and now_t - last["ts"] < 1.0:
            return  # one done of three files is one act
        row["acts"] += 1
        row["behind"] += n > 0
        row["late"] += oldest > STALE_SECONDS  # younger than that is mostly mail that crossed the act on its way
        row["max_not_told"], row["max_age_s"] = max(row["max_not_told"], n), max(row["max_age_s"], oldest)
        row["last"] = {"what": what, "seq": seq, "ts": now_t, "not_told": n, "age_s": oldest}

    collisions_detected = written_behind = claims_refused = 0
    written_behind_tasks: list[dict[str, Any]] = []
    tot_tokens = tot_input = tot_cr = tot_cw = tot_output = peak_ctx = completed_tasks = merged_tasks = 0
    tot_w = 0.0
    by_agent: dict[str, dict[str, Any]] = {}

    def init_agent(ag: str) -> None:
        p_inbox[ag], p_standing[ag], p_high[ag], p_task[ag], p_col[ag], seen_state[ag] = {}, {}, {}, {}, {}, set()

    def drop_active(cseq: int | None) -> None:
        if cseq is None:
            return
        if cseq in active_standing:
            del active_standing[cseq]
            for q in p_standing.values():
                q.pop(cseq, None)
        elif cseq in active_high:
            del active_high[cseq]
            for q in p_high.values():
                q.pop(cseq, None)

    def drain(q: dict[int, float | None], mark: int, lags: list[float], now_t: float, in_win: bool) -> None:
        if not q:
            return
        gone = []
        for s, eff_t in q.items():
            if s > mark:
                break
            gone.append(s)
            if in_win and eff_t is not None:
                d = now_t - eff_t
                lags.append(d if d > 0.0 else 0.0)
        for s in gone:
            del q[s]

    try:
        for ev in events:
            if validate_inline:
                expected_seq += 1
                seq = ev["seq"]
                if seq != expected_seq or ev["v"] != _V or _len(ev) != 9:
                    raise ValueError("fallback")
            else:
                seq = ev["seq"]
            kind, body, agent = ev["kind"], ev["body"], ev["agent"]
            last_seq = seq
            if not fleet and ev["fleet"]:
                fleet = ev["fleet"]

            t: float | None = None
            if has_bounds:
                t = get_ts(ev["t"])
                if hi is not None and t > hi:
                    break
                in_win = lo is None or t >= lo
            else:
                in_win = True
            if in_win:
                seen_events += 1

            # ---- hot path 1: usage ----
            if kind == "usage":
                if in_win:
                    bget = body.get
                    inp, cr, cw, out = bget("input", 0) or 0, bget("cache_read", 0) or 0, bget("cache_write", 0) or 0, bget("output", 0) or 0
                    tok = bget("tokens")
                    if tok is None:
                        tok = inp + cr + cw + out
                    ctx = bget("ctx_window", 0) or 0
                    w = inp * W_INPUT + cw * W_CACHE_WRITE + cr * W_CACHE_READ + out * W_OUTPUT
                    tot_tokens += tok
                    tot_input += inp
                    tot_cr += cr
                    tot_cw += cw
                    tot_output += out
                    tot_w += w
                    if ctx > peak_ctx:
                        peak_ctx = ctx
                    ag = agent or bget("agent")
                    if ag:
                        row = by_agent.get(ag)
                        if row is None:
                            by_agent[ag] = {"tokens": tok, "input": inp, "cache_read": cr, "cache_write": cw, "output": out, "weighted_w": w, "peak_ctx_window": ctx}
                        else:
                            row["tokens"] += tok
                            row["input"] += inp
                            row["cache_read"] += cr
                            row["cache_write"] += cw
                            row["output"] += out
                            row["weighted_w"] += w
                            if ctx > row["peak_ctx_window"]:
                                row["peak_ctx_window"] = ctx
                continue

            # ---- hot path 2: call (split state vs inbox receipts) ----
            if kind == "call":
                bget = body.get
                caller = agent or bget("agent")
                if not caller:
                    continue
                s_raw, i_raw = bget("told_state"), bget("told_inbox")
                s_seqs = s_raw if (_type(s_raw) is _list and s_raw) else None
                i_seqs = i_raw if (_type(i_raw) is _list and i_raw) else None
                s_mark = s_raw if _type(s_raw) is _int else None
                i_mark = i_raw if _type(i_raw) is _int else None
                if s_raw is None or _len(body) > 3:
                    for rk in ("state_receipt", "state_mark", "state_cursor"):
                        if rk in body and _type(body[rk]) is _int:
                            s_mark = body[rk] if s_mark is None else max(s_mark, body[rk])
                if i_raw is None or _len(body) > 3:
                    for rk in ("inbox_receipt", "inbox_mark", "inbox_cursor"):
                        if rk in body and _type(body[rk]) is _int:
                            i_mark = body[rk] if i_mark is None else max(i_mark, body[rk])
                if s_seqs is None and s_mark is None and i_seqs is None and i_mark is None:
                    continue

                if caller not in p_inbox:
                    init_agent(caller)
                if t is None:
                    ts_s = ev["t"]
                    if _len(ts_s) == 24 and ts_s[23] == "Z" and ts_s[16] == ":":
                        pfx = ts_s[:16]
                        if pfx != cache_pfx:
                            cache_base, cache_pfx = _fromiso(pfx + ":00+00:00").timestamp(), pfx
                        now_t = cache_base + _float(ts_s[17:23])
                    else:
                        now_t = get_ts(ts_s)
                else:
                    now_t = t
                last_seen_t = now_t

                if s_seqs is not None:
                    ps, ph, pt, pc, sc, jt = p_standing[caller], p_high[caller], p_task[caller], p_col[caller], seen_state[caller], first_join_t.get(caller)
                    for item in s_seqs:
                        s = item if _type(item) is _int else (item[1] if (_type(item) is _list and _len(item) >= 2) else (item.get("seq") if _type(item) is _dict else None))
                        if _type(s) is not _int:
                            continue
                        if pc and s in pc:
                            eff = pc.pop(s)
                            if eff is not None and in_win:
                                lags_collision.append(max(0.0, now_t - eff))
                        elif ps and s in ps:
                            eff = ps.pop(s)
                            sc.add(s)
                            if eff is not None and in_win:
                                lags_claim.append(max(0.0, now_t - eff))
                        elif ph and s in ph:
                            eff = ph.pop(s)
                            sc.add(s)
                            if eff is not None and in_win:
                                lags_claim.append(max(0.0, now_t - eff))
                        elif pt and s in pt:
                            eff = pt.pop(s)
                            if eff is not None and in_win:
                                lags_task.append(max(0.0, now_t - eff))
                        elif (meta := state_meta.get(s)) is not None and in_win:
                            cat, mt = meta[0], meta[1]
                            eff = mt if (jt is None or mt >= jt) else jt
                            d = now_t - eff
                            (lags_claim if cat == "claim" else lags_task if cat == "task" else lags_collision).append(d if d > 0.0 else 0.0)

                if s_mark is not None:
                    if s_mark > state_mark.get(caller, 0):
                        state_mark[caller] = s_mark
                    drain(p_col[caller], s_mark, lags_collision, now_t, in_win)
                    drain(p_standing[caller], s_mark, lags_claim, now_t, in_win)
                    drain(p_high[caller], s_mark, lags_claim, now_t, in_win)
                    drain(p_task[caller], s_mark, lags_task, now_t, in_win)

                if i_seqs is not None:
                    pi, jt = p_inbox[caller], first_join_t.get(caller)
                    for item in i_seqs:
                        s = item if _type(item) is _int else (item[1] if (_type(item) is _list and _len(item) >= 2) else (item.get("seq") if _type(item) is _dict else None))
                        if _type(s) is not _int:
                            continue
                        eff = pi.pop(s, None)
                        if eff is None and (ct := inbox_meta.get(s)) is not None:
                            eff = ct if (jt is None or ct >= jt) else jt
                        if eff is not None and in_win:
                            d = now_t - eff
                            lags_msg.append(d if d > 0.0 else 0.0)

                if i_mark is not None:
                    drain(p_inbox[caller], i_mark, lags_msg, now_t, in_win)
                continue

            # ---- hot path 3: task.note (skip timestamp unless writes/overlap present) ----
            if kind == "task.note":
                if "writes" not in body and "overlap" not in body and "collisions" not in body:
                    continue
                writes, explicit = body.get("writes"), body.get("overlap") or body.get("collisions")
                if writes is None and not explicit:
                    continue
                now_t = t if t is not None else get_ts(ev["t"])
                last_seen_t = now_t
                tid = _tid(ev["task"] or body.get("id") or body.get("task"))
                holder = task_holder.get(tid) or agent or task_target.get(tid) or ""
                hits: set[str] = set()
                if writes is not None and tid:
                    wlist = _list(writes)
                    if wlist:
                        running_writes[tid] = (holder, wlist)
                        for otid, (oh, ow) in running_writes.items():
                            if otid != tid and not (holder and oh and oh == holder) and scopes_intersect(wlist, ow):
                                if in_win:
                                    collisions_detected += 1
                                hits.update(x for x in (holder, oh) if x)
                    else:
                        running_writes.pop(tid, None)
                if explicit and not hits:
                    if in_win:
                        collisions_detected += _len(explicit) if _type(explicit) is _list else 1
                    if holder:
                        hits.add(holder)
                    if _type(explicit) is _list:
                        hits.update(oa for it in explicit if _type(it) is _dict and _type(oa := (it.get("agent") or it.get("holder"))) is _str and oa)
                if hits:
                    state_meta[seq] = ("collision", now_t, tid)
                    for ha in hits:
                        if ha not in p_inbox:
                            init_agent(ha)
                        p_col[ha][seq] = now_t if ha in attached else None
                continue

            # ---- remaining event kinds ----
            if t is None:
                ts_s = ev["t"]
                if _len(ts_s) == 24 and ts_s[23] == "Z" and ts_s[16] == ":":
                    pfx = ts_s[:16]
                    if pfx != cache_pfx:
                        cache_base, cache_pfx = _fromiso(pfx + ":00+00:00").timestamp(), pfx
                    now_t = cache_base + _float(ts_s[17:23])
                else:
                    now_t = get_ts(ts_s)
            else:
                now_t = t
            last_seen_t = now_t

            if kind == "claim":
                bget = body.get
                board, key, prio = bget("board"), bget("key"), bget("priority", "low")
                by, withdrawn = agent or bget("agent") or bget("by") or "", bget("withdrawn")
                if in_win and not withdrawn and not (key and key.startswith(_OWN_KEYS)):
                    act(by, "put", now_t)
                kpair = (board, key) if key else None
                if kpair is not None and (old := keyed_claims.get(kpair)) is not None:
                    drop_active(old)
                    if withdrawn:
                        del keyed_claims[kpair]
                if "replaces" in body and (rep := body["replaces"]) is not None:
                    drop_active(rep if _type(rep) is _int else claim_id_seq.get(str(rep)))
                if not withdrawn:
                    state_meta[seq] = ("claim", now_t, key or "")
                    if "id" in body and body["id"]:
                        claim_id_seq[str(body["id"])] = seq
                    if kpair is not None:
                        keyed_claims[kpair] = seq
                    if prio == "standing":
                        active_standing[seq] = (now_t, by, key or "")
                        for a in attached:
                            if a != by:
                                p_standing[a][seq] = now_t
                    elif prio == "high":
                        active_high[seq] = (now_t, by, key or "")
                        for a in attached:
                            if a != by:
                                p_high[a][seq] = now_t

            elif kind == "resource.tx":
                if in_win and (op := body.get("op")) in ("acquire", "release"):
                    act(agent or body.get("holder"), "claim" if op == "acquire" else "done", now_t)
                elif in_win and op == "refuse":  # one line per seat and the claim in its way, however often it retries
                    claims_refused += 1

            elif kind == "msg":
                to = body.get("to")
                inbox_meta[seq] = now_t
                if "id" in body and body["id"]:
                    msg_id_seq[str(body["id"])] = seq
                if _type(to) is _str and to:
                    if to == "all" or to[0] == "#":
                        recips = [a for a in attached if a != agent]
                        for r in recips:
                            p_inbox[r][seq] = now_t
                        msg_recips[seq] = recips
                    elif to[0] == "t" and to.startswith("tz://") and "/task/" in to:
                        tid = _tid(to)
                        if h := (task_holder.get(tid) or task_target.get(tid)):
                            if h not in p_inbox:
                                init_agent(h)
                            p_inbox[h][seq] = now_t if h in attached else None
                            msg_recips[seq] = h
                    else:
                        if to not in p_inbox:
                            init_agent(to)
                        p_inbox[to][seq] = now_t if to in attached else None
                        msg_recips[seq] = to

            elif kind in ("msg.cancel", "msg.read"):
                mseq = body.get("seq") if _type(body.get("seq")) is _int else msg_id_seq.get(str(body.get("id", "")))
                if _type(mseq) is _int:
                    if kind == "msg.cancel":
                        rec = msg_recips.get(mseq)
                        for r in ((rec,) if _type(rec) is _str else (rec or ())):
                            p_inbox[r].pop(mseq, None)
                    elif (reader := (agent or body.get("agent"))) in p_inbox:
                        eff = p_inbox[reader].pop(mseq, None)
                        if eff is not None and in_win:
                            lags_msg.append(max(0.0, now_t - eff))

            elif kind == "task.add":
                tid = _tid(ev["task"] or body.get("id") or body.get("task")) or f"t{seq}"
                task_key[tid], task_add_seq[tid] = body.get("key") or "", seq
                if body.get("writes"):
                    task_init_writes[tid] = _list(body["writes"])
                state_meta[seq] = ("task", now_t, tid)
                if _type(target := body.get("agent")) is _str and target:
                    task_target[tid] = target
                    if target != agent:
                        if target not in p_inbox:
                            init_agent(target)
                        p_task[target][seq] = now_t if target in attached else None

            elif kind == "task.take":
                tid, holder = _tid(ev["task"] or body.get("id") or body.get("task")), agent or body.get("agent") or body.get("holder")
                if tid and holder:
                    task_holder[tid] = holder
                    if (aseq := task_add_seq.get(tid)) is not None and holder in p_task:
                        p_task[holder].pop(aseq, None)
                    if iw := task_init_writes.get(tid):
                        running_writes[tid] = (holder, iw)

            elif kind == "collision":
                if in_win:
                    collisions_detected += 1
                state_meta[seq] = ("collision", now_t, _tid(ev["task"]))
                for ha in (body.get("agents") or ([agent] if agent else ())):
                    if _type(ha) is _str and ha:
                        if ha not in p_inbox:
                            init_agent(ha)
                        p_col[ha][seq] = now_t if ha in attached else None

            elif kind == "task.hand":
                tid, to = _tid(ev["task"] or body.get("id") or body.get("task")), body.get("to") or body.get("agent")
                if tid and _type(to) is _str and to:
                    task_target[tid] = to
                    if tid in task_holder:
                        task_holder[tid] = to
                    if tid in running_writes:
                        running_writes[tid] = (to, running_writes[tid][1])
                    state_meta[seq] = ("task", now_t, tid)
                    if to not in p_inbox:
                        init_agent(to)
                    p_task[to][seq] = now_t if to in attached else None

            elif kind in ("task.end", "task.cancel"):
                tid = _tid(ev["task"] or body.get("id") or body.get("task"))
                running_writes.pop(tid, None)
                state_meta[seq] = ("task", now_t, tid)
                holder = task_holder.get(tid) or agent or task_target.get(tid) or ""
                if kind == "task.end":
                    st = body.get("status")
                    if st not in FINAL_STATUSES:
                        st = "failed" if body.get("failed") else "completed"
                    if st == "completed" and in_win:
                        completed_tasks += 1
                        if body.get("merged") is True or body.get("sha") or task_key.get(tid):
                            merged_tasks += 1
                        if holder in p_standing:
                            s_st = [c for c, et in p_standing[holder].items() if et is not None and now_t - et > STALE_SECONDS]
                            s_ms = [m for m, et in p_inbox[holder].items() if et is not None and now_t - et > STALE_SECONDS]
                            if s_st or s_ms:
                                max_a = max(
                                    [now_t - p_standing[holder][c] for c in s_st] + [now_t - p_inbox[holder][m] for m in s_ms]  # type: ignore[operator]
                                )
                                written_behind += 1
                                written_behind_tasks.append({"task": tid, "agent": holder, "seq": seq, "untold_standing": s_st, "untold_msgs": s_ms, "max_age_s": round(max_a, 3)})

            elif kind == "seat.join":
                name, seat = agent or body.get("agent"), body.get("seat") or f"seat-{seq}"
                if _type(name) is _str and name:
                    if name not in p_inbox:
                        init_agent(name)
                    reatt = bool(body.get("reattach") or body.get("reattached") or body.get("back")) or name in ever_attached or seat in known_seats
                    if in_win:
                        seats_joined += 1
                        seats_reattached += int(reatt)
                    ever_attached.add(name)
                    first_join_t.setdefault(name, now_t)
                    known_seats.add(seat)
                    attached[name], seat_to_agent[seat] = seat, name
                    for q in (p_inbox[name], p_task[name], p_col[name]):
                        for k, v in q.items():
                            if v is None:
                                q[k] = now_t
                    sm_ag, sc = state_mark.get(name, 0), seen_state[name]
                    for active, pq in ((active_standing, p_standing[name]), (active_high, p_high[name])):
                        for cseq, (_ct, author, _ck) in active.items():
                            if author != name and cseq not in pq and cseq > sm_ag and cseq not in sc:
                                pq[cseq] = now_t

            elif kind == "seat.gone":
                seat = body.get("seat")
                name = agent or body.get("agent") or (seat_to_agent.get(seat) if _type(seat) is _str else None)
                if _type(name) is _str and (seat is None or attached.get(name) == seat):
                    attached.pop(name, None)
                if in_win:
                    seats_gone += 1

            elif kind == "fleet.open":
                if in_win:
                    opens += 1
                    unclean = body.get("clean") is False or int(body.get("torn") or 0) > 0 or is_open
                    unclean_opens += int(unclean)
                    clean_opens += int(not unclean)
                is_open = True

            elif kind == "fleet.close":
                if in_win:
                    closes += 1
                is_open = False
    except (KeyError, TypeError, AttributeError):
        if validate_inline:
            raise ValueError("fallback") from None
        raise

    if last_seen_t == 0.0 and events:
        last_seen_t = get_ts(events[-1]["t"])

    ref_t = hi if hi is not None else last_seen_t
    untold_pairs: list[tuple[float, int, str, dict[str, Any]]] = []
    for ag in sorted(p_inbox):
        for s, et in p_inbox[ag].items():
            age = round(max(0.0, ref_t - (et if et is not None else inbox_meta.get(s, ref_t))), 3)
            untold_pairs.append((-age, s, ag, {"seq": s, "kind": "msg", "agent": ag, "age_s": age}))
        if ag not in attached:
            continue
        for q, kind_lbl, extra in (
            (p_standing[ag], "claim", lambda s: {"key": active_standing.get(s, (0.0, "", ""))[2]}),
            (p_high[ag], "claim", lambda s: {"key": active_high.get(s, (0.0, "", ""))[2]}),
            (p_col[ag], "collision", lambda _s: {}),
            (p_task[ag], "task", lambda s: {"task": state_meta.get(s, ("task", 0.0, ""))[2]}),
        ):
            for s, et in q.items():
                age = round(max(0.0, ref_t - (et if et is not None else ref_t)), 3)
                untold_pairs.append((-age, s, ag, {"seq": s, "kind": kind_lbl, "agent": ag, "age_s": age, **extra(s)}))
    untold_pairs.sort()

    denom = tot_input + tot_cr + tot_cw
    for row in by_agent.values():
        row["weighted_w"] = round(row["weighted_w"], 2)

    return {
        "fleet": fleet,
        "events": seen_events,
        "last_seq": last_seq,
        "torn_lines": torn_lines,
        "window": {"from_ts": lo, "to_ts": hi},
        "lag": {
            "claim": _lag_stats(lags_claim),
            "msg": _lag_stats(lags_msg),
            "task": _lag_stats(lags_task),
            "collision": _lag_stats(lags_collision),
            "state": _lag_stats(lags_claim + lags_task + lags_collision),
            "inbox": _lag_stats(lags_msg),
        },
        "untold": [row for _, _, _, row in untold_pairs],
        "collisions": {"detected": collisions_detected, "written_behind": written_behind, "written_behind_tasks": written_behind_tasks, "claims_refused": claims_refused},
        "acts": acts,
        "tokens": {
            "tokens": tot_tokens,
            "input": tot_input,
            "cache_read": tot_cr,
            "cache_write": tot_cw,
            "output": tot_output,
            "weighted_w": round(tot_w, 2),
            "peak_ctx_window": peak_ctx,
            "cache_hit_ratio": round(tot_cr / denom, 4) if denom > 0 else 0.0,
            "completed_tasks": completed_tasks,
            "merged_tasks": merged_tasks,
            "tokens_per_completed_task": round(tot_tokens / completed_tasks, 2) if completed_tasks else None,
            "w_per_completed_task": round(tot_w / completed_tasks, 2) if completed_tasks else None,
            "w_per_merged_task": round(tot_w / merged_tasks, 2) if merged_tasks else None,
            "by_agent": by_agent,
        },
        "restarts": {
            "opens": opens,
            "closes": closes,
            "clean_opens": clean_opens,
            "unclean_opens": unclean_opens,
            "torn_lines": torn_lines,
            "seats_joined": seats_joined,
            "seats_reattached": seats_reattached,
            "seats_gone": seats_gone,
            "active_seats": _len(attached),
        },
    }


def analyze_log(
    log_path: str,
    *,
    from_ts: float | int | str | None = None,
    to_ts: float | int | str | None = None,
) -> dict[str, Any]:
    """Single-pass O(N) Protocol v2 log analyzer."""
    lo, hi = _parse_bound(from_ts), _parse_bound(to_ts)
    try:
        with open(log_path, "r", encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return _fold_events([], 0, lo, hi, validate_inline=False)
    except UnicodeDecodeError:
        with open(log_path, "rb") as f:
            events, torn, _, _ = scan_bytes(f.read(), seq=0, final=True)
        return _fold_events(events, torn, lo, hi, validate_inline=False)
    if not text:
        return _fold_events([], 0, lo, hi, validate_inline=False)
    s = text[:-1] if text[-1] == "\n" else text
    if s:
        try:
            parsed = json.loads("[" + s.replace("\n", ",") + "]")
            if type(parsed) is list:
                return _fold_events(parsed, 0, lo, hi, validate_inline=True)
        except ValueError:
            pass
    events, torn, _, _ = scan_bytes(text.encode("utf-8"), seq=0, final=True)
    return _fold_events(events, torn, lo, hi, validate_inline=False)


def _act_lines(acts: dict[str, dict[str, Any]]) -> list[str]:
    """What each seat had not been told when it claimed, put or finished something. Not told, never ignored: tz only knows what it showed."""
    if not acts:
        return []
    rows = sorted(((n, r) for n, r in acts.items() if r["late"]), key=lambda x: (-x[1]["late"], x[0]))
    out = ["", f"Acts (claim, put, done): {sum(r['acts'] for r in acts.values())}  with records not told={sum(r['behind'] for r in acts.values())}  not told for over {STALE_SECONDS:g}s={sum(r['late'] for r in acts.values())}"]
    for name, r in rows[:5]:
        last = r["last"]
        out.append(f"  {name[:24]:<24} late={r['late']}/{r['acts']}  most not told={r['max_not_told']}  at its last act={last['not_told']}" + (f" (oldest {last['age_s']:.0f}s)" if last["not_told"] else ""))
    return out


def format_report(data: dict[str, Any]) -> str:
    """Concise human-readable CLI report from `analyze_log()` output."""
    tok, col, rst = data["tokens"], data["collisions"], data["restarts"]
    w_task = f"{tok['w_per_completed_task']:,.1f}" if tok["w_per_completed_task"] is not None else "-"
    lines = [
        f"Fleet: {data['fleet'] or '-'}  events={data['events']}  last_seq={data['last_seq']}  torn={data['torn_lines']}",
        "",
        "Delivery Lag (s):",
    ]
    for k in ("claim", "msg", "task", "collision"):
        s = data["lag"][k]
        lines.append(f"  {k:<10} n={s['count']:<5} p50={s['p50']}s  p90={s['p90']}s  max={s['max']}s" if s["count"] else f"  {k:<10} n=0")
    lines.extend([
        f"  untold={len(data['untold'])}",
        "",
        f"Collisions & Drift: detected={col['detected']}  written_behind={col['written_behind']}  claims_refused={col.get('claims_refused', 0)}",
        *_act_lines(data.get("acts") or {}),
        "",
        f"Tokens & Context: total={tok['tokens']:,}  w={tok['weighted_w']:,.1f}  cache_hit={tok['cache_hit_ratio']*100:.1f}%  peak_ctx={tok['peak_ctx_window']:,}",
        *(["  no seat reported its tokens, so 0 here means not known"] if not (tok["tokens"] or tok["output"] or tok["weighted_w"]) else []),
        f"  split: in={tok['input']:,}  cache_read={tok['cache_read']:,}  cache_write={tok['cache_write']:,}  out={tok['output']:,}",
        f"  tasks: completed={tok['completed_tasks']}  merged={tok['merged_tasks']}  w/task={w_task}",
        "",
        f"Restarts & connections: opens={rst['opens']} (clean={rst['clean_opens']}, unclean={rst['unclean_opens']}, torn={rst['torn_lines']})  "
        f"connections(joined={rst['seats_joined']}, reattached={rst['seats_reattached']}, gone={rst['seats_gone']}, active={rst['active_seats']})",
    ])
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tz-report", description="Analyze Protocol v2 fleet log.jsonl")
    p.add_argument("log_path")
    p.add_argument("--from", dest="from_ts", default=None)
    p.add_argument("--to", dest="to_ts", default=None)
    p.add_argument("--json", action="store_true", dest="as_json")
    args = p.parse_args(argv)
    data = analyze_log(args.log_path, from_ts=args.from_ts, to_ts=args.to_ts)
    print(json.dumps(data, indent=2, ensure_ascii=False)) if args.as_json else sys.stdout.write(format_report(data))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

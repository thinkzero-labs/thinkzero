"""Check a fleet's receipts against its log, and export them in formats other tools read.

`check` needs only the fleet folder: `log.jsonl`, `receipts.jsonl` and `keys.jsonl`. It never needs the daemon or a
private key. The exports are:

- `receipts`: the stored `noa.receipt/0.1` objects, one JCS line each (draft-noa-scitt-ai-agent-receipt-01).
- `checkpoint`: one `noa.checkpoint/0.1` naming the head receipt, signed by the fleet key (`_tz`).
- `keys`: the seats' public keys as a JWK Set (RFC 7517, OKP Ed25519 per RFC 8037), kid = RFC 7638 thumbprint.
- `aat`: Agent Audit Trail records (draft-sharif-agent-audit-trail-12), JSONL, one session per export, each record
  signed Ed25519 by its seat's key when the key is on this machine.
- `otlp`: OpenTelemetry traces in OTLP/JSON, one `execute_tool` span per record with the GenAI agent attributes.
"""
from __future__ import annotations

import calendar
import hashlib
import os
import time
import uuid
from collections.abc import Iterator
from typing import Any

from . import ed25519
from .receipts import CP_SPEC, CP_TAG, KEYS, RECEIPTS, SPEC, SYSTEM, TAG, Keyring, b64url, checkpoint, digest, jcs, log_lines, opened, read_jsonl, record_seq, unb64

_HEX64 = frozenset("0123456789abcdef")
_SHAPE: dict[str, tuple[frozenset[str], frozenset[str]]] = {  # member -> (required, optional), draft-noa section 3
    "": (frozenset(("spec", "id", "ts", "scope", "agent", "action", "governance", "chain", "sig")), frozenset()),
    "scope": (frozenset(("chain",)), frozenset(("tenant",))),
    "agent": (frozenset(("id", "principal")), frozenset(("model",))),
    "action": (frozenset(("id", "canonical", "riskClass", "paramsHash", "reversible")), frozenset(("rollbackRef",))),
    "governance": (frozenset(("mode", "verdict", "sandboxed")), frozenset(("ruleId", "approval", "compliance"))),
    "chain": (frozenset(("seq", "prevHash", "hash")), frozenset()),
    "sig": (frozenset(("alg", "kid", "value")), frozenset()),
}
_ENUMS = {("agent", "principal"): ("HUMAN", "SERVICE", "POLICY", "SANDBOX_SIM"), ("action", "riskClass"): ("LOW", "MEDIUM", "HIGH", "CRITICAL", "IRREVERSIBLE"),
          ("governance", "mode"): ("off", "shadow", "approvals_on", "on"), ("governance", "verdict"): ("ALLOWED", "BLOCKED", "DEFERRED", "EXECUTED", "FAILED", "ROLLED_BACK", "SIMULATED")}


def _sha(value: object) -> bool:
    return isinstance(value, str) and value.startswith("sha256:") and len(value) == 71 and set(value[7:]) <= _HEX64


def shape_error(r: dict[str, Any]) -> str | None:
    """Why a receipt is not a well-formed noa.receipt/0.1, or None. The object is closed: unknown members fail."""
    for part, (need, may) in _SHAPE.items():
        obj = r if not part else r.get(part)
        if not isinstance(obj, dict):
            return f"{part} is not an object"
        if missing := need - obj.keys():
            return f"{part or 'receipt'} lacks {', '.join(sorted(missing))}"
        if extra := obj.keys() - need - may:
            return f"{part or 'receipt'} has unknown member {', '.join(sorted(extra))}"
    if r["spec"] != SPEC:
        return f"spec is {r['spec']!r}, not {SPEC}"
    for (part, key), allowed in _ENUMS.items():
        if r[part][key] not in allowed:
            return f"{part}.{key} {r[part][key]!r} is not one of {', '.join(allowed)}"
    strings = (r["id"], r["ts"], r["scope"]["chain"], r["agent"]["id"], r["action"]["id"], r["action"]["canonical"], r["sig"]["kid"], r["sig"]["value"])
    if not all(isinstance(s, str) and s for s in strings):
        return "a required string is empty or not a string"
    if not isinstance(r["action"]["reversible"], bool) or not isinstance(r["governance"]["sandboxed"], bool):
        return "reversible and sandboxed must be true or false"
    seq = r["chain"]["seq"]
    if type(seq) is not int or seq < 0:
        return "chain.seq must be a whole number"
    if not _sha(r["chain"]["hash"]) or not _sha(r["action"]["paramsHash"]) or not (r["chain"]["prevHash"] is None or _sha(r["chain"]["prevHash"])):
        return "a hash is not sha256: and 64 lowercase hex digits"
    if (r["chain"]["prevHash"] is None) != (seq == 0):
        return "chain.prevHash must be null at seq 0 and only there"
    if r["sig"]["alg"] != "ed25519":
        return f"sig.alg is {r['sig']['alg']!r}, not ed25519"
    return None


def _ranges(seqs: list[int], most: int = 5) -> str:
    out, i = [], 0
    while i < len(seqs) and len(out) < most:
        j = i
        while j + 1 < len(seqs) and seqs[j + 1] == seqs[j] + 1:
            j += 1
        out.append(str(seqs[i]) if i == j else f"{seqs[i]}-{seqs[j]}")
        i = j + 1
    return ", ".join(out) + (" and more" if i < len(seqs) else "")


def check(folder: str, since: int = 0) -> dict[str, Any]:
    """Every check `tz verify` makes. `since`: check signatures only on records after this seq (hashes are always checked)."""
    from ..core.log import Chain, scan_bytes

    fleet = os.path.basename(os.path.normpath(folder))
    records: dict[int, tuple[str, str, str]] = {}  # seq -> (line digest, agent, kind)

    class Tap(Chain):
        def add(self, ev: dict[str, Any], raw: bytes) -> None:
            super().add(ev, raw)
            records[ev["seq"]] = (digest(raw), ev.get("agent") or SYSTEM, ev["kind"])

    chain = Tap()
    try:
        with open(os.path.join(folder, "log.jsonl"), "rb") as fh:
            _, torn, _, _ = scan_bytes(fh.read(), chain=chain)
    except FileNotFoundError:
        torn = 0
    last = chain.seq
    receipts = list(read_jsonl(os.path.join(folder, RECEIPTS)))
    if receipts and last and last not in {record_seq(r) for r in receipts[-3:]}:
        time.sleep(0.05)  # the daemon writes a record, then its receipt: read once more if we came between the two
        receipts = list(read_jsonl(os.path.join(folder, RECEIPTS)))
    keys = Keyring(folder)
    problems: list[dict[str, Any]] = []

    def bad(seq: int | None, what: str, detail: str) -> None:
        problems.append({"seq": seq, "what": what, "detail": detail})

    if chain.broken:
        bad(chain.broken[0], "log-changed", f"records {chain.broken[0]} to {chain.broken[1]} do not match the log.head mark after them")
    for row in keys.extra:
        bad(None, "key-discontinuity" if row.get("seat") in keys.public else "key-invalid", f"{KEYS} has another or a malformed key row for seat {row.get('seat')!r}")
    n, prev, seen, checked, by_seat, kid_of = 0, None, {}, 0, {}, {}
    for r in receipts:
        seq = record_seq(r)
        if "_torn" in r:
            bad(None, "receipt-torn", f"a line of {RECEIPTS} is not JSON: {r['_torn']}")
            continue
        if err := shape_error(r):
            bad(seq, "receipt-malformed", err)
            continue
        c = r["chain"]
        if c["seq"] != n:
            bad(seq, "chain-sequence-gap" if c["seq"] > n else "chain-sequence-duplicate", f"receipt chain.seq {c['seq']} where {n} was next")
        elif c["prevHash"] != prev:
            bad(seq, "chain-link-broken", f"receipt {c['seq']} does not link to the one before it")
        n, prev = c["seq"] + 1, c["hash"]
        h = hashlib.sha256(opened(r)).digest()
        if c["hash"] != "sha256:" + h.hex():
            bad(seq, "receipt-changed", "chain.hash does not match the receipt's contents")
            continue
        if r["scope"]["chain"] != f"tz:{fleet}":
            bad(seq, "chain-scope-mismatch", f"scope.chain is {r['scope']['chain']!r}, not tz:{fleet}")
            continue
        agent = r["agent"]["id"]
        if kid_of.setdefault(agent, r["sig"]["kid"]) != r["sig"]["kid"]:
            bad(seq, "chain-key-discontinuity", f"seat {agent} signs with two keys in one chain")
        rec = records.get(seq) if seq is not None else None
        if rec is None:
            bad(seq, "record-missing", f"receipt {r['id']} names a record the log does not hold")
            continue
        if seq in seen:
            bad(seq, "record-signed-twice", f"seq {seq} has more than one receipt")
        seen[seq] = c["hash"]
        if (r["action"]["paramsHash"], agent, r["action"]["canonical"]) != (rec[0], rec[1], f"tz.{rec[2]}"):
            bad(seq, "record-changed", f"the log line at seq {seq} is not the one its receipt signed")
            continue
        if (pub := keys.public.get(agent)) is None or pub[0] != r["sig"]["kid"]:
            bad(seq, "key-unknown", f"no published key {r['sig']['kid']} for seat {agent} in {KEYS}")
            continue
        if seq > since:
            sig = unb64(r["sig"]["value"])
            if sig is None or len(sig) != 64 or not ed25519.verify(pub[1], TAG + h, sig):
                bad(seq, "signature-invalid", f"the signature on seq {seq} does not verify with seat {agent}'s key")
                continue
            checked += 1
        by_seat[agent] = by_seat.get(agent, 0) + 1
    first = min(seen) if seen else None
    missing = [s for s in range(first, last + 1) if s not in seen] if first is not None else []
    if missing:
        bad(missing[0], "record-unsigned", f"{len(missing)} record{'s' if len(missing) != 1 else ''} after seq {first} have no receipt: {_ranges(missing)}")
    return {"fleet": fleet, "folder": folder, "records": last, "torn": torn, "head": {"seq": last, "sha256": chain.head.hex() if last else None},
            "marks": chain.marks, "receipts": len(receipts), "first_signed": first, "signatures_checked": checked, "since": since,
            "seats": dict(sorted(by_seat.items())), "head_receipt": {"seq": n - 1, "hash": prev} if prev else None, "problems": problems, "ok": not problems}


# --- exports -----------------------------------------------------------------------------------------------------

def export_receipts(folder: str, since: int = 0) -> Iterator[str]:
    for r in read_jsonl(os.path.join(folder, RECEIPTS)):
        if "_torn" not in r and (record_seq(r) or 0) > since:
            yield jcs(r).decode("utf-8")


def export_checkpoint(folder: str) -> dict[str, Any]:
    """Sign the head receipt with the fleet key. Needs the key folder, so it runs on the daemon's machine."""
    from .receipts import last_receipt

    head = last_receipt(folder)
    if head is None:
        raise ValueError(f"no receipts yet in {os.path.join(folder, RECEIPTS)}")
    keys = Keyring(folder)
    seed = keys.seed(SYSTEM, create=False)
    if seed is None or (kid := keys.kid(SYSTEM)) is None:
        raise ValueError(f"the fleet key is not on this machine (looked in {os.path.join(folder, 'keys')})")
    return checkpoint(head["scope"]["chain"], head["chain"]["seq"], head["chain"]["hash"], seed, kid)


def verify_checkpoint(cp: dict[str, Any], keys: Keyring) -> bool:
    if set(cp) != {"spec", "chain", "highestSeq", "headHash", "ts", "sig"} or cp.get("spec") != CP_SPEC or not isinstance(cp.get("sig"), dict):
        return False
    pub = keys.public.get(SYSTEM)
    sig = unb64(str(cp["sig"].get("value")))
    body = {**cp, "sig": {k: v for k, v in cp["sig"].items() if k != "value"}}
    return pub is not None and pub[0] == cp["sig"].get("kid") and sig is not None and ed25519.verify(pub[1], CP_TAG + hashlib.sha256(jcs(body)).digest(), sig)


def export_keys(folder: str) -> dict[str, Any]:
    keys = Keyring(folder)
    return {"keys": [{"kty": "OKP", "crv": "Ed25519", "x": b64url(pub), "kid": kid, "alg": "EdDSA", "use": "sig", "tz_seat": seat} for seat, (kid, pub) in sorted(keys.public.items())]}


def _uuid4(*parts: object) -> str:
    """A UUIDv4-shaped id derived from the parts, so the same record always exports with the same id."""
    raw = bytearray(hashlib.sha256(":".join(map(str, parts)).encode("utf-8")).digest()[:16])
    raw[6], raw[8] = (raw[6] & 0x0F) | 0x40, (raw[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(raw)))


def _aat_seal(rec: dict[str, Any], keys: Keyring, seat: str) -> dict[str, Any]:
    """Sign per draft-sharif 6.2: Ed25519 over SHA-256(JCS(record without signature)), base64url. Unsigned if no key here."""
    seed, kid = keys.seed(seat, create=False), keys.kid(seat)
    if seed is None or kid is None:
        return rec
    rec = {**rec, "sig_alg": "Ed25519", "signer_kid": kid}
    return {**rec, "signature": b64url(ed25519.sign(seed, hashlib.sha256(jcs(rec)).digest()))}


def export_aat(folder: str, since: int = 0) -> Iterator[str]:
    """One AAT session: a genesis record, one tool_call record per log record after `since`, and a session close."""
    from .. import __version__

    fleet = os.path.basename(os.path.normpath(folder))
    keys = Keyring(folder)
    seals = {record_seq(r): r["chain"]["hash"] for r in read_jsonl(os.path.join(folder, RECEIPTS)) if isinstance(r.get("chain"), dict)}
    rows = list(log_lines(os.path.join(folder, "log.jsonl"), after=since))
    if not rows:
        return
    first, last = rows[0][0]["seq"], rows[-1][0]["seq"]
    session = _uuid4("aat-session", fleet, first, last)
    fleet_id = f"urn:tz:{fleet}"
    prev_id, prev_hash, hashes, n = None, None, [], 0

    def emit(rec: dict[str, Any], seat: str) -> str:
        nonlocal prev_id, prev_hash, n
        rec = _aat_seal({**rec, "parent_record_id": prev_id, "prev_hash": prev_hash, "sequence_number": n}, keys, seat)
        out = jcs(rec)
        prev_id, prev_hash, n = rec["record_id"], hashlib.sha256(out).hexdigest(), n + 1
        hashes.append(bytes.fromhex(prev_hash))
        return out.decode("utf-8")

    def base(seat: str, ts: str, trust: bool) -> dict[str, Any]:
        return {"timestamp": ts, "agent_id": f"{fleet_id}:seat:{seat}", "agent_version": __version__, "session_id": session, "outcome": "success",
                "principal": {"principal_type": "service", "principal_id": fleet_id, "authority_ref": None}, "trust_level": "L1" if trust else "L0"}

    yield emit({**base(SYSTEM, rows[0][0]["t"], keys.kid(SYSTEM) is not None), "record_id": _uuid4("aat-genesis", fleet, first, last), "action_type": "lifecycle", "record_phase": "concurrent",
                "action_detail": {"event": "session_start", "new_state": "active", "trigger": "manual", "recording_mode": "self", "tz_fleet": fleet, "tz_first_seq": first, "tz_last_seq": last}}, SYSTEM)
    for ev, line in rows:
        seat = ev.get("agent") or SYSTEM
        detail = {"tool_name": f"tz.{ev['kind']}", "tool_server": f"tz://{fleet}", "parameters_hash": hashlib.sha256(line).hexdigest(), "tz_seq": ev["seq"], "tz_receipt": seals.get(ev["seq"])}
        yield emit({**base(seat, ev["t"], keys.kid(seat) is not None), "record_id": _uuid4("aat", fleet, ev["seq"]), "action_type": "tool_call", "record_phase": "post_execution", "action_detail": detail}, seat)
    session_hash = hashlib.sha256(b"".join(hashes)).hexdigest()  # prev_hash(1) .. prev_hash(N), N being the close record (8.3)
    yield emit({**base(SYSTEM, max(rows[-1][0]["t"], _now()), keys.kid(SYSTEM) is not None), "record_id": _uuid4("aat-close", fleet, first, last), "action_type": "lifecycle", "record_phase": "post_execution",
                "action_detail": {"event": "session_end", "new_state": "closed", "session_hash": session_hash, "record_count": len(rows) + 2}}, SYSTEM)


def _now() -> str:
    from .receipts import now_rfc3339

    return now_rfc3339()


def _ns(ts: str) -> str:
    """RFC 3339 UTC like 2026-12-21T01:59:01.123Z as Unix nanoseconds, a decimal string as OTLP/JSON wants."""
    main, _, frac = ts.rstrip("Z").partition(".")
    secs = calendar.timegm(time.strptime(main, "%Y-%m-%dT%H:%M:%S"))
    return str(secs * 1_000_000_000 + int((frac or "0").ljust(9, "0")[:9]))


def _attr(key: str, value: object) -> dict[str, Any]:
    return {"key": key, "value": {"intValue": str(value)} if isinstance(value, int) and not isinstance(value, bool) else {"stringValue": str(value)}}


def export_otlp(folder: str, since: int = 0) -> dict[str, Any]:
    """OTLP/JSON traces: one INTERNAL span `execute_tool tz.<kind>` per record, GenAI semconv attributes plus tz.* ones.

    A span's trace is the record's trace if it has one, else its task, else its seat, so one piece of work reads as
    one trace. Span ids are derived from fleet and seq, so exporting twice gives the same ids."""
    from .. import __version__

    fleet = os.path.basename(os.path.normpath(folder))
    seals = {record_seq(r): r for r in read_jsonl(os.path.join(folder, RECEIPTS)) if isinstance(r.get("chain"), dict) and isinstance(r.get("sig"), dict)}
    spans = []
    for ev, line in log_lines(os.path.join(folder, "log.jsonl"), after=since):
        seat, trace = ev.get("agent") or SYSTEM, ev.get("trace")
        trace_id = trace.lower() if isinstance(trace, str) and len(trace) == 32 and set(trace.lower()) <= _HEX64 else hashlib.sha256(f"{fleet}:{ev.get('task') or seat}".encode("utf-8")).hexdigest()[:32]
        attrs = [_attr("gen_ai.operation.name", "execute_tool"), _attr("gen_ai.tool.name", f"tz.{ev['kind']}"), _attr("gen_ai.tool.type", "extension"),
                 _attr("gen_ai.agent.name", seat), _attr("gen_ai.agent.id", seat)]
        if ev.get("task"):
            attrs.append(_attr("gen_ai.conversation.id", ev["task"]))
        attrs += [_attr("tz.fleet", fleet), _attr("tz.seq", ev["seq"]), _attr("tz.record.sha256", hashlib.sha256(line).hexdigest())]
        if r := seals.get(ev["seq"]):
            attrs += [_attr("tz.receipt.hash", r["chain"]["hash"]), _attr("tz.receipt.kid", r["sig"]["kid"])]
        t = _ns(ev["t"])
        spans.append({"traceId": trace_id, "spanId": hashlib.sha256(f"{fleet}:{ev['seq']}".encode("utf-8")).hexdigest()[:16], "name": f"execute_tool tz.{ev['kind']}",
                      "kind": 1, "startTimeUnixNano": t, "endTimeUnixNano": t, "attributes": attrs})
    return {"resourceSpans": [{"resource": {"attributes": [_attr("service.name", "tz"), _attr("service.version", __version__), _attr("tz.fleet", fleet)]},
                               "scopeSpans": [{"scope": {"name": "tz.verify", "version": __version__}, "spans": spans}]}]}


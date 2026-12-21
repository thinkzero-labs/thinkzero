"""Signed receipts for the world log: one per record, signed with the key of the seat that wrote it.

The log is already a hash chain (`core/log.py`): it shows the history was not changed after it was written, but
not who wrote each line. A receipt adds that. It is a `noa.receipt/0.1` object, the Action Receipt shape of the
IETF draft "A SCITT Profile for AI-Agent Action Receipts" (draft-noa-scitt-ai-agent-receipt-01), so tools that
read that draft can check tz records without knowing tz. tz fills it in like this:

- `agent.id` is the seat, and `sig.kid` names that seat's own Ed25519 key. One seat, one key, as the draft asks.
- `action.paramsHash` is the SHA-256 of the record's line exactly as the log stores it, so a receipt pins the
  whole record (seq, time, kind, task, agent and body), and `action.canonical` is `tz.<kind>`.
- `chain.seq` counts receipts from 0 and `chain.prevHash` links each to the one before, inside `scope.chain`
  `tz:<fleet>`. `id` is `<fleet>/<log seq>`.

The daemon holds the keys, in `<fleet>/keys/` (mode 0600), and writes `receipts.jsonl` beside `log.jsonl` as each
record lands. Public keys go to `keys.jsonl`. So a receipt shows which seat the daemon wrote a record for, and that
neither changed since. It does not prove the seat's own process asked for it: whoever can read the key folder can
sign as any seat. Export the receipts and a checkpoint to put that claim outside the machine."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import time
from collections.abc import Iterator
from typing import Any

from . import ed25519

SPEC, TAG = "noa.receipt/0.1", b"NOA-Receipt-v0.1-sig:"
CP_SPEC, CP_TAG = "noa.checkpoint/0.1", b"NOA-Checkpoint-v0.1-sig:"
RECEIPTS, KEYS, KEY_DIR = "receipts.jsonl", "keys.jsonl", "keys"
SYSTEM = "_tz"  # core.types.SYSTEM: the daemon's own records
_SAFE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,63}\Z")


# --- encodings ---------------------------------------------------------------------------------------------------

def jcs(value: Any) -> bytes:
    """RFC 8785 JSON Canonicalization for the values receipts hold: objects, arrays, strings, integers, booleans, null.

    Keys sort by UTF-16 code units. A float is refused, since its JCS form depends on the platform's number printer."""
    return _jcs(value).encode("utf-8")


def _jcs(v: Any) -> str:
    if v is None or isinstance(v, bool):
        return "null" if v is None else ("true" if v else "false")
    if isinstance(v, int):
        if abs(v) > 2**53 - 1:
            raise ValueError(f"integer {v} is outside the JCS range")
        return str(v)
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, (list, tuple)):
        return "[" + ",".join(_jcs(x) for x in v) + "]"
    if isinstance(v, dict):
        if not all(isinstance(k, str) for k in v):
            raise ValueError("object keys must be strings")
        return "{" + ",".join(f"{json.dumps(k, ensure_ascii=False)}:{_jcs(v[k])}" for k in sorted(v, key=lambda k: k.encode("utf-16-be"))) + "}"
    raise ValueError(f"{type(v).__name__} has no JCS form here")


def b64(raw: bytes) -> str: return base64.b64encode(raw).decode("ascii")
def b64url(raw: bytes) -> str: return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def unb64(text: str) -> bytes | None:
    """Standard padded base64, canonical only: re-encoding must give the same text back (draft-noa 4.2)."""
    try:
        raw = base64.b64decode(text, validate=True)
    except (ValueError, TypeError):
        return None
    return raw if b64(raw) == text else None


def thumbprint(pub: bytes) -> str:
    """RFC 7638 JWK thumbprint of an Ed25519 public key (RFC 8037 OKP), base64url without padding."""
    return b64url(hashlib.sha256(jcs({"crv": "Ed25519", "kty": "OKP", "x": b64url(pub)})).digest())


def digest(line: bytes) -> str: return "sha256:" + hashlib.sha256(line).hexdigest()


# --- keys --------------------------------------------------------------------------------------------------------

class Keyring:
    """Per-seat Ed25519 keys under `<fleet>/keys/`, and the public directory `<fleet>/keys.jsonl`.

    A seat's first key is its key for good. A second row for one seat in keys.jsonl is reported by verify, never used."""

    def __init__(self, folder: str) -> None:
        self.folder, self._seeds, self.public = folder, {}, {}  # seat -> seed; seat -> (kid, pub)
        self.extra: list[dict[str, Any]] = []
        for row in read_jsonl(os.path.join(folder, KEYS)):
            try:
                seat, pub = str(row["seat"]), base64.urlsafe_b64decode(str(row["x"]) + "==")
            except (KeyError, ValueError, TypeError):
                self.extra.append(row)
                continue
            if seat in self.public:
                self.extra.append(row)
            elif len(pub) == 32 and row.get("kid") == thumbprint(pub):
                self.public[seat] = (str(row["kid"]), pub)
            else:
                self.extra.append(row)

    def _path(self, seat: str) -> str:
        name = seat if _SAFE.fullmatch(seat) else "h-" + hashlib.sha256(seat.encode("utf-8")).hexdigest()[:24]
        return os.path.join(self.folder, KEY_DIR, name + ".ed25519")

    def seed(self, seat: str, create: bool = True) -> bytes | None:
        if seat in self._seeds:
            return self._seeds[seat]
        path = self._path(seat)
        try:
            with open(path, encoding="ascii") as fh:
                seed = bytes.fromhex(fh.read().strip())
        except FileNotFoundError:
            if not create:
                return None
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            seed = os.urandom(32)
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                return self.seed(seat, create=False)
            with os.fdopen(fd, "w", encoding="ascii") as fh:
                fh.write(seed.hex() + "\n")
        pub = ed25519.public_key(seed)
        if seat not in self.public:
            kid = thumbprint(pub)
            append_line(os.path.join(self.folder, KEYS), jcs({"alg": "ed25519", "kid": kid, "seat": seat, "x": b64url(pub)}))
            self.public[seat] = (kid, pub)
        if self.public[seat][1] != pub:
            raise ValueError(f"the key file for seat {seat} does not match its published key in {KEYS}")
        self._seeds[seat] = seed
        return seed

    def kid(self, seat: str) -> str | None:
        return self.public[seat][0] if seat in self.public else None


# --- files -------------------------------------------------------------------------------------------------------

def read_jsonl(path: str) -> Iterator[dict[str, Any]]:
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except FileNotFoundError:
        return
    for raw in data.split(b"\n"):
        if raw.strip():
            try:
                obj = json.loads(raw)
            except (ValueError, RecursionError):
                obj = {"_torn": raw[:80].decode("utf-8", "replace")}
            yield obj if isinstance(obj, dict) else {"_torn": str(obj)[:80]}


def append_line(path: str, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        out = memoryview(data + b"\n")
        while out:
            out = out[os.write(fd, out):]
    finally:
        os.close(fd)


# --- receipts ----------------------------------------------------------------------------------------------------

def unsigned(fleet: str, ev: dict[str, Any], line: bytes, n: int, prev: str | None, kid: str) -> dict[str, Any]:
    """The receipt for one log record before sealing: no `chain.hash`, no `sig.value`."""
    agent = ev.get("agent") or SYSTEM
    return {
        "spec": SPEC, "id": f"{fleet}/{ev['seq']}", "ts": ev["t"], "scope": {"chain": f"tz:{fleet}"},
        "agent": {"id": agent, "principal": "POLICY" if agent == SYSTEM else "SERVICE"},
        "action": {"id": f"tz://{fleet}/log/{ev['seq']}", "canonical": f"tz.{ev['kind']}", "riskClass": "LOW", "paramsHash": digest(line), "reversible": False},
        "governance": {"mode": "off", "verdict": "EXECUTED", "sandboxed": False},
        "chain": {"seq": n, "prevHash": prev},
        "sig": {"alg": "ed25519", "kid": kid},
    }


def seal(receipt: dict[str, Any], seed: bytes) -> dict[str, Any]:
    """Add `chain.hash` and `sig.value` (draft-noa 4.2): both come from one SHA-256 of the JCS of the rest."""
    h = hashlib.sha256(jcs(receipt)).digest()
    return {**receipt, "chain": {**receipt["chain"], "hash": "sha256:" + h.hex()}, "sig": {**receipt["sig"], "value": b64(ed25519.sign(seed, TAG + h))}}


def opened(receipt: dict[str, Any]) -> bytes:
    """The bytes a receipt's hash and signature cover: the JCS of the receipt without `chain.hash` and `sig.value`."""
    chain = {k: v for k, v in receipt.get("chain", {}).items() if k != "hash"} if isinstance(receipt.get("chain"), dict) else receipt.get("chain")
    sig = {k: v for k, v in receipt.get("sig", {}).items() if k != "value"} if isinstance(receipt.get("sig"), dict) else receipt.get("sig")
    return jcs({**receipt, "chain": chain, "sig": sig})


def checkpoint(chain: str, highest: int, head: str, seed: bytes, kid: str, ts: str | None = None) -> dict[str, Any]:
    """A `noa.checkpoint/0.1` (draft-noa 5.2): a signed statement of the chain's head, for the tail check."""
    body = {"spec": CP_SPEC, "chain": chain, "highestSeq": highest, "headHash": head, "ts": ts or now_rfc3339(), "sig": {"alg": "ed25519", "kid": kid}}
    h = hashlib.sha256(jcs(body)).digest()
    return {**body, "sig": {**body["sig"], "value": b64(ed25519.sign(seed, CP_TAG + h))}}


def now_rfc3339() -> str:
    ms = int(time.time() * 1000)
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ms // 1000)) + f".{ms % 1000:03d}Z"


def last_receipt(folder: str) -> dict[str, Any] | None:
    """The last whole receipt in the file, read from its end so a long file costs nothing."""
    path = os.path.join(folder, RECEIPTS)
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size, chunk = fh.tell(), 4096
            while True:
                start = max(0, size - chunk)
                fh.seek(start)
                data = fh.read(size - start)
                lines = [ln for ln in data.split(b"\n") if ln.strip()]
                if len(lines) > 1 or start == 0:
                    break
                chunk *= 4
    except FileNotFoundError:
        return None
    for raw in reversed(lines):
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("chain"), dict):
            return obj
    return None


def record_seq(receipt: dict[str, Any]) -> int | None:
    tail = str(receipt.get("id") or "").rpartition("/")[2]
    return int(tail) if tail.isdigit() else None


class Signer:
    """Writes a receipt for each record a log writes. Attach it as the log's tap.

    It must never break a write: the record is already on disk when the tap runs. A receipt it could not write is
    counted in `failed`, and `tz verify` names the record that has none."""

    def __init__(self, folder: str, fleet: str) -> None:
        self.folder, self.fleet, self.keys, self.failed = folder, fleet, Keyring(folder), 0
        last = last_receipt(folder)
        self.n, self.prev = (last["chain"]["seq"] + 1, last["chain"].get("hash")) if last else (0, None)
        self.seq = (record_seq(last) or 0) if last else 0

    def __call__(self, ev: dict[str, Any], line: bytes) -> None:
        try:
            self.sign(ev, line)
        except Exception:  # noqa: BLE001 - a missing receipt shows in tz verify; a raised tap would look like a failed write
            self.failed += 1

    def sign(self, ev: dict[str, Any], line: bytes) -> dict[str, Any] | None:
        if ev["seq"] <= self.seq:
            return None
        seat = ev.get("agent") or SYSTEM
        seed = self.keys.seed(seat)
        kid = self.keys.kid(seat)
        if seed is None or kid is None:
            raise ValueError(f"no key for seat {seat}")
        rec = seal(unsigned(self.fleet, ev, line, self.n, self.prev, kid), seed)
        append_line(os.path.join(self.folder, RECEIPTS), jcs(rec))
        self.n, self.prev, self.seq = self.n + 1, rec["chain"]["hash"], ev["seq"]
        return rec


def enabled() -> bool:
    return os.environ.get("TZ_RECEIPTS", "1").strip().lower() not in ("0", "off", "no", "false")


def attach(fleet: Any) -> Signer | None:
    """Sign every record this fleet's log writes from now on, after first signing any it wrote unsigned.

    Records missed while no signer ran (an older tz, `TZ_RECEIPTS=0`) are signed on the next attach, unless a
    `log.head` mark shows the log was changed, since signing then would vouch for the change. A log that has never
    had a receipt starts at its next record, so turning this on for an old fleet costs nothing at start; a new log
    of at most 64 records is signed from its first."""
    if not enabled():
        return None
    log = fleet.log
    signer = Signer(fleet.folder, fleet.name)
    if not os.path.exists(os.path.join(fleet.folder, RECEIPTS)) and log.seq > 64:
        signer.seq = log.seq
    elif signer.seq < log.seq and log.chain.broken is None:
        for ev, line in log_lines(log.path, after=signer.seq):
            signer(ev, line)
    elif signer.seq < log.seq:
        signer.seq = log.seq  # leave the changed span unsigned: tz verify reports it
    log.tap = signer
    return signer


def log_lines(path: str, after: int = 0) -> Iterator[tuple[dict[str, Any], bytes]]:
    """`(record, line as stored)` for each whole record after seq `after`, read the way the log reads itself."""
    from ..core.log import Chain, scan_bytes

    got: list[tuple[dict[str, Any], bytes]] = []

    class Tap(Chain):
        def add(self, ev: dict[str, Any], raw: bytes) -> None:
            super().add(ev, raw)
            if ev["seq"] > after:
                got.append((ev, raw))

    try:
        with open(path, "rb") as fh:
            scan_bytes(fh.read(), chain=Tap())
    except FileNotFoundError:
        return iter(())
    return iter(got)


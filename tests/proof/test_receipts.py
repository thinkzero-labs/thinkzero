"""Signed receipts: every record signed by its seat, checked by tz verify, exported in formats other tools read."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest

from tz import Fleet
from tz.proof import ed25519
from tz.proof.receipts import CP_TAG, KEYS, RECEIPTS, SYSTEM, TAG, Keyring, attach, b64url, jcs, opened, thumbprint
from tz.proof.verify import check, export_aat, export_checkpoint, export_keys, export_otlp, export_receipts, shape_error, verify_checkpoint

from ..contract.harness import Scratch


class Ed25519(unittest.TestCase):
    VECTORS = (  # RFC 8032 section 7.1, tests 1 to 3
        ("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60", "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a", "",
         "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"),
        ("4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb", "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c", "72",
         "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"),
        ("c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7", "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025", "af82",
         "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a"),
    )

    def test_rfc_8032_vectors(self) -> None:
        for seed, pub, msg, sig in self.VECTORS:
            s, m = bytes.fromhex(seed), bytes.fromhex(msg)
            self.assertEqual(ed25519.public_key(s).hex(), pub)
            self.assertEqual(ed25519.sign(s, m).hex(), sig)
            self.assertTrue(ed25519.verify(bytes.fromhex(pub), m, bytes.fromhex(sig)))

    def test_rejects_a_changed_message_a_changed_signature_and_a_non_canonical_s(self) -> None:
        seed, pub, _, sig = self.VECTORS[1]
        p, s = bytes.fromhex(pub), bytes.fromhex(sig)
        self.assertFalse(ed25519.verify(p, b"\x73", s))
        self.assertFalse(ed25519.verify(p, b"\x72", s[:10] + bytes([s[10] ^ 1]) + s[11:]))
        big_s = (int.from_bytes(s[32:], "little") + ed25519.L).to_bytes(32, "little")  # S + L verifies the same math, but is not canonical
        self.assertFalse(ed25519.verify(p, b"\x72", s[:32] + big_s))
        self.assertFalse(ed25519.verify(p[:31], b"\x72", s))


class Canonical(unittest.TestCase):
    def test_jcs_sorts_by_utf16_and_escapes_like_ecmascript(self) -> None:
        self.assertEqual(jcs({"b": 1, "a": [True, None, "é\n\x01"]}), '{"a":[true,null,"é\\n\\u0001"],"b":1}'.encode())
        self.assertEqual(list(json.loads(jcs({"\ue000": 1, "\U0001f600": 2}))), ["\U0001f600", "\ue000"])  # a surrogate pair sorts before U+E000
        with self.assertRaises(ValueError):
            jcs({"x": 1.5})
        with self.assertRaises(ValueError):
            jcs(2**53)

    def test_thumbprint_is_rfc_7638_over_the_okp_members(self) -> None:
        pub = bytes.fromhex(Ed25519.VECTORS[0][1])
        want = b64url(hashlib.sha256(('{"crv":"Ed25519","kty":"OKP","x":"' + b64url(pub) + '"}').encode()).digest())
        self.assertEqual(thumbprint(pub), want)


def busy(tmp: str, notes: int = 6, seats: tuple[str, ...] = ("ann", "bo")) -> str:
    """A fleet with a signer attached and a few records from each seat. Returns the fleet folder."""
    with Fleet("rc", home=tmp, captains=seats) as f:
        attach(f)
        joined = [f.join(s) for s in seats]
        for n in range(notes):
            joined[n % len(joined)].call("publish", {"claim": {"kind": "evidence", "priority": "low", "body": f"note {n}"}, "key": f"k/{n}"})
        return f.folder


def lines(path: str) -> list[bytes]:
    with open(path, "rb") as fh:
        return [ln for ln in fh.read().split(b"\n") if ln]


class Receipts(unittest.TestCase):
    def test_each_record_gets_one_receipt_signed_by_its_seat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = busy(tmp)
            rep = check(folder)
            self.assertTrue(rep["ok"], rep["problems"])
            self.assertEqual(rep["first_signed"], 1)
            self.assertEqual(rep["receipts"], rep["records"])
            self.assertEqual(rep["signatures_checked"], rep["records"])
            self.assertGreaterEqual(rep["seats"]["ann"], 3)
            self.assertGreaterEqual(rep["seats"]["bo"], 3)
            self.assertIn(SYSTEM, rep["seats"])
            keys = Keyring(folder)
            log = [json.loads(ln) for ln in lines(os.path.join(folder, "log.jsonl"))]
            for raw, ev in zip(lines(os.path.join(folder, RECEIPTS)), log, strict=True):
                r = json.loads(raw)
                self.assertIsNone(shape_error(r))
                self.assertEqual(raw, jcs(r))  # stored canonical
                self.assertEqual(r["agent"]["id"], ev["agent"] or SYSTEM)
                self.assertEqual(r["sig"]["kid"], keys.kid(r["agent"]["id"]))
            for name in os.listdir(os.path.join(folder, "keys")):
                self.assertEqual(os.stat(os.path.join(folder, "keys", name)).st_mode & 0o777, 0o600)

    def test_a_receipt_checks_out_by_the_drafts_construction_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = busy(tmp, notes=2)
            keys = {row["seat"]: row for row in map(json.loads, lines(os.path.join(folder, KEYS)))}
            prev = None
            for raw in lines(os.path.join(folder, RECEIPTS)):
                r = json.loads(raw)
                hash_input = jcs({**r, "chain": {k: v for k, v in r["chain"].items() if k != "hash"}, "sig": {k: v for k, v in r["sig"].items() if k != "value"}})
                self.assertEqual(hash_input, opened(r))
                d = hashlib.sha256(hash_input).digest()
                self.assertEqual(r["chain"]["hash"], "sha256:" + d.hex())
                self.assertEqual(r["chain"]["prevHash"], prev)
                pub = __import__("base64").urlsafe_b64decode(keys[r["agent"]["id"]]["x"] + "==")
                self.assertTrue(ed25519.verify(pub, b"NOA-Receipt-v0.1-sig:" + d, __import__("base64").b64decode(r["sig"]["value"])))
                self.assertEqual(TAG, b"NOA-Receipt-v0.1-sig:")
                prev = r["chain"]["hash"]

    def test_a_changed_log_line_is_caught_even_with_the_same_length(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = busy(tmp)
            path = os.path.join(folder, "log.jsonl")
            with open(path, "rb") as fh:
                data = fh.read()
            with open(path, "wb") as fh:
                fh.write(data.replace(b'"body":"note 3"', b'"body":"note 5"', 1))
            rep = check(folder)
            self.assertFalse(rep["ok"])
            self.assertIn("record-changed", {p["what"] for p in rep["problems"]})

    def test_a_forged_signature_a_dropped_receipt_and_a_second_key_are_caught(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = busy(tmp)
            path = os.path.join(folder, RECEIPTS)
            rows = lines(path)
            r = json.loads(rows[4])
            sig = bytearray(__import__("base64").b64decode(r["sig"]["value"]))
            sig[0] ^= 1
            r["sig"]["value"] = __import__("base64").b64encode(bytes(sig)).decode()
            with open(path, "wb") as fh:
                fh.write(b"\n".join([*rows[:4], jcs(r), *rows[5:]]) + b"\n")
            self.assertIn("signature-invalid", {p["what"] for p in check(folder)["problems"]})
            with open(path, "wb") as fh:
                fh.write(b"\n".join([*rows[:4], *rows[5:]]) + b"\n")
            found = {p["what"] for p in check(folder)["problems"]}
            self.assertIn("chain-sequence-gap", found)
            self.assertIn("record-unsigned", found)
            with open(path, "wb") as fh:
                fh.write(b"\n".join(rows) + b"\n")
            self.assertTrue(check(folder)["ok"])
            other = ed25519.public_key(os.urandom(32))
            with open(os.path.join(folder, KEYS), "ab") as fh:
                fh.write(jcs({"alg": "ed25519", "kid": thumbprint(other), "seat": "ann", "x": b64url(other)}) + b"\n")
            self.assertIn("key-discontinuity", {p["what"] for p in check(folder)["problems"]})

    def test_a_receipt_signed_with_another_seats_key_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = busy(tmp)
            keys = Keyring(folder)
            path = os.path.join(folder, RECEIPTS)
            rows = [json.loads(x) for x in lines(path)]
            i = next(n for n, r in enumerate(rows) if r["agent"]["id"] == "ann")
            r = rows[i]
            r["sig"]["kid"] = keys.kid("bo")  # bo signs a record ann wrote, and relinks the chain after it
            body = {**r, "chain": {k: v for k, v in r["chain"].items() if k != "hash"}, "sig": {"alg": "ed25519", "kid": keys.kid("bo")}}
            d = hashlib.sha256(jcs(body)).digest()
            rows[i] = {**body, "chain": {**body["chain"], "hash": "sha256:" + d.hex()}, "sig": {**body["sig"], "value": __import__("base64").b64encode(ed25519.sign(keys.seed("bo"), TAG + d)).decode()}}
            with open(path, "wb") as fh:
                fh.write(b"".join(jcs(x) + b"\n" for x in rows))
            found = {p["what"] for p in check(folder)["problems"]}
            self.assertTrue({"key-unknown", "chain-key-discontinuity"} & found, found)

    def test_records_written_without_a_signer_are_signed_on_the_next_attach(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = busy(tmp, notes=2)
            before = check(folder)["receipts"]
            with Fleet("rc", home=tmp) as f:  # no signer: an older tz, or TZ_RECEIPTS=0
                f.join("ann").call("publish", {"claim": {"kind": "evidence", "priority": "low", "body": "late"}, "key": "k/late"})
            self.assertIn("record-unsigned", {p["what"] for p in check(folder)["problems"]})
            with Fleet("rc", home=tmp) as f:
                attach(f)
            rep = check(folder)
            self.assertTrue(rep["ok"], rep["problems"])
            self.assertGreater(rep["receipts"], before)

    def test_an_old_log_starts_signing_at_its_next_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Fleet("rc", home=tmp, captains=("ann",)) as f:
                ann = f.join("ann")
                for n in range(70):
                    ann.call("publish", {"claim": {"kind": "evidence", "priority": "low", "body": f"old {n}"}, "key": f"o/{n}"})
                old = f.log.seq
                attach(f)
                self.assertFalse(os.path.exists(os.path.join(f.folder, RECEIPTS)))
                ann.call("publish", {"claim": {"kind": "evidence", "priority": "low", "body": "new"}, "key": "o/new"})
                folder = f.folder
            rep = check(folder)
            self.assertTrue(rep["ok"], rep["problems"])
            self.assertEqual(rep["first_signed"], old + 1)

    def test_turned_off_by_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["TZ_RECEIPTS"] = "0"
            try:
                with Fleet("rc", home=tmp) as f:
                    self.assertIsNone(attach(f))
                    self.assertIsNone(f.log.tap)
            finally:
                del os.environ["TZ_RECEIPTS"]


class Exports(unittest.TestCase):
    def test_receipts_checkpoint_and_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = busy(tmp)
            out = list(export_receipts(folder))
            self.assertEqual(len(out), check(folder)["receipts"])
            self.assertEqual(len(list(export_receipts(folder, since=5))), len(out) - 5)
            cp = export_checkpoint(folder)
            last = json.loads(out[-1])
            self.assertEqual((cp["spec"], cp["chain"], cp["highestSeq"], cp["headHash"]), ("noa.checkpoint/0.1", "tz:rc", last["chain"]["seq"], last["chain"]["hash"]))
            self.assertTrue(verify_checkpoint(cp, Keyring(folder)))
            self.assertFalse(verify_checkpoint({**cp, "highestSeq": cp["highestSeq"] - 1}, Keyring(folder)))
            self.assertTrue(CP_TAG.startswith(b"NOA-Checkpoint"))
            jwks = export_keys(folder)["keys"]
            self.assertEqual({k["tz_seat"] for k in jwks}, {"ann", "bo", SYSTEM})
            for k in jwks:
                self.assertEqual((k["kty"], k["crv"]), ("OKP", "Ed25519"))
                self.assertEqual(k["kid"], thumbprint(__import__("base64").urlsafe_b64decode(k["x"] + "==")))

    def test_aat_is_one_chained_session_with_seat_signatures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = busy(tmp)
            recs = [json.loads(x) for x in export_aat(folder)]
            keys = Keyring(folder)
            self.assertEqual(recs[0]["action_detail"]["event"], "session_start")
            self.assertEqual(recs[-1]["action_detail"]["event"], "session_end")
            self.assertEqual(len(recs), check(folder)["records"] + 2)
            prev, raw_hashes = None, []
            for n, r in enumerate(recs):
                self.assertEqual((r["sequence_number"], r["prev_hash"]), (n, prev))
                self.assertEqual(len({r["session_id"] for r in recs}), 1)
                for field in ("record_id", "timestamp", "agent_id", "principal", "agent_version", "session_id", "action_type", "action_detail", "outcome", "trust_level", "parent_record_id", "prev_hash", "record_phase"):
                    self.assertIn(field, r)
                seat = r["agent_id"].rpartition(":")[2]
                unsigned = {k: v for k, v in r.items() if k != "signature"}
                self.assertEqual(r["signer_kid"], keys.kid(seat))
                self.assertTrue(ed25519.verify(keys.public[seat][1], hashlib.sha256(jcs(unsigned)).digest(), __import__("base64").urlsafe_b64decode(r["signature"] + "==")))
                prev = hashlib.sha256(jcs(r)).hexdigest()
                raw_hashes.append(bytes.fromhex(prev))
            self.assertEqual(recs[-1]["action_detail"]["session_hash"], hashlib.sha256(b"".join(raw_hashes[:-1])).hexdigest())
            self.assertEqual(recs[1]["action_detail"]["tool_name"], "tz.fleet.open")

    def test_otlp_has_one_genai_span_per_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = busy(tmp)
            doc = export_otlp(folder)
            spans = doc["resourceSpans"][0]["scopeSpans"][0]["spans"]
            self.assertEqual(len(spans), check(folder)["records"])
            for s in spans:
                self.assertEqual((len(s["traceId"]), len(s["spanId"]), s["kind"]), (32, 16, 1))
                self.assertTrue(s["name"].startswith("execute_tool tz."))
                self.assertIsInstance(s["startTimeUnixNano"], str)
                attrs = {a["key"]: a["value"] for a in s["attributes"]}
                self.assertEqual(attrs["gen_ai.operation.name"], {"stringValue": "execute_tool"})
                self.assertIn("intValue", attrs["tz.seq"])
                self.assertIn("tz.receipt.hash", attrs)
            self.assertEqual(json.loads(json.dumps(doc)), doc)


class VerifyCommand(Scratch):
    """Through the CLI and a real daemon: claims and puts from two seats, then tz verify and an export."""

    def test_verify_after_real_work(self) -> None:
        self.assertEqual(self.tz("ann", "claim", "a.py", "edit a").rc, 0)
        self.assertEqual(self.tz("bo", "put", "note/x", "a fact").rc, 0)
        self.assertEqual(self.tz("ann", "done", "edited a").rc, 0)
        r = self.tz("ann", "verify")
        self.assertEqual(r.rc, 0, self.show(r, "verify"))
        self.assertIn("ok tz verify: fleet fx", r.out)
        self.assertIn("ann", r.out)
        self.assertIn("bo", r.out)
        j = self.tz("ann", "verify", "--json")
        self.assertTrue(json.loads(j.out)["ok"])
        e = self.tz("ann", "verify", "--export", "receipts")
        self.assertEqual(e.rc, 0, self.show(e, "verify", "--export", "receipts"))
        self.assertTrue(all(json.loads(x)["spec"] == "noa.receipt/0.1" for x in e.out.splitlines()))
        path = os.path.join(self.home, "fx", "log.jsonl")
        with open(path, "rb") as fh:
            data = fh.read()
        with open(path, "wb") as fh:
            fh.write(data.replace(b'"a fact"', b'"b fact"', 1))
        bad = self.tz("ann", "verify")
        self.assertEqual(bad.rc, 2, self.show(bad, "verify"))
        self.assertIn("record-changed", bad.out)
        with open(path, "wb") as fh:
            fh.write(data)


if __name__ == "__main__":
    unittest.main()

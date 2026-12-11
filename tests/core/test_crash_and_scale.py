"""Crash recovery, deterministic State refold, Busy lock, and 100,000-line (<2ms) scale benchmark."""

from __future__ import annotations

import os
import statistics
import tempfile
import time
import unittest

from tz.core import Busy, CollisionRules, Fleet, State
from tz.core.log import encode_line, read_log, scan_bytes, stamp


class TestCrashRefoldAndScale(unittest.TestCase):
    def test_single_writer_busy_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Fleet("locked", home=tmp):
                with self.assertRaises(Busy):
                    Fleet("locked", home=tmp)

    def test_deterministic_refold_and_torn_line_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Fleet("crash", home=tmp, captains=("lead",), boards={"ops": ["alice", "lead"]}) as f:
                lead = f.join("lead")
                alice = f.join("alice", role="eng")
                bob = f.join("bob", role="eng")

                t1 = f.spawn("part 1", agent="alice", key="p1", about=["src/a.py"])
                t2 = f.spawn("part 2", needs=["p1"], agent="bob", key="p2")
                alice.call("take")
                alice.call("note", {"text": "editing a", "writes": ["src/a.py"]})
                lead.call("publish", {"claim": {"kind": "decision", "priority": "standing", "body": "v1"}, "key": "spec", "board": "ops"})
                lead.call("publish", {"claim": {"kind": "decision", "priority": "standing", "body": "v2"}, "key": "spec", "board": "ops"})
                f.send("alice", "check spec", ask=True)
                m = alice.call("recv")["ok"]
                alice.call("send", {"to": "_tz", "body": "checked", "re": m["address"]})
                alice.call("finish", {"result": "done p1"})
                bob.call("take")
                f.spent(alice, 420, input=300, output=120, ctx_window=5000)
                f.record_commit("v1/core", "deadbeef1234", ["src/a.py"], agent="alice", task="t1")

                # Live State MUST equal fresh State refolded from disk!
                disk_state = State.from_log("crash", f.log.path)
                self.assertEqual(disk_state, f.state)
                log_path = f.log.path

            # Simulate SIGKILL mid-line write (no trailing newline, broken JSON)
            with open(log_path, "ab") as raw:
                raw.write(b'{"v":2,"seq":999,"t":"2026-12-04T00:00:00.000Z","fleet":"crash","kind":"task.no')

            # Reopen recovers cleanly with torn == 1 and zero seq gaps
            with Fleet("crash", home=tmp) as f2:
                self.assertEqual(f2.log.torn, 1)
                seq_before = f2.log.seq
                t3 = f2.spawn("post-crash task", agent="alice")
                self.assertEqual(f2.log.seq, seq_before + 1)
                self.assertEqual(f2.read(t3)["status"], "ready")
                self.assertEqual(State.from_log("crash", f2.log.path), f2.state)

            # Byte-by-byte truncation of the final valid line always recovers cleanly
            with open(log_path, "rb") as rf:
                full = rf.read()
            last_nl = full.rstrip(b"\n").rfind(b"\n")
            good_events, _ = read_log(log_path)
            for cut in range(last_nl + 2, len(full) - 1, 7):
                evs, torn, _, last_seq = scan_bytes(full[:cut], seq=0, final=True)
                self.assertEqual(len(evs), len(good_events) - 1)
                self.assertEqual(last_seq, len(evs))
                self.assertGreaterEqual(torn, 1)

    def test_kill_at_every_write_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Fleet("killall", home=tmp, captains=("lead",), boards={"b": ["lead", "alice"]}) as f:
                lead = f.join("lead")
                alice = f.join("alice", role="eng")
                bob = f.join("bob", role="eng")
                t1 = f.spawn("step 1", agent="alice", key="s1")
                f.spawn("step 2", needs=[t1], agent="bob", key="s2")
                alice.call("take")
                alice.call("note", {"text": "editing", "writes": ["src/x.py"]})
                lead.call("publish", {"claim": {"kind": "decision", "priority": "standing", "body": "rule"}, "key": "k", "board": "b"})
                m = f.send("alice", "ping", ask=True)
                alice.call("recv")
                alice.call("send", {"to": "_tz", "body": "pong", "re": m})
                alice.call("finish", {"result": "done"})
                bob.call("take")
                f.spent(alice, 250, input=200, output=50, ctx_window=4000)
                f.record_commit("v1/core", "1234567890ab", ["src/x.py"], agent="alice", task="t1")
                log_path = f.path

            with open(log_path, "rb") as rf:
                lines = rf.read().splitlines(keepends=True)
            self.assertGreater(len(lines), 15)

            # Kill mid-line at EVERY single written event (1..N)
            prefix = b""
            for i, line in enumerate(lines):
                half = line[: max(1, len(line) // 2)]
                evs, torn, _, last_seq = scan_bytes(prefix + half, seq=0, final=True)
                self.assertEqual(len(evs), i)
                self.assertEqual(last_seq, i)
                self.assertEqual(torn, 1)
                prefix += line

            # Reopen after mid-line crash at 3 checkpoints -> seamless recovery & deterministic refold
            for idx in (3, len(lines) // 2, len(lines) - 1):
                cdir = os.path.join(tmp, f"chk_{idx}")
                fdir = os.path.join(cdir, "killall")
                os.makedirs(fdir, exist_ok=True)
                clog = os.path.join(fdir, "log.jsonl")
                with open(clog, "wb") as wf:
                    wf.write(b"".join(lines[:idx]) + lines[idx][: max(1, len(lines[idx]) // 2)])
                with Fleet("killall", home=cdir) as rfleet:
                    self.assertEqual(rfleet.log.torn, 1)
                    self.assertEqual(rfleet.seq, idx)
                    rfleet.spawn(f"recovered-{idx}")
                    self.assertEqual(rfleet.seq, idx + 1)
                    self.assertEqual(State.from_log("killall", rfleet.path), rfleet.state)

    def test_100k_events_scale_call_and_peek_under_2ms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Create fleet with open header + two seats + running task
            with Fleet("scale100k", home=tmp, limits={"tasks": 200_000, "messages": 200_000}) as f:
                alice = f.join("alice", role="eng")
                bob = f.join("bob", role="eng")
                f.spawn("long-running work", agent="alice")
                alice.call("take")
                f.spawn("bob work", agent="bob")
                bob.call("take")
                log_path = f.log.path
                base_seq = f.log.seq
                alice_tok = alice.token

            # Bulk-append valid v:2 events up to 100,000 total lines
            target = 100_000
            ts = stamp()
            chunks: list[bytes] = []
            for seq in range(base_seq + 1, target + 1):
                if seq % 20 == 0:
                    ev = {
                        "v": 2, "seq": seq, "t": ts, "fleet": "scale100k", "kind": "usage",
                        "task": None, "agent": "bob", "trace": None,
                        "body": {"seat": "s2", "agent": "bob", "tokens": 100, "input": 80, "output": 20},
                    }
                else:
                    ev = {
                        "v": 2, "seq": seq, "t": ts, "fleet": "scale100k", "kind": "task.note",
                        "task": "t2", "agent": "bob", "trace": None,
                        "body": {"text": f"step {seq}", "reads": [], "writes": [], "sha": None, "overlaps": []},
                    }
                chunks.append(encode_line(ev))
            with open(log_path, "ab") as lf:
                lf.write(b"".join(chunks))

            # Reopen at 100,000 lines and benchmark live call() + peek()
            with Fleet("scale100k", home=tmp) as f:
                self.assertEqual(f.log.seq, target)
                # Warm up one call so cursor catches up to 100k
                warm = f.call(alice_tok, "note", {"text": "warmup"})
                self.assertIn("ok", warm)
                cur = warm["cursor"]

                call_ms: list[float] = []
                peek_ms: list[float] = []
                for i in range(50):
                    t0 = time.perf_counter()
                    pk = f.peek(alice_tok)
                    peek_ms.append((time.perf_counter() - t0) * 1000.0)
                    self.assertFalse(pk["urgent"])

                    t1 = time.perf_counter()
                    r = f.call(alice_tok, "note", {"text": f"bench {i}"}, cursor=cur)
                    call_ms.append((time.perf_counter() - t1) * 1000.0)
                    self.assertIn("ok", r)
                    cur = r["cursor"]

                med_call = statistics.median(call_ms)
                p95_call = sorted(call_ms)[int(len(call_ms) * 0.95)]
                med_peek = statistics.median(peek_ms)
                p95_peek = sorted(peek_ms)[int(len(peek_ms) * 0.95)]
                print(
                    f"\n[100k benchmark] call median={med_call:.3f}ms p95={p95_call:.3f}ms | "
                    f"peek median={med_peek:.3f}ms p95={p95_peek:.3f}ms"
                )
                self.assertLess(med_call, 2.0, f"call median {med_call:.3f}ms >= 2.0ms")
                self.assertLess(med_peek, 1.0, f"peek median {med_peek:.3f}ms >= 1.0ms")

    def test_damaged_middle_line_is_refused_and_a_torn_tail_is_not(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            with Fleet("mid", home=home) as fleet:
                seat = fleet.join("a")
                for i in range(5):
                    seat.call("publish", {"claim": {"kind": "evidence", "body": f"n{i}"}, "key": f"k/{i}"})
            path = os.path.join(home, "mid", "log.jsonl")
            with open(path, "rb") as f:
                whole = f.read()
            lines = whole.split(b"\n")
            with open(path, "wb") as f:  # a torn last line is normal crash recovery
                f.write(whole + b'{"v":2,"seq":')
            with Fleet("mid", home=home) as fleet:
                self.assertEqual(fleet.log.seq, len(lines) - 1)
            lines[3] = b"junk"
            damaged = b"\n".join(lines)
            with open(path, "wb") as f:
                f.write(damaged)
            with self.assertRaisesRegex(ValueError, "damaged line hides the records after it"):
                Fleet("mid", home=home)
            with open(path, "rb") as f:
                self.assertEqual(f.read(), damaged)  # nothing written on top
            with open(path, "wb") as f:  # the refusal let go of the writer lock
                f.write(whole)
            with Fleet("mid", home=home) as fleet:
                self.assertEqual(fleet.log.seq, len(lines) - 1)


if __name__ == "__main__":
    unittest.main()

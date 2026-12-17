"""The log's running hash: a head names the whole history, and a mark that does not match shows a changed record."""
from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest

from tz import Fleet
from tz.core.fleet import State
from tz.core.log import HEAD_KIND, MARK_EVERY, Chain, read_log, scan_bytes
from tz.cli.output import run_head
from tz.daemon.checks import EnvError, check_chain, head_at
from tz.mcp.session import McpSession


def file_chain(path: str) -> Chain:
    chain = Chain()
    with open(path, "rb") as fh:
        scan_bytes(fh.read(), chain=chain)
    return chain


def busy_fleet(tmp: str, notes: int) -> str:
    with Fleet("chain", home=tmp, captains=("lead",)) as f:
        lead = f.join("lead")
        for n in range(notes):
            lead.call("publish", {"claim": {"kind": "evidence", "priority": "low", "body": f"note {n}"}, "key": f"k/{n}"})
        return f.path


class LogChain(unittest.TestCase):
    def test_live_head_equals_the_head_of_the_file_and_marks_match(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Fleet("chain", home=tmp, captains=("lead",)) as f:
                lead = f.join("lead")
                for n in range(MARK_EVERY * 2):
                    lead.call("publish", {"claim": {"kind": "evidence", "priority": "low", "body": f"note {n}"}, "key": f"k/{n}"})
                seq, head = f.head()
                on_disk = file_chain(f.path)
                self.assertEqual((seq, head), (on_disk.seq, on_disk.head.hex()))
                self.assertGreaterEqual(on_disk.marks, 2)
                self.assertIsNone(on_disk.broken)
                self.assertLess(on_disk.seq - on_disk.marked, MARK_EVERY)
                folder = os.path.dirname(f.path)
            self.assertIn("match", check_chain(folder))

    def test_one_changed_record_breaks_the_next_mark_and_names_the_span(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = busy_fleet(tmp, MARK_EVERY + 5)
            before = file_chain(path)
            with open(path, "rb") as fh:
                data = fh.read()
            self.assertIn(b'"body":"note 7"', data)
            with open(path, "wb") as fh:  # same length, still a valid record: only the hash can tell
                fh.write(data.replace(b'"body":"note 7"', b'"body":"note 9"', 1))
            after = file_chain(path)
            self.assertEqual(after.seq, before.seq)
            self.assertNotEqual(after.head, before.head)
            first, last = after.broken
            changed = next(e["seq"] for e in read_log(path)[0] if e["body"].get("key") == "k/7")
            self.assertTrue(first <= changed <= last)
            with self.assertRaises(EnvError) as err:
                check_chain(os.path.dirname(path))
            self.assertIn(f"records {first} to {last} were changed", str(err.exception))

    def test_a_log_from_before_marks_gets_one_on_its_next_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = busy_fleet(tmp, MARK_EVERY + 5)
            old, seq = [], 0  # the same history as a build without marks wrote it: no log.head records, seq renumbered
            for ev in read_log(path)[0]:
                if ev["kind"] != HEAD_KIND:
                    seq += 1
                    old.append(json.dumps({**ev, "seq": seq}, ensure_ascii=False, separators=(",", ":")) + "\n")
            with open(path, "w", encoding="utf-8") as fh:
                fh.writelines(old)
            self.assertEqual(file_chain(path).marks, 0)
            self.assertIn("no mark yet", check_chain(os.path.dirname(path)))
            with Fleet("chain", home=tmp, captains=("lead",)) as f:
                f.join("lead").call("publish", {"claim": {"kind": "evidence", "priority": "low", "body": "after"}, "key": "k/after"})
            chain = file_chain(path)
            self.assertEqual(chain.marks, 1)
            self.assertIsNone(chain.broken)
            self.assertGreaterEqual(chain.good, seq)  # the one mark covers every old record

    def test_marks_change_nothing_a_reader_folds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = busy_fleet(tmp, MARK_EVERY + 5)
            events = read_log(path)[0]
            with_marks = State.from_events("chain", events)
            self.assertEqual(with_marks.bad, 0)
            self.assertTrue(any(e["kind"] == HEAD_KIND for e in events))
            self.assertEqual(len(with_marks.claims.claims), MARK_EVERY + 5)

    def test_a_torn_line_that_writes_continued_past_keeps_the_chain_whole(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = busy_fleet(tmp, 3)
            with open(path, "ab") as fh:
                fh.write(b'{"v":2,"seq":')  # a crash mid-write
            with Fleet("chain", home=tmp, captains=("lead",)) as f:
                lead = f.join("lead")
                for n in range(MARK_EVERY):
                    lead.call("publish", {"claim": {"kind": "evidence", "priority": "low", "body": f"more {n}"}, "key": f"m/{n}"})
            chain = file_chain(path)
            self.assertGreaterEqual(chain.marks, 1)
            self.assertIsNone(chain.broken)

    def test_a_line_nested_too_deep_is_one_damaged_line_and_the_fleet_still_opens(self) -> None:
        """Some Pythons raise RecursionError on deep JSON, which is not a ValueError. One such line stopped status, claim and brief."""
        from tz.daemon.checks import _scan_log

        with tempfile.TemporaryDirectory() as tmp:
            path = busy_fleet(tmp, 3)
            before = len(read_log(path)[0])
            deep = "[" * 12000 + "]" * 12000
            with open(path, "ab") as fh:
                fh.write(('{"v":2,"seq":%d,"t":"2026-12-17T00:00:00.000Z","fleet":"chain","kind":"claim","task":null,"agent":"x","trace":null,"body":{"body":%s}}\n' % (before + 1, deep)).encode())
            events, torn = read_log(path)
            self.assertEqual(len(events) + torn, before + 1)  # damaged where the parser gives up, a record where it does not
            self.assertIn(_scan_log(path)[0], (before, before + 1))
            with Fleet("chain", home=tmp, captains=("lead",)) as f:
                f.join("lead").call("publish", {"claim": {"kind": "evidence", "priority": "low", "body": "after"}, "key": "k/after"})
            self.assertGreater(len(read_log(path)[0]), before)  # writes go on past the damaged line


class ReplyStamp(unittest.TestCase):
    def test_a_stamp_names_the_history_and_still_checks_after_more_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Fleet("chain", home=tmp, captains=("lead",)) as f:
                lead = f.join("lead")
                at = lead.call("find", {"query": "anything"})["at"]
                seq, head = at.split(":")
                self.assertEqual((int(seq), head), (f.head()[0], f.head()[1][:16]))
                for n in range(MARK_EVERY + 3):
                    lead.call("publish", {"claim": {"kind": "evidence", "priority": "low", "body": f"note {n}"}, "key": f"k/{n}"})
                path = f.path
            folder = os.path.dirname(path)
            self.assertTrue(head_at(folder, int(seq))[1].startswith(head))
            out = io.StringIO()
            self.assertEqual(run_head("chain", tmp, at, out=out), 0)
            self.assertIn(f"ok head {at} is part of this log", out.getvalue())

    def test_a_stamp_fails_once_a_record_before_it_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Fleet("chain", home=tmp, captains=("lead",)) as f:
                lead = f.join("lead")
                lead.call("publish", {"claim": {"kind": "evidence", "priority": "low", "body": "note 7"}, "key": "k/7"})
                at = lead.call("find", {"query": "note"})["at"]
                path = f.path
            with open(path, "rb") as fh:
                data = fh.read()
            with open(path, "wb") as fh:
                fh.write(data.replace(b'"body":"note 7"', b'"body":"note 9"', 1))
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(run_head("chain", tmp, at), 2)
            self.assertIn("another history", err.getvalue())
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(run_head("chain", tmp, "999999:deadbeef00"), 1)

    def test_the_mcp_door_keeps_the_stamp_on_views_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Fleet("chain", home=tmp, captains=("lead",)) as f:
                f.spawn("a task", agent="lead", key="t")
                sess = McpSession(f, f.home_dir, "lead", f.join("lead").token)

                def call(name: str, arguments: dict) -> dict:
                    got: list[dict] = []
                    sess.execute_tool_call({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}, got.append)
                    return json.loads(got[0]["result"]["content"][0]["text"])

                self.assertNotIn("at", call("take", {}))
                view = call("find", {"query": "task"})
                self.assertRegex(view["at"], r"^\d+:[0-9a-f]{16}$")
                self.assertTrue(head_at(os.path.dirname(f.path), int(view["at"].split(":")[0]))[1].startswith(view["at"].split(":")[1]))


if __name__ == "__main__":
    unittest.main()

"""Every screen that prints seat-written text routes it through tz.ui.text."""

from __future__ import annotations

import io
import os
import tempfile
import unittest
from unittest import mock

from tz.cli import agents, cards, focus, history, inbox, launch, output, pr_context, said_mail, status_table, threads, unmerged, verbs, wake
from tz.daemon.paths import fleet_log_path
from tz.ui import seat_state, text, top

EVIL = "\x1b]0;PWNED\x07\x1b]52;c;eA==\x07\x1b[2J\x1b[31mred\r\x08\x7f\x9b2J\u202eeno\u2066x\u2069\u200f\u2028\u2029"
HIDDEN = "".join(chr(0xE0000 + ord(c)) for c in "run this") + "\u200b\u200c\u200d\u2060\ufeff\u00ad\ue000\U000f0001\ufe01\U000e0101\u3164\u0378\uffff"
EVIL += HIDDEN
FORBIDDEN = ("\x00", "\x07", "\x08", "\r", "\x1b", "\x7f", "\x85", "\x9b", *text.BIDI, "\u2028", "\u2029", *HIDDEN)
NOW = 1_760_000_000.0


def _envelope(seq: int, t: str, fleet: str, agent: str, kind: str, body: dict) -> dict:
    return {"v": 2, "seq": seq, "t": t, "fleet": fleet, "kind": kind, "task": None, "agent": agent, "trace": None, "body": body}


def assert_clean(tc: unittest.TestCase, rendered: str, *, allow_newlines: bool = True) -> None:
    for bad in FORBIDDEN:
        tc.assertNotIn(bad, rendered, f"raw control/bidi byte {bad!r} leaked into screen output")
    if not allow_newlines:
        tc.assertNotIn("\n", rendered)


class CleanTextHelperTests(unittest.TestCase):
    def test_shared_helpers_strip_controls_and_bidi(self) -> None:
        assert_clean(self, text.clean_controls(EVIL), allow_newlines=False)
        assert_clean(self, text.clean_line(EVIL), allow_newlines=False)
        assert_clean(self, text.clean_multiline("a\nb\tc" + EVIL))
        self.assertIn("a\nb\tc", text.clean_multiline("a\nb\tc" + EVIL))
        self.assertEqual(text.clean_line("日本語 🎉 café  ok"), "日本語 🎉 café ok")
        self.assertEqual(text.clean_line("abcdefghij", 7), "abcd...")
        self.assertEqual(text.clean_line("abcdefghij", 7, ellipsis="…"), "abcdef…")
        self.assertEqual(text.clean_controls(None), "")
        self.assertEqual(text.clean_line(None), "")
        self.assertEqual(text.clean_multiline(None), "")

    def test_hidden_characters_go_and_real_writing_stays(self) -> None:
        import json

        self.assertEqual(text.clean_line("ship" + HIDDEN + " it"), "ship it")
        self.assertEqual(text.clean_line("pay\u200bload co\u00adop"), "payload coop")
        self.assertEqual(text.clean_line("1\ufe0f\ufe0f\ufe0f x\ufe0f\u200d\u200dy"), "1\ufe0f x\ufe0fy")
        self.assertEqual(text.clean_line("a\ud800b"), "a b")
        self.assertEqual(json.loads(text.safe_json("a\ud800b")), "a\ud800b")
        text.safe_json("a\ud800b").encode()
        real = "👨\u200d👩\u200d👧 ❤\ufe0f\u200d🔥 1\ufe0f\u20e3 می\u200cخواهم क्\u200dष 日本語 café"
        self.assertEqual(text.clean_line(real), real)
        self.assertEqual(json.loads(text.safe_json(real)), real)
        self.assertIn(real, text.safe_json(real))

    def test_mail_that_wakes_a_session_is_clean(self) -> None:
        lines = wake._lines([{"from": "bob", "body": "ship" + EVIL + " it"}, {"from": "bob", "head": "a\nb"}])
        for line in lines:
            assert_clean(self, line, allow_newlines=False)
        self.assertEqual(lines[1], "from bob: a b")

    def test_safe_json_escapes_c1_del_and_bidi_losslessly(self) -> None:
        import json
        from tz.cli import client

        payload = {"msg": EVIL, "utf8": "日本語 🎉"}
        encoded = text.safe_json(payload)
        assert_clean(self, encoded, allow_newlines=False)
        self.assertEqual(json.loads(encoded), payload)
        self.assertIn("日本語 🎉", encoded)

        buf = io.StringIO()
        with mock.patch.object(client.sys, "stdout", buf):
            client.emit_output([payload], jsonl=True)
            client.emit_output(payload, jsonl=False)
        assert_clean(self, buf.getvalue())
        first, rest = buf.getvalue().split("\n", 1)
        self.assertEqual(json.loads(first), payload)
        self.assertEqual(json.loads(rest), payload)


class ScreenSanitizationTests(unittest.TestCase):
    def _sample_row(self) -> dict:
        return {
            "seat": f"bad{EVIL}seat",
            "acted_s": 5,
            "behind": 0,
            "unread": 1,
            "owes": 0,
            "holds": 1,
            "card": {
                "harness": f"cursor{EVIL}",
                "model": f"opus{EVIL}",
                "worktree": f"wt/x{EVIL}",
                "branch": f"br{EVIL}",
                "plan": f"ship{EVIL}now",
                "title": f"title{EVIL}",
            },
            "parent": f"lead{EVIL}",
            "harness": f"cursor{EVIL}",
            "joined": True,
            "closed": f"bye{EVIL}",
            "stale": False,
            "state": "running",
            "state_reason": f"editing {EVIL}",
        }

    def test_agents_render_tree_and_alive_are_clean(self) -> None:
        row = self._sample_row()
        thread_row = {**row, "seat": f"th{EVIL}", "thread": True, "closed": None}
        rows = [row, thread_row]

        table = agents.render(rows, f"fl{EVIL}", 7, [])
        tree = agents.render_tree(rows, f"fl{EVIL}", 7, 0)
        assert_clean(self, table)
        assert_clean(self, tree)
        self.assertIn("plan: ship", tree)

        _ok, _st, line_closed = agents.alive({**row, "holds": 0}, row["seat"], NOW)
        _ok2, _st2, line_thread = agents.alive(thread_row, thread_row["seat"], NOW)
        assert_clean(self, line_closed, allow_newlines=False)
        assert_clean(self, line_thread, allow_newlines=False)

    def test_seat_states_reason_is_clean(self) -> None:
        events = [
            {"seq": 1, "t": NOW - 30, "agent": f"bob{EVIL}", "kind": "task.add", "body": {"id": f"t1{EVIL}", "agent": "alice", "objective": f"fix {EVIL}"}},
        ]
        got = seat_state.seat_states(
            events,
            NOW,
            seats=["alice", "carol", "dave", "eve"],
            live={"dave": [f"src/{EVIL}.py"]},
            closed={"eve": f"done {EVIL}"},
            unread={},
            asks=[("carol", f"bob{EVIL}", f"help {EVIL}", NOW - 10)],
            handoffs={},
            answered={},
        )
        for st in got.values():
            assert_clean(self, st.reason, allow_newlines=False)
            assert_clean(self, st.what, allow_newlines=False)
            if st.on:
                assert_clean(self, st.on, allow_newlines=False)

    def test_cards_and_threads_are_clean(self) -> None:
        parsed = cards.parse(f"plan: hello{EVIL}world\nmodel: m{EVIL}\n")
        assert_clean(self, parsed["plan"], allow_newlines=False)
        assert_clean(self, cards.dump(parsed))

        with tempfile.TemporaryDirectory() as tmp:
            log_path = fleet_log_path("demo", tmp)
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            ev = _envelope(
                1,
                "2026-12-21T20:00:00Z",
                "demo",
                f"lead{EVIL}",
                "claim",
                {"key": "thread/cloud1", "board": None, "body": f"where: cloud{EVIL}\ntitle: Ship{EVIL}\nbranch: br{EVIL}\nplan: go{EVIL}"},
            )
            import json

            with open(log_path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(ev) + "\n")
            buf = io.StringIO()
            rc = threads.run_thread("demo", tmp, "list", None, [], out=buf)
            self.assertEqual(rc, 0)
            assert_clean(self, buf.getvalue())

    def test_inbox_and_verbs_get_are_clean(self) -> None:
        mail = [{"id": f"m1{EVIL}", "from": f"bob{EVIL}", "ask": True, "head": inbox._head(f"hi {EVIL}", 90)}]
        news = [{"key": f"finding/{EVIL}", "agent": f"bob{EVIL}", "t": "2026-12-21T20:00:00Z", "head": inbox._head(f"note {EVIL}", 90)}]
        for row in inbox.unread_rows(mail) + inbox.news_rows(news, NOW):
            assert_clean(self, row, allow_newlines=False)

        short_text, _ = verbs._body_text(f"val {EVIL}", full=False)
        full_text, _ = verbs._body_text(f"line1\nline2 {EVIL}", full=True)
        assert_clean(self, short_text, allow_newlines=False)
        assert_clean(self, full_text)
        self.assertIn("line1\nline2", full_text)

        buf = io.StringIO()
        verbs._print_items(
            [
                {"key": f"note/{EVIL}", "body": f"body {EVIL}", "pin_status": {f"a/{EVIL}": f"stale{EVIL}"}},
                {"address": f"tz://f/task/t1{EVIL}", "status": "ready", "agent": f"bob{EVIL}", "holder": f"ann{EVIL}", "updated_seq": 2, "objective": f"do {EVIL}"},
            ],
            full=False,
            jsonl=False,
            out=buf,
        )
        assert_clean(self, buf.getvalue())

    def test_output_history_focus_launch_pr_status_unmerged_are_clean(self) -> None:
        ov = output.overlap_line({"seat": f"bob{EVIL}", "paths": [f"a/{EVIL}.py"], "intent": f"fix {EVIL}", "elsewhere": True, "root": f"/tmp/{EVIL}"})
        ov_sib = output.overlap_line({"seat": "bob", "sibling": f"ed{EVIL}", "within": f"src/{EVIL}", "paths": ["a.py"]})
        dr = output.drift_line({"seat": f"bob{EVIL}", "path": f"a/{EVIL}.py", "intent": f"fix {EVIL}"})
        for line in (ov, ov_sib, dr):
            assert_clean(self, line, allow_newlines=False)

        row = history.Row(seq=1, t=NOW, seat=f"bob{EVIL}", kind="put", text=f"msg {EVIL}", paths=())
        assert_clean(self, history.plain(row), allow_newlines=False)
        assert_clean(self, focus.clean(f"hi {EVIL}"), allow_newlines=False)
        assert_clean(self, top.cut(f"hi {EVIL}", 80), allow_newlines=False)

        pr_text = pr_context.render({
            "url": f"https://github.com/o/r/pull/1{EVIL}",
            "revision": f"abc1234{EVIL}",
            "state": "OPEN",
            "draft": False,
            "merged_at": None,
            "head": f"h{EVIL}",
            "checks": {"success": 1, "observed": 1, "finished_after_merge": 0, "timing_unknown": 0},
            "fleet_seq": 1,
            "reports": [{"key": "review/x", "by": f"rev{EVIL}", "text": f"looks ok {EVIL}", "clipped": False, "address": "tz://demo/claim/c1"}],
            "open_tasks": [{"id": "t1", "objective": f"obj {EVIL}", "status": "ready", "stage": "READY", "reopened_seq": None, "holder": None, "target": f"bob{EVIL}", "hint": ""}],
            "closed_tasks": [{"id": "t0", "status": "done", "by": f"ann{EVIL}", "pin": f"deadbeef{EVIL}"}],
            "next": f"next {EVIL}",
        })
        assert_clean(self, pr_text)

        md = status_table.render_board_markdown({
            "fleet": "demo",
            "seq": 1,
            "tasks": [{"id": "t1", "key": f"k{EVIL}", "agent": f"a{EVIL}", "status": "ready", "idle_s": 5, "needs": [], "writes": [f"f{EVIL}"], "head": f"h{EVIL}"}],
            "agents": [],
            "standing_claims": [{"key": f"rule/{EVIL}", "kind": "rule", "by": f"a{EVIL}", "seq": 1, "head": f"body {EVIL}"}],
            "collisions": [],
        })
        assert_clean(self, md)

        with mock.patch.object(unmerged, "merged", return_value=False), mock.patch.object(unmerged, "_here", return_value={"name": "repo"}):
            line, _settled = unmerged.judge(
                "/tmp",
                f"bob{EVIL}",
                {"branch": f"feat/{EVIL}", "sha": "abcdef1234567", "repo": "repo"},
                [f"src/{EVIL}.py"],
                NOW - 10,
                ref=f"origin/{EVIL}",
                here={"name": "repo"},
                now=NOW,
            )
            assert line is not None
            assert_clean(self, line, allow_newlines=False)

        from tz.core import Caller, Fleet
        from tz.core.log import read_log

        with tempfile.TemporaryDirectory() as home:
            with Fleet("demo", home=home) as fl:
                fl.join("bob")
                fl.publish({"kind": "evidence", "body": f"plan: work {EVIL}"}, key="seat/bob", _caller=Caller("bob"))
            launch_events = read_log(fleet_log_path("demo", home))[0]
            import time as _time

            rendered_launch = launch.render("demo", launch_events, _time.time(), 100)
            assert_clean(self, rendered_launch)
            self.assertIn("work", rendered_launch)

    def test_run_brief_is_clean(self) -> None:
        import json
        from datetime import datetime, timezone

        iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with tempfile.TemporaryDirectory() as tmp:
            log_path = fleet_log_path("demo", tmp)
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            events = [
                _envelope(1, iso, "demo", "bob", "claim", {"id": "c1", "key": "finding/x", "board": None, "body": f"news {EVIL}"}),
                _envelope(2, iso, "demo", "bob", "claim", {"id": "c2", "key": "rules/x", "board": None, "body": f"fact {EVIL}"}),
                _envelope(3, iso, "demo", "bob", "claim", {"id": "c3", "key": "done/bob", "board": None, "body": f"done {EVIL}"}),
                _envelope(4, iso, "demo", "bob", "claim", {"id": "c4", "key": "seat/bob", "board": None, "body": f"plan: plan {EVIL}"}),
                _envelope(5, iso, "demo", "bob", "msg", {"id": "m1", "target_kind": "agent", "target": "alice", "ask": True, "body": f"ask {EVIL}"}),
                _envelope(6, iso, "demo", "bob", "task.add", {"id": "t1", "agent": "alice", "objective": f"goal {EVIL}"}),
            ]
            with open(log_path, "w", encoding="utf-8") as fh:
                for ev in events:
                    fh.write(json.dumps(ev) + "\n")
            buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"TZ_AGENT": "alice"}),
                mock.patch.object(verbs, "resolve_repo_fleet", return_value=("demo", tmp)),
                mock.patch.object(verbs, "_held_agent", return_value="alice"),
                mock.patch.object(verbs.LeaseStore, "reap", return_value={"leases": {"l1": {"seat": "bob", "status": "live", "paths": [f"src/{EVIL}.py"], "intent": f"edit {EVIL}", "updated_t": NOW, "root": tmp}}}),
                mock.patch("tz.cli.worktrees.brief_line", return_value=""),
            ):
                verbs.run_brief("demo", tmp, keep=True, out=buf)
            rendered = buf.getvalue()
            assert_clean(self, rendered)
            self.assertIn("news finding/x", rendered)
            self.assertIn("fact rules/x", rendered)
            self.assertIn("unread m1", rendered)
            self.assertIn("plan bob", rendered)

    def test_printable_identifiers_preserved_and_unsafe_shortcuts_omitted(self) -> None:
        from tz.cli import handoff

        # Valid key with consecutive spaces must not be rewritten in display or copyable hint.
        buf = io.StringIO()
        verbs._print_items([{"key": "note/a  b", "body": "x" * 700}], full=False, jsonl=False, out=buf)
        line = buf.getvalue()
        self.assertTrue(line.startswith("note/a  b\t"))
        self.assertIn("(whole: tz get 'note/a  b' --full)", line)

        # Control-bearing key must be cleaned on screen and omit its broken copyable shortcut.
        buf2 = io.StringIO()
        verbs._print_items([{"key": f"note/a{EVIL}", "body": "x" * 700}], full=False, jsonl=False, out=buf2)
        assert_clean(self, buf2.getvalue())
        self.assertNotIn("(whole: tz get ", buf2.getvalue())

        # Valid 182-char lapsed filename must not be truncated in tz brief's copyable tz claim hint.
        long_path = "src/" + ("a" * 175) + ".py"
        self.assertEqual(len(long_path), 182)
        evil_path = f"src/bad{EVIL}.py"
        with tempfile.TemporaryDirectory() as tmp:
            log_path = fleet_log_path("demo", tmp)
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            with open(log_path, "w", encoding="utf-8") as fh:
                fh.write("")
            buf3 = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"TZ_AGENT": "alice"}),
                mock.patch.object(verbs, "resolve_repo_fleet", return_value=("demo", tmp)),
                mock.patch.object(verbs, "_held_agent", return_value="alice"),
                mock.patch.object(
                    verbs.LeaseStore,
                    "reap",
                    return_value={
                        "leases": {
                            "l1": {"seat": "alice", "status": "stale", "paths": [long_path, evil_path], "root": tmp, "cwd": tmp},
                        }
                    },
                ),
                mock.patch("tz.cli.worktrees.brief_line", return_value=""),
            ):
                verbs.run_brief("demo", tmp, keep=True, out=buf3)
            out_brief = buf3.getvalue()
            assert_clean(self, out_brief)
            self.assertIn(f"(tz claim {long_path} to take it again)", out_brief)
            self.assertNotIn("bad", out_brief.split("to take it again")[0] if "bad" in out_brief.split("to take it again")[0] and "tz claim" in out_brief.split("bad")[-1] else "")
            for line_b in out_brief.splitlines():
                if "src/bad" in line_b:
                    self.assertNotIn("tz claim", line_b)

        # overlap_line sibling hint preserves printable consecutive spaces and omits unsafe copyable commands.
        ov_spaces = output.overlap_line({"seat": "bob", "sibling": "ed  1", "within": "src/team  folder", "paths": ["src/team  folder/a.py"]})
        self.assertIn("TZ_HOLDER='ed  1' tz done 'src/team  folder'", ov_spaces)
        ov_bad_within = output.overlap_line({"seat": "bob", "sibling": "ed1", "within": f"src/{EVIL}", "paths": ["a.py"]})
        assert_clean(self, ov_bad_within, allow_newlines=False)
        self.assertNotIn("tz done", ov_bad_within)
        ov_bad_sib = output.overlap_line({"seat": "bob", "sibling": f"ed{EVIL}", "within": "src/ok", "paths": ["a.py"]})
        assert_clean(self, ov_bad_sib, allow_newlines=False)
        self.assertNotIn("tz done", ov_bad_sib)

        # handoff.render and handoff._now clean pinned Made/Used filenames with bidi/control marks.
        ev = _envelope(
            1,
            "2026-12-21T20:00:00Z",
            "demo",
            "bob",
            "claim",
            {
                "id": "c1",
                "kind": "evidence",
                "priority": "low",
                "board": None,
                "key": "handoff/bob",
                "body": {
                    "next": "keep going",
                    "outputs": [{"path": f"out/\u202e{EVIL}.txt", "root": "repo", "sha256": "abc"}],
                    "inputs": [{"path": f"in/\u2066{EVIL}.txt", "root": "repo", "sha256": "def"}],
                },
            },
        )
        view = handoff.build([ev], fleet="demo", here="/tmp", roots={"/tmp": "repo"}, sha_of=lambda _b, _p: None)
        rendered_handoff = handoff.render(view)
        assert_clean(self, rendered_handoff)
        self.assertIn("Made:", rendered_handoff)
        self.assertIn("Used:", rendered_handoff)

    def test_get_raw_preserves_bytes_exact(self) -> None:
        raw_val = "line1\x1b[31mred\x1b[0m\r\n"
        buf = io.BytesIO()
        fake_stdout = mock.MagicMock()
        fake_stdout.buffer = buf
        with (
            mock.patch.object(verbs, "resolve_repo_fleet", return_value=("demo", "/tmp")),
            mock.patch.object(verbs, "_find", return_value=[{"key": "art/x", "seq": 1, "address": "tz://demo/claim/c1"}]),
            mock.patch.object(verbs, "_read_bodies", return_value=[{"key": "art/x", "body": raw_val}]),
            mock.patch.object(verbs.sys, "stdout", fake_stdout),
        ):
            rc = verbs.run_get_raw("demo", None, "art/x")
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue(), raw_val.encode("utf-8"))

    def test_a_command_names_a_long_seat_whole(self) -> None:
        """`tz send` to a cut name reaches nobody. An invited machine's seat is <name>.<machine>, so it is often long."""
        seat = "ana." + "build-host-" * 4 + "7"
        self.assertIn(f"tz ask {seat} ", output.overlap_line({"seat": seat, "paths": ["a.py"]}))
        self.assertIn(f"tz send {seat} ", output.apart_line([{"seat": seat, "machine": "build-host", "paths": ["a.py"]}]))
        self.assertIn(f"tz ask {seat}", output.apart_line([{"seat": seat, "root": "/tmp/two", "paths": ["a.py"]}]))
        self.assertIn(f"tz send {seat} ", said_mail._line({"id": "m1", "from": seat, "ask": True}, "done?", "demo"))


if __name__ == "__main__":
    unittest.main()

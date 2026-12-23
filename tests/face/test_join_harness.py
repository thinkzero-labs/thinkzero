"""A seat join records the harness the agent runs in (claude, codex, pi or unknown), and a relay acts as the seat it joined."""

from __future__ import annotations

from contextlib import chdir
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import tz
from tz import Fleet
from tz.core.fleet import State
from tz.core.log import read_log
from tz.daemon.auth import make_invite
from tz.daemon.server import serve
from tz.mcp.stdio import run_join_relay
from tz.cli.client import _mcp_ticket_path, _tmp_file, call_cli, sweep_seat_files
from tz.daemon.paths import SESSION_VARS
from tz.mcp.detect_harness import detect_harness

from .test_face import RelayHarness

_MARKERS = ("TZ_HARNESS", "CLAUDECODE", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "CURSOR_AGENT", "CURSOR_CONVERSATION_ID", "CODEX_SHELL", "PI_CODING_AGENT")


def _clean_env(**extra: str) -> dict[str, str]:
    return {**{k: v for k, v in os.environ.items() if k not in _MARKERS}, **extra}


class TestJoinHarness(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="tzh-", dir=tempfile.gettempdir())

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _joins(self, fleet: Fleet) -> list[dict]:
        return [ev["body"] for ev in read_log(fleet.path)[0] if ev["kind"] == "seat.join"]

    def test_mcp_join_records_client_harness(self) -> None:
        with Fleet("demo", home=self.tmp) as fleet, serve(fleet, home=self.tmp), mock.patch.dict(os.environ, _clean_env(CLAUDECODE="1"), clear=True):
            code = make_invite(os.path.join(self.tmp, "demo"), "demo", "alice")["code"]
            h = RelayHarness(run_join_relay, "demo", home=self.tmp)
            try:
                h.rpc(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "codex-mcp-client", "version": "0.172.0"}})
                body, err = h.tool(2, "join", {"code": code})
                self.assertFalse(err, body)
            finally:
                h.close()
            self.assertEqual([j.get("harness") for j in self._joins(fleet)], ["codex"])  # client name beats env markers
            self.assertEqual([a.get("harness") for a in fleet.agents()], ["codex"])

    def test_cli_join_records_env_harness_and_override(self) -> None:
        with Fleet("demo", home=self.tmp) as fleet, serve(fleet, home=self.tmp):
            fdir = os.path.join(self.tmp, "demo")
            for agent, env, want in (("bob", {"CODEX_THREAD_ID": "t1"}, "codex"), ("carol", {"CLAUDECODE": "1", "TZ_HARNESS": "pi"}, "pi"), ("dan", {}, "unknown")):
                code = make_invite(fdir, "demo", agent)["code"]
                with mock.patch.dict(os.environ, _clean_env(**env), clear=True):
                    call_cli("demo", [("tasks", {})], home=self.tmp, code=code, seat_file=os.path.join(self.tmp, f"{agent}.seat"))
            self.assertEqual([j.get("harness") for j in self._joins(fleet)], ["codex", "pi", "unknown"])

    def test_env_markers_name_pi_and_codex_desktop(self) -> None:
        # Pi sets PI_CODING_AGENT=true; Codex in the ChatGPT app sets only CODEX_SHELL. Both joined as unknown before.
        for env, want in (({"PI_CODING_AGENT": "true"}, "pi"), ({"CODEX_SHELL": "1"}, "codex"), ({"CLAUDECODE": "1", "PI_CODING_AGENT": "true"}, "claude"), ({"PI_CODING_AGENT": "true", "TZ_HARNESS": "cursor"}, "cursor")):
            self.assertEqual(detect_harness(environ=env), want, env)

    def test_day0_tools_after_join_act_as_the_joined_seat_with_its_role(self) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith("TZ_") and k not in SESSION_VARS} | {"TMPDIR": self.tmp, "TZ_SESSION": "sess-1"}
        # put discovers Git scopes. Even TMPDIR may sit inside the developer's repo.
        for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
            env.pop(key, None)
        work = os.path.join(self.tmp, "work")
        os.mkdir(work)
        # A literal Git directory has no path-list separator ambiguity. The
        # empty marker bounds tz's own stat-based root search as well.
        env["GIT_DIR"] = os.path.join(work, ".git")
        os.mkdir(env["GIT_DIR"])
        with chdir(work), Fleet("demo", home=self.tmp) as fleet, serve(fleet, home=self.tmp), mock.patch.dict(os.environ, env, clear=True):
            fleet.join("lead").call("publish", {"claim": {"kind": "evidence", "priority": "low", "body": "lead's"}, "key": "status/lead"})
            code = make_invite(os.path.join(self.tmp, "demo"), "demo", "worker-one", role="builder")["code"]
            h = RelayHarness(run_join_relay, "demo", home=self.tmp)
            try:
                h.rpc(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "claude-code"}})
                self.assertFalse(h.tool(2, "join", {"code": code})[1])
                claim = h.rpc(3, "tools/call", {"name": "claim", "arguments": {"target": "a.py", "intent": "edit a"}})["result"]
                self.assertIn("agent=worker-one", claim["content"][0]["text"])
                put = h.rpc(4, "tools/call", {"name": "put", "arguments": {"key": "status/worker-one", "fact": "x"}})["result"]
                self.assertFalse(put["isError"], put)
                over = h.rpc(5, "tools/call", {"name": "put", "arguments": {"key": "status/lead", "fact": "mine now"}})["result"]
                self.assertTrue(over["isError"], over)  # a builder has no steer right: a local seat would have it
                brief = json.loads(h.rpc(6, "tools/call", {"name": "brief", "arguments": {"json": True}})["result"]["content"][0]["text"])
                self.assertEqual(brief["seat"], "worker-one")
                self.assertTrue(os.path.exists(_mcp_ticket_path("demo", "sess-1")))  # the hook of this session names the MCP seat
            finally:
                h.close()
            writers = {ev["body"].get("key"): ev["agent"] for ev in read_log(fleet.path)[0] if ev["kind"] == "claim"}
            self.assertEqual((writers["status/worker-one"], writers["status/lead"]), ("worker-one", "lead"))
            self.assertEqual(sorted(a["name"] for a in fleet.agents()), ["lead", "worker-one"])  # no second, local seat
            self.assertEqual([n for n in os.listdir(self.tmp) if n.startswith("tz-cli-")], [])  # the relay's seat file goes with it

    def test_a_joined_relay_refuses_once_its_seat_file_is_gone_or_its_ticket_expired(self) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith("TZ_") and k not in SESSION_VARS} | {"TMPDIR": self.tmp}
        src = os.path.dirname(os.path.dirname(os.path.abspath(tz.__file__)))
        with Fleet("demo", home=self.tmp) as fleet, serve(fleet, home=self.tmp), mock.patch.dict(os.environ, env, clear=True):
            fdir = os.path.join(self.tmp, "demo")
            fleet.join("lead").call("publish", {"claim": {"kind": "evidence", "priority": "low", "body": "lead's"}, "key": "status/lead"})
            short, other, shell = (make_invite(fdir, "demo", a, role="builder", ttl=t)["code"] for a, t in (("w1", 2), ("w2", 600), ("w3", 2)))
            cli = lambda *a: subprocess.run([sys.executable, "-m", "tz", *a, "-f", "demo", "--home", self.tmp], cwd=self.tmp, env=env | {"PYTHONPATH": src, "TZ_SEAT_FILE": os.path.join(self.tmp, "w3.seat")}, capture_output=True, text=True, encoding="utf-8", timeout=30)
            self.assertEqual(cli("join", shell).returncode, 0)
            h1, h2 = RelayHarness(run_join_relay, "demo", home=self.tmp), RelayHarness(run_join_relay, "demo", home=self.tmp)
            put = lambda h, i: h.rpc(i, "tools/call", {"name": "put", "arguments": {"key": "status/lead", "fact": "taken"}})["result"]
            try:
                seats = [h.tool(1, "join", {"code": c})[0]["ok"]["seat"] for h, c in ((h1, short), (h2, other))]
                files = [_tmp_file("cli", "demo", f"relay-{os.getpid()}-{s}") for s in seats]
                sweep_seat_files()
                self.assertTrue(all(map(os.path.exists, files)))  # a live relay's file names its pid, so the sweep leaves it
                os.unlink(files[1])  # as a sweep did when the file named no pid
                gone = put(h2, 2)
                self.assertTrue(gone["isError"])
                self.assertIn("w2 can no longer act through this MCP server: its seat file", gone["content"][0]["text"])
                self.assertIn("tz invite w2 --role builder", gone["content"][0]["text"])
                time.sleep(2.2)
                expired = put(h1, 3)
                self.assertTrue(expired["isError"])
                self.assertIn("its ticket expired. Nothing was done", expired["content"][0]["text"])
                said = cli("put", "status/w3", "x")
                self.assertEqual(said.returncode, 2)
                self.assertIn("ticket expired. Try: tz join <new code>. A captain makes one: tz invite w3 --role builder", said.stderr)
            finally:
                h1.close()
                h2.close()
            writers = {ev["body"].get("key"): ev["agent"] for ev in read_log(fleet.path)[0] if ev["kind"] == "claim"}
            self.assertEqual(writers["status/lead"], "lead")
            self.assertEqual(sorted(a["name"] for a in fleet.agents()), ["lead", "w1", "w2", "w3"])  # no local seat stood in

    def test_a_joined_relay_never_mints_a_local_seat_when_its_file_goes_mid_call(self) -> None:
        import tz.mcp.stdio as stdio

        env = {k: v for k, v in os.environ.items() if not k.startswith("TZ_") and k not in SESSION_VARS} | {"TMPDIR": self.tmp}
        checked = stdio.joined_seat_lost

        def then_swept(seat_file, *rest):  # the sweep takes the file right after the relay's own check, as it did in a race
            why = checked(seat_file, *rest)
            if seat_file and os.path.exists(seat_file):
                os.unlink(seat_file)
            return why

        with Fleet("demo", home=self.tmp) as fleet, serve(fleet, home=self.tmp), mock.patch.dict(os.environ, env, clear=True):
            h = RelayHarness(run_join_relay, "demo", home=self.tmp)
            try:
                seat = h.tool(1, "join", {"code": make_invite(os.path.join(self.tmp, "demo"), "demo", "w1", role="builder")["code"]})[0]["ok"]["seat"]
                path = _tmp_file("cli", "demo", f"relay-{os.getpid()}-{seat}")
                with mock.patch.object(stdio, "joined_seat_lost", then_swept):
                    res = h.rpc(2, "tools/call", {"name": "put", "arguments": {"key": "status/w1", "fact": "x"}})["result"]
            finally:
                h.close()
            self.assertTrue(res["isError"])
            self.assertIn("w1 can no longer act through this MCP server", res["content"][0]["text"])
            self.assertIn("tz invite w1 --role builder", res["content"][0]["text"])
            self.assertFalse(os.path.exists(path))  # no local ticket written in its place
            self.assertEqual(sorted(a["name"] for a in fleet.agents()), ["w1"])

    def test_old_join_without_harness_still_folds(self) -> None:
        st = State.from_events("demo", [{"kind": "seat.join", "seq": 1, "t": "2026-12-01T00:00:00Z", "agent": "old", "body": {"seat": "s1", "agent": "old", "role": None, "token_hash": "x"}}])
        self.assertEqual(st.bad, 0)
        self.assertIsNone(st.seats.seats["s1"]["harness"])

    def test_detect_order(self) -> None:
        self.assertEqual(detect_harness("claude-code", {"CODEX_THREAD_ID": "t"}), "claude")
        self.assertEqual(detect_harness("claude-code", {"TZ_HARNESS": "Cursor"}), "cursor")
        self.assertEqual(detect_harness(None, {"TZ_HARNESS": "../bad name"}), "unknown")
        self.assertEqual(detect_harness(None, {"TZ_HARNESS": "Claude-Code"}), "claude")  # one name per harness
        self.assertEqual(detect_harness("codex-mcp-client", {"TZ_HARNESS": "Not A Token"}), "codex")  # a bad override does not hide a good detection
        self.assertEqual(detect_harness("some-client", {}), "unknown")
        self.assertEqual(detect_harness(None, {"CURSOR_AGENT": "1"}), "cursor")
        self.assertEqual(detect_harness("cursor-vscode", {}), "cursor")
        self.assertEqual(detect_harness(None, {"CLAUDECODE": "1", "CURSOR_AGENT": "1"}), "claude")  # Claude Code run inside a Cursor shell

    def test_codex_mcp_calls_act_as_the_seat_of_their_thread(self) -> None:
        from tz.daemon.autostart import session_seat

        clean = {k: v for k, v in _clean_env(TMPDIR=self.tmp).items() if k not in (*SESSION_VARS, "TZ_AGENT", "TZ_SEAT_FILE")}
        with Fleet("demo", home=self.tmp) as fleet, serve(fleet, home=self.tmp), mock.patch.dict(os.environ, clean, clear=True):
            want = [session_seat("demo", thread, self.tmp) for thread in ("thread-1", "thread-2")]
            h = RelayHarness(run_join_relay, "demo", home=self.tmp)
            try:
                h.rpc(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "codex-mcp-client", "version": "0.179.0"}})
                for i, thread in enumerate(("thread-1", "thread-2")):
                    h.rpc(2 + i, "tools/call", {"name": "put", "arguments": {"key": f"note/{i}", "fact": "x"}, "_meta": {"threadId": thread}})
            finally:
                h.close()
            wrote = [ev["agent"] for ev in read_log(fleet.path)[0] if ev["kind"] == "claim.put" or (ev.get("body") or {}).get("key", "").startswith("note/")]
            self.assertEqual(wrote, want)  # the seats the hooks of these two threads claim as

    def test_a_codex_with_no_hooks_hears_news_from_its_mcp_tools_once(self) -> None:
        clean = {k: v for k, v in _clean_env(TMPDIR=self.tmp).items() if k not in (*SESSION_VARS, "TZ_AGENT", "TZ_SEAT_FILE")}

        def ann(*args: str) -> None:
            env = {**os.environ, "TZ_AGENT": "ann", "TZ_SESSION": "s-ann", "PYTHONPATH": os.path.dirname(os.path.dirname(tz.__file__))}
            ran = subprocess.run([sys.executable, "-m", "tz", *args, "-f", "demo", "--home", self.tmp], env=env, capture_output=True, text=True)  # the same folder as the relay: b.py is one file to both
            self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)

        with Fleet("demo", home=self.tmp) as fleet, serve(fleet, home=self.tmp), mock.patch.dict(os.environ, clean, clear=True):
            h = RelayHarness(run_join_relay, "demo", home=self.tmp)
            ids = iter(range(2, 99))

            def call(name: str, **args: object) -> str:
                return h.rpc(next(ids), "tools/call", {"name": name, "arguments": args, "_meta": {"threadId": "thread-1"}})["result"]["content"][0]["text"]

            try:
                h.rpc(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "codex-mcp-client", "version": "0.179.0"}})
                call("brief")
                self.assertNotIn("tz news", call("claim", target="b.py", intent="print totals"))
                ann("claim", "load.py", "tidy")
                ann("done", "load now returns cents, b.py still prints dollars")
                self.assertNotIn("tz news", call("get", target="note/x"))  # a read says only what was asked for
                self.assertEqual(list(json.loads(call("put", key="note/b"))), ["refused"])  # a malformed call answers in JSON, and stays JSON
                self.assertIn("tz news: ann is done and names b.py, which you hold", call("put", key="note/b", fact="half way"))
                self.assertNotIn("tz news", call("put", key="note/b", fact="nearly"))
                ann("claim", "load.py", "name it")
                ann("done", "load is now load_cents, b.py still calls load")
                self.assertIn("b.py still calls load", call("done", summary="b.py prints totals"))
                self.assertNotIn("tz news", call("put", key="note/b", fact="over"))
            finally:
                h.close()

    def test_two_cursor_chats_in_one_terminal_are_two_sessions(self) -> None:
        from tz.daemon.paths import session_id

        one, two = ({"CURSOR_CONVERSATION_ID": c, "TERM_SESSION_ID": "same-window"} for c in ("tab-1", "tab-2"))
        self.assertNotEqual(session_id(one), session_id(two))
        self.assertEqual(session_id({"TERM_SESSION_ID": "t", "CODEX_THREAD_ID": "c"}), "c")  # the id a Codex hook is given, so its shell is the same seat


if __name__ == "__main__":
    unittest.main()

"""Every record names the harness session it was written from, so whoever reads it can find the conversation behind it.
The id only, never a path."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from typing import Any
from unittest import mock

from tz.daemon.auth import make_invite
from tz.daemon.lifecycle import stand_stop
from tz.daemon.paths import clean_trace, fleet_log_path, own_session, tell_session, trace_id
from tz.proof.verify import export_otlp

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))
ONE, TWO = "0a1b2c3d4e5f60718293a4b5c6d7e8f9", "aaaa2222-0000-4000-8000-000000000002"  # the first is 32 hex characters, as an OpenTelemetry trace id is
LONG = "word " * 60


class SessionPointerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="tzp", dir=tempfile.gettempdir()))
        self.home, self.user = os.path.join(self.tmp, "home"), os.path.join(self.tmp, "user")
        os.makedirs(self.user)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(lambda: stand_stop("sp", home=self.home, wait=10))

    def env(self, agent: str | None, **more: str) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TZ_", "CLAUDE", "CODEX", "CURSOR", "TERM_SESSION")) and k != "TMPDIR"}
        return env | {"PYTHONPATH": SRC, "TZ_HOME": self.home, "TZ_FLEET": "sp", "TZ_TELEMETRY": "0", "TMPDIR": self.tmp, "HOME": self.user, **({"TZ_AGENT": agent} if agent else {}), **more}

    def tz(self, agent: str | None, *args: str, stdin: str | None = None, **more: str) -> subprocess.CompletedProcess[str]:
        got = subprocess.run([sys.executable, "-W", "error", "-m", "tz", *args], cwd=self.tmp, env=self.env(agent, **more), input=stdin, capture_output=True, text=True, timeout=60)
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        return got

    def events(self) -> list[dict[str, Any]]:
        with open(fleet_log_path("sp", self.home), encoding="utf-8") as f:
            return [json.loads(line) for line in f]

    def by_key(self) -> dict[str, str | None]:
        return {ev["body"]["key"]: ev["trace"] for ev in self.events() if ev["kind"] == "claim" and ev["body"].get("key")}

    def test_every_record_of_a_call_names_its_own_session_and_a_later_call_does_not_keep_it(self) -> None:
        for sid in (ONE, TWO, ONE):  # one seat, two sessions, and the connection is taken up again each time
            before = len(self.events()) if os.path.exists(fleet_log_path("sp", self.home)) else 0
            self.tz("ana", "put", f"note/{sid[:4]}", "x", TZ_SESSION=sid)
            new = [ev for ev in self.events()[before:] if ev["agent"] == "ana" and ev["kind"] != "seat.gone"]  # the daemon ends an old connection, not the session
            self.assertEqual({ev["trace"] for ev in new}, {sid}, new)
        self.tz("ana", "put", "note/shell", "x")
        self.tz("ana", "put", "note/tab", "x", TERM_SESSION_ID="w0t1p2:AAAA")
        self.tz("ana", "put", "note/path", "x", TZ_SESSION="/home/ada/work")
        self.assertEqual(self.by_key(), {"note/0a1b": ONE, "note/aaaa": TWO, "note/shell": None, "note/tab": None, "note/path": None})
        self.assertEqual([list(ev) for ev in self.events()], [["v", "seq", "t", "fleet", "kind", "task", "agent", "trace", "body"]] * len(self.events()))

    def test_a_claim_a_message_and_a_hook_name_it_too(self) -> None:
        subprocess.run(["git", "init", "-q", self.tmp], check=True)
        self.tz("ana", "claim", "a.py", "edit it", TZ_SESSION=ONE)
        self.tz("ben", "send", "ana", "hello", TZ_SESSION=TWO)
        # the harness tells a hook its session on stdin
        self.tz(None, "hook", "--claim", stdin=json.dumps({"hook_event_name": "PreToolUse", "session_id": TWO, "tool_name": "Edit", "cwd": self.tmp, "tool_input": {"file_path": os.path.join(self.tmp, "b.py")}}))
        took = {ev["body"]["scope"]: ev["trace"] for ev in self.events() if ev["kind"] == "resource.tx" and ev["body"]["op"] == "acquire"}
        self.assertEqual(took, {"a.py": ONE, "b.py": TWO})
        self.assertEqual([ev["trace"] for ev in self.events() if ev["kind"] == "msg"], [TWO])
        got = json.loads(self.tz("ana", "recv", TZ_SESSION=ONE).stdout)["ok"]
        self.assertEqual((got["body"], got["session"]), ("hello", TWO))

    def test_a_joined_mcp_relay_names_it(self) -> None:
        self.tz("ana", "put", "note/a", "x", TZ_SESSION=ONE)
        code = make_invite(os.path.dirname(fleet_log_path("sp", self.home)), "sp", "eve")["code"]
        asks = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "join", "arguments": {"code": code}}},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "publish", "arguments": {"key": "note/mcp", "claim": {"kind": "evidence", "priority": "low", "body": "x"}}}}]
        proc = subprocess.Popen([sys.executable, "-W", "error", "-m", "tz", "relay", "-f", "sp", "--home", self.home, "--profile", "full"], cwd=self.tmp, env=self.env(None, TZ_SESSION=TWO), stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            assert proc.stdin and proc.stdout
            for ask in asks:
                proc.stdin.write(json.dumps(ask) + "\n")
                proc.stdin.flush()
                while json.loads(proc.stdout.readline()).get("id") != ask["id"]:
                    pass
        finally:
            proc.communicate(timeout=20)
        self.assertEqual(self.by_key()["note/mcp"], TWO)
        self.assertEqual({ev["trace"] for ev in self.events() if ev["kind"] == "seat.join" and ev["agent"] == "eve"}, {TWO})

    def test_a_worker_and_the_watch_relay_never_name_the_session_that_started_the_program(self) -> None:
        """The daemon and the watch relay run on with the environment of the session that started them."""
        self.tz("ana", "put", "note/a", "x", TZ_SESSION=ONE)  # starts the daemon
        calls = [("initialize", {}), ("tools/call", {"name": "tz_claim", "arguments": {"scope": "module"}}), ("tools/call", {"name": "tz_done", "arguments": {"scope": "module"}})]
        got = self.tz("ben", "relay", "--profile", "worker", stdin="".join(json.dumps({"jsonrpc": "2.0", "id": i, "method": m, "params": p}) + "\n" for i, (m, p) in enumerate(calls)), TZ_SESSION=TWO)
        self.assertIn("released", got.stdout)
        self.assertEqual([(ev["agent"], ev["body"]["op"], ev["trace"]) for ev in self.events() if ev["kind"] == "resource.tx"], [("ben", "acquire", None), ("ben", "release", None)])
        self.tz("ana", "watch", "soon", "--at", "2026-01-01T00:00:00Z", "--until", "2099-01-01T00:00:00Z", TZ_SESSION=ONE)
        self.tz("ana", "watch", "--run", "--once", "--gh", "false", TZ_SESSION=ONE)  # no network
        relayed = [ev for ev in self.events() if ev["agent"] == "watch"]
        self.assertIn("msg", {ev["kind"] for ev in relayed})
        self.assertEqual({ev["trace"] for ev in relayed}, {None})

    def test_readers_see_the_session_and_the_file_only_where_it_is(self) -> None:
        self.tz("ana", "put", "note/a", "first text", TZ_SESSION=ONE)
        self.tz("ana", "put", "note/b", "second text", TZ_SESSION=TWO)
        self.tz("ana", "put", "note/c", "third text")
        folder = os.path.join(self.user, ".codex", "sessions", "2026", "12", "22")
        os.makedirs(folder)
        here = os.path.join(folder, f"rollout-2026-12-22T01-00-00-{TWO}.jsonl")
        with open(here, "w", encoding="utf-8") as f:
            f.write("{}\n")
        self.assertEqual({r["key"]: r.get("session") for r in json.loads(self.tz("cy", "find", "text").stdout)}, {"note/a": ONE, "note/b": TWO, "note/c": None})
        a, b, c = (json.loads(self.tz("cy", "get", k, "--jsonl").stdout) for k in ("note/a", "note/b", "note/c"))
        self.assertEqual([(r.get("session"), r.get("session_file")) for r in (a, b, c)], [(ONE, None), (TWO, here), (None, None)])
        self.assertNotIn("session", c)
        self.assertEqual(json.loads(self.tz("cy", "read", b["address"]).stdout)["session_file"], here)
        self.assertIn(f"session: {TWO} {here}\n", self.tz("cy", "get", "note/b", "--full").stderr)
        self.assertEqual(self.tz("cy", "get", "note/b").stdout, "note/b\tsecond text\n")
        self.assertNotIn("session:", self.tz("cy", "get", "note/b").stderr)
        got = self.tz("cy", "query", "select key, session from log where key like 'note/%' order by seq")
        self.assertEqual(got.stdout, f"key\tsession\nnote/a\t{ONE}\nnote/b\t{TWO}\nnote/c\t\n")
        with open(fleet_log_path("sp", self.home), encoding="utf-8") as f:
            self.assertNotIn(here, f.read())
        self.assertNotIn(ONE, json.dumps(export_otlp(os.path.dirname(fleet_log_path("sp", self.home)))))  # an export leaves this machine

    def test_find_ends_with_one_read_for_every_text_it_cut(self) -> None:
        for i in range(3):
            self.tz("ana", "put", f"note/{i}", f"{i} {LONG if i else 'word'}")
        got = self.tz("cy", "find", "word")
        rows = {r["key"]: r["address"] for r in json.loads(got.stdout)}
        line = next(x for x in got.stderr.splitlines() if x.startswith("next: "))
        words = line.partition("in one call: ")[2].split()
        self.assertEqual((words[:2], set(words[2:])), (["tz", "read"], {rows["note/1"], rows["note/2"]}))
        whole = json.loads(self.tz("cy", *words[1:]).stdout)
        self.assertEqual({r["body"] for r in whole}, {f"{i} {LONG}".strip() for i in (1, 2)})
        self.assertNotIn("next: ", self.tz("cy", "find", "word", "--jsonl").stderr)
        self.assertNotIn("next: ", self.tz("cy", "find", "word", "--key", "note/0").stderr)

    def test_what_may_be_a_session_id(self) -> None:
        self.assertEqual([clean_trace(v) for v in ("a.b:c-1", "x" * 200, "/a/b", "a b", "a\n", "", None, 7)], ["a.b:c-1", "x" * 120, None, None, None, None, None, None])
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": ONE, "TERM_SESSION_ID": "tab"}, clear=True):
            with own_session():
                tell_session(TWO)
                self.assertEqual(trace_id(), TWO)
            self.assertEqual(trace_id(), ONE)
        self.assertIsNone(trace_id({"TZ_AGENT": "pi-41", "TZ_SESSION": "pi-41"}))  # what the Pi extension sets


if __name__ == "__main__":
    unittest.main()

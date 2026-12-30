"""What the things that parse tz output depend on: the Pi extension, Claude hooks, the MCP relay, and lab/harbor_prime_adapter.py."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from .harness import BIN, FLEET, Scratch, Seats, env_for, interpreter

HERE = os.path.dirname(os.path.abspath(__file__))
PI = os.path.join(os.path.dirname(os.path.dirname(HERE)), "packages", "pi-extension", "index.js")
MCP_FIXTURE = os.path.join(HERE, "mcp.json")  # tool names and input schemas per relay profile. Rewrite: TZ_REGEN_CONTRACT=1


def _hook_input(path: str, tool: str = "Edit", cwd: str = ".") -> str:
    return json.dumps({"tool_name": tool, "tool_input": {"file_path": path}, "cwd": cwd})


class PiClaims(Seats):
    """The Pi extension decides from exit code plus text. A reworded line there would let a refused edit through."""

    def _pi(self, fn: str, *args):
        """Call one exported function of the Pi extension on real tz output."""
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        script = f"import {{ {fn} }} from {json.dumps('file://' + PI)};\nconsole.log(JSON.stringify({fn}(...JSON.parse(process.argv[1]))));"
        out = subprocess.run([node, "--input-type=module", "-e", script, json.dumps(args)], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def _read_claim(self, r) -> dict:
        return self._pi("readClaim", {"code": r.rc, "stdout": r.out, "stderr": r.err})

    def test_held_shared_and_refused_are_told_apart_by_exit_and_stderr(self) -> None:
        a, b, c, p, q = self.seat(), self.seat(), self.seat(), self.path(), self.path()
        held = self._read_claim(self.tz(a, "claim", p, "pi: edit"))
        self.assertEqual((held["state"], held["ttl"]), ("held", 120))
        shared = self._read_claim(self.tz(b, "claim", p, "pi: edit"))
        self.assertEqual((shared["state"], shared["ttl"]), ("shared", 120))
        self.assertIn("overlap:", shared["text"])
        self.ok(a, "claim", "--mode", "exclusive", q, "ex")
        refused = self._read_claim(self.tz(c, "claim", q, "pi: edit"))
        self.assertEqual((refused["state"], refused["ttl"]), ("refused", 0))
        self.assertIn("tz claim: exclusive conflict:", refused["text"])

    def test_solo_claim_on_a_held_file_is_refused_and_pi_reads_it_so(self) -> None:
        # Pi claims with --solo by default (TZ_CLAIM_SOLO=0 turns it off), and drops it if stderr says "unrecognized arguments: --solo".
        a, b, p = self.seat(), self.seat(), self.path()
        self.ok(a, "claim", p, "rename the field")
        r = self.tz(b, "claim", "-f", FLEET, "--home", self.home, "--solo", "--", p, "pi: fix")
        self.assertEqual((r.rc, r.out), (3, ""))
        self.assertRegex(r.err, rf"^tz claim: {p} held by {a} \(rename the field\)")
        self.assertEqual(self._read_claim(r)["state"], "refused")
        self.assertNotIn(f"claim/{b}/", self.tz(b, "get", "--about", p).out)  # a refused solo claim takes nothing
        self.assertEqual(self.tz(b, "claim", "--solo", "--", self.path(), "pi: free").rc, 0)

    def test_the_read_interest_claim_uses_the_double_dash_and_read_scope(self) -> None:
        a, b, p = self.seat(), self.seat(), self.path()
        argv = ["-f", FLEET, "--home", self.home, "claim"]  # `-f` and `--home` after the verb, as Pi's `where` puts them
        r = self.tz(a, "claim", "-f", FLEET, "--home", self.home, "--mode", "advisory", "--ttl", "60", "--", f"read:{p}", "pi read: looking")
        self.assertEqual(r.rc, 0, self.show(r, *argv))
        self.assertRegex(r.out, rf"^ok claim read:{p} agent={a} lease=[0-9a-f]{{16}} ttl=60s\n$")
        again = self.tz(b, "claim", "--mode", "advisory", "--", f"read:{p}", "pi read: too")
        self.assertEqual(again.rc, 3)
        self.assertIn(f"{a} is editing read:{p} (pi read: looking)", again.out)  # tz calls every holder "editing"; Pi rewrites it to "reading"
        done = self.tz(a, "done", "-f", FLEET, "--home", self.home, f"read:{p}", "read interest over")
        self.assertEqual(done.rc, 0, self.show(done, "done"))

    def test_read_interest_text_turns_the_overlap_line_into_a_reading_note(self) -> None:
        a, b, p = self.seat(), self.seat(), self.path()
        alone = self.ok(a, "claim", "--mode", "advisory", "--ttl", "60", "--", f"read:{p}", "pi read: looking")
        self.assertEqual(self._pi("readInterestText", alone.out, p), "")  # nobody else on the file: Pi says nothing
        r = self.tz(b, "claim", "--mode", "advisory", "--ttl", "60", "--", f"read:{p}", "pi read: too")
        self.assertEqual(r.rc, 3)
        self.assertRegex(self._pi("readInterestText", r.out, p), rf"^tz: {a} is reading {p} \(looking\), \d+s ago\.$")
        self.assertRegex(self._pi("readInterestText", r.out, p, True), rf"^tz: {a} is reading {p} \(looking\), \d+s ago\. More: tz get {p}$")

    def test_renew_exit_0_means_renewed_and_1_means_no_live_lease(self) -> None:
        a, p = self.seat(), self.path()
        self.assertEqual(self.tz(a, "renew", "-f", FLEET, "--home", self.home).rc, 1)
        self.ok(a, "claim", p, "x")
        self.assertEqual(self.tz(a, "renew", "-f", FLEET, "--home", self.home).rc, 0)

    def test_brief_exits_0_only_when_there_is_something_to_inject(self) -> None:
        a, b = self.seat(), self.seat()
        self.tz(b, "brief")
        self.assertEqual(self.tz(b, "brief").rc, 1)  # Pi drops the output on any non-zero exit
        self.ok(a, "send", b, "hello")
        loud = self.tz(b, "brief", "-f", FLEET, "--home", self.home)
        self.assertEqual(loud.rc, 0)
        self.assertTrue(loud.out)

    def test_peek_takes_the_fleet_positionally_and_prints_only_on_urgent_news(self) -> None:
        a, b = self.seat(), self.seat()
        self.tz(b, "me")
        quiet = self.tz(b, "peek", FLEET, "--home", self.home, "--agent", b)
        self.assertEqual((quiet.rc, quiet.out, quiet.err), (0, "", ""))
        self.ok(a, "put", "n/pi", "v", "--notify", b)  # a notice about a record is plain mail: no alert in the middle of b's work
        still = self.tz(b, "peek", FLEET, "--home", self.home, "--agent", b)
        self.assertEqual((still.rc, still.out, still.err), (0, "", ""))
        self.ok(a, "put", "handback/pi", "v", "--notify", b)  # a handback names who acts next, so it is urgent, and the alert counts the waiting notice too
        loud = self.tz(b, "peek", FLEET, "--home", self.home, "--agent", b)
        self.assertEqual(loud.rc, 0)
        self.assertRegex(loud.out, r"^tz alert: 2 unread msgs, read in full: tz recv --all; .*\n$")
        self.assertEqual(loud.err, "")


class Hooks(Seats):
    def _hook(self, seat: str, path: str, *flags: str, tool: str = "Edit", stdin: str | None = None):
        return self.tz(seat, "hook", *flags, stdin=_hook_input(path, tool, self.repo) if stdin is None else stdin)

    def test_an_exclusive_hold_is_a_deny_json_on_stdout_with_exit_0(self) -> None:
        a, b, p = self.seat(), self.seat(), self.path()
        self.ok(a, "claim", "--mode", "exclusive", p, "ex")
        r = self._hook(b, p)
        self.assertEqual(r.rc, 0)
        self.assertEqual(r.err, "")
        self.assertEqual(r.json(), {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": f"exclusive: {a} holds {p}. Run tz wait {p}."}})

    def test_exit_2_flag_moves_the_same_reason_to_stderr_and_exits_2(self) -> None:
        a, b, p = self.seat(), self.seat(), self.path()
        self.ok(a, "claim", "--mode", "exclusive", p, "ex")
        r = self._hook(b, p, "--exit-2")
        self.assertEqual((r.rc, r.out), (2, ""))
        self.assertEqual(r.err, f"exclusive: {a} holds {p}. Run tz wait {p}.\n")

    def test_a_shared_hold_is_context_not_a_deny(self) -> None:
        a, b, p = self.seat(), self.seat(), self.path()
        self.ok(a, "claim", p, "adv")
        r = self._hook(b, p)
        self.assertEqual(r.rc, 0)
        self.assertEqual(r.json(), {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": f"tz radar [{p}]: lease: {a} holds {p}"}})

    def test_a_clear_call_a_read_and_garbage_stdin_print_nothing_and_exit_0(self) -> None:
        b, p = self.seat(), self.path()
        for r in (self._hook(b, p), self._hook(b, p, tool="Read"), self._hook(b, p, stdin="not json")):
            self.assertEqual((r.rc, r.out, r.err), (0, "", ""))

    def test_block_on_a_clear_path_says_nothing_and_takes_the_claim_for_the_seat(self) -> None:
        b, p = self.seat(), self.path()
        r = self._hook(b, p, "--block")
        self.assertEqual((r.rc, r.out, r.err), (0, "", ""))
        # Not a claim record: an exclusive grant only, which `tz get --about` describes in words.
        self.assertRegex(self.tz(b, "get", "--about", p).out, rf"^{b} holds {p} \(exclusive grant, no claim record, until \d\d:\d\d\): tool write\n$")

    def test_block_on_a_held_path_is_a_deny_and_exit_2_moves_it_to_stderr(self) -> None:
        a, b, p = self.seat(), self.seat(), self.path()
        self.ok(a, "claim", p, "adv")  # a plain claim: --block asks for the file alone, so any holder refuses it
        reason = f"tz hook --block: exclusive conflict on {p} held by {a}. Run tz wait --scope {p}, then retry."
        r = self._hook(b, p, "--block")
        self.assertEqual((r.rc, r.err), (0, ""))
        self.assertEqual(r.json(), {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}})
        r = self._hook(b, p, "--block", "--exit-2")
        self.assertEqual((r.rc, r.out, r.err), (2, "", reason + "\n"))

    def test_peek_claude_hook_wraps_the_alert_as_additional_context(self) -> None:
        a, b = self.seat(), self.seat()
        self.tz(b, "me")
        self.assertEqual(self.tz(b, "peek", "--claude-hook").out, "")
        self.ok(a, "put", "handback/hook", "v", "--notify", b)
        r = self.tz(b, "peek", "--claude-hook")
        self.assertEqual(r.rc, 0)
        doc = r.json()["hookSpecificOutput"]
        self.assertEqual(doc["hookEventName"], "PreToolUse")
        self.assertTrue(doc["additionalContext"].startswith("tz alert: 1 unread msg"))


class InitHooks(Seats):
    """The Claude Code hooks `tz init` writes: SessionStart, PreToolUse on Edit|Write|Bash with --claim, Stop, SessionEnd, and a git pre-commit check."""

    def _event(self, seat: str, payload: dict, *flags: str):
        return self.tz(seat, "hook", "--fleet", FLEET, *flags, stdin=json.dumps({"session_id": f"s-{seat}", "cwd": self.repo, **payload}))

    def _edit(self, seat: str, path: str, tool: str = "Edit"):
        return self._event(seat, {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": {"file_path": os.path.join(self.repo, path)}}, "--claim")

    def test_claim_hook_is_silent_when_clear_and_exit_2_naming_the_holder_when_held(self) -> None:
        a, b, p = self.seat(), self.seat(), self.path()
        self.assertEqual(self._edit(a, p).__dict__, {"rc": 0, "out": "", "err": ""})
        self.assertRegex(self.tz(a, "get", "--about", p).out, rf"^{a} holds {p} \(advisory grant, no claim record, until \d\d:\d\d\): edit\n$")
        refused = self._edit(b, p)
        self.assertEqual((refused.rc, refused.out), (2, ""))  # Claude Code shows stderr to the model on exit 2
        self.assertEqual(refused.err, f'tz: {p} is held by {a}. Nothing was written. Ask them: tz ask {a} "may I edit {p}?" Or wait: tz wait --scope {p}\n')
        self.assertEqual(self._edit(a, p).__dict__, {"rc": 0, "out": "", "err": ""})  # the holder edits on
        self.assertEqual(self._edit(b, p, tool="Read").__dict__, {"rc": 0, "out": "", "err": ""})  # a read is never gated
        self.assertEqual(self._edit(b, p, tool="Write").rc, 2)
        self.ok(a, "done", p)
        self.assertEqual(self._edit(b, p).__dict__, {"rc": 0, "out": "", "err": ""})

    def test_session_start_prints_the_brief(self) -> None:
        a, b = self.seat(), self.seat()
        self.ok(a, "put", f"contract/{self.seat('n')}", "the plan text")
        r = self._event(b, {"hook_event_name": "SessionStart", "source": "startup"})
        self.assertEqual((r.rc, r.err), (0, ""))
        self.assertRegex(r.out, rf"^tz brief for seat {b}")
        self.assertIn("the plan text", r.out)

    def test_stop_blocks_once_while_a_question_waits(self) -> None:
        a, b = self.seat(), self.seat()
        self.tz(b, "me")
        stop = {"hook_event_name": "Stop", "stop_hook_active": False}
        self.assertEqual(self._event(b, stop).__dict__, {"rc": 0, "out": "", "err": ""})
        self.ok(a, "ask", b, "which port?")
        r = self._event(b, stop)
        self.assertEqual((r.rc, r.err), (0, ""))
        reason = r.json()["reason"]
        self.assertEqual(sorted(r.json()), ["decision", "reason"])
        self.assertEqual(r.json()["decision"], "block")
        self.assertRegex(reason, rf'^tz: seat {b} has 1 unread question from {a}, and they are waiting on the answer\. Read with tz recv, answer each with tz send {a} "<answer>" --re m\d+, then stop\.$')
        # The command it names must work as printed (finding/contract-stop-reply: it once named tz reply, which is not a verb).
        msg = re.search(r"--re (m\d+)", reason).group(1)
        self.assertEqual(self.ok(b, "recv").json()["ok"]["id"], msg)
        self.assertEqual(self.tz(b, "send", a, "port 8080", "--re", msg).rc, 0)
        self.assertEqual(self._event(b, stop).__dict__, {"rc": 0, "out": "", "err": ""})  # read and answered: Stop lets go
        self.assertEqual(self._event(b, {**stop, "stop_hook_active": True}).__dict__, {"rc": 0, "out": "", "err": ""})  # never a loop

    def test_wake_hook_exits_2_with_the_mail_when_it_comes(self) -> None:
        a, b = self.seat(), self.fresh()
        self.assertEqual(self._event(b, {"hook_event_name": "PreToolUse", "tool_name": "Edit", "tool_input": {"file_path": "x.py"}}, "--wake").__dict__,
                         {"rc": 0, "out": "", "err": ""})  # only Stop waits
        cmd = [BIN] if BIN else [sys.executable, "-m", "tz"]
        stop = json.dumps({"session_id": f"s-{b}", "cwd": self.repo, "hook_event_name": "Stop", "stop_hook_active": False})
        waiter = subprocess.Popen([*cmd, "hook", "--fleet", FLEET, "--wake"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True, encoding="utf-8", env=env_for(self.home, b) | {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": f"s-{b}"}, cwd=self.repo)
        self.addCleanup(lambda: waiter.poll() is None and (waiter.kill(), waiter.communicate()))
        with self.assertRaises(subprocess.TimeoutExpired):
            waiter.communicate(stop, timeout=1.5)  # no mail yet: still waiting
        self.ok(a, "send", b, "rebase on main please")
        out, err = waiter.communicate(timeout=30)
        self.assertEqual((waiter.returncode, out), (2, ""))  # exit 2 is what wakes the idle session
        self.assertEqual(err, f"ok wait mail: 1 for {b}\nfrom {a}: rebase on main please\nnext: act on it. tz waits again when this turn ends\n")
        self.assertIsNone(self.ok(b, "recv").json()["ok"])  # the wake was the read


EXPECTED_TOOLS = {
    "brief": {"properties": {"invited": {"type": "boolean"}, "json": {"type": "boolean"}, "keep": {"type": "boolean"}, "recv": {"type": "boolean"}}, "required": []},
    "claim": {"properties": {"depends_on": {"items": {"type": "string"}, "type": "array"}, "intent": {"type": "string"}, "mode": {"enum": ["advisory", "exclusive", "quota"], "type": "string"}, "target": {"type": "string"}, "ttl": {"type": "number"}}, "required": ["target"]},
    "put": {"properties": {"about": {"items": {"type": "string"}, "type": "array"}, "fact": {"type": "string"}, "key": {"type": "string"}, "notify": {"items": {"type": "string"}, "type": "array"}}, "required": ["key", "fact"]},
    "get": {"properties": {"about": {"type": "string"}, "full": {"type": "boolean"}, "target": {"type": "string"}}, "required": []},
    "done": {"properties": {"cites": {"items": {"type": "string"}, "type": "array"}, "etag": {"type": "string"}, "produces": {"items": {"type": "string"}, "type": "array"}, "summary": {"type": "string"}, "used": {"items": {"type": "string"}, "type": "array"}}, "required": []},
}


class Relay(Seats):
    """`tz relay --fleet NAME` is what Codex and Pi register as the `tz` MCP server."""

    def _open(self, seat: str, *flags: str) -> subprocess.Popen:
        cmd = [BIN] if BIN else [sys.executable, "-m", "tz"]
        p = subprocess.Popen([*cmd, "relay", "--fleet", FLEET, "--home", self.home, *flags], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, encoding="utf-8", env=env_for(self.home, seat), cwd=self.repo)
        self.addCleanup(lambda: (p.kill(), p.wait(), p.stdin.close(), p.stdout.close(), p.stderr.close()))
        return p

    def _rpc(self, p: subprocess.Popen, method: str, params: dict | None = None) -> dict:
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}) + "\n")
        p.stdin.flush()
        return json.loads(p.stdout.readline())

    def _init(self, p: subprocess.Popen) -> dict:
        return self._rpc(p, "initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})

    def test_initialize_names_the_server_tz_and_offers_tools(self) -> None:
        p = self._open(self.seat())
        r = self._init(p)["result"]
        self.assertEqual(r["serverInfo"]["name"], "tz")
        self.assertEqual(set(r["capabilities"]), {"tools", "extensions"})
        self.assertEqual(r["capabilities"]["tools"], {})
        ext = r["capabilities"]["extensions"]["ai.thinkzero/workspace"]
        self.assertEqual((ext["revision"], ext["enforcement"]), ("0", "workspace"))
        self.assertRegex(r["serverInfo"]["version"], r"^\d+\.\d+\.\d+")

    def test_tool_names_and_input_schemas_are_exactly_these_five(self) -> None:
        p = self._open(self.seat())
        self._init(p)
        tools = self._rpc(p, "tools/list")["result"]["tools"]
        self.assertEqual([t["name"] for t in tools], list(EXPECTED_TOOLS))
        for t in tools:
            with self.subTest(tool=t["name"]):
                s = t["inputSchema"]
                self.assertEqual((s["type"], s["additionalProperties"]), ("object", False))
                self.assertEqual({"properties": s["properties"], "required": s["required"]}, EXPECTED_TOOLS[t["name"]])
                self.assertTrue(t["description"])

    def test_full_and_worker_tool_lists_match_the_fixture(self) -> None:
        p = self._open(self.seat(), "--profile", "full")
        self._init(p)
        shape = lambda tools: [{"name": t["name"], "inputSchema": t["inputSchema"]} for t in tools]  # descriptions are prose, free to change
        now = {"full": shape(self._rpc(p, "tools/list")["result"]["tools"])}
        # A worker relay needs a hosted ticket, so its list is read from the build under test, not over stdio.
        dump = subprocess.run([*interpreter(), "-c", "import json; from tz.daemon.worker import TOOLS; print(json.dumps(TOOLS))"], capture_output=True, text=True,
                              timeout=30, env=env_for(self.home, "dump"))
        self.assertEqual(dump.returncode, 0, dump.stderr)
        now["worker"] = shape(json.loads(dump.stdout))
        if os.environ.get("TZ_REGEN_CONTRACT"):
            with open(MCP_FIXTURE, "w", encoding="utf-8") as fh:
                json.dump(now, fh, indent=1, sort_keys=True)
                fh.write("\n")
        with open(MCP_FIXTURE, encoding="utf-8") as fh:
            want = json.load(fh)
        for profile in ("full", "worker"):
            with self.subTest(profile=profile):
                self.assertEqual([t["name"] for t in now[profile]], [t["name"] for t in want[profile]], "MCP tools changed: file change/<branch> --notify, then TZ_REGEN_CONTRACT=1")
                self.assertEqual(now[profile], want[profile])
        self.assertEqual([t["name"] for t in now["full"]][:6], ["join", *EXPECTED_TOOLS])  # full starts with join, then the core five

    def _call(self, p, name: str, args: dict) -> dict:
        return self._rpc(p, "tools/call", {"name": name, "arguments": args})

    def test_tool_results_are_the_cli_stdout_in_one_text_block(self) -> None:
        a, k, path = self.seat(), f"k/{self.seat('n')}", self.path()
        p = self._open(a)
        self._init(p)
        claim = self._call(p, "claim", {"target": path, "intent": "x"})["result"]
        self.assertEqual(claim["isError"], False)
        self.assertEqual([c["type"] for c in claim["content"]], ["text"])
        self.assertRegex(claim["content"][0]["text"], rf"^ok claim {path} agent={a} lease=[0-9a-f]{{16}} ttl=120s$")
        put = self._call(p, "put", {"key": k, "fact": "v"})["result"]
        self.assertRegex(put["content"][0]["text"], rf"^ok put {k} tz://fx/claim/[0-9a-f]{{16}}$")
        self.assertEqual(self._call(p, "get", {"target": k})["result"]["content"][0]["text"], f"{k}\tv")
        done = self._call(p, "done", {"summary": "s"})["result"]
        self.assertRegex(done["content"][0]["text"], rf"^ok put done/{a} tz://\S+\nok done {a} (sha=[0-9a-f]{{40}} )?released=1 file$")

    def test_brief_json_over_mcp_is_the_same_document_and_not_an_error_when_clear(self) -> None:
        b = self.seat()
        p = self._open(b)
        self._init(p)
        self._call(p, "brief", {"json": True})
        r = self._call(p, "brief", {"json": True})["result"]
        self.assertEqual(r["isError"], False)  # the CLI exits 1 here; the relay does not
        self.assertEqual(sorted(json.loads(r["content"][0]["text"])), sorted(["fleet", "seat", "since", "seq", "offers", "unread", "news", "facts", "leases_status", "overlaps", "lapsed", "held"]))

    def test_brief_recv_over_mcp_reads_and_acknowledges_mail(self) -> None:
        a, b = self.seat(), self.seat()
        self.tz(b, "me")
        self.ok(a, "send", b, "over mcp")
        p = self._open(b)
        self._init(p)
        plain = self._call(p, "brief", {"json": True})["result"]
        self.assertEqual([m["from"] for m in json.loads(plain["content"][0]["text"])["unread"]], [a])  # brief alone leaves it unread
        r = self._call(p, "brief", {"recv": True})["result"]
        self.assertEqual(r["isError"], False)
        self.assertIn("over mcp", r["content"][0]["text"])
        self.assertEqual(self.ok(b, "recv").json(), {"ok": None})

    def test_brief_json_recv_returns_mail_and_acknowledges_it(self) -> None:
        a, b = self.seat(), self.seat()
        self.tz(b, "me")
        self.ok(a, "send", b, "first message")
        self.ok(a, "send", b, "second message")
        p = self._open(b)
        self._init(p)
        r = self._call(p, "brief", {"json": True, "recv": True, "keep": True})["result"]
        self.assertFalse(r["isError"])
        brief = json.loads(r["content"][0]["text"])
        self.assertEqual([m["body"] for m in brief["received"]], ["first message", "second message"])
        self.assertEqual({m["id"] for m in brief["received"]}, {m["id"] for m in brief["unread"]})
        again = self._call(p, "brief", {"json": True, "recv": True, "keep": True})["result"]
        self.assertFalse(again["isError"])
        self.assertEqual(json.loads(again["content"][0]["text"])["received"], [])

    def test_failures_are_is_error_true_with_the_cli_stderr_text(self) -> None:
        a = self.seat()
        p = self._open(a)
        self._init(p)
        r = self._call(p, "done", {})["result"]
        self.assertEqual(r["isError"], True)
        self.assertEqual(r["content"][0]["text"], f"tz done: {a} holds no claim or task. Try: tz claim <path>")
        bad = self._call(p, "claim", {})["result"]
        self.assertEqual(bad["isError"], True)
        self.assertEqual(json.loads(bad["content"][0]["text"]), {"refused": "invalid arguments for claim: target must be a non-empty string"})
        extra = self._call(p, "claim", {"path": "a.py"})["result"]
        self.assertEqual(json.loads(extra["content"][0]["text"]), {"refused": "invalid arguments for claim: unexpected argument(s): path"})

    def test_unknown_tool_and_method_are_json_rpc_errors(self) -> None:
        p = self._open(self.seat())
        self._init(p)
        self.assertEqual(self._call(p, "nope", {})["error"], {"code": -32602, "message": "unknown tool: nope"})
        self.assertEqual(self._rpc(p, "nosuch")["error"], {"code": -32601, "message": "method not found: nosuch"})

    def test_an_exclusive_conflict_over_mcp_is_an_error_naming_the_holder(self) -> None:
        a, b, path = self.seat(), self.seat(), self.path()
        self.ok(a, "claim", "--mode", "exclusive", path, "ex")
        p = self._open(b)
        self._init(p)
        r = self._call(p, "claim", {"target": path})["result"]
        self.assertEqual(r["isError"], True)
        self.assertIn(f"exclusive conflict: {path} held by {a}", r["content"][0]["text"])


class HarborAdapter(Seats):
    """lab/harbor_prime_adapter.py runs this exact sequence and reads the three results below."""

    def test_the_episode_sequence_and_what_it_parses(self) -> None:
        a, b = self.seat("seat_a"), self.seat("seat_b")
        api, client = self.path(), self.path()
        self.ok(a, "claim", api, "--ttl", "120")
        self.ok(a, "put", "contract/api", "api.VALUE is now 42", "--about", api)
        contested = self.tz(b, "claim", api, "--ttl", "120")
        self.assertEqual(contested.rc, 3)
        self.assertIn("overlap:", contested.out + contested.err)  # adapter: "overlap:" in stdout+stderr
        brief = self.ok(b, "brief", "--json")  # adapter uses check=True: this must exit 0 while there is news
        news = brief.json().get("news", [])
        self.assertTrue(any(n.get("key") == "contract/api" for n in news), news)  # adapter reads news[].key
        self.ok(a, "done", f"{api} updated")
        after = self.tz(b, "claim", client, "--ttl", "120")
        self.assertEqual(after.rc, 0)
        self.ok(b, "done", "client consumes api")

    def test_adapter_would_crash_on_a_clear_brief_json(self) -> None:
        # Not a promise: pins that `brief --json` exits 1 when clear, which the adapter's check=True turns into RuntimeError.
        b = self.seat("seat_b")
        self.tz(b, "brief", "--json")
        self.assertEqual(self.tz(b, "brief", "--json").rc, 1)


class Init(Scratch):
    """`tz init` writes the files Claude Code and Cursor read. Their argv must name this fleet and nothing else."""

    def test_init_writes_the_mcp_and_hook_commands_and_remove_takes_them_back(self) -> None:
        work = os.path.join(self.tmp, "work")
        os.makedirs(work)
        subprocess.run(["git", "-c", "init.defaultBranch=main", "init", "-q", "."], cwd=work, check=True, env=env_for(self.home, "ctl"))
        r = self.tz("ctl", "init", "--dir", work, "--no-daemon")
        self.assertEqual(r.rc, 0, self.show(r, "init"))
        # One row per harness read back from the files, then what it wrote (a long row wraps at the terminal width).
        self.assertRegex(r.out, r"^ready +fx, skipped \(--no-daemon; start: tz up\)\n✓ claude code +hooks \+ MCP server.*\n(?:[✓✗→] [a-z ]+? {2,}.*\n)*wrote +kept out of git via \.git/info/exclude: \.mcp\.json, \.claude/, .*\n(?: +\S.*\n)*undo +tz init --remove\n")
        with open(os.path.join(work, ".mcp.json"), encoding="utf-8") as fh:
            server = json.load(fh)["mcpServers"]["tz"]
        # The tz script when PATH finds this same install, else this Python with -I. Never a bare `tz`: GUI hosts start MCP with a bare PATH.
        self.assertTrue(os.path.isabs(server["command"]), server)
        self.assertIn(server["args"], (["relay", "--fleet", FLEET], ["-I", "-m", "tz", "relay", "--fleet", FLEET]))
        self.assertEqual(server["args"][0] == "relay", os.path.basename(server["command"]) == "tz", server)
        tz_cmd = server["command"] if server["args"][0] == "relay" else f"{server['command']} -P -m tz"
        with open(os.path.join(work, ".claude", "settings.local.json"), encoding="utf-8") as fh:
            hooks = json.load(fh)["hooks"]
        wired = {event: [(h.get("matcher"), [c["command"] for c in h["hooks"]]) for h in rows] for event, rows in hooks.items()}
        self.assertEqual(wired, {"SessionStart": [("startup|resume|compact", [f"{tz_cmd} hook --fleet {FLEET}"])],
                                 "PreToolUse": [("Edit|Write|Bash", [f"{tz_cmd} hook --fleet {FLEET} --claim"])],
                                 "UserPromptSubmit": [(None, [f"{tz_cmd} hook --fleet {FLEET}"])],  # tz prompts is on from init
                                 "Stop": [(None, [f"{tz_cmd} hook --fleet {FLEET}"]), (None, [f"{tz_cmd} hook --fleet {FLEET} --wake"])],
                                 "SessionEnd": [(None, [f"{tz_cmd} hook --fleet {FLEET}"])]})  # the seat leaves when the session ends; the hook skips /clear
        wake = hooks["Stop"][1]["hooks"][0]  # waits in the background after the turn; exit 2 with mail starts the next turn
        self.assertEqual((wake.get("asyncRewake"), wake.get("timeout")), (True, 43200))
        with open(os.path.join(work, ".git", "hooks", "pre-commit"), encoding="utf-8") as fh:
            self.assertEqual(fh.read().splitlines()[-1], f"exec {tz_cmd} hook --fleet {FLEET} --git-pre-commit")
        with open(os.path.join(work, ".git", "hooks", "pre-push"), encoding="utf-8") as fh:  # records a push and never refuses it
            self.assertEqual(fh.read().splitlines()[-2:], [f'TZ_PUSH_REMOTE="$1" TZ_PUSH_URL="$2" {tz_cmd} hook --fleet {FLEET} --git-pre-push || true', "exit 0"])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "user", ".codex")))  # never the user's Codex config
        gone = self.tz("ctl", "init", "--dir", work, "--remove")
        self.assertEqual(gone.rc, 0, self.show(gone, "init", "--remove"))
        left = subprocess.run(["git", "status", "--porcelain", "--ignored"], cwd=work, capture_output=True, text=True, check=True).stdout
        self.assertEqual(left, "")
        self.assertFalse(os.path.exists(os.path.join(work, ".git", "hooks", "pre-commit")))
        self.assertFalse(os.path.exists(os.path.join(work, ".git", "hooks", "pre-push")))

    def test_the_pre_commit_check_refuses_a_file_another_seat_holds(self) -> None:
        work = os.path.join(self.tmp, "pc")
        os.makedirs(work)
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@t.test", "-c", "init.defaultBranch=main"]
        subprocess.run([*git, "init", "-q", "."], cwd=work, check=True, env=env_for(self.home, "ctl"))
        self.assertEqual(self.tz("ctl", "init", "--dir", work, "--no-daemon").rc, 0)
        with open(os.path.join(work, "held.py"), "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")
        subprocess.run([*git, "add", "held.py"], cwd=work, check=True, env=env_for(self.home, "ctl"))
        claim = subprocess.run([*([BIN] if BIN else [sys.executable, "-m", "tz"]), "claim", "held.py", "mine"], cwd=work, env=env_for(self.home, "alice"),
                               capture_output=True, text=True, timeout=30)
        self.assertEqual(claim.returncode, 0, claim.stderr)
        commit = [*git, "commit", "-qm", "x"]
        refused = subprocess.run(commit, cwd=work, env=env_for(self.home, "bob"), capture_output=True, text=True, timeout=60)
        self.assertEqual((refused.returncode, refused.stdout), (1, ""))
        self.assertEqual(refused.stderr, 'tz: this commit touches files another seat holds:\n  held.py is held by alice (mine)\nAsk them first: tz ask alice "may I commit held.py?" If they agree: git commit --no-verify\n')
        mine = subprocess.run(commit, cwd=work, env=env_for(self.home, "alice"), capture_output=True, text=True, timeout=60)
        self.assertEqual(mine.returncode, 0, mine.stderr)  # the holder commits


class DaemonLifecycle(unittest.TestCase):
    def test_up_prints_a_pid_and_stop_prints_to_stderr(self) -> None:
        tmp = tempfile.mkdtemp(prefix="tz-contract-")
        self.addCleanup(shutil.rmtree, tmp, True)
        home = os.path.join(tmp, "home")
        os.makedirs(home)
        cmd = [BIN] if BIN else [sys.executable, "-m", "tz"]
        env = env_for(home, "ctl", "lc")
        up = subprocess.run([*cmd, "up", "--fleet", "lc"], env=env, capture_output=True, text=True, timeout=30, cwd=tmp)
        self.assertEqual((up.returncode, up.stderr), (0, ""))
        self.assertRegex(up.stdout, r"^\d+\n$")
        stop = subprocess.run([*cmd, "stop", "--fleet", "lc"], env=env, capture_output=True, text=True, timeout=30, cwd=tmp)
        self.assertEqual((stop.returncode, stop.stdout), (0, ""))
        self.assertRegex(stop.stderr, rf"^tz stop: stopped the daemon of fleet lc \(pid {up.stdout.strip()}\)\. The log is kept\.")
        again = subprocess.run([*cmd, "stop", "--fleet", "lc"], env=env, capture_output=True, text=True, timeout=30, cwd=tmp)
        self.assertEqual((again.returncode, again.stdout, again.stderr), (1, "", "tz stop: fleet lc has no running daemon. Check it: tz doctor\n"))


if __name__ == "__main__":
    unittest.main()

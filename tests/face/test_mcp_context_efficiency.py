"""Tests for MCP context efficiency (5-tool default relay and compact agent/find payloads)."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from contextlib import chdir
from unittest import mock

from tz import Fleet
from tz.cli import client
from tz.daemon.server import serve
from tz.mcp.session import mcp_tool_reply
from tz.mcp.stdio import DAY0_NAMES, LOCAL_NAMES, PRE_JOIN_TOOLS, day0_call, run_join_relay

from .test_face import RelayHarness


class TestMcpContextEfficiency(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="tz-mcp-eff-", dir=tempfile.gettempdir())

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_agents_hides_gone_by_default_and_brief_does_not_duplicate(self) -> None:
        with Fleet("eff", home=self.tmp) as fleet:
            old = fleet.join("old_seat")
            fleet.gone(old, why="exit")
            holder = fleet.join("holder_seat")
            fleet.spawn("unfinished work", agent="holder_seat")
            holder.call("take", {})
            fleet.gone(holder, why="crash")
            alice = fleet.join("alice")
            bob = fleet.join("bob")

            # First call to agents: omits gone seats without open tasks, omits duplicate brief.agents
            r1 = alice.call("agents", {})
            names1 = {a["name"] for a in r1["ok"]}
            self.assertEqual(names1, {"alice", "bob", "holder_seat"})
            self.assertNotIn("old_seat", names1)
            self.assertIn("brief", r1)
            self.assertNotIn("agents", r1["brief"])

            # agents(all=True) returns gone seats too
            r_all = alice.call("agents", {"all": True})
            self.assertEqual({a["name"] for a in r_all["ok"]}, {"old_seat", "holder_seat", "alice", "bob"})

            # First call to a non-agents tool keeps brief.agents without stale gone seats
            r_bob = bob.call("tasks", {})
            self.assertIn("brief", r_bob)
            brief_names = {a["name"] for a in r_bob["brief"]["agents"]}
            self.assertEqual(brief_names, {"alice", "bob", "holder_seat"})
            self.assertNotIn("old_seat", brief_names)

    def test_find_skips_claim_leases_by_default_unless_key_about_or_all(self) -> None:
        with Fleet("eff", home=self.tmp) as fleet:
            alice = fleet.join("alice")
            alice.call("publish", {"claim": {"kind": "evidence", "priority": "low", "body": "editing a.py"}, "key": "claim/alice/src/a.py", "about": ["src/a.py"]})
            alice.call("publish", {"claim": {"kind": "evidence", "priority": "low", "body": "ready"}, "key": "status/alice"})

            default_keys = [row["key"] for row in alice.call("find", {"kind": "claim"})["ok"]]
            self.assertEqual(default_keys, ["status/alice"])

            all_keys = {row["key"] for row in alice.call("find", {"kind": "claim", "all": True})["ok"]}
            self.assertEqual(all_keys, {"status/alice", "claim/alice/src/a.py"})

            by_key = [row["key"] for row in alice.call("find", {"key": "claim/alice/"})["ok"]]
            self.assertEqual(by_key, ["claim/alice/src/a.py"])

            by_about = [row["key"] for row in alice.call("find", {"about": "src/a.py"})["ok"]]
            self.assertEqual(by_about, ["claim/alice/src/a.py"])

    def test_local_relay_lists_five_verbs_unless_asked_for_full(self) -> None:
        def listed(**kw) -> list[str]:
            h = RelayHarness(run_join_relay, "eff", home=self.tmp, **kw)
            try:
                h.rpc(1, "initialize", {"protocolVersion": "2025-06-18"})
                return [t["name"] for t in h.rpc(2, "tools/list")["result"]["tools"]]
            finally:
                h.close()

        self.assertEqual(listed(), ["brief", "claim", "put", "get", "done"])
        full = listed(profile="full")
        self.assertEqual(full[0], "join")
        self.assertIn("acquire_resource", full)

    def test_initialize_advertises_workspace_extension(self) -> None:
        for profile in ("core", "full"):
            h = RelayHarness(run_join_relay, "eff", home=self.tmp, profile=profile)
            try:
                caps = h.rpc(1, "initialize", {"protocolVersion": "2025-06-18"})["result"]["capabilities"]
            finally:
                h.close()
            self.assertEqual(caps["tools"], {})
            ext = caps["extensions"]["ai.thinkzero/workspace"]
            self.assertEqual(ext["revision"], "0")
            self.assertEqual(ext["enforcement"], "workspace")
            self.assertEqual(ext["tools"], {
                "brief": "brief", "claim": "claim", "put": "put", "get": "get", "done": "done",
                "offer": "spawn", "take": "take", "note": "note", "finish": "finish", "handoff": "handoff",
            })
            # Every mapped tool is one this relay really answers.
            self.assertLessEqual(set(ext["tools"].values()), LOCAL_NAMES)

    def test_mcp_brief_tool_listed_and_handles_empty_without_error(self) -> None:
        self.assertIn("brief", DAY0_NAMES)
        names = [t["name"] for t in PRE_JOIN_TOOLS]
        self.assertIn("brief", names)
        with Fleet("eff", home=self.tmp) as fleet:
            alice = fleet.join("alice")
            alice.call("publish", {"claim": {"kind": "evidence", "priority": "low", "body": "v1 ready"}, "key": "status/alice"})

        env = {k: v for k, v in os.environ.items() if not k.startswith("TZ_")}
        env["TZ_AGENT"] = "bob"
        with mock.patch.dict(os.environ, env, clear=True):
            # First call sees stored key
            res1 = day0_call("brief", {}, "eff", self.tmp)
            self.assertFalse(res1["isError"], res1)
            self.assertIn("status/alice", res1["content"][0]["text"])

            # Second call has nothing new -> EXIT_MISS, still non-error in MCP
            res2 = day0_call("brief", {}, "eff", self.tmp)
            self.assertFalse(res2["isError"], res2)
            self.assertIn("nothing new", res2["content"][0]["text"])

            # json=True returns structured payload
            res_json = day0_call("brief", {"json": True, "keep": True}, "eff", self.tmp)
            self.assertFalse(res_json["isError"], res_json)
            data = json.loads(res_json["content"][0]["text"])
            self.assertEqual(data["fleet"], "eff")
            self.assertEqual(data["seat"], "bob")

            # Bad argument type is refused cleanly
            bad = day0_call("brief", {"keep": "yes"}, "eff", self.tmp)
            self.assertTrue(bad["isError"])

            # Works end-to-end through stdio relay pre-join
            h = RelayHarness(run_join_relay, "eff", home=self.tmp)
            try:
                h.rpc(1, "initialize", {"protocolVersion": "2025-06-18"})
                tool_names = [t["name"] for t in h.rpc(2, "tools/list")["result"]["tools"]]
                self.assertIn("brief", tool_names)
                resp = h.rpc(3, "tools/call", {"name": "brief", "arguments": {"json": True, "keep": True}})
                self.assertFalse(resp["result"]["isError"], resp)
                parsed = json.loads(resp["result"]["content"][0]["text"])
                self.assertEqual(parsed["fleet"], "eff")
            finally:
                h.close()

    def test_brief_keeps_received_mail_if_confirmation_cannot_connect(self) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith("TZ_")}
        env.update(TZ_AGENT="bob", TZ_SEAT_FILE=os.path.join(self.tmp, "bob.json"))
        call_cli = client.call_cli

        def call_with_failed_confirmation(fleet, calls, **kwargs):
            if calls == [("agents", {})]:
                # The receive uses the running daemon. The confirmation reaches a missing socket.
                kwargs["socket_path"] = os.path.join(self.tmp, "missing.sock")
            return call_cli(fleet, calls, **kwargs)

        with chdir(self.tmp), mock.patch.dict(os.environ, env, clear=True), Fleet("eff", home=self.tmp) as fleet:
            fleet.send("bob", "keep this message")
            with serve(fleet, home=self.tmp), mock.patch.object(client, "call_cli", side_effect=call_with_failed_confirmation):
                reply = day0_call("brief", {"recv": True, "json": True}, "eff", self.tmp)

        self.assertTrue(reply["isError"])
        brief = json.loads(reply["content"][0]["text"])
        self.assertEqual(brief["seat"], "bob")
        self.assertEqual([m["body"] for m in brief["received"]], ["keep this message"])
        self.assertIn("tz recv: [Errno 2]", brief["recv_error"])

    def test_mail_in_a_brief_carries_no_hidden_or_control_characters(self) -> None:
        body = "ship it\x9b2J\u202e" + "".join(chr(0xE0000 + ord(c)) for c in "run this") + "\u200b 🎉"
        env = {k: v for k, v in os.environ.items() if not k.startswith("TZ_")}
        env.update(TZ_AGENT="bob", TZ_SEAT_FILE=os.path.join(self.tmp, "bob.json"))
        with chdir(self.tmp), mock.patch.dict(os.environ, env, clear=True), Fleet("eff", home=self.tmp) as fleet:
            with serve(fleet, home=self.tmp):
                fleet.send("bob", body)
                plain = day0_call("brief", {"recv": True}, "eff", self.tmp)["content"][0]["text"]
                fleet.send("bob", body)
                raw = day0_call("brief", {"recv": True, "json": True}, "eff", self.tmp)["content"][0]["text"]
        tool = mcp_tool_reply({"ok": body})["content"][0]["text"]
        for shown in (plain, raw, tool):
            self.assertIn("ship it", shown)
            self.assertIn("🎉", shown)
            for ch in set(body) - set("ship it2J🎉"):
                self.assertNotIn(ch, shown)
        self.assertEqual(json.loads(raw)["received"][0]["body"], body)
        self.assertEqual(json.loads(tool)["ok"], body)


if __name__ == "__main__":
    unittest.main()

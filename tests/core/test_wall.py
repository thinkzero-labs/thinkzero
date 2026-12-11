"""Security wall & stdlib-only isolation tests for `tz.core` (AST audit + 15 leak attempts)."""

from __future__ import annotations

import ast
import glob
import os
import socket
import subprocess
import sys
import tempfile
import unittest

from tz.core import Fleet, Refused, Rules, TournamentRules
from tz.core.log import read_log
from tz.core.types import NOT_YOURS

CORE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src", "tz", "core"))
FORBIDDEN_MODULES = {
    "subprocess", "socket", "ssl", "http", "urllib", "asyncio", "multiprocessing",
    "pty", "shutil", "ctypes", "webbrowser", "ftplib", "smtplib", "xmlrpc",
}
FORBIDDEN_OS_ATTRS = {"system", "popen", "fork", "forkpty", "execv", "execl", "execve", "spawnv", "spawnl"}


class LeakyRules(Rules):
    """Adversarial custom rule that tries to expose everything; core walls must still block leaks."""

    def include(self, caller, item, state) -> bool:
        return True

    def sees_item(self, caller, addr, state) -> bool:
        return True

    def brief_item(self, caller, item, state) -> bool:
        return True


class TestStdlibAndZeroProcs(unittest.TestCase):
    def test_ast_stdlib_only_and_no_forbidden_imports(self) -> None:
        files = sorted(glob.glob(os.path.join(CORE_DIR, "*.py")))
        self.assertGreaterEqual(len(files), 9)
        non_blank = 0
        for p in files:
            with open(p, encoding="utf-8") as fh:
                non_blank += sum(1 for line in fh if line.strip())
        self.assertLessEqual(non_blank, 2000, f"src/tz/core/*.py non-blank LOC={non_blank} exceeds 2,000 cap")
        for path in files:
            with open(path, encoding="utf-8") as f:
                tree = ast.parse(f.read(), filename=path)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        self.assertIn(top, sys.stdlib_module_names, f"{path}: non-stdlib import {alias.name}")
                        self.assertNotIn(top, FORBIDDEN_MODULES, f"{path}: forbidden import {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    if node.level > 0:
                        continue
                    mod = node.module or ""
                    top = mod.split(".")[0]
                    if mod == "tz.core" or mod.startswith("tz.core."):
                        continue
                    self.assertIn(top, sys.stdlib_module_names, f"{path}: non-stdlib import from {mod}")
                    self.assertNotIn(top, FORBIDDEN_MODULES, f"{path}: forbidden import from {mod}")
                elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "os":
                    self.assertNotIn(node.attr, FORBIDDEN_OS_ATTRS, f"{path}: forbidden os.{node.attr}")

    def test_zero_subprocesses_and_zero_sockets_at_runtime(self) -> None:
        orig_popen = subprocess.Popen
        orig_socket = socket.socket

        def boom(*a, **kw):
            raise AssertionError("core must never spawn subprocesses or open sockets")

        subprocess.Popen = boom  # type: ignore[assignment]
        socket.socket = boom  # type: ignore[assignment]
        try:
            with tempfile.TemporaryDirectory() as tmp:
                with Fleet("wall_rt", home=tmp) as f:
                    s = f.join("alice", role="coder")
                    f.spawn("hello", agent="alice")
                    r = f.call(s.token, "take", {})
                    self.assertIn("ok", r)
                    self.assertIn("ok", f.call(s.token, "note", {"text": "ok", "writes": ["a.py"]}))
                    self.assertIn("ok", f.call(s.token, "finish", {"result": "done"}))
        finally:
            subprocess.Popen = orig_popen
            socket.socket = orig_socket


class TestSecurityWalls15Leaks(unittest.TestCase):
    """15 concrete board, direct-message, task, value, evaluator, and custom-rule leak attempts."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.secret_exc = "TOP_SECRET_EVAL_TOKEN_98765"

        def hidden_eval(reads):
            raise RuntimeError(f"internal failure: {self.secret_exc}")

        self.fleet = Fleet(
            "walled",
            home=self.tmp.name,
            boards={"sec": ["alice", "lead"]},
            captains=("lead",),
            rights={"watcher": ["view"]},
            evaluator=hidden_eval,
            score=True,
        )
        self.alice = self.fleet.join("alice", role="dev")
        self.bob = self.fleet.join("bob", role="dev")
        self.watcher = self.fleet.join("watcher")
        self.lead = self.fleet.join("lead")
        self.eve = self.fleet.join("eve", role="dev")

        # Seed private items
        self.sec_claim = self.fleet.call(
            self.alice.token, "publish",
            {"claim": {"kind": "evidence", "priority": "high", "body": "classified_quartz_payload"}, "board": "sec"},
        )["ok"]
        self.big_sec_claim = self.fleet.call(
            self.alice.token, "publish",
            {"claim": {"kind": "evidence", "body": "classified_vault_blob " + ("Z" * 40_000)}, "board": "sec"},
        )["ok"]
        self.big_val_addr = self.fleet.read(self.big_sec_claim)["body"]["$value"]
        self.sec_msg = self.fleet.call(self.alice.token, "send", {"to": "#sec", "body": "board_only_opal"})["ok"]
        self.dm_addr = self.fleet.call(
            self.alice.token, "send", {"to": "bob", "body": "direct_secret_amber", "ask": True}
        )["ok"]
        self.alice_task = self.fleet.spawn("private_alice_emerald_objective", agent="alice")

    def tearDown(self) -> None:
        self.fleet.close()
        self.tmp.cleanup()

    def test_01_non_member_publish_to_board_refused(self) -> None:
        r = self.fleet.call(self.eve.token, "publish", {"claim": {"kind": "evidence", "body": "probe"}, "board": "sec"})
        self.assertEqual(r["refused"], NOT_YOURS)

    def test_02_non_member_with_view_cannot_read_board_claim(self) -> None:
        r = self.fleet.call(self.watcher.token, "read", {"address": self.sec_claim})
        self.assertEqual(r["refused"], NOT_YOURS)

    def test_03_non_member_with_view_cannot_find_board_claim(self) -> None:
        r = self.fleet.call(self.watcher.token, "find", {"query": "classified_quartz_payload"})
        self.assertEqual(r["ok"], [])

    def test_04_non_member_cannot_send_to_board(self) -> None:
        r = self.fleet.call(self.eve.token, "send", {"to": "#sec", "body": "intrude"})
        self.assertEqual(r["refused"], NOT_YOURS)

    def test_05_non_member_with_view_cannot_recv_board(self) -> None:
        r = self.fleet.call(self.watcher.token, "recv", {"board": "sec"})
        self.assertEqual(r["refused"], NOT_YOURS)

    def test_06_non_member_cannot_read_board_message(self) -> None:
        r = self.fleet.call(self.eve.token, "read", {"address": self.sec_msg})
        self.assertEqual(r["refused"], NOT_YOURS)

    def test_07_non_member_cannot_read_stashed_value_from_board_claim(self) -> None:
        r = self.fleet.call(self.watcher.token, "read", {"address": self.big_val_addr})
        self.assertEqual(r["refused"], NOT_YOURS)
        # Member CAN read it
        ok = self.fleet.call(self.alice.token, "read", {"address": self.big_val_addr, "limit": 64})
        self.assertIn("classified_vault_blob", ok["ok"]["slice"])

    def test_08_non_member_cannot_probe_hidden_claim_via_cites(self) -> None:
        r = self.fleet.call(
            self.eve.token, "publish",
            {"claim": {"kind": "finding", "body": "guessing", "cites": [self.sec_claim]}},
        )
        self.assertEqual(r["refused"], NOT_YOURS)

    def test_09_direct_message_hidden_from_admin_view_and_steer(self) -> None:
        self.assertEqual(self.fleet.call(self.lead.token, "read", {"address": self.dm_addr})["refused"], NOT_YOURS)
        self.assertEqual(self.fleet.call(self.lead.token, "find", {"query": "direct_secret_amber"})["ok"], [])
        # lead is a member of #sec so receives m1 (#sec), then recv() is None (never gets alice->bob DM)
        m_board = self.fleet.call(self.lead.token, "recv", {})["ok"]
        self.assertEqual(m_board["address"], self.sec_msg)
        self.assertIsNone(self.fleet.call(self.lead.token, "recv", {})["ok"])

    def test_10_view_agents_count_only_and_non_view_minimal(self) -> None:
        w_agents = {a["name"]: a for a in self.fleet.call(self.watcher.token, "agents", {})["ok"]}
        bob_row = w_agents["bob"]
        self.assertEqual(bob_row["owes"], 1)
        self.assertEqual(bob_row["inbox_unread"], 1)
        self.assertNotIn("direct_secret_amber", str(w_agents))
        e_agents = {a["name"]: a for a in self.fleet.call(self.eve.token, "agents", {})["ok"]}
        self.assertEqual(set(e_agents["bob"].keys()), {"name", "role", "seat", "phase", "waits"})

    def test_11_non_view_cannot_see_other_agent_private_tasks(self) -> None:
        self.assertEqual(self.fleet.call(self.eve.token, "tasks", {"agent": "alice"})["ok"], [])
        self.assertEqual(self.fleet.call(self.eve.token, "read", {"address": self.alice_task})["refused"], NOT_YOURS)
        self.assertEqual(self.fleet.call(self.eve.token, "find", {"query": "emerald_objective"})["ok"], [])
        # Watcher with `view` CAN see it in tasks()
        w_tasks = self.fleet.call(self.watcher.token, "tasks", {"agent": "alice"})["ok"]
        self.assertEqual(len(w_tasks), 1)

    def test_12_score_disabled_hidden_from_tools_and_refused(self) -> None:
        with Fleet("noscore", home=self.tmp.name, score=False) as f2:
            s = f2.join("a")
            self.assertNotIn("score", [t["name"] for t in f2.tools(s.token)])
            r = f2.call(s.token, "score", {})
            self.assertIn("refused", r)

    def test_13_score_hides_evaluator_exceptions_and_secrets(self) -> None:
        r = self.fleet.call(self.alice.token, "score", {})
        self.assertEqual(r["refused"], "score unavailable")
        self.assertNotIn(self.secret_exc, str(r))

    def test_14_tournament_rules_isolate_competing_lanes(self) -> None:
        with Fleet("tourney", home=self.tmp.name, rules=TournamentRules()) as tf:
            a = tf.join("lane_a")
            b = tf.join("lane_b")
            tf.spawn("solve alpha", agent="lane_a")
            tf.spawn("solve beta", agent="lane_b")
            ca = tf.call(a.token, "publish", {"claim": {"kind": "evidence", "priority": "high", "body": "alpha_secret_trick"}})["ok"]
            rb = tf.call(b.token, "find", {"query": "alpha_secret_trick"})
            self.assertEqual(rb["ok"], [])
            self.assertNotIn("news", rb)
            self.assertEqual(tf.call(b.token, "read", {"address": ca})["refused"], NOT_YOURS)

    def test_15_permissive_custom_rules_cannot_bypass_core_walls(self) -> None:
        self.fleet.use(LeakyRules())
        # Even with a custom rule returning True for everything, eve STILL gets zero #sec claims or DMs
        r_eve = self.fleet.call(self.eve.token, "tasks", {})
        self.assertNotIn("classified_quartz_payload", str(r_eve))
        self.assertNotIn("direct_secret_amber", str(r_eve))
        self.assertEqual(self.fleet.call(self.eve.token, "read", {"address": self.sec_claim})["refused"], NOT_YOURS)
        self.assertEqual(self.fleet.call(self.eve.token, "find", {"query": "classified_quartz_payload"})["ok"], [])

    def test_16_extra_walls_hidden_deps_wait_cancel_and_internal_kwargs(self) -> None:
        # Non-view cannot probe or depend on hidden tasks via needs/needs_any
        r_dep = self.fleet.call(self.eve.token, "spawn", {"objective": "probe", "needs": [self.alice_task]})
        self.assertEqual(r_dep["refused"], NOT_YOURS)
        # View-only (non-steer) cannot cancel other agents' sibling tasks via wait(mode="first_pass")
        bob_task = self.fleet.spawn("bob work", agent="bob")
        r_wait = self.fleet.call(self.watcher.token, "wait", {"items": [self.alice_task, bob_task], "mode": "first_pass", "timeout": 0.05})
        self.assertIn("refused", r_wait)
        # Seat cannot inject internal underscore kwargs
        r_kw = self.fleet.call(self.eve.token, "tasks", {"_caller": "coach"})
        self.assertIn("refused", r_kw)

    def test_pins_cannot_claim_another_agents_stored_value(self) -> None:
        with tempfile.TemporaryDirectory() as home, Fleet("pinwall", home=home) as fleet:
            alice, _bob, mallory = fleet.join("alice"), fleet.join("bob"), fleet.join("mallory")
            alice.call("send", {"to": "bob", "body": "S" * 40000})
            ref = next(v for ev in read_log(fleet.path)[0] for v in ev["body"].values() if isinstance(v, dict) and "$value" in v)
            forged = {"$value": "0" * 40, "sha": ref["sha"]}
            r_pub = mallory.call("publish", {"claim": {"kind": "evidence", "body": "x", "pins": forged}, "key": "k/x", "about": ["$value", "sha"]})
            self.assertIn("refused", r_pub)
            self.assertIn("refused", mallory.call("read", {"address": ref["$value"]}))


if __name__ == "__main__":
    unittest.main()

"""End-to-end tests for DX 2.1 improvements: wheel skill init, ancestor wired_fleet, Read radar, 5-tool MCP parity, and tz optimize."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tz import Fleet
from tz.cli.optimize import analyze_optimization, run_optimize
from tz.daemon.autostart import resolve_repo_fleet, wired_fleet
from tz.daemon.leases import LeaseStore
from tz.daemon.lifecycle import stand_stop
from tz.daemon.server import serve
from tz.hooks.install import CURSOR_RULE, SKILL_REL, run_hook, run_init, run_init_remove, shipped_skill_path
from tz.mcp.stdio import day0_call, run_join_relay

from .test_face import RelayHarness

SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))


class TestDxImprovements(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="tz-dx210-", dir=tempfile.gettempdir())

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_init_installs_skill_and_cursor_rule_and_remove_undoes_both(self) -> None:
        work = os.path.join(self.tmp, "repo")
        home = os.path.join(self.tmp, "home")
        out = io.StringIO()
        res = run_init(
            directory=work,
            fleet="dx-init",
            home=home,
            no_daemon=True,
            stream=out,
            environ={"HOME": self.tmp},
            home_dir=self.tmp,
            which_fn=lambda n: "/bin/cursor-agent" if n == "cursor-agent" else None,
        )
        skill_file = os.path.join(work, SKILL_REL)
        crule_file = os.path.join(work, CURSOR_RULE)
        self.assertTrue(os.path.isfile(skill_file))
        self.assertTrue(os.path.isfile(crule_file))
        self.assertEqual(res["files"]["skill"], skill_file)

        shipped = shipped_skill_path()
        assert shipped is not None
        with open(skill_file, encoding="utf-8") as a, open(shipped, encoding="utf-8") as b:
            self.assertEqual(a.read(), b.read())

        run_init_remove(directory=work, stream=io.StringIO())
        self.assertFalse(os.path.exists(os.path.join(work, ".claude")))
        self.assertFalse(os.path.exists(os.path.join(work, ".cursor")))

    def test_subrepo_and_worktree_inherit_parent_workspace_wired_fleet(self) -> None:
        # Place workspace inside a subdir that is NOT the system temp root itself
        fake_home = os.path.join(self.tmp, "u")
        workspace = os.path.join(fake_home, "projects", "umbrella")
        subrepo = os.path.join(workspace, "cli")
        wt = os.path.join(workspace, "wt", "cli-feat")
        os.makedirs(subrepo, exist_ok=True)
        os.makedirs(os.path.dirname(wt), exist_ok=True)

        for args in (["init", "-q"], ["config", "user.email", "t@e.com"], ["config", "user.name", "t"]):
            subprocess.check_call(["git", "-C", subrepo, *args])
        with open(os.path.join(subrepo, "a.py"), "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")
        subprocess.check_call(["git", "-C", subrepo, "add", "."])
        subprocess.check_call(["git", "-C", subrepo, "commit", "-qm", "init"])
        subprocess.check_call(["git", "-C", subrepo, "worktree", "add", "-q", "-b", "feat", wt, "HEAD"])

        # Wire named fleet `umbrella-tz` ONLY at the outer workspace root
        with open(os.path.join(workspace, ".mcp.json"), "w", encoding="utf-8") as fh:
            json.dump({"mcpServers": {"tz": {"command": "tz", "args": ["relay", "--fleet", "umbrella-tz"]}}}, fh)

        with mock.patch.dict(os.environ, {"HOME": fake_home}, clear=False):
            os.environ.pop("TZ_FLEET", None)
            self.assertEqual(wired_fleet(subrepo), "umbrella-tz")
            self.assertEqual(resolve_repo_fleet(subrepo)[0], "umbrella-tz")
            self.assertEqual(resolve_repo_fleet(wt)[0], "umbrella-tz")

    def test_read_hook_surfaces_live_resource_grants_and_skips_tmp_scratch_leases(self) -> None:
        repo = os.path.join(self.tmp, "r")
        home = os.path.join(self.tmp, "h")
        os.makedirs(repo)
        for args in (["init", "-q"], ["config", "user.email", "t@e.com"], ["config", "user.name", "t"]):
            subprocess.check_call(["git", "-C", repo, *args])
        with open(os.path.join(repo, "app.py"), "w", encoding="utf-8") as fh:
            fh.write("v = 1\n")
        subprocess.check_call(["git", "-C", repo, "add", "."])
        subprocess.check_call(["git", "-C", repo, "commit", "-qm", "init"])

        with Fleet("radread", home=home) as fl:
            alice = fl.join("alice", harness="claude")
            fl.call(alice.token, "acquire_resource", {"scope": "app.py", "note": "refactor login"})
            with serve(fl, home=home) as door:
                # 1. Read hook on app.py warns bob BEFORE he wastes a planning turn!
                out = io.StringIO()
                payload = {
                    "hook_event_name": "PreToolUse",
                    "conversation_id": "cursor-conv-bob",
                    "cwd": repo,
                    "tool_name": "Read",
                    "tool_input": {"file_path": os.path.join(repo, "app.py")},
                }
                rc = run_hook("radread", home=home, repo=repo, socket_path=door.path, stdin=io.StringIO(json.dumps(payload)), stream=out)
                self.assertEqual(rc, 0)
                hook_json = json.loads(out.getvalue())
                ctx = hook_json["hookSpecificOutput"]["additionalContext"]
                self.assertIn("active writer: alice holds writes on app.py", ctx)

                # 2. Writing a /tmp scratch file outside the repo does NOT acquire a fleet grant
                scratch_file = os.path.join(self.tmp, "scratch_probe.py")
                out2 = io.StringIO()
                w_payload = {
                    "hook_event_name": "PreToolUse",
                    "conversation_id": "cursor-conv-bob",
                    "cwd": repo,
                    "tool_name": "Write",
                    "tool_input": {"file_path": scratch_file},
                }
                run_hook("radread", home=home, repo=repo, socket_path=door.path, stdin=io.StringIO(json.dumps(w_payload)), stream=out2)
                active_scopes = [g["scope"] for g in fl.state.resources.active()]
                self.assertEqual(active_scopes, ["app.py"])

    def test_read_hook_only_shows_path_leases_for_the_same_repo(self) -> None:
        home = os.path.join(self.tmp, "h")
        repo, unrelated, checkout = (os.path.join(self.tmp, name) for name in ("repo", "unrelated", "checkout"))
        for root in (repo, unrelated):
            subprocess.check_call(["git", "init", "-q", root])
        subprocess.check_call(
            ["git", "-C", repo, "-c", "user.email=t@e.com", "-c", "user.name=t",
             "commit", "--allow-empty", "-qm", "init"]
        )
        subprocess.check_call(["git", "-C", repo, "worktree", "add", "-q", "--detach", checkout])
        for root in (repo, unrelated, checkout):
            with open(os.path.join(root, "app.py"), "w", encoding="utf-8") as handle:
                handle.write("v = 1\n")

        with Fleet("radspace", home=home) as fleet:
            fleet.join("alice", harness="claude")
            lease = LeaseStore("radspace", home=home, live=fleet)
            self.assertTrue(lease.acquire("alice", os.getpid(), ["app.py"], "refactor login", repo)["ok"])
            with serve(fleet, home=home) as door:
                for root in (repo, checkout, unrelated):
                    with self.subTest(checkout=os.path.basename(root)):
                        output = io.StringIO()
                        payload = {
                            "session_id": f"reader-{os.path.basename(root)}",
                            "cwd": root,
                            "tool_name": "Read",
                            "tool_input": {"file_path": os.path.join(root, "app.py")},
                        }
                        self.assertEqual(
                            run_hook("radspace", home=home, repo=root, socket_path=door.path,
                                     stdin=io.StringIO(json.dumps(payload)), stream=output),
                            0,
                        )
                        if root == unrelated:
                            self.assertEqual(output.getvalue(), "")
                        else:
                            context = json.loads(output.getvalue())["hookSpecificOutput"]["additionalContext"]
                            self.assertIn("active writer: alice holds writes on app.py", context)

    def test_five_mcp_tools_support_exclusive_claims_notify_ask_reply_and_brief_recv(self) -> None:
        repo = os.path.join(self.tmp, "mrepo")
        home = os.path.join(self.tmp, "mhome")
        os.makedirs(repo)
        for args in (["init", "-q"], ["config", "user.email", "t@e.com"], ["config", "user.name", "t"]):
            subprocess.check_call(["git", "-C", repo, *args])
        with open(os.path.join(repo, "api.py"), "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")
        subprocess.check_call(["git", "-C", repo, "add", "."])
        subprocess.check_call(["git", "-C", repo, "commit", "-qm", "init"])
        fleet = resolve_repo_fleet(repo)[0]
        self.addCleanup(lambda: stand_stop(fleet, home=home, wait=10))

        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            # Verify default MCP still lists the exact 5 tools
            h = RelayHarness(run_join_relay, fleet, home=home)
            try:
                h.rpc(1, "initialize", {"protocolVersion": "2025-06-18"})
                names = [t["name"] for t in h.rpc(2, "tools/list")["result"]["tools"]]
                self.assertEqual(names, ["brief", "claim", "put", "get", "done"])
            finally:
                h.close()

            base_env = {k: v for k, v in os.environ.items() if not k.startswith("TZ_")}
            with mock.patch.dict(os.environ, {**base_env, "TZ_AGENT": "alice"}, clear=True):
                c1 = day0_call("claim", {"target": "api.py", "intent": "v2", "mode": "exclusive"}, fleet, home)
                self.assertFalse(c1["isError"], c1)
                self.assertIn("exclusive", c1["content"][0]["text"])

            with mock.patch.dict(os.environ, {**base_env, "TZ_AGENT": "bob"}, clear=True):
                c2 = day0_call("claim", {"target": "api.py", "intent": "v3"}, fleet, home)
                self.assertTrue(c2["isError"])
                self.assertIn("exclusive conflict", c2["content"][0]["text"])
                # Bob asks Alice using only the `put` tool (`ask/alice`)!
                ask = day0_call("put", {"key": "ask/alice", "fact": "when will api.py be free?"}, fleet, home)
                self.assertFalse(ask["isError"], ask)

            with mock.patch.dict(os.environ, {**base_env, "TZ_AGENT": "alice"}, clear=True):
                # Alice reads mail via `brief(recv=True)` and replies via `put(key="reply/bob", ...)`!
                br = day0_call("brief", {"recv": True}, fleet, home)
                self.assertFalse(br["isError"], br)
                self.assertIn("when will api.py be free?", br["content"][0]["text"])

                rep = day0_call("put", {"key": "reply/bob", "fact": "free now"}, fleet, home)
                self.assertFalse(rep["isError"], rep)
                self.assertIn("ok reply bob", rep["content"][0]["text"])

                rel = day0_call("done", {"summary": "api.py"}, fleet, home)
                self.assertFalse(rel["isError"], rel)
        finally:
            os.chdir(old_cwd)

    def test_tz_optimize_detects_and_applies_dead_shells_superseded_keys_and_ttl(self) -> None:
        home = os.path.join(self.tmp, "ohome")
        repo = os.path.join(self.tmp, "orepo")
        os.makedirs(repo)
        for args in (["init", "-q"], ["config", "user.email", "t@e.com"], ["config", "user.name", "t"]):
            subprocess.check_call(["git", "-C", repo, *args])
        env = {k: v for k, v in os.environ.items() if not k.startswith("TZ_")}
        env.update({"PYTHONPATH": SRC_DIR, "TZ_HOME": home})

        def tz(agent: str, *cmd: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, "-m", "tz", *cmd], cwd=repo, env={**env, "TZ_AGENT": agent}, capture_output=True, text=True, encoding="utf-8", timeout=30)

        fleet = resolve_repo_fleet(repo)[0]
        self.addCleanup(lambda: stand_stop(fleet, home=home, wait=10))

        self.assertEqual(tz("sh99999999", "put", "status/tmp", "ephemeral").returncode, 0)
        self.assertEqual(tz("lead", "put", "contract/mcp-restart-1", "old").returncode, 0)
        self.assertEqual(tz("lead", "put", "contract/mcp-restart-2", "new").returncode, 0)
        for i in range(5):
            self.assertEqual(tz("lead", "put", "done/lead", json.dumps({"summary": f"r{i}", "lapsed_count": 1})).returncode, 0)

        rep = analyze_optimization(fleet, home, cwd=repo)
        self.assertIn("sh99999999", rep["dead_shell_seats"])
        self.assertEqual(rep["superseded_keys"], ["contract/mcp-restart-1"])
        self.assertEqual(rep["recommend_ttl_s"], 600)

        proc = tz("lead", "optimize", "--apply", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        applied = json.loads(proc.stdout)["applied"]
        self.assertIn("sh99999999", applied["closed_seats"], applied)
        self.assertIn("contract/mcp-restart-1", applied["withdrawn_keys"], applied)
        self.assertEqual(applied["ttl_s"], 600, applied)


if __name__ == "__main__":
    unittest.main()

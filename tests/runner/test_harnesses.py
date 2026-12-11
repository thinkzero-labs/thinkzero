"""Tests for src/tz/runner/harnesses.py: env stripping, scratch-home symlinks, tool allowlists, token parsing."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest

from tz.runner.harnesses import (
    ENV_KEEP,
    FLEET_TOOLS,
    MCP_WILDCARD,
    SECRET_RE,
    allowed_tools,
    build_command,
    get_harness,
    make_scratch_home,
    parse_tokens,
    session_env,
    verify_scratch_home,
)


class TestSessionEnv(unittest.TestCase):
    def test_strips_secrets_and_unlisted_vars(self) -> None:
        dirty = {
            "PATH": "/usr/bin:/bin",
            "USER": "tester",
            "TERM": "xterm-256color",
            "HOME": "/Users/real",
            "OPENAI_API_KEY": "sk-live-123",
            "ANTHROPIC_API_KEY": "sk-ant-456",
            "GITHUB_TOKEN": "ghp_secret",
            "AWS_SECRET_ACCESS_KEY": "aws-sec",
            "DB_PASSWORD": "pw",
            "GOOGLE_APPLICATION_CREDENTIALS": "/tmp/creds.json",
            "CODEX_AUTH_JSON": "nope",
            "RANDOM_VAR": "should-not-leak",
        }
        clean = session_env(dirty)
        self.assertEqual(clean["PATH"], "/usr/bin:/bin")
        self.assertEqual(clean["USER"], "tester")
        self.assertEqual(clean["TERM"], "xterm-256color")
        self.assertIn("PYTHONPATH", clean)
        self.assertNotIn("HOME", clean)
        self.assertNotIn("RANDOM_VAR", clean)
        for k in clean:
            self.assertIsNone(SECRET_RE.search(k), f"secret var leaked: {k}")

    def test_rejects_secret_in_extra_or_keep(self) -> None:
        with self.assertRaises(ValueError):
            session_env({"PATH": "/bin"}, extra={"MY_API_KEY": "abc"})
        with self.assertRaises(ValueError):
            session_env({"PATH": "/bin", "AUTH_TOKEN": "xyz"}, keep=("AUTH_TOKEN",))
        with self.assertRaises(ValueError):
            session_env({"PATH": "/bin"}, extra={"db_passw": "123"})

    def test_env_keep_tuple_matches_spec(self) -> None:
        self.assertEqual(ENV_KEEP, ("PATH", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TMPDIR"))


class TestScratchHome(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.real_home = os.path.join(self.tmp.name, "real_codex")
        os.makedirs(self.real_home, mode=0o700)
        self.auth_file = os.path.join(self.real_home, "auth.json")
        with open(self.auth_file, "w", encoding="utf-8") as fh:
            fh.write('{"never":"opened"}\n')
        # Add decoy config files in real_home that must NEVER appear in scratch home.
        with open(os.path.join(self.real_home, "config.toml"), "w", encoding="utf-8") as fh:
            fh.write("secret_config = true\n")

    def test_symlink_created_without_opening_login_file(self) -> None:
        # Remove read permissions on auth.json to PROVE neither make nor verify opens it.
        os.chmod(self.auth_file, 0o000)
        self.addCleanup(lambda: os.chmod(self.auth_file, 0o600))

        scratch = os.path.join(self.tmp.name, "scratch", "s1")
        links = make_scratch_home(self.real_home, scratch, ("auth.json",))
        link_path = os.path.join(scratch, "auth.json")

        self.assertEqual(links, {link_path: self.auth_file})
        self.assertTrue(os.path.islink(link_path))
        self.assertEqual(os.readlink(link_path), self.auth_file)
        self.assertEqual(stat.S_IMODE(os.stat(scratch).st_mode), 0o700)
        self.assertEqual(os.listdir(scratch), ["auth.json"])
        self.assertEqual(verify_scratch_home(scratch, links, real_home=self.real_home), [])

    def test_rejects_overlap_symlinks_and_missing_login(self) -> None:
        with self.assertRaises(ValueError):
            make_scratch_home(self.real_home, os.path.join(self.real_home, "sub"))
        with self.assertRaises(ValueError):
            make_scratch_home(self.real_home, self.real_home)

        link_parent = os.path.join(self.tmp.name, "sym_parent")
        os.symlink(self.real_home, link_parent)
        with self.assertRaises(ValueError):
            make_scratch_home(self.real_home, os.path.join(link_parent, "s1"))

        empty_real = os.path.join(self.tmp.name, "empty_real")
        os.makedirs(empty_real)
        with self.assertRaises(ValueError):
            make_scratch_home(empty_real, os.path.join(self.tmp.name, "s_missing"))

    def test_tamper_detection_moved_replaced_extra_auth_and_rogue_symlink(self) -> None:
        scratch = os.path.join(self.tmp.name, "scratch", "s2")
        links = make_scratch_home(self.real_home, scratch, ("auth.json",))
        link_path = os.path.join(scratch, "auth.json")

        # 1. Extra auth* file beside symlink.
        extra = os.path.join(scratch, "auth.json.tmp")
        with open(extra, "w", encoding="utf-8") as fh:
            fh.write("{}")
        faults = verify_scratch_home(scratch, links, real_home=self.real_home)
        self.assertTrue(any("unexpected auth file" in f for f in faults), faults)
        os.unlink(extra)
        self.assertEqual(verify_scratch_home(scratch, links, real_home=self.real_home), [])

        # 2. Rogue symlink inside scratch pointing into real home.
        rogue = os.path.join(scratch, "config.toml")
        os.symlink(os.path.join(self.real_home, "config.toml"), rogue)
        faults = verify_scratch_home(scratch, links, real_home=self.real_home)
        self.assertTrue(any("rogue symlink" in f for f in faults), faults)
        os.unlink(rogue)

        # 3. Replace auth.json symlink with a regular file (e.g. atomic rewrite breaking link).
        os.unlink(link_path)
        with open(link_path, "w", encoding="utf-8") as fh:
            fh.write("{}")
        faults = verify_scratch_home(scratch, links, real_home=self.real_home)
        self.assertTrue(any("moved or replaced" in f for f in faults), faults)

        # 4. Repoint symlink to another file.
        decoy = os.path.join(self.tmp.name, "decoy.json")
        with open(decoy, "w", encoding="utf-8") as fh:
            fh.write("{}")
        os.unlink(link_path)
        os.symlink(decoy, link_path)
        faults = verify_scratch_home(scratch, links, real_home=self.real_home)
        self.assertTrue(any("moved or replaced" in f for f in faults), faults)


class TestHarnessCommandsAndTools(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.relay = ["/usr/bin/python3.12", "-m", "tz", "relay", "--socket", "/tmp/s", "--ticket-file", "/tmp/t"]

    def test_claude_fleet_only_vs_work_tools(self) -> None:
        argv0, env0 = build_command(
            "claude",
            self.relay,
            {"model": "haiku", "tools": []},
            session_dir=self.tmp.name,
            prompt="go",
            environ={"PATH": "/bin", "HOME": "/Users/x", "ANTHROPIC_API_KEY": "sk-bad"},
        )
        self.assertEqual(argv0[argv0.index("--tools") + 1], "")
        self.assertEqual(argv0[argv0.index("--allowedTools") + 1], MCP_WILDCARD)
        self.assertNotIn("ANTHROPIC_API_KEY", env0)
        self.assertEqual(env0["MCP_TOOL_TIMEOUT"], "120000")

        argv1, _ = build_command(
            "claude",
            self.relay,
            {"model": "sonnet", "tools": ["Read", "Edit", "Bash"]},
            session_dir=self.tmp.name,
            prompt="go",
            environ={"PATH": "/bin", "HOME": "/Users/x"},
        )
        self.assertEqual(argv1[argv1.index("--model") + 1], "sonnet")
        self.assertEqual(argv1[argv1.index("--tools") + 1], "Read,Edit,Bash")
        self.assertEqual(argv1[argv1.index("--allowedTools") + 1], f"{MCP_WILDCARD},Read,Edit,Bash")

    def test_codex_fleet_only_vs_work_tools_and_join_allowed(self) -> None:
        scratch = os.path.join(self.tmp.name, "codex_home")
        os.makedirs(scratch)
        argv0, env0 = build_command(
            "codex",
            self.relay,
            {"model": "gpt-5.4", "tools": []},
            session_dir=self.tmp.name,
            prompt="go",
            scratch_home=scratch,
            environ={"PATH": "/bin", "OPENAI_API_KEY": "sk-bad"},
        )
        self.assertEqual(argv0[argv0.index("--sandbox") + 1], "read-only")
        self.assertIn("shell_tool", argv0)
        self.assertIn("unified_exec", argv0)
        self.assertEqual(env0["CODEX_HOME"], scratch)
        self.assertEqual(env0["HOME"], scratch)
        self.assertNotIn("OPENAI_API_KEY", env0)

        argv1, _ = build_command(
            "codex",
            self.relay,
            {"model": "gpt-5.4", "tools": ["Read", "Edit", "Bash"]},
            session_dir=self.tmp.name,
            prompt="go",
            scratch_home=scratch,
            environ={"PATH": "/bin"},
        )
        self.assertEqual(argv1[argv1.index("--sandbox") + 1], "workspace-write")
        self.assertNotIn("shell_tool", argv1)
        self.assertNotIn("unified_exec", argv1)

        # v1 Limit 155 regression: `join` MUST be allowed on server `tz` in Codex!
        codex = get_harness("codex")
        assert codex.refuse_line is not None
        join_ev = json.dumps({"type": "item.started", "item": {"type": "mcp_tool_call", "server": "tz", "tool": "join"}})
        self.assertIsNone(codex.refuse_line(join_ev, allowed_tools([])))

        # Disallowed server / disallowed shell tool in fleet-only mode MUST be refused.
        other_mcp = json.dumps({"type": "item.started", "item": {"type": "mcp_tool_call", "server": "evil", "tool": "join"}})
        self.assertIsNotNone(codex.refuse_line(other_mcp, allowed_tools([])))

        shell_ev = json.dumps({"type": "item.started", "item": {"type": "command_execution"}})
        file_ev = json.dumps({"type": "item.started", "item": {"type": "file_change"}})
        self.assertIsNotNone(codex.refuse_line(shell_ev, allowed_tools([])))
        self.assertIsNone(codex.refuse_line(shell_ev, allowed_tools(["Read", "Grep"])))
        self.assertIsNotNone(codex.refuse_line(file_ev, allowed_tools(["Read", "Grep"])))
        self.assertIsNone(codex.refuse_line(file_ev, allowed_tools(["Read", "Edit"])))

    def test_pi_fleet_only_vs_work_tools_and_join_allowed(self) -> None:
        scratch = os.path.join(self.tmp.name, "pi_home")
        os.makedirs(scratch)
        sdir0 = os.path.join(self.tmp.name, "s0")
        argv0, env0 = build_command(
            "pi",
            self.relay,
            {"model": "openai-codex/gpt-5.4", "tools": []},
            session_dir=sdir0,
            prompt="go",
            scratch_home=scratch,
            environ={"PATH": "/bin"},
        )
        self.assertIn("--no-builtin-tools", argv0)
        self.assertEqual(argv0[argv0.index("--tools") + 1], MCP_WILDCARD)
        self.assertEqual(argv0[argv0.index("--agent-dir") + 1], scratch)
        self.assertEqual(env0["HOME"], scratch)
        self.assertTrue(os.path.isfile(os.path.join(sdir0, "tz.ts")))

        sdir1 = os.path.join(self.tmp.name, "s1")
        argv1, _ = build_command(
            "pi",
            self.relay,
            {"model": "openai-codex/gpt-5.4", "tools": ["Read", "Edit", "Bash"]},
            session_dir=sdir1,
            prompt="go",
            scratch_home=scratch,
            environ={"PATH": "/bin"},
        )
        self.assertNotIn("--no-builtin-tools", argv1)
        self.assertEqual(argv1[argv1.index("--tools") + 1], f"{MCP_WILDCARD},read,edit,bash")

        pi = get_harness("pi")
        assert pi.refuse_line is not None
        self.assertIsNone(pi.refuse_line(json.dumps({"type": "tool_execution_start", "toolName": "mcp__tz__join"}), allowed_tools([])))
        self.assertIsNotNone(pi.refuse_line(json.dumps({"type": "tool_execution_start", "toolName": "bash"}), allowed_tools([])))
        self.assertIsNone(pi.refuse_line(json.dumps({"type": "tool_execution_start", "toolName": "bash"}), allowed_tools(["Bash"])))

    def test_no_harness_stops_a_session_over_a_tool_the_mcp_door_lists(self) -> None:
        from tz.mcp.stdio import PRE_JOIN_TOOLS

        listed = [t["name"] for t in PRE_JOIN_TOOLS]
        self.assertIn("brief", listed)
        self.assertIn("acquire_resource", listed)
        init = json.dumps({"type": "system", "subtype": "init", "apiKeySource": "none", "tools": [f"mcp__tz__{n}" for n in listed]})
        self.assertIsNone(get_harness("claude").refuse_line(init, allowed_tools([])))
        for name in listed:
            call = json.dumps({"type": "item.started", "item": {"type": "mcp_tool_call", "server": "tz", "tool": name}})
            self.assertIsNone(get_harness("codex").refuse_line(call, allowed_tools([])), name)
            start = json.dumps({"type": "tool_execution_start", "toolName": f"mcp__tz__{name}"})
            self.assertIsNone(get_harness("pi").refuse_line(start, allowed_tools([])), name)

    def test_claude_refuse_line_allows_join_and_rejects_api_key_or_extra_tools(self) -> None:
        claude = get_harness("claude")
        assert claude.refuse_line is not None
        self.assertIn("join", FLEET_TOOLS)

        ok_init = json.dumps({
            "type": "system",
            "subtype": "init",
            "apiKeySource": "none",
            "tools": ["mcp__tz__join", "mcp__tz__take", "Read"],
        })
        self.assertIsNone(claude.refuse_line(ok_init, allowed_tools(["Read"])))
        self.assertIsNotNone(claude.refuse_line(ok_init, allowed_tools([])))

        key_init = json.dumps({
            "type": "system",
            "subtype": "init",
            "apiKeySource": "apiKey",
            "tools": ["mcp__tz__join", "mcp__tz__take"],
        })
        self.assertIsNotNone(claude.refuse_line(key_init, allowed_tools([])))


    def test_codex_forwards_seat_tool_env(self) -> None:
        _, env = build_command(
            "codex",
            ["python3", "-m", "tz.mcp.stdio"],
            {
                "model": "gpt-5.4",
                "tools": ["Bash"],
                "env": {"COORDGYM_TOOLS_DIR": "/tmp/cg", "TZ_WORKSPACE": "/tmp/ws"},
            },
            session_dir="/tmp/s",
            prompt="p",
            scratch_home="/tmp/scratch-home",
            environ={"PATH": "/usr/bin:/bin", "USER": "tester"},
        )
        self.assertEqual(env["COORDGYM_TOOLS_DIR"], "/tmp/cg")
        self.assertEqual(env["TZ_WORKSPACE"], "/tmp/ws")
        self.assertEqual(env["HOME"], "/tmp/scratch-home")
        self.assertEqual(env["CODEX_HOME"], "/tmp/scratch-home")


class TestTokenParsers(unittest.TestCase):
    def test_claude_parser(self) -> None:
        stream = "\n".join([
            "not json",
            json.dumps({"type": "system", "subtype": "init"}),
            json.dumps({
                "type": "result",
                "usage": {
                    "input_tokens": 120,
                    "cache_read_input_tokens": 5000,
                    "cache_creation_input_tokens": 800,
                    "output_tokens": 350,
                },
            }),
        ])
        self.assertEqual(
            parse_tokens("claude", stream),
            {"input": 120, "cache_read": 5000, "cache_write": 800, "output": 350},
        )
        self.assertIsNone(parse_tokens("claude", "no usage here\n"))

    def test_codex_parser_sums_multiple_turns(self) -> None:
        stream = "\n".join([
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 40, "cache_write_input_tokens": 10, "output_tokens": 25}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 200, "cached_input_tokens": 60, "output_tokens": 35}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": True, "output_tokens": -5}}),
        ])
        self.assertEqual(
            parse_tokens("codex", stream),
            {"input": 300, "cache_read": 100, "cache_write": 10, "output": 60},
        )

    def test_pi_parser_sums_assistant_messages(self) -> None:
        stream = "\n".join([
            json.dumps({"type": "message_end", "message": {"role": "user", "usage": {"input": 999}}}),
            json.dumps({"type": "message_end", "message": {"role": "assistant", "usage": {"input": 50, "cacheRead": 1000, "cacheWrite": 200, "output": 80}}}),
            json.dumps({"type": "message_end", "message": {"role": "assistant", "usage": {"input": 70, "cacheRead": 1500, "cacheWrite": 0, "output": 90}}}),
        ])
        self.assertEqual(
            parse_tokens("pi", stream),
            {"input": 120, "cache_read": 2500, "cache_write": 200, "output": 170},
        )

    def test_script_parser(self) -> None:
        stream = json.dumps({"usage": {"input": 10, "cache_read": 20, "cache_write": 30, "output": 40}}) + "\n"
        self.assertEqual(
            parse_tokens("script", stream),
            {"input": 10, "cache_read": 20, "cache_write": 30, "output": 40},
        )


if __name__ == "__main__":
    unittest.main()

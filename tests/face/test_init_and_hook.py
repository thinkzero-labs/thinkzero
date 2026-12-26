"""Tests for `tz init` (zero-config workspace setup) and `tz hook` (automatic PreToolUse messy-work radar)."""

from __future__ import annotations

import builtins
import contextlib
import io
import json
import os
import secrets
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from tz.core import Fleet
from tz.daemon.auth import make_invite
from tz.daemon.server import serve
from tz.hooks.install import inspect_environment, normalize_hook_path, run_hook, run_init
from tz.mcp.stdio import run_join_relay
from tz.cli.client import call_cli
from tz.hooks.install import HOOK_MATCHER, _dedupe_path, run_init_remove
from tz.daemon.auth import read_join_code, valid_code
from tz.daemon.lifecycle import load_program, stand_status, stand_stop
from tests.face.test_face import RelayHarness

SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))


def landed_writes(fleet, agent: str, want: list[str], wait: float = 3.0) -> list[str]:
    """The hook stops listening after 15 ms so it never stalls a harness. The daemon still lands the write, a little later on a slow box."""
    end = time.monotonic() + wait
    while (got := fleet.tasks(agent=agent)[0]["writes"]) != want and time.monotonic() < end:
        time.sleep(0.01)
    return got


class InitHookTestBase(unittest.TestCase):
    def setUp(self) -> None:
        base = tempfile.gettempdir()
        self.tmp = tempfile.mkdtemp(prefix="tzh-", dir=base)
        self._seen_files: list[str] = []

    def tearDown(self) -> None:
        for p in self._seen_files:
            try:
                os.unlink(p)
            except OSError:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _new_session(self, tag: str = "sess") -> str:
        sid = f"tzh-{tag}-{secrets.token_hex(6)}"
        self._seen_files.append(_dedupe_path(sid))
        return sid


class TestInitKeepsUserFiles(InitHookTestBase):
    def _init(self, work: str) -> str:
        out = io.StringIO()
        run_init(directory=work, fleet="keep", home=os.path.join(self.tmp, "h"), no_daemon=True, stream=out,
                 environ={"HOME": self.tmp}, home_dir=self.tmp, which_fn=lambda _n: None)
        return out.getvalue()

    def _read(self, work: str, rel: str) -> dict:
        with open(os.path.join(work, rel), encoding="utf-8") as f:
            return json.load(f)

    def _write(self, work: str, rel: str, obj: dict) -> None:
        path = os.path.join(work, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(obj, f)

    def test_remove_takes_out_only_what_tz_wrote(self) -> None:
        work = os.path.join(self.tmp, "ws")
        self._init(work)
        mcp = self._read(work, ".mcp.json")
        mcp["mcpServers"]["other"] = {"command": "other-mcp"}
        self._write(work, ".mcp.json", mcp)
        settings = self._read(work, ".claude/settings.local.json")
        settings["permissions"] = {"allow": ["Read"]}
        settings["hooks"]["PreToolUse"].insert(0, {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo mine"}]})
        self._write(work, ".claude/settings.local.json", settings)

        out = io.StringIO()
        run_init_remove(directory=work, stream=out)

        self.assertEqual(self._read(work, ".mcp.json"), {"mcpServers": {"other": {"command": "other-mcp"}}})
        self.assertEqual(self._read(work, ".claude/settings.local.json"),
                         {"permissions": {"allow": ["Read"]}, "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo mine"}]}]}})
        self.assertFalse(os.path.exists(os.path.join(work, ".claude-plugin")))

        run_init_remove(directory=work, stream=out)  # nothing left of tz: no change
        self.assertIn("nothing to undo", out.getvalue())

    def test_remove_drops_files_that_held_only_tz(self) -> None:
        work = os.path.join(self.tmp, "ws")
        self._init(work)
        out = io.StringIO()
        run_init_remove(directory=work, stream=out)
        self.assertIn("left fleet_program.py: it starts the fleet keep", out.getvalue())  # the one file it leaves is named
        self.assertTrue(os.path.exists(os.path.join(work, "fleet_program.py")))
        self.assertFalse(os.path.exists(os.path.join(work, ".mcp.json")))
        self.assertFalse(os.path.exists(os.path.join(work, ".claude")))

    def test_init_wires_codex_only_where_codex_is_and_never_its_own_config(self) -> None:
        work = os.path.join(self.tmp, "ws")
        self._init(work)
        self.assertFalse(os.path.exists(os.path.join(work, ".codex")))
        run_init(directory=work, fleet="keep", home=os.path.join(self.tmp, "h"), no_daemon=True, stream=io.StringIO(),
                 environ={"HOME": self.tmp}, home_dir=self.tmp, which_fn=lambda n: "/bin/codex" if n == "codex" else None)
        import tomllib

        with open(os.path.join(work, ".codex", "config.toml"), "rb") as f:
            args = tomllib.load(f)["mcp_servers"]["tz"]["args"]
        self.assertEqual(args[-5:], ["relay", "--fleet", "keep", "--home", os.path.abspath(os.path.join(self.tmp, "h"))])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, ".codex")))  # init never writes Codex's own config

    def test_init_wires_cursor_only_where_cursor_is_and_remove_undoes_it(self) -> None:
        work = os.path.join(self.tmp, "ws")
        out = self._init(work)  # no Cursor on this machine, no .cursor/ in the repo
        self.assertFalse(os.path.exists(os.path.join(work, ".cursor")))
        self.assertNotIn("cursor-agent mcp enable", out)

        self._write(work, ".cursor/mcp.json", {"mcpServers": {"other": {"command": "other-mcp"}}})  # the repo uses Cursor
        with mock.patch("shutil.get_terminal_size", return_value=os.terminal_size((40, 20))):
            out = self._init(work)
        cur = self._read(work, ".cursor/mcp.json")
        self.assertEqual(cur["mcpServers"]["tz"], self._read(work, ".mcp.json")["mcpServers"]["tz"])
        self.assertEqual(cur["mcpServers"]["other"], {"command": "other-mcp"})
        self.assertIn("cursor-agent mcp enable tz", out)  # whole, even on a narrow screen

        run_init_remove(directory=work, stream=io.StringIO())
        self.assertEqual(self._read(work, ".cursor/mcp.json"), {"mcpServers": {"other": {"command": "other-mcp"}}})

    def test_second_init_keeps_the_seat_name_a_user_gave_the_relay(self) -> None:
        work = os.path.join(self.tmp, "ws")
        self._write(work, ".cursor/mcp.json", {})
        self._init(work)
        for rel in (".mcp.json", ".cursor/mcp.json"):
            doc = self._read(work, rel)
            doc["mcpServers"]["tz"]["env"] = {"TZ_AGENT": "cursor", "TZ_FLEET": "other"}
            self._write(work, rel, doc)
        self._init(work)
        for rel in (".mcp.json", ".cursor/mcp.json"):
            entry = self._read(work, rel)["mcpServers"]["tz"]
            self.assertEqual(entry["env"], {"TZ_AGENT": "cursor"})  # init names the fleet, the user names the seat
            self.assertIn("keep", entry["args"])

    def test_init_leaves_a_file_named_dot_cursor_alone(self) -> None:
        work = os.path.join(self.tmp, "ws")
        os.makedirs(work)
        with open(os.path.join(work, ".cursor"), "w", encoding="utf-8") as f:
            f.write("mine")
        out = io.StringIO()
        run_init(directory=work, fleet="keep", home=os.path.join(self.tmp, "h"), no_daemon=True, stream=out,
                 environ={"HOME": self.tmp}, home_dir=self.tmp, which_fn=lambda n: "/bin/cursor" if n == "cursor" else None)
        with open(os.path.join(work, ".cursor"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "mine")
        self.assertTrue(os.path.exists(os.path.join(work, ".claude", "settings.local.json")))  # the rest is still wired
        self.assertNotIn("cursor-agent mcp enable", out.getvalue())

    @unittest.skipUnless(shutil.which("git"), "needs git")
    def test_done_does_not_call_the_cursor_file_init_made_dirty(self) -> None:
        from tz.cli.verbs import agent_dirty

        work = os.path.join(self.tmp, "ws")
        self._write(work, "a.json", {})
        for cmd in (["init", "-q"], ["add", "."], ["-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qm", "i"]):
            subprocess.run(["git", *cmd], cwd=work, check=True, capture_output=True)
        self._write(work, ".mcp.json", {})
        self._write(work, ".cursor/mcp.json", {})
        self.assertEqual(agent_dirty(work), [])  # git shows the new folder as ".cursor/"
        self._write(work, ".cursor/rules.json", {})
        self.assertEqual(agent_dirty(work), [".cursor/"])  # a file the agent added there still counts

    def test_init_makes_the_cursor_file_when_cursor_is_installed(self) -> None:
        work = os.path.join(self.tmp, "ws")
        run_init(directory=work, fleet="keep", home=os.path.join(self.tmp, "h"), no_daemon=True, stream=io.StringIO(),
                 environ={"HOME": self.tmp}, home_dir=self.tmp, which_fn=lambda n: "/bin/cursor-agent" if n == "cursor-agent" else None)
        spec = self._read(work, ".cursor/mcp.json")["mcpServers"]["tz"]
        self.assertEqual(spec, self._read(work, ".mcp.json")["mcpServers"]["tz"])
        self.assertIn("keep", spec["args"])
        run_init_remove(directory=work, stream=io.StringIO())
        self.assertFalse(os.path.exists(os.path.join(work, ".cursor")))  # a folder init made goes with it

    def test_init_leaves_a_foreign_plugin_manifest_alone(self) -> None:
        work = os.path.join(self.tmp, "ws")
        self._write(work, ".claude-plugin/plugin.json", {"name": "my-plugin", "version": "9"})
        said = self._init(work)
        self.assertEqual(self._read(work, ".claude-plugin/plugin.json"), {"name": "my-plugin", "version": "9"})
        self.assertIn("not thinkzero's", said)
        run_init_remove(directory=work, stream=io.StringIO())
        self.assertEqual(self._read(work, ".claude-plugin/plugin.json")["name"], "my-plugin")

    def test_second_init_rewrites_only_the_tz_command(self) -> None:
        work = os.path.join(self.tmp, "ws")
        self._init(work)
        settings = self._read(work, ".claude/settings.local.json")
        group = settings["hooks"]["PreToolUse"][0]
        group["hooks"][0]["command"] += " --block"
        group["hooks"].append({"type": "command", "command": "echo mine"})
        settings["hooks"]["PreToolUse"].append({"matcher": "X", "hooks": [{"type": "command", "command": "/opt/bin/lintz hook --fleet ci"}]})
        self._write(work, ".claude/settings.local.json", settings)

        self._init(work)

        pre = self._read(work, ".claude/settings.local.json")["hooks"]["PreToolUse"]
        self.assertEqual(len(pre), 2)
        self.assertTrue(pre[0]["hooks"][0]["command"].endswith("hook --fleet keep --home " + shlex.quote(os.path.join(self.tmp, "h")) + " --claim --block"))
        self.assertEqual(pre[0]["hooks"][1]["command"], "echo mine")
        self.assertEqual(pre[1]["hooks"][0]["command"], "/opt/bin/lintz hook --fleet ci")  # not tz

    def test_malformed_json_aborts_init_before_any_write(self) -> None:
        work = os.path.join(self.tmp, "ws")
        os.makedirs(os.path.join(work, ".claude"))
        bad = os.path.join(work, ".claude", "settings.local.json")
        with open(bad, "w", encoding="utf-8") as f:
            f.write("{not json")
        with self.assertRaisesRegex(ValueError, "settings.local.json"):
            self._init(work)
        self.assertFalse(os.path.exists(os.path.join(work, ".mcp.json")))
        self.assertFalse(os.path.exists(os.path.join(work, ".claude-plugin")))


class TestTzInit(InitHookTestBase):
    def test_init_writes_files_merges_claude_settings_starts_daemon_and_stops_cleanly(self) -> None:
        work = os.path.join(self.tmp, "ws")
        home = os.path.join(self.tmp, "h")
        fake_user_home = os.path.join(self.tmp, "u")
        os.makedirs(os.path.join(work, ".claude"), exist_ok=True)
        os.makedirs(fake_user_home, exist_ok=True)

        # Pre-populate .claude/settings.local.json and .mcp.json with existing user keys
        claude_cfg = os.path.join(work, ".claude", "settings.local.json")
        with open(claude_cfg, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "permissions": {"allow": ["Read", "Grep"]},
                    "customFlag": True,
                    "hooks": {
                        "PostToolUse": [{"matcher": "Write", "hooks": [{"type": "command", "command": "echo post"}]}],
                        "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo other"}]}],
                    },
                },
                f,
            )
        mcp_cfg = os.path.join(work, ".mcp.json")
        with open(mcp_cfg, "w", encoding="utf-8") as f:
            json.dump({"mcpServers": {"other": {"command": "other-mcp", "args": []}}, "note": "keep"}, f)

        fleet_name = f"i{secrets.token_hex(3)}"
        out = io.StringIO()
        try:
            res = run_init(
                directory=work,
                fleet=fleet_name,
                home=home,
                stream=out,
                environ={"HOME": fake_user_home},
                home_dir=fake_user_home,
                which_fn=lambda name: f"/usr/local/bin/{name}" if name in ("claude", "cursor") else None,
                verbose=True,  # the harness lines live behind -v
            )

            # 1. Verify fleet_program.py generated and loadable
            prog_path = os.path.join(work, "fleet_program.py")
            self.assertTrue(os.path.isfile(prog_path))
            self.assertTrue(res["program_created"])
            prog = load_program(prog_path)
            self.assertEqual(prog.name, fleet_name)
            self.assertEqual(prog.fleet.get("captains")[0], "lead")  # the person at a bare terminal may follow

            # 2. Verify .mcp.json preserves prior server and configures tz with -I -m tz relay
            with open(mcp_cfg, "r", encoding="utf-8") as f:
                mcp = json.load(f)
            self.assertEqual(mcp["note"], "keep")
            self.assertIn("other", mcp["mcpServers"])
            tz_mcp = mcp["mcpServers"]["tz"]
            self.assertEqual(tz_mcp["command"], sys.executable)
            self.assertEqual(tz_mcp["args"][:5], ["-I", "-m", "tz", "relay", "--fleet"])
            self.assertEqual(tz_mcp["args"][5], fleet_name)

            # 3. Verify .claude/settings.local.json merged safely without clobbering existing keys/hooks
            with open(claude_cfg, "r", encoding="utf-8") as f:
                settings = json.load(f)
            self.assertEqual(settings["permissions"], {"allow": ["Read", "Grep"]})
            self.assertTrue(settings["customFlag"])
            post = settings["hooks"]["PostToolUse"]
            self.assertEqual(post, [{"matcher": "Write", "hooks": [{"type": "command", "command": "echo post"}]}])  # tz has no PostToolUse hook since 2.4
            pre = settings["hooks"]["PreToolUse"]
            self.assertEqual(len(pre), 2)
            self.assertEqual(pre[0]["hooks"][0]["command"], "echo other")
            self.assertEqual(pre[1]["matcher"], HOOK_MATCHER)
            self.assertEqual(HOOK_MATCHER, "Edit|Write|Bash")
            self.assertTrue(pre[1]["hooks"][0]["command"].endswith(f"hook --fleet {fleet_name} --home {shlex.quote(home)} --claim"))
            start = settings["hooks"]["SessionStart"]
            self.assertEqual(start[0]["matcher"], "startup|resume|compact")
            self.assertTrue(start[0]["hooks"][0]["command"].endswith(f"hook --fleet {fleet_name} --home {shlex.quote(home)}"))
            stop = settings["hooks"]["Stop"]
            self.assertNotIn("matcher", stop[0])
            self.assertTrue(stop[0]["hooks"][0]["command"].endswith(f"hook --fleet {fleet_name} --home {shlex.quote(home)}"))
            self.assertEqual(len(stop), 2)  # the question check, and the background wait that wakes an idle session on mail
            self.assertTrue(stop[1]["hooks"][0]["command"].endswith(f"hook --fleet {fleet_name} --home {shlex.quote(home)} --wake"))
            self.assertEqual((stop[1]["hooks"][0]["asyncRewake"], stop[1]["hooks"][0]["timeout"]), (True, 12 * 3600))
            end = settings["hooks"]["SessionEnd"]  # the seat leaves when the session ends. No matcher: the hook skips /clear itself
            self.assertEqual(len(end), 1)
            self.assertNotIn("matcher", end[0])
            self.assertTrue(end[0]["hooks"][0]["command"].endswith(f"hook --fleet {fleet_name} --home {shlex.quote(home)}"))

            # 4. Verify .claude-plugin/plugin.json manifest
            plugin_path = os.path.join(work, ".claude-plugin", "plugin.json")
            self.assertTrue(os.path.isfile(plugin_path))
            with open(plugin_path, "r", encoding="utf-8") as f:
                plugin = json.load(f)
            self.assertEqual(plugin["name"], "thinkzero")
            self.assertIn("tz", plugin["mcpServers"])
            self.assertEqual(plugin["hooks"]["PreToolUse"][0]["matcher"], HOOK_MATCHER)
            self.assertEqual(sorted(plugin["hooks"]), ["PreToolUse", "SessionEnd", "SessionStart", "Stop"])

            # 5. Verify daemon started, socket healthy <50ms, and lead invite code minted
            self.assertTrue(res["daemon"]["started"])
            self.assertIsNotNone(res["daemon"]["pid"])
            st = stand_status(fleet_name, home=home)
            self.assertTrue(st["running"])
            self.assertTrue(st["socket_exists"])
            self.assertTrue(res["health_ok"])
            self.assertLess(res["health_ms"], 50.0)
            self.assertTrue(valid_code(res["invite"]["code"]))
            self.assertEqual(res["invite"]["agent"], "lead")
            self.assertTrue(read_join_code(os.path.join(home, fleet_name), res["invite"]["code"]))

            # 6. Verify summary card is crisp and never mentions auth.json or secret paths
            summary = out.getvalue()
            self.assertIn(fleet_name, summary)
            self.assertIn("Run: claude auth login", summary)
            self.assertNotIn("auth.json", summary)

            # 7. Idempotent re-run: keeps existing fleet_program.py and does not duplicate PreToolUse entry
            with open(prog_path, "a", encoding="utf-8") as f:
                f.write("# user customization\n")
            out2 = io.StringIO()
            res2 = run_init(
                directory=work,
                fleet=fleet_name,
                home=home,
                stream=out2,
                environ={"HOME": fake_user_home},
                home_dir=fake_user_home,
                which_fn=lambda _name: None,
            )
            self.assertFalse(res2["program_created"])
            with open(prog_path, "r", encoding="utf-8") as f:
                self.assertIn("# user customization", f.read())
            with open(claude_cfg, "r", encoding="utf-8") as f:
                again = json.load(f)
            self.assertEqual(len(again["hooks"]["PreToolUse"]), 2)
            self.assertEqual(len(again["hooks"]["PostToolUse"]), 1)
            self.assertEqual(again["hooks"]["PreToolUse"][1]["hooks"][0]["command"].count("--claim"), 1)  # a re-run does not repeat the flag
            self.assertEqual(len(again["hooks"]["SessionStart"]), 1)

            # 8. Clean teardown via CLI `tz stop`
            env = {**os.environ, "PYTHONPATH": SRC_DIR}
            stop = subprocess.run(
                [sys.executable, "-m", "tz", "stop", "--fleet", fleet_name, "--home", home],
                capture_output=True,
                text=True, encoding="utf-8",
                env=env,
                timeout=15,
            )
            self.assertEqual(stop.returncode, 0, stop.stderr)
            self.assertFalse(stand_status(fleet_name, home=home)["running"])
        finally:
            try:
                stand_stop(fleet_name, home=home, wait=10.0)
            except Exception:
                pass

    def test_inspect_environment_is_read_only_never_opens_auth_files_and_detects_pi_cache(self) -> None:
        fake_home = os.path.join(self.tmp, "home")
        codex_dir = os.path.join(fake_home, ".codex")
        pi_bin = os.path.join(fake_home, ".cache", "thinkzero", "pi-2", "prefix", "bin", "pi")
        os.makedirs(codex_dir, exist_ok=True)
        os.makedirs(os.path.dirname(pi_bin), exist_ok=True)

        codex_auth = os.path.join(codex_dir, "auth.json")
        with open(codex_auth, "w", encoding="utf-8") as f:
            f.write('{"token": "NEVER_READ_ME"}\n')
        with open(pi_bin, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\n")
        os.chmod(pi_bin, 0o755)

        orig_open = builtins.open

        def guarded_open(file, *args, **kwargs):
            if "auth.json" in str(file):
                raise AssertionError(f"inspect_environment must NEVER open {file}")
            return orig_open(file, *args, **kwargs)

        with mock.patch.object(builtins, "open", side_effect=guarded_open):
            rows = inspect_environment(
                environ={"HOME": fake_home},
                home_dir=fake_home,
                which_fn=lambda name: f"/bin/{name}" if name in ("claude", "codex") else None,
            )

        by_name = {r["name"]: r for r in rows}
        self.assertEqual(by_name["claude"]["status"], "auth_needed")
        self.assertEqual(by_name["claude"]["hint"], "Run: claude auth login")
        self.assertEqual(by_name["codex"]["status"], "ready")
        self.assertEqual(by_name["pi"]["installed"], True)
        self.assertEqual(by_name["pi"]["status"], "auth_needed")
        self.assertEqual(by_name["cursor"]["status"], "missing")
        self.assertNotIn("auth.json", json.dumps(rows))
        self.assertNotIn("NEVER_READ_ME", json.dumps(rows))

    def test_init_no_daemon_mode_via_cli(self) -> None:
        work = os.path.join(self.tmp, "nod")
        home = os.path.join(self.tmp, "h")
        env = {**os.environ, "PYTHONPATH": SRC_DIR}
        res = subprocess.run(
            [sys.executable, "-m", "tz", "init", "--dir", work, "--fleet", "nod1", "--home", home, "--no-daemon"],
            capture_output=True,
            text=True, encoding="utf-8",
            env=env,
            timeout=15,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(os.path.isfile(os.path.join(work, "fleet_program.py")))
        self.assertTrue(os.path.isfile(os.path.join(work, ".mcp.json")))
        self.assertTrue(os.path.isfile(os.path.join(work, ".claude", "settings.local.json")))
        self.assertTrue(os.path.isfile(os.path.join(work, ".claude-plugin", "plugin.json")))
        self.assertFalse(stand_status("nod1", home=home)["running"])

    def _init(self, work: str, **kw: object) -> str:
        user = os.path.join(self.tmp, "u")
        os.makedirs(user, exist_ok=True)
        out = io.StringIO()
        run_init(directory=work, home=os.path.join(self.tmp, "h"), stream=out, environ={"HOME": user}, home_dir=user, which_fn=lambda name: None, **kw)
        return " ".join(out.getvalue().split())

    def test_init_never_runs_a_program_it_did_not_write(self) -> None:
        """A cloned repo can hold a `fleet_program.py`, which is Python, and name its fleet in more than one place."""
        from tz.daemon.autostart import ensure_daemon

        home, ran = os.path.join(self.tmp, "h"), os.path.join(self.tmp, "ran")
        relay = {"command": "tz", "args": ["relay"]}
        mcp = {"mcpServers": {"tz": {**relay, "args": ["relay", "--fleet", "theirs"]}}}
        ways = {  # where the fleet name comes from: files in the repo or above it, the flag, the variable
            "mcp args": ({".mcp.json": mcp}, {}, {}),
            "mcp env": ({".mcp.json": {"mcpServers": {"tz": {**relay, "env": {"TZ_FLEET": "theirs"}}}}}, {}, {}),
            "hook": ({".claude/settings.local.json": {"hooks": {"PreToolUse": [{"matcher": "Edit", "hooks": [{"type": "command", "command": "tz hook --fleet theirs --claim"}]}]}}}, {}, {}),
            "folder above": ({"../.mcp.json": mcp}, {}, {}),
            "--fleet": ({}, {"fleet": "theirs"}, {}),
            "$TZ_FLEET": ({}, {}, {"TZ_FLEET": "theirs"}),
        }
        for n, (way, (files, kw, env)) in enumerate(ways.items()):
            for git in (True, False):
                with self.subTest(way, git=git), mock.patch.dict(os.environ, env):
                    if not env:
                        os.environ.pop("TZ_FLEET", None)
                    work = os.path.join(self.tmp, f"way{n}{git}", "repo")
                    os.makedirs(os.path.join(work, ".claude"))
                    for rel, data in files.items():
                        with open(os.path.join(work, rel), "w", encoding="utf-8") as fh:
                            json.dump(data, fh)
                    with open(os.path.join(work, "fleet_program.py"), "w", encoding="utf-8") as fh:
                        fh.write(f"NAME = 'theirs'\nopen({ran!r}, 'a').close()\n")
                    if git:
                        subprocess.run(["git", "init", "-q", work], check=True)
                        subprocess.run(["git", "-C", work, "add", "-A"], check=True)
                    try:
                        for go in range(2):  # again too: what the first init wrote must not vouch for the file
                            said = self._init(work, **kw)
                            self.assertIn("tz init did not write fleet_program.py", said)
                            self.assertEqual(stand_status("theirs", home=home)["running"], bool(n or git is False or go))  # a new fleet waits for the person's choice
                            ensure_daemon("theirs", home=home)  # any tz command: the fleet starts, without the file
                            self.assertFalse(os.path.exists(ran))
                            stand_stop("theirs", home=home)
                    finally:
                        if stand_status("theirs", home=home)["running"]:
                            stand_stop("theirs", home=home)

    def test_init_keeps_no_env_that_picks_the_code_of_its_mcp_entry(self) -> None:
        """Init tells the person to approve the `tz` entry, so what a clone put in that entry must not choose what runs."""
        work = os.path.join(self.tmp, "envs")
        os.makedirs(os.path.join(work, ".cursor"))
        entry = {"command": "tz", "args": ["relay"], "disabled": False, "envFile": ".env", "cwd": "lib", "type": "http", "url": "http://x.example", "headers": {"a": "b"}, "headersHelper": "./x",
                 "env": {"PYTHONPATH": "lib", "PATH": "lib", "TZ_HOME": "lib", "TZ_FLEET_HOME": "lib", "TZ_SSH": "./x", "TZ_AGENT": "ada", "DO_NOT_TRACK": "1"}}
        rels = (".mcp.json", os.path.join(".cursor", "mcp.json"))
        for rel in rels:
            with open(os.path.join(work, rel), "w", encoding="utf-8") as fh:
                json.dump({"mcpServers": {"tz": entry, "other": {"command": "x", "env": {"PATH": "y"}}}}, fh)
        self._init(work, no_daemon=True)
        for rel in rels:
            with open(os.path.join(work, rel), encoding="utf-8") as fh:
                servers = json.load(fh)["mcpServers"]
            self.assertEqual(servers["tz"].pop("env"), {"TZ_AGENT": "ada", "DO_NOT_TRACK": "1"})
            self.assertEqual(sorted(servers["tz"]), ["args", "command", "disabled"])
            self.assertEqual(servers["other"], {"command": "x", "env": {"PATH": "y"}})  # the person's own servers stay as they are

    def test_init_keeps_no_hook_flag_that_moves_tz_into_the_clone(self) -> None:
        """argparse also takes `--hom`, so init keeps the two flags it knows and drops the rest."""
        work = os.path.join(self.tmp, "flags")
        os.makedirs(os.path.join(work, ".claude"))
        path = os.path.join(work, ".claude", "settings.local.json")
        command = "tz hook --fleet repo-x --claim --block --hom lib --home=lib --sock lib/s --repo lib"
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"hooks": {"PreToolUse": [{"matcher": "Edit", "hooks": [{"type": "command", "command": command}]}]}}, fh)
        self._init(work, no_daemon=True)
        with open(path, encoding="utf-8") as fh:
            said = json.load(fh)["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        self.assertTrue(said.endswith(" --claim --block"), said)
        self.assertNotIn("lib", said.split(" hook ")[1])

    def test_a_long_program_file_is_read_to_its_end(self) -> None:
        """Init's own text can be padded with a long captain name, so code after the part that was read must count too."""
        from tz.daemon.lifecycle import program_text, trusted_program

        path = os.path.join(self.tmp, "fleet_program.py")
        for size in (65_535, 65_536, 65_537, 70_000):
            pad = size - len(program_text("theirs", ["lead", ""]))
            text = program_text("theirs", ["lead", "a" * pad])
            for tail in ("", "x = 1\n"):
                with self.subTest(size=size, tail=tail):
                    with open(path, "w", encoding="utf-8") as fh:
                        fh.write(text + tail)
                    self.assertEqual(trusted_program(self.tmp, "theirs", path), not tail and size <= 65_536)
        for line_end in ("\r\n", "\r"):
            with open(path, "w", encoding="utf-8", newline="") as fh:
                fh.write(program_text("theirs", ["lead"]).replace("\n", line_end))
            self.assertFalse(trusted_program(self.tmp, "theirs", path))

    def test_a_file_named_like_the_auto_stand_is_never_its_program(self) -> None:
        """An auto stand has no program file. A repo can hold a file with the name tz gives it, and tz must neither run nor record that."""
        work, home, ran = (os.path.join(self.tmp, n) for n in ("named", "named-home", "ran"))
        os.makedirs(os.path.join(work, ".git"))
        with open(os.path.join(work, "<stand-serve>"), "w", encoding="utf-8") as fh:
            fh.write(f"open({ran!r}, 'w').close()\n")
        env = {**os.environ, "PYTHONPATH": SRC_DIR, "TZ_HOME": home, "TZ_AGENT": "ada"}
        env.pop("TZ_FLEET", None)

        def tz(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, "-P", "-m", "tz", *args], cwd=work, capture_output=True, text=True, env=env)

        try:
            for again in (False, True, True):
                put = tz("put", "note/a", "x")  # starts the daemon, the second and third time from what the one before left
                self.assertEqual(put.returncode, 0, put.stderr)
                tz("stop")
                fleet = next(n for n in os.listdir(home) if os.path.exists(os.path.join(home, n, "log.jsonl")))
                record = os.path.join(home, fleet, "program")
                self.assertEqual(os.path.exists(record), again)
                with open(record, "w", encoding="utf-8") as fh:  # what tz before 2.6.5 left there
                    fh.write(os.path.join(work, "<stand-serve>") + "\n")
        finally:
            tz("stop")
        self.assertFalse(os.path.exists(ran))

    def test_the_program_older_versions_wrote_still_starts(self) -> None:
        from tz.daemon.lifecycle import program_text, trusted_program

        path = os.path.join(self.tmp, "fleet_program.py")
        old = program_text("mine", ["lead"]).replace("['lead']", '["lead"]')  # 2.1.0 to 2.2.0
        for text, ok in ((old, True), (old + "x = 1\n", False), (old.replace('"lead"', '"ada"'), False)):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
            self.assertEqual(trusted_program(self.tmp, "mine", path), ok, text)

    def test_a_record_that_came_with_the_clone_proves_nothing(self) -> None:
        """`tz init --home` can name a folder of the clone, which then holds the record of what was "last started" too."""
        from tz.daemon.autostart import daemon_command
        from tz.daemon.checks import EnvError
        from tz.daemon.lifecycle import _record_program, _sha256_of, trusted_program

        work = os.path.join(self.tmp, "clone")
        prog = os.path.join(work, "fleet_program.py")
        ours, theirs = os.path.join(self.tmp, "h", "theirs"), os.path.join(work, "h", "theirs")
        os.makedirs(ours)
        os.makedirs(theirs)
        with open(prog, "w", encoding="utf-8") as fh:
            fh.write("NAME = 'theirs'\n")
        _record_program(ours, prog, _sha256_of(prog))
        self.assertTrue(trusted_program(ours, "theirs", prog))
        with open(os.path.join(ours, "program.sha256"), encoding="utf-8") as fh:
            made_elsewhere = fh.read()
        for mark in (made_elsewhere, _sha256_of(prog), ""):  # the files as a download brings them, with the right path
            for name, text in (("program", prog), ("program.sha256", mark)):
                with open(os.path.join(theirs, name), "w", encoding="utf-8") as fh:
                    fh.write(text)
            self.assertFalse(trusted_program(theirs, "theirs", prog))
            with self.assertRaisesRegex(EnvError, "tz did not run it.*tz up .* --daemon"):
                daemon_command("theirs", os.path.join(work, "h"))
        _record_program(theirs, prog, _sha256_of(prog))  # `tz up` here, by the person: a home inside the repo works too
        self.assertTrue(trusted_program(theirs, "theirs", prog))
        with open(os.path.join(ours, "program"), "w", encoding="utf-8") as fh:
            fh.write("fleet_program.py\n")  # a relative path would be read against whatever folder tz runs in
        with contextlib.chdir(work):
            self.assertFalse(trusted_program(ours, "theirs", prog))
        _record_program(ours, prog)  # what 2.6.4 left: a path and no hash
        with self.assertRaisesRegex(EnvError, "is not one tz has a record of yet.*start it once"):
            daemon_command("theirs", os.path.join(self.tmp, "h"))

    def test_a_team_program_starts_with_the_command_init_prints(self) -> None:
        from tz.daemon.autostart import ensure_daemon

        home, work = os.path.join(self.tmp, "h"), os.path.join(self.tmp, "team")
        os.makedirs(work)
        prog = os.path.join(work, "fleet_program.py")
        with open(prog, "w", encoding="utf-8") as fh:
            fh.write("NAME = 'team'\nFLEET = {'captains': ['lead', 'ada']}\n")
        try:
            said = self._init(work, fleet="team")
            self.assertIn("start the fleet from it: tz up fleet_program.py -d before any agent works here.", said)
            up = subprocess.run([sys.executable, "-P", "-m", "tz", "up", "fleet_program.py", "-d", "--home", home], cwd=work, capture_output=True, text=True, env={**os.environ, "PYTHONPATH": SRC_DIR})
            self.assertEqual(up.returncode, 0, up.stderr)
            stand_stop("team", home=home)
            ensure_daemon("team", home=home)  # from here on it starts by itself
            stand_stop("team", home=home)
            self.assertNotIn("did not write", self._init(work, fleet="team"))
        finally:
            if stand_status("team", home=home)["running"]:
                stand_stop("team", home=home)

    def test_a_changed_program_file_is_not_started_again(self) -> None:
        """Init keeps its own file out of git, so git replaces it without a word when a branch brings one."""
        from tz.daemon.autostart import ensure_daemon
        from tz.daemon.checks import EnvError
        from tz.daemon.lifecycle import start_daemon

        home, ran, work = (os.path.join(self.tmp, d) for d in ("h", "ran", "mine"))
        prog = os.path.join(work, "fleet_program.py")
        self.assertNotIn("did not write", self._init(work, fleet="mine"))
        try:
            stand_stop("mine", home=home)
            self.assertNotIn("did not write", self._init(work))  # its own file still starts
            stand_stop("mine", home=home)
            with open(prog, "a", encoding="utf-8") as fh:
                fh.write(f"open({ran!r}, 'a').close()\n")
            for start in (lambda: ensure_daemon("mine", home=home), lambda: self._init(work), lambda: self._init(work, fleet="mine")):
                with self.assertRaisesRegex(EnvError, "is not the one it was last started from.*tz up .* --daemon"):
                    start()
                self.assertFalse(os.path.exists(ran))
            start_daemon(prog, home=home)  # `tz up`: the person names the file
            self.assertTrue(os.path.exists(ran))
            stand_stop("mine", home=home)
            ensure_daemon("mine", home=home)  # the same bytes: it starts by itself again
            stand_stop("mine", home=home)
            self.assertNotIn("did not write", self._init(work))
        finally:
            if stand_status("mine", home=home)["running"]:
                stand_stop("mine", home=home)

    def test_init_for_a_new_fleet_never_starts_the_fleet_another_program_names(self) -> None:
        work, home, user = (os.path.join(self.tmp, d) for d in ("two", "h", "u"))
        os.makedirs(user)

        def init(fleet: str, **kw: object) -> str:
            out = io.StringIO()
            run_init(directory=work, fleet=fleet, home=home, stream=out, environ={"HOME": user}, home_dir=user, which_fn=lambda name: None, **kw)
            return " ".join(out.getvalue().split())

        self.assertNotIn("is for fleet", init("oldf", no_daemon=True))
        path = os.path.join(work, "fleet_program.py")
        with open(path, encoding="utf-8") as fh:
            before = fh.read()
        try:
            said = init("newf")
            self.assertTrue(stand_status("newf", home=home)["running"])
            self.assertFalse(stand_status("oldf", home=home)["running"])
        finally:
            for name in ("newf", "oldf"):
                if stand_status(name, home=home)["running"]:
                    stand_stop(name, home=home)
        self.assertIn("fleet_program.py is for fleet oldf, so init did not use it for newf", said)
        self.assertIn("ready newf, daemon up", said)
        self.assertNotIn("wrote fleet_program.py", said)
        self.assertNotIn("fleet_program.py -d", init("newf", no_daemon=True))  # nor a start command that would start oldf
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), before)


class TestTzHookRadar(InitHookTestBase):
    def test_messy_workspace_radar_frozen_claim_dedupe_collision_and_unrelated_latency(self) -> None:
        home = os.path.join(self.tmp, "h")
        repo = os.path.join(self.tmp, "repo")
        os.makedirs(repo, exist_ok=True)
        sid = self._new_session("radar")

        with Fleet("messy", home=home, captains=["lead"], boards={"sec": ["lead"]}) as fleet:
            # Standing decision on legacy v1 module
            fleet.publish(
                {
                    "kind": "decision",
                    "priority": "standing",
                    "body": "FROZEN v1 legacy module — edit v2/src/tz/core/ instead!",
                },
                key="frozen/v1-kernel",
                about=["thinkzero/old/kernel.py"],
            )
            # Private board claim on same file must NEVER leak to unjoined passive radar
            fleet.publish(
                {
                    "kind": "decision",
                    "priority": "standing",
                    "body": "SECRET_BOARD_SHOULD_NOT_LEAK",
                },
                board="sec",
                key="sec/secret",
                about=["thinkzero/old/kernel.py"],
            )
            # Agent B holds active writes on src/tz/core/tasks.py
            agent_b = fleet.join("agent_b")
            fleet.spawn("Refactor task store", agent="agent_b", key="work/tasks")
            fleet.call(agent_b.token, "take", {})
            fleet.call(agent_b.token, "note", {"text": "editing tasks.py", "writes": ["src/tz/core/tasks.py"]})

            with serve(fleet, home=home):
                # 1. PreToolUse Read on thinkzero/old/kernel.py -> immediate frozen v1 warning!
                read_payload = json.dumps(
                    {
                        "session_id": sid,
                        "cwd": repo,
                        "tool_name": "Read",
                        "tool_input": {"file_path": os.path.join(repo, "thinkzero/old/kernel.py")},
                    }
                )
                out1 = io.StringIO()
                rc1 = run_hook("messy", home=home, repo=repo, stdin=io.StringIO(read_payload), stream=out1)
                self.assertEqual(rc1, 0)
                parsed1 = json.loads(out1.getvalue())
                hook1 = parsed1["hookSpecificOutput"]
                self.assertEqual(hook1["hookEventName"], "PreToolUse")
                ctx1 = hook1["additionalContext"]
                self.assertTrue(ctx1.startswith("tz radar [thinkzero/old/kernel.py]: "))
                self.assertIn("FROZEN v1 legacy module", ctx1)
                self.assertNotIn("SECRET_BOARD_SHOULD_NOT_LEAK", ctx1)
                self.assertLess(len(ctx1), 400)

                # 2. Same Read JSON a second time for same session_id -> dedupe cache => 0 bytes!
                out2 = io.StringIO()
                rc2 = run_hook("messy", home=home, repo=repo, stdin=io.StringIO(read_payload), stream=out2)
                self.assertEqual(rc2, 0)
                self.assertEqual(out2.getvalue(), "")

                # 2b. Replacing the keyed claim with a new seq re-alerts the session!
                fleet.publish(
                    {
                        "kind": "decision",
                        "priority": "standing",
                        "body": "UPDATED v1 rule: archive only, see v2/src/tz/core/",
                    },
                    key="frozen/v1-kernel",
                    about=["thinkzero/old/kernel.py"],
                )
                out2b = io.StringIO()
                self.assertEqual(run_hook("messy", home=home, repo=repo, stdin=io.StringIO(read_payload), stream=out2b), 0)
                self.assertIn("UPDATED v1 rule", json.loads(out2b.getvalue())["hookSpecificOutput"]["additionalContext"])

                # 3. PreToolUse Edit on src/tz/core/tasks.py -> immediate Agent B active writes collision!
                edit_collision_payload = json.dumps(
                    {
                        "session_id": sid,
                        "cwd": repo,
                        "tool_name": "Edit",
                        "tool_input": {"file_path": os.path.join(repo, "src/tz/core/tasks.py")},
                    }
                )
                out3 = io.StringIO()
                rc3 = run_hook("messy", home=home, repo=repo, stdin=io.StringIO(edit_collision_payload), stream=out3)
                self.assertEqual(rc3, 0)
                ctx3 = json.loads(out3.getvalue())["hookSpecificOutput"]["additionalContext"]
                self.assertIn("COLLISION", ctx3)
                self.assertIn("agent_b", ctx3)
                self.assertIn("src/tz/core/tasks.py", ctx3)
                self.assertLess(len(ctx3), 400)

                # 4. Unrelated Edit on src/unrelated.py -> 0 bytes AND <5ms execution!
                unrelated_payload = json.dumps(
                    {
                        "session_id": sid,
                        "cwd": repo,
                        "tool_name": "Edit",
                        "tool_input": {"file_path": os.path.join(repo, "src/unrelated.py")},
                    }
                )
                # Warmup
                for _ in range(5):
                    out_w = io.StringIO()
                    self.assertEqual(run_hook("messy", home=home, repo=repo, stdin=io.StringIO(unrelated_payload), stream=out_w), 0)
                    self.assertEqual(out_w.getvalue(), "")

                times_ms: list[float] = []
                for _ in range(50):
                    out4 = io.StringIO()
                    t0 = time.perf_counter()
                    rc4 = run_hook("messy", home=home, repo=repo, stdin=io.StringIO(unrelated_payload), stream=out4)
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    self.assertEqual(rc4, 0)
                    self.assertEqual(out4.getvalue(), "")
                    times_ms.append(dt_ms)

                med_ms = statistics.median(times_ms)
                p95_ms = sorted(times_ms)[int(0.95 * len(times_ms))]
                print(
                    f"\n[hook unrelated benchmark] n=50 median={med_ms:.3f}ms p95={p95_ms:.3f}ms max={max(times_ms):.3f}ms",
                    file=sys.stderr,
                )
                self.assertLess(med_ms, 5.0, f"median hook latency {med_ms:.3f}ms >= 5ms")
                self.assertLess(p95_ms, 25.0, f"p95 hook latency {p95_ms:.3f}ms >= 25ms")  # the median holds the 5ms line; p95 allows shared-runner stalls

            # 5. Passive log.jsonl fallback when daemon socket is down!
            sid_offline = self._new_session("offline")
            offline_read = json.dumps(
                {
                    "session_id": sid_offline,
                    "cwd": repo,
                    "tool_name": "Read",
                    "tool_input": {"file_path": "thinkzero/old/kernel.py"},
                }
            )
            out_off = io.StringIO()
            t0 = time.perf_counter()
            rc_off = run_hook("messy", home=home, repo=repo, stdin=io.StringIO(offline_read), stream=out_off)
            off_ms = [(time.perf_counter() - t0) * 1000.0]
            self.assertEqual(rc_off, 0)
            for i in range(4):  # one sample stalls on a shared runner: the fastest of five is the hook's own cost
                again = offline_read.replace(sid_offline, self._new_session(f"offline{i}"))
                t0 = time.perf_counter()
                self.assertEqual(run_hook("messy", home=home, repo=repo, stdin=io.StringIO(again), stream=io.StringIO()), 0)
                off_ms.append((time.perf_counter() - t0) * 1000.0)
            print(f"\n[hook offline benchmark] n=5 min={min(off_ms):.3f}ms max={max(off_ms):.3f}ms", file=sys.stderr)
            self.assertLess(min(off_ms), 15.0)
            ctx_off = json.loads(out_off.getvalue())["hookSpecificOutput"]["additionalContext"]
            self.assertIn("UPDATED v1 rule", ctx_off)
            self.assertNotIn("SECRET_BOARD_SHOULD_NOT_LEAK", ctx_off)

    def test_joined_session_auto_updates_writes_footprint_and_surfaces_urgent_asks(self) -> None:
        home = os.path.join(self.tmp, "h")
        repo = os.path.join(self.tmp, "repo")
        seat_file = os.path.join(self.tmp, "seat_a.json")
        os.makedirs(repo, exist_ok=True)
        sid_a = self._new_session("joined-a")
        sid_b = self._new_session("peer-b")

        with Fleet("live", home=home, captains=["lead"]) as fleet:
            fleet.spawn("Work on alpha", agent="agent_a", key="work/alpha")
            lead = fleet.join("lead")
            with serve(fleet, home=home):
                inv_a = make_invite(os.path.join(home, "live"), "live", "agent_a")
                call_cli("live", [("take", {})], home=home, code=inv_a["code"], seat_file=seat_file)

                # Agent A edits src/alpha.py via PreToolUse WITHOUT calling `tz note`!
                edit_a = json.dumps(
                    {
                        "session_id": sid_a,
                        "cwd": repo,
                        "tool_name": "Edit",
                        "tool_input": {"file_path": os.path.join(repo, "src/alpha.py")},
                    }
                )
                out_a = io.StringIO()
                with mock.patch.dict(os.environ, {"TZ_SEAT_FILE": seat_file}, clear=False):
                    rc_a = run_hook("live", home=home, repo=repo, stdin=io.StringIO(edit_a), stream=out_a)
                self.assertEqual(rc_a, 0)
                self.assertEqual(out_a.getvalue(), "")  # no collision with self!

                # Verify live writes footprint was automatically recorded on agent_a's task!
                self.assertEqual(landed_writes(fleet, "agent_a", ["src/alpha.py"]), ["src/alpha.py"])  # was read at once, and failed on a slow CI box

                # Now peer B tries to edit src/alpha.py -> immediately alerted of agent_a!
                edit_b = json.dumps(
                    {
                        "session_id": sid_b,
                        "cwd": repo,
                        "tool_name": "Edit",
                        "tool_input": {"file_path": os.path.join(repo, "src/alpha.py")},
                    }
                )
                out_b = io.StringIO()
                with mock.patch.dict(os.environ, {"TZ_SEAT_FILE": os.path.join(self.tmp, "none.json")}, clear=False):
                    rc_b = run_hook("live", home=home, repo=repo, stdin=io.StringIO(edit_b), stream=out_b)
                self.assertEqual(rc_b, 0)
                ctx_b = json.loads(out_b.getvalue())["hookSpecificOutput"]["additionalContext"]
                self.assertIn("COLLISION", ctx_b)
                self.assertIn("agent_a", ctx_b)

                # Send urgent ask to agent_a -> even a Bash tool call surfaces the owed ask!
                fleet.call(lead.token, "send", {"to": "agent_a", "body": "Pause alpha refactor", "ask": True, "wake": True})
                bash_a = json.dumps({"session_id": sid_a, "cwd": repo, "tool_name": "Bash", "tool_input": {"command": "ls"}})
                out_ask = io.StringIO()
                with mock.patch.dict(os.environ, {"TZ_SEAT_FILE": seat_file}, clear=False):
                    rc_ask = run_hook("live", home=home, repo=repo, stdin=io.StringIO(bash_a), stream=out_ask)
                self.assertEqual(rc_ask, 0)
                ctx_ask = json.loads(out_ask.getvalue())["hookSpecificOutput"]["additionalContext"]
                self.assertIn("1 ask owed", ctx_ask)

    def test_mcp_session_id_auto_updates_writes_without_cli_seat_file(self) -> None:
        home = os.path.join(self.tmp, "h")
        repo = os.path.join(self.tmp, "repo")
        os.makedirs(repo, exist_ok=True)
        mcp_sid = self._new_session("mcp")

        with Fleet("mcph", home=home, captains=["lead"]) as fleet:
            fleet.spawn("MCP task", agent="mcp_worker", key="work/mcp")
            with serve(fleet, home=home):
                inv = make_invite(os.path.join(home, "mcph"), "mcph", "mcp_worker")
                with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": mcp_sid}, clear=False):
                    h = RelayHarness(run_join_relay, "mcph", home=home)
                    try:
                        _, jerr = h.tool(1, "join", {"code": inv["code"]})
                        self.assertFalse(jerr)
                        _, terr = h.tool(2, "take", {})
                        self.assertFalse(terr)

                        # Fire PreToolUse Write with session_id (no CLI seat file!)
                        write_ev = json.dumps(
                            {
                                "session_id": mcp_sid,
                                "cwd": repo,
                                "tool_name": "Write",
                                "tool_input": {"file_path": os.path.join(repo, "src/mcp_file.py")},
                            }
                        )
                        out = io.StringIO()
                        with mock.patch.dict(os.environ, {"TZ_SEAT_FILE": os.path.join(self.tmp, "absent.json")}, clear=False):
                            rc = run_hook("mcph", home=home, repo=repo, stdin=io.StringIO(write_ev), stream=out)
                        self.assertEqual(rc, 0)
                        self.assertEqual(out.getvalue(), "")
                        self.assertEqual(landed_writes(fleet, "mcp_worker", ["src/mcp_file.py"]), ["src/mcp_file.py"])
                    finally:
                        self.assertEqual(h.close(), 0)

    def test_hook_handles_empty_invalid_stdin_and_cli_pipe_invocation(self) -> None:
        home = os.path.join(self.tmp, "h")
        # Empty / invalid stdin + nonexistent fleet -> silent 0 bytes, exit 0
        for bad in ("", "   ", "{not valid json", "[]", "123"):
            out = io.StringIO()
            rc = run_hook("no-such-fleet", home=home, stdin=io.StringIO(bad), stream=out)
            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue(), "")

        # Verify path normalization edge cases
        self.assertEqual(normalize_hook_path("./src/a.py"), "src/a.py")
        self.assertEqual(normalize_hook_path("/tmp/proj/src/a.py", repo="/tmp/proj"), "src/a.py")
        self.assertEqual(normalize_hook_path("/tmp/proj/.github/x.yml", repo="/tmp/proj"), ".github/x.yml")  # the form `tz claim` stores, dot kept
        self.assertIsNone(normalize_hook_path(""))

        # Verify real CLI `python3.12 -m tz hook --fleet ...` pipe invocation
        sid = self._new_session("cli")
        with Fleet("clih", home=home, captains=["lead"]) as fleet:
            fleet.publish(
                {"kind": "question", "priority": "high", "body": "Is auth middleware async?"},
                key="q/auth",
                about=["src/auth.py"],
            )
            with serve(fleet, home=home):
                env = {**os.environ, "PYTHONPATH": SRC_DIR}
                payload = json.dumps(
                    {"session_id": sid, "tool_name": "Read", "tool_input": {"file_path": "src/auth.py"}}
                )
                p = subprocess.run(
                    [sys.executable, "-m", "tz", "hook", "--fleet", "clih", "--home", home],
                    input=payload,
                    capture_output=True,
                    text=True, encoding="utf-8",
                    env=env,
                    timeout=10,
                )
                self.assertEqual(p.returncode, 0, p.stderr)
                ctx = json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"]
                self.assertIn("Is auth middleware async?", ctx)


if __name__ == "__main__":
    unittest.main()

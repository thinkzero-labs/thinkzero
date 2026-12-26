"""packages/hermes-plugin against a real tz and a real fleet. Only Hermes' side of the plugin API is stood in for here."""

from __future__ import annotations

import importlib.util
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
PLUGIN = os.path.join(ROOT, "packages", "hermes-plugin")


class Ctx:
    """The parts of Hermes' PluginContext the plugin uses."""

    def __init__(self, cwd: str, **config: object) -> None:
        self.cwd, self.config, self.hooks, self.sent, self.accept, self.child = cwd, config, {}, [], True, False

    def get_config(self, key: str, default: object = None) -> object:
        return self.config.get(key, default)

    def session_cwd(self) -> str:
        return self.cwd

    def in_delegated_child(self) -> bool:
        return self.child

    def fork_origin(self) -> str:
        return ""

    def inject_message(self, content: str, role: str = "user", *, session_key: str | None = None) -> bool:
        self.sent.append((session_key, content))
        return self.accept

    def register_hook(self, name: str, callback: object) -> None:
        self.hooks[name] = callback

    def register_session_env(self, names: list[str], resolver: object) -> None:
        self.env_for = resolver

    def register_skill(self, name: str, path: object, description: str = "") -> None:
        assert os.path.isfile(path), path

    def on_unload(self, callback: object) -> None:
        self.unload = callback


class HermesPluginTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="tzh", dir=tempfile.gettempdir()))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(self.tmp, "bin"))
        subprocess.check_call(["git", "init", "-q", self.repo])
        tz = os.path.join(self.tmp, "bin", "tz")
        with open(tz, "w", encoding="utf-8") as fh:
            fh.write(f'#!/bin/sh\nexec "{sys.executable}" -P -m tz "$@"\n')
        os.chmod(tz, 0o755)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TZ_", "CLAUDE", "CODEX", "CURSOR", "TERM_SESSION"))}
        env |= {"PYTHONPATH": os.path.join(ROOT, "src"), "TZ_HOME": os.path.join(self.tmp, "home"), "PATH": os.path.join(self.tmp, "bin") + os.pathsep + env["PATH"], "TMPDIR": self.tmp}
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(self.tz, "stop")

    def tz(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["tz", *args], cwd=self.repo, env=os.environ | {"TZ_TELEMETRY": "0"} | env, capture_output=True, text=True, timeout=60)

    def load(self, **config: object) -> Ctx:
        spec = importlib.util.spec_from_file_location("tz_hermes_plugin", os.path.join(PLUGIN, "__init__.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        ctx = Ctx(self.repo, **config)
        module.register(ctx)
        self.addCleanup(ctx.unload)
        return ctx

    def edit(self, ctx: Ctx, session: str, path: str = "a.py", **kw: str) -> dict[str, str] | None:
        return ctx.hooks["pre_tool_call"](tool_name="write_file", args={"path": path, "content": "x"}, task_id="t", session_id=session, conversation_id=session, **kw)

    def seat(self, ctx: Ctx, session: str) -> str:
        return self.tz("me", **ctx.env_for(session)).stdout.splitlines()[0].split("/")[1]

    def until(self, check: object, seconds: float = 30) -> None:
        end = time.monotonic() + seconds
        while not check():
            self.assertLess(time.monotonic(), end, "timed out")
            time.sleep(0.1)

    def test_a_second_session_is_blocked_until_the_first_is_over(self) -> None:
        ctx = self.load()
        self.assertIsNone(self.edit(ctx, "one"))  # the repo had no fleet: the first edit starts it and claims
        held = self.edit(ctx, "two")
        self.assertEqual(held["action"], "block")
        self.assertIn(f"a.py is held by {self.seat(ctx, 'one')}", held["message"])
        self.assertIsNone(self.edit(ctx, "one"))
        patch = "*** Begin Patch\n*** Update File: b.py\n@@\n-x\n+y\n*** Update File: a.py\n@@\n-x\n+y\n*** End Patch"
        both = ctx.hooks["pre_tool_call"](tool_name="patch", args={"patch": patch}, session_id="two", conversation_id="two")
        self.assertEqual(both["action"], "block")
        self.assertIsNone(ctx.hooks["pre_tool_call"](tool_name="read_file", args={"path": "a.py"}, session_id="two", conversation_id="two"))
        self.assertEqual(self.tz("done", "a.py", **ctx.env_for("one")).returncode, 0)  # the agent's own shell is the same seat
        self.assertIsNone(self.edit(ctx, "two"))
        self.assertEqual(self.edit(ctx, "one")["action"], "block")
        ctx.cwd = ""  # Hermes has unbound the session by now
        ctx.hooks["on_session_finalize"](session_id="two", platform="local", reason="cli_close")
        ctx.cwd = self.repo
        self.assertIsNone(self.edit(ctx, "one"))

    def test_a_subagent_and_a_compressed_session_keep_the_seat(self) -> None:
        ctx = self.load()
        self.assertIsNone(self.edit(ctx, "one"))
        self.assertIsNone(ctx.hooks["pre_tool_call"](tool_name="write_file", args={"path": "a.py"}, session_id="child", conversation_id="one"))
        self.assertEqual(ctx.env_for("child"), ctx.env_for("one"))
        ctx.hooks["post_compaction"](session_id="two", old_session_id="one", kind="full")
        self.assertEqual(ctx.env_for("two"), ctx.env_for("one"))
        ctx.hooks["on_session_finalize"](session_id="child")
        ctx.hooks["on_session_finalize"](session_id="one", reason="compression")
        self.assertEqual(self.edit(ctx, "other")["action"], "block")  # neither was the end of the conversation
        ctx.child = True
        self.assertIsNone(ctx.hooks["pre_llm_call"](session_id="child", parent_session_id="one"))

    def test_other_ways_to_name_a_file_and_a_second_repo(self) -> None:
        other = os.path.join(self.tmp, "other")
        subprocess.check_call(["git", "init", "-q", other])
        self.addCleanup(subprocess.run, ["tz", "stop"], cwd=other, capture_output=True)
        ctx = self.load()
        self.assertIsNone(self.edit(ctx, "one", os.path.join(other, "b.py")))
        self.assertIn(f"Or wait: cd {shlex.quote(other)} && tz wait --scope b.py\n", self.edit(ctx, "three", os.path.join(other, "b.py"))["message"])
        self.assertTrue(self.edit(ctx, "three", os.path.join(other, "b.py"))["message"].endswith(f": cd {shlex.quote(other)} && tz ...\nYour edit was not made. If it is still not made when you finish, tell your user that, and who holds the file."))
        self.assertIsNone(self.edit(ctx, "one", os.path.join(other, "tz ask log.md")))  # only the two commands get the cd, not a name that reads like one
        said = self.edit(ctx, "three", os.path.join(other, "tz ask log.md"))["message"]
        self.assertTrue(said.startswith("tz: tz ask log.md is held by ") and f"Or wait: cd {shlex.quote(other)} && tz wait --scope 'tz ask log.md'\n" in said, said)
        self.assertIsNone(self.edit(ctx, "one"))
        with mock.patch.dict(os.environ, {"HOME": self.tmp}):
            self.assertEqual(self.edit(ctx, "two", "~/other/b.py")["action"], "block")
        for patch in ("*** Update File: a.py\n@@\n-x\n+y", "***Move File: a.py -> c.py"):
            self.assertEqual(ctx.hooks["pre_tool_call"](tool_name="patch", args={"patch": patch}, session_id="two", conversation_id="two")["action"], "block")
        ctx.hooks["on_session_finalize"](session_id="one")
        self.assertIsNone(self.edit(ctx, "two", os.path.join(other, "b.py")))
        odd = os.path.join(self.repo, "new\nline", "c.py")
        self.assertIsNone(self.edit(ctx, "two", odd))
        self.assertEqual(self.edit(ctx, "three", odd)["action"], "block")

    def test_a_conversation_id_of_its_own_does_not_keep_the_files(self) -> None:
        ctx = self.load()
        edit = lambda session, conversation: ctx.hooks["pre_tool_call"](tool_name="write_file", args={"path": "a.py"}, session_id=session, conversation_id=conversation)
        for turn in (True, False):  # with a turn before the edit, and without
            if turn:
                ctx.hooks["pre_llm_call"](session_id="one")
            self.assertIsNone(edit("one", "chat-1"))
            self.assertIsNone(edit("child", "chat-1"))
            self.assertEqual(edit("two", "chat-2")["action"], "block")
            ctx.hooks["on_session_finalize"](session_id="one")
            self.assertIsNone(edit("two", "chat-2"))
            ctx.hooks["on_session_finalize"](session_id="two")

    def test_two_sessions_do_not_share_the_seat_of_the_shell_that_started_hermes(self) -> None:
        with mock.patch.dict(os.environ, {"TZ_AGENT": "outer"}):
            ctx = self.load()
            self.assertIsNone(self.edit(ctx, "one"))
            self.assertEqual(self.edit(ctx, "two")["action"], "block")
            self.assertEqual(ctx.env_for("one")["TZ_AGENT"], "")

    def test_a_tz_that_is_too_old_is_named_once_and_its_usage_error_refuses_nothing(self) -> None:
        old = os.path.join(self.tmp, "old")
        os.makedirs(old)
        with open(os.path.join(old, "tz"), "w", encoding="utf-8") as fh:
            fh.write('#!/bin/sh\n[ "$2" = -h ] && echo "usage: tz wait [--mail]" && exit\necho "usage: tz hook" >&2\nexit 2\n')
        os.chmod(fh.name, 0o755)
        ctx = self.load()
        with mock.patch.dict(os.environ, {"PATH": old + os.pathsep + os.environ["PATH"]}), self.assertLogs("tz_hermes_plugin", "WARNING") as log:
            self.assertIsNone(self.edit(ctx, "one"))
            self.assertIsNone(self.edit(ctx, "two"))
        self.assertEqual(len(log.output), 1)
        self.assertIn("the installed tz is older than this plugin needs", log.output[0])

    def test_a_failed_join_is_tried_again(self) -> None:
        ctx = self.load()
        plugin = ctx.hooks["pre_tool_call"].__self__
        with mock.patch.object(plugin, "run", return_value=None) as run:
            for _ in range(2):
                self.edit(ctx, "one")
        self.assertEqual([c.args[2] for c in run.call_args_list].count("me"), 2)
        with mock.patch.object(plugin, "run", wraps=plugin.run) as run:
            for _ in range(2):
                self.edit(ctx, "one")
        self.assertEqual([c.args[2] for c in run.call_args_list].count("me"), 1)

    def test_the_brief_is_shown_when_it_says_something_new(self) -> None:
        ctx = self.load()
        turn = lambda: ctx.hooks["pre_llm_call"](session_id="one", is_first_turn=False)
        self.assertIsNone(turn())  # nothing to say
        self.assertEqual(self.tz("claim", "a.py", "rename the field", TZ_AGENT="alice").returncode, 0)
        self.assertIn("alice: rename the field", turn()["context"])
        time.sleep(1.5)  # the ages in the brief have changed
        self.assertIsNone(turn())  # said once
        self.assertNotIn("no agent is named", self.tz("ask", self.seat(ctx, "one"), "which port?", TZ_AGENT="alice").stderr)  # it joined, though it never edited

    def test_mail_wakes_an_idle_session_and_reaches_its_next_turn(self) -> None:
        ctx = self.load()
        self.assertIsNone(self.edit(ctx, "one"))
        ctx.hooks["pre_llm_call"](session_id="one")
        ctx.hooks["on_session_end"](session_id="one", completed=True, interrupted=False)
        self.assertEqual(self.tz("ask", self.seat(ctx, "one"), "which port?", TZ_AGENT="alice").returncode, 0)
        self.until(lambda: ctx.sent)
        self.assertEqual(ctx.sent[0][0], "one")
        self.assertRegex(ctx.sent[0][1], r"^Agent alice, .* not your user, .* which port\?\n.* the terminal tool with the command: tz send alice \"<your answer>\" --re m\d+$")
        self.assertIsNone(ctx.hooks["pre_llm_call"](session_id="one"))  # the mail is that turn's task

    def test_refused_wake_keeps_the_mail_for_the_next_turn(self) -> None:
        ctx = self.load()
        ctx.accept = False  # allow_gateway_injection is off
        self.assertIsNone(self.edit(ctx, "one"))
        ctx.hooks["on_session_end"](session_id="one")
        self.assertEqual(self.tz("ask", self.seat(ctx, "one"), "which port?", TZ_AGENT="alice").returncode, 0)
        self.until(lambda: ctx.sent)
        self.assertIn("which port?", ctx.hooks["pre_llm_call"](session_id="one")["context"])

    def test_wake_off_and_no_tz_are_silent(self) -> None:
        ctx = self.load(wake=False)
        self.assertIsNone(self.edit(ctx, "one"))
        ctx.hooks["on_session_end"](session_id="one")
        self.assertEqual(self.tz("ask", self.seat(ctx, "one"), "which port?", TZ_AGENT="alice").returncode, 0)
        time.sleep(3)
        self.assertEqual(ctx.sent, [])
        with mock.patch.dict(os.environ, {"PATH": "/nonexistent"}), self.assertLogs("tz_hermes_plugin", "WARNING") as log:
            self.assertIsNone(self.edit(ctx, "two"))
            self.assertIsNone(self.edit(ctx, "two"))
        self.assertEqual(len(log.output), 1)

    def test_a_failing_hook_lets_the_edit_through(self) -> None:
        ctx = self.load()
        with mock.patch.object(ctx, "session_cwd", side_effect=FileNotFoundError("the folder is gone")), self.assertLogs("tz_hermes_plugin", "WARNING"):
            self.assertIsNone(self.edit(ctx, "one"))

    def test_a_folder_outside_git_starts_no_fleet_unless_one_is_named(self) -> None:
        plain = os.path.join(self.tmp, "plain")
        os.makedirs(plain)
        ctx = self.load()
        ctx.cwd = plain
        self.assertIsNone(self.edit(ctx, "one"))
        self.assertIsNone(self.edit(ctx, "two"))
        named = self.load(fleet="team")
        self.addCleanup(self.tz, "stop", TZ_FLEET="team")
        named.cwd = plain
        self.assertIsNone(self.edit(named, "one"))
        self.assertEqual(self.edit(named, "two")["action"], "block")


if __name__ == "__main__":
    unittest.main()

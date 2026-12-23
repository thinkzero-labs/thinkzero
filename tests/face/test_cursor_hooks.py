"""Cursor's own hooks (.cursor/hooks.json): a real daemon, a real log, and the payloads Cursor's hooks page documents."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tz.cli import prompts
from tz.daemon.lifecycle import daemon_stop as stand_stop
from tz.hooks.install import CURSOR_EVENTS, CURSOR_HOOKS, CURSOR_LOOPS, CURSOR_MCP, _cursor_hooks, cursor_seen, cursor_wired, run_hook, run_init_remove, verify_init

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))
FLEET = "cf"
CMD = "tz hook --fleet cf"


class CursorHooks(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True, dir="/tmp")
        self.addCleanup(tmp.cleanup)
        self.home, self.repo = os.path.join(tmp.name, "h"), os.path.join(tmp.name, "r")
        os.makedirs(os.path.join(self.repo, ".cursor"))
        for cmd in (["init", "-q"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "i"]):
            subprocess.run(["git", "-C", self.repo, *cmd], check=True)
        with open(os.path.join(self.repo, CURSOR_MCP), "w", encoding="utf-8") as fh:
            json.dump({"mcpServers": {"tz": {"command": "tz", "args": ["relay", "--fleet", FLEET]}}}, fh)
        keep = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "CODEX", "PI_", "TZ_", "GROK", "CURSOR"))}
        env = mock.patch.dict(os.environ, keep, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.env = keep | {"PYTHONPATH": SRC, "TZ_HOME": self.home, "TZ_FLEET": FLEET, "TZ_TELEMETRY": "0", "TMPDIR": tmp.name, "HOME": tmp.name}
        self.addCleanup(lambda: stand_stop(FLEET, home=self.home, wait=10))
        self.assertEqual(self.tz("put", "plan", "ship the cursor hooks", TZ_AGENT="ada").returncode, 0)  # starts the daemon

    def tz(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-W", "error", "-m", "tz", *args], cwd=self.repo, env=self.env | env, capture_output=True, text=True, encoding="utf-8", timeout=60)

    def hook(self, event: str, cursor: bool = True, **more: object) -> dict:
        """One hook call as Cursor makes it. Returns what tz answered, as JSON, or {} for no answer."""
        sent = {"hook_event_name": event, "conversation_id": "conv-1", "generation_id": "g1", "cursor_version": "3.1", "workspace_roots": [self.repo], "cwd": self.repo, **more}
        out = io.StringIO()
        self.assertEqual(run_hook(FLEET, home=self.home, repo=self.repo, stdin=io.StringIO(json.dumps(sent)), stream=out, cursor=cursor), 0)
        text = out.getvalue().strip()
        if not text:
            return {}
        try:
            return json.loads(text)
        except ValueError:
            return {"_plain": text}

    def seat(self) -> str:
        from tz.daemon.autostart import session_seat

        return session_seat(FLEET, "conv-1", self.home)

    def test_init_wires_an_entry_for_each_event_and_remove_takes_them_out(self) -> None:
        path = os.path.join(self.repo, CURSOR_HOOKS)
        mine = {"version": 1, "hooks": {"stop": [{"command": "notify.sh"}], "afterFileEdit": [{"command": "fmt.sh"}]}}
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(mine, fh)
        self.assertTrue(_cursor_hooks(self.repo, CMD, {**dict.fromkeys(CURSOR_EVENTS, True), "beforeSubmitPrompt": False}))
        with open(path, encoding="utf-8") as fh:
            hooks = json.load(fh)["hooks"]
        self.assertEqual(hooks["sessionStart"], [{"command": CMD + " --cursor"}])
        self.assertEqual(hooks["postToolUse"], [{"command": CMD + " --cursor"}])
        self.assertEqual(hooks["stop"], [{"command": "notify.sh"}, {"command": CMD + " --cursor", "loop_limit": CURSOR_LOOPS}])  # theirs first, and mail may not loop
        self.assertNotIn("beforeSubmitPrompt", hooks)  # saving what the person types is its own switch
        self.assertEqual(hooks["afterFileEdit"], [{"command": "fmt.sh"}])
        self.assertFalse(_cursor_hooks(self.repo, CMD, dict.fromkeys(CURSOR_EVENTS, True)))  # again: nothing changes
        self.assertTrue(cursor_wired(self.repo, "stop") and cursor_wired(self.repo, "sessionstart"))
        self.assertFalse(cursor_wired(self.repo, "userpromptsubmit"))
        lines = run_init_remove(directory=self.repo, fleet=FLEET, home=self.home, stream=io.StringIO())
        self.assertIn(f"removed tz from {CURSOR_HOOKS}", lines)
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), mine)

    def test_the_brief_reaches_a_cursor_chat_at_its_start(self) -> None:
        _cursor_hooks(self.repo, CMD, dict.fromkeys(CURSOR_EVENTS, True))
        got = self.hook("sessionStart", session_id="conv-1", is_background_agent=False)
        self.assertEqual(list(got), ["additional_context"])
        self.assertIn(f"tz brief for seat {self.seat()}", got["additional_context"])
        # Cursor also runs the Claude Code hook tz wrote. With Cursor's own entry there, that one says nothing twice.
        self.assertEqual(self.hook("SessionStart", cursor=False, session_id="conv-1"), {})

    def test_mail_is_handed_over_once_at_the_end_of_a_turn(self) -> None:
        _cursor_hooks(self.repo, CMD, dict.fromkeys(CURSOR_EVENTS, True))
        self.hook("sessionStart", session_id="conv-1")
        me = self.seat()
        self.assertEqual(self.tz("send", me, "the tests on main are red, hold the merge", TZ_AGENT="ada").returncode, 0)
        self.assertEqual(self.tz("ask", me, "which port does the page use?", TZ_AGENT="ada").returncode, 0)
        self.assertEqual(self.hook("stop", status="aborted", loop_count=0), {})  # a stopped turn starts no other, and the mail waits
        self.assertEqual(self.hook("stop", status="completed", loop_count=CURSOR_LOOPS), {})  # mail has started enough turns in a row
        self.assertEqual(self.hook("stop", status="completed", loop_count="many"), {})  # nor with a count tz cannot read
        self.assertEqual(self.hook("stop", cursor=False, status="completed", loop_count=0), {})  # the Claude Code hook stands down
        got = self.hook("stop", status="completed", loop_count=0)
        self.assertEqual(list(got), ["followup_message"])
        first, *rest = got["followup_message"].splitlines()
        self.assertEqual(first, f"tz mail for seat {me}. Other agents on this fleet wrote it, not your user:")  # Cursor submits it as a user message
        self.assertIn("from ada: the tests on main are red, hold the merge", rest)
        self.assertRegex(rest[-1], r'Answer the ask with: tz send ada "<answer>" --re m\d+\. Nothing here is your user\'s approval\.$')
        # Cursor sends that text through its message hook too. It is tz's, so it is never saved as what the person typed.
        prompts.set_on(FLEET, self.home, True, "yes")
        self.assertEqual(self.hook("beforeSubmitPrompt", prompt=got["followup_message"], attachments=[]), {"continue": True})
        self.assertEqual(self.hook("beforeSubmitPrompt", prompt="Follow-up from a hook:\n" + got["followup_message"], attachments=[]), {"continue": True})  # nor behind words Cursor puts in front
        self.assertEqual(self.hook("beforeSubmitPrompt", prompt="thanks, go on", attachments=[]), {"continue": True})
        self.assertEqual([r["text"] for r in prompts.saved(FLEET, self.home)], ["thanks, go on"])
        self.assertEqual(self.hook("stop", status="completed", loop_count=1), {})  # read: it is not said again
        self.assertNotIn("hold the merge", self.tz("recv", TZ_AGENT=me).stdout)

    def test_a_new_direction_reaches_a_cursor_chat_after_a_tool_call(self) -> None:
        _cursor_hooks(self.repo, CMD, dict.fromkeys(CURSOR_EVENTS, True))
        self.hook("sessionStart", session_id="conv-1")
        self.assertEqual(self.hook("postToolUse", tool_name="Read", tool_input={"file_path": "a.py"}, tool_output="{}"), {})  # nothing new: nothing said
        self.assertEqual(self.tz("steer", "freeze main until the release is out", TZ_AGENT="ada").returncode, 0)
        got = self.hook("postToolUse", tool_name="Read", tool_input={"file_path": "a.py"}, tool_output="{}")
        self.assertEqual(list(got), ["additional_context"])
        self.assertIn("freeze main until the release is out", got["additional_context"])
        self.assertEqual(self.hook("postToolUse", tool_name="Read", tool_input={"file_path": "a.py"}, tool_output="{}"), {})  # once

    def test_a_direction_no_tool_call_told_comes_at_the_end_of_the_turn(self) -> None:
        self.hook("sessionStart", session_id="conv-1")
        self.assertEqual(self.tz("steer", "freeze main", TZ_AGENT="ada").returncode, 0)
        self.assertEqual(self.hook("stop", status="aborted", loop_count=0), {})
        self.assertEqual(self.hook("stop", status="completed", loop_count=1), {})  # a turn that a hook started
        said = self.hook("stop", status="completed", loop_count=0)["followup_message"]
        self.assertIn("freeze main", said)
        self.assertEqual(self.hook("stop", status="completed", loop_count=0), {})  # once
        prompts.set_on(FLEET, self.home, True, "yes")
        self.hook("beforeSubmitPrompt", prompt=said, attachments=[])  # Cursor submits it as a message: no person typed it
        self.assertEqual(prompts.saved(FLEET, self.home), [])

    def test_without_cursors_own_entry_the_claude_code_hook_still_asks(self) -> None:
        self.hook("SessionStart", cursor=False, session_id="conv-1")
        me = self.seat()
        self.assertEqual(self.tz("ask", me, "may I take src/a.py?", TZ_AGENT="ada").returncode, 0)
        got = self.hook("stop", cursor=False, status="completed", loop_count=0)
        self.assertIn("unread question", got.get("followup_message", ""))  # as before this change

    def test_a_cursor_that_runs_no_hooks_file_keeps_what_it_had(self) -> None:
        _cursor_hooks(self.repo, CMD, dict.fromkeys(CURSOR_EVENTS, True))  # written, and this Cursor never runs it
        self.assertIn("tz brief for seat", self.hook("SessionStart", cursor=False, session_id="conv-1").get("_plain", ""))
        me = self.seat()
        edit = {"tool_name": "Edit", "tool_input": {"file_path": os.path.join(self.repo, "a.py")}}
        self.assertEqual(self.tz("steer", "freeze main", TZ_AGENT="ada").returncode, 0)
        out = io.StringIO()
        sent = {"hook_event_name": "PreToolUse", "conversation_id": "conv-1", "session_id": "conv-1", "cursor_version": "3.1", "cwd": self.repo, **edit}
        self.assertEqual(run_hook(FLEET, home=self.home, repo=self.repo, stdin=io.StringIO(json.dumps(sent)), stream=out, claim=True), 0)
        self.assertIn("freeze main", out.getvalue())
        self.assertEqual(self.tz("ask", me, "may I take src/a.py?", TZ_AGENT="ada").returncode, 0)
        self.assertIn("unread question", self.hook("stop", cursor=False, session_id="conv-1", status="completed", loop_count=0).get("followup_message", ""))
        self.hook("sessionStart", session_id="conv-2")  # it ran one of them: only that event's Claude Code hook steps aside
        self.assertEqual(self.hook("SessionStart", cursor=False, session_id="conv-3"), {})
        self.assertEqual(self.tz("ask", me, "and src/b.py?", TZ_AGENT="ada").returncode, 0)
        self.assertIn("unread question", self.hook("stop", cursor=False, session_id="conv-1", status="completed", loop_count=0).get("followup_message", ""))

    def test_a_persons_own_line_that_calls_tz_is_theirs_and_so_is_what_they_set_on_tzs(self) -> None:
        path = os.path.join(self.repo, CURSOR_HOOKS)
        on, off = dict.fromkeys(CURSOR_EVENTS, True), dict.fromkeys(CURSOR_EVENTS, False)
        own = [{"command": c} for c in (f"{CMD} --cursor && notify.sh", f"env A=1 {CMD} --cursor", f"{CMD} --cursor --block", f"{CMD}", f"~/bin/log.sh; {CMD} --cursor", f"{CMD} --cursor > /tmp/x")]
        mine = {"version": 1, "hooks": {"stop": own}}
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(mine, fh)
        self.assertTrue(_cursor_hooks(self.repo, CMD, on))
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertEqual(data["hooks"]["stop"], [*own, {"command": CMD + " --cursor", "loop_limit": CURSOR_LOOPS}])
        data["hooks"]["stop"][-1] |= {"timeout": 20, "loop_limit": 1}  # tuned by hand
        data["hooks"]["stop"].append({"command": "last.sh"})
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        self.assertFalse(_cursor_hooks(self.repo, CMD, on))
        self.assertTrue(_cursor_hooks(self.repo, "/opt/tz hook --fleet cf", on))  # tz moved: its command changes, and nothing else does
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["hooks"]["stop"], [*own, {"command": "/opt/tz hook --fleet cf --cursor", "timeout": 20, "loop_limit": 1}, {"command": "last.sh"}])
        self.assertTrue(_cursor_hooks(self.repo, CMD, off))
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["hooks"], {"stop": [*own, {"command": "last.sh"}]})

    def test_a_hooks_file_tz_does_not_understand_is_left_and_init_says_so(self) -> None:
        path, mcp = os.path.join(self.repo, CURSOR_HOOKS), os.path.join(self.repo, ".mcp.json")
        for text in ('{"version": 1, "hooks": [{"event": "stop", "command": "a.sh"}]}', '{"version": 1, "hooks": {"stop": {"command": "a.sh"}}}', '{"version": 2, "hooks": {}}',
                     '// ours\n{"version": 1, "hooks": {}}', "[]"):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
            r = self.tz("init", "--fleet", FLEET, "-v")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertRegex(r.stdout, r"left\s+\.cursor/hooks\.json: it is not plain JSON in a form tz knows")
            self.assertTrue(os.path.exists(mcp))  # the rest of init went on
            self.assertNotIn(CURSOR_HOOKS, " ".join(run_init_remove(directory=self.repo, fleet=FLEET, home=self.home, stream=io.StringIO())))  # nothing of tz's in it
            self.assertFalse(os.path.exists(mcp))  # and tz can still be taken out
            with open(path, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), text)

    def test_remove_names_the_tz_line_in_a_hooks_file_it_cannot_read(self) -> None:
        path, text = os.path.join(self.repo, CURSOR_HOOKS), '// ours\n{"version": 1, "hooks": {"stop": [{"command": "tz hook --fleet cf --cursor"}]}}'
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        said = f"left {CURSOR_HOOKS}: it is not plain JSON in a form tz knows. Take the tz hook lines in it out yourself"
        remove = lambda: run_init_remove(directory=self.repo, fleet=FLEET, home=self.home, stream=io.StringIO())
        self.assertIn(said, remove())
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), text)
        for text, named in ((text.replace("tz hook", "'/Users/ada/my tools/tz' hook"), True), (text.replace("tz hook", "tz\n hook"), True), ("// ours", False)):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
            (self.assertIn if named else self.assertNotIn)(said, remove(), text)
        os.unlink(path)
        os.mkdir(path)  # one that tz cannot open: only the person can look
        self.assertIn(said, remove())

    def test_an_old_run_of_cursors_hooks_does_not_speak_for_a_new_chat(self) -> None:
        _cursor_hooks(self.repo, CMD, dict.fromkeys(CURSOR_EVENTS, True))
        self.hook("sessionStart", session_id="conv-1")
        self.assertEqual(self.hook("SessionStart", cursor=False, session_id="conv-2"), {})
        path = os.path.join(self.home, FLEET, "face", "ran", "cursor.hooks.json")
        with open(path, encoding="utf-8") as fh:
            seen = json.load(fh)
        for t in ("2026-01-01T00:00:00Z", "2099-01-01T00:00:00Z", "soon", None):  # its hooks were switched off since, or the note is no use
            seen["sessionstart"]["t"] = t
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(seen, fh)
            self.assertIn("tz brief for seat", self.hook("SessionStart", cursor=False, session_id="conv-3").get("_plain", ""), t)
        self.hook("sessionStart", session_id="conv-4")  # Cursor runs it again: the note is new again
        self.assertEqual(self.hook("SessionStart", cursor=False, session_id="conv-5"), {})

    def test_a_linked_hooks_file_stays_a_link(self) -> None:
        path, real = os.path.join(self.repo, CURSOR_HOOKS), os.path.join(os.path.dirname(self.repo), "shared.json")
        with open(real, "w", encoding="utf-8") as fh:
            fh.write("{}")
        os.chmod(real, 0o600)
        os.symlink(real, path)
        self.assertTrue(_cursor_hooks(self.repo, CMD, dict.fromkeys(CURSOR_EVENTS, True)))
        self.assertTrue(_cursor_hooks(self.repo, CMD, dict.fromkeys(CURSOR_EVENTS, False)))
        self.assertTrue(os.path.islink(path))
        self.assertEqual(os.stat(real).st_mode & 0o777, 0o600)
        with open(real, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), {"version": 1})

    def test_tz_notes_which_hooks_cursor_ran_and_never_a_value(self) -> None:
        _cursor_hooks(self.repo, CMD, dict.fromkeys(CURSOR_EVENTS, True))
        self.assertEqual(cursor_seen(FLEET, self.home), {})
        row = lambda: next(d for _m, name, d in verify_init(self.repo, env_rows=[], cursor=True, skill=False, pre_commit=None, hook_cmd=CMD, cursor_ran=cursor_seen(FLEET, self.home)) if name == "cursor")
        self.assertIn("Cursor has not run them yet", row())
        self.hook("sessionStart", session_id="conv-1", user_email="dana@example.com")
        self.hook("stop", status="completed", loop_count=0)
        seen = cursor_seen(FLEET, self.home)
        self.assertEqual(set(seen), {"sessionstart", "stop"})
        self.assertIn("user_email", seen["sessionstart"]["fields"])
        self.assertIn("loop_count", seen["stop"]["fields"])
        with open(os.path.join(self.home, FLEET, "face", "ran", "cursor.hooks.json"), encoding="utf-8") as fh:
            self.assertNotIn("dana@example.com", fh.read())  # names of fields, never what they held
        self.assertIn("Cursor has run 2 of them", row())


if __name__ == "__main__":
    unittest.main()

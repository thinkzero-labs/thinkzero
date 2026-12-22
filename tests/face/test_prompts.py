"""`tz prompts`: what the person typed, saved on this machine once they said yes."""

from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from tz.cli import prompts
from tz.hooks.install import claude_hooks, run_hook

FLEET = "pf"


class Prompts(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.home, self.repo = os.path.join(tmp.name, "h"), os.path.join(tmp.name, "r")
        os.makedirs(self.repo)
        for cmd in (["init", "-q"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "i"]):
            subprocess.run(["git", "-C", self.repo, *cmd], check=True)
        keep = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "CODEX", "PI_", "TZ_", "GROK", "CURSOR"))}
        env = mock.patch.dict(os.environ, keep, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def say(self, text: str, session: str = "s1", origin: str | None = "human", **more: object) -> None:
        """One message to Claude Code, which notes in its session file who sent it. `more` can make it another harness's."""
        path, pid = os.path.join(self.repo, f"{session}.jsonl"), str(more.pop("prompt_id", f"p{time.time_ns()}"))
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "user", "promptId": pid, **({"origin": {"kind": origin}} if origin else {}), "message": {"content": text}}) + "\n")
        more = more if "source" in more or "turn_id" in more else {"prompt_id": pid, "transcript_path": path, **more}
        payload = {"hook_event_name": "UserPromptSubmit", "session_id": session, "prompt": text, "cwd": self.repo, **more}
        self.assertEqual(run_hook(FLEET, home=self.home, stdin=io.StringIO(json.dumps(payload)), stream=(out := io.StringIO())), 0)
        self.assertEqual(out.getvalue(), "")  # Claude Code would read it into the session

    def texts(self) -> list[str]:
        return [r["text"] for r in prompts.saved(FLEET, self.home)]

    def test_nothing_is_saved_until_yes_and_nothing_after_no(self) -> None:
        self.say("one")
        self.assertFalse(os.path.exists(os.path.join(self.home, FLEET, "prompts")))
        prompts.set_on(FLEET, self.home, True, "yes")
        self.say("two")
        with mock.patch.dict(os.environ, {"TZ_PROMPTS": "0"}):
            self.say("three")
        prompts.set_on(FLEET, self.home, False, "no")
        self.say("four")
        self.assertEqual(self.texts(), ["two"])
        self.assertEqual(prompts.clear(FLEET, self.home), 1)
        self.assertEqual(self.texts(), [])

    def test_a_row_can_be_lined_up_with_the_repo_and_only_the_owner_can_read_it(self) -> None:
        prompts.set_on(FLEET, self.home, True, "yes")
        self.say("first\nsecond line", prompt_id="p1")
        self.say("first\nsecond line", prompt_id="p1")  # delivered twice
        (row,) = prompts.saved(FLEET, self.home)
        head = subprocess.run(["git", "-C", self.repo, "rev-parse", "--short=12", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual((row["session"], row["commit"], row["text"]), ("s1", head, "first\nsecond line"))
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.home, FLEET, "prompts", "saved.jsonl")).st_mode), 0o600)
        self.assertFalse(os.path.exists(os.path.join(self.home, FLEET, "log.jsonl")))  # not the log, which other machines read

    def test_only_what_a_person_typed(self) -> None:
        prompts.set_on(FLEET, self.home, True, "yes")
        self.say("<task-notification>\n<task-id>b1</task-id>")
        self.say("ok wait mail: ada")
        self.say("tz: seat ada has 1 unread question from bob, and they are waiting on the answer.")
        for origin in ("peer", "task-notification", None):  # another session, a background agent, a /loop
            self.say(f"origin {origin}", origin=origin)
        with mock.patch.object(prompts, "_WAIT_S", 0.0):
            self.say("no session file", transcript_path=os.path.join(self.repo, "none.jsonl"))
            self.say("Cursor and Grok Build", transcript_path=None)
        self.say("from a helper", agent_id="a1")
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}):
            self.say("from claude -p")
        self.say("from an extension", source="extension")
        for source in ("exec", {"subagent": "review"}, "cli"):
            path = os.path.join(self.repo, "rollout.jsonl")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"payload": {"source": source}}) + "\n")
            self.say(f"codex {source}", turn_id="t", transcript_path=path)
        self.say("codex unknown", turn_id="t", transcript_path=path + "x")
        self.say('<pasted_content id="1">\nlog\n</pasted_content id="1">\nwhy?')
        self.assertEqual([t[:9] for t in self.texts()], ["codex cli", "<pasted_c"])

    def test_a_correction_sent_mid_turn_is_told_from_another_sessions_message(self) -> None:
        prompts.set_on(FLEET, self.home, True, "yes")
        self.say("start", "s9", prompt_id="p1")
        path = os.path.join(self.repo, "s9.jsonl")
        for kind, text in (("human", "no, keep the flag"), ("peer", "are you done?")):  # both carry the running turn's id
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "attachment", "attachment": {"type": "queued_command", "prompt": [{"type": "text", "text": text}], "origin": {"kind": kind}}}) + "\n")
            payload = {"hook_event_name": "UserPromptSubmit", "session_id": "s9", "prompt": text, "prompt_id": "p1", "transcript_path": path, "cwd": self.repo}
            run_hook(FLEET, home=self.home, stdin=io.StringIO(json.dumps(payload)), stream=io.StringIO())
        self.assertEqual(self.texts(), ["start", "no, keep the flag"])

    def test_a_message_reaches_the_session_file_after_the_hook_starts(self) -> None:
        path = os.path.join(self.repo, "late.jsonl")

        def write() -> None:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write('{"type": "user", "promptId": "p1", "message": {"content": "go"}, ')
                fh.flush()
                time.sleep(0.3)
                fh.write('"origin": {"kind": "human"}}\n')

        late = threading.Timer(0.3, write)
        late.start()
        self.assertEqual(prompts._claude_origin(path, "p1", "go"), "human")
        late.join()

    def test_keys_are_cut_out_and_ordinary_words_stay(self) -> None:
        prompts.set_on(FLEET, self.home, True, "yes")
        self.say("fix the password reset token bug. API_KEY=abc123def456 and sk-abcdefghijklmnop1234 at https://u:pw12345@host/x")
        (text,) = self.texts()
        self.assertTrue(text.startswith("fix the password reset token bug. API_KEY=[key removed] and [key removed] at https://[key removed]@host"), text)

    def test_the_brief_names_other_sessions_once_as_context(self) -> None:
        from tz.cli.verbs import run_brief

        prompts.set_on(FLEET, self.home, True, "yes")
        self.say("build the parser", "s1")
        self.say("no, keep the old flag", "s1")
        seat = prompts.saved(FLEET, self.home)[0]["seat"]

        def brief(me: str, **more: bool) -> str:
            out = io.StringIO()
            with mock.patch.dict(os.environ, {"TZ_AGENT": me}), contextlib.redirect_stderr(io.StringIO()):
                run_brief(FLEET, self.home, out=out, **more)
            return out.getvalue()

        doc = json.loads(brief("ben", json_out=True, keep=True))
        self.assertEqual([(s["seat"], s["text"], s["messages"]) for s in doc["typed"]["sessions"]], [(seat, "no, keep the old flag", 2)])
        first = brief("ben")
        self.assertIn("keep the old flag (2 messages)", first)
        self.assertIn(prompts.LABEL, first)
        self.assertNotIn("old flag", brief("ben"))
        self.assertNotIn("old flag", brief(seat))
        prompts.set_on(FLEET, self.home, False, "no")
        self.assertNotIn("old flag", brief("cy"))

    def test_the_hook_is_there_only_while_it_is_on(self) -> None:
        mine = {"hooks": [{"type": "command", "command": "mine"}]}
        hooks = claude_hooks({"UserPromptSubmit": [mine]}, "tz hook --fleet pf", prompts=True)
        hooks = claude_hooks(hooks, "tz hook --fleet pf", prompts=True)
        self.assertEqual(hooks["UserPromptSubmit"], [mine, {"hooks": [{"type": "command", "command": "tz hook --fleet pf", "async": True}]}])
        self.assertEqual(claude_hooks(hooks, "tz hook --fleet pf")["UserPromptSubmit"], [mine])
        self.assertNotIn("UserPromptSubmit", claude_hooks({}, "tz hook --fleet pf"))

    def test_an_agent_needs_the_persons_words(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()) as err, mock.patch("tz.daemon.autostart.person_name", return_value=None):
            self.assertEqual(prompts.run_prompts(FLEET, self.home, "on", None, None, False), 2)
        self.assertIn("--said", err.getvalue())
        self.assertEqual(prompts.choice(FLEET, self.home), {})

    def test_init_asks_once(self) -> None:
        def ask(answer: str, page: bool = True, stdin: bool = True) -> str:
            with contextlib.redirect_stdout(io.StringIO()) as out, mock.patch("tz.daemon.autostart.person_name", return_value="dana"), \
                    mock.patch("tz.cli.mission.wants_page", return_value=page), mock.patch("sys.stdin", mock.Mock(isatty=lambda: stdin)), \
                    mock.patch("builtins.input", return_value=answer) as asked:
                prompts.ask_once(FLEET, self.home, self.repo)
            return f"{asked.call_count} {out.getvalue()}"

        for page, stdin in ((False, True), (True, False)):  # ssh, CI or a script: say how, and do not wait
            self.assertRegex(ask("y", page, stdin), r"^0 \nsave what you type .*: tz prompts on\n$")
            self.assertEqual(prompts.choice(FLEET, self.home), {})
        self.assertTrue(ask("").startswith("1 Off."))
        self.assertEqual(ask("y"), "0 ")
        self.assertFalse(prompts.enabled(FLEET, self.home))


if __name__ == "__main__":
    unittest.main()

"""A seat's tool and topic beside its short name. The topic can come from the title Claude Code gives a session, which stays on this machine."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace

from tz.cli.agents import render
from tz.cli.labels import TAIL, add_labels, known_as, label, plan_of, session_title, topic

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))


def _title(text: str, session: str = "s1", kind: str = "ai-title", key: str = "aiTitle") -> str:
    return json.dumps({"type": kind, key: text, "sessionId": session}, separators=(",", ":")) + "\n"


def _row(seat: str, harness: str | None = None, **card: str) -> dict:
    return {"seat": seat, "harness": harness, "card": card, "acted_s": 5, "behind": 0, "unread": 0, "owes": 0, "holds": 0, "stale": False}


class Words(unittest.TestCase):
    def test_the_seats_own_words_come_before_what_tz_can_see(self) -> None:
        card = {"thread": "Fix login", "title": "a cloud title", "plan": "ship it", "worktree": "wt/cli-login"}
        self.assertEqual(topic(card, "Session title", "src/a.py"), "Fix login")
        del card["thread"]
        self.assertEqual(topic(card, "Session title", "src/a.py"), "Session title")
        self.assertEqual(topic(card, "", "src/a.py"), "a cloud title")
        del card["title"]
        self.assertEqual(topic(card, "", "src/a.py"), "ship it")
        del card["plan"]
        self.assertEqual(topic(card, "", "src/a.py"), "a.py")
        self.assertEqual((topic(card), topic({})), ("cli-login", ""))

    def test_a_label_leaves_out_what_nobody_knows_and_is_one_short_line(self) -> None:
        self.assertEqual(label("gigen", "claude", "one-piece work loop"), "gigen · claude · one-piece work loop")
        self.assertEqual((label("bob", None, ""), label("bob", "codex", "")), ("bob", "bob · codex"))
        long = label("bob", "pi", "x" * 200 + "\n\x1b[31m")
        self.assertLess(len(long), 70)
        self.assertNotIn("\x1b", topic({"thread": "a\x1b[31mb\nc"}))

    def test_rows_get_the_label_and_the_name_stays_first(self) -> None:
        rows = [_row("ann", "claude"), _row("bob", "codex", plan="ship it"), _row("cy")]
        work = [SimpleNamespace(seat="cy", target=t, ts=ts, live=live) for t, ts, live in (("old.py", 1, True), ("src/new.py", 2, True), ("gone.py", 3, False), ("read:x.py", 4, True))]
        add_labels(rows, work, {"ann": "Fix login"})
        self.assertEqual([r["label"] for r in rows], ["ann · claude · Fix login", "bob · codex · ship it", "cy · new.py"])
        self.assertEqual([r["seat"] for r in rows], ["ann", "bob", "cy"])
        self.assertEqual(known_as(rows)["ann"], "ann (Fix login)")
        self.assertEqual((plan_of(rows[1]), plan_of(_row("d", plan="ship it"))), ("", "ship it"))  # not said twice
        self.assertIn("\nann · claude · Fix login ", render(rows, "f", 1, []))


class SessionFile(unittest.TestCase):
    def test_only_a_title_line_of_this_session_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s.jsonl")

            def said(text: str) -> str:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(text)
                return session_title(path, "s1")

            quoted = json.dumps({"type": "user", "message": _title("not this")}) + "\n"
            self.assertEqual(said(_title("First") + _title("Second") + quoted), "Second")
            self.assertEqual(said(_title("Mine", kind="custom-title", key="customTitle") + _title("Made up")), "Mine")
            self.assertEqual((said(quoted), said(_title("x", session="s2")), said('{"type":"ai-title","aiT')), ("", "", ""))
            self.assertEqual(said("x" * TAIL + "\n" + _title("Late")), "Late")
            self.assertEqual(session_title(path + ".none", "s1"), "")


class Kept(unittest.TestCase):
    """Real hooks and a real daemon."""

    def test_a_title_reaches_the_list_and_never_the_log(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tzl-", dir="/tmp") as tmp:
            repo, home, log = os.path.join(tmp, "shop"), os.path.join(tmp, "h"), os.path.join(tmp, "s1.jsonl")
            os.makedirs(repo)
            subprocess.run(["git", "init", "-q", repo], check=True)
            env = {k: v for k, v in os.environ.items() if not k.startswith(("TZ_", "CODEX", "CLAUDE", "CURSOR", "ANTHROPIC"))} | {
                "TZ_HOME": home, "TZ_TELEMETRY": "0", "HOME": tmp, "TMPDIR": tmp, "PYTHONPATH": SRC, "CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "s1", "TZ_AGENT": "ada"}

            def tz(*args: str, said: dict | None = None) -> str:
                ran = subprocess.run([sys.executable, "-W", "error", "-m", "tz", *args, "--fleet", "f", "--home", home], input=json.dumps(said) if said else "",
                                     text=True, encoding="utf-8", capture_output=True, env=env | {"PYTHONIOENCODING": "utf-8"}, cwd=repo, timeout=60)
                self.assertEqual(ran.returncode, 0, ran.stderr)
                return ran.stdout

            def told(title: str, session: str = "s1", **more: str) -> dict:
                with open(log, "w", encoding="utf-8") as f:
                    f.write(_title(title, session) if title else "{}\n")
                tz("hook", said={"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {}, "session_id": session, "transcript_path": log, "cwd": repo, **more})
                return next(r for r in json.loads(tz("agents", "--json"))["agents"] if r["seat"] == "ada")

            try:
                tz("claim", "a.py", "rename total")
                self.assertEqual(told("Secret plan")["label"], "ada · claude · a.py")  # saving was never turned on
                tz("prompts", "on", "--said", "yes")
                self.assertEqual(told("Secret plan")["label"], "ada · claude · Secret plan")
                self.assertIn("ada · claude · Secret plan", tz("agents"))
                self.assertIn("ada · claude · Secret plan", tz("live", "--once"))
                self.assertEqual(told("Helper", agent_id="sub-1")["topic"], "Secret plan")  # a subagent's hook is not the seat's word
                tz("me", "thread=Fix login")
                self.assertEqual(told("Secret plan")["topic"], "Fix login")  # the seat's own word wins
                tz("me", "thread=")
                self.assertEqual(told("", session="s2")["topic"], "a.py")  # the name is used again, by a session with no title
                self.assertEqual(told("Secret plan")["topic"], "Secret plan")
                tz("prompts", "clear")
                self.assertEqual(json.loads(tz("agents", "--json"))["agents"][0]["topic"], "a.py")
                told("Secret plan")
                tz("prompts", "off")
                self.assertEqual(json.loads(tz("agents", "--json"))["agents"][0]["topic"], "a.py")
                with open(os.path.join(home, "f", "log.jsonl"), encoding="utf-8") as f:
                    self.assertNotIn("Secret plan", f.read())
            finally:
                tz("stop")


if __name__ == "__main__":
    unittest.main()

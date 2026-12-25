"""News has to reach the agent it is for: one that works from its shell, one whose session ended for now, one on another
machine. Each test here failed on 2.7.0. Real processes, a real daemon."""
from __future__ import annotations

import os
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

from tests.face import test_said_mail as said
from tests.stand import test_remote as remote

NOTE = "find() now returns a pair"


class ReachTest(unittest.TestCase):
    setUp, tearDown = said.SaidMail.setUp, said.SaidMail.tearDown
    env, tz, hook, edit = said.SaidMail.env, said.SaidMail.tz, said.SaidMail.hook, said.SaidMail.edit

    def wired(self) -> dict:
        """The Claude Code hooks `tz init` writes, by event."""
        from tz.hooks.install import claude_hooks

        return claude_hooks({}, "tz hook --fleet sm")

    def shell(self, agent: str, command: str = "pytest -q") -> str:
        """What Claude Code shows an agent around one Bash call: whatever the wired hooks that match Bash print."""
        import re

        out = []
        for event in ("PreToolUse", "PostToolUse"):
            for entry in self.wired().get(event, []):
                if re.fullmatch(entry.get("matcher") or ".*", "Bash"):
                    flags = [f for f in entry["hooks"][0]["command"].split()[4:]]
                    out.append(self.hook(agent, event, *flags, tool_name="Bash", tool_input={"command": command}))
        return "".join(out)

    def test_an_agent_that_only_runs_shell_commands_is_told_its_mail(self) -> None:
        self.hook("bob", "SessionStart", source="startup")
        self.assertEqual(self.shell("bob"), "")
        self.tz("ann", "send", "bob", NOTE)
        self.assertIn(NOTE, self.shell("bob"))
        self.assertEqual(self.shell("bob"), "")  # once

    def test_an_agent_that_only_runs_shell_commands_hears_a_done_that_names_its_file(self) -> None:
        self.hook("bob", "SessionStart", source="startup")
        self.tz("bob", "claim", "b.py", "work")
        self.tz("ann", "claim", "a.py", "work")
        self.tz("ann", "done", "a.py", "a.load now takes a path, so b.py fails until it is updated")
        self.assertIn("ann is done and names b.py", self.shell("bob"))
        self.assertEqual(self.shell("bob"), "")

    def test_a_broadcast_waits_for_an_agent_whose_session_ended(self) -> None:
        self.tz("cat", "brief")
        self.tz("dan", "brief")
        self.tz("dan", "leave", "my part is done")
        self.hook("bob", "SessionStart", source="startup")
        self.hook("bob", "SessionEnd", reason="other")  # between two runs of `claude -p --resume`
        sent = self.tz("ann", "broadcast", "freeze: no merges until noon")
        self.assertIn("bob", sent)
        self.assertIn("cat", sent)
        self.assertNotIn("dan", sent)
        self.assertIn("session ended: bob. The message waits for it to come back", sent)
        self.assertIn("freeze: no merges", self.tz("bob", "recv", "--all"))


class JoinedReachTest(unittest.TestCase):
    setUp, _homes, _stop, tz, join = (remote.TestJoin.setUp, remote.TestJoin._homes, remote.TestJoin._stop, remote.TestJoin.tz, remote.TestJoin.join)

    def test_a_wait_on_a_joined_machine_hands_each_message_over_once(self) -> None:
        self.join()
        self.assertEqual(self.tz(self.near, "brief").returncode, 0)
        for n in range(4):
            self.assertEqual(self.tz(self.far, "send", "bob", f"note-{n}", agent="alice").returncode, 0)
            got = self.tz(self.near, "wait", "--mail", "--timeout", "20")
            self.assertEqual(got.returncode, 0, got.stderr)
            self.assertEqual([w for w in got.stdout.split() if w.startswith("note-")], [f"note-{n}"], got.stdout)

    def test_mail_shown_while_the_link_stalled_is_not_shown_again(self) -> None:
        slow = os.path.join(self.tmp, "slow")
        with open(self.ssh, encoding="utf-8") as fh:
            whole = fh.read()
        with open(self.ssh, "w", encoding="utf-8") as fh:  # a call through the link takes a second while the file `slow` is there
            fh.write(whole.replace("        out = socket.socket(socket.AF_UNIX)\n", f"        out = socket.socket(socket.AF_UNIX)\n        import time; time.sleep(1.0 if os.path.exists({slow!r}) else 0)\n", 1))
        self.join()
        self.assertEqual(self.tz(self.near, "brief").returncode, 0)
        with ThreadPoolExecutor(1) as pool:
            wait = pool.submit(self.tz, self.near, "wait", "--mail", "--timeout", "30")
            time.sleep(1.5)
            open(slow, "w").close()
            self.assertEqual(self.tz(self.far, "send", "bob", "note-1", agent="alice").returncode, 0)
            self.assertIn("note-1", wait.result().stdout)
        os.unlink(slow)
        self.assertEqual(self.tz(self.far, "send", "bob", "note-2", agent="alice").returncode, 0)
        got = self.tz(self.near, "wait", "--mail", "--timeout", "20").stdout
        self.assertEqual([w for w in got.split() if w.startswith("note-")], ["note-2"], got)

    def test_a_join_says_that_the_far_ssh_refused_the_socket_forward(self) -> None:
        with open(self.ssh, encoding="utf-8") as fh:
            whole = fh.read()
        refused = whole.replace("out.connect(far)", 'raise OSError', 1).replace(
            "near.close()", 'print("channel 2: open failed: administratively prohibited: open failed", file=sys.stderr, flush=True); near.close()', 1)
        self.assertNotEqual(whole, refused)
        with open(self.ssh, "w", encoding="utf-8") as fh:
            fh.write(refused)
        got = self.tz(self.near, "join", "me@far:app")
        self.assertEqual(got.returncode, 2, got.stdout)
        self.assertIn("AllowStreamLocalForwarding", got.stderr)
        self.assertIn("Nothing changed here", got.stderr)


if __name__ == "__main__":
    unittest.main()

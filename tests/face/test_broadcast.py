import json
import os
import subprocess
import sys
import unittest

from tz.cli.broadcast import WINDOW_S, already, key_for, recipients, resting
from tz.core.fleet import State
from tz.core.log import stamp
from tz.daemon.autostart import resolve_repo_fleet
from tz.daemon.paths import fleet_dir

from . import test_world_cli as base  # a class imported by name would run its tests twice

NOW = 1_800_000_000.0


def seat(name: str, acted_s: float | None = 10, **kw: object) -> dict:
    return {"seat": name, "acted_s": acted_s, "holds": 0, "owes": 0, "stale": False, "closed": None, "joined": True, **kw}


class BroadcastTests(unittest.TestCase):
    def test_recipients_skip_the_sender_closed_seats_and_names_that_never_joined(self) -> None:
        rows = [seat("sam"), seat("bob"), seat("alice"), seat("old", acted_s=90_000), seat("gone", closed="left"), seat("ghost", joined=False)]
        self.assertEqual(recipients(rows, "sam"), ["alice", "bob"])
        self.assertEqual(recipients(rows, "sam", every=True), ["alice", "bob", "old"])

    def test_a_session_that_ended_is_not_an_agent_that_left(self) -> None:
        ended = "left: session ended (other)"
        rows = [seat("sam", closed=ended), seat("bob", closed=ended), seat("cat"), seat("done", closed="left: the task is done"), seat("old", closed=ended, acted_s=90_000)]
        self.assertEqual(resting(rows, "sam"), ["bob"])

    def test_a_retry_is_known_per_seat_inside_the_window_only(self) -> None:
        def msg(to: str, text: str, at: float, agent: str = "sam") -> dict:
            return {"kind": "msg", "agent": agent, "body": {"to": to, "key": key_for(text, at, to)}}

        events = [msg("bob", "hi", NOW), msg("alice", "other", NOW), msg("dan", "hi", NOW, agent="eve")]
        self.assertEqual(already(events, "sam", "hi", NOW), {"bob"})
        self.assertEqual(already(events, "sam", "hi", NOW + WINDOW_S), set())

        # NOW starts a ten-minute slot. A retry one second later than a send at the end of the slot before is still a retry.
        before = [{**msg("bob", "hi", NOW - 1, agent="ada"), "t": stamp(NOW - 1)}, {**msg("dan", "hi", NOW - WINDOW_S, agent="ada"), "t": stamp(NOW - WINDOW_S)}]
        self.assertEqual(already(before, "ada", "hi", NOW), {"bob"})  # dan heard it a full window ago, so it is news again
        self.assertEqual(already(before, "ada", "hi", NOW + WINDOW_S - 2), {"bob"})
        self.assertEqual(already(before, "ada", "hi", NOW + WINDOW_S - 1), set())
        self.assertNotEqual(key_for("hi", NOW, "bob"), key_for("hi", NOW, "alice"))  # the daemon keys by sender, so one key per seat


class BroadcastOnADaemon(base.WorldTest):
    def test_a_broadcast_answers_no_ask_and_a_retry_sends_nothing(self) -> None:
        repo, home = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "home")
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)

        def tz(agent: str, *args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, "-m", "tz", *args], cwd=repo, env={**self._env(home, agent), "TZ_HOME": home}, capture_output=True, text=True, encoding="utf-8", timeout=20)

        self.assertEqual(tz("lead", "claim", "a.txt", "merge work").returncode, 0)
        fleet = resolve_repo_fleet(repo)[0]
        self._track(fleet, home)
        self.assertEqual(tz("alice", "ask", "lead", "merge now?").returncode, 0)
        sent = tz("lead", "broadcast", "pause merges")
        self.assertEqual(sent.returncode, 0, sent.stderr)
        self.assertIn("as lead: alice", sent.stdout)
        with open(os.path.join(fleet_dir(fleet, home), "log.jsonl"), encoding="utf-8") as fh:
            state = State.from_events(fleet, [json.loads(line) for line in fh])
        self.assertEqual([m["body"] for m in state.messages.owed("lead")], ["merge now?"])  # still owed: the broadcast is no answer
        again = tz("lead", "broadcast", "pause merges", "--jsonl")
        self.assertEqual(json.loads(again.stdout), {"sent": [], "already": ["alice"], "refused": []})

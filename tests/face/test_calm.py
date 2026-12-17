"""The calm `tz world`: the frame is pure text, and the terminal path is the real CLI on a pty."""

from __future__ import annotations

import fcntl
import json
import os
import pty
import re
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

from tz.cli import handoff
from tz.ui import calm
from tz.ui.top import build

from .test_skew_lazy import SRC, loaded

ANSI = re.compile(r"\033\[[0-9;]*m")
NOW = 1_800_000_000.0


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def put(seq: int, agent: str, key: str, body: object, ago: float, kind: str = "claim") -> dict:
    inner = {"id": f"id{seq}", "kind": "evidence", "priority": "low", "board": None, "key": key, "about": [], "cites": [], "replaces": None, "if_seq": None, "body": body}
    return {"v": 2, "seq": seq, "t": iso(NOW - ago), "fleet": "f", "kind": kind, "task": None, "agent": agent, "trace": None, "body": inner}


def ask_handoff(seq: int, seat: str, decider: str | None, ago: float = 900) -> dict:
    return put(seq, seat, f"handoff/{seat}", json.dumps({"v": 1, "next": "plan written", "ask": f"Which way for {seat}?", "decider": decider}), ago)


def world(events: list[dict], me: str, snap: dict | None = None) -> calm.Calm:
    top = build("f", events, {}, NOW)
    return calm.fold(top, handoff.fold(events), {}, [], [0] * 60, me, snap or {})


class Frame(unittest.TestCase):
    def busy(self) -> calm.Calm:
        seats = [calm.SeatRow(f"seat{i}", "claude", 30.0 + 700 * i, [("wt/a/", "edit"), ("wt/b/", "fix the gateway"), ("wt/c/", "x")]) for i in range(9)]
        c = calm.Calm("f", "me", NOW, True, {"text": "Ship block 1", "by": "lead", "ts": NOW - 7200}, seats=seats, trend=[0, 3, 5] * 20)
        c.mine = [{"key": f"handoff/plan-{n}", "from": f"plan-{n}", "ask": "Who may steer? Release after PR3 or PR7? A long question that runs past the edge " * 3, "decider": None, "ts": NOW - 960} for n in "abc"]
        c.asks = [("sh1", "me", "Please confirm the manifest sha", NOW - 700)]
        c.latest = [(NOW - 60 * i, "seat1", "put note/x: hello") for i in range(3)]
        c.hidden = {"lapsed claims": 5, "contracts": 81, "quiet or closed seats": 221}
        return c

    def test_colour_off_is_the_colour_text_with_the_codes_stripped(self) -> None:
        c = self.busy()
        for width in (100, 59, 30):
            on, off = calm.frame(c, width, color=True), calm.frame(c, width)
            self.assertIn("\033[", on)
            self.assertNotIn("\033", off)
            self.assertEqual(ANSI.sub("", on), off)

    def test_it_fits_the_screen_and_never_wraps(self) -> None:
        c = self.busy()
        for width, height in ((100, 40), (80, 24), (45, 14), (22, 10)):
            lines = calm.frame(c, width, height).split("\n")
            self.assertLessEqual(len(lines), max(6, height - 2))
            self.assertLessEqual(max(len(line) for line in lines), width)
        text = calm.frame(c, 100)
        self.assertLessEqual(text.count("\n") + 1, calm.AIM)
        self.assertIn("answer one:  tz steer --answer handoff/plan-a", text)

    def test_empty_sections_and_zero_counts_are_left_out(self) -> None:
        text = calm.frame(calm.Calm("f", "me", NOW, True))
        for word in ("DIRECTION", "YOUR MOVE", "WORKING", "ASKS", "LATELY", "hidden"):
            self.assertNotIn(word, text)
        shown = calm.frame(self.busy())
        self.assertIn("5 lapsed claims · 81 contracts · 221 quiet or closed seats", shown)
        self.assertNotIn("rules", shown)


EVIL = "\x1b]0;PWNED\x07\x1b[2J\x1b[31mred\r\x9b2J"


class Injection(unittest.TestCase):
    """Fleet text is data: no seat can put a control sequence on the reader's terminal."""

    def calm(self) -> calm.Calm:
        events = [
            put(1, "lead", "steer/now", json.dumps({"v": 1, "text": "go " + EVIL, "answers": None}), 500),
            put(2, "bad" + EVIL, "handoff/bad", json.dumps({"v": 1, "next": "n", "ask": "pick " + EVIL, "decider": None}), 400),
            put(3, "bad", "ask/me/bad-1", "q " + EVIL, 300),
            put(4, "bad", "claim/bad/src/x.py", "intent " + EVIL, 200),
            put(5, "bad", "note/x", "note " + EVIL, 100),
        ]
        from tz.cli.live import log_rows, trends

        top = build("f", events, {}, NOW)
        return calm.fold(top, handoff.fold(events), {}, log_rows(events, NOW), trends(events, NOW)["events"], "me", {})

    def test_no_control_byte_reaches_the_terminal_from_calm_or_live(self) -> None:
        from tz.cli.live import View, World, screen

        c = self.calm()
        self.assertIn("pick", calm.frame(c, 120))
        top = build("f", [], {}, NOW)
        for color in (False, True):
            outs = [calm.frame(c, w, 40, color=color) for w in (40, 120)] + [screen(World(top, calm=c), View(note="ok " + EVIL), NOW, width=120, height=40, color=color)]
            for out in outs:
                bare = ANSI.sub("", out)  # what is left once the renderer's own colour codes are gone
                for bad in ("\x1b", "\x07", "\r", "\x9b"):
                    self.assertNotIn(bad, bare)
                if not color:
                    self.assertEqual(out, bare)


class Decisions(unittest.TestCase):
    EVENTS = [ask_handoff(1, "plan-cli", None), ask_handoff(2, "plan-site", "lead"), ask_handoff(3, "plan-envs", "me")]

    def test_a_decision_waits_on_its_decider_or_on_anyone_but_the_asker(self) -> None:
        self.assertEqual(sorted(r["key"] for r in world(self.EVENTS, "me").mine), ["handoff/plan-cli", "handoff/plan-envs"])
        self.assertEqual(sorted(r["key"] for r in world(self.EVENTS, "lead").mine), ["handoff/plan-cli", "handoff/plan-site"])
        self.assertEqual([r["key"] for r in world(self.EVENTS, "plan-cli").mine], [])

    def test_decisions_on_someone_else_show_as_waiting_with_no_answer_hint(self) -> None:
        text = calm.frame(world([ask_handoff(1, "plan-site", "lead")], "me"))
        self.assertIn("WAITING ON lead", text)
        self.assertNotIn("YOUR MOVE", text)
        self.assertNotIn("tz steer --answer", text)

    def test_an_answered_decision_leaves_the_list(self) -> None:
        answer = put(4, "me", "steer/now", json.dumps({"v": 1, "text": "go left", "answers": "handoff/plan-cli"}), 10)
        self.assertEqual([r["key"] for r in world([*self.EVENTS, answer], "me").mine], ["handoff/plan-envs"])


class Typing(unittest.TestCase):
    KEYS = ["handoff/plan-cli", "handoff/plan-site"]

    def feed(self, e: calm.Entry | None, *chunks: str) -> calm.Entry | None:
        for chunk in chunks:
            e = calm.step(e, chunk, self.KEYS) if e else None
        return e

    def test_decide_picks_a_number_from_the_list_then_takes_the_answer(self) -> None:
        e = self.feed(calm.Entry("decide", "", 2), "7", "\r")  # 7 is not on the list: ask again, nothing chosen
        self.assertEqual((e.key, e.text, e.sent), (None, "", False))
        e = self.feed(e, "x", "2", "\r")  # a letter cannot be typed where a number goes
        self.assertEqual((e.key, e.sent), ("handoff/plan-site", False))
        e = self.feed(e, "go", "\x7f", "ne", "\r")
        self.assertEqual((e.text, e.sent, e.key), ("gne", True, "handoff/plan-site"))

    def test_escape_cancels_and_enter_on_nothing_sends_nothing(self) -> None:
        self.assertIsNone(self.feed(calm.Entry("steer"), "hello", "\x1b"))
        e = self.feed(calm.Entry("steer"), "  ", "\r", "\x1b[A")  # blanks, Enter and an arrow key change nothing
        self.assertEqual((e.text, e.sent), ("  ", False))

    def test_live_shows_the_block_and_offers_d_only_when_a_decision_waits(self) -> None:
        from tz.cli.live import View, World, screen
        from tz.ui.top import Snap

        snap = Snap("f", NOW)
        for me, has in (("me", True), ("plan-cli", False)):
            c = calm.Calm("f", me, NOW)
            c.direction, c.mine, c.others = calm.decisions(handoff.fold(Decisions.EVENTS), me)
            world = World(snap, calm=c)
            on, off = screen(world, View(), NOW, width=100, height=30, color=True), screen(world, View(), NOW, width=100, height=30)
            self.assertEqual(ANSI.sub("", on), off)
            self.assertEqual("YOUR MOVE" in off, has)
            self.assertEqual("d decide" in off, has)
            self.assertIn("s steer", off)


class Terminal(unittest.TestCase):
    """The real CLI on a throwaway fleet: a terminal gets the calm screen, a pipe the one line of JSON it always got."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="tzc")
        folder = os.path.join(self.tmp, "f")
        os.makedirs(folder)
        now = time.time()
        events = [{"v": 2, "seq": 1, "t": iso(now - 5000), "fleet": "f", "kind": "seat.join", "task": None, "agent": "me", "trace": None, "body": {"seat": "s1", "agent": "me", "role": "local", "harness": "claude"}}]
        events += [{**e, "t": iso(now - 600 - (3 * 3600 if i else 0) + i), "seq": 2 + i} for i, e in enumerate([ask_handoff(0, "plan-cli", None), put(0, "lead", "contract/now", "NOW", 0), put(0, "lead", "contract/two", "TWO", 0)])]
        with open(os.path.join(folder, "log.jsonl"), "w") as f:
            f.write("".join(json.dumps(e) + "\n" for e in events))
        self.env = {**os.environ, "PYTHONPATH": SRC, "TZ_HOME": self.tmp, "HOME": self.tmp, "TZ_FLEET": "f", "TZ_AGENT": "me", "TZ_SEAT_FILE": os.path.join(self.tmp, "seat.json"), "TERM": "xterm"}
        self.env.pop("NO_COLOR", None)

    def run_tty(self, *args: str, **env: str) -> str:
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 100, 0, 0))
        proc = subprocess.Popen([sys.executable, "-m", "tz", "world", *args], stdin=subprocess.DEVNULL, stdout=slave, stderr=subprocess.PIPE, env={**self.env, **env})
        os.close(slave)
        chunks = []
        while True:
            try:
                data = os.read(master, 4096)
            except OSError:
                break
            if not data:
                break
            chunks.append(data)
        os.close(master)
        proc.wait(timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr.read().decode())
        proc.stderr.close()
        return b"".join(chunks).decode().replace("\r\n", "\n")

    def test_a_terminal_gets_the_calm_screen_and_all_gets_the_long_one(self) -> None:
        plain = self.run_tty(NO_COLOR="1")
        self.assertNotIn("\033", plain)
        self.assertIn("YOUR MOVE", plain)
        self.assertIn('tz steer --answer handoff/plan-cli "your decision"', plain)
        self.assertIn("2 contracts", plain)
        self.assertNotIn("contract  ", plain)  # counted in the hidden line, not listed as rows
        self.assertIn("\033[", self.run_tty())
        long = self.run_tty("--all", NO_COLOR="1")
        self.assertIn("contract  ", long)
        self.assertNotIn("YOUR MOVE", long)

    def test_news_the_screen_does_not_list_is_not_marked_read(self) -> None:
        self.run_tty(NO_COLOR="1")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "f", "seen", "me.json")))  # the contracts above are news for `me`: a preview that hides them must not acknowledge them

    def test_piped_world_is_one_line_of_json_and_never_loads_the_calm_screen(self) -> None:
        ran = subprocess.run([sys.executable, "-m", "tz", "world"], capture_output=True, text=True, env=self.env, timeout=20)
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertEqual(ran.stdout.count("\n"), 1)
        self.assertNotIn("\033", ran.stdout)
        self.assertEqual(json.loads(ran.stdout)["fleet"], "f")
        for argv in (["world", "--agent"], ["world", "--json"], ["world"]):
            with mock.patch.dict(os.environ, self.env):
                self.assertNotIn("tz.ui.calm", loaded(argv))


if __name__ == "__main__":
    unittest.main()

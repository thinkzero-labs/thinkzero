"""The calm `tz world`: the frame is pure text, and the terminal path is the real CLI on a pty."""

from __future__ import annotations

import fcntl
import itertools
import json
import os
import pty
import re
import select
import shutil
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
IDS = itertools.count(1)  # every record has its own id, or the log reads one as replacing another


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def put(seq: int, agent: str, key: str, body: object, ago: float, kind: str = "claim") -> dict:
    inner = {"id": f"id{next(IDS)}", "kind": "decision" if key == "steer/now" else "evidence", "priority": "low", "board": None, "key": key, "about": [], "cites": [], "replaces": None, "if_seq": None, "body": body}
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
        c.hidden = {"lapsed claims": 5, "contracts": 81, "quiet seats": 221}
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
        for word in ("DIRECTION", "YOUR MOVE", "RUNNING", "ASKS", "LATELY", "hidden"):
            self.assertNotIn(word, text)
        shown = calm.frame(self.busy())
        self.assertIn("5 lapsed claims · 81 contracts · 221 quiet seats", shown)
        self.assertNotIn("rules", shown)

    def test_a_repo_nobody_has_worked_in_says_how_to_start(self) -> None:
        text = calm.frame(calm.Calm("f", "me", NOW, False), 80, 24)
        self.assertIn("No agent has worked here yet.", text)
        self.assertIn("tz init", text)
        self.assertNotIn("tz init", calm.frame(self.busy(), 80, 24))


EVIL = "\x1b]0;PWNED\x07\x1b[2J\x1b[31mred\r\x9b2J"


class Injection(unittest.TestCase):
    """Fleet text is data: no seat can put a control sequence on the reader's terminal."""

    def calm(self) -> calm.Calm:
        events = [
            put(1, "lead", "steer/now", json.dumps({"v": 1, "text": "go " + EVIL, "answers": None}), 500),
            put(2, "bad" + EVIL, "handoff/bad" + EVIL, json.dumps({"v": 1, "next": "n", "ask": "pick " + EVIL, "decider": None}), 400),
            put(3, "bad", "ask/me/bad-1", "q " + EVIL, 300),
            put(4, "bad", "claim/bad/src/x.py", "intent " + EVIL, 200),
            put(5, "bad", "note/x", "note " + EVIL, 100),
        ]
        from tz.cli.live import log_rows, trends

        top = build("f", events, {}, NOW)
        return calm.fold(top, handoff.fold(events), {}, log_rows(events, NOW), trends(events, NOW)["events"], "me", {})

    def test_text_that_reorders_the_screen_is_flattened(self) -> None:
        events = [put(1, "bad", "ask/me/bad-1", "pay \u202eeno on \u2066x\u2069", 300), put(2, "b\u202ead", "note/x", "n\u200f", 100)]
        from tz.cli.live import log_rows, trends

        c = calm.fold(build("f", events, {}, NOW), handoff.fold(events), {}, log_rows(events, NOW), trends(events, NOW)["events"], "me", {})
        shown = calm.frame(c, 120)
        self.assertIn("pay", shown)
        self.assertFalse(set(shown) & set("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"))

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


class Width(unittest.TestCase):
    def test_no_line_is_wider_than_the_screen_with_long_and_wide_names(self) -> None:
        from tz.ui.top import _w

        long, wide = "n" * 64, "日本語🙂" * 12
        c = calm.Calm("f", "me", NOW, True, {"text": "go " + wide, "by": long, "ts": NOW - 60}, seats=[calm.SeatRow(n, wide, 5.0, [(wide, wide), ("wt/" + long, "edit"), ("x", "y")]) for n in (long, wide, "47" * 24)], trend=[1] * 60)
        c.mine = [{"key": "handoff/" + n, "from": n, "ask": wide * 3, "decider": None, "ts": NOW - 90} for n in (long, wide)]
        c.asks = [(long, wide, wide, NOW - 30), ("me", long, "q", NOW - 5)]
        c.latest = [(NOW - 3, n, wide) for n in (long, wide, "ok")]
        c.hidden = {"lapsed claims": 1000, "quiet seats": 12345}
        for width in range(40, 201, 7):
            for color in (False, True):
                for line in ANSI.sub("", calm.frame(c, width, 50, color=color)).split("\n"):
                    self.assertLessEqual(sum(_w(ch) for ch in line), min(width, 110), line)
        self.assertIn("go ", calm.frame(c, 60))  # a long name leaves the direction its words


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

    def test_a_paste_with_newlines_is_text_and_waits_for_a_lone_enter(self) -> None:
        e = self.feed(calm.Entry("steer"), "one\ntwo\nthree\n")  # a newline with text after it: a paste, never three sends
        self.assertEqual((e.text, e.sent), ("one two three ", False))
        e = self.feed(e, "\r")
        self.assertEqual((e.text, e.sent), ("one two three", True))
        self.assertTrue(self.feed(calm.Entry("steer"), "go\r\n").sent)  # one line and its own line end is a plain Enter

    def test_escape_sequences_inside_text_are_dropped_and_esc_then_a_key_cancels(self) -> None:
        e = self.feed(calm.Entry("steer"), "ab\x1b[Acd\x1b[200~ef\x1b[201~\x1bOBg")
        self.assertEqual(e.text, "abcdefg")
        self.assertIsNone(self.feed(calm.Entry("steer"), "ab\x1bx"))
        self.assertIsNone(self.feed(calm.Entry("steer"), "ab\x1b"))

    def test_wide_text_is_kept_whole(self) -> None:
        self.assertEqual(self.feed(calm.Entry("steer"), "日本語" * 13).text, "日本語" * 13)

    def test_a_decision_that_is_no_longer_waiting_cannot_be_sent(self) -> None:
        e = self.feed(calm.Entry("decide", "", 2), "1", "\r", "yes")
        self.assertEqual(e.key, "handoff/plan-cli")
        stale = calm.step(e, "\r", ["handoff/plan-site"])  # plan-cli was answered or withdrawn meanwhile
        self.assertTrue(stale.stale and not stale.sent)
        self.assertTrue(calm.step(calm.Entry("decide", "", 2), "1", []).stale)

    def test_the_prompt_range_is_the_rows_shown_and_a_long_line_keeps_its_end_on_screen(self) -> None:
        self.assertIn("decide 1-4:", calm.prompt(calm.Entry("decide", "", 4), 80))
        line = calm.prompt(calm.Entry("steer", "x" * 300 + "THE END"), 40)
        self.assertLessEqual(len(line), 40)
        self.assertIn("THE END_", line)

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


def at(e: dict, now: float, ago: float) -> dict:
    return {**e, "t": iso(now - ago)}


def join(seat: str, n: int, now: float, ago: float) -> dict:
    return at({"v": 2, "seq": 0, "t": None, "fleet": "f", "kind": "seat.join", "task": None, "agent": seat, "trace": None, "body": {"seat": f"s{n}", "agent": seat, "role": "local", "harness": "claude", "token_hash": f"t{n}"}}, now, ago)


class TtyCase(unittest.TestCase):
    """A throwaway fleet in a temp TZ_HOME and the real CLI on a pty."""

    def events(self, now: float) -> list[dict]:
        return []

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="tzc")
        folder = os.path.join(self.tmp, "f")
        os.makedirs(folder)
        self.now = now = time.time()
        events = [join("me", 1, now, 5000), *self.events(now)]
        with open(os.path.join(folder, "log.jsonl"), "w") as f:
            f.write("".join(json.dumps({**e, "seq": i + 1}) + "\n" for i, e in enumerate(events)))
        self.env = {**os.environ, "PYTHONPATH": SRC, "TZ_HOME": self.tmp, "HOME": self.tmp, "TZ_FLEET": "f", "TZ_AGENT": "me", "TZ_SEAT_FILE": os.path.join(self.tmp, "seat.json"), "TERM": "xterm"}
        self.env.pop("NO_COLOR", None)

    def tearDown(self) -> None:
        subprocess.run([sys.executable, "-m", "tz", "stop", "-f", "f"], env=self.env, capture_output=True, timeout=20)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def tz(self, *args: str, agent: str | None = None) -> subprocess.CompletedProcess[str]:
        env = {**self.env, **({"TZ_AGENT": agent, "TZ_SEAT_FILE": os.path.join(self.tmp, f"seat-{agent}.json")} if agent else {})}
        return subprocess.run([sys.executable, "-m", "tz", *args], capture_output=True, text=True, env=env, timeout=30, cwd=self.tmp)

    def pty(self, args: list[str], steps: list[tuple[float, bytes]] = (), rows: int = 40, cols: int = 100, **env: str) -> str:
        """Run `tz <args>` on a terminal. Each step waits, then types its bytes. Returns what was drawn."""
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        proc = subprocess.Popen([sys.executable, "-m", "tz", *args], stdin=slave, stdout=slave, stderr=subprocess.PIPE, env={**self.env, **env})
        os.close(slave)
        chunks: list[bytes] = []

        def drain(seconds: float) -> bool:
            end = time.time() + seconds
            while time.time() < end:
                if select.select([master], [], [], max(0.0, end - time.time()))[0]:
                    try:
                        data = os.read(master, 65536)
                    except OSError:
                        return False
                    if not data:
                        return False
                    chunks.append(data)
            return True

        try:
            alive = drain(0.0 if steps else 30.0)
            for delay, data in steps:
                alive = drain(delay)
                if data:
                    os.write(master, data)
            if steps:
                drain(1.0)
                os.write(master, b"\x1b")  # close a prompt left open, so q quits
                drain(0.3)
                os.write(master, b"q")
                drain(1.5)
            proc.wait(timeout=20)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            os.close(master)
        self.assertEqual(proc.returncode, 0, proc.stderr.read().decode())
        proc.stderr.close()
        return b"".join(chunks).decode("utf-8", "replace").replace("\r\n", "\n")

    def run_tty(self, *args: str, **env: str) -> str:
        return self.pty(["world", *args], **env)

    def log_bytes(self) -> int:
        return os.path.getsize(os.path.join(self.tmp, "f", "log.jsonl"))


class Terminal(TtyCase):
    """The real CLI on a throwaway fleet: a terminal gets the calm screen, a pipe the one line of JSON it always got."""

    def events(self, now: float) -> list[dict]:
        return [at(ask_handoff(0, "plan-cli", None), now, 600), at(put(0, "lead", "contract/now", "NOW", 0), now, 3 * 3600 + 600), at(put(0, "lead", "contract/two", "TWO", 0), now, 3 * 3600 + 601)]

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
        for argv in (["world", "--agent"], ["world", "--json"], ["world"], ["history"]):
            with mock.patch.dict(os.environ, self.env):
                self.assertNotIn("tz.ui.calm", loaded(argv))


class Cursor(TtyCase):
    def events(self, now: float) -> list[dict]:
        return [join("other", 2, now, 300), at(put(0, "other", "handoff/other", json.dumps({"v": 1, "next": "pick up the gateway"}), 0), now, 120)]  # a handoff with no question: no row on the calm screen

    def test_a_handoff_the_screen_does_not_show_is_still_new_to_tz_brief(self) -> None:
        self.assertIn("thinkzero", self.run_tty(NO_COLOR="1"))
        brief = self.tz("brief", "--keep")
        self.assertEqual(brief.returncode, 0, brief.stdout + brief.stderr)  # exit 1 would mean nothing new: calm had marked it read
        self.assertIn("pick up the gateway", brief.stdout)


class Roster(TtyCase):
    """Who is working, and what the hidden line counts, on a fleet with a lapsed claim, an old ask, a quiet seat and a closed one."""

    def events(self, now: float) -> list[dict]:
        gone = at({"v": 2, "seq": 0, "t": None, "fleet": "f", "kind": "seat.gone", "task": None, "agent": "left", "trace": None, "body": {"seat": "s5", "agent": "left", "why": "done", "closed": True}}, now, 20)
        return [
            join("busy", 2, now, 4000), at(put(0, "busy", "note/x", "hi", 0), now, 90),
            join("quiet1", 3, now, 200000), at(put(0, "quiet1", "claim/quiet1/wt/old/", "edit", 0), now, 86400),  # its claim lapsed a day ago; at two days it leaves the screen
            join("quiet2", 4, now, 300000), at(put(0, "quiet2", "ask/quiet1/quiet2-1", "an old question", 0), now, 3 * 86400),
            join("left", 5, now, 4000), at(put(0, "left", "note/y", "bye", 0), now, 60), gone,
        ]

    def test_hidden_counts_old_asks_lapsed_claims_and_quiet_seats_and_only_busy_works(self) -> None:
        c = calm.load("f", self.tmp, "me", {}, self.now)
        self.assertEqual([s.seat for s in c.seats], ["busy"])
        self.assertEqual(c.asks, [])
        self.assertEqual({k: v for k, v in c.hidden.items() if v}, {"lapsed claims": 1, "asks older than a day": 1, "blocked or assigned for over a day": 1, "finished seats": 1, "quiet seats": 1})  # quiet2 waits on quiet1, the seat that left is finished
        for words in ("1 lapsed claim", "1 ask older than a day", "1 seat blocked or assigned for over a day", "1 finished seat", "1 quiet seat"):
            self.assertIn(words, calm.frame(c, 120))

    def test_a_seat_that_left_is_not_working_even_a_minute_after_it_acted(self) -> None:
        self.assertNotIn("left", [s.seat for s in calm.load("f", self.tmp, "me", {}, self.now).seats])


class LiveKeys(TtyCase):
    def events(self, now: float) -> list[dict]:
        return [at(ask_handoff(0, "plan-cli", None), now, 600)]

    def keys(self, *steps: tuple[float, bytes]) -> str:
        return self.pty(["live", "-n", "0.5"], list(steps), rows=30)

    def test_a_character_split_between_two_reads_is_not_lost(self) -> None:
        out = self.keys((1.5, b"s"), (0.5, "日".encode()[:2]), (0.7, "日".encode()[2:] + "本".encode()), (0.7, b"\x1b"))
        self.assertIn("steer: 日本_", out)

    def test_a_multi_line_paste_sends_nothing(self) -> None:
        before = self.log_bytes()
        out = self.keys((1.5, b"s"), (0.5, b"first\nsecond\nthird\n"), (0.7, b""))
        self.assertIn("steer: first second third _", out)
        self.assertEqual(self.log_bytes(), before)

    def test_esc_cancels_a_line_and_nothing_is_written(self) -> None:
        before = self.log_bytes()
        self.keys((1.5, b"d"), (0.5, b"some answer"), (0.5, b"\x1b"), (0.5, b"d"), (0.5, b"\r"), (0.5, b"x\x1b"))  # one decision waits, so d goes straight to the answer
        self.assertEqual(self.log_bytes(), before)

    def test_enter_in_the_live_loop_answers_the_decision_once(self) -> None:
        out = self.keys((1.5, b"d"), (0.5, b"go left"), (0.5, b"\r"), (4.0, b""))
        state = handoff.fold_now("f", self.tmp)
        self.assertEqual(state["answered"]["handoff/plan-cli"]["text"], "go left")
        with open(os.path.join(self.tmp, "f", "log.jsonl")) as f:
            self.assertEqual(sum(1 for line in f if '"steer/now"' in line), 1)
        self.assertIn("ok steer", out)  # the status line says what happened

    def test_a_real_send_writes_the_steer_and_an_answer_settles_the_decision(self) -> None:
        from tz.cli import live

        entry = calm.Entry("decide", "release after PR3", 1, "handoff/plan-cli", sent=True)
        said = live.send("f", self.tmp, entry)
        self.assertTrue(said.startswith("ok steer"), said)
        state = handoff.fold_now("f", self.tmp)
        self.assertIsNone(state["direction"])  # an answer settles its handoff, not the fleet direction
        self.assertEqual(state["answered"]["handoff/plan-cli"]["text"], "release after PR3")
        self.assertIn("refused" if False else "no handoff", live.send("f", self.tmp, calm.Entry("decide", "x", 1, "handoff/nope", sent=True)))


if __name__ == "__main__":
    unittest.main()

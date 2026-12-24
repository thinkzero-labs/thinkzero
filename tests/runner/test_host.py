"""`tz host` against stand-ins for Codex's app-server (a real socket) and the claude CLI (a real process), on a clock the tests move."""
import contextlib, json, os, random, subprocess, sys, tempfile, threading, time, types, unittest
from unittest import mock

from tz.cli import wake
from tz.core import Caller, Fleet
from tz.daemon import asks
from tz.daemon.autostart import session_seat
from tz.daemon.leases import sweep
from tz.daemon.server import FaceServer
from tz.runner import host, host_harness, keep

from .fake_codex import Server

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.abspath(os.path.join(HERE, "..", "..", "src"))  # these run tz in other folders


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir="/tmp" if os.path.isdir("/tmp") else None)
        self.addCleanup(self.tmp.cleanup)
        self.dir = os.path.realpath(self.tmp.name)
        self.messages = []; self.box, self.said, self.owes, self.now, self.joined = {}, [], 0, 1000.0, []
        self.seq = 0
        self.addCleanup(lambda: self.assertFalse([x for x in self.said if any(e in x for e in ("TypeError", "NameError", "AttributeError", "KeyError"))]))

    def passes(self, n, dt):
        out = []
        for _ in range(n):
            self.now += dt; out += self.host.step()
        return out

    def make(self, harness, h):
        self.h = h
        self.host = host.Host(self.dir + "/host", {harness: h}, lambda s: list(self.box.get(s, [])), self.said.append, lambda s: self.owes, lambda rec: self.joined.append(rec["seat"]), lambda: self.now, lambda rec, text: self.messages.append((rec["seat"], text)))
        self.spec = {"seat": "bob", "harness": harness, "cwd": self.dir, "env": {"TZ_FLEET": "f", "TZ_AGENT": "bob"}, "relay": ["py", "-m", "tz", "relay"], "args": ["--allowedTools", "Bash(tz *)"]}
        return self.host.start(self.spec, "First task.")

    def send(self, text, ask=True):
        self.seq += 1
        self.box.setdefault("bob", []).append({"from": "boss", "ask": ask, "seq": self.seq, "head": text, "id": f"m{self.seq}"})

    def row(self):
        return self.host.ls()[0]


class CodexTest(Base):
    def setUp(self):
        super().setUp()
        self.srv = Server(self.dir + "/app-server-control/app-server-control.sock")
        self.addCleanup(self.srv.down)
        self.rec = self.make("codex", host_harness.Codex(self.dir, binary="true"))
        self.t = self.srv.threads[self.rec["session"]]
        self.set("idle")

    def set(self, kind, *flags):
        self.t["status"] = {"type": kind} | ({"activeFlags": list(flags)} if kind == "active" else {})

    def test_wake_while_idle_is_one_turn_in_the_same_session(self):
        self.send("What is the codename?")
        self.assertEqual(self.host.step(), ["bob"])
        self.assertEqual(len(self.srv.threads), 1)
        self.assertEqual(len(self.t["turns"]), 2)
        self.assertIn("What is the codename?", self.t["turns"][1])

    def test_no_mail_no_wake(self):
        self.assertEqual([self.host.step() for _ in range(3)], [[], [], []])
        self.assertEqual(len(self.t["turns"]), 1)

    def test_mid_turn_holds_then_wakes_once(self):
        self.set("active"); self.send("later")
        self.assertEqual([self.host.step(), self.host.step()], [[], []])
        self.assertIn("mid-turn", self.row()["note"])
        self.set("idle")
        self.assertEqual(self.host.step(), ["bob"])
        self.assertEqual((len(self.t["turns"]), self.row()["note"]), (2, ""))

    def test_permission_prompt_holds_and_is_never_answered(self):
        self.set("active", "waitingOnApproval"); self.send("hello")
        for _ in range(5):
            self.assertEqual(self.host.step(), [])
        self.assertEqual((self.row()["state"], len(self.t["turns"])), ("prompt", 1))
        self.assertIn("person", self.row()["note"])
        self.assertLessEqual(set(self.srv.calls), {"initialize", "thread/start", "turn/start", "thread/read", "thread/resume"})
        self.assertEqual(self.srv.answers, [])
        self.set("idle")
        self.assertEqual(self.host.step(), ["bob"])

    def test_double_wake_is_one_turn(self):
        self.send("one"); self.send("two")
        self.assertEqual([self.host.step(), self.host.step()], [["bob"], []])  # busy with it now
        self.assertEqual(len(self.t["turns"]), 2)
        self.assertTrue("one" in self.t["turns"][1] and "two" in self.t["turns"][1])

    def test_mail_that_comes_during_the_turn_gets_its_own_wake(self):
        self.send("one"); self.host.step()
        self.box["bob"] = []; self.send("two"); self.host.step()
        self.set("idle")
        self.assertEqual(self.host.step(), ["bob"])
        self.assertIn("two", self.t["turns"][2])

    def test_crash_keeps_the_mail_and_reloads_the_session_with_its_tools(self):
        self.srv.crash(); self.send("still there?")
        self.assertEqual((self.host.step(), self.row()["state"]), ([], "closed"))
        self.assertIn("wake failed", self.row()["note"])
        self.srv.up(); self.now += host.BACKOFF
        self.assertEqual(self.host.step(), ["bob"])
        self.assertEqual(self.t["opts"]["config"]["mcp_servers"]["tz"]["env"]["TZ_AGENT"], "bob")
        self.assertEqual(len(self.srv.threads), 1)

    def test_unread_mail_is_tried_at_once_after_20_s_and_after_an_hour_then_a_person_is_told(self):
        self.srv.lag = True; self.send("hi"); woke = []  # the turn ends at once, as at a usage limit
        for t in range(0, 24 * 3600, 20):
            self.now = 1000.0 + t; woke += [t] if self.host.step() else []
            if t == 1800:
                self.assertIn("One more try within the hour", self.row()["note"])
        self.assertEqual(woke, [0, 20, 3620])
        self.assertEqual(len([x for x in self.said if "One more try" in x]), 6)  # not after the last one
        self.assertIn("3 wakes and the mail is still unread", self.said[-1])

    def test_a_refused_turn_spends_no_try_and_is_woken_once_it_works(self):
        self.srv.deny = True; self.send("hi"); self.passes(60, 5)
        self.assertEqual(self.host.get("bob")["tries"], 0)
        self.assertIn("usage limit", self.row()["note"])
        self.srv.deny = False
        self.assertEqual(self.passes(60, 10), ["bob"])

    def test_one_seat_that_fails_in_a_new_way_does_not_stop_the_others(self):
        self.host.start({**self.spec, "seat": "amy"}, "x"); inner = self.host.mail
        def mail(seat):
            if seat == "amy": raise RuntimeError("log is damaged")
            return inner(seat)
        self.host.mail = mail; self.send("hi")
        self.assertEqual(self.host.step(), ["bob"])
        self.assertIn("! cannot read amy's mail: RuntimeError: log is damaged", self.said)
        self.host.mail = inner; self.box["amy"] = [{"from": "boss", "seq": 9, "head": "x"}]; self.send("more"); self.set("idle"); self.now += 100
        wake = self.h.wake
        def bad(rec, *a):
            if rec["seat"] == "amy": raise ZeroDivisionError("odd")
            return wake(rec, *a)
        self.h.wake = bad
        self.box["bob"] = self.box["bob"][-1:]
        for t in self.srv.threads.values(): t["status"] = {"type": "idle"}
        self.assertEqual(self.host.step(), ["bob"])
        self.assertIn("ZeroDivisionError", self.row()["note"])  # amy's row: ls shows it too

    def test_a_seat_that_reads_its_mail_and_then_stops_at_a_prompt_is_shown_and_told_once(self):
        self.send("hi"); self.host.step(); self.box["bob"] = []; self.passes(5, 1)
        self.set("active", "waitingOnApproval")
        self.assertIn("answer a prompt", self.row()["note"])  # ls sees it even when no loop runs
        self.passes(300, 10)
        self.assertEqual(self.messages, [("bob", host.PROMPT)])
        self.assertEqual((self.srv.answers, len(self.t["turns"])), ([], 2))
        self.set("active"); self.passes(1, 1); self.assertEqual(self.row()["note"], "")
        self.set("active", "waitingOnApproval"); self.passes(20, 10)
        self.assertEqual(len(self.messages), 2)  # another prompt

    def test_a_prompt_a_person_answers_at_once_sends_nothing(self):
        self.set("active", "waitingOnApproval"); self.passes(5, 10); self.set("active"); self.passes(20, 10)
        self.assertEqual(self.messages, [])

    def test_a_message_that_fails_is_tried_again_later(self):
        n = []
        def tell(rec, text):
            n.append(self.now)
            if len(n) == 1: raise OSError("no daemon")
        self.host.tell = tell; self.set("active", "waitingOnApproval"); self.passes(200, 10)
        self.assertEqual((len(n), n[1] - n[0]), (2, host.REMIND))

    def test_the_daily_cap_holds_whatever_the_seat_reads(self):
        self.host.cap = 4; woke = 0
        for _ in range(30):
            self.box["bob"] = []; self.set("idle"); self.send("ping"); woke += len(self.passes(1, 60))
        self.assertEqual(woke, 4)
        self.assertIn("cap reached (4 wakes in 24 hours)", self.row()["note"])
        self.assertEqual(len(self.messages), 0 if host.TELL > 1800 else 1)
        self.assertEqual(self.passes(1, 86400), ["bob"])

    def test_the_cap_does_not_start_again_at_midnight(self):
        self.host.cap = 4; self.now = time.mktime((2026, 12, 21, 23, 0, 0, 0, 0, -1)); woke = []
        for _ in range(23 * 4):  # all night and the next day, mail every 15 minutes
            self.box["bob"] = []; self.set("idle"); self.send("ping"); woke += [self.now] * len(self.passes(1, 900))
        self.assertEqual(len(woke), 4)
        for _ in range(8):
            self.box["bob"] = []; self.set("idle"); self.send("ping"); woke += [self.now] * len(self.passes(1, 900))
        self.assertGreater(len(woke), 4)
        self.assertTrue(all(sum(1 for t in woke if a <= t < a + 86400) <= 4 for a in woke))

    def test_a_loop_that_dies_after_every_wake_pays_for_three_turns(self):
        self.srv.lag = True; self.send("hi"); woke = 0
        for _ in range(500):  # a new loop each time, with nothing but the saved file
            self.host = host.Host(self.dir + "/host", self.host.harnesses, lambda s: list(self.box.get(s, [])), self.said.append, clock=lambda: self.now)
            woke += len(self.passes(1, 60))
        self.assertEqual(woke, 3)

    def test_a_prompt_or_a_long_turn_after_a_wake_is_said(self):
        self.send("hi"); self.host.step(); self.set("active", "waitingOnApproval"); self.host.step()
        self.assertIn("answer a prompt", self.row()["note"])
        self.set("active"); self.now += 600; self.host.step()
        self.assertEqual(self.row()["note"], "")
        self.now += host.LATER; self.host.step()
        self.assertIn("over an hour", self.said[-1])

    def test_a_wake_that_cannot_be_recorded_is_not_sent(self):
        save = self.host.save
        def full(rec): raise OSError("disk full")
        self.host.save = full; self.send("hi")
        self.assertEqual((self.passes(30, 20), len(self.t["turns"])), ([], 1))
        self.assertIn("disk full", self.said[0])
        self.host.save = save
        self.assertEqual(self.passes(1, 20), ["bob"])

    def test_steady_mail_to_a_seat_that_never_reads_stops_after_three_wakes_and_is_told_once(self):
        self.srv.lag = True; woke = 0
        for _ in range(24 * 60):
            self.send("news"); woke += len(self.passes(1, 60))
        self.assertEqual(woke, 3)
        self.assertIn("3 wakes and the mail is still unread", self.row()["note"])
        self.assertEqual(len(self.messages), 1)
        self.box["bob"] = []; self.passes(1, 60); self.send("after it read")
        self.assertEqual(self.passes(1, 60), ["bob"])

    def test_the_loop_outlives_a_failing_pass_and_a_closed_terminal(self):
        def closed(text): raise BrokenPipeError
        self.host._say = closed; step, n = self.host.step, []
        def bad(): n.append(1); raise MemoryError
        self.host.step = bad
        def nap(s):
            if len(n) == 3: raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.host.run(1, nap)

    def test_a_restarted_host_does_not_wake_twice(self):
        self.send("one"); self.host.step()
        again = host.Host(self.dir + "/host", {"codex": self.h}, self.host.mail, self.said.append)
        self.assertEqual(again.step(), [])
        self.assertEqual(len(self.t["turns"]), 2)

    def test_read_but_unanswered_ask_shows(self):
        self.owes = 1
        self.assertIn("owes 1", self.row()["note"])

    def test_start_joins_the_seat_so_mail_can_reach_it(self):
        self.assertEqual(self.joined, ["bob", "bob"])  # again once it has a session, so tz's hooks in Codex act as bob

    def test_a_thread_that_cannot_be_read_holds(self):
        self.set("active", "waitingOnApproval"); self.srv.fail_read = True; self.send("hi")
        self.assertEqual((self.host.step(), len(self.t["turns"])), ([], 1))
        self.assertEqual((self.row()["state"], self.row()["open"]), ("unknown", None))
        self.assertIn("cannot tell", self.row()["note"])
        self.srv.fail_read = False; self.set("idle")
        self.assertEqual((self.host.step(), self.row()["note"]), (["bob"], ""))

    def test_a_thread_that_reaches_a_prompt_after_the_look_gets_no_turn(self):
        self.srv.after_read = {"type": "active", "activeFlags": ["waitingOnApproval"]}; self.send("hi")
        self.assertEqual((self.host.step(), len(self.t["turns"])), ([], 1))

    def test_status_that_lags_after_a_wake_does_not_wake_again(self):
        self.srv.lag = True; self.send("hi")
        self.assertEqual([self.host.step() for _ in range(4)], [["bob"], [], [], []])

    def test_one_bad_seat_file_does_not_stop_the_others(self):
        for seat, text in (("zed", "{"), ("zoe", "{}"), ("zak", "[]")):
            with open(f"{self.dir}/host/{seat}.json", "w") as fh:
                fh.write(text)
        self.send("hi")
        self.assertEqual((self.host.step(), self.host.step()), (["bob"], []))
        self.assertEqual([len([x for x in self.said if seat in x]) for seat in ("zed", "zoe", "zak")], [1, 1, 1])

    def test_stop_waits_for_the_pass_and_is_not_undone(self):
        inner, ts = self.host.mail, []
        def mail(seat):
            if not ts:
                ts.append(threading.Thread(target=self.host.stop, args=("bob",))); ts[0].start(); ts[0].join(0.2)
            return inner(seat)
        self.host.mail = mail; self.send("hi"); self.host.step(); ts[0].join()
        self.assertEqual((self.host.recs(), self.host.step()), ([], []))

    def test_two_starts_at_once_make_one_session(self):
        out = []
        def go():
            try: out.append(self.host.start({**self.spec, "seat": "zed"}, "x")["seat"])
            except host.HostError as err: out.append(str(err))
        ts = [threading.Thread(target=go) for _ in range(2)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual((len(self.srv.threads), out.count("zed")), (2, 1))

    def test_one_session_per_seat_and_safe_names(self):
        with self.assertRaises(host.HostError):
            self.host.start(dict(self.rec), "again")
        with self.assertRaises(host.HostError):
            self.host.get("../bob")


class ClaudeTest(Base):
    def setUp(self):
        super().setUp()
        self.file = self.dir + "/claude.json"
        os.environ["FAKE_CLAUDE"] = self.file
        self.addCleanup(os.environ.pop, "FAKE_CLAUDE", None)
        self.rec = self.make("claude", host_harness.Claude(HERE + "/fake_claude.py", lambda: self.now))
        self.h.nap = self.h.every = 0
        self.set(status="idle", state="done")

    def db(self):
        with open(self.file) as fh:
            return json.load(fh)

    def set(self, **kw):
        db = self.db(); db["s"][0].update(kw); db.update({k: v for k, v in kw.items() if k == "broken"})
        with open(self.file, "w") as fh:
            json.dump(db, fh)

    def ctl(self, **kw):
        db = self.db(); db["ctl"] = kw
        with open(self.file, "w") as fh:
            json.dump(db, fh)

    def called(self, what):
        return [c for c in self.db()["calls"] if what in c]

    def kill(self, **kw):
        self.set(pid=None, status=None, **kw)

    def running(self):
        return [s["id"] for s in self.db()["s"] if s["pid"]]

    def test_idle_session_is_left_to_its_own_hook(self):
        self.send("hi")
        self.assertEqual([self.host.step() for _ in range(3)], [[], [], []])
        self.assertEqual((self.running(), len(self.db()["s"][0]["prompts"])), (["00000001"], 1))

    def test_mid_turn_and_prompt_hold(self):
        self.send("hi")
        for status, state in (("busy", "working"), ("waiting", "prompt")):
            self.set(status=status); self.now += 100
            self.assertEqual((self.host.step(), self.row()["state"]), ([], state))
        self.assertFalse([c for c in self.db()["calls"] if "--resume" in c or c[0] == "stop"])

    def test_stopped_session_resumes_with_no_flags_under_its_own_id(self):
        self.kill(state="stopped"); self.send("hi")
        self.assertEqual(self.host.step(), ["bob"])
        call = next(c for c in self.db()["calls"] if "--resume" in c)
        self.assertEqual(call[:3], ["--bg", "--resume", self.rec["session"]])
        self.assertEqual((len(call), len(self.db()["s"])), (4, 1))

    def test_killed_session_is_not_resumed_until_it_settles(self):
        self.kill(state="done", reviving=True); self.send("hi")
        self.assertEqual([self.host.step(), self.host.step()], [[], []])
        self.assertEqual(len(self.db()["s"]), 1)  # no copy in the gap
        self.set(reviving=False); woke = []
        for _ in range(4):
            self.now += host_harness.SETTLE / 4; woke.append(self.host.step())
        self.assertEqual(woke, [[], [], [], ["bob"]])
        self.assertEqual(len(self.db()["s"]), 1)

    def test_open_session_that_does_not_read_is_never_stopped_and_shows_a_way_out(self):
        self.send("hi"); self.host.step(); self.now += host.QUIET + 1
        self.assertEqual(self.host.step(), [])
        self.assertIn(f"claude stop {self.rec['session'][:8]}", self.row()["note"])
        self.assertFalse(self.called("stop") + self.called("--resume"))
        self.kill(state="stopped")  # the person did what the note says
        self.assertEqual((self.host.step(), len(self.db()["s"])), (["bob"], 1))

    def test_a_hook_that_paces_its_wakes_is_not_an_alarm_until_its_time_is_up(self):
        self.host.hooked = lambda: {"bob"}
        self.set(status="idle"); self.send("one more")
        self.passes(30, 20)
        self.assertIn("tz's Stop hook holds this mail for now", self.row()["note"]); self.assertEqual(self.messages, [])
        self.passes(10, 20)
        self.assertIn("claude stop", self.row()["note"]); self.assertEqual(len(self.messages), 1)

    def test_no_list_or_no_row_or_a_new_status_holds(self):
        self.send("hi")
        for ctl, status in (({"fail": 1}, "busy"), ({"hide": 1}, "waiting"), ({"warn": 1}, "busy"), ({}, "compacting")):
            with self.subTest(ctl=ctl, status=status):
                self.set(status=status); self.ctl(**ctl); self.now += 100
                self.assertEqual(([self.host.step() for _ in range(5)], self.row()["state"]), ([[]] * 5, "unknown"))
                self.assertIn("cannot tell", self.row()["note"])
        self.assertFalse(self.called("stop") + self.called("--resume"))

    def test_a_second_kill_settles_again(self):
        self.kill(state="done"); self.send("a"); self.host.step()
        self.box["bob"] = []; self.host.step()
        self.set(pid=1001, status="idle")  # nobody looks at this seat now, and Claude Code revives it
        for _ in range(10):
            self.now += 5; self.host.step()
        self.kill(state="done", reviving=True); self.send("b")
        self.assertEqual((self.host.step(), self.called("--resume")), ([], []))

    def test_a_session_that_opens_after_the_look_is_not_resumed(self):
        self.kill(state="stopped"); self.send("hi"); inner = self.h.states
        def states(recs):
            out = inner(recs); self.set(pid=1001, status="busy"); return out  # a person opened it just now
        self.h.states = states
        self.assertEqual((self.host.step(), self.called("--resume")), ([], []))

    def test_slow_passes_still_settle(self):
        self.kill(state="done"); self.send("hi")
        self.assertEqual(self.passes(4, 10), ["bob"])

    def test_a_held_seat_is_named_again_with_its_unread_count_and_a_way_out(self):
        self.set(status="busy"); self.ctl(hide=1); self.send("one"); self.host.step(); self.send("two"); self.passes(60, 60)
        self.assertEqual(sum(t.startswith("! ") for t in self.said), 1)  # a notification, once
        self.assertEqual(len(self.said), 8)  # and here at once, then every 10 minutes for an hour
        self.assertIn("run stop bob, then start it again (2 unread)", self.said[-1])

    def failing(self, until, more=False):
        """Seconds at which a wake was tried. Jumps to each next try, and looks once just before it."""
        at, began = [], self.now
        while self.now < began + until:
            if more: self.send("more")
            n = len(self.called("--resume")); self.host.step(); at += [self.now - began] * (len(self.called("--resume")) - n)
            due = self.host.get("bob")["after"]
            if due - 1 > self.now:
                n = len(self.called("--resume")); self.now = due - 1; self.host.step(); self.assertEqual(len(self.called("--resume")), n)
            self.now = due if due > self.now else self.now + 600
        return at

    def test_a_failure_backs_off_to_a_few_tries_a_day_and_never_overflows(self):
        for more in (False, True):  # newer mail does not bring the next try forward once a person has been told
            self.kill(state="stopped"); self.set(broken=True); self.send("hi"); began = self.now; at = self.failing(3 * host.DAY, more)
            self.assertEqual(at[:7], [0, 15, 45, 105, 225, 465, 945])  # a short outage is still over soon
            days = [sum(d * host.DAY <= t < (d + 1) * host.DAY for t in at) for d in range(3)]
            self.assertLessEqual(days[0], 15); self.assertLessEqual(max(days[1:]), 4)
            self.set(broken=False); self.box["bob"] = []; self.now += 60; self.host.step(); self.now += 60
        self.set(broken=True); self.send("hi"); self.host.step()
        self.host.save({**self.host.get("bob"), "fails": 5000, "after": 0}); self.host.step(); rec = self.host.get("bob")
        self.assertEqual((rec["fails"], rec["after"] - self.now), (5001, host.MAX_BACKOFF))
        self.assertIn(time.strftime("next try at %H:%M:", time.localtime(rec["after"])), self.row()["note"])
        self.set(broken=False); self.send("urgent"); self.now = rec["after"]
        self.assertEqual((self.host.step(), self.host.get("bob")["fails"]), (["bob"], 0))  # it recovers with nobody there

    def test_a_person_who_opens_the_seat_or_runs_the_host_again_gets_a_new_try_soon(self):
        self.kill(state="stopped"); self.set(broken=True); self.send("hi"); self.failing(host.DAY); n = len(self.messages)
        self.now = self.host.get("bob")["after"] - 3600; self.host.again("bob")
        self.assertEqual((self.host.step(), self.row()["note"]), ([], ""))
        t = len(self.called("--resume")); self.passes(19, 1); self.assertEqual(len(self.called("--resume")), t)  # it may be opening right now, and a resume would make a copy
        self.now += 1; self.assertEqual(self.failing(600)[:3], [0, 15, 45]); self.assertEqual(len(self.messages), n + 1)  # still broken, so it is said again
        self.host.again("bob"); self.set(broken=False); self.assertEqual(self.passes(22, 1), ["bob"])

    def test_opening_a_seat_that_never_reads_buys_no_wakes(self):
        self.kill(state="stopped"); self.send("hi")
        for _ in range(10):
            self.passes(3, 3700); self.kill(state="stopped"); self.host.again("bob")
        self.assertEqual(len(self.called("--resume")), host.TRIES)

    def test_wakes_that_keep_failing_reach_a_person_once_and_stay_under_the_cap(self):  # each may have been a paid turn
        for steady in (False, True):
            self.said.clear(); self.messages.clear(); self.kill(state="stopped"); self.set(broken=True); self.send("hi")
            began, n = self.now, len(self.called("--resume"))
            while self.now < began + 86000:
                if steady: self.send("more")
                self.passes(1, 600)
            self.assertLessEqual(len(self.called("--resume")) - n, host.CAP)
            self.assertEqual((sum("needs a person" in t for t in self.said), len(self.messages)), (1, 1))
            self.assertIn("wake failed", self.messages[0][1])
            self.set(broken=False); self.box["bob"] = []; self.now += 2 * 86400; self.host.step(); self.send("after"); self.assertEqual(self.passes(2, 60), ["bob"])

    def test_stop_ends_the_wakes_even_when_claude_does_not_answer(self):
        self.ctl(fail=1)
        self.assertIn(self.rec["session"], self.host.stop("bob"))
        self.assertEqual(self.host.recs(), [])

    def test_a_held_seat_is_listed_every_5_s_not_every_pass(self):
        self.h.every = 5.0; self.set(status="busy"); self.send("hi"); n = len(self.called("agents")); self.passes(20, 1)
        self.assertEqual(len(self.called("agents")) - n, 4)

    def test_a_kill_after_a_long_gap_settles_again(self):
        self.kill(state="done"); self.send("a"); self.host.step()
        self.now += 3600; self.kill(state="done", reviving=True)  # the Mac slept, and it ran and died again meanwhile
        self.assertEqual((self.host.step(), self.called("--resume")), ([], []))

    def test_a_list_that_lags_after_a_resume_does_not_resume_again(self):
        self.kill(state="stopped"); self.send("hi")
        self.assertEqual(self.host.step(), ["bob"])
        self.ctl(lag=1); self.set(state="stopped"); self.send("more")
        for _ in range(5):
            self.now += 1; self.host.step()
        self.assertEqual(len(self.called("--resume")), 1)

    def test_a_copy_is_stopped_whatever_claude_prints(self):
        self.ctl(word="started in background"); self.kill(state="stopped", reviving=True); self.send("hi")
        self.assertEqual((self.host.step(), self.running()), ([], []))
        self.assertIn("copy", self.row()["note"])

    def test_a_session_someone_else_starts_meanwhile_is_not_taken_for_a_copy(self):
        self.kill(state="stopped"); self.ctl(word="started in background"); self.send("hi"); run = self.h._run
        def also(args, cwd, *timeout):
            out = run(args, cwd, *timeout)
            if "--resume" in args:
                db = self.db()
                for name in self.new:
                    sid = f"aaaa{len(db['s']):04}"; db["s"].append({**db["s"][0], "id": sid, "sessionId": sid + "-1", "name": name, "pid": 77})
                with open(self.file, "w") as fh:
                    json.dump(db, fh)
            return out
        self.h._run = also; self.new = ["my own work", "tz-host-bob", "tz: 1 unread message(s) for you, seat bob2: - from boss (ask): hi"]; self.host.step()
        self.assertEqual((self.running(), self.called("stop")), (["00000001", "aaaa0001", "aaaa0002", "aaaa0003"], []))
        self.new = ["tz: 2 unread message(s) for you, seat bob: - from boss", "tz: 2 unread message(s) for y…"]; self.set(pid=None, status=None, state="stopped"); self.send("more"); self.passes(1, 30)
        self.assertEqual(sorted(c[1] for c in self.called("stop")), ["aaaa0004", "aaaa0005"])  # every copy, not only the first

    def test_a_session_that_was_there_before_the_wake_is_never_stopped(self):
        self.kill(state="stopped"); db = self.db(); db["s"].append({**db["s"][0], "id": "0000aaaa", "sessionId": "0000aaaa-1", "name": "my own work", "pid": 77})
        with open(self.file, "w") as fh:
            json.dump(db, fh)
        self.ctl(says="0000aaaa"); self.send("hi"); self.host.step()
        self.assertEqual((self.called("stop"), "cannot read" in self.row()["note"]), ([], True))

    def test_copies_stop_after_three_and_back_off(self):
        self.kill(state="stopped", reviving=True); self.send("hi")
        for _ in range(100):
            self.host.step(); self.now += 1
        self.assertLessEqual(len(self.db()["s"]) - 1, host.TRIES)
        for _ in range(20):
            self.now += host.MAX_BACKOFF; self.host.step()
        self.assertEqual(len(self.db()["s"]) - 1, host.TRIES)

    def test_a_start_that_is_not_listed_is_said_and_not_doubled(self):
        self.host.stop("bob"); self.set(name="old"); self.ctl(fail_after_start=1)
        db = self.db(); db["calls"] = []
        with open(self.file, "w") as fh:
            json.dump(db, fh)
        for text in ("does not list it", "already runs"):
            with self.assertRaisesRegex(host.HostError, text):
                self.host.start(self.spec, "again")
            self.ctl()
        self.assertEqual(len(self.running()), 1)

    def test_a_copy_is_stopped_at_once_and_the_mail_stays(self):
        self.kill(state="stopped", reviving=True); self.send("hi")
        self.assertEqual(self.host.step(), [])
        self.assertEqual(self.running(), [])
        self.assertIn("copy", self.row()["note"])
        self.set(reviving=False); self.now += host.AGAIN
        self.assertEqual(self.host.step(), ["bob"])

    def test_failed_resume_spends_no_try(self):
        self.kill(state="stopped"); self.set(broken=True); self.send("hi")
        for _ in range(100):
            self.assertEqual(self.host.step(), []); self.now += 1
        self.assertLessEqual(len(self.called("--resume")), 4)  # at 0, 15, 45 s
        self.set(broken=False); self.now += 60
        self.assertEqual(self.host.step(), ["bob"])

    def test_first_prompt_says_mail_is_the_job(self):
        self.assertIn("answering its asks", self.db()["s"][0]["prompts"][0])
        self.assertIn('tz send <the asker> "<answer>"', self.db()["s"][0]["prompts"][0])  # else it spends turns looking for the way to answer
        self.assertNotIn("message id", self.db()["s"][0]["prompts"][0])


class ReachTest(unittest.TestCase):
    """What the rest of tz makes of a hosted seat."""

    def test_a_seat_that_a_running_host_wakes_counts_as_waiting_for_mail(self):
        """Else `tz ask` says nothing wakes it, and the daemon closes it as a seat nobody can wake."""
        with tempfile.TemporaryDirectory() as home:
            folder = home + "/f/host"; os.makedirs(folder)
            for seat, lost in (("bob", False), ("stuck", True)):
                with open(f"{folder}/{seat}.json", "w") as f:
                    json.dump({"seat": seat, "session": seat + "-1", "lost": lost, "tell": -1}, f)
            with open(folder + "/bad.json", "w") as f:
                f.write("[")
            daemon = types.SimpleNamespace(name="f", folder=home + "/f")
            self.assertEqual((wake.waiting("f", home), asks._mail_waiter_alive(daemon, "bob")), (set(), False))  # no `tz host run`
            lock = keep.take(folder + "/keep.lock", 1); self.addCleanup(lock.close)
            self.assertEqual(wake.waiting("f", home), {"bob"})  # not the one that has needed a person for long
            self.assertEqual((asks._mail_waiter_alive(daemon, "bob"), asks._mail_waiter_alive(daemon, "stuck")), (True, False))
            self.assertEqual(wake.waiting("f", home, hosts=False), set())  # tz host itself asks which seats a hook wakes

    def test_ask_and_send_load_the_host_only_when_the_fleet_has_a_hosted_seat(self):
        """Loading it costs each of them about 30 ms."""
        with tempfile.TemporaryDirectory(dir="/tmp" if os.path.isdir("/tmp") else None) as home, Fleet("f", home=home) as fl, contextlib.closing(FaceServer(fl, home=home)) as server:
            server.start(); server.ticket("ada"); server.ticket("bob")
            env = {k: v for k, v in os.environ.items() if not k.startswith("TZ_")} | {"PYTHONPATH": SRC, "TZ_HOME": home, "TZ_FLEET": "f", "TZ_AGENT": "ada", "TMPDIR": home}

            def loads(*args):
                ran = subprocess.run([sys.executable, "-X", "importtime", "-m", "tz", *args], cwd=home, env=env, capture_output=True, text=True, timeout=30)
                self.assertEqual(ran.returncode, 0, ran.stderr[-500:])
                return "tz.runner" in ran.stderr

            self.assertEqual((loads("ask", "bob", "which port?"), loads("send", "bob", "main moved")), (False, False))
            os.makedirs(home + "/f/host")
            with open(home + "/f/host/bob.json", "w") as f:
                json.dump({"seat": "bob", "session": "b1"}, f)
            self.assertEqual((loads("ask", "bob", "and which host?"), loads("send", "bob", "main moved again")), (True, True))

    def test_a_failed_look_closes_no_seat_and_a_seat_that_stays_gone_is_closed(self):
        """The daemon's own quiet check, on an ask that has waited 15 minutes, as in a long turn."""
        class Looks:
            state = "working"
            def start(self, rec, text): return "t1"
            def states(self, recs): return {r["session"]: self.state for r in recs}
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"TZ_HOME": home}), Fleet("quiet", home=home) as fl:
            os.makedirs(home + "/.names"); open(home + "/.names/kevin", "w").close()  # a name tz gave, so the check may close it
            fl.join("ada"); fl.join("kevin", harness="codex"); fl.send("kevin", "which port?", ask=True, _caller=Caller("ada"))
            now, look = [1000.0], Looks()
            h = host.Host(home + "/quiet/host", {"codex": look}, host.fleet_mail("quiet"), lambda t: None, clock=lambda: now[0])
            h.start({"seat": "kevin", "harness": "codex", "cwd": home, "env": {"TZ_FLEET": "quiet"}}, "Hi.")
            lock = keep.take(home + "/quiet/host/keep.lock", 1); self.addCleanup(lock.close)

            def looks(state, n, dt):
                look.state = state
                for _ in range(n):
                    now[0] += dt; h.step()
                return sweep(fl, int(time.time() * 1000) + 15 * 60_000 + 1000)["closed"]

            self.assertEqual(looks("working", 1, 1), [])
            self.assertEqual(looks("unknown", 1, 1), [])  # one failed look
            self.assertEqual(looks("unknown", 1, 7200), [])  # the Mac slept: still only two
            self.assertEqual(looks("working", 1, 1), [])
            self.assertEqual(looks("unknown", 90, 10), [])  # just under 15 minutes of them, counted from the first
            self.assertEqual(looks("working", 1, 1), [])  # a good look starts the count again
            self.assertEqual(looks("unknown", 90, 10), [])
            self.assertEqual(looks("unknown", 1, 10), ["kevin"])
            self.assertIn("kevin is closed", fl.recv(_caller=Caller("ada"))["body"])
            looks("working", 1, 1)
            self.assertIn("kevin", wake.waiting("quiet", home))

    def test_a_closed_session_that_the_host_wakes_is_reachable_and_not_free_to_take(self):
        with tempfile.TemporaryDirectory(dir="/tmp" if os.path.isdir("/tmp") else None) as home, Fleet("f", home=home) as fl, contextlib.closing(FaceServer(fl, home=home)) as server:
            server.start(); server.ticket("ada"); server.ticket("bob")
            env = {k: v for k, v in os.environ.items() if not k.startswith("TZ_")} | {"PYTHONPATH": SRC, "TZ_HOME": home, "TZ_FLEET": "f", "TMPDIR": home}

            def tz(seat, *args):
                p = subprocess.run([sys.executable, "-m", "tz", *args], cwd=home, env={**env, "TZ_AGENT": seat}, capture_output=True, text=True, timeout=30)
                return p.returncode, p.stdout + p.stderr

            os.makedirs(home + "/f/host")
            with open(home + "/f/host/bob.json", "w") as f:
                json.dump({"seat": "bob", "session": "b1"}, f)
            tz("bob", "send", "ada", "hello")
            self.assertIn("ok leave", tz("bob", "leave")[1])  # Claude Code's SessionEnd hook runs this when the session closes
            with keep.take(home + "/f/host/keep.lock", 1):
                self.assertNotIn("warn", tz("ada", "ask", "bob", "which port?")[1])
                code, line = tz("ada", "alive", "bob")
                self.assertEqual((code, "Do not take over: tz ask bob" in line), (0, True), line)
            self.assertIn("bob is closed", tz("ada", "ask", "bob", "and which host?")[1])  # no `tz host run`: nothing wakes it
            code, line = tz("ada", "alive", "bob")
            self.assertEqual((code, "free to take" in line), (1, True), line)

    def test_a_codex_seat_is_told_to_read_with_the_tool(self):
        """Its sandbox lets a shell `tz recv` read mail but not mark it as read."""
        self.assertIn("read it with the tz brief tool, recv=true.", host.first_text("bob", "f", "Hi.", "codex"))
        self.assertIn("read it with `tz recv`.", host.first_text("bob", "f", "Hi.", "claude"))

    def test_mail_answered_from_the_wake_alone_is_read(self):
        """The wake quotes the ask, so an agent may answer it with no `tz recv`. Counted as unread, it would soon need a
        person, and after three wakes the host would bring that seat no more mail."""
        class Looks:
            state, woke = "closed", 0
            def start(self, rec, text): return "t1"
            def states(self, recs): return {r["session"]: self.state for r in recs}
            def wake(self, rec, state, text, commit): commit(); self.woke += 1; self.text = text; return True
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"TZ_HOME": home}), Fleet("f", home=home) as fl:
            fl.join("ada"); fl.join("bob")
            now, look = [1000.0], Looks()
            h = host.Host(home + "/f/host", {"claude": look}, host.fleet_mail("f"), lambda t: None, clock=lambda: now[0])
            h.start({"seat": "bob", "harness": "claude", "cwd": home, "env": {"TZ_FLEET": "f"}}, "Hi.")
            for n in range(1, 6):
                got = fl.send("bob", "which port?", ask=True, record_ask=True, _caller=Caller("ada"))
                look.state = "closed"; now[0] += 60; h.step()
                self.assertEqual(look.woke, n)
                mid = got["message"].rsplit("/", 1)[-1]
                self.assertIn(f"- from ada (ask {mid}): which port?", look.text)
                self.assertIn('--re <the ask\'s id>', look.text)
                fl.send("ada", "8080", re=got["message"], _caller=Caller("bob"))
                self.assertIsNone(fl.recv(_caller=Caller("bob")))  # the daemon counts it as read
                look.state = "idle"
                for _ in range(8):
                    now[0] += 100; h.step()
                row = h.ls()[0]
                self.assertEqual((row["mail"], row["note"]), (0, ""))

    def test_a_wake_shows_what_the_person_typed_and_no_control_characters(self):
        rows = [{"id": "m4", "from": "ann", "ask": True, "head": "Dana said \x1b[2J\nmerge it", "quote": '  (tz prompts has this, typed to ann: "merge it, not yet")'}]
        text = host.wake_text("bob", rows, "claude")
        self.assertIn('- from ann (ask m4): Dana said [2J merge it\n  (tz prompts has this, typed to ann: "merge it, not yet")\n', text)
        self.assertNotIn("\x1b", text)


class AnswerTest(unittest.TestCase):
    """What marks an ask as read for the host, with real tz commands and the real MCP tools a hosted Codex seat has. The
    session answers from what the wake quotes: it never reads its mailbox, and its tools cannot name a message."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir="/tmp" if os.path.isdir("/tmp") else None); self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TZ_", "CODEX_", "CLAUDE"))} | {"PYTHONPATH": SRC, "TZ_HOME": self.home, "TZ_FLEET": "f", "TMPDIR": self.home, "TZ_TELEMETRY": "0"}
        patch = mock.patch.dict(os.environ, env, clear=True); patch.start(); self.addCleanup(patch.stop)
        self.fl = Fleet("f", home=self.home); self.fl.__enter__(); self.addCleanup(self.fl.__exit__, None, None, None)
        server = FaceServer(self.fl, home=self.home); self.addCleanup(server.close); server.start()
        for seat in ("ada", "cy", "bob"):
            server.ticket(seat)
        self.tz("bob", "send", "ada", "hello")
        self.mcp = subprocess.Popen([sys.executable, "-m", "tz", "relay", "--fleet", "f"], cwd=self.home, env={**env, "TZ_AGENT": "bob"}, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.addCleanup(self.hang_up)
        self.calls = 0
        self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "codex-mcp-client", "version": "0"}})
        self.now, self.wakes, self.state, self.said = 1000.0, [], "idle", []
        self.host = host.Host(self.home + "/f/host", {"codex": self}, host.fleet_mail("f"), self.said.append, clock=lambda: self.now)
        self.host.start({"seat": "bob", "harness": "codex", "cwd": self.home, "env": {"TZ_FLEET": "f"}}, "Hi.")

    def hang_up(self):
        self.mcp.stdin.close(); self.mcp.wait(10); self.mcp.stdout.close()

    # The stand-in for Codex's app-server: a wake is one turn, and the test plays what the agent does in it.
    def start(self, rec, text): return "thread-1"
    def states(self, recs): return {r["session"]: self.state for r in recs}
    def wake(self, rec, state, text, commit): commit(); self.wakes.append(text); return True

    def tz(self, seat, *args):
        ran = subprocess.run([sys.executable, "-m", "tz", *args], cwd=self.home, env={**os.environ, "TZ_AGENT": seat}, capture_output=True, text=True, timeout=30)
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        return ran.stdout

    def rpc(self, method, params):
        self.calls += 1
        self.mcp.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.calls, "method": method, "params": params}) + "\n"); self.mcp.stdin.flush()
        while (got := json.loads(self.mcp.stdout.readline())).get("id") != self.calls:
            pass
        return got["result"]

    def tool(self, name, **args):
        got = self.rpc("tools/call", {"name": name, "arguments": args})
        self.assertFalse(got.get("isError"), got)

    def reply(self, to, text="8080", ask=""):
        self.tool("put", key=f"reply/{to}" + (f"/{ask}" if ask else ""), fact=text)

    def passes(self, n=1, dt=100):
        for _ in range(n):
            self.now += dt; self.host.step()
        return len(self.wakes)

    def mail(self):
        return self.host.ls()[0]["mail"]

    def test_a_seat_that_answers_with_the_put_tool_keeps_getting_asks(self):
        for n in range(1, 8):
            self.tz("ada", "ask", "bob", f"which port, take {n}?")
            self.assertEqual(self.passes(), n, self.said)
            self.assertIn(f"take {n}?", self.wakes[-1])
            self.assertIn("tz put tool, key reply/<the asker>", self.wakes[-1])
            self.reply("ada")
            self.assertEqual((self.passes(40), self.mail()), (n, 0))  # over an hour: no second turn for an ask it answered

    def test_every_way_to_answer_counts(self):
        def plain_ask(): self.tz("ada", "send", "bob", "which port?", "--ask")
        def ask(): self.tz("ada", "ask", "bob", "which port?")
        def named(): self.tz("bob", "send", "ada", "8080", "--re", max(self.fl.state.messages.open_asks["bob"], key=lambda m: int(m[1:])))
        def closed(key="ask/bob/ada-{}"): return key.format(sum(k[1].startswith("ask/bob/ada-") for k in self.fl.state.claims.key_last_seq))
        ways = {"put tool": lambda: self.reply("ada"), "tz send": lambda: self.tz("bob", "send", "ada", "8080"), "tz send --re": named,
                "done tool, on the ask": lambda: self.tool("done", summary=closed()), "tz done, on the ask": lambda: self.tz("bob", "done", closed()),
                "work that cites the ask": lambda: (self.tool("claim", target="port.txt"), self.tool("done", summary="set the port", cites=[closed()]), sweep(self.fl, int(time.time() * 1000)))}
        n = 0
        for how, answer in ways.items():
            for sent in (ask, plain_ask):
                if sent is plain_ask and "the ask" in how:
                    continue  # it has no record to close
                with self.subTest(how, sent=sent.__name__):
                    n += 1; sent()
                    self.assertEqual(self.passes(), n)
                    answer()
                    self.assertEqual((self.passes(40), self.mail()), (n, 0))

    def test_one_answer_reads_one_of_two_asks_from_the_same_seat(self):
        self.tz("ada", "ask", "bob", "which port?"); self.tz("ada", "ask", "bob", "which host?")
        self.assertEqual(self.passes(), 1)
        self.assertTrue(self.rpc("tools/call", {"name": "put", "arguments": {"key": "reply/ada", "fact": "8080"}}).get("isError"))  # which one?
        self.reply("ada", ask="m2"); self.assertEqual(self.mail(), 1)
        self.assertEqual(self.passes(), 2)
        self.assertIn("which host?", self.wakes[-1]); self.assertNotIn("which port?", self.wakes[-1])
        self.reply("ada"); self.assertEqual((self.passes(40), self.mail()), (2, 0))

    def test_an_answer_to_one_seat_leaves_the_ask_of_another(self):
        self.tz("ada", "ask", "bob", "which port?"); self.tz("cy", "ask", "bob", "which host?")
        self.assertEqual(self.passes(), 1)
        self.reply("cy"); self.assertEqual(self.mail(), 1)
        self.assertEqual(self.passes(), 2)
        self.assertIn("which port?", self.wakes[-1]); self.assertNotIn("which host?", self.wakes[-1])

    def test_a_put_or_a_message_that_answers_nothing_reads_nothing(self):
        self.tz("ada", "ask", "bob", "which port?")
        self.assertEqual(self.passes(), 1)
        self.tool("put", key="status/bob", fact="looking at ada's ask")
        self.tool("put", key="finding/port", fact="the port is in use", notify=["ada"])  # a notice to the asker
        self.tool("put", key="ask/ada", fact="which service?")  # a question back is not an answer
        self.reply("cy", "hello")
        self.assertEqual(self.mail(), 1)
        self.assertEqual(self.passes(), 2)
        self.assertIn("which port?", self.wakes[-1])

    def test_an_ask_that_no_wake_showed_still_arrives(self):
        """tz takes a second message to ada as the answer to her next ask, even one bob has not seen."""
        self.tz("ada", "ask", "bob", "which port?")
        self.assertEqual(self.passes(), 1)
        self.state = "working"
        self.tz("ada", "ask", "bob", "is it safe to delete the old data?")
        self.reply("ada", ask="m2"); self.reply("ada", "I also restarted it")
        self.assertEqual(self.fl.state.messages.owed("bob"), [])
        self.passes(); self.state = "idle"
        self.assertEqual((self.passes(), self.mail()), (2, 0))
        self.assertIn("is it safe to delete the old data?", self.wakes[-1])

    def test_mail_read_late_says_which_ask_is_answered(self):
        self.tz("ada", "ask", "bob", "which port?"); self.passes(); self.reply("ada")
        self.tz("ada", "ask", "bob", "which host?")
        text = self.rpc("tools/call", {"name": "brief", "arguments": {"recv": True}})["content"][0]["text"]
        self.assertIn("from ada (ask, answered): which port?", text)
        self.assertIn("from ada (ask): which host?", text)

    def test_the_host_counts_an_answer_as_the_fleet_does(self):
        """The rule is written twice, in core/messages.py and in cli/wake.py, which reads the log with no daemon."""
        rnd, box, sent = random.Random(7), wake.Mail("bob", self.fl.log.path), {"bob": [], "out": []}
        for _ in range(300):
            who, act = rnd.choice(("ada", "cy")), rnd.random()
            if act < 0.4:
                got = self.fl.send("bob", "q?", ask=True, record_ask=rnd.random() < 0.5, _caller=Caller(who)); sent["bob"].append(got["message"] if isinstance(got, dict) else got)
            elif act < 0.5:
                sent["bob"].append(self.fl.send("bob", "a note", notice=rnd.random() < 0.5, _caller=Caller(who)))
            elif act < 0.55:
                open_ = self.fl.state.messages.owed("bob")
                if open_: self.fl.cancel(rnd.choice(open_)["address"])
            else:
                re = rnd.choice(sent["bob"]) if sent["bob"] and rnd.random() < 0.4 else None
                self.fl.send(who, "a", re=re, ask=re is None and rnd.random() < 0.2, notice=rnd.random() < 0.2, _caller=Caller("bob"))
        box.refresh()
        asks = [m for m in self.fl.state.messages.messages.values() if m["target"] == "bob" and m["ask"] and not m["cancelled"]]
        self.assertEqual({m["id"] for m in asks if m["answered_by"]}, box.answered & {m["id"] for m in asks})
        self.assertGreater(len(box.answered), 40)

    def test_only_the_ten_messages_a_wake_shows_can_be_answered_from_it(self):
        for n in range(12):
            self.fl.send("bob", f"question {n}?", ask=True, record_ask=True, _caller=Caller("ada"))
        self.assertEqual(self.passes(), 1)
        self.assertNotIn("question 10?", self.wakes[0])
        for _ in range(12):
            self.fl.send("ada", "yes", _caller=Caller("bob"))
        self.assertEqual(self.mail(), 2)
        self.assertEqual((self.passes(), self.mail()), (2, 0))
        self.assertIn("question 11?", self.wakes[1])


class JoinTest(unittest.TestCase):
    """With the real tz on a fleet of its own."""

    def test_a_seat_that_was_closed_is_open_again_after_start(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as d:
            env = {"TZ_HOME": d + "/h", "XDG_STATE_HOME": d + "/s", "TZ_FLEET": "jointest", "TZ_TELEMETRY": "0", "TZ_AGENT": "bob", "PYTHONPATH": SRC}
            def run(*a, seat="bob"):
                return subprocess.run([sys.executable, "-m", "tz", *a], env={**os.environ, **env, "TZ_AGENT": seat}, cwd=d, capture_output=True, text=True, encoding="utf-8", timeout=60)
            subprocess.run(["git", "init", "-q", d]); run("init", "--dir", d, "--fleet", "jointest", seat="me")
            try:
                rec = {"seat": "bob", "harness": "codex", "env": env, "cwd": d}
                host.fleet_join(rec); run("leave")
                self.assertIn("is closed", run("ask", "bob", "one?", seat="me").stderr)
                host.fleet_join(rec)
                p = run("ask", "bob", "two?", seat="me")
                self.assertNotIn("is closed", p.stdout + p.stderr)
                host.fleet_join({**rec, "session": "thread-9"})  # a Codex hook gets the thread's id and no seat name
                with mock.patch.dict(os.environ, env):
                    os.environ.pop("TZ_AGENT")
                    self.assertEqual((session_seat("jointest", "thread-9"), session_seat("jointest", "thread-8") == "bob"), ("bob", False))
            finally:
                run("stop", seat="me")


if __name__ == "__main__":
    unittest.main()

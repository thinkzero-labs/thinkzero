"""The supervisor: first against small stand-in loops, then the real `tz host run` on a real scratch fleet."""
import json, os, shlex, signal, subprocess, sys, tempfile, threading, time, unittest

from tz.runner import keep

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.abspath(os.path.join(HERE, "..", "..", "src"))  # these run tz in other folders
FLEET = f"keep{os.getpid()}"  # its processes are counted by name, and two suites may run at once


def alive(pid):
    p = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(p) and not p.startswith("Z")


def until(what, limit=30):
    end = time.time() + limit
    while time.time() < end:
        if got := what():
            return got
        time.sleep(0.1)
    raise AssertionError("it did not happen in time")


class KeeperTest(unittest.TestCase):
    def keeper(self, code):
        self.said, self.shown, self.sent, self.naps, self.skip = [], [], [], [], 0.0
        k = keep.Keeper([sys.executable, "-c", "import time\ndef out(t): print(t, flush=True)\n" + code], self.shown.append, self.sent.append, self.said.append, lambda: time.monotonic() + self.skip)
        def nap(s):  # the wait passes at once
            self.skip += s; self.naps.append(s)
        self.nap = nap
        return k

    def test_a_loop_that_always_dies_is_started_six_times_with_longer_waits_and_a_person_is_told_once(self):
        k = self.keeper("raise SystemExit('no such file')")
        self.assertEqual(k.run(self.nap), 1)
        self.assertEqual([t.split(" in ")[1].split(",")[0] for t in self.said if "Starting again" in t], ["2 s", "8 s", "32 s", "128 s", "300 s"])
        self.assertAlmostEqual(sum(self.naps), 470, delta=3)
        self.assertEqual((len(self.shown), len(self.sent)), (1, 1))
        self.assertIn("they stay off", self.shown[0]); self.assertIn("no such file", self.shown[0])

    def test_a_death_now_and_then_never_ends_it(self):
        k = self.keeper("raise SystemExit(1)"); n = []; once = k.once
        def later():
            n.append(1); self.skip += 1000; k.stopping = len(n) > 30
            return once() if not k.stopping else (0, "")
        k.once = later
        self.assertEqual((k.run(self.nap), len(n), self.shown), (0, 31, []))

    def test_a_loop_that_says_it_cannot_run_is_not_started_again(self):
        k = self.keeper("out('another tz host already delivers wakes'); raise SystemExit(2)")
        self.assertEqual((k.run(self.nap), self.naps), (2, []))
        self.assertIn("another tz host", self.shown[0])

    def test_only_marked_lines_reach_a_person_once_an_hour(self):
        k = self.keeper("for _ in range(3): out('! No space left'); out('woke bob'); out('\\0')"); k.once(); k.once()
        self.assertEqual((self.shown, self.said.count("No space left"), self.said.count("woke bob"), "\0" in self.said), (["No space left"], 6, 6, False))
        self.skip += 3601; k.once()
        self.assertEqual(len(self.shown), 2)

    def test_a_failed_notification_is_said_and_ends_nothing(self):
        k = self.keeper("out('! trouble')")
        def broken(text): raise OSError("no osascript")
        k.notify = broken; k.once()
        self.assertEqual(self.said, ["trouble", "could not show a notification: no osascript"])
        k.notify = self.shown.append; k.once()
        self.assertEqual(self.shown, ["trouble"])  # not counted as shown before

    def test_a_stuck_loop_is_killed_and_one_that_marks_time_is_not(self):
        old, keep.HANG = keep.HANG, 1.5; self.addCleanup(setattr, keep, "HANG", old)
        k = self.keeper("out('\\0'); time.sleep(60)"); began = time.time(); code, last = k.once()
        self.assertLess(time.time() - began, 10); self.assertEqual((code, "stuck" in last), (-signal.SIGKILL, True))
        k = self.keeper("for _ in range(8): out('\\0'); time.sleep(0.4)")
        self.assertEqual(k.once(), (0, ""))

    def test_stopping_lets_the_loop_finish_its_wake(self):
        k = self.keeper("import signal\nasked = []\nsignal.signal(15, lambda *_: asked.append(1))\nout('up')\nwhile not asked: time.sleep(0.1)\ntime.sleep(1); open(PATH, 'w').write('done')".replace("PATH", repr(self.path())))
        threading.Timer(1, lambda: setattr(k, "stopping", True)).start()
        self.assertEqual(k.run(self.nap), 0)
        with open(self.path()) as f:
            self.assertEqual(f.read(), "done")

    def test_a_look_at_the_lock_never_refuses_a_start(self):
        d = os.path.dirname(self.path()); end = []
        def look():
            while not end: keep.running(d)
        t = threading.Thread(target=look); t.start()
        try:
            for _ in range(300):
                f = keep.take(d + "/keep.lock", 0.5); self.assertTrue(f); f.close()
        finally:
            end.append(1); t.join()

    def path(self):
        if not hasattr(self, "_d"):
            self._d = tempfile.TemporaryDirectory(dir="/tmp"); self.addCleanup(self._d.cleanup)
        return self._d.name + "/x"


class RunTest(unittest.TestCase):
    """`tz host run` with the real tz and the fake Claude."""

    def setUp(self):
        t = tempfile.TemporaryDirectory(dir="/tmp", ignore_cleanup_errors=True); self.addCleanup(t.cleanup); self.d = d = os.path.realpath(t.name)
        os.makedirs(d + "/bin"); os.makedirs(d + "/repo"); subprocess.run(["git", "init", "-q", d + "/repo"], check=True)
        os.symlink(HERE + "/fake_claude.py", d + "/bin/claude")
        with open(d + "/bin/note", "w") as f:
            f.write(f"#!/bin/sh\necho \"$1\" >> {d}/shown\n")
        os.chmod(d + "/bin/note", 0o755); open(d + "/shown", "w").close()
        self.env = {**os.environ, "PATH": d + "/bin:" + os.environ["PATH"], "FAKE_CLAUDE": d + "/claude.json", "TZ_HOME": d + "/h", "XDG_STATE_HOME": d + "/s", "TZ_FLEET": FLEET, "TZ_AGENT": "me", "TZ_TELEMETRY": "0", "TZ_HOST_NOTIFY": d + "/bin/note", "PYTHONPATH": SRC}
        self.tz("init", "--dir", d + "/repo", "--fleet", FLEET); self.addCleanup(self.tz, "stop")

    def tz(self, *a):
        return subprocess.run([sys.executable, "-m", "tz", *a], env=self.env, cwd=self.d + "/repo", capture_output=True, text=True, encoding="utf-8", timeout=60)

    def host(self, *a):
        return subprocess.run([sys.executable, "-m", "tz", "host", *a], env=self.env, cwd=self.d + "/repo", capture_output=True, text=True, encoding="utf-8", timeout=60)

    def run_(self):
        p = subprocess.Popen([sys.executable, "-m", "tz", "host", "run", "--poll", "0.2"], env=self.env, cwd=self.d + "/repo", stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        def end():
            if p.poll() is None:
                p.terminate()
            p.communicate(timeout=30)
        self.addCleanup(end)
        return p

    def slow_wake(self, seconds):
        """A run that is in the middle of a wake that takes this long."""
        self.assertEqual(self.host("start", "bob", "--harness", "claude", "Hi.").returncode, 0)
        with open(self.d + "/claude.json") as f:
            db = json.load(f)
        db["ctl"]["slow"] = seconds; db["s"][0].update(pid=None, status=None, state="stopped")
        with open(self.d + "/claude.json", "w") as f:
            json.dump(db, f)
        self.tz("ask", "bob", "Hello?"); p = self.run_()
        until(lambda: '"woke": 0' not in self.seat(), 60)
        return p

    def prompts(self):
        with open(self.d + "/claude.json") as f:
            return [len(s["prompts"]) for s in json.load(f)["s"]]

    def test_a_new_run_waits_for_the_wake_of_a_killed_one(self):
        p = self.slow_wake(6); old = self.loops(); p.kill(); p.wait(); new = self.run_()
        until(lambda: self.loops() and old[0] not in self.loops())
        time.sleep(3); self.assertEqual((len(self.loops()), new.poll(), self.shown(), self.prompts()), (1, None, "", [2]))

    def test_ctrl_c_finishes_the_wake_and_a_second_one_does_not_wait(self):
        p = self.slow_wake(5); p.send_signal(signal.SIGINT); p.send_signal(signal.SIGTERM); out = p.communicate(timeout=30)[0]  # both, as try.sh does
        self.assertIn("finishing the wake", out); self.assertEqual((self.prompts(), self.loops()), ([2], []))

    def test_a_second_ctrl_c_ends_at_once(self):
        p = self.slow_wake(15); p.send_signal(signal.SIGINT); time.sleep(1); p.send_signal(signal.SIGINT); began = time.time(); p.communicate(timeout=30)
        self.assertLess(time.time() - began, 5); self.assertEqual(self.loops(), [])

    def loops(self):
        out = subprocess.run(["ps", "-axo", "pid,command"], capture_output=True, text=True).stdout.splitlines()
        return [int(line.split()[0]) for line in out if f"host loop --fleet {FLEET}" in line and alive(line.split()[0])]

    def shown(self):
        with open(self.d + "/shown") as f:
            return f.read()

    def test_a_killed_loop_comes_back_and_mail_sent_meanwhile_is_delivered(self):
        self.assertEqual(self.host("start", "bob", "--harness", "claude", "Hi.").returncode, 0)
        with open(self.d + "/claude.json") as f:
            sid = json.load(f)["s"][0]["id"]
        self.host(); p = self.run_(); first = until(self.loops)
        subprocess.run([self.d + "/bin/claude", "stop", sid], env=self.env, capture_output=True)
        os.kill(first[0], signal.SIGKILL); self.tz("ask", "bob", "Are you there?")
        until(lambda: self.loops() and self.loops() != first)
        until(lambda: '"woke": 0' not in self.seat(), 60)
        self.assertEqual(len(self.loops()), 1); p.terminate(); out = p.communicate(timeout=30)[0]
        self.assertEqual((p.returncode, self.loops()), (0, [])); self.assertIn("the wakes stopped (killed by signal 9). Starting again in 2 s", out); self.assertIn("woke bob", out)

    def seat(self):
        with open(self.d + f"/h/{FLEET}/host/bob.json") as f:
            return f.read()

    def test_attach_and_run_bring_a_failing_seat_its_next_try_forward(self):
        self.assertEqual(self.host("start", "bob", "--harness", "claude", "Hi.").returncode, 0)
        with open(self.d + "/claude.json") as f:
            db = json.load(f)
        db["s"][0].update(pid=None, status=None, state="stopped")
        with open(self.d + "/claude.json", "w") as f:
            json.dump(db, f)
        folder = self.d + f"/h/{FLEET}/host"; rec = {**json.loads(self.seat()), "fails": 9, "after": time.time() + 20000}
        with open(folder + "/bob.json", "w") as f:
            json.dump(rec, f)
        self.host("open", "bob"); self.assertTrue(os.path.exists(folder + "/bob.opened")); os.remove(folder + "/bob.opened")
        self.tz("ask", "bob", "Hello?"); self.run_(); until(lambda: '"woke": 0' not in self.seat(), 60)
        self.assertEqual((json.loads(self.seat())["fails"], os.path.exists(folder + "/bob.opened")), (0, False))

    def test_the_verb_starts_lists_opens_and_stops_a_seat(self):
        p = self.host(); self.assertEqual((p.returncode, self.host("--json").stdout), (0, "[]\n")); self.assertIn("no hosted seats", p.stdout)
        self.assertFalse(os.path.exists(self.d + f"/h/{FLEET}/host"))  # a look makes nothing
        p = self.host("start", "bob", "Hi.", "--harness", "claude", "--model", "m", "--", "--allowedTools", "Read"); self.assertEqual(p.returncode, 0, p.stderr); self.assertIn("next: tz host run", p.stdout)
        with open(self.d + "/claude.json") as f:
            first = next(c for c in json.load(f)["calls"] if "--bg" in c)
        self.assertEqual((first[-2:], "Hi." in first[-3]), (["--allowedTools", "Read"], True))
        row, = json.loads(self.host("--json").stdout)
        self.assertEqual(set(row), {"seat", "harness", "session", "cwd", "open", "state", "mail", "note", "attach"})
        self.assertEqual((row["seat"], row["harness"], row["cwd"], row["open"], row["mail"]), ("bob", "claude", self.d + "/repo", True, 0))
        words = shlex.split(row["attach"]); self.assertEqual(words[:4], ["tz", "host", "open", "bob"])
        env = {k: v for k, v in self.env.items() if k not in ("TZ_FLEET", "TZ_HOME", "TZ_AGENT")}  # a page opens it in a new terminal, in any folder
        subprocess.run([sys.executable, "-m", "tz", *words[1:]], env=env, cwd="/", capture_output=True, timeout=60)
        with open(self.d + "/claude.json") as f:
            self.assertEqual(json.load(f)["calls"][-1][0], "attach")
        p = self.host("start", "bob", "Hi.", "--harness", "claude"); self.assertEqual(p.returncode, 2); self.assertIn("already has a session. Open it: tz host open bob", p.stderr)
        self.assertEqual(self.host("stop", "bob").returncode, 0); self.assertEqual(self.host("--json").stdout, "[]\n")
        p = self.host("open", "bob"); self.assertEqual((p.returncode, p.stderr), (2, "tz host: no hosted seat bob. Try: tz host\n"))

    def test_two_runs_at_once_leave_one_loop(self):
        a = self.run_(); until(self.loops); b = self.run_()
        self.assertIn("already runs on this fleet", b.communicate(timeout=30)[0]); self.assertEqual((b.returncode, len(self.loops()), a.poll()), (2, 1, None))

    def test_a_killed_supervisor_takes_its_loop_with_it_and_a_new_one_starts_at_once(self):
        p = self.run_(); old = until(self.loops); p.kill(); p.wait()
        self.run_(); until(lambda: (now := self.loops()) and now != old and len(now) == 1)
        time.sleep(1); self.assertEqual(len(self.loops()), 1); self.assertEqual(self.shown(), "")

    def test_every_way_to_stop_it_leaves_nothing(self):
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            p = self.run_(); until(self.loops); p.send_signal(sig); p.communicate(timeout=30)
            self.assertEqual((p.returncode, self.loops()), (0, []))

    def test_a_start_that_cannot_write_reaches_a_person(self):  # as on a full disk
        folder = self.d + f"/h/{FLEET}/host"; os.makedirs(folder, exist_ok=True); os.chmod(folder, 0o500); self.addCleanup(os.chmod, folder, 0o700)
        p = self.host("run"); self.assertEqual((p.returncode, "Traceback" in p.stderr), (2, False)); self.assertIn("The wakes did not start", self.shown())

    def test_a_folder_it_cannot_write_reaches_a_person_without_tz_mail(self):
        self.assertEqual(self.host("start", "bob", "--harness", "claude", "Hi.").returncode, 0)
        folder = self.d + f"/h/{FLEET}/host"; self.run_(); until(lambda: os.path.exists(folder + "/run.lock")); time.sleep(1)
        with open(self.d + "/claude.json") as f:
            sid = json.load(f)["s"][0]["id"]
        os.chmod(folder, 0o500); self.addCleanup(os.chmod, folder, 0o700)
        subprocess.run([self.d + "/bin/claude", "stop", sid], env=self.env, capture_output=True); self.tz("ask", "bob", "Hello?")
        self.assertIn("cannot wake bob", until(self.shown, 60)); self.assertEqual(self.seat().count('"woke": 0'), 1)


if __name__ == "__main__":
    unittest.main()

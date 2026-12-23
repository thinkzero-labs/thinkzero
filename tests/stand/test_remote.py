"""`tz join you@host:path`: two homes with a real daemon and a real link. Only the ssh program is a local stand-in."""
from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

from tz.daemon.autostart import hook_touch
from tz.daemon.lifecycle import daemon_status, daemon_stop
from tz.daemon.remote import _far, _same_repo, link_of, parse_target
from tz.daemon.repos import origin_url

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))

# Takes ssh's argv: forwards the -L socket and runs the far command here, in the far machine's home.
SSH = '''#!{py}
import os, signal, socket, subprocess, sys, threading
args, forward, rest = sys.argv[1:], None, []
while args:
    a = args.pop(0)
    if a in ("-o", "-L"):
        v = args.pop(0)
        forward = v if a == "-L" else forward
    elif not a.startswith("-"):
        rest = [a, *args]
        break
if os.path.exists({down!r}):
    print("ssh: connect to host far port 22: Connection refused", file=sys.stderr)
    raise SystemExit(255)
def pipe(a, b):
    try:
        while data := a.recv(65536):
            b.sendall(data)
    except OSError:
        pass
    for s in (a, b):
        try:
            s.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
def serve(srv, far):
    while True:
        near, _ = srv.accept()
        out = socket.socket(socket.AF_UNIX)
        try:
            out.connect(far)
        except OSError:
            near.close()
            continue
        for pair in ((near, out), (out, near)):
            threading.Thread(target=pipe, args=pair, daemon=True).start()
if forward:
    here, far = forward.split(":")
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(here)
    srv.listen(16)
    threading.Thread(target=serve, args=(srv, far), daemon=True).start()
env = {{k: v for k, v in os.environ.items() if not k.startswith("TZ_")}}
env.update(HOME={home!r}, TZ_TELEMETRY="0", SSH_CONNECTION="10.0.0.2 50000 10.0.0.1 22")
p = subprocess.Popen(["sh", "-c", "exec " + rest[1]], env=env, cwd={home!r})  # exec: dash forks for a nested sh, and a kill would miss the far command
signal.signal(signal.SIGTERM, lambda *_: (p.terminate(), os._exit(143)))
sys.exit(p.wait())
'''


def _git(cwd: str, *args: str) -> None:
    subprocess.run(["git", "-C", cwd, "-c", "user.name=t", "-c", "user.email=t@example.com", *args], check=True, capture_output=True)


class TestTarget(unittest.TestCase):
    def test_a_link_record_can_not_pass_ssh_an_option(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            for host, ok in (("ada@mini", True), ("-oProxyCommand=true", False), ("-Fconf", False)):
                with open(os.path.join(folder, "link.json"), "w", encoding="utf-8") as fh:
                    json.dump({"host": host, "path": "p", "sock": "s", "here": "a", "there": "b"}, fh)
                self.assertEqual(link_of(folder) is not None, ok, host)

    def test_a_target_is_told_from_a_code(self) -> None:
        self.assertEqual(parse_target("dana@mac:dev/app"), ("dana@mac", "dev/app"))
        self.assertEqual(parse_target("mac:/dev/my app"), ("mac", "/dev/my app"))
        for text in ("abcd-efgh-ijkl", "-oProxyCommand=x:y", "mac:", "https://x/y"[:5]):
            self.assertIsNone(parse_target(text), text)

    def test_the_same_repo_is_known_by_its_first_commit_or_its_origin(self) -> None:
        self.assertEqual(origin_url("git@github.com:a/b.git"), origin_url("https://github.com/a/b"))
        row = lambda roots, origin: {"roots": roots, "origin": origin}  # noqa: E731
        self.assertTrue(_same_repo(row(["1"], ""), row(["1"], "x/y")))
        self.assertTrue(_same_repo(row([], "x/y"), row(["1"], "x/y")))
        self.assertFalse(_same_repo(row([], ""), row([], "")))

    def test_the_far_command_quotes_its_path(self) -> None:
        self.assertIn("exec tz link-host", _far(["link-host", "x"]))
        out = subprocess.run(["sh", "-c", _far(["link-host", "a b; echo no"]).replace("exec tz", "printf %s:")], capture_output=True, text=True).stdout
        self.assertEqual(out, "link-host:a b; echo no:")


class TestJoin(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="tzj", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.far, self.near, self.down = (os.path.join(self.tmp, n) for n in ("far", "near", "down"))
        for home in (self.far, self.near):
            os.makedirs(os.path.join(home, ".local", "bin"))
            os.makedirs(os.path.join(home, "t"))
            shim = os.path.join(home, ".local", "bin", "tz")
            with open(shim, "w", encoding="utf-8") as fh:
                fh.write(f"#!/bin/sh\nPYTHONPATH={shlex.quote(SRC)} exec {shlex.quote(sys.executable)} -m tz \"$@\"\n")
            os.chmod(shim, 0o755)
        self.ssh = os.path.join(self.tmp, "ssh")
        with open(self.ssh, "w", encoding="utf-8") as fh:
            fh.write(SSH.format(py=sys.executable, home=self.far, down=self.down))
        os.chmod(self.ssh, 0o755)
        app = os.path.join(self.far, "app")
        os.makedirs(os.path.join(app, "src"))
        with open(os.path.join(app, "src", "a.py"), "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")
        _git(app, "init", "-q")
        _git(app, "add", ".")
        _git(app, "commit", "-qm", "first")
        _git(self.near, "clone", "-q", app, "app")
        self.addCleanup(self._stop)

    def _homes(self) -> list[str]:
        return [os.path.join(h, ".local", "state", "thinkzero", "fleets") for h in (self.near, self.far)]

    def _stop(self) -> None:
        for home in self._homes():  # the link first, or it would start the far daemon again
            for name in os.listdir(home) if os.path.isdir(home) else ():
                try:
                    daemon_stop(name, home=home, wait=10)
                except Exception:
                    pass

    def tz(self, home: str, *args: str, agent: str = "bob", cwd: str = "app") -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TZ_", "CLAUDE", "CODEX", "XDG_", "SSH_"))}
        env.update(HOME=home, PYTHONPATH=SRC, TZ_AGENT=agent, TZ_TELEMETRY="0", TZ_SSH=self.ssh, TMPDIR=os.path.join(home, "t"))
        return subprocess.run([sys.executable, "-W", "error", "-m", "tz", *args], cwd=os.path.join(home, cwd), env=env, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", timeout=60)

    def join(self) -> str:
        got = self.tz(self.near, "join", "me@far:app", "--jsonl")
        self.assertEqual(got.returncode, 0, got.stderr)
        return json.loads(got.stdout)["ok"]["fleet"]

    def logs(self, fleet: str) -> list[bytes]:
        out = []
        for home in self._homes():
            with open(os.path.join(home, fleet, "log.jsonl"), "rb") as fh:
                out.append(fh.read())
        return out

    def same_log(self, fleet: str) -> None:
        for _ in range(100):
            near, far = self.logs(fleet)
            if near == far:
                return
            time.sleep(0.05)
        self.fail(f"the copy is not the log: {len(near)} and {len(far)} bytes")

    def test_claims_facts_and_the_log_cross_both_ways(self) -> None:
        fleet = self.join()
        self.assertEqual(self.tz(self.far, "claim", "src/a.py", "rename", agent="alice").returncode, 0)
        met = self.tz(self.near, "claim", "src/a.py", "use it")
        self.assertEqual(met.returncode, 0, met.stdout + met.stderr)  # her own copy on another machine: told, not stopped
        self.assertIn("note: alice has src/a.py", met.stdout)
        self.assertEqual(self.tz(self.near, "claim", "src/b.py", "new file").returncode, 0)
        back = self.tz(self.far, "claim", "src/b.py", "mine", agent="alice")
        self.assertEqual(back.returncode, 3, "a claim made on the second machine must outlive the process check of the first")  # neither has b.py yet: two new files do not merge
        self.assertEqual(self.tz(self.near, "claim", "--mode", "exclusive", "src/c.py", "alone").returncode, 0)
        self.assertEqual(self.tz(self.far, "claim", "src/c.py", "mine too", agent="alice").returncode, 3)  # exclusive holds on every machine
        self.assertIn("machine: ", self.tz(self.near, "me").stdout)  # the page names the machine of a seat that joined from one
        self.assertNotIn("machine: ", self.tz(self.far, "me", agent="alice").stdout)
        big = "x is an int. " * 4000  # over 32 KB, so it is stored outside the log
        self.assertEqual(self.tz(self.far, "put", "contract/x", big, agent="alice").returncode, 0)
        self.same_log(fleet)
        self.assertIn(big.strip(), self.tz(self.near, "get", "contract/x", "--full").stdout)
        done = self.tz(self.near, "done", "src/a.py", "used")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.same_log(fleet)
        with open(os.path.join(self.near, "app", "src", "a.py"), "rb") as fh:
            import hashlib

            self.assertIn(f"sha256:{hashlib.sha256(fh.read()).hexdigest()}".encode(), self.logs(fleet)[1], "done records the file as the second machine has it")

    def test_a_clone_the_join_never_saw_is_the_same_repo_and_another_repo_is_not(self) -> None:
        fleet = self.join()
        self.assertEqual(self.tz(self.far, "claim", "src/a.py", "rename", agent="alice").returncode, 0)
        _git(self.near, "clone", "-q", os.path.join(self.far, "app"), "late")
        met = self.tz(self.near, "claim", "-f", fleet, "src/a.py", "use it", cwd="late")
        self.assertEqual(met.returncode, 0, met.stdout + met.stderr)
        self.assertIn("note: alice has src/a.py", met.stdout)
        self.assertEqual(self.tz(self.near, "done", "-f", fleet, "src/a.py", cwd="late").returncode, 0)
        other = os.path.join(self.near, "other")
        shutil.copytree(os.path.join(self.near, "app", "src"), os.path.join(other, "src"))
        _git(other, "init", "-q")
        _git(other, "add", ".")
        _git(other, "commit", "-qm", "another project")
        got = self.tz(self.near, "claim", "-f", fleet, "src/a.py", "mine", cwd="other")
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertNotIn("alice", got.stdout + got.stderr)

    def test_a_file_outside_git_belongs_to_one_machine(self) -> None:
        fleet = self.join()
        notes = os.path.join(self.tmp, "notes.md")
        with open(notes, "w", encoding="utf-8") as fh:
            fh.write("one\n")
        for home in (self.near, self.far):  # the same full path on both machines, as two Macs of one person have
            os.symlink(notes, os.path.join(home, "app", "notes.md"))
        self.assertEqual(self.tz(self.far, "claim", "notes.md", "edit", agent="alice").returncode, 0)
        got = self.tz(self.near, "claim", "notes.md", "edit")
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        again = self.tz(self.near, "claim", "notes.md", "edit", agent="cy")
        self.assertEqual(again.returncode, 3, again.stdout + again.stderr)
        self.assertIn("bob", again.stdout + again.stderr)
        done = self.tz(self.near, "done", "notes.md", "edited")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.same_log(fleet)
        scopes = [json.loads(raw)["body"] for raw in self.logs(fleet)[1].splitlines() if b'"op":"acquire"' in raw]
        here = link_of(os.path.join(self._homes()[0], fleet))["here"]
        self.assertEqual([b["scope"] for b in scopes], [notes, f"{here}:{notes}", f"{here}:{notes}"])
        ended = [json.loads(raw)["body"] for raw in self.logs(fleet)[1].splitlines() if b'"op":"release"' in raw]
        self.assertTrue(str(ended[0]["etag"]).startswith("sha256:"), ended)

    def test_a_claim_lapses_by_the_clock_of_the_machine_that_writes_the_log(self) -> None:
        from tz.core.log import read_log
        from tz.daemon.leases import rows_from_events

        fleet = self.join()
        self.assertEqual(self.tz(self.far, "claim", "src/a.py", "rename", agent="alice").returncode, 0)
        self.same_log(fleet)
        folder = os.path.join(self._homes()[0], fleet)
        with open(os.path.join(folder, "link.clock"), encoding="ascii") as fh:
            self.assertLess(abs(float(fh.read())), 2.0)
        events, fast = read_log(os.path.join(folder, "log.jsonl"))[0], time.time() + 1000  # this machine's clock is 1,000 s ahead
        self.assertEqual([r["status"] for r in rows_from_events(fleet, events, fast, self._homes()[0]).values()], ["stale"])
        with open(os.path.join(folder, "link.clock"), "w", encoding="ascii") as fh:
            fh.write("-1000.0")
        row = next(iter(rows_from_events(fleet, events, fast, self._homes()[0]).values()))
        self.assertEqual(row["status"], "live")
        self.assertLess(abs(fast - row["updated_t"]), 60, "its age is told on this machine's clock")

    def test_a_down_first_machine_refuses_writes_and_the_link_comes_back(self) -> None:
        fleet = self.join()
        self.assertEqual(self.tz(self.far, "put", "contract/x", "keep order_id", agent="alice").returncode, 0)
        self.same_log(fleet)
        open(self.down, "w").close()
        daemon_stop(fleet, home=self._homes()[0], wait=10)
        before = self.logs(fleet)[0]
        got = self.tz(self.near, "claim", "src/a.py", "offline")
        self.assertEqual(got.returncode, 2, got.stdout)
        self.assertIn("lives on me@far", got.stderr)
        self.assertEqual(self.logs(fleet)[0], before, "a joined machine never writes the copy")
        for read in (("get", "contract/x"), ("find", "order_id"), ("brief",)):
            r = self.tz(self.near, *read)
            self.assertEqual(r.returncode, 0, f"{read}: {r.stderr}")
            self.assertIn("keep order_id", r.stdout, read)
        self.assertIn("does not answer, so this read came from the copy here", self.tz(self.near, "get", "contract/x").stderr)
        os.unlink(self.down)
        got = self.tz(self.near, "claim", "src/a.py", "back")
        with open(os.path.join(self._homes()[0], fleet, "stand.log"), encoding="utf-8") as fh:
            self.assertEqual(got.returncode, 0, got.stderr + fh.read())
        self.same_log(fleet)

    def test_calls_that_arrive_together_share_one_connection(self) -> None:
        fleet = self.join()
        home = self._homes()[0]
        daemon_stop(fleet, home=home, wait=10)
        log = os.path.join(home, fleet, "stand.log")
        with open(log, encoding="utf-8") as fh:
            before = fh.read().count("link: up")
        with ThreadPoolExecutor(6) as pool:
            got = list(pool.map(lambda i: self.tz(self.near, "claim", f"src/n{i}.py", "at once", agent=f"n{i}"), range(6)))
        self.assertEqual([r.returncode for r in got], [0] * 6, [r.stderr for r in got])
        time.sleep(1.0)  # the link looks for a poke four times a second
        self.assertEqual(self.tz(self.near, "init").returncode, 0)  # setup again on a good line leaves it alone
        time.sleep(1.0)
        with open(log, encoding="utf-8") as fh:
            self.assertLessEqual(fh.read().count("link: up") - before, 1, "a late call dropped the line an earlier one had just opened")

    def test_a_call_that_comes_during_a_failing_dial_is_not_forgotten(self) -> None:
        fleet = self.join()
        folder = os.path.join(self._homes()[0], fleet)
        with open(self.ssh, encoding="utf-8") as fh:
            whole = fh.read()
        with open(self.ssh, "w", encoding="utf-8") as fh:
            fh.write(whole.replace("import os,", f"import os, sys, time\nif os.path.exists({self.down!r}): time.sleep(0.6); sys.exit(255)\nimport os,", 1))
        open(self.down, "w").close()

        def failed() -> int:
            with open(os.path.join(folder, "stand.log"), encoding="utf-8") as fh:
                return fh.read().count("trying again")

        def poke() -> None:
            with open(os.path.join(folder, "link.poke"), "w"):
                pass

        def until(n: int, within: float) -> bool:
            end = time.monotonic() + within
            while failed() < n and time.monotonic() < end:
                time.sleep(0.02)
            return failed() >= n

        first = failed()
        poke()  # the line is up, so this drops it
        self.assertTrue(until(first + 4, 20))  # by now it waits 4 s between tries
        poke()
        time.sleep(0.3)
        poke()  # inside the dial the last one started
        self.assertTrue(until(first + 6, 4), "it slept out the whole delay with a call waiting")

    def ssh_that(self, code: str) -> None:
        """Put `code` in the stand-in ssh, for the long line only. The question tz join asks first still works."""
        with open(self.ssh, encoding="utf-8") as fh:
            whole = fh.read()
        with open(self.ssh, "w", encoding="utf-8") as fh:
            fh.write(whole.replace("import os,", f'import os, subprocess, sys\nif "-L" in sys.argv and not os.environ.get("TZT_IN"):\n    os.environ["TZT_IN"] = "1"\n    {code}\nimport os,', 1))

    def test_nothing_on_a_joined_machine_can_write_the_copy(self) -> None:
        from tz.core import Fleet
        from tz.core.types import Busy
        from tz.daemon.leases import LeaseFileError, LeaseStore

        home = self._homes()[0]
        self.assertEqual(self.tz(self.near, "init").returncode, 0)
        [name] = [n for n in os.listdir(home) if n.startswith("repo-")]
        early = LeaseStore(name, home)  # made before the join, so it takes this for a fleet of this machine
        fleet = self.join()
        daemon_stop(fleet, home=home, wait=10)
        before = self.logs(fleet)[0]
        for text in (None, "not json"):  # also when the marker cannot be read
            if text:
                with open(os.path.join(home, fleet, "link.json"), "w", encoding="utf-8") as fh:
                    fh.write(text)
            with self.assertRaisesRegex(Busy, "this fleet lives on another machine"):
                Fleet(fleet, home=home)
        early.fleet, early.folder, early.path = fleet, os.path.join(home, fleet), os.path.join(home, fleet, "log.jsonl")
        with self.assertRaises((LeaseFileError, OSError, RuntimeError)):
            early.acquire("bob", None, ["src/a.py"], "x", os.path.join(self.near, "app"))
        self.assertEqual(self.logs(fleet)[0], before)

    def test_a_refresh_cut_short_leaves_the_old_copy_to_read(self) -> None:
        fleet = self.join()
        for i in range(30):
            self.assertEqual(self.tz(self.far, "put", f"note/{i}", "x" * 300, agent="alice").returncode, 0) if i % 10 == 0 else None
        self.same_log(fleet)
        folder = os.path.join(self._homes()[0], fleet)
        daemon_stop(fleet, home=self._homes()[0], wait=10)
        with open(os.path.join(folder, "log.jsonl"), "ab") as fh:
            fh.write(b'{"v":2,"seq":999}\n')  # so it is not the first machine's log, and all of it is sent again
        old = self.logs(fleet)[0]
        self.ssh_that('p = subprocess.Popen([sys.argv[0], *sys.argv[1:]], stdout=subprocess.PIPE); sys.stdout.buffer.write(p.stdout.read(900)); sys.stdout.flush(); p.kill(); sys.exit(255)')
        self.assertEqual(self.tz(self.near, "claim", "src/a.py", "cut").returncode, 2)
        self.assertEqual(self.logs(fleet)[0], old, "half a log took the place of a whole one")
        self.assertFalse(os.path.exists(os.path.join(folder, "log.jsonl.new")))

    def test_a_login_banner_and_a_lost_value_do_no_harm(self) -> None:
        self.ssh_that('print("Welcome to far", flush=True)')
        fleet = self.join()
        big = "x is an int. " * 4000
        self.assertEqual(self.tz(self.far, "put", "contract/x", big, agent="alice").returncode, 0)
        self.same_log(fleet)
        self.assertNotIn(b"Welcome", self.logs(fleet)[0])
        daemon_stop(fleet, home=self._homes()[0], wait=10)
        values = os.path.join(self._homes()[0], fleet, "values")
        self.assertTrue(os.listdir(values))
        for name in os.listdir(values):
            os.unlink(os.path.join(values, name))
        self.assertIn(big.strip(), self.tz(self.near, "get", "contract/x", "--full").stdout)
        self.assertTrue(os.listdir(values), "the copy has every value its log names")

    def test_a_call_behind_a_slow_one_waits_only_its_own_time(self) -> None:
        import fcntl

        from tz.daemon.remote import FarOff, ensure_link

        fleet, home = self.join(), self._homes()[0]
        folder = os.path.join(home, fleet)
        with open(os.path.join(folder, "daemon.lock"), "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)  # another call is busy opening the link
            began = time.monotonic()
            self.assertTrue(ensure_link(fleet, home=home, timeout=2.0)["ok"], "the line is fine, so the lock does not matter")
            self.assertLess(time.monotonic() - began, 1.5)
            daemon_stop(fleet, home=home, wait=10)
            began = time.monotonic()
            with self.assertRaises(FarOff):
                ensure_link(fleet, home=home, timeout=1.0)
            self.assertLess(time.monotonic() - began, 3.0)
        self.assertFalse(os.path.exists(os.path.join(folder, "link.down")), "it never tried, so it does not know")

    def test_leftovers_of_a_killed_refresh_are_never_read(self) -> None:
        fleet = self.join()
        self.assertEqual(self.tz(self.far, "put", "contract/x", "keep order_id", agent="alice").returncode, 0)
        self.same_log(fleet)
        daemon_stop(fleet, home=self._homes()[0], wait=10)
        with open(os.path.join(self._homes()[0], fleet, "log.jsonl.new"), "wb") as fh:
            fh.write(self.logs(fleet)[0][:200])
        self.assertEqual(self.tz(self.near, "claim", "src/a.py", "resume").returncode, 0)  # the copy is a good prefix, so it only grows
        self.same_log(fleet)

    def test_a_log_restored_in_place_is_sent_again(self) -> None:
        fleet = self.join()
        self.assertEqual(self.tz(self.far, "put", "contract/x", "aaaa", agent="alice").returncode, 0)
        self.same_log(fleet)
        path = os.path.join(self._homes()[1], fleet, "log.jsonl")
        with open(path, "r+b") as fh:  # same file, same length and more: only the bytes tell
            was = fh.read()
            fh.seek(0)
            fh.write(was.replace(b"aaaa", b"bbbb") + b'{"v":2,"seq":999}\n')
        self.same_log(fleet)

    def test_link_host_stream_does_not_abort_while_stdin_stays_open(self) -> None:
        """host_stream returns 3 when the log is restored. Stdin stays open, so the reader is still blocked.
        Interpreter shutdown must not close that busy stdin buffer."""
        fleet = self.join()
        self.assertEqual(self.tz(self.far, "put", "contract/x", "aaaa", agent="alice").returncode, 0)
        self.same_log(fleet)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TZ_", "CLAUDE", "CODEX", "XDG_"))}
        env.update(HOME=self.far, PYTHONPATH=SRC, TZ_TELEMETRY="0", TMPDIR=os.path.join(self.far, "t"),
                   SSH_CONNECTION="10.0.0.2 50000 10.0.0.1 22")
        proc = subprocess.Popen(
            [sys.executable, "-W", "error", "-m", "tz", "link-host", "--stream", "--fleet", fleet],
            cwd=os.path.join(self.far, "app"), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        threading.Thread(target=proc.stdout.read, daemon=True).start()  # drain, or the send loop blocks on a full pipe
        proc.stdin.write(b"{}\n")
        proc.stdin.flush()
        time.sleep(0.4)  # reader is in read(); send loop is running
        path = os.path.join(self._homes()[1], fleet, "log.jsonl")
        with open(path, "r+b") as fh:  # same file, same length and more: host_stream returns 3
            was = fh.read()
            fh.seek(0)
            fh.write(was.replace(b"aaaa", b"bbbb") + b'{"v":2,"seq":999}\n')
        try:
            rc = proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
            self.fail("link-host stayed up after the log was restored, with stdin still open")
        err = proc.stderr.read()
        for fh in (proc.stdin, proc.stdout, proc.stderr):
            fh.close()
        self.assertNotEqual(rc, -signal.SIGABRT, err)
        self.assertNotEqual(rc, 128 + signal.SIGABRT, err)
        self.assertNotIn(b"_enter_buffered_busy", err)
        self.assertNotIn(b"Fatal Python error", err)
        self.assertEqual(rc, 3, err)

    def test_a_changed_copy_is_sent_again_whole(self) -> None:
        fleet = self.join()
        daemon_stop(fleet, home=self._homes()[0], wait=10)
        with open(os.path.join(self._homes()[0], fleet, "log.jsonl"), "ab") as fh:
            fh.write(b'{"v":2,"seq":999}\n{"torn')
        self.assertEqual(self.tz(self.near, "claim", "src/a.py", "again").returncode, 0)
        self.same_log(fleet)

    def test_remove_undoes_a_join_and_the_old_records_come_back(self) -> None:
        self.assertEqual(self.tz(self.near, "put", "contract/mine", "from before").returncode, 0)
        got = self.tz(self.near, "join", "me@far:app")
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertIn("own earlier records for this repo are kept in", got.stdout)
        old = got.stdout.partition("tz find --fleet ")[2].split()[0]
        self.assertIn("from before", self.tz(self.near, "get", "contract/mine", "--fleet", old).stdout, "the printed name reads them")
        self.assertEqual(self.tz(self.near, "get", "contract/mine").returncode, 1)
        self.assertEqual(self.tz(self.far, "put", "contract/theirs", "from there", agent="alice").returncode, 0)
        got = self.tz(self.near, "init", "--remove")
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertIn("no longer share its fleet", got.stdout)
        self.assertIn("from before", self.tz(self.near, "get", "contract/mine").stdout)
        self.assertEqual(self.tz(self.near, "get", "contract/theirs").returncode, 1)
        [far] = [n for n in os.listdir(self._homes()[1]) if n.startswith("repo-")]
        with open(os.path.join(self._homes()[1], far, "face", "key"), "rb") as fh:
            key = fh.read()
        for at, _, names in os.walk(self._homes()[0]):
            for name in names:
                if name == "key":
                    with open(os.path.join(at, name), "rb") as fh:
                        self.assertNotEqual(fh.read(), key, f"{at} still holds the other machine's key")
        self.assertIn("nothing to undo", self.tz(self.near, "init", "--remove").stdout)
        self.join()  # and it can join again

    def test_a_first_join_that_cannot_connect_leaves_things_as_they_were(self) -> None:
        self.assertEqual(self.tz(self.near, "put", "contract/mine", "from before").returncode, 0)
        before = sorted(os.listdir(self._homes()[0]))
        with open(self.ssh, encoding="utf-8") as fh:
            whole = fh.read()
        with open(self.ssh, "w", encoding="utf-8") as fh:  # it answers the question, and drops every line opened after it
            fh.write(whole.replace("import os,", 'import sys\nif "-L" in sys.argv: sys.exit(255)\nimport os,', 1))
        self.assertEqual(self.tz(self.far, "me", agent="alice").returncode, 0)
        [name] = [n for n in os.listdir(self._homes()[1]) if n.startswith("repo-")]
        early = os.path.join(self._homes()[0], name)  # a folder of that name with no log in it yet
        os.makedirs(early)
        with open(os.path.join(early, "notes"), "w", encoding="utf-8") as fh:
            fh.write("mine")
        before = sorted([*before, name])
        got = self.tz(self.near, "join", "me@far:app")
        self.assertEqual(got.returncode, 2, got.stdout)
        self.assertEqual(os.listdir(early), ["notes"], "the failed join gave back the folder it found")
        self.assertIn("from before", self.tz(self.near, "get", "contract/mine").stdout)
        self.assertEqual([n for n in sorted(os.listdir(self._homes()[0])) if n != ".machine"], before)  # the id this machine will join with next time stays
        self.assertIn("Nothing changed here", got.stderr)
        self.assertNotIn("copy here", got.stderr)

    def test_the_key_is_shown_to_ssh_only_and_a_path_is_never_an_option(self) -> None:
        got = self.tz(self.far, "link-host", ".")
        self.assertEqual((got.returncode, got.stdout), (2, ""))
        made = os.path.join(self.tmp, "made")
        got = self.tz(self.near, "join", f"me@far:--home={made}")
        self.assertEqual(got.returncode, 2, got.stdout)
        self.assertIn(f"no folder ./--home={made} there", got.stderr)
        self.assertFalse(os.path.exists(made))

    def test_an_edit_nobody_can_see_says_so(self) -> None:
        fleet = self.join()
        self.assertEqual(self.tz(self.near, "claim", "src/a.py", "work").returncode, 0)
        open(self.down, "w").close()
        daemon_stop(fleet, home=self._homes()[0], wait=10)
        self.assertRegex(str(hook_touch(fleet, "src/b.py", home=self._homes()[0], cwd=os.path.join(self.near, "app"), agent="bob")), r"^lease: \S+ does not answer, so nobody sees this edit until it does$")

    def test_a_checkout_set_to_a_named_fleet_is_refused_before_anything_moves(self) -> None:
        self.assertEqual(self.tz(self.near, "init", "--fleet", "shop").returncode, 0)
        got = self.tz(self.near, "join", "me@far:app")
        self.assertEqual(got.returncode, 2, got.stdout)
        self.assertIn("set to fleet shop. First run: tz init --remove", got.stderr)
        self.assertEqual(self.tz(self.near, "init", "--remove").returncode, 0)
        self.join()

    def test_an_earlier_fleet_here_is_kept_and_another_repo_is_refused(self) -> None:
        self.assertEqual(self.tz(self.near, "init").returncode, 0)
        fleet = self.join()
        self.assertIsNotNone(link_of(os.path.join(self._homes()[0], fleet)))
        self.assertEqual(self.join(), fleet, "joining again is safe")
        os.makedirs(os.path.join(self.near, "other"))
        _git(os.path.join(self.near, "other"), "init", "-q")
        got = self.tz(self.near, "join", "me@far:app", cwd="other")
        self.assertEqual(got.returncode, 2)
        self.assertIn("is not a clone of", got.stderr)
        self.assertTrue(daemon_status(fleet, home=self._homes()[1])["running"])
        with open(os.path.join(self._homes()[0], fleet, "face", "key"), "rb") as fh:
            self.assertNotIn(fh.read().hex(), got.stdout + got.stderr)


if __name__ == "__main__":
    unittest.main()

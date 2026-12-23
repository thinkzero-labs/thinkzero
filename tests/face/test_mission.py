"""Setup ends on mission control: the page starts once, for a person at a terminal, and stops with the fleet.

`BROWSER` is a script that writes the address down, so no browser opens. The page, daemon and log are real.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from collections.abc import Iterator

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "src")


def get(url: str, key: str = "", code: str = "") -> bytes:
    """With `code` it trades that code for the page's key, as the page does."""
    ask = urllib.request.Request(url, headers={"X-Fleet-Key": key})
    if code:
        ask = urllib.request.Request(url + "key", json.dumps({"code": code}).encode(), {"Origin": url[:-1], "Content-Type": "application/json", "X-Fleet-Action": "key"})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(ask, timeout=10) as r:
        return bytes(r.read())


@unittest.skipIf(os.name != "posix", "needs a pty")
class Mission(unittest.TestCase):
    def setUp(self) -> None:
        import pty

        from tz.daemon.autostart import os_user

        if not os_user():
            self.skipTest("this OS user name is not a seat name")
        d = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(d.cleanup)
        self.tmp = os.path.realpath(d.name)
        self.repo, self.home, user, bin_ = (os.path.join(self.tmp, x) for x in ("shop", "fleets", "user", "bin"))
        for x in (self.repo, self.home, user, bin_, os.path.join(self.tmp, "t")):
            os.makedirs(x)
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        self.opened = os.path.join(self.tmp, "opened")
        browser = os.path.join(bin_, "browser")
        with open(browser, "w", encoding="utf-8") as fh:
            fh.write(f'#!/bin/sh\necho "$1" >> {self.opened}\n')
        os.chmod(browser, 0o755)
        self.env = {"PATH": os.environ["PATH"], "HOME": user, "TZ_HOME": self.home, "TMPDIR": os.path.join(self.tmp, "t"), "PYTHONPATH": SRC, "TZ_TELEMETRY": "0",
                    "LANG": "en_US.UTF-8", "TERM_SESSION_ID": "tab-1", "TERM": "xterm", "BROWSER": f"{browser} %s", "DISPLAY": ":0"}
        self.master, self.slave = pty.openpty()
        self.addCleanup(os.close, self.master)
        self.addCleanup(os.close, self.slave)
        self.addCleanup(self.tz, "stop", tty=False)

    def tz(self, *args: str, tty: bool = True, **env: str) -> tuple[int, str]:
        """Run tz with a terminal on stdin and stdout, and return what it printed."""
        cmd = [sys.executable, "-W", "error", "-P", "-m", "tz", *args]
        if not tty:
            r = subprocess.run(cmd, cwd=self.repo, env=self.env | env, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", timeout=60)
            return r.returncode, r.stdout + r.stderr
        import select

        p = subprocess.Popen(cmd, cwd=self.repo, env=self.env | env, stdin=self.slave, stdout=self.slave, stderr=self.slave)
        got, end = b"", time.monotonic() + 30
        while time.monotonic() < end:
            if select.select([self.master], [], [], 0.05)[0]:
                got += os.read(self.master, 65536)
            elif p.poll() is not None:
                break
        if p.poll() is None:  # it holds the terminal: a page of its own, not the one setup left
            p.kill()
            p.wait()
            self.fail(f"tz {' '.join(args)} did not give the prompt back: {got!r}")
        return p.returncode, got.decode("utf-8", "replace")

    def urls(self) -> list[str]:
        """The addresses that were opened. The browser is started with a file that only this user can read, so no code is on a command line."""
        try:
            with open(self.opened, encoding="utf-8") as fh:
                files = fh.read().split()
        except OSError:
            return []
        out = []
        for path in files:
            self.assertRegex(path, r"^file:///.+/page\.html$")
            path = path.removeprefix("file://")
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            with open(path, encoding="utf-8") as fh:
                url, _, self.code = fh.read().partition("0;url=")[2].partition('"')[0].partition("#code=")  # the file has the latest one
            out.append(url)
        return out

    def refused(self, url: str, **how: str) -> None:
        with self.assertRaises(urllib.error.HTTPError) as no:
            get(url, **how)
        no.exception.close()
        self.assertEqual(no.exception.code, 401)

    @contextlib.contextmanager
    def squat(self, port: int, says: str) -> Iterator[None]:
        """Another program on that port, which knows the page's id."""
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        class Other(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"id": says}).encode())

            def log_message(self, *args: object) -> None:
                pass

        with HTTPServer(("127.0.0.1", port), Other) as s:
            t = threading.Thread(target=s.serve_forever, daemon=True)
            t.start()
            try:
                yield
            finally:
                s.shutdown()
                t.join()

    def addr(self) -> dict[str, object]:
        fleet = next(n for n in os.listdir(self.home) if os.path.isdir(os.path.join(self.home, n)))
        with open(os.path.join(self.home, fleet, "page.addr"), encoding="utf-8") as fh:
            return dict(json.load(fh))

    def gone(self, url: str) -> None:
        end = time.monotonic() + 5
        while time.monotonic() < end:
            try:
                get(url)
            except (urllib.error.URLError, OSError):
                return
            time.sleep(0.05)
        self.fail(f"{url} still answers")

    def test_the_first_init_opens_the_page_once_and_stop_closes_it(self) -> None:
        rc, out = self.tz("init")
        self.assertEqual((rc, out.count("[y/N]"), out.count("Stop: tz prompts off")), (0, 0, 1), out)  # it asks nothing, and says that saving is on
        [url] = self.urls()
        self.assertRegex(out, rf"(?m)^fleet +mission control is open in your browser: {url} ")
        self.assertIn(b"<html", get(url))
        self.assertNotIn("#code=", out)  # the browser has it
        self.refused(url + "live.json")
        key = json.loads(get(url, code=self.code))["key"]
        self.assertIsInstance(json.loads(get(url + "live.json", key)), dict)
        self.refused(url, code=self.code)
        # again: setup is a repair now, so nothing pops up. tz fleet brings back the same address and gives the prompt back
        again = self.tz("init")[1]
        self.assertIn("mission control, the page you steer from: tz fleet", again)
        self.assertNotIn("tz prompts", again)
        self.assertEqual(self.urls(), [url])
        rc, out = self.tz("fleet")
        self.assertEqual((rc, url in out), (0, True), out)
        self.assertEqual(self.urls(), [url, url])
        for code in (self.code, out.partition("#code=")[2].split()[0]):  # one for the browser, and one in the terminal
            self.assertEqual(json.loads(get(url, code=code))["key"], key)
        # tz was upgraded while the page ran: the old one must not keep serving old code
        old = self.addr()
        [folder] = [n for n in os.listdir(self.home) if os.path.isdir(os.path.join(self.home, n))]
        with open(os.path.join(self.home, folder, "page.addr"), "w", encoding="utf-8") as fh:
            json.dump(old | {"version": "0.0.1"}, fh)
        rc, out = self.tz("fleet")
        self.assertNotEqual((self.addr()["pid"], self.addr()["port"]), (old["pid"], old["port"]))
        self.gone(url)
        url = f"http://127.0.0.1:{self.addr()['port']}/"
        self.assertEqual((rc, url in out), (0, True), out)
        self.assertEqual(self.addr()["version"], old["version"])
        self.assertEqual(self.tz("stop")[0], 0)
        self.gone(url)
        self.assertEqual(self.tz("fleet", "--stop")[0], 1)
        for flag in ("--dry-run", "--json"):  # they belong to merge, and alone they must not serve a page nobody ends
            rc, out = self.tz("fleet", flag)
            self.assertEqual((rc, "goes with merge" in out), (2, True), out)

    def test_undoing_setup_closes_the_page(self) -> None:
        self.tz("init")
        [url] = self.urls()
        rc, out = self.tz("init", "--remove")
        self.assertEqual(rc, 0, out)
        self.assertIn("closed the mission control page", out)
        self.gone(url)
        self.assertNotIn("closed", self.tz("init", "--remove")[1])

    def test_tz_fleet_with_no_terminal_prints_the_address_and_returns(self) -> None:
        rc, out = self.tz("fleet", tty=False)  # no fleet here yet: it says so and starts nothing
        self.assertEqual((rc, "has no log yet" in out), (1, True), out)
        self.tz("init", "--no-open")
        self.assertEqual(self.tz("put", "note/a", "one", tty=False, TZ_AGENT="ann")[0], 0)
        for says in ("running in the background", "already up"):
            rc, out = self.tz("fleet", tty=False, TZ_AGENT="ann")
            self.assertEqual((rc, says in out, self.urls()), (0, True, []), out)
            url = f"http://127.0.0.1:{self.addr()['port']}/"
            self.assertIn(url, out)
            self.assertIn(b"<html", get(url))
        self.assertEqual(self.tz("fleet", "--stop", tty=False)[0], 0)
        self.gone(url)

    def test_tz_fleet_opens_no_browser_where_none_is_wanted(self) -> None:
        self.tz("init")
        rc, out = self.tz("fleet", TZ_NO_OPEN="1")
        self.assertEqual((rc, len(self.urls())), (0, 1), out)

    def test_the_name_you_give_once_is_kept_and_an_agents_is_not(self) -> None:
        self.tz("init")
        [url] = self.urls()
        was = self.addr()["me"]
        rc, out = self.tz("fleet", "--me", "dana")
        self.assertEqual((rc, "you are dana on this fleet" in out, self.addr()["me"]), (0, True, "dana"), out)
        self.assertNotEqual(was, "dana")
        self.gone(url)  # that page sent under the old name
        pid = self.addr()["pid"]
        self.assertEqual(self.tz("fleet")[0], 0)
        self.assertEqual((self.addr()["me"], self.addr()["pid"]), ("dana", pid))
        with self.assertRaisesRegex(AssertionError, "as eve"):  # an agent named in the environment gets a page of its own, also in a terminal
            self.tz("fleet", "--me", "eve", "--no-open", TZ_AGENT="eve")
        self.assertEqual((self.tz("fleet")[0], self.addr()["me"]), (0, "dana"))
        with self.assertRaisesRegex(AssertionError, "lead is an agent's seat, so it is not kept.*as lead"):  # typed by the person: that page only
            self.tz("fleet", "--me", "lead", "--no-open")
        self.assertEqual((self.tz("fleet")[0], self.addr()["me"]), (0, "dana"))
        rc, out = self.tz("fleet", "--me", "not a name")
        self.assertEqual((rc, "take seat names" in out), (2, True), out)
        page = subprocess.Popen([sys.executable, "-P", "-m", "tz", "fleet", "--me", "eve", "--no-open"], cwd=self.repo, env=self.env | {"CLAUDECODE": "1"}, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        try:
            self.assertIn("as eve", page.stdout.readline() if page.stdout else "")
        finally:
            page.kill()
            page.communicate()
        self.assertEqual((self.tz("fleet")[0], self.addr()["me"]), (0, "dana"))

    def test_a_page_the_last_release_left_running_is_closed(self) -> None:
        """2.6.6 kept no key, and its page says its id at the bare address only: anything after a `?` was not found."""
        self.tz("init", "--no-open")
        old_page = """import http.server, json, os, sys
class Page(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        ours = self.path == "/page.addr"
        self.send_response(200 if ours else 404)
        self.end_headers()
        self.wfile.write(json.dumps({"id": "old"}).encode() if ours else b"")
    def log_message(self, *args): pass
with http.server.HTTPServer(("127.0.0.1", 0), Page) as s:
    with open(sys.argv[1], "w") as f:
        json.dump({"pid": os.getpid(), "port": s.server_port, "id": "old", "version": "2.6.6"}, f)
    print("up", flush=True)
    s.serve_forever()
"""
        [folder] = [n for n in os.listdir(self.home) if os.path.isdir(os.path.join(self.home, n))]
        for verb, says in ((("fleet", "--stop"), "closed the page"), (("stop",), ""), (("fleet",), "/#code=")):
            with self.subTest(verb):
                self.tz("put", "note/a", "one", tty=False, TZ_AGENT="ann")  # tz stop needs a daemon to stop
                with subprocess.Popen([sys.executable, "-c", old_page, os.path.join(self.home, folder, "page.addr")], stdout=subprocess.PIPE, text=True) as page:
                    try:
                        self.assertEqual(page.stdout.readline() if page.stdout else "", "up\n")
                        rc, out = self.tz(*verb, tty=False)
                        self.assertEqual((rc, says in out), (0, True), out)
                        self.assertEqual(page.wait(10), -signal.SIGTERM)
                    finally:
                        page.kill()
        self.assertTrue(self.addr()["key"])  # the page that took its place is this version's

    def test_nobody_else_gets_a_browser(self) -> None:
        for why, tty, env in (("a pipe", False, {}), ("an agent", True, {"CLAUDECODE": "1"}), ("ssh", True, {"SSH_CONNECTION": "a 1 b 2"}), ("ci", True, {"CI": "true"}), ("scratch", True, {"TZ_NO_OPEN": "1"})):
            with self.subTest(why):
                rc, out = self.tz("init", tty=tty, **env)
                self.assertEqual(rc, 0, out)
                self.assertIn("mission control, the page you steer from: tz fleet", out)
                self.assertNotIn("[y/N]", out)  # nobody is there to answer
        self.assertIn("mission control, the page you steer from: tz fleet", self.tz("init", "--no-open")[1])
        self.assertEqual(self.urls(), [])

    def test_a_page_that_died_comes_back_on_a_new_address(self) -> None:
        import signal

        from tz.cli import mission

        self.tz("init")
        [url] = self.urls()
        fleet = next(n for n in os.listdir(self.home) if os.path.isdir(os.path.join(self.home, n)))
        os.kill(int(str(self.addr()["pid"])), signal.SIGKILL)
        self.gone(url)
        old = self.addr()
        self.assertFalse(mission.stop_page(fleet, self.home))  # that pid is not ours any more: nothing is signalled
        with self.squat(int(str(old["port"])), str(old["id"])):
            self.assertFalse(mission.answers(mission.saved(fleet, self.home)))
            self.assertIsNone(mission.way_in(fleet, self.home))
        again = mission.start_page(fleet, self.home)
        self.assertNotIn(again, (url, None))  # a browser may have kept what the other program served there
        self.assertEqual(mission.start_page(fleet, self.home), again)  # and a second call reuses it
        self.assertNotEqual(self.addr()["key"], old["key"])
        self.assertEqual(os.stat(mission.addr_path(fleet, self.home)).st_mode & 0o777, 0o600)
        self.assertTrue(mission.stop_page(fleet, self.home))


if __name__ == "__main__":
    unittest.main()

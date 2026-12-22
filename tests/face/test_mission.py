"""Setup ends on mission control: the page starts once, for a person at a terminal, and stops with the fleet.

`BROWSER` is a script that writes the address down, so no browser opens. The page, daemon and log are real.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "src")


def get(url: str) -> bytes:
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, timeout=10) as r:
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
        """Run tz with a terminal on stdin and stdout, press Enter at a question, and return what it printed."""
        cmd = [sys.executable, "-W", "error", "-P", "-m", "tz", *args]
        if not tty:
            r = subprocess.run(cmd, cwd=self.repo, env=self.env | env, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", timeout=60)
            return r.returncode, r.stdout + r.stderr
        import select

        p = subprocess.Popen(cmd, cwd=self.repo, env=self.env | env, stdin=self.slave, stdout=self.slave, stderr=self.slave)
        got, answered, end = b"", 0, time.monotonic() + 30
        while time.monotonic() < end:
            if select.select([self.master], [], [], 0.05)[0]:
                got += os.read(self.master, 65536)
                if got.count(b"[y/N] ") > answered:
                    answered += 1
                    os.write(self.master, b"\n")
            elif p.poll() is not None:
                break
        if p.poll() is None:  # it holds the terminal: a page of its own, not the one setup left
            p.kill()
            p.wait()
            self.fail(f"tz {' '.join(args)} did not give the prompt back: {got!r}")
        return p.returncode, got.decode("utf-8", "replace")

    def urls(self) -> list[str]:
        try:
            with open(self.opened, encoding="utf-8") as fh:
                return fh.read().split()
        except OSError:
            return []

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
        self.assertEqual((rc, out.count("[y/N]")), (0, 1), out)
        [url] = self.urls()
        self.assertRegex(out, rf"(?m)^fleet +mission control is open in your browser: {url} ")
        self.assertIn(b"<html", get(url))
        self.assertIsInstance(json.loads(get(url + "live.json")), dict)
        # again: setup is a repair now, so nothing pops up. tz fleet brings back the same address and gives the prompt back
        self.assertIn("mission control, the page you steer from: tz fleet", self.tz("init")[1])
        self.assertEqual(self.urls(), [url])
        rc, out = self.tz("fleet")
        self.assertEqual((rc, url in out), (0, True), out)
        self.assertEqual(self.urls(), [url, url])
        # tz was upgraded while the page ran: the old one must not keep serving old code
        old = self.addr()
        [folder] = [n for n in os.listdir(self.home) if os.path.isdir(os.path.join(self.home, n))]
        with open(os.path.join(self.home, folder, "page.addr"), "w", encoding="utf-8") as fh:
            json.dump(old | {"version": "0.0.1"}, fh)
        rc, out = self.tz("fleet")
        self.assertEqual((rc, url in out), (0, True), out)
        self.assertNotEqual(self.addr()["pid"], old["pid"])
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

    def test_nobody_else_gets_a_browser(self) -> None:
        for why, tty, env in (("a pipe", False, {}), ("an agent", True, {"CLAUDECODE": "1"}), ("ssh", True, {"SSH_CONNECTION": "a 1 b 2"}), ("ci", True, {"CI": "true"}), ("scratch", True, {"TZ_NO_OPEN": "1"})):
            with self.subTest(why):
                rc, out = self.tz("init", tty=tty, **env)
                self.assertEqual(rc, 0, out)
                self.assertIn("mission control, the page you steer from: tz fleet", out)
                self.assertNotIn("[y/N]", out)  # nobody is there to answer
        self.assertIn("mission control, the page you steer from: tz fleet", self.tz("init", "--no-open")[1])
        self.assertEqual(self.urls(), [])

    def test_a_page_that_died_comes_back_on_its_address(self) -> None:
        import signal

        from tz.cli import mission

        self.tz("init")
        [url] = self.urls()
        fleet = next(n for n in os.listdir(self.home) if os.path.isdir(os.path.join(self.home, n)))
        os.kill(int(str(self.addr()["pid"])), signal.SIGKILL)
        self.gone(url)
        self.assertFalse(mission.stop_page(fleet, self.home))  # that pid is not ours any more: nothing is signalled
        self.assertEqual(mission.start_page(fleet, self.home), url)
        self.assertEqual(mission.start_page(fleet, self.home), url)  # and a second call reuses it
        self.assertTrue(mission.stop_page(fleet, self.home))


if __name__ == "__main__":
    unittest.main()

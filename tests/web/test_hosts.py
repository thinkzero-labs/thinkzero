"""What tz host says of its sessions, on the Fleet page. The listing is tz host's own code against a stand-in for the claude CLI (a real process)."""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from pathlib import Path
from typing import Any
from unittest import mock

from tz.daemon.paths import fleet_dir, fleet_log_path
from tz.runner.host import NEW, PROMPT
from tz.web import hosts
from tz.web.hosts import EVERY, LONG, OLD, Hosts, looker
from tz.web.page import Demo, Local, World, make

FAKE = Path(__file__).parent.parent / "runner" / "fake_claude.py"


def row(seat: str = "reed", state: str = "prompt", note: str = "", **kw: Any) -> dict[str, Any]:
    return dict(seat=seat, state=state, note=note, attach=f"tz host open {seat} --fleet f", **kw)


class Taking(unittest.TestCase):
    """The clock is an argument here: what the page may say after which looks."""

    def seen(self, *looks: tuple[float, list[dict[str, Any]]]) -> dict[str, Any]:
        h = Hosts(lambda: [])
        for at, rows in looks:
            h.take(rows, at)
        return h.seats.get("reed", {})

    def test_each_state_is_kept_and_any_other_word_is_cannot_tell(self):
        for state in hosts.STATES:
            self.assertEqual(self.seen((1000, [row(state=state)]))["state"], state)
        self.assertEqual(self.seen((1000, [row(state="asleep")]))["state"], "unknown")

    def test_only_a_prompt_is_ever_pointed_at(self):
        for state in hosts.STATES:
            self.assertEqual(self.seen((1000, [row(state=state)]), (1060, [row(state=state)]))["stuck"], state == "prompt", state)

    def test_a_prompt_it_saw_begin_counts_from_then_and_is_pointed_at_after_two_minutes(self):
        looks = [(1000.0, [row(state="working")]), (1015.0, [row()]), (1075.0, [row()]), (1015 + LONG - 1, [row()]), (1015 + LONG, [row()])]
        got = [self.seen(*looks[:n]) for n in range(2, 6)]
        self.assertEqual([(g["since"], g["sure"], g["stuck"]) for g in got], [(1015, True, False)] * 3 + [(1015, True, True)])

    def test_a_prompt_nobody_saw_begin_has_no_time_and_is_pointed_at_at_once(self):
        first, gap = self.seen((1000, [row()])), self.seen((1000, [row(state="idle")]), (1001 + OLD, [row()]))
        blind = self.seen((1000, [row(state="idle")]), (1015, [row(state="unknown")]), (1030, [row()]))
        self.assertEqual([(g["sure"], g["stuck"]) for g in (first, gap, blind)], [(False, True)] * 3)

    def test_a_second_prompt_starts_its_own_time(self):
        got = self.seen((1000, []), (1015, [row()]), (1030, [row(state="working")]), (1045, [row()]))
        self.assertEqual((got["since"], got["stuck"]), (1045, False))

    def test_cannot_tell_keeps_whether_it_was_open(self):
        unsure = (1030.0, [row(state="unknown")])
        got = [self.seen(*before, unsure) for before in ((), [(1015.0, [row(state="idle")])], [(1015.0, [row(state="closed")])])]
        self.assertEqual([(g["state"], g["open"]) for g in got], [("unknown", False), ("unknown", True), ("unknown", False)])

    def test_a_note_is_one_short_line_with_the_page_s_hiding_rule(self):
        got = self.seen((1000, [row(state="unknown", note="wake held:\nsee /Users/ada/secret/x.py " + "y" * 400)]))["note"]
        self.assertNotIn("\n", got)
        self.assertNotIn("/Users/ada", got)
        self.assertLessEqual(len(got), 203)

    def test_the_revision_moves_only_when_the_page_would_change(self):
        h, revs = Hosts(lambda: []), []
        for at, rows in ((1000, []), (1015, [row(state="idle")]), (1030, [row(state="idle")]), (1045, [row()]), (1060, [row()]), (1045 + LONG, [row()]), (1050 + LONG, [])):
            h.take(rows, at)
            revs.append(h.rev)
        self.assertEqual(revs, [0, 1, 1, 2, 2, 3, 4])


class Reading(unittest.TestCase):
    def wait(self, h: Hosts, done: Any) -> None:
        end = time.time() + 10
        while not done(h) and time.time() < end:
            time.sleep(0.01)
        self.assertTrue(done(h))

    def test_a_request_never_waits_for_a_look_and_looks_do_not_pile_up(self):
        go, looks = threading.Event(), []

        def look() -> list[dict[str, Any]]:
            looks.append(1)
            go.wait(10)
            return [row(state="idle")]
        h, t = Hosts(look), time.perf_counter()
        self.assertEqual([h.read() for _ in range(50)], [({}, 0)] * 50)
        self.assertLess(time.perf_counter() - t, 5)
        go.set()
        self.wait(h, lambda h: not h.busy)
        self.assertEqual((h.read()[0]["reed"]["state"], h.read()[1], len(looks)), ("idle", 1, 1))
        self.assertGreaterEqual(h.rest, EVERY)

    def test_a_failed_look_shows_nothing_and_the_next_prompt_has_no_time(self):
        said: list[Any] = [[row()], OSError("tz host is missing"), [row()]]

        def look() -> list[dict[str, Any]]:
            if isinstance(said[0], Exception):
                raise said.pop(0)
            return said.pop(0)
        h, got = Hosts(look), []
        for _ in range(3):
            h.run()
            got.append({s: (r["state"], r["sure"], r["stuck"]) for s, r in h.seats.items()})
        self.assertEqual(got, [{"reed": ("prompt", False, True)}, {}, {"reed": ("prompt", False, True)}])

    def test_an_old_look_says_cannot_tell_and_never_closed(self):
        h = Hosts(lambda: [])
        h.busy = True  # the look that is under way does not come back
        for state in hosts.STATES:
            h.take([row(state=state, note="Open it")], time.time() - OLD - 5)
            was, got = h.seats["reed"]["open"], h.read()[0]["reed"]
            self.assertEqual((got["state"], got["stuck"], got["note"], got["open"]), ("unknown", False, "", was))

    def test_a_slow_look_is_followed_by_a_rest(self):
        h = Hosts(lambda: [])
        with mock.patch("time.monotonic", side_effect=[1000.0, 1090.0]):
            h.run()
        self.assertEqual(h.rest, hosts.MOST)
        self.assertGreaterEqual(h.old, h.rest + 90)  # so what it saw still holds when the next one is in
        h.read()
        self.assertFalse(h.busy)

    def test_a_slow_look_after_quick_ones_is_no_gap(self):
        said = [[row(state="working")], [row(state="prompt")]]
        h = Hosts(lambda: said.pop(0))
        for clock, took in ((1000.0, 1), (1125.0, 110)):  # it rests 15 s, then takes 110 s: past the 120 s that a quick look holds
            with mock.patch("time.time", return_value=clock), mock.patch("time.monotonic", side_effect=[0.0, took]):
                h.run()
        got = h.seats["reed"]
        self.assertEqual((got["since"], got["sure"], got["stuck"]), (1125, True, False))

    def test_a_thread_that_cannot_start_is_tried_again(self):
        h = Hosts(lambda: [row(state="idle")])
        with mock.patch("tz.web.hosts.Thread.start", side_effect=RuntimeError("can't start new thread")):
            self.assertEqual(h.read(), ({}, 0))
        self.assertFalse(h.busy)
        h.read()
        self.wait(h, lambda h: h.seats)


class Listing(unittest.TestCase):
    """tz host's own list, read as the page reads it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir="/tmp" if os.path.isdir("/tmp") else None)
        self.addCleanup(tmp.cleanup)
        self.home = os.path.realpath(tmp.name)
        self.file, bin_ = Path(self.home, "claude.json"), Path(self.home, "bin")
        bin_.mkdir()
        (bin_ / "claude").symlink_to(FAKE)
        env = mock.patch.dict(os.environ, {"FAKE_CLAUDE": str(self.file), "CODEX_HOME": self.home + "/codex", "PATH": f"{bin_}{os.pathsep}{os.environ['PATH']}"})
        env.start()
        self.addCleanup(env.stop)
        self.folder = Path(fleet_dir("f", self.home), "host")

    def hosted(self, **seats: dict[str, Any]) -> None:
        """One saved session for each seat, and what the claude CLI says of it."""
        self.folder.mkdir(parents=True, exist_ok=True)
        for seat in seats:
            rec = NEW | dict(seat=seat, harness="claude", session="s-" + seat, cwd=self.home, env=dict(TZ_FLEET="f", TZ_AGENT=seat), relay=[], args=[], note=seats[seat].pop("note", ""))
            (self.folder / f"{seat}.json").write_text(json.dumps(rec))
        self.file.write_text(json.dumps(dict(n=0, calls=[], s=[dict(id=s, sessionId="s-" + s, cwd=self.home, **kw) for s, kw in seats.items()])))

    def look(self) -> dict[str, tuple[str, str]]:
        return {r["seat"]: (r["state"], r["note"]) for r in looker("f", self.home)()}

    def test_every_state_as_tz_host_says_it(self):
        self.hosted(ada=dict(pid=1, status="idle"), bob=dict(pid=2, status="busy"), cy=dict(pid=3, status="waiting"), dee=dict(state="stopped"), eve=dict(pid=5, status="new word", note="Open it and look"))
        self.assertEqual(self.look(), dict(ada=("idle", ""), bob=("working", ""), cy=("prompt", ""), dee=("closed", ""), eve=("unknown", "Open it and look")))
        self.assertEqual({r["attach"] for r in looker("f", self.home)() if r["seat"] == "cy"}, {"tz host open cy --fleet f"})

    def test_it_only_lists(self):
        self.hosted(cy=dict(pid=3, status="waiting"))
        saved = (self.folder / "cy.json").read_text()
        self.look()
        self.assertEqual({c[0] for c in json.loads(self.file.read_text())["calls"]}, {"agents"})
        self.assertEqual((self.folder / "cy.json").read_text(), saved)

    def test_a_coding_tool_that_is_missing_or_fails_is_cannot_tell(self):
        self.hosted(ada=dict(pid=1, status="idle"))
        db = json.loads(self.file.read_text())
        self.file.write_text(json.dumps(db | dict(ctl=dict(fail=True))))
        self.assertEqual(self.look()["ada"][0], "unknown")
        with mock.patch.dict(os.environ, {"PATH": self.home}):
            self.assertEqual(self.look()["ada"][0], "unknown")

    def test_a_fleet_that_hosts_nothing_gets_no_folder_and_starts_nothing(self):
        self.assertEqual(self.look(), {})
        self.assertFalse(self.folder.exists())
        self.folder.mkdir(parents=True)
        self.assertEqual(self.look(), {})
        self.assertFalse(self.file.exists())

    def test_tz_host_s_word_for_a_prompt_is_not_said_twice(self):
        held = "wake held: "
        self.hosted(bob=dict(pid=2, status="busy", note=held + "mid-turn"), cy=dict(pid=3, status="waiting", note=PROMPT), dee=dict(pid=4, status="waiting", note=held + PROMPT))
        self.assertEqual(self.look(), dict(bob=("working", ""), cy=("prompt", ""), dee=("prompt", "")))

    def test_a_codex_session_with_no_server_here_is_cannot_tell(self):
        self.hosted(cody=dict())
        f = self.folder / "cody.json"
        f.write_text(f.read_text().replace('"claude"', '"codex"'))
        self.assertEqual(self.look(), dict(cody=("unknown", "")))
        sock = Path(self.home, "codex", "app-server-control", "app-server-control.sock")
        sock.parent.mkdir(parents=True)
        with socket.socket(socket.AF_UNIX) as s:
            s.bind(str(sock))  # its file is left behind, and nothing listens
        self.assertEqual(self.look(), dict(cody=("unknown", "")))

    def test_each_look_lists_anew(self):
        self.hosted(ada=dict(pid=1, status="busy"))
        look, now = looker("f", self.home), time.time()
        self.assertEqual(look()[0]["state"], "working")
        self.hosted(ada=dict(pid=1, status="waiting"))
        for ago in (0, 3600):  # at once, and with the clock set back
            with mock.patch("time.time", lambda ago=ago: now - ago):
                self.assertEqual(look()[0]["state"], "prompt")

    def test_a_live_page_asks_tz_host_and_a_copy_of_another_computer_s_log_does_not(self):
        self.hosted(nova=dict(pid=3, status="waiting"))
        made, log = Demo(self.home + "/made"), Path(fleet_log_path(Demo.FLEET, self.home))
        log.parent.mkdir(parents=True)
        log.write_bytes(made.path.read_bytes())
        self.folder.rename(log.parent / "host")
        for link, says in ((None, "prompt"), ({"url": "x"}, None)):
            with mock.patch("tz.daemon.remote.link_of", lambda folder, link=link: link), make(0, fleet=Demo.FLEET, home=self.home, me=Demo.ME, state=self.home + "/page.json") as s:
                s.world.hosts.run()
                nova = next(a for a in s.world.view()["agents"] if a["seat"] == "nova")
                self.assertEqual((nova["host"] or {}).get("state"), says)


class Page(unittest.TestCase):
    def setUp(self):
        self.d = Demo(tempfile.mkdtemp(prefix="tz-fleet-test-"))
        self.w = World(self.d.path, Local(self.d.folder / "local.json"), Demo.FLEET, Demo.ME, Demo.NAMES, mode="demo")

    def agents(self) -> dict[str, dict[str, Any]]:
        return {a["seat"]: a for a in self.w.snapshot()["agents"]}

    def test_without_tz_host_the_page_is_as_it_was(self):
        view = self.w.view()
        self.assertEqual({a["host"] for a in view["agents"]}, {None})
        self.assertEqual(view["hosts"], 0)

    def test_a_session_that_moves_shows_though_the_log_did_not_change(self):
        self.w.hosts = Hosts(lambda: [])
        self.w.hosts.busy = True  # only the looks below
        for state in ("idle", "prompt", "closed"):
            self.w.hosts.take([row(state=state)], time.time())
            self.assertEqual(self.agents()["reed"]["host"]["state"], state)
        kept = self.w.cached
        self.w.hosts.take([row(state="closed")], time.time())
        self.w.snapshot()
        self.assertIs(self.w.cached, kept)

    def test_a_prompt_adds_nothing_to_what_needs_the_person(self):
        before = self.w.view()["needs"]
        self.w.hosts = Hosts(lambda: [])
        self.w.hosts.busy = True
        self.w.hosts.take([row(), row("kai")], time.time())
        self.assertEqual([r["id"] for r in self.w.view()["needs"]], [r["id"] for r in before])

    def test_a_hosted_agent_stays_after_a_quiet_day_while_its_session_is_not_closed(self):
        self.d.join("zed", "claude")
        with mock.patch("time.time", lambda now=time.time() + 2 * 86400: now):
            self.w.hosts = Hosts(lambda: [])
            self.w.hosts.busy = True
            got = {}
            for state in (None, *hosts.STATES):
                self.w.hosts.take([row("zed", state)] if state else [], time.time())
                got[state] = "zed" in self.agents()
        self.assertEqual(got, {None: False, "idle": True, "working": True, "prompt": True, "closed": False, "unknown": False})  # can't tell goes by what was known before

    def test_size_says_that_a_session_moved(self):
        with make(0, demo=True) as s:
            s.world.hosts.busy = True  # only the look below
            t = threading.Thread(target=s.serve_forever, daemon=True)
            t.start()
            try:
                def get(path: str) -> Any:
                    c = HTTPConnection("127.0.0.1", s.server_port, timeout=5)
                    try:
                        c.request("GET", path, headers={"X-Fleet-Key": s.door.key})
                        return json.loads(c.getresponse().read())
                    finally:
                        c.close()
                live, size = get("/live.json"), get("/size")
                self.assertEqual((size["size"], size["hosts"]), (live["size"], live["hosts"]))
                with s.world.hosts.lock:
                    s.world.hosts.take([row(state="working")], time.time())
                self.assertEqual((get("/size")["size"], get("/size")["hosts"]), (live["size"], live["hosts"] + 1))
                self.assertEqual(get("/live.json")["hosts"], live["hosts"] + 1)
            finally:
                s.shutdown()
                t.join()

    def test_the_demo_has_an_agent_in_each_state(self):
        self.assertEqual({r["state"] for r in self.d.sessions().seats.values()}, set(hosts.STATES))


if __name__ == "__main__":
    unittest.main()

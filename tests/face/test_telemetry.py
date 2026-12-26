import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from tz import telemetry as T
from tz.__main__ import main

from . import need_local_bind

_MARKERS = {var for var, _ in T.HARNESS_MARKERS}
_CLEAN = {k: v for k, v in os.environ.items() if k not in (*_MARKERS, "TZ_AGENT", "TZ_FLEET", "TZ_FLEET_HOME", "TZ_TELEMETRY", "DO_NOT_TRACK", "CI", "GITHUB_ACTIONS")}
DAY1, DAY2 = 1_800_000_000.0, 1_800_000_000.0 + 86400  # two UTC days
WORKER = os.path.join(os.path.dirname(__file__), "..", "..", "telemetry-worker", "index.js")


class _Fake(BaseHTTPRequestHandler):
    """A stand-in collector on 127.0.0.1. `hang` holds every request open, like a host that never answers."""

    got: list[dict] = []
    hang = False

    def do_POST(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        if self.hang:
            time.sleep(30)
            return
        self.got.append({"path": self.path, "body": json.loads(body)})
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a: object) -> None:
        pass


class TelemetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = tempfile.mkdtemp(prefix="tztel-")
        self.addCleanup(shutil.rmtree, self.home, True)
        patch = mock.patch.dict(os.environ, {**_CLEAN, "TZ_HOME": self.home}, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.tdir = T.folder()
        T.set_on(self.tdir, True)  # what `tz telemetry on` saves

    def run_tz(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            return main(list(argv)), out.getvalue()

    def day(self) -> dict:
        return T._read(os.path.join(self.tdir, "usage.json"))

    def test_the_event_carries_only_the_allowlist_and_never_names(self) -> None:
        env = {"TZ_HOME": self.home, "CLAUDECODE": "1", "CODEX_THREAD_ID": "thread-secret"}
        day: dict = {"day": "2027-01-15"}
        for name in ("alice-secret", "bob", "carol"):
            T.tally(day, "claim", install="a" * 32, agent=name, fleet="acme-fleet", env=env, wake=False, mcp=True)
        T.tally(day, "../etc/passwd", install="a" * 32, agent=None, fleet=None, env={}, wake=True, mcp=False)
        day["verbs"]["/Users/sam/repo"] = 3  # a tampered file cannot smuggle a path out
        day["harness"]["thread-secret"] = 2
        p = ev = T.payload(day, "a" * 32)
        self.assertEqual(set(ev), set(T.PROPS))
        self.assertEqual(p["id"], "a" * 32)
        self.assertEqual(p["verbs"], {"claim": 3, "other": 1})
        self.assertEqual((p["calls"], p["agents"], p["fleets"], p["harness"], p["harnesses"]), (4, "2-3", "1", "claude-code", ["claude-code", "none"]))
        self.assertEqual((p["wake"], p["mcp"], p["ci"], p["day"]), (True, True, False, "2027-01-15"))
        self.assertEqual(T.build_tag(), "+src")  # this suite runs tz from the source tree
        self.assertEqual(p["tz_version"], T.tally({}, "get", install="a" * 32, agent=None, fleet=None, env={}, wake=False, mcp=False)["v"] + "+src")
        self.assertEqual(T.payload({**day, "build": "+g1234567"}, "a" * 32)["tz_version"][-9:], "+g1234567")
        text = json.dumps(ev)
        for secret in ("alice", "bob", "acme", "secret", "passwd", "/Users", self.home):
            self.assertNotIn(secret, text)
        self.assertEqual([T.bucket(n) for n in (0, 1, 2, 3, 4, 9, 10, 500)], ["0", "1", "2-3", "2-3", "4-9", "4-9", "10+", "10+"])

    def test_off_switches_record_nothing(self) -> None:
        for var, val in (("TZ_TELEMETRY", "0"), ("TZ_TELEMETRY", "off"), ("DO_NOT_TRACK", "1")):
            with mock.patch.dict(os.environ, {var: val}):
                self.assertEqual(T.record("claim"), "off")
        self.assertFalse(os.path.exists(os.path.join(self.tdir, "usage.json")))
        self.assertEqual(T.record("claim"), "counted")
        self.assertEqual(self.run_tz("telemetry", "off")[0], 0)
        self.assertEqual(T.load(self.tdir), {"on": False})  # the ID and counts are gone
        self.assertFalse(os.path.exists(os.path.join(self.tdir, "usage.json")))
        self.assertEqual(T.record("claim"), "off")
        self.run_tz("telemetry", "on")
        with mock.patch.dict(os.environ, {"CI": "true"}):  # CI stays on and says so
            self.assertEqual(T.record("claim"), "counted")
        self.assertIs(self.day()["ci"], True)

    def test_nothing_is_counted_or_sent_until_someone_turns_it_on(self) -> None:
        shutil.rmtree(self.tdir)
        with mock.patch.object(T, "_spawn", side_effect=AssertionError("sent")):
            self.assertEqual([T.record("claim", now=now) for now in (DAY1, DAY2)], ["off", "off"])
        self.assertFalse(os.path.exists(self.tdir))  # not even an ID
        self.assertIn("telemetry: off (the default)", self.run_tz("telemetry")[1])
        self.assertIn("telemetry: on (you turned it on)", self.run_tz("telemetry", "on")[1])
        self.assertEqual(T.record("claim"), "counted")

    def test_an_install_the_old_default_had_on_is_off_and_forgotten(self) -> None:
        T._write(os.path.join(self.tdir, "config.json"), {"id": "a" * 32})  # what 2.7.0 left when nobody chose
        for name in ("usage.json", "pending.json"):
            T._write(os.path.join(self.tdir, name), {"day": T.today(DAY1), "verbs": {"claim": 3}})
        with mock.patch.object(T, "_spawn", side_effect=AssertionError("sent")):
            self.assertEqual(T.record("claim", now=DAY2), "off")
        self.assertEqual([n for n in os.listdir(self.tdir) if n.endswith(".json")], [])
        T._write(os.path.join(self.tdir, "config.json"), {"on": True, "id": "a" * 32})  # someone ran tz telemetry on
        self.assertEqual(T.record("claim", now=DAY1), "counted")
        self.assertEqual(T.load(self.tdir)["id"], "a" * 32)

    def test_one_send_a_day_from_the_first_call_after_the_day_turns(self) -> None:
        sent: list[dict] = []
        with mock.patch.object(T, "_spawn", sent.append):
            for _ in range(3):
                self.assertEqual(T.record("claim", agent="a", now=DAY1), "counted")
            self.assertEqual([T.record("done", now=DAY2) for _ in range(3)], ["sending", "counted", "counted"])
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]["body"]["verbs"], {"claim": 3})
            self.assertEqual(sent[0]["body"]["day"], T.today(DAY1))
            self.assertEqual(self.day()["verbs"], {"done": 3})
            # The send failed: the pending day waits, and the next day tries once more with the newer day
            self.assertEqual(T.record("get", now=DAY2 + 86400), "sending")
            self.assertEqual(sent[1]["body"]["verbs"], {"done": 3})
        self.assertEqual(len(sent), 2)

    def serve(self, hang: bool = False) -> str:
        need_local_bind(self)
        handler = type("H", (_Fake,), {"got": [], "hang": hang})
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.got = handler.got
        return f"http://127.0.0.1:{srv.server_address[1]}"

    def yesterday(self) -> None:
        """Leave a finished day behind, as an install that ran tz yesterday would."""
        with mock.patch.object(T, "_spawn", lambda job: None):
            T.record("claim", agent="alice", fleet="acme", now=time.time() - 86400)

    def test_end_to_end_one_post_a_day_through_a_detached_child(self) -> None:
        with mock.patch.object(T, "HOST", self.serve()):
            self.yesterday()
            for _ in range(3):
                self.assertEqual(self.run_tz("help")[0], 0)
            end = time.monotonic() + 10
            while not self.got and time.monotonic() < end:
                time.sleep(0.05)
            time.sleep(0.3)  # room for a wrong second post to show up
        self.assertEqual(len(self.got), 1, self.got)
        got = self.got[0]
        self.assertEqual(got["path"], "/v1/daily")
        self.assertEqual(set(got["body"]), set(T.PROPS))
        self.assertEqual(got["body"]["verbs"], {"claim": 1})
        self.assertEqual(got["body"]["id"], T.load(self.tdir)["id"])
        end = time.monotonic() + 5
        while os.path.exists(os.path.join(self.tdir, "pending.json")) and time.monotonic() < end:
            time.sleep(0.05)
        self.assertFalse(os.path.exists(os.path.join(self.tdir, "pending.json")))  # sent days are dropped
        self.assertEqual(self.day()["verbs"], {"help": 3})
        if os.environ.get("TZ_SHOW_PAYLOAD"):
            print("\nposted:", json.dumps(got["body"], indent=1))

    def test_a_host_that_never_answers_does_not_slow_or_change_a_command(self) -> None:
        with mock.patch.object(T, "HOST", self.serve(hang=True)):
            self.yesterday()
            t0 = time.monotonic()
            code, out = self.run_tz("help")
            took = time.monotonic() - t0
        with mock.patch.dict(os.environ, {"TZ_TELEMETRY": "0"}):
            base, base_out = self.run_tz("help")
        self.assertEqual((code, out), (base, base_out))  # same exit code, nothing printed
        self.assertLess(took, 1.0)  # the child waits POST_TIMEOUT_S; the command does not
        self.assertTrue(os.path.exists(os.path.join(self.tdir, "pending.json")))  # kept for one more try tomorrow
        if os.environ.get("TZ_SHOW_PAYLOAD"):
            print(f"\nhung host: tz help took {took * 1000:.0f} ms")


    def test_the_worker_keeps_what_tz_sends_and_drops_anything_else(self) -> None:
        """telemetry-worker/index.js and `payload` must agree, or every install's days are dropped in silence."""
        node = shutil.which("node")
        if not node:
            self.skipTest("needs node")
        day: dict = {"day": T.today(time.time())}
        for cmd in ("claim", "claim", "done", "wait"):
            T.tally(day, cmd, install="b" * 32, agent="x", fleet="f", env={"CODEX_THREAD_ID": "1"}, wake=True, mcp=False)
        good = T.payload(day, "b" * 32)
        bad = [{**good, "host": "laptop"}, {**good, "verbs": {"claim": 2, "/etc": 1}}, {**good, "calls": 99},
               {**good, "id": "nope"}, {**good, "day": "2001-01-01"}, {k: v for k, v in good.items() if k != "mcp"}]
        script = ("const [w, evs] = [await import(process.argv[1]), JSON.parse(process.argv[2])];"
                  "const now = Math.floor(Date.now() / 1000);"
                  "console.log(JSON.stringify(evs.map((e) => { const d = w.cleanDaily(e, now); return d && w.dailyPoints(d); })));")
        out = subprocess.run([node, "--input-type=module", "-e", script, "file://" + os.path.abspath(WORKER), json.dumps([good, *bad])],
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        kept, *dropped = json.loads(out.stdout)
        self.assertEqual(dropped, [None] * len(bad))
        self.assertEqual([p["blobs"][0] for p in kept], ["day", "verb", "verb", "verb"])
        self.assertEqual({p["blobs"][3]: p["doubles"][0] for p in kept[1:]}, {"claim": 2, "done": 1, "wait": 1})
        self.assertEqual((kept[0]["indexes"], kept[0]["doubles"], kept[0]["blobs"][10]), (["b" * 32], [4, 0, 1, 0], "XX"))


if __name__ == "__main__":
    unittest.main()

"""Worker-profile conformance through real processes, sockets, and a loopback HTTP host."""
import concurrent.futures
import hashlib
import http.server
import json
import os
import signal
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import uuid

from tz.core import Fleet
from tz.daemon.server import FaceServer
from tz.mcp.transport import HostedTransport, UnixTransport, http_handler
from tz.mcp.worker_stdio import rpc

from . import need_local_bind

SRC = str(Path(__file__).resolve().parents[2] / "src")


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=tempfile.gettempdir())
        self.addCleanup(self.tmp.cleanup)
        self.home = self.tmp.name
        self.fleet = Fleet("demo", home=self.home, boards={"hidden": ["insider"]})
        self.addCleanup(self.fleet.close)
        self.server = FaceServer(self.fleet, home=self.home)
        self.server.start()
        self.addCleanup(self.server.close)
        self.alice = self.server.ticket("alice")
        self.bob = self.server.ticket("bob")
        self.unix = UnixTransport(self.server.path, self.alice)
        self.peer = UnixTransport(self.server.path, self.bob)
        self.env = {**os.environ, "PYTHONPATH": SRC, "TZ_HOME": self.home, "TZ_FLEET": "demo",
                    "TZ_AGENT": "alice", "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": self.home}
        self.env.pop("TZ_JOIN_CODE", None)
        self.env.pop("TZ_TICKET_FILE", None)
        self.env.pop("TZ_SEAT_FILE", None)
        self.repo = Path(self.home) / "repo"
        self.repo.mkdir()
        (self.repo / "a.txt").write_text("before\n")

    def call(self, transport, name, args, rid=None, **extra):
        return rpc(transport, "tz/worker", {"name": name, "arguments": args, "request_id": rid or uuid.uuid4().hex, **extra})

    def cli(self, agent, args, **kwargs):
        return subprocess.run([sys.executable, "-m", "tz", *args], cwd=self.repo,
                              env=dict(self.env, TZ_AGENT=agent), capture_output=True, text=True, timeout=10, **kwargs)

    def http(self):
        def dispatch(ticket, request):
            return UnixTransport(self.server.path, ticket).exchange(request)
        need_local_bind(self)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), http_handler(dispatch))
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}/world"

    def test_stdio_all_four_and_subscription_over_both_transports(self):
        urls = ["unix://" + self.server.path, self.http()]
        catalogs = []
        for index, url in enumerate(urls):
            scope = "module" + str(index)
            key = "contract/" + scope
            calls = [("initialize", {}), ("tools/list", {}),
                     ("tools/call", {"name": "tz_claim", "arguments": {"scope": scope}}),
                     ("tools/call", {"name": "tz_post", "arguments": {"to": "key:" + key, "text": "v1"}}),
                     ("tools/call", {"name": "tz_sync", "arguments": {"selector": "key:" + key, "ack": True}}),
                     ("tools/call", {"name": "tz_done", "arguments": {"scope": scope}}),
                     ("tz/subscribe", {"until": {"free": scope}, "timeout_ms": 50})]
            requests = "".join(json.dumps({"jsonrpc": "2.0", "id": i, "method": m, "params": p}) + "\n"
                               for i, (m, p) in enumerate(calls))
            # A Python audit hook installed in the child observes real opens, including os.open.
            site = Path(self.home) / "audit"
            site.mkdir(exist_ok=True)
            (site / "sitecustomize.py").write_text(
                "import os,sys\ndef guard(event,args):\n"
                " if event=='open' and isinstance(args[0], str) and os.path.basename(args[0]) in ('log.jsonl','leases.json'):\n"
                "  os._exit(97)\nsys.addaudithook(guard)\n")
            env = dict(self.env, TZ_RELAY_TOKEN=self.alice, PYTHONPATH=str(site) + os.pathsep + SRC)
            cp = subprocess.run([sys.executable, "-m", "tz", "relay", "--profile", "worker", "--url", url],
                                input=requests, cwd=self.repo, env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(cp.returncode, 0, cp.stderr)
            results = {r["id"]: r["result"] for line in cp.stdout.splitlines() if (r := json.loads(line))}
            catalogs.append(json.dumps(results[1], separators=(",", ":")))
            self.assertEqual([t["name"] for t in results[1]["tools"]], ["tz_claim", "tz_done", "tz_post", "tz_sync"])
            bodies = [json.loads(results[i]["content"][0]["text"]) for i in range(2, 6)]
            self.assertEqual([bodies[0]["outcome"], bodies[1]["outcome"], bodies[3]["outcome"]],
                             ["granted", "posted", "released"])
            self.assertEqual(bodies[2]["item"]["body"], "v1")
            self.assertTrue(all(set(b["delta"]) == {"from", "next", "head", "more", "items"} for b in bodies))
            self.assertEqual(results[6]["reason"], "free")
        self.assertEqual(*catalogs)
        self.assertEqual(hashlib.sha256(catalogs[0].encode()).hexdigest(),
                         "1207514834f033ce7b06cd728364a795ff28c1a3b6dcd52f89b044e0186a3d30")

    def test_explicit_ack_visibility_idempotency_and_history(self):
        info = rpc(self.unix, "initialize", {})
        self.fleet.publish({"kind": "evidence", "body": "private"}, key="contract/private", board="hidden")
        p = {"to": "ask:alice", "text": "review?"}
        first = self.call(self.peer, "tz_post", p, rid="p1")
        duplicate = self.call(self.peer, "tz_post", p, rid="p1")
        self.assertEqual(first["address"], duplicate["address"])
        self.assertEqual(first["delivery"], "queued_no_driver")
        with self.assertRaisesRegex(ValueError, "reused"):
            self.call(self.peer, "tz_post", dict(p, text="different"), rid="p1")
        preview = self.call(self.unix, "tz_sync", {})
        self.assertEqual(preview["delta"]["items"][0][1], "ask")
        rpc(self.unix, "tz/ack", {"ack": preview["receipt"]})
        inbox = self.call(self.unix, "tz_sync", {"selector": "inbox"}, since=self.fleet.seq)
        self.assertEqual(inbox["item"]["body"], "review?")
        self.assertEqual(self.call(self.unix, "tz_sync", {"selector": "inbox"})["item"]["address"], first["address"])
        with self.assertRaisesRegex(ValueError, "receipt"):
            rpc(self.peer, "tz/ack", {"ack": inbox["receipt"]})
        rpc(self.unix, "tz/ack", {"ack": inbox["receipt"], "log_id": info["log_id"]})
        self.assertEqual(self.call(self.unix, "tz_sync", {"selector": "inbox"})["status"], "timeout")
        missing = self.call(self.unix, "tz_sync", {"selector": "key:contract/privat"})
        self.assertEqual(missing["suggestions"], [])
        with self.assertRaisesRegex(ValueError, "reset_required"):
            self.call(self.unix, "tz_sync", {}, log_id="old")

    def test_three_processes_wait_for_every_holder(self):
        self.assertEqual(self.cli("alice", ["claim", "a.txt", "first"]).returncode, 0)
        self.assertEqual(self.cli("bob", ["claim", "a.txt", "second"]).returncode, 3)
        with subprocess.Popen([sys.executable, "-m", "tz", "wait", "a.txt", "--timeout", "4"],
                              env=dict(self.env, TZ_AGENT="cy"), cwd=self.repo,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as waiter:
            time.sleep(0.3)
            self.assertEqual(self.cli("alice", ["done", "a.txt"]).returncode, 0)
            with self.assertRaises(subprocess.TimeoutExpired):
                waiter.wait(0.3)
            self.assertEqual(self.cli("bob", ["done", "a.txt"]).returncode, 0)
            out, err = waiter.communicate(timeout=2)
        self.assertEqual(waiter.returncode, 0, err)
        self.assertIn("free", out)

    def test_exclusive_hook_and_read_version(self):
        def hook(agent, event, tool, *flags):
            payload = json.dumps({"session_id": agent + self.home, "hook_event_name": event, "tool_name": tool,
                                  "cwd": str(self.repo), "tool_input": {"file_path": str(self.repo / "a.txt")}})
            return self.cli(agent, ["hook", "-f", "demo", "--repo", str(self.repo), *flags], input=payload)

        self.assertEqual(self.cli("alice", ["claim", "a.txt", "--block"]).returncode, 0)
        self.assertEqual(self.cli("bob", ["claim", "a.txt"]).returncode, 3)
        denied = hook("bob", "PreToolUse", "Edit")
        self.assertEqual(json.loads(denied.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
        denied_exit = hook("bob", "PreToolUse", "Edit", "--exit-2")
        self.assertEqual((denied_exit.returncode, denied_exit.stdout), (2, ""))
        self.assertIn("alice", denied_exit.stderr)
        self.assertEqual(self.cli("alice", ["done", "a.txt"]).returncode, 0)
        for stage in ("PreToolUse", "PostToolUse"):
            clean = hook("bob", stage, "Read")
            self.assertEqual((clean.stdout, clean.stderr), ("", ""))
        (self.repo / "a.txt").write_text("after\n")
        self.assertIn("changed since read", hook("bob", "PreToolUse", "Edit").stdout)

    def test_local_driver_coalesces_and_runs_one_child(self):
        marker = self.repo / "started"
        script = "import sys; f=open(sys.argv[1],'ab'); f.write(sys.stdin.buffer.read()); f.close()"
        with subprocess.Popen([sys.executable, "-m", "tz", "wake-driver", "-f", "demo", "--once", "--",
                               sys.executable, "-c", script, str(marker)], cwd=self.repo,
                              env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as driver:
            try:
                for i in range(5):
                    self.call(self.peer, "tz_post", {"to": "ask:alice", "text": str(i)})
                out, err = driver.communicate(timeout=6)
            finally:
                if driver.poll() is None:
                    driver.kill()
                    driver.communicate()
        self.assertEqual(driver.returncode, 0, err)
        offers = [json.loads(s) for s in marker.read_text().splitlines()]
        self.assertEqual([o["count"] for o in offers], [5])
        self.assertEqual(self.call(self.peer, "tz_post", {"to": "ask:alice", "text": "later"})["delivery"], "queued_no_driver")

    def driver(self, code, *args, once=True):
        return subprocess.Popen([sys.executable, "-m", "tz", "wake-driver", "-f", "demo", *(["--once"] if once else []), "--",
                                 sys.executable, "-c", code, *map(str, args)], cwd=self.repo, env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def records(self, kind):
        with open(self.fleet.path, encoding="utf-8") as f:
            return [e["body"] for e in map(json.loads, f) if e["kind"] == kind]

    def reach(self, address, want):
        end = time.time() + 6
        while (got := rpc(self.peer, "tz/reach", {"message": address})["delivery"]) != want and time.time() < end:
            time.sleep(0.05)
        return got

    def test_a_failed_resume_frees_the_seat_and_its_mail_is_offered_again_three_times(self):
        keep = "import sys; f=open(sys.argv[1],'ab'); f.write(sys.stdin.buffer.read()); f.close()"
        marker = self.repo / "offers"
        first = self.call(self.peer, "tz_post", {"to": "ask:alice", "text": "one"})["address"]
        missing = self.cli("alice", ["wake-driver", "--once", "--", str(self.repo / "no-such-command")])
        self.assertEqual((missing.returncode, "No such file" in missing.stderr), (2, True), missing.stderr)  # a command that cannot start is a failed resume too
        self.assertEqual(rpc(self.unix, "tz/driver.status", {}), {"status": "queued_no_driver", "offer": None})
        for state in ("queued_no_driver", "resume_failed"):  # each failed resume closes its offer, so the next driver attaches and is offered the same mail
            with self.driver(keep + "; sys.exit(1)", marker) as failing:
                self.assertEqual(failing.wait(timeout=8), 2)
            self.assertEqual(rpc(self.unix, "tz/driver.status", {}), {"status": state, "offer": None})
        with self.driver(keep, marker) as good:
            try:
                self.assertEqual(self.reach(first, "resume_failed"), "resume_failed")
                time.sleep(1)  # the driver is attached by now. A fourth try on the same mail would show below as one more 1
                self.call(self.peer, "tz_post", {"to": "ask:alice", "text": "two"})
                self.assertEqual(good.wait(timeout=8), 0)  # new mail is offered, and the old mail with it
            finally:
                good.kill()
        self.assertEqual([json.loads(s)["count"] for s in marker.read_text().splitlines()], [1, 1, 2])

    def test_the_first_re_answer_to_a_wake_ask_wakes_the_asker_once_unless_it_was_read(self):
        keep = "import sys; f=open(sys.argv[1],'ab'); f.write(sys.stdin.buffer.read()); f.close()"
        marker = self.repo / "offers"

        def ask(text):
            sent = self.cli("alice", ["send", "bob", text, "--ask", "--wake", "--jsonl"])
            return json.loads(sent.stdout.splitlines()[0])["ok"]

        def waits(driver):  # a driver that is offered nothing is still running a second later
            time.sleep(1)
            return driver.poll() is None

        first = ask("what is the code")
        with self.driver(keep, marker) as woken:
            try:
                self.assertTrue(waits(woken))  # alice's own ask is not mail for alice
                self.assertEqual(self.cli("carol", ["send", "alice", "not an answer"]).returncode, 0)
                self.assertTrue(waits(woken))  # plain mail that answers nothing still wakes nobody
                self.assertEqual(self.cli("bob", ["send", "alice", "the code", "--re", first]).returncode, 0)  # bob adds no --wake
                self.assertEqual(woken.wait(timeout=8), 0)
            finally:
                woken.kill()
        self.assertEqual([json.loads(s)["count"] for s in marker.read_text().splitlines()], [1])
        second = ask("and the other code")
        self.assertEqual(self.cli("bob", ["send", "alice", "the other code", "--re", second]).returncode, 0)
        self.assertIn("the other code", self.cli("alice", ["recv", "--all"]).stdout)  # alice reads the answer herself
        with self.driver(keep, marker) as idle:
            try:
                self.assertTrue(waits(idle))  # an answer the asker has read wakes nobody
                self.assertEqual(self.cli("bob", ["send", "alice", "the code again", "--re", first]).returncode, 0)
                self.assertTrue(waits(idle))  # only the first answer to an ask wakes
            finally:
                idle.kill()
        self.assertEqual(len(marker.read_text().splitlines()), 1)

    def test_a_driver_killed_while_it_waits_frees_the_seat_at_once(self):
        def status():
            return rpc(self.unix, "tz/driver.status", {})["status"]
        with self.driver("pass", once=False) as waiting:
            end = time.time() + 6
            while status() != "queued" and time.time() < end:
                time.sleep(0.05)
            self.assertEqual(status(), "queued")
            waiting.kill()
        end = time.time() + 3  # the lease alone would hold the seat for 45 s and tell senders "queued"
        while status() != "queued_no_driver" and time.time() < end:
            time.sleep(0.05)
        self.assertEqual(status(), "queued_no_driver")

    def test_an_idle_driver_stopped_by_sigterm_exits_143_and_says_nothing(self):
        def status():
            return rpc(self.unix, "tz/driver.status", {})["status"]
        with self.driver("pass", once=False) as idle:
            end = time.time() + 6
            while status() != "queued" and time.time() < end:
                time.sleep(0.05)
            self.assertEqual(status(), "queued")
            time.sleep(0.3)  # inside the long poll
            idle.terminate()
            _, err = idle.communicate(timeout=8)
        self.assertEqual((idle.returncode, err), (143, ""))
        self.assertEqual(status(), "queued_no_driver")

    def test_a_driver_stopped_mid_command_gives_its_offer_back(self):
        first = self.call(self.peer, "tz_post", {"to": "ask:alice", "text": "one"})["address"]
        with self.driver("import time; time.sleep(30)") as stopped:
            self.assertEqual(self.reach(first, "offered"), "offered")
            stopped.terminate()
            self.assertEqual(stopped.wait(timeout=8), 143)
        self.assertEqual(rpc(self.unix, "tz/driver.status", {}), {"status": "queued_no_driver", "offer": None})

    def test_a_driver_stopped_mid_command_stops_what_the_command_started(self):
        # A resume like `claude -p` starts tool and MCP processes. They go when the driver is stopped.
        spawn = ("import subprocess, sys, time; p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
                 "open(sys.argv[1], 'w').write(str(p.pid)); time.sleep(30)")
        for sig, code in ((signal.SIGTERM, 143), (signal.SIGINT, 130), (signal.SIGHUP, 129)):
            if sig == signal.SIGINT and signal.getsignal(signal.SIGINT) is signal.SIG_IGN:
                continue  # run under nohup or a script's `&`: the driver inherits the ignore, as Unix programs do
            with self.subTest(sig=sig.name):
                pidfile = self.repo / f"grandchild-{sig.name}"
                self.call(self.peer, "tz_post", {"to": "ask:alice", "text": sig.name})  # new mail, so a third failed try is still offered
                with self.driver(spawn, pidfile) as stopped:
                    end = time.time() + 8
                    while not (pidfile.exists() and pidfile.read_text()) and time.time() < end:
                        time.sleep(0.05)
                    grandchild = int(pidfile.read_text())
                    try:
                        stopped.send_signal(sig)
                        self.assertEqual(stopped.wait(timeout=8), code)
                        end = time.time() + 3  # killed, then reaped by init
                        while time.time() < end:
                            try:
                                os.kill(grandchild, 0)
                            except ProcessLookupError:
                                break
                            time.sleep(0.05)
                        else:
                            self.fail(f"grandchild {grandchild} outlived a driver stopped by {sig.name}")
                    finally:
                        try:
                            os.kill(grandchild, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                self.assertEqual(rpc(self.unix, "tz/driver.status", {})["offer"], None)

    def test_a_driver_that_leaves_with_its_offer_open_gives_it_back(self):
        # A driver stopped after the daemon hands it an offer and before its command starts never learns the offer's id.
        self.call(self.peer, "tz_post", {"to": "ask:alice", "text": "one"})
        token = rpc(self.unix, "tz/driver.register", {})["driver"]
        offer = rpc(self.unix, "tz/driver.next", {"driver": token})
        self.assertEqual(rpc(self.unix, "tz/driver.unregister", {"driver": token})["outcome"], "closed")
        self.assertEqual(rpc(self.unix, "tz/driver.status", {}), {"status": "queued_no_driver", "offer": None})
        self.assertEqual(self.records("worker.release"), [offer])
        again = rpc(self.unix, "tz/driver.next", {"driver": rpc(self.unix, "tz/driver.register", {})["driver"]})
        self.assertEqual((again["through"], again["count"]), (offer["through"], offer["count"]))  # the next driver is offered it

    def test_a_long_resume_keeps_its_offer_and_a_dead_driver_s_offer_is_named_and_released(self):
        pidfile = self.repo / "pid"
        first = self.call(self.peer, "tz_post", {"to": "ask:alice", "text": "one"})["address"]
        with self.driver("import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(60)", pidfile) as dead:
            self.assertEqual(self.reach(first, "offered"), "offered")
            while not pidfile.read_text() if pidfile.exists() else True:
                time.sleep(0.05)
            time.sleep(16)  # longer than a driver is believed alive with no word from it
            self.assertEqual(rpc(self.unix, "tz/driver.status", {})["status"], "offered")  # the driver said it is still there
            self.assertEqual(self.records("worker.lost"), [])
            held = self.cli("alice", ["wake-driver", "--release"])
            self.assertEqual((held.returncode, "still runs this offer" in held.stderr), (2, True), held.stderr)  # a running resume is not offered twice
            dead.kill()
            os.kill(int(pidfile.read_text()), 9)
        self.assertIn("tz wake-driver --release", self.cli("alice", ["doctor"]).stdout)
        end = time.time() + 20
        while not self.records("worker.lost") and time.time() < end:
            time.sleep(0.2)
        self.assertEqual(self.records("worker.lost"), self.records("worker.offer"))  # the log says the driver went silent, for readers that cannot ask the daemon
        end = time.time() + 20
        while self.cli("alice", ["wake-driver", "--release"]).returncode and time.time() < end:
            time.sleep(1)
        self.assertEqual(rpc(self.unix, "tz/driver.status", {}), {"status": "queued_no_driver", "offer": None})
        self.assertNotIn("wake-driver --release", self.cli("alice", ["doctor"]).stdout)
        marker = self.repo / "offers"
        with self.driver("import sys; open(sys.argv[1], 'wb').write(sys.stdin.buffer.read())", marker) as good:
            try:
                self.assertEqual(good.wait(timeout=8), 0)  # no 45 s wait for the dead driver's lease
            finally:
                good.kill()
        self.assertEqual(json.loads(marker.read_text())["count"], 1)


    def test_a_driver_that_goes_silent_is_logged_once_and_may_still_finish(self):
        self.call(self.peer, "tz_post", {"to": "ask:alice", "text": "one"})
        with mock.patch("tz.daemon.worker.BUSY", 0.3):
            token = rpc(self.unix, "tz/driver.register", {})["driver"]
            offer = rpc(self.unix, "tz/driver.next", {"driver": token})
            end = time.time() + 5
            while not self.records("worker.lost") and time.time() < end:
                time.sleep(0.05)
            time.sleep(0.7)
            self.assertEqual(self.records("worker.lost"), [offer])  # once
            with open(self.fleet.path, encoding="utf-8") as f:
                at = next(e["t"] for e in map(json.loads, f) if e["kind"] == "worker.lost")
            self.assertLess(self.fleet.state.heard["alice"], at)  # the daemon wrote it: a silent seat must not look active
            self.assertEqual(rpc(self.unix, "tz/driver.status", {}), {"status": "delivery_unknown", "offer": offer})  # and the offer stays open
            self.assertEqual(rpc(self.unix, "tz/driver.ack", {"driver": token, "offer": offer["id"]})["outcome"], "received")  # a stalled driver that comes back still ends it

    def test_an_offer_left_open_across_a_restart_is_logged_as_lost_once(self):
        self.call(self.peer, "tz_post", {"to": "ask:alice", "text": "one"})
        offer = rpc(self.unix, "tz/driver.next", {"driver": rpc(self.unix, "tz/driver.register", {})["driver"]})
        self.server.close()
        self.fleet.close()
        for _ in range(2):  # the second restart finds the record and adds none
            with mock.patch("tz.daemon.worker.BUSY", 0.3), Fleet("demo", home=self.home) as reopened:
                server = FaceServer(reopened, home=self.home)
                server.start()
                try:
                    self.assertEqual(rpc(UnixTransport(server.path, self.alice), "tz/driver.status", {})["status"], "delivery_unknown")
                    end = time.time() + 5
                    while not self.records("worker.lost") and time.time() < end:
                        time.sleep(0.05)
                    time.sleep(0.7)
                finally:
                    server.close()
            self.assertEqual(self.records("worker.lost"), [offer])

    def test_real_tls_https_and_websocket(self):
        import base64
        import shutil
        import ssl
        import struct

        if not shutil.which("openssl"):
            self.skipTest("openssl required to mint the disposable loopback test certificate")
        cert, private = str(self.repo / "test.crt"), str(self.repo / "test.key")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
                        "-keyout", private, "-out", cert], capture_output=True, check=True)
        server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_tls.load_cert_chain(cert, private)
        client_tls = ssl.create_default_context(cafile=cert)
        unix_path = self.server.path

        def dispatch(ticket, request):
            return UnixTransport(unix_path, ticket).exchange(request)

        class Handler(http_handler(dispatch)):
            def do_GET(self):
                key = self.headers["Sec-WebSocket-Key"]
                accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
                self.send_response(101)
                self.send_header("Connection", "Upgrade")
                self.send_header("Upgrade", "websocket")
                self.send_header("Sec-WebSocket-Accept", accept.decode())
                self.end_headers()
                op, length = self.rfile.read(2)
                assert op == 129 and length & 128
                length &= 127
                if length == 126:
                    length = int.from_bytes(self.rfile.read(2), "big")
                mask = self.rfile.read(4)
                body = bytes(v ^ mask[i % 4] for i, v in enumerate(self.rfile.read(length)))
                response = dispatch(self.headers["Authorization"].removeprefix("Bearer "), json.loads(body))
                data = json.dumps(response).encode()
                # Fragment the reply so a read aligned to TCP packets cannot pass by accident.
                self.wfile.write(bytes([1, 8]) + data[:8])
                rem = data[8:]
                length = bytes([len(rem)]) if len(rem) < 126 else b'\x7e' + struct.pack("!H", len(rem))
                self.wfile.write(b'\x80' + length + rem)
                self.wfile.flush()
                self.rfile.read(8)  # masked normal-close frame

        need_local_bind(self)
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        httpd.socket = server_tls.wrap_socket(httpd.socket, server_side=True)
        thread = threading.Thread(target=httpd.serve_forever)
        thread.start()
        try:
            for scheme in ["https", "wss"]:
                url = f"{scheme}://localhost:{httpd.server_port}/world"
                transport = HostedTransport(url, self.alice, context=client_tls)
                self.assertEqual(len(rpc(transport, "tools/list", {})["tools"]), 4)
                self.assertEqual(self.call(transport, "tz_claim", {"scope": scheme})["outcome"], "granted")
                self.assertEqual(self.call(transport, "tz_done", {"scope": scheme})["outcome"], "released")
        finally:
            httpd.shutdown()
            thread.join()
            httpd.server_close()

    def test_subscription_cancel_and_expiry_without_other_traffic(self):
        rpc(self.peer, "tz/cancel", {"wait_id": "early"})
        with self.assertRaisesRegex(ValueError, "cancelled"):
            rpc(self.peer, "tz/subscribe", {"wait_id": "early", "until": {"inbox": "unread"}, "timeout_ms": 5000})
        self.assertEqual(self.cli("alice", ["claim", "a.txt", "--ttl", "1"]).returncode, 0)
        with concurrent.futures.ThreadPoolExecutor() as pool:
            future = pool.submit(rpc, self.peer, "tz/subscribe",
                                 {"until": {"free": "a.txt"}, "wait_id": "one", "timeout_ms": 5000})
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                world = self.server._worker_world
                if world:
                    with world.changed:
                        if ("bob", "one") in world.waits:
                            break
                time.sleep(0.01)
            rpc(self.peer, "tz/cancel", {"wait_id": "one"})
            with self.assertRaisesRegex(ValueError, "cancelled"):
                future.result(timeout=2)
        result = rpc(self.peer, "tz/subscribe", {"until": {"free": "a.txt"}, "timeout_ms": 3000})
        self.assertEqual(result["status"], "ready")

    def test_reopen_preserves_idempotency_and_explicit_ack(self):
        p = {"to": "ask:alice", "text": "question"}
        first = self.call(self.peer, "tz_post", p, rid="stable")
        inbox = self.call(self.unix, "tz_sync", {"selector": "inbox"})
        rpc(self.unix, "tz/ack", {"ack": inbox["receipt"]})
        self.server.close()
        self.fleet.close()
        with Fleet("demo", home=self.home) as reopened:
            server = FaceServer(reopened, home=self.home)
            server.start()
            try:
                bob = UnixTransport(server.path, self.bob)
                replayed = self.call(bob, "tz_post", p, rid="stable")
                self.assertEqual(replayed["address"], first["address"])
                alice = UnixTransport(server.path, self.alice)
                self.assertEqual(self.call(alice, "tz_sync", {"selector": "inbox"})["status"], "timeout")
                self.assertEqual(len(reopened.state.messages.messages), 1)
            finally:
                server.close()

    def test_stored_ask_is_fully_delivered_before_stdio_ack(self):
        body = "é" * 17000
        self.call(self.peer, "tz_post", {"to": "ask:alice", "text": body})
        requests = [
            ("tools/call", {"name": "tz_sync", "arguments": {"selector": "inbox"}}),
            ("tools/call", {"name": "tz_sync", "arguments": {"selector": "inbox", "ack": True}}),
            ("tz/subscribe", {"until": {"inbox": "unread"}, "timeout_ms": 60_000}),
        ]
        lines = "".join(json.dumps({"jsonrpc": "2.0", "id": i, "method": m, "params": p}) + "\n"
                        for i, (m, p) in enumerate(requests))
        result = subprocess.run([sys.executable, "-m", "tz", "relay", "--profile", "worker", "--url", self.http()],
                                input=lines, env=dict(self.env, TZ_RELAY_TOKEN=self.alice), cwd=self.repo,
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        first, second = [json.loads(line)["result"] for line in result.stdout.splitlines()]
        self.assertEqual(json.loads(first["content"][0]["text"])["item"]["body"], body)
        self.assertEqual(json.loads(second["content"][0]["text"])["status"], "timeout")

    def test_exclusive_race_is_atomic(self):
        with concurrent.futures.ThreadPoolExecutor() as pool:
            outcomes = list(pool.map(lambda tr: self.call(tr, "tz_claim", {"scope": "one", "mode": "exclusive"})["outcome"],
                                     [self.unix, self.peer]))
        self.assertCountEqual(outcomes, ["granted", "busy"])
        # A different scope held by the same owner must retain its advisory mode.
        self.call(self.unix, "tz_claim", {"scope": "two"})
        self.assertEqual(self.call(self.peer, "tz_claim", {"scope": "two"})["outcome"], "shared_warning")

    def test_local_symlink_and_directory_spellings_share_a_grant(self):
        (self.repo / "alias").symlink_to("a.txt")
        self.assertEqual(self.cli("alice", ["claim", "--block", "alias"]).returncode, 0)
        self.assertEqual(self.call(self.peer, "tz_claim", {"scope": "a.txt"})["outcome"], "busy")
        event = {"session_id": "bob", "cwd": str(self.repo), "tool_name": "Edit",
                 "tool_input": {"file_path": str(self.repo / "alias")}}
        denied = self.cli("bob", ["hook", "--repo", str(self.repo)], input=json.dumps(event))
        self.assertEqual(json.loads(denied.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(self.cli("alice", ["done", "alias"]).returncode, 0)
        (self.repo / "dir").mkdir()
        self.assertEqual(self.cli("alice", ["claim", "--block", "dir/"]).returncode, 0)
        self.assertEqual(self.call(self.unix, "tz_done", {"scope": "dir"})["outcome"], "released")

    def test_done_on_the_mcp_tools_returns_the_input_that_moved(self):
        def ship(tag):
            self.assertEqual(self.call(self.unix, "tz_claim", {"scope": "artifact://api"})["outcome"], "granted")
            self.assertNotIn("stale_inputs", self.call(self.unix, "tz_done", {"scope": "artifact://api", "etag": tag}))

        ship("v1")
        self.assertEqual(self.call(self.peer, "tz_claim", {"scope": "exp://l2", "depends_on": {"artifact://api": "v1"}})["outcome"], "granted")
        ship("v2")
        done = self.call(self.peer, "tz_done", {"scope": "exp://l2"})
        self.assertEqual([(i["scope"], i["expected"], i["current"]) for i in done["stale_inputs"]], [("artifact://api", "v1", "v2")])

    def test_a_link_that_leaves_the_repo_is_claimed_where_the_edit_hook_puts_it(self):
        plain, other = Path(self.home) / "plain", Path(self.home) / "other"
        for folder in (plain / "plans", other / ".git", other / "src", self.repo / "sub"):
            folder.mkdir(parents=True)
        (plain / "plans" / "p.md").write_text("plan\n")
        (other / "src" / "f.py").write_text("x = 1\n")
        (self.repo / "q").symlink_to(plain)  # no git tracks the target: the claim is on the real path, whichever link led there
        (self.repo / "qq").symlink_to("q")
        (self.repo / "one.md").symlink_to(plain / "plans" / "p.md")
        (self.repo / "g").symlink_to(other)  # the target is a repo: the claim belongs to that repo
        run = lambda agent, cwd, *args, **kw: subprocess.run([sys.executable, "-m", "tz", *args], cwd=cwd, env=dict(self.env, TZ_AGENT=agent), capture_output=True, text=True, timeout=10, **kw)  # noqa: E731
        took = self.cli("alice", ["claim", "--block", "q/plans/p.md", "a.txt"])  # was: q/plans/p.md resolves outside this repo
        self.assertEqual(took.returncode, 0, took.stderr)
        self.assertIn("ok claim q/plans/p.md a.txt", took.stdout)
        for cwd, spelling in ((self.repo, "qq/plans/p.md"), (self.repo, "one.md"), (self.repo, "sub/../q/plans/p.md"), (self.repo, str(self.repo / "q" / "plans" / "p.md"))):
            met = run("bob", cwd, "claim", spelling, "same file")
            self.assertEqual((spelling, met.returncode), (spelling, 3), met.stderr + met.stdout)  # one file under every spelling
            self.assertIn("alice", met.stderr + met.stdout)
        for cwd, path in ((self.repo, self.repo / "q" / "plans" / "p.md"), (self.repo, self.repo / "qq" / "plans" / "p.md"), (self.repo, plain / "plans" / "p.md")):
            event = {"session_id": "bob", "cwd": str(cwd), "tool_name": "Edit", "tool_input": {"file_path": str(path)}}
            denied = self.cli("bob", ["hook", "--repo", str(self.repo)], input=json.dumps(event))
            self.assertEqual(json.loads(denied.stdout)["hookSpecificOutput"]["permissionDecision"], "deny", str(path))
        waiter = subprocess.Popen([sys.executable, "-m", "tz", "wait", "qq/plans/p.md", "--timeout", "8"], cwd=self.repo, env=dict(self.env, TZ_AGENT="bob"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        time.sleep(1.0)
        self.assertIsNone(waiter.poll())  # held, so the wait is still on; was: refused, or "is free" at once
        self.assertEqual(self.cli("alice", ["done", "one.md"]).returncode, 0)
        out, err = waiter.communicate(timeout=8)
        self.assertIn("ok wait qq/plans/p.md is free", out, err)
        took = self.cli("alice", ["claim", "g/src/f.py", "through the link"])
        self.assertEqual(took.returncode, 0, took.stderr)
        self.assertIn("ok claim g/src/f.py", took.stdout)
        direct = run("bob", other, "claim", "src/f.py", "from inside")
        self.assertEqual(direct.returncode, 3, direct.stderr)  # the two spellings are one file
        self.assertIn("overlap: alice is editing", direct.stderr + direct.stdout)
        self.assertEqual(self.cli("alice", ["claim", "a.txt", "g/src/f.py", "two repos"]).returncode, 2)
        for folder in (plain / "src", self.repo / "src"):
            folder.mkdir()
            (folder / "f.py").write_text("y = 2\n")
        self.assertEqual(self.cli("alice", ["claim", "--block", "q/src/f.py"]).returncode, 0)
        own = self.cli("bob", ["claim", "src/f.py", "the repo's own file"])
        self.assertEqual(own.returncode, 0, own.stderr)  # a file behind a link is not this repo's file of the same tail
        self.assertEqual(self.cli("alice", ["claim", "../plain/plans/p.md", "no link"]).returncode, 2)  # not typed through the workspace

    def test_hosted_long_poll_and_key_suggestions(self):
        url = self.http()
        alice = HostedTransport(url, self.alice)
        bob = HostedTransport(url, self.bob)
        self.call(alice, "tz_claim", {"scope": "future/file"})
        with concurrent.futures.ThreadPoolExecutor() as pool:
            waiter = pool.submit(rpc, bob, "tz/subscribe", {"until": {"free": "future/file"}, "timeout_ms": 2500})
            with self.assertRaises(TimeoutError):
                waiter.result(timeout=0.15)
            self.call(alice, "tz_done", {"scope": "future/file", "summary": "verified"})
            self.assertEqual(waiter.result(timeout=2)["reason"], "free")
        self.call(alice, "tz_post", {"to": "key:contract/schema", "text": "abc"})
        self.assertEqual(self.call(bob, "tz_sync", {"selector": "key:contract/schma"})["suggestions"], ["contract/schema"])
        wrong = HostedTransport(url, "invalid-fixture")
        with self.assertRaises(ValueError):
            rpc(wrong, "tools/list", {})

    def test_strict_patch_denies_every_destination_and_fails_closed(self):
        self.cli("alice", ["claim", "a.txt", "--block"])
        payload = {"session_id": "bob", "hook_event_name": "PreToolUse", "cwd": str(self.repo),
                   "tool_name": "apply_patch", "tool_input": {"command": "*** Begin Patch\n*** Update File: other\n*** Move to: a.txt\n*** End Patch"}}
        denied = self.cli("bob", ["hook", "--repo", str(self.repo), "--block"], input=json.dumps(payload))
        self.assertEqual(json.loads(denied.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
        # No partial grant on the source path after the multi-scope refusal.
        self.assertEqual(self.call(self.unix, "tz_claim", {"scope": "other", "mode": "exclusive"})["outcome"], "granted")
        payload["tool_input"]["command"] = "*** Begin Patch\n*** Add File: new.txt\n+one\n*** End Patch"
        clear = self.cli("bob", ["hook", "--repo", str(self.repo), "--block"], input=json.dumps(payload))
        self.assertEqual((clear.returncode, clear.stdout, clear.stderr), (0, "", ""))
        down = self.cli("bob", ["hook", "--socket", self.home + "/absent", "--repo", str(self.repo),
                                "--block", "--exit-2"], input=json.dumps(payload))
        self.assertEqual((down.returncode, down.stdout), (2, ""))

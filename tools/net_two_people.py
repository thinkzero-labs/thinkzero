"""Two people share one fleet whose hub runs in a container, which is neither person's machine.

    python3 tools/net_two_people.py [--image tzports-base:slim]

The hub runs this checkout's tz in a local Docker image (no download; the image needs python3.12+ and openssl), with
its port published on 127.0.0.1 only. Two homes on this machine play two people's laptops: each joins
with its own invite code and no ssh, and the script checks the acceptance test of the multi-machine design:
(a) join by code, (b) claims and overlap warnings both ways, (c) the guest's refusals, (d) the bug log, (e) revoking. Prints one line per check and exits 1 if any fails. Not part of the suite: it
needs Docker.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.abspath(os.path.join(HERE, "..", "src"))
sys.path.insert(0, SRC)

from tz.daemon.lifecycle import daemon_stop  # noqa: E402
from tz.daemon.paths import fleet_dir  # noqa: E402
from tz.daemon.remote import link_of  # noqa: E402

HUB = r'''
import json, os, subprocess, sys, threading, time
sys.path.insert(0, "/tz/src")
from tz.daemon import members as mb
from tz.daemon.listener import Listener
from tz.daemon.paths import fleet_dir
os.makedirs("/hub", exist_ok=True)
open("/hub/shared.py", "w").write('NAME = "shared"\nFLEET = {"rights": {"lee": ["steer"]}}\nTASKS = []\n')
env = {**os.environ, "PYTHONPATH": "/tz/src", "TZ_AGENT": "hub", "TZ_TELEMETRY": "0"}
subprocess.run([sys.executable, "-m", "tz", "up", "/hub/shared.py", "--daemon", "--home", "/hub"], check=True, env=env, cwd="/hub")
subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", "/hub/k.pem",
                "-out", "/hub/c.pem", "-days", "2", "-subj", "/CN=tz-hub"], check=True, capture_output=True)
lis = Listener("shared", "/hub", "0.0.0.0", 7443, "/hub/c.pem", "/hub/k.pem", say=lambda m: print("hub:", m, flush=True))
folder = fleet_dir("shared", "/hub")
lee = mb.make_machine_invite(folder, "shared", kind="collaborator", label="lee")
ana = mb.make_machine_invite(folder, "shared", kind="collaborator", label="ana")
json.dump({"pin": lis.pin, "lee": lee["code"], "ana": ana["code"]}, open("/out/invites.tmp", "w"))
os.replace("/out/invites.tmp", "/out/invites.json")
def revoker():  # the script asks for a revoke by writing /out/revoke, as a person would run tz invite --revoke on the hub
    while True:
        time.sleep(0.2)
        if os.path.exists("/out/revoke"):
            mb.revoke_machine(folder, open("/out/revoke").read().strip())
            os.replace("/out/revoke", "/out/revoked")
threading.Thread(target=revoker, daemon=True).start()
lis.serve()
'''


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Run:
    def __init__(self, image: str) -> None:
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="tzc-", dir="/tmp"))
        self.out = os.path.join(self.tmp, "out")
        os.makedirs(self.out)
        self.image, self.port, self.name = image, free_port(), f"tz-hub-{os.getpid()}"
        self.failed = 0

    def check(self, label: str, ok: bool, evidence: str = "") -> None:
        self.failed += not ok
        print(f"{'PASS' if ok else 'FAIL'} {label}" + (f"\n     {evidence.strip()}" if evidence.strip() else ""), flush=True)

    def tz(self, home: str, agent: str, *args: str) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("TZ_")}
        env.update(PYTHONPATH=SRC, TZ_AGENT=agent, TZ_SEAT_FILE=os.path.join(home, f"seat-{agent}.json"), TZ_TELEMETRY="0")
        return subprocess.run([sys.executable, "-m", "tz", *args, "-f", "shared", "--home", home], cwd=os.path.join(home, "repo"), env=env, capture_output=True, text=True, timeout=60)

    def start_hub(self) -> dict:
        with open(os.path.join(self.tmp, "hub.py"), "w", encoding="utf-8") as fh:
            fh.write(HUB)
        subprocess.run(["docker", "run", "-d", "--rm", "--name", self.name, "-p", f"127.0.0.1:{self.port}:7443",
                        "-v", f"{SRC}:/tz/src:ro", "-v", f"{self.tmp}/hub.py:/hub.py:ro", "-v", f"{self.out}:/out",
                        self.image, "python3", "-u", "/hub.py"], check=True, capture_output=True)
        path = os.path.join(self.out, "invites.json")
        for _ in range(300):
            if os.path.exists(path):
                with open(path, encoding="utf-8") as fh:
                    return json.load(fh)
            time.sleep(0.1)
        raise SystemExit("the hub never started:\n" + subprocess.run(["docker", "logs", self.name], capture_output=True, text=True).stdout)

    def person(self, who: str, code: str, pin: str) -> tuple[str, str]:
        """(their home, the name their machine got). They run `tz join` in their own clone, as a person would."""
        home = os.path.join(self.tmp, who)
        os.makedirs(home)
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run([*git, "clone", "-q", os.path.join(self.tmp, "origin"), os.path.join(home, "repo")], check=True, capture_output=True)
        got = self.join(home, who, code, pin)
        if got.returncode:
            raise SystemExit(f"{who} could not join: {got.stdout}{got.stderr}")
        return home, link_of(fleet_dir("shared", home))["here"]

    def join(self, home: str, who: str, code: str, pin: str) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("TZ_")}
        env.update(PYTHONPATH=SRC, TZ_AGENT=who, TZ_SEAT_FILE=os.path.join(home, f"seat-{who}.json"), TZ_TELEMETRY="0")
        return subprocess.run([sys.executable, "-m", "tz", "join", f"tzn://127.0.0.1:{self.port}/{code}#{pin}", "--home", home], cwd=os.path.join(home, "repo"), env=env, capture_output=True, text=True, timeout=60)

    def main(self) -> int:
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run([*git, "init", "-q", os.path.join(self.tmp, "origin")], check=True)
        subprocess.run([*git, "-C", os.path.join(self.tmp, "origin"), "commit", "-q", "--allow-empty", "-m", "first"], check=True)
        try:
            inv = self.start_hub()
            print(f"hub in container {self.name} ({self.image}), published on 127.0.0.1:{self.port}", flush=True)
            lee, sam_machine = self.person("lee", inv["lee"], inv["pin"])
            ana, ana_machine = self.person("ana", inv["ana"], inv["pin"])
            self.check("(a) both join with a code and no ssh", True, f"{sam_machine} and {ana_machine} joined {os.path.basename(fleet_dir('shared', ana))}")
            third = os.path.join(self.tmp, "x")
            subprocess.run([*git, "clone", "-q", os.path.join(self.tmp, "origin"), os.path.join(third, "repo")], check=True, capture_output=True)
            again = self.join(third, "eve", inv["ana"], inv["pin"])
            self.check("(a) a code works once", again.returncode != 0, again.stderr.strip().splitlines()[-1] if again.stderr.strip() else "")

            put = self.tz(lee, "lee", "put", "note/plan", "ship friday")
            self.check("(b) lee writes a note", put.returncode == 0, put.stdout + put.stderr)
            self.check("(b) ana reads lee's note", "ship friday" in self.tz(ana, "ana", "get", "note/plan").stdout)
            mine = self.tz(lee, "lee", "claim", "docs/plan.md", "cut 2.7.0")
            theirs = self.tz(ana, "ana", "claim", "docs/plan.md", "me too")
            self.check("(b) ana's claim meets lee's: a note, exit 0", mine.returncode == 0 and theirs.returncode == 0 and "note: lee." in theirs.stdout, theirs.stdout.splitlines()[0] if theirs.stdout else theirs.stderr)
            first = self.tz(ana, "ana", "claim", "docs/faq", "rewrite")
            second = self.tz(lee, "lee", "claim", "docs/faq", "typo")
            self.check("(b) lee's claim meets ana's: a note, exit 0", first.returncode == 0 and second.returncode == 0 and "note: ana." in second.stdout, second.stdout.splitlines()[0] if second.stdout else second.stderr)

            for label, args in (("(c) ana cannot write where seats act", ("put", "proposal/plan", "ship monday")),
                                ("(c) ana cannot write a decision", ("put", "dogfood/x", "x", "--kind", "decision")),
                                ("(c) ana cannot steer", ("steer", "build a shop"))):
                got = self.tz(ana, "ana", *args)
                self.check(label + ": exit 2", got.returncode == 2, got.stderr)
            posing = self.tz(ana, "lee", "put", "dogfood/as-lee", "x")
            seen = self.tz(lee, "lee", "get", "dogfood/as-lee").stdout
            self.check("(c) ana posing as lee is written as ana's machine", posing.returncode == 0 and f"lee.{ana_machine}" in seen, seen)

            bug = self.tz(ana, "ana", "bug", "tz recv printed nothing after a reply came in")
            key = bug.stdout.split()[2] if bug.returncode == 0 else ""
            self.check("(d) ana files a bug", bug.returncode == 0, bug.stdout + bug.stderr)
            board = self.tz(lee, "lee", "bugs").stdout
            self.check("(d) lee sees it in the bug log", bool(key) and key in board, board.splitlines()[0] if board else "")

            with open(os.path.join(self.out, "revoke"), "w", encoding="utf-8") as fh:
                fh.write(ana_machine)
            for _ in range(100):
                if os.path.exists(os.path.join(self.out, "revoked")):
                    break
                time.sleep(0.1)
            after = self.tz(ana, "ana", "put", "dogfood/after", "x")
            self.check("(e) after revoke ana is cut off: exit 2", after.returncode == 2 and "removed from this fleet" in after.stderr, after.stderr)
            self.check("(e) ana's earlier records stay", key in self.tz(lee, "lee", "bugs").stdout)
        finally:
            for who in ("lee", "ana", "x"):
                with contextlib.suppress(Exception):
                    daemon_stop("shared", home=os.path.join(self.tmp, who))
            subprocess.run(["docker", "logs", self.name], capture_output=True)
            subprocess.run(["docker", "stop", "-t", "2", self.name], capture_output=True)
            shutil.rmtree(self.tmp, ignore_errors=True)
        print(f"{'all checks passed' if not self.failed else f'{self.failed} checks failed'}", flush=True)
        return 1 if self.failed else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--image", default="tzports-base:slim", help="a local image with python3.12+ and openssl")
    sys.exit(Run(ap.parse_args().image).main())

"""Two fleets with one name in two homes share a seat file. Neither may lock the other out."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SRC = str(Path(__file__).resolve().parents[2] / "src")


class SeatHomeTests(unittest.TestCase):
    def test_a_scratch_fleet_with_the_same_name_does_not_lock_out_the_live_seat(self):
        tmp = tempfile.TemporaryDirectory(dir=tempfile.gettempdir())
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        (base / "repo").mkdir()
        subprocess.run(["git", "init", "-q"], cwd=base / "repo", check=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith("TZ_") and k != "XDG_STATE_HOME"}
        env.update(PYTHONPATH=SRC, TMPDIR=str(base), TZ_FLEET="demo", TZ_AGENT="worker", CLAUDE_CODE_SESSION_ID="one-session", PYTHONDONTWRITEBYTECODE="1")

        def tz(home, *args):
            return subprocess.run([sys.executable, "-m", "tz", *args], cwd=base / "repo", env=dict(env, TZ_HOME=str(base / home)),
                                  capture_output=True, text=True, timeout=30)

        for home in ("live", "scratch"):
            self.addCleanup(tz, home, "stop", "-f", "demo")
        self.assertEqual(tz("live", "claim", "x.txt", "first").returncode, 0)
        self.assertEqual(tz("scratch", "claim", "y.txt", "second").returncode, 0)  # same fleet name, session and agent, another home
        for home in ("live", "scratch", "live"):  # each call finds the other fleet's ticket in the shared seat file
            again = tz(home, "renew")
            self.assertEqual((again.returncode, again.stderr), (0, ""), home)
            self.assertEqual(tz(home, "put", "note/x", "still here").returncode, 0, home)

    def test_a_ticket_rewritten_by_the_other_home_mid_call_is_minted_again(self):
        # Two cases started together: home b rewrites the shared seat file after home a checked it. Home a's call
        # then carries b's ticket. It must mint its own and go on, not fail with "invalid ticket signature".
        tmp = tempfile.TemporaryDirectory(dir=tempfile.gettempdir())
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        env = {k: v for k, v in os.environ.items() if not k.startswith("TZ_") and k != "XDG_STATE_HOME"}
        env.update(PYTHONPATH=SRC, TMPDIR=str(base), TZ_FLEET="window", TZ_AGENT="owner", CLAUDE_CODE_SESSION_ID="one-session", PYTHONDONTWRITEBYTECODE="1")

        def run(home, *args):
            return subprocess.run([sys.executable, *args], cwd=base, env=dict(env, TZ_HOME=str(base / home)),
                                  capture_output=True, text=True, timeout=30)

        for home in ("a", "b"):
            self.addCleanup(run, home, "-m", "tz", "stop", "-f", "window")
            self.assertEqual(run(home, "-m", "tz", "put", "request/pricing", "rev1").returncode, 0, home)  # b's ticket is in the file now
        late = ("from tz.cli.client import call_cli\n"  # straight to the call, as if b wrote just after a's seat check
                "print(call_cli('window', [('publish', {'claim': {'kind': 'evidence', 'priority': 'low', 'body': 'rev2'}, 'key': 'request/pricing'})]))")
        done = run("a", "-c", late)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(run("a", "-m", "tz", "get", "request/pricing", "--raw").stdout.strip(), "rev2")

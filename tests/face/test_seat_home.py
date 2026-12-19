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

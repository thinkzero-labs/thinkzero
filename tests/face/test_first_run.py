"""What a person sees and finds after the first `tz init` in a git repo."""

from __future__ import annotations

import io
import os
import subprocess
import tempfile
import unittest

from tz.daemon.lifecycle import stand_stop
from tz.hooks.install import run_init


class FirstRun(unittest.TestCase):
    def test_init_leads_with_steer_and_leaves_a_brief_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, home, user = (os.path.join(tmp, d) for d in ("repo", "fleets", "user"))
            for d in (repo, home, user):
                os.makedirs(d)
            subprocess.run(["git", "init", "-q", repo], check=True)
            fleet = None
            out, loud = io.StringIO(), io.StringIO()
            try:
                fleet = run_init(directory=repo, home=home, stream=out, environ={"HOME": user}, home_dir=user, which_fn=lambda _n: None)["fleet"]
                run_init(directory=repo, home=home, stream=loud, environ={"HOME": user}, home_dir=user, which_fn=lambda _n: None, verbose=True)
            finally:
                fleet and stand_stop(fleet, home=home, wait=10.0)
            text = out.getvalue()
            self.assertIn('tz steer "', text)
            self.assertNotIn("tz claim", text)  # a lease is for two seats on one file, not the first thing to try
            self.assertIn("kept out of git via .git/info/exclude", text)
            self.assertIn("\nnext ", text)
            self.assertNotIn("\ntry ", text)
            self.assertNotIn("harnesses", text)
            self.assertIn("harnesses", loud.getvalue())  # nothing is lost, it moved behind -v
            with open(os.path.join(repo, ".tz", "brief.md"), encoding="utf-8") as f:
                self.assertIn("No direction and no handoff yet", f.read())


if __name__ == "__main__":
    unittest.main()

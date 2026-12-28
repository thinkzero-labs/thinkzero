"""`tz scratch`: a throwaway fleet home. Real subprocesses and real daemons; the outer "live" home must stay untouched."""
import io
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest

from tz.cli.client import command_seat
from tz.runner.scratch import DROP, run_scratch, split_rest

SRC = str(Path(__file__).resolve().parents[2] / "src")


def files_under(path):
    return sorted(str(p.relative_to(path)) for p in Path(path).rglob("*"))


class SplitTests(unittest.TestCase):
    def test_dir_fleet_and_command(self):
        self.assertEqual(split_rest([], "scratch"), (None, "scratch", []))
        self.assertEqual(split_rest(["d"], "scratch"), ("d", "scratch", []))
        self.assertEqual(split_rest(["--", "tz", "stop"], "scratch"), (None, "scratch", ["tz", "stop"]))
        self.assertEqual(split_rest(["d", "--fleet", "b", "--", "tz", "-h", "--"], "scratch"), ("d", "b", ["tz", "-h", "--"]))
        self.assertEqual(split_rest(["--fleet=b", "d"], "scratch"), ("d", "b", []))
        for bad in (["d", "e"], ["d", "--json"]):
            with self.assertRaises(ValueError):
                split_rest(bad, "scratch")


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = os.path.realpath(self.tmp.name)

    def run_quiet(self, rest):
        out, err = io.StringIO(), io.StringIO()
        return run_scratch(rest, out=out, err=err), out.getvalue(), err.getvalue()

    def test_eval_sets_every_path_inside_the_folder(self):
        path = os.path.join(self.base, "s")
        code, out, _err = self.run_quiet([path, "--fleet", "b"])
        self.assertEqual(code, 0)
        self.assertNotIn("$", out)  # literal paths: `export TMPDIR=x TZ_HOME=$TMPDIR/y` can never happen
        live = {"HOME": "/live/home", "TMPDIR": "/live/tmp", "TZ_HOME": "/live/state", "TZ_FLEET_HOME": "/live/fleets",
                "TZ_SEAT_FILE": "/live/seat", "TZ_AGENT": "amy", "TZ_FLEET": "tz", "PATH": os.environ.get("PATH", "")}
        shown = subprocess.run(["sh", "-c", out + 'env'], env=live, capture_output=True, text=True, check=True).stdout
        env = dict(line.split("=", 1) for line in shown.splitlines() if "=" in line)
        self.assertEqual(env["HOME"], os.path.join(path, "home"))
        self.assertEqual(env["TMPDIR"], os.path.join(path, "tmp"))
        self.assertEqual(env["TZ_HOME"], os.path.join(path, "state"))
        self.assertEqual(env["XDG_STATE_HOME"], os.path.join(path, "home", ".local", "state"))
        self.assertEqual(env["TZ_FLEET"], "b")
        self.assertIn("TZ_AGENT", DROP)  # a scratch run names no seat
        for key in DROP:
            self.assertNotIn(key, env)
        self.assertEqual(sorted(os.listdir(path)), ["home", "state", "tmp"])
        self.assertEqual(self.run_quiet([path])[0], 0)  # the same folder again is fine

    def test_default_folder_is_new(self):
        a, b = (self.run_quiet([])[1] for _ in range(2))
        self.assertNotEqual(a, b)
        for out in (a, b):
            home = next(line.split("=", 1)[1] for line in out.splitlines() if line.startswith("export TZ_HOME="))
            self.assertTrue(os.path.isdir(home))
            self.addCleanup(__import__("shutil").rmtree, os.path.dirname(home), True)

    def test_refuses_a_folder_that_holds_other_things(self):
        Path(self.base, "repo").mkdir()
        Path(self.base, "repo", "README").write_text("x")
        Path(self.base, "file").write_text("x")
        for rest in ([os.path.join(self.base, "repo")], [os.path.join(self.base, "file")], ["--fleet", "no/slash"]):
            code, out, err = self.run_quiet(rest)
            self.assertEqual((code, out), (2, ""), err)
        self.assertEqual(files_under(self.base), ["file", "repo", "repo/README"])


class SideBySideTests(unittest.TestCase):
    """Two scratch fleets run real daemons at once; the shell's own (live) fleet home gets nothing."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(os.path.realpath(self.tmp.name))
        self.live = self.root / "live"
        for part in ("home", "tmp", "state", "fleets"):
            (self.live / part).mkdir(parents=True)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("TZ_")}
        self.env.update({"PYTHONPATH": SRC, "PYTHONDONTWRITEBYTECODE": "1", "HOME": str(self.live / "home"), "TMPDIR": str(self.live / "tmp"),
                         "TZ_HOME": str(self.live / "state"), "TZ_FLEET_HOME": str(self.live / "fleets"), "TZ_FLEET": "tz",
                         "TZ_SEAT_FILE": str(self.live / "seat.json"), "TZ_AGENT": "amy",
                         # The launcher's own usage count is the user's and lands in the live home; this test is about fleets
                         "TZ_TELEMETRY": "0"})

    def scratch(self, name, *cmd):
        return subprocess.run([sys.executable, "-m", "tz", "scratch", str(self.root / name), "--", sys.executable, "-m", "tz", *cmd],
                              env=self.env, cwd=self.root, capture_output=True, text=True, timeout=60)

    def test_two_scratch_fleets_and_the_live_home_untouched(self):
        try:
            for name in ("a", "b"):
                put = self.scratch(name, "put", "note/who", f"fleet {name}")
                self.assertEqual(put.returncode, 0, put.stderr)
            for name in ("a", "b"):
                got = self.scratch(name, "get", "note/who")
                self.assertEqual(got.returncode, 0, got.stderr)
                self.assertIn(f"fleet {name}", got.stdout)
                self.assertNotIn("fleet " + ("b" if name == "a" else "a"), got.stdout)
                self.assertTrue((self.root / name / "state" / "scratch" / "log.jsonl").is_file())
        finally:
            for name in ("a", "b"):
                self.scratch(name, "stop", "--wait", "10")
        self.assertEqual(files_under(self.live), ["fleets", "home", "state", "tmp"])


    def test_a_run_with_no_folder_leaves_no_daemon_and_one_with_a_folder_keeps_it(self):
        from tz.daemon.lifecycle import daemon_status

        def run(*rest):
            """Run one put in the scratch home, and another in a home below its TMPDIR, as a test suite does."""
            py = shlex.quote(sys.executable)
            script = (f"{py} -m tz put note/a one && TZ_HOME=$TMPDIR/deep {py} -m tz put note/b two && "
                      "echo \"$TZ_HOME\"")
            got = subprocess.run([sys.executable, "-m", "tz", "scratch", *rest, "--", "sh", "-c", script],
                                 env=self.env, cwd=self.root, capture_output=True, text=True, timeout=60)
            self.assertEqual(got.returncode, 0, got.stderr)
            state = got.stdout.splitlines()[-1]
            homes = (state, os.path.join(os.path.dirname(state), "tmp", "deep"))
            self.assertIn("log.jsonl", os.listdir(os.path.join(homes[1], "scratch")))
            return homes, [daemon_status("scratch", home)["running"] for home in homes]

        homes, running = run()
        self.addCleanup(__import__("shutil").rmtree, os.path.dirname(homes[0]), True)
        self.assertEqual(running, [False, False])
        try:
            self.assertEqual(run(str(self.root / "kept"))[1], [True, True])  # two commands may share a named folder
        finally:
            from tz.runner.scratch import stop_stands

            stop_stands(str(self.root / "kept"))
        self.assertFalse(daemon_status("scratch", str(self.root / "kept" / "state"))["running"])


class HookSeatTests(unittest.TestCase):
    def test_a_line_that_runs_tz_scratch_names_no_seat(self):
        for line in ("TZ_AGENT=xena tz scratch /tmp/s -- tz brief",
                     'eval "$(tz scratch /tmp/s)"; TZ_AGENT=xena tz claim a.py x',
                     "TZ_AGENT=xena ~/.local/bin/tz scratch -- tz put k v",
                     "TZ_AGENT=xena python3 -m tz scratch"):
            self.assertIsNone(command_seat(line, "tz"), line)
        self.assertEqual(command_seat("TZ_AGENT=bob tz claim scratch.py x", "tz"), "bob")


if __name__ == "__main__":
    unittest.main()

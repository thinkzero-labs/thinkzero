"""The skew warning follows the socket contract, and a CLI call does not load the kernel it never uses."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from tz import __version__
from tz.cli.client import wire_skew
from tz.daemon.auth import WIRE

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "src")


def loaded(argv: list[str]) -> set[str]:
    code = "import sys, io, contextlib\nfrom tz.__main__ import main\nwith contextlib.redirect_stdout(io.StringIO()):\n    main(%r)\nprint('\\n'.join(m for m in sys.modules if m.startswith('tz')), file=sys.__stdout__)" % (argv,)
    env = {**os.environ, "PYTHONPATH": SRC}
    out = subprocess.run([sys.executable, "-W", "error", "-c", code], capture_output=True, text=True, env=env, check=True)
    return set(out.stdout.split())


class WireSkew(unittest.TestCase):
    def test_same_wire_is_quiet_even_when_the_version_differs(self) -> None:
        self.assertIsNone(wire_skew({"wire": WIRE, "version": "0.0.1"}))

    def test_other_wire_names_both_sides_and_the_fix(self) -> None:
        line = wire_skew({"wire": WIRE + 1, "version": "9.9.9"})
        self.assertIn(f"wire {WIRE + 1} (9.9.9)", line)
        self.assertIn(f"wire {WIRE} ({__version__})", line)
        self.assertTrue(line.endswith("Restart the daemon: tz stop"))

    def test_daemon_from_before_wire_is_judged_on_its_version(self) -> None:
        self.assertIsNone(wire_skew({"version": __version__}))
        self.assertIn("the daemon runs 2.0.0", wire_skew({"version": "2.0.0"}))
        self.assertIsNone(wire_skew({}))


class RestartHint(unittest.TestCase):
    def test_the_command_doctor_prints_runs_with_or_without_tz_on_path(self):
        import shlex
        import tempfile
        from unittest import mock

        from tz.cli.output import tz_command

        with tempfile.TemporaryDirectory() as bin_dir:
            with mock.patch.dict(os.environ, {"PATH": bin_dir}):
                off_path = tz_command()
                self.assertNotEqual(off_path, "tz")
                ran = subprocess.run([*shlex.split(off_path), "--version"], capture_output=True, text=True, env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
                self.assertEqual(ran.returncode, 0, ran.stderr)
                self.assertRegex(ran.stdout.strip(), rf"^tz {re.escape(__version__)}(\+g[0-9a-f]{{7}}(\.dirty)?)?$")  # a checkout adds its commit
                tz = os.path.join(bin_dir, "tz")
                with open(tz, "w") as f:
                    f.write("#!/bin/sh\n")
                os.chmod(tz, 0o755)
                self.assertEqual(tz_command(), "tz")


class LazyImports(unittest.TestCase):
    def test_a_small_call_loads_no_kernel_and_no_verbs(self) -> None:
        mods = loaded(["peek", "--fleet", "no-such-fleet-for-this-test"])  # the hook's path: build the parser, run one small verb
        for heavy in ("tz.core.fleet", "tz.cli.verbs", "tz.runner", "tz.mcp.worker_stdio", "tz.core.caller", "tz.daemon.remote"):
            self.assertNotIn(heavy, mods)

    def test_the_two_hook_verbs_parse_alone_and_refuse_in_the_same_words(self) -> None:
        import contextlib
        import io

        from tz.__main__ import _hook_parser, build_parser

        def refusal(parser, argv: list[str]) -> tuple[object, str]:
            err = io.StringIO()
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as stop:
                parser.parse_args(argv)
            return stop.exception.code, err.getvalue()

        whole, two = build_parser(), _hook_parser()  # a harness reads what a refused hook prints, so the small parser may not reword it
        for argv in (["hook", "--no-such-flag"], ["peek", "a", "b"], ["hook", "--fleet"], ["peek", "--fleet"], ["hook", "extra"]):
            self.assertEqual(refusal(two, argv), refusal(whole, argv), argv)
        for argv in (["hook"], ["hook", "-f", "f", "--claim", "--exit-2", "--repo", "r"], ["peek"], ["peek", "f", "--news", "--seat", "s"]):
            self.assertEqual(vars(two.parse_args(argv)), vars(whole.parse_args(argv)), argv)

    def test_old_names_still_resolve(self) -> None:
        import tz
        import tz.core

        self.assertIs(tz.Agent, tz.Seat)
        self.assertIs(tz.Fleet, tz.core.Fleet)
        with self.assertRaises(AttributeError):
            tz.no_such_name


class VersionNamesTheBuild(unittest.TestCase):
    SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "src")

    def _version(self, src: str) -> str:
        env = {**os.environ, "PYTHONPATH": src}
        ran = subprocess.run([sys.executable, "-m", "tz", "--version"], capture_output=True, text=True, env=env, cwd=tempfile.gettempdir(), timeout=20)
        self.assertEqual(ran.returncode, 0, ran.stderr)
        return ran.stdout.strip()

    def test_a_checkout_names_its_commit_and_a_plain_copy_names_the_release(self) -> None:
        self.assertRegex(self._version(self.SRC), r"^tz \d+\.\d+\.\d+\+g[0-9a-f]{7,}(\.dirty)?$")
        with tempfile.TemporaryDirectory() as out:
            shutil.copytree(os.path.join(self.SRC, "tz"), os.path.join(out, "tz"), ignore=shutil.ignore_patterns("__pycache__"))
            self.assertEqual(self._version(out), f"tz {__version__}")

    def test_an_install_from_a_folder_or_git_says_so(self) -> None:
        from tz.cli.buildid import local_tag

        self.assertEqual(local_tag('{"url":"file:///work/cli","dir_info":{}}'), "+local")
        self.assertEqual(local_tag('{"url":"https://x/y.git","vcs_info":{"vcs":"git","commit_id":"0123456789abcdef"}}'), "+g0123456")
        for plain in (None, "", "not json", "[]", '{"url":"https://files.example/tz.whl","archive_info":{}}'):
            self.assertEqual(local_tag(plain), "")


if __name__ == "__main__":
    unittest.main()

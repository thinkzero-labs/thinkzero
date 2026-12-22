"""Runs the OpenCode and OpenClaw plugins' own tests in a scratch home, with this checkout's tz on PATH."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


class JsPluginTest(unittest.TestCase):
    def test_opencode(self) -> None:
        self.run_tests("opencode-plugin")

    def test_openclaw(self) -> None:
        self.run_tests("openclaw-plugin")

    def run_tests(self, package: str) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        tmp = os.path.realpath(tempfile.mkdtemp(prefix="tzj", dir=tempfile.gettempdir()))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        tz = os.path.join(tmp, "bin", "tz")
        os.makedirs(os.path.dirname(tz))
        with open(tz, "w", encoding="utf-8") as fh:
            fh.write(f'#!/bin/sh\nexec "{sys.executable}" -P -m tz "$@"\n')
        os.chmod(tz, 0o755)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TZ_", "CLAUDE", "CODEX", "CURSOR", "TERM_SESSION"))}
        env |= {"PYTHONPATH": os.path.join(ROOT, "src"), "TZ_HOME": os.path.join(tmp, "home"), "TZ_TELEMETRY": "0", "TMPDIR": tmp,
                "PATH": os.path.dirname(tz) + os.pathsep + env["PATH"]}
        done = subprocess.run([node, "--test", os.path.join(ROOT, "packages", package, "test", "plugin.test.js")],
                              env=env, capture_output=True, text=True, timeout=180)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

"""tools/run_tests.py must fail whenever one plain `python -W error -m unittest` run would."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

RUNNER = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "run_tests.py")
CASE = "import unittest\n{top}\nclass T(unittest.TestCase):\n    def test_one(self):\n        {one}\n    def test_two(self):\n        pass\n"


class RunTests(unittest.TestCase):
    def go(self, one="pass", top="", args=()):
        root = self.enterContext(tempfile.TemporaryDirectory())
        for folder in ("tools", "tests", "src"):
            os.mkdir(os.path.join(root, folder))
        shutil.copy(RUNNER, os.path.join(root, "tools"))
        for name, text in (("__init__.py", ""), ("test_a.py", CASE.format(top=top, one=one))):
            with open(os.path.join(root, "tests", name), "w", encoding="utf-8") as fh:
                fh.write(text)
        env = {k: v for k, v in os.environ.items() if k != "PYTHONDONTWRITEBYTECODE"}  # saved compiled files hide a compiler warning
        ran = subprocess.run([sys.executable, os.path.join(root, "tools", "run_tests.py"), "-j", "2", *args], env=env, capture_output=True, text=True, encoding="utf-8", timeout=60)
        return ran.returncode, ran.stdout + ran.stderr

    def test_a_clean_suite_passes_and_a_name_runs_only_that(self):
        code, out = self.go()
        self.assertEqual(code, 0, out)
        self.assertIn("2 of 2 tests ran", out)
        code, out = self.go(args=["tests.test_a.T.test_two"])
        self.assertEqual(code, 0, out)
        self.assertIn("1 of 1 tests ran", out)

    def test_whatever_goes_wrong_fails_the_run(self):
        for what, how in {
            "a failed check": dict(one="self.fail('no')"),
            "a warning": dict(one="import warnings; warnings.warn('old', DeprecationWarning)"),
            "a warning from the compiler": dict(top=r'BAD = "\d"'),
            "a process that dies before it reports": dict(one="import os; os._exit(0)"),
            "a file that cannot load": dict(top="import no_such_module"),
            "a test that hangs": dict(one="import time; time.sleep(30)", args=["--limit", "2"]),
            "a name that finds nothing": dict(args=["tests.test_b"]),
        }.items():
            with self.subTest(what):
                code, out = self.go(**how)
                self.assertNotEqual(code, 0, out)

    @unittest.skipUnless(os.name == "posix", "the turn is a POSIX file lock")
    def test_a_big_run_waits_its_turn_and_a_small_one_does_not(self):
        import fcntl

        root = self.enterContext(tempfile.TemporaryDirectory())
        for folder in ("tools", "tests", "src"):
            os.mkdir(os.path.join(root, folder))
        shutil.copy(RUNNER, os.path.join(root, "tools"))
        three = "import unittest\n" + "".join(f"class T{n}(unittest.TestCase):\n    def test_one(self):\n        pass\n" for n in range(3))
        for name, text in (("__init__.py", ""), ("test_a.py", three)):
            with open(os.path.join(root, "tests", name), "w", encoding="utf-8") as fh:
                fh.write(text)
        lock = os.path.join(root, "lock")
        env = {**os.environ, "TZ_TESTS_LOCK": lock}
        env.pop("TZ_TESTS_TURN", None)
        cmd = [sys.executable, os.path.join(root, "tools", "run_tests.py"), "-j", "1"]
        with open(lock, "w", encoding="utf-8") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            small = subprocess.run([*cmd, "tests.test_a.T0"], env=env, capture_output=True, text=True, encoding="utf-8", timeout=60)
            self.assertEqual(small.returncode, 0, small.stdout + small.stderr)
            self.assertNotIn("waiting for it", small.stdout)
            at_once = subprocess.run(cmd, env={**env, "TZ_TESTS_TURN": "0"}, capture_output=True, text=True, encoding="utf-8", timeout=60)
            self.assertEqual(at_once.returncode, 0, at_once.stdout + at_once.stderr)
            self.assertNotIn("waiting for it", at_once.stdout)
            big = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8")
            self.addCleanup(big.kill)
            self.assertIn("waiting for it", big.stdout.readline())
            self.assertIsNone(big.poll())
        out, _ = big.communicate(timeout=60)
        self.assertEqual(big.returncode, 0, out)
        self.assertIn("3 of 3 tests ran", out)


if __name__ == "__main__":
    unittest.main()

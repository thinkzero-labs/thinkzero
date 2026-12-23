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


if __name__ == "__main__":
    unittest.main()

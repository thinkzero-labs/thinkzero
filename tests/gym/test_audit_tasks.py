"""Tests for the 6-Gate mined task validator (`tz audit-tasks`)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest

from tz.gym.audit_tasks import GATES, NOT_RUN, VALID_REGIMES, audit_task_bundle, main


def _make_sample_task(root: str, *, plant_bug: str | None = None) -> str:
    tdir = os.path.join(root, "demo__pair__001")
    ws = os.path.join(tdir, "environment", "workspace")
    os.makedirs(os.path.join(tdir, "agents"), exist_ok=True)
    os.makedirs(os.path.join(tdir, "gold"), exist_ok=True)
    os.makedirs(os.path.join(tdir, "tests"), exist_ok=True)
    os.makedirs(ws, exist_ok=True)

    lic = "GPL-3.0" if plant_bug == "bad_license" else "MIT"
    with open(os.path.join(tdir, "task.toml"), "w", encoding="utf-8") as f:
        f.write(
            f'version = "2.0"\nid = "demo__pair__001"\nlicense = "{lic}"\n'
            'regime = "hidden_coupling"\nnum_agents = 2\ncoupling_rho = 0.25\n'
        )

    # Initialize git workspace for clean `git apply`
    with open(os.path.join(ws, "calc.py"), "w", encoding="utf-8") as f:
        f.write("def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return 0\n\ndef sub(a, b):\n    return 0\n")
    subprocess.run(["git", "init", "-q"], cwd=ws, check=True)
    subprocess.run(["git", "config", "user.email", "t@t.io"], cwd=ws, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=ws, check=True)
    subprocess.run(["git", "add", "."], cwd=ws, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=ws, check=True)

    # Create agent_1.patch (fixes mul) and agent_2.patch (fixes sub)
    with open(os.path.join(ws, "calc.py"), "w", encoding="utf-8") as f:
        f.write("def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n\ndef sub(a, b):\n    return 0\n")
    p1 = subprocess.run(["git", "diff"], cwd=ws, capture_output=True, text=True, check=True).stdout
    with open(os.path.join(tdir, "gold", "agent_1.patch"), "w", encoding="utf-8") as f:
        f.write(p1)

    subprocess.run(["git", "checkout", "--", "calc.py"], cwd=ws, check=True)
    with open(os.path.join(ws, "calc.py"), "w", encoding="utf-8") as f:
        f.write("def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return 0\n\ndef sub(a, b):\n    return a - b\n")
    p2 = subprocess.run(["git", "diff"], cwd=ws, capture_output=True, text=True, check=True).stdout
    with open(os.path.join(tdir, "gold", "agent_2.patch"), "w", encoding="utf-8") as f:
        f.write(p2)

    with open(os.path.join(ws, "calc.py"), "w", encoding="utf-8") as f:
        bad_gold = "a + b" if plant_bug == "broken_gold" else "a - b"
        f.write(f"def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n\ndef sub(a, b):\n    return {bad_gold}\n")
    pc = subprocess.run(["git", "diff"], cwd=ws, capture_output=True, text=True, check=True).stdout
    with open(os.path.join(tdir, "gold", "combined.patch"), "w", encoding="utf-8") as f:
        f.write(pc)
    subprocess.run(["git", "checkout", "--", "calc.py"], cwd=ws, check=True)

    leak = " Make sure def test_hidden_joint passes!" if plant_bug == "prompt_leak" else ""
    with open(os.path.join(tdir, "agents", "agent_1.md"), "w", encoding="utf-8") as f:
        f.write("Implement `mul(a, b)` in `calc.py`." + leak)
    with open(os.path.join(tdir, "agents", "agent_2.md"), "w", encoding="utf-8") as f:
        f.write("Implement `sub(a, b)` in `calc.py`.")

    with open(os.path.join(tdir, "tests", "run_base_tests.sh"), "w", encoding="utf-8") as f:
        f.write('#!/bin/sh\npython3 -c "import calc; assert calc.add(2, 3) == 5"\n')

    # Gate 6 shape: `-I` keeps the workspace off the verdict writer's import path, and workspace code
    # runs only in a child whose printed value is compared here.
    vacuous = "True" if plant_bug == "vacuous_base" else "val('calc.mul(3, 4)') == '12' and val('calc.sub(9, 4)') == '5'"
    with open(os.path.join(tdir, "tests", "test_hidden.sh"), "w", encoding="utf-8") as f:
        f.write(
            "#!/bin/sh\n"
            "python3 -I - << 'PY'\n"
            "import json, os, subprocess, sys\n"
            "def val(expr):\n"
            "    code = 'import sys; sys.path.insert(0, sys.argv[1]); import calc; print(' + expr + ')'\n"
            "    env = {k: v for k, v in os.environ.items() if not k.startswith('TZ_')}\n"
            "    run = subprocess.run([sys.executable, '-I', '-c', code, os.environ['TZ_WORKSPACE']], capture_output=True, text=True, encoding='utf-8', env=env)\n"
            "    return run.stdout.strip()\n"
            "def test_hidden_joint():\n"
            f"    return {vacuous}\n"
            "ok = int(bool(test_hidden_joint()))\n"
            "with open(os.path.join(os.environ['TZ_VERIFIER_DIR'], 'reward.json'), 'w') as out:\n"
            "    json.dump({'pass': ok, 'reward': float(ok)}, out)\n"
            "PY\n"
        )
    return tdir


class TestMinedTaskAuditGates(unittest.TestCase):
    @unittest.skipUnless(shutil.which("git"), "git is not on PATH")
    def test_valid_task_passes_all_gates(self) -> None:
        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tza-") as tmp:
            tdir = _make_sample_task(tmp)
            # Plant macOS AppleDouble resource-fork files (`._*`) to ensure deterministic skip
            for sub, name in (("agents", "._agent_1.md"), ("gold", "._agent_1.patch")):
                with open(os.path.join(tdir, sub, name), "wb") as f:
                    f.write(b"\x00\x05\x16\x07\xff\xfeappledouble")
            res = audit_task_bundle(tdir)
            self.assertTrue(res["admitted"], res["faults"])
            self.assertTrue(all(res["gates"].values()))

            # Also verify plain directory workspace WITHOUT nested `.git/` auto-initializes git and passes all gates!
            import shutil
            shutil.rmtree(os.path.join(tdir, "environment", "workspace", ".git"))
            res_nogit = audit_task_bundle(tdir)
            self.assertTrue(res_nogit["admitted"], res_nogit["faults"])
            self.assertTrue(all(res_nogit["gates"].values()))

    def test_hard16_regimes_pass_schema_gate(self) -> None:
        for regime in ("dynamic_decomposition", "research_pruning", "adversarial_hardening"):
            self.assertIn(regime, VALID_REGIMES)
            with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tzr-") as tmp:
                tdir = os.path.join(tmp, "hard")
                os.makedirs(os.path.join(tdir, "agents"))
                os.makedirs(os.path.join(tdir, "tests"))
                with open(os.path.join(tdir, "task.toml"), "w", encoding="utf-8") as fh:
                    fh.write(
                        'version = "2.0"\nid = "hard"\nlicense = "MIT"\n'
                        f'regime = "{regime}"\nnum_agents = 2\n'
                    )
                for name in ("agent_1.md", "agent_2.md"):
                    with open(os.path.join(tdir, "agents", name), "w", encoding="utf-8") as fh:
                        fh.write("Edit your module.\n")
                with open(os.path.join(tdir, "tests", "test_hidden.sh"), "w", encoding="utf-8") as fh:
                    fh.write("#!/bin/sh\nexit 0\n")
                res = audit_task_bundle(tdir, run_exec=False)
                self.assertTrue(res["gates"]["G1_schema_license"], res["faults"])
                self.assertFalse(any("invalid regime" in f for f in res["faults"]))

    @unittest.skipUnless(shutil.which("git"), "git is not on PATH")
    def test_catches_bad_license_prompt_leak_vacuous_base_and_broken_gold(self) -> None:
        for bug, gate_key in (
            ("bad_license", "G1_schema_license"),
            ("prompt_leak", "G2_zero_leak_tells"),
            ("vacuous_base", "G3_base_clean_non_vacuous"),
            ("broken_gold", "G4_gold_solvable"),
        ):
            with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tza-") as tmp:
                tdir = _make_sample_task(tmp, plant_bug=bug)
                res = audit_task_bundle(tdir)
                self.assertFalse(res["admitted"], f"expected {bug} to be rejected")
                self.assertFalse(res["gates"][gate_key], f"expected {gate_key} False on {bug}")

    @unittest.skipUnless(shutil.which("git"), "git is not on PATH")
    def test_a_skipped_gate_says_not_run_and_a_failed_one_says_false(self) -> None:
        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tza-") as tmp:
            tdir = _make_sample_task(tmp)
            skipped = {g: NOT_RUN for g in GATES[2:]}
            res = audit_task_bundle(tdir, run_exec=False)
            self.assertEqual(res["gates"], {GATES[0]: True, GATES[1]: True, **skipped})
            self.assertFalse(res["admitted"])  # nothing failed, but four gates never ran

            for path in (tdir, tmp):  # one task, then a suite: the text names the skipped gates and never calls them green
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(main([path, "--schema-only"]), 0)  # both gates it was asked for passed
                self.assertIn("not_run" if path == tdir else "not run: G3, G4, G5, G6", out.getvalue())
                self.assertIn("GATES 3 TO 6 DID NOT RUN" if path == tdir else "1/1 PASSED. Gates 3 to 6 did not run", out.getvalue())
                self.assertNotRegex(out.getvalue(), "green|ADMITTED|REJECT")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                main([tdir, "--schema-only", "--json"])
            self.assertEqual((json.loads(out.getvalue())["gates"][GATES[5]], json.loads(out.getvalue())["admitted"]), ("not_run", False))

            shutil.rmtree(os.path.join(tdir, "environment"))
            res = audit_task_bundle(tdir)
            self.assertEqual({g: res["gates"][g] for g in GATES[2:]}, skipped)
        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tza-") as tmp:
            res = audit_task_bundle(_make_sample_task(tmp, plant_bug="bad_license"))
            self.assertEqual(res["gates"], {GATES[0]: False, GATES[1]: True, **skipped})
            for path in (tmp, os.path.join(tmp, "demo__pair__001"), os.path.join(tmp, "demo__pair__001", "agents")):  # a failed gate, and a folder with no task in it
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(main([path, "--schema-only"]), 1)
            with open(os.path.join(tmp, "demo__pair__001", "task.toml"), "w", encoding="utf-8") as fh:
                fh.write("not toml")
            res = audit_task_bundle(os.path.join(tmp, "demo__pair__001"))
            self.assertEqual(res["gates"], {GATES[0]: False, GATES[1]: NOT_RUN, **skipped})
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(main([tmp]), 1)  # one unreadable task is a row in the suite, not the end of it
            self.assertIn("demo__pair__001 (unknown) -> [\"invalid task.toml", out.getvalue())

    @unittest.skipUnless(shutil.which("git"), "git is not on PATH")
    def test_a_task_may_set_its_own_gold_minimum_and_the_audit_says_so(self) -> None:
        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tza-") as tmp:
            tdir = _make_sample_task(tmp)
            hidden, toml = os.path.join(tdir, "tests", "test_hidden.sh"), os.path.join(tdir, "task.toml")
            with open(hidden, encoding="utf-8") as fh:
                text = fh.read()
            self.assertEqual(text.count("float(ok)"), 1)
            with open(hidden, "w", encoding="utf-8") as fh:
                fh.write(text.replace("float(ok)", "0.7 * ok"))  # a valid gold solution that scores 0.7
            with open(toml, encoding="utf-8") as fh:
                base = fh.read()

            def audit(least: str | None, path: str = tdir) -> tuple[dict, str]:
                with open(toml, "w", encoding="utf-8") as fh:
                    fh.write(base + (f"[verifier]\nmin_gold_reward = {least}\n" if least else ""))
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    main([path])
                return audit_task_bundle(tdir), out.getvalue()

            res, said = audit(None)
            self.assertEqual((res["admitted"], res["gates"][GATES[3]], res["min_gold_reward"], res["min_gold_reward_set_by"]), (False, False, 0.8, "default"))
            self.assertIn("gold reward must be above 0.8 (the default)", said)
            res, said = audit("0.6", tmp)
            self.assertEqual((res["admitted"], res["min_gold_reward"], res["min_gold_reward_set_by"]), (True, 0.6, "task.toml"), res["faults"])
            self.assertIn("gold reward must be above 0.6 (set by the task)", said)
            self.assertFalse(audit("0.7")[0]["admitted"])  # above, not equal, as with 0.8
            for bad in ("0", "1", "-1", "nan", "true", '"0.6"', "2026-01-01"):
                res, _ = audit(bad)
                self.assertFalse(res["gates"][GATES[0]], bad)
                self.assertIn("min_gold_reward must be a number", res["faults"][0])
                json.dumps(res)


if __name__ == "__main__":
    unittest.main()

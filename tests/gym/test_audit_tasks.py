"""Tests for the 6-Gate mined task validator (`tz audit-tasks`)."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest

from tz.gym.audit_tasks import VALID_REGIMES, audit_task_bundle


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


if __name__ == "__main__":
    unittest.main()

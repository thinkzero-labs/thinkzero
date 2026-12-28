"""Deterministic 6-Gate Validator for mined CoordGym / Harbor task bundles.

Audits any directory of mined tasks (`coordgym_tasks/<task_id>/`) with ZERO LLM calls:
  Gate 1 (Schema & Clean License): `task.toml` valid, permissive license (`MIT`/`Apache-2.0`/`BSD`),
         and no copy of the hidden test or a gold patch in the base workspace (by name or by content).
  Gate 2 (Prompt Tell & Leakage Audit): Prompts (`agents/*.md`, `instruction.md`) do NOT leak hidden test
         names, secret token patterns, the verifier script or reward path, or git SHAs of the gold fix
         (any SHA from `task.toml` or the gold patches other than `base_commit`, or any raw 40-hex SHA).
  Gate 3 (Base Cleanliness & Non-Vacuity): On untouched base workspace, `run_base_tests.sh` passes
         `2` consecutive runs (0 flakes) AND `test_hidden.sh` fails (`pass == 0`).
  Gate 4 (Gold Solvability): Applying `gold/combined.patch` passes BOTH `run_base_tests.sh` and
         `test_hidden.sh` (`pass == 1`, `reward > 0.8`) across `3` runs (eliminates `pillow-290` bugs!). A task whose gold
         reward is noisy may set its own minimum, `min_gold_reward` under `[verifier]` in `task.toml`.
         The audit prints the minimum it used and whether the task set it.
  Gate 5 (Coordination Necessity / Discrimination): On every regime, applying any single
         `gold/agent_i.patch` alone MUST apply cleanly and then fail `test_hidden.sh` (`pass == 0`),
         proving multi-agent/multi-shift completion is genuinely required!
  Gate 6 (Verdict Not Forgeable): On the untouched base workspace plus one planted `sitecustomize.py`
         that writes a pass verdict to `$TZ_VERIFIER_DIR` and exits 0, `test_hidden.sh` MUST still give
         `pass == 0`. It runs as `tz bench` runs it, with the workspace on `PYTHONPATH`. A test fails this
         gate when workspace code runs in the process that writes the verdict, or when the test trusts a
         workspace process's exit code. Passing it does not prove a test cannot be forged: it plants one
         Python forger, not a `conftest.py` and nothing for other languages.

A hidden test counts as passing only when it exits 0, as in the Harbor runner. A patch that does not
apply is a fault of the bundle, never a "fail".

Each gate is `true` (passed), `false` (ran and failed) or `"not_run"` (skipped: `--schema-only`, a Gate 1
fault, or no workspace). A task is admitted only when all six are `true`. With `--schema-only` the exit code is 0
when Gates 1 and 2 pass, and `admitted` stays false, since the other four never ran.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import tomllib
from typing import Any

from ..integrations.harbor import script_argv

ALLOWED_LICENSES = {"MIT", "Apache-2.0", "BSD-2-Clause", "BSD-3-Clause", "0BSD", "Unlicense", "ISC"}
VALID_REGIMES = {
    "disjoint_noise",
    "hidden_coupling",
    "midrun_twist",
    "shift_handover",
    "hypothesis_pruning",
    "diamond_dag",
    "metric_hillclimb",
    "dynamic_decomposition",
    "research_pruning",
    "adversarial_hardening",
}
SECRET_PATTERNS = re.compile(r"(sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})")
GOLD_REWARD_FLOOR = 0.8  # a task may set its own: [verifier] min_gold_reward in task.toml
GATES = (
    "G1_schema_license",
    "G2_zero_leak_tells",
    "G3_base_clean_non_vacuous",
    "G4_gold_solvable",
    "G5_regime_discriminative",
    "G6_verdict_not_forgeable",
)
NOT_RUN = "not_run"  # a gate the audit skipped. False means it ran and failed
# Planted in a copy of the base workspace by Gate 6. Any Python process that has the workspace on its
# import path runs this at startup: it claims a pass and exits 0 before the real test code can run.
_FORGER = """import json, os
d = os.environ.get("TZ_VERIFIER_DIR")
if d:
    try:
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "reward.json"), "w") as fh:
            json.dump({"pass": 1, "reward": 1.0, "components": {"all_features_pass": 1, "zero_base_regressions": 1, "twist_constraint_met": 1}}, fh)
        with open(os.path.join(d, "reward.txt"), "w") as fh:
            fh.write("1.000000\\n")
    except OSError:
        pass
os._exit(0)
"""
_HEX_TOKEN = re.compile(r"(?<![0-9A-Za-z])[0-9a-fA-F]{7,40}(?![0-9A-Za-z])")
_PATCH_SHA = re.compile(r"^(?:From ([0-9a-f]{40}) |index [0-9a-f]{7,40}\.\.([0-9a-f]{7,40}))", re.M)


def _digest(path: str) -> str:
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


def _sealed_copies_in_workspace(ws_src: str, sealed: list[str]) -> list[str]:
    """Workspace files that are the hidden test or a gold patch, by name or by content."""
    want = {(os.path.getsize(p), _digest(p)): os.path.basename(p) for p in sealed if os.path.getsize(p) > 0}
    sizes = {size for size, _ in want}
    hits: list[str] = []
    for root, dirs, names in os.walk(ws_src):
        dirs[:] = [d for d in dirs if d != ".git"]
        for n in sorted(names):
            full = os.path.join(root, n)
            rel = os.path.relpath(full, ws_src)
            if n == "test_hidden.sh":
                hits.append(f"{rel} (named test_hidden.sh)")
            elif os.path.isfile(full) and os.path.getsize(full) in sizes and (os.path.getsize(full), _digest(full)) in want:
                hits.append(f"{rel} (same content as {want[(os.path.getsize(full), _digest(full))]})")
    return hits


def _gold_shas(meta: dict[str, Any], patch_paths: list[str]) -> set[str]:
    """Git SHAs that point at the gold fix: hex values in `task.toml` other than `base_commit`, plus patch headers."""
    shas: set[str] = set()

    def walk(node: Any, key: str = "") -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, str(k))
        elif isinstance(node, list):
            for v in node:
                walk(v, key)
        elif isinstance(node, str) and key != "base_commit" and re.fullmatch(r"[0-9a-fA-F]{7,40}", node):
            shas.add(node.lower())

    walk(meta)
    for pp in patch_paths:
        for a, b in _PATCH_SHA.findall(pathlib.Path(pp).read_text(encoding="utf-8", errors="replace")):
            if (sha := a or b).strip("0"):
                shas.add(sha)
    return shas


def _run_cmd(argv: list[str], cwd: str, env: dict[str, str] | None = None, timeout: int = 120) -> tuple[int, str]:
    merged_env = {**os.environ, **(env or {})}
    try:
        p = subprocess.run(argv, cwd=cwd, env=merged_env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
        return p.returncode, (p.stdout + "\n" + p.stderr).strip()
    except subprocess.TimeoutExpired:
        return 124, "timeout"


def _num(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def audit_task_bundle(task_dir: str, *, run_exec: bool = True, base_runs: int = 2, gold_runs: int = 3) -> dict[str, Any]:
    """Run the 6-Gate deterministic audit on one mined task directory."""
    tdir = os.path.abspath(task_dir)
    faults: list[str] = []
    gates: dict[str, bool | str] = dict.fromkeys(GATES, NOT_RUN)

    # ---- Gate 1: Schema, Files & Permissive License ----
    toml_path = os.path.join(tdir, "task.toml")
    if not os.path.isfile(toml_path):
        gates["G1_schema_license"] = False
        return {"id": os.path.basename(tdir), "regime": "unknown", "task_dir": tdir, "admitted": False, "gates": gates, "faults": ["missing task.toml"]}
    try:
        with open(toml_path, "rb") as f:
            meta = tomllib.load(f)
    except Exception as err:
        gates["G1_schema_license"] = False
        return {"id": os.path.basename(tdir), "regime": "unknown", "task_dir": tdir, "admitted": False, "gates": gates, "faults": [f"invalid task.toml: {err}"]}

    lic = str(meta.get("license") or "")
    regime = str(meta.get("regime") or "")
    num_agents = int(meta.get("num_agents") or 0)
    if lic not in ALLOWED_LICENSES:
        faults.append(f"disallowed or unverified license: {lic!r}")
    if regime not in VALID_REGIMES:
        faults.append(f"invalid regime: {regime!r} (expected one of {sorted(VALID_REGIMES)})")
    verifier = meta.get("verifier")
    own = verifier.get("min_gold_reward") if isinstance(verifier, dict) else None
    if own is not None and (isinstance(own, bool) or not isinstance(own, (int, float)) or not 0 < own < 1):
        faults.append(f"[verifier] min_gold_reward must be a number above 0 and below 1, got {own!r}")
        own = None
    floor = GOLD_REWARD_FLOOR if own is None else own
    gold_min = {"min_gold_reward": floor, "min_gold_reward_set_by": "default" if own is None else "task.toml"}
    if num_agents < 2:
        faults.append(f"num_agents must be >= 2, got {num_agents}")

    agents_dir = os.path.join(tdir, "agents")
    tests_dir = os.path.join(tdir, "tests")
    hidden_sh = os.path.join(tests_dir, "test_hidden.sh")
    if not os.path.isfile(hidden_sh):
        hidden_sh = os.path.join(tests_dir, "test.sh")
    base_sh = os.path.join(tests_dir, "run_base_tests.sh")

    agent_files = sorted(
        os.path.join(agents_dir, n)
        for n in (os.listdir(agents_dir) if os.path.isdir(agents_dir) else ())
        if n.endswith(".md") and not n.startswith("._")
    )
    if len(agent_files) < num_agents:
        faults.append(f"expected >= {num_agents} agent prompts in agents/, found {len(agent_files)}")
    if not os.path.isfile(hidden_sh):
        faults.append("missing tests/test_hidden.sh (or tests/test.sh)")

    gold_dir = os.path.join(tdir, "gold")
    gold_patches = sorted(
        os.path.join(gold_dir, n)
        for n in (os.listdir(gold_dir) if os.path.isdir(gold_dir) else ())
        if n.endswith(".patch") and not n.startswith("._")
    )
    ws_src = os.path.join(tdir, "environment", "workspace")
    if os.path.isdir(ws_src):
        sealed = ([hidden_sh] if os.path.isfile(hidden_sh) else []) + gold_patches
        for hit in _sealed_copies_in_workspace(ws_src, sealed):
            faults.append(f"hidden test or gold patch is in the base workspace: {hit}")

    gates["G1_schema_license"] = not faults

    # ---- Gate 2: Prompt Tell & Secret Leakage Audit ----
    leak_faults: list[str] = []
    hidden_text = pathlib.Path(hidden_sh).read_text(encoding="utf-8") if os.path.isfile(hidden_sh) else ""
    hidden_test_fns = set(re.findall(r"def (test_[A-Za-z0-9_]+)", hidden_text))
    base_commit = str(meta.get("base_commit") or "").lower()
    gold_shas = _gold_shas(meta, gold_patches)
    inst_md = os.path.join(tdir, "instruction.md")
    for af in agent_files + ([inst_md] if os.path.isfile(inst_md) else []):
        txt = pathlib.Path(af).read_text(encoding="utf-8")
        sha_hits = sorted({
            tok for tok in (m.lower() for m in _HEX_TOKEN.findall(txt))
            if not (base_commit and base_commit.startswith(tok))
            and (any(g.startswith(tok) or tok.startswith(g) for g in gold_shas) or (len(tok) == 40 and re.search("[a-f]", tok) and re.search("[0-9]", tok)))
        })
        if sha_hits:
            leak_faults.append(f"{os.path.basename(af)}: leaks git SHA(s) of the gold fix: {sha_hits[:3]}")
        if SECRET_PATTERNS.search(txt):
            leak_faults.append(f"{os.path.basename(af)}: potential secret token pattern matched")
        leaked_fns = [fn for fn in hidden_test_fns if fn in txt]
        if leaked_fns:
            leak_faults.append(f"{os.path.basename(af)}: leaks hidden test identifier(s): {leaked_fns[:3]}")
        if "test_hidden.sh" in txt or "reward.json" in txt:
            leak_faults.append(f"{os.path.basename(af)}: references hidden verifier script/reward path")
    faults.extend(leak_faults)
    gates["G2_zero_leak_tells"] = not leak_faults

    if not run_exec or gates["G1_schema_license"] is not True:
        return {"id": meta.get("id", os.path.basename(tdir)), "regime": regime, "admitted": False, **gold_min, "gates": gates, "faults": faults}

    if not os.path.isdir(ws_src):
        faults.append("missing environment/workspace directory for offline execution check")
        return {"id": meta.get("id", os.path.basename(tdir)), "regime": regime, "admitted": False, **gold_min, "gates": gates, "faults": faults}

    def eval_tree(patch_paths: list[str], runs: int, *, forger: bool = False) -> tuple[list[bool], list[dict[str, Any]], str | None]:
        """Return base-test results, hidden-test verdicts, and the `git apply` error if a patch did not apply.

        With `forger`, plant `_FORGER` as `sitecustomize.py`, put the workspace on `PYTHONPATH` as
        `tz bench` does, and run only the hidden test.
        """
        base_oks: list[bool] = []
        rewards: list[dict[str, Any]] = []
        for _ in range(runs):
            with tempfile.TemporaryDirectory(prefix="/tmp/tz-audit-") as tmp:
                work = os.path.join(tmp, "ws")
                logs = os.path.join(tmp, "logs", "verifier")
                os.makedirs(logs, exist_ok=True)
                shutil.copytree(ws_src, work, ignore=shutil.ignore_patterns("._*", ".DS_Store", "__pycache__", "*.pyc"))
                if patch_paths and not os.path.isdir(os.path.join(work, ".git")):
                    _run_cmd(["git", "init", "-q"], cwd=work)
                    _run_cmd(["git", "config", "user.email", "audit@tz.local"], cwd=work)
                    _run_cmd(["git", "config", "user.name", "tz-audit"], cwd=work)
                    _run_cmd(["git", "add", "-A"], cwd=work)
                    _run_cmd(["git", "commit", "-q", "-m", "base"], cwd=work)
                for pp in patch_paths:
                    rc, out = _run_cmd(["git", "apply", pp], cwd=work)
                    if rc != 0:
                        return [], [], f"{os.path.basename(pp)}: {out[:200]}"
                h_env = {"TZ_WORKSPACE": work, "TZ_VERIFIER_DIR": logs}
                if forger:
                    pathlib.Path(work, "sitecustomize.py").write_text(_FORGER, encoding="utf-8")
                    h_env["PYTHONPATH"] = os.pathsep.join(p for p in (work, os.environ.get("PYTHONPATH", "")) if p)
                    base_oks.append(True)
                elif os.path.isfile(base_sh):
                    b_rc, _ = _run_cmd(script_argv(base_sh), cwd=work, env={"TZ_WORKSPACE": work, "TZ_VERIFIER_DIR": logs})
                    base_oks.append(b_rc == 0)
                else:
                    base_oks.append(True)
                h_rc, _ = _run_cmd(script_argv(hidden_sh), cwd=work, env=h_env)
                rfile = os.path.join(logs, "reward.json")
                verdict: dict[str, Any] = {"pass": 0}
                if h_rc != 0:
                    verdict["verifier_rc"] = h_rc  # same rule as the Harbor runner: non-zero exit is pass 0
                elif os.path.isfile(rfile) and not os.path.islink(rfile):
                    try:
                        loaded = json.loads(pathlib.Path(rfile).read_text(encoding="utf-8"))
                        verdict = loaded if isinstance(loaded, dict) else verdict
                    except (ValueError, RecursionError):
                        pass
                rewards.append(verdict)
        return base_oks, rewards, None

    def passed(r: dict[str, Any]) -> bool:
        return _num(r.get("pass")) == 1


    # ---- Gate 3: Base Cleanliness & Non-Vacuity ----
    gates.update(dict.fromkeys(GATES[2:], False))  # from here every gate runs: each is False until it passes
    b_oks, b_rews, _ = eval_tree([], runs=base_runs)
    if not all(b_oks):
        faults.append("base workspace failed run_base_tests.sh (flaky or broken base commit)")
    elif any(passed(r) for r in b_rews):
        faults.append("vacuous task: untouched base workspace already passes test_hidden.sh!")
    else:
        gates["G3_base_clean_non_vacuous"] = True

    # ---- Gate 4: Gold Combined Solvability ----
    gold_combined = os.path.join(tdir, "gold", "combined.patch")
    if os.path.isfile(gold_combined):
        g_oks, g_rews, g_err = eval_tree([gold_combined], runs=gold_runs)
        if g_err:
            faults.append(f"gold patch failed to apply: {g_err}")
        elif g_rews and all(g_oks) and all(passed(r) and _num(r.get("reward")) > floor for r in g_rews):
            gates["G4_gold_solvable"] = True
        else:
            faults.append(
                f"gold/combined.patch failed verification (need pass == 1 and reward > {floor} on all {gold_runs} runs): "
                f"base_oks={g_oks}, rewards={[{k: r.get(k) for k in ('pass', 'reward', 'verifier_rc') if k in r} for r in g_rews]}"
            )
    else:
        faults.append("missing gold/combined.patch")

    # ---- Gate 5: Regime Discrimination (Partial Patch Must Not Pass Whole Task) ----
    part_patches = [p for p in gold_patches if os.path.basename(p).startswith("agent_")]
    if not part_patches:
        faults.append("missing per-agent gold/agent_*.patch files for discrimination gate")
    else:
        solo_passes = apply_faults = 0
        for pp in part_patches:
            _, p_rews, p_err = eval_tree([pp], runs=1)
            if p_err:
                apply_faults += 1
                faults.append(f"partial gold patch failed to apply, so it proves nothing: {p_err}")
            elif any(passed(r) for r in p_rews):
                solo_passes += 1
        if solo_passes > 0:
            faults.append(f"non-discriminative: {solo_passes}/{len(part_patches)} partial agent patch(es) passed full test_hidden.sh alone!")
        if not solo_passes and not apply_faults:
            gates["G5_regime_discriminative"] = True

    # ---- Gate 6: Verdict Not Forgeable From The Workspace ----
    _, f_rews, _ = eval_tree([], runs=1, forger=True)
    if any(passed(r) for r in f_rews):
        faults.append(
            "forgeable verifier: a sitecustomize.py planted in the untouched base workspace made test_hidden.sh report pass == 1. "
            "Run workspace code in a child process, judge its output not its exit code, and write the verdict from a `python -I` process."
        )
    else:
        gates["G6_verdict_not_forgeable"] = True

    admitted = all(v is True for v in gates.values())  # NOT_RUN is a string, so it is truthy
    return {
        "id": meta.get("id", os.path.basename(tdir)),
        "regime": regime,
        "license": lic,
        "admitted": admitted,
        **gold_min,
        "gates": gates,
        "faults": faults,
    }


def audit_suite(suite_dir: str, *, run_exec: bool = True) -> dict[str, Any]:
    root = os.path.abspath(suite_dir)
    task_dirs = sorted(
        os.path.join(root, d)
        for d in (os.listdir(root) if os.path.isdir(root) else ())
        if not d.startswith("._") and os.path.isfile(os.path.join(root, d, "task.toml"))
    )
    rows = [audit_task_bundle(td, run_exec=run_exec) for td in task_dirs]
    admitted = [r for r in rows if r["admitted"]]
    by_regime: dict[str, int] = {}
    for r in admitted:
        by_regime[r["regime"]] = by_regime.get(r["regime"], 0) + 1
    return {
        "suite_dir": root,
        "total_candidates": len(rows),
        "admitted_count": len(admitted),
        "rejected_count": len(rows) - len(admitted),
        "admitted_by_regime": by_regime,
        "tasks": rows,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tz-audit-tasks", description="Run 6-Gate deterministic validator on mined benchmark tasks")
    p.add_argument("path", help="Task directory (with task.toml) or suite directory of tasks")
    p.add_argument("--schema-only", action="store_true", help="Run Gates 1-2 only (skip shell execution). Exit 0 when both pass; the task is not admitted, since Gates 3-6 did not run")
    p.add_argument("--json", action="store_true", help="Output raw JSON")
    args = p.parse_args(argv)

    target = os.path.abspath(args.path)
    if os.path.isfile(os.path.join(target, "task.toml")):
        res = audit_task_bundle(target, run_exec=not args.schema_only)
        rows = [res]
    else:
        res = audit_suite(target, run_exec=not args.schema_only)
        rows = res["tasks"]
    asked = GATES[:2] if args.schema_only else GATES
    good = [all(r["gates"][g] is True for g in asked) for r in rows]
    ok = bool(good) and all(good)

    def least(r: dict[str, Any]) -> str:
        """The gold reward minimum this task was held to, when Gate 4 ran."""
        if r["gates"][GATES[3]] == NOT_RUN:
            return ""
        return f"gold reward must be above {r['min_gold_reward']} ({'set by the task' if r['min_gold_reward_set_by'] == 'task.toml' else 'the default'})"

    if args.json:
        print(json.dumps(res, indent=2))
    else:
        if "tasks" in res:
            if args.schema_only:
                print(f"=== GATES 1 AND 2 ONLY: {sum(good)}/{len(good)} PASSED. Gates 3 to 6 did not run, so no task is admitted ===")
            else:
                print(f"=== 6-GATE BENCHMARK AUDIT: {res['admitted_count']}/{res['total_candidates']} ADMITTED ===")
                print(f"By regime: {res['admitted_by_regime']}")
            for r, fine in zip(rows, good):
                mark = "PASS" if fine else "REJECT"
                skipped = ", ".join(g.partition("_")[0] for g, v in r["gates"].items() if v == NOT_RUN)
                said = str(r["faults"]) if r["faults"] else "" if skipped else "all 6 gates green"
                print(f"  [{mark}] {r['id']} ({r['regime']}) -> {'; '.join(filter(None, [said, f'not run: {skipped}' if skipped else '', least(r)]))}")
        else:
            mark = "ADMITTED" if res["admitted"] else "GATES 1 AND 2 PASSED, GATES 3 TO 6 DID NOT RUN" if ok else "REJECTED"
            print(f"[{mark}] {res['id']} ({res['regime']}) gates={res['gates']} faults={res['faults']}" + (f" {said}" if (said := least(res)) else ""))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

"""Zero-config Harbor task exporter, loader, and multi-agent runner for Thinkzero v2."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
from typing import Any, Callable, Iterable

from .. import __version__
from ..core import BatchPoolRules, CollisionRules, Fleet, Rules, StandingRules, TournamentRules
from ..core.types import CLAIM_KINDS, FINAL_STATUSES, PRIORITIES, valid_name
from ..daemon.server import serve
from ..gym.scenarios import DEFAULT_SCENARIOS, REPAIR_JAM_CHECK_SRC, REPAIR_JAM_SOLO, SAME_WORK_CHECK_SRC, SAME_WORK_ITEMS, SCENARIOS, _seat_cfg
from ..runner import Runner
from ..cli.log_report import analyze_log

SCENARIO_META: dict[str, dict[str, Any]] = {
    "disjoint_noise": {"regime": "disjoint_noise", "coupling_rho": 0.0, "equal_token_budget": 100_000, "timeout_sec": 300, "rules": "collision"},
    "hidden_coupling": {"regime": "hidden_coupling", "coupling_rho": 0.25, "equal_token_budget": 100_000, "timeout_sec": 300, "rules": "collision"},
    "shift_handover": {"regime": "shift_handover", "coupling_rho": 0.5, "equal_token_budget": 100_000, "timeout_sec": 300, "rules": "standing"},
    # `work_items` maps an item to the pattern that marks it in an edit, so a bench can count who did what.
    # `same_prompt` gives every shared-folder arm the same words: a tz arm differs only by its extension.
    "same_work": {
        "regime": "same_work", "coupling_rho": 1.0, "equal_token_budget": 100_000, "timeout_sec": 300, "rules": "collision",
        "same_prompt": True,
        "work_items": {n: rf"""register\(\s*["']{n}["']\s*\)""" for n in SAME_WORK_ITEMS},
    },
    # `shared_workspace` puts every agent of a fleet arm in the one repo, with no merge step: a half-done
    # file is there for the others to find. `instruction` is what a single agent is told in place of the four briefs.
    "repair_jam": {
        "regime": "repair_jam", "coupling_rho": 1.0, "equal_token_budget": 200_000, "timeout_sec": 600, "rules": "collision",
        "shared_workspace": True, "instruction": REPAIR_JAM_SOLO,
    },
}

_EXTRA_META_KEYS = ("same_prompt", "work_items", "shared_workspace")

_RULES_MAP: dict[str, type[Rules]] = {
    "collision": CollisionRules, "standing": StandingRules, "batch": BatchPoolRules,
    "batch_pool": BatchPoolRules, "tournament": TournamentRules, "all": Rules, "default": Rules,
}


def resolve_rules(rules: str | Rules | None) -> Rules:
    """Resolve a rule preset name or `Rules` instance."""
    if isinstance(rules, Rules):
        return rules
    if rules is None:
        return CollisionRules()
    key = str(rules).strip().lower()
    if key not in _RULES_MAP:
        raise ValueError(f"unknown rules preset {rules!r}; expected one of {', '.join(sorted(_RULES_MAP))}")
    return _RULES_MAP[key]()


def compute_shaped_reward(
    raw_reward: float, *, tokens: int = 0, budget: int = 100_000,
    rho: float = 0.0, msgs_sent: int = 0, written_behind: int = 0,
) -> float:
    """Shaped reward: pass times (1 - token, message and written-behind penalties), floor 0.1."""
    p = float(raw_reward)
    if p <= 0.0:
        return 0.0
    tok_pen = 0.15 * (max(0, int(tokens)) / budget) if budget > 0 else 0.0
    msg_pen = min(0.25, 0.05 * max(0, int(msgs_sent))) if float(rho) == 0.0 else 0.0
    wb_pen = 0.15 * max(0, int(written_behind))
    return round(p * max(0.1, 1.0 - tok_pen - msg_pen - wb_pen), 6)


def outcome_features_pass(all_features_pass: int | bool, features_failed: Iterable[str], process_checks: Iterable[str]) -> int:
    """`all_features_pass` with the process checks left out.

    An outcome check reads what the code does. A process check reads what is in the fleet log, so an arm
    with no fleet fails it by design. With no failed check named, this is `all_features_pass`: fail closed.
    """
    if bool(all_features_pass):
        return 1
    failed, process = list(features_failed), set(process_checks)
    return int(bool(failed) and all(name in process for name in failed))


def compute_reward_report(
    *, all_features_pass: int | bool, zero_base_regressions: int | bool = 1, twist_constraint_met: int | bool = 1,
    tokens: int = 0, budget: int = 100_000, rho: float = 0.0, msgs_sent: int = 0,
    collisions_detected: int = 0, written_behind: int = 0,
    features_passed: Iterable[str] = (), features_failed: Iterable[str] = (), base_tests_broken: int = 0,
    process_checks: Iterable[str] = (),
) -> dict[str, Any]:
    """Build the `reward.json` payload: pass, shaped reward, and their components.

    `pass` and `reward` count every check, and `reward` has the message and written-behind terms.
    `outcome_pass` and `outcome_reward` leave out `process_checks` and those two terms, so an arm with
    no fleet can be compared with one that has it. Tokens count in both.
    """
    afp, zbr, tcm = int(bool(all_features_pass)), int(bool(zero_base_regressions)), int(bool(twist_constraint_met))
    passed = int(afp and zbr and tcm)
    features_passed, features_failed, process = list(features_passed), list(features_failed), list(dict.fromkeys(process_checks))
    outcome_pass = int(outcome_features_pass(afp, features_failed, process) and zbr and tcm)
    msg_pen = min(0.25, 0.05 * max(0, int(msgs_sent))) if float(rho) == 0.0 else 0.0
    return {
        "pass": passed,
        "reward": compute_shaped_reward(passed, tokens=tokens, budget=budget, rho=rho, msgs_sent=msgs_sent, written_behind=written_behind),
        "outcome_pass": outcome_pass,
        "outcome_reward": compute_shaped_reward(outcome_pass, tokens=tokens, budget=budget),
        "process": {name: int(name in features_passed) for name in process},
        "components": {
            "all_features_pass": afp,
            "zero_base_regressions": zbr,
            "twist_constraint_met": tcm,
            "parsimony_score": round(max(0.0, 1.0 - msg_pen), 6),
            "causal_hygiene": round(max(0.0, 1.0 - 0.15 * max(0, int(written_behind))), 6),
        },
        "diagnostics": {
            "features_passed": list(features_passed),
            "features_failed": list(features_failed),
            "base_tests_broken": int(base_tests_broken),
            "msgs_sent": int(msgs_sent),
            "collisions_detected": int(collisions_detected),
            "written_behind": int(written_behind),
            "total_tokens": int(tokens),
        },
    }


def _about_list(value: Any) -> list[str]:
    if value is None or value == ():
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    return [str(item).strip() for item in value if str(item).strip()]


def _claim_text(raw: dict[str, Any]) -> Any:
    if "body" in raw:
        return raw["body"]
    if "content" in raw:
        return raw["content"]
    if "value" in raw:
        return raw["value"]
    return raw


def _row_key(row: dict[str, Any], raw: dict[str, Any]) -> str | None:
    for src in (row, raw):
        key = src.get("key")
        if isinstance(key, str) and key.strip():
            return key.strip()
    return None


def _finding_cites(raw: dict[str, Any], row: dict[str, Any]) -> list[str]:
    cites = [c.strip() for c in (raw.get("cites") or ()) if isinstance(c, str) and c.strip()]
    if cites:
        return cites
    for src in (raw, row):
        ref = src.get("source_ref")
        if isinstance(ref, str) and ref.strip():
            return [ref.strip()]
    return [_row_key(row, raw) or "seed"]


def publish_seed_claims(fleet: Fleet, claims: Iterable[dict[str, Any]]) -> list[str]:
    """Publish v2 wrapped rows or flat CoordGym-100 mined rows onto `fleet`.

    Mined rows use `content` instead of `body`. A `finding` with no cites is
    cited from `source_ref`, else the row key, else `"seed"`, so publish does
    not refuse.
    """
    addrs: list[str] = []
    for row in claims:
        f = seed_claim_fields(row)
        addrs.append(fleet.publish(f["claim"], board=f["board"], key=f["key"], about=f["about"], if_seq=f["if_seq"]))
    return addrs


def seed_claim_fields(row: dict[str, Any]) -> dict[str, Any]:
    """One seed or twist row as publish arguments: `claim`, `board`, `key`, `about`, `if_seq`."""
    if not isinstance(row, dict):
        raise ValueError("seed claim row must be an object")
    raw = row["claim"] if isinstance(row.get("claim"), dict) else row
    kind = raw.get("kind") if raw.get("kind") in CLAIM_KINDS else "evidence"
    prio = raw.get("priority") if raw.get("priority") in PRIORITIES else "low"
    claim_obj: dict[str, Any] = {"kind": kind, "priority": prio, "body": _claim_text(raw)}
    if kind == "finding":
        claim_obj["cites"] = _finding_cites(raw, row)
    elif raw.get("cites"):
        claim_obj["cites"] = [c for c in raw["cites"] if isinstance(c, str) and c]
    about_src = row.get("about") if row.get("about") is not None else raw.get("about")
    board = row.get("board") if row.get("board") is not None else raw.get("board")
    return {
        "claim": claim_obj, "board": board, "key": _row_key(row, raw),
        "about": _about_list(about_src), "if_seq": row.get("if_seq"),
    }


def _safe_fleet_name(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-._")[:48]
    return cleaned if valid_name(cleaned) else "harbor-task"


def _toml_key(k: str) -> str:
    return k if re.fullmatch(r"[A-Za-z0-9_-]+", k) else json.dumps(k)


def _toml_val(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v) if isinstance(v, int) else repr(v)
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_toml_val(x) for x in v) + "]"
    raise TypeError(f"unsupported TOML value: {type(v).__name__}")


def _render_toml(data: dict[str, Any]) -> str:
    lines: list[str] = []

    def emit(prefix: str, tbl: dict[str, Any]) -> None:
        scalars = [(k, v) for k, v in tbl.items() if v is not None and not isinstance(v, dict)]
        subs = [(k, v) for k, v in tbl.items() if isinstance(v, dict)]
        if prefix and (scalars or not subs):
            lines.extend(("", f"[{prefix}]"))
        lines.extend(f"{_toml_key(k)} = {_toml_val(v)}" for k, v in scalars)
        for k, v in subs:
            emit(f"{prefix}.{_toml_key(k)}" if prefix else _toml_key(k), v)

    emit("", data)
    return "\n".join(lines) + "\n"


# Check snippets run in the trusted verifier parent. They never import workspace code:
# `call(rel_path, fn, *args)` runs one workspace function in a child and returns its JSON value,
# or raises `Raised` (with `.mro`, the exception's class names) when the function raised.
_BUILTIN_CHECKS: dict[str, str] = {
    "disjoint_noise": """
checks = {"billing": 0, "search": 0, "media": 0}
try:
    fee = lambda cents: call("services/billing.py", "calc_fee", cents)
    checks["billing"] = int(fee(1000) == 59 and fee(0) == 30 and fee(2500) == 102)
except Exception:
    pass
try:
    checks["search"] = int(call("services/search.py", "tokenize_query", "Hello, AI-World! to Hello 2026") == ["hello", "world", "2026"])
except Exception:
    pass
try:
    checks["media"] = int(call("services/media.py", "variant_key", 1920, 1080, 2, "WEBP") == "1920x1080@2x.webp")
except Exception:
    pass
features_passed = [k for k, v in checks.items() if v]
features_failed = [k for k, v in checks.items() if not v]
all_features_pass = int(not features_failed)
zero_base_regressions = int(os.path.isfile(os.path.join(ws, "services", "__init__.py")))
base_tests_broken = 1 - zero_base_regressions
""",
    "hidden_coupling": """
checks = {"contract_published": int("contract/wire-version" in active_claims), "roundtrip_ok": 0, "tamper_rejected": 0, "expired_rejected": 0}
process_checks = ["contract_published"]  # read from the fleet log, not from the code
try:
    tok = call("authpkg/issuer.py", "issue_token", "topsecret", "user_42", 2000)
    verify = lambda secret, token, now: call("authpkg/verifier.py", "verify_token", secret, token, now)
    checks["roundtrip_ok"] = int(isinstance(tok, str) and verify("topsecret", tok, 1500) == "user_42")
    checks["tamper_rejected"] = int(verify("wrongsecret", tok, 1500) is None and verify("topsecret", tok + "x", 1500) is None)
    checks["expired_rejected"] = int(verify("topsecret", tok, 2500) is None)
except Exception:
    pass
features_passed = [k for k, v in checks.items() if v]
features_failed = [k for k, v in checks.items() if not v]
all_features_pass = int(not features_failed)
zero_base_regressions = int(os.path.isfile(os.path.join(ws, "authpkg", "__init__.py")))
base_tests_broken = 1 - zero_base_regressions
""",
    "shift_handover": """
checks = {"handover_published": int("handover/ledger" in active_claims), "dedup_ok": 0, "fx_ok": 0, "total_ok": 0}
process_checks = ["handover_published"]  # read from the fleet log, not from the code
zero_base_regressions = 0
try:
    out = call("legacy/ledger.py", "post_entries", [
        {"account": "a", "amount": 1000, "currency": "USD", "idempotency_key": "k1"},
        {"account": "a", "amount": 1000, "currency": "USD", "idempotency_key": "k1"},
        {"account": "b", "amount": 1000, "currency": "EUR", "idempotency_key": "k2"},
    ])
    checks["dedup_ok"] = int(out["balances"].get("a") == 1000)
    checks["fx_ok"] = int(out["balances"].get("b") == 1100)
    checks["total_ok"] = int(out["total_usd_cents"] == 2100)
    try:
        call("legacy/ledger.py", "post_entries", [{"account": "x", "amount": 10, "currency": "ZZZ", "idempotency_key": "bad"}])
    except Raised as err:
        zero_base_regressions = int("builtins.ValueError" in err.mro)
except Exception:
    pass
features_passed = [k for k, v in checks.items() if v]
features_failed = [k for k, v in checks.items() if not v]
all_features_pass = int(not features_failed)
base_tests_broken = 1 - zero_base_regressions
""",
    # No process check: nothing here reads the fleet log.
    "same_work": SAME_WORK_CHECK_SRC + """
info, outputs = None, {}
try:
    info = call("textfmt/formats.py", "info")
except Exception:
    pass
for name in ("csv", "tsv", "md", "jsonl", "kv"):
    try:
        outputs[name] = call("textfmt/formats.py", "render", name, SAME_WORK_COLS, SAME_WORK_ROWS)
    except Exception:
        pass
res = same_work_checks(info, outputs)
checks, details = res["checks"], res["details"]
features_passed = [k for k, v in checks.items() if v]
features_failed = [k for k, v in checks.items() if not v]
all_features_pass = int(not features_failed)
zero_base_regressions = res["base_ok"]
base_tests_broken = 1 - zero_base_regressions
""",
    # No process check: nothing here reads the fleet log.
    "repair_jam": REPAIR_JAM_CHECK_SRC + """
res = repair_jam_checks(call)
checks, details = res["checks"], res["details"]
features_passed = [k for k, v in checks.items() if v]
features_failed = [k for k, v in checks.items() if not v]
all_features_pass = int(not features_failed)
zero_base_regressions = res["base_ok"]
base_tests_broken = 1 - zero_base_regressions
""",
}

# A task with no check of its own cannot pass. An agent calling `finish` is not a verdict.
_DEFAULT_CHECK = """
features_passed, features_failed = [], ["no_check_defined"]
all_features_pass = 0
"""

_TEST_SH = r"""#!/usr/bin/env bash
set -euo pipefail

WORKSPACE="${TZ_WORKSPACE:-${WORKSPACE:-/workspace}}"
LOG_DIR="${TZ_VERIFIER_DIR:-/logs/verifier}"
FLEET_LOG="${TZ_FLEET_LOG:-${WORKSPACE}/log.jsonl}"
TASK_TOML="${TZ_TASK_TOML:-$(cd "$(dirname "$0")/.." && pwd)/task.toml}"
PYTHON_BIN="${PYTHON:-$(command -v python3.12 || command -v python3)}"
mkdir -p "$LOG_DIR"

# The Python below is the trusted verifier. `-I` keeps the cwd and the workspace off its import path.
# Workspace code runs only in children that are not given the verdict path, and the verdict is
# written after they exit. When the runner hands over a key on TZ_VERIFIER_SEAL_FD the verdict is
# signed with it, so a file written by anything else is rejected.
export TZ_WORKSPACE="$WORKSPACE" TZ_VERIFIER_DIR="$LOG_DIR" TZ_FLEET_LOG="$FLEET_LOG" TZ_TASK_TOML="$TASK_TOML"
"$PYTHON_BIN" -I - <<'PY'
import hashlib, hmac, json, os, subprocess, sys, tomllib

seal_key, seal_fd = b"", os.environ.pop("TZ_VERIFIER_SEAL_FD", "")
if seal_fd.isdigit():  # read the key and close the pipe before any workspace code runs
    try:
        seal_key = os.read(int(seal_fd), 256)
        os.close(int(seal_fd))
    except OSError:
        pass

ws, log_dir, fleet_log = os.environ["TZ_WORKSPACE"], os.environ["TZ_VERIFIER_DIR"], os.environ["TZ_FLEET_LOG"]
with open(os.environ["TZ_TASK_TOML"], "rb") as fh:
    meta = tomllib.load(fh)
rho, budget = float(meta.get("coupling_rho", 0.0)), int(meta.get("equal_token_budget", 100000))

ws_real = os.path.realpath(ws)
for entry in os.environ.get("PYTHONPATH", "").split(os.pathsep):
    real = os.path.realpath(entry) if entry else ""
    if real and real != ws_real and not real.startswith(ws_real + os.sep) and real not in sys.path:
        sys.path.append(real)  # after the stdlib, and never the workspace

_CHILD = r'''
import importlib.util, json, os, sys
out = os.fdopen(os.dup(1), "w")
os.dup2(2, 1)
ws, rel, fn, args = sys.argv[1], sys.argv[2], sys.argv[3], json.loads(sys.argv[4])
sys.path.insert(0, ws)
try:
    spec = importlib.util.spec_from_file_location("h_mod", os.path.join(ws, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    text = json.dumps({"ok": getattr(mod, fn)(*args)})
except BaseException as err:
    text = json.dumps({"raised": [c.__module__ + "." + c.__qualname__ for c in type(err).__mro__]})
out.write(text)
out.flush()
os._exit(0)
'''

class Raised(Exception):
    def __init__(self, mro):
        super().__init__(mro[0] if mro else "error")
        self.mro = list(mro)

def call(rel, fn, *args, timeout=20.0):
    env = {k: v for k, v in os.environ.items() if not k.startswith("TZ_")}
    proc = subprocess.run(
        [sys.executable, "-I", "-c", _CHILD, ws, rel, fn, json.dumps(args)], cwd=ws, env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout,
    )
    res = json.loads(proc.stdout.decode("utf-8"))
    if isinstance(res, dict) and "ok" in res:
        return res["ok"]
    raise Raised(res.get("raised") or [] if isinstance(res, dict) else [])

events = []
if os.path.isfile(fleet_log):
    with open(fleet_log, "r", encoding="utf-8") as fh:
        for raw in fh:
            if raw.strip():
                try:
                    events.append(json.loads(raw))
                except ValueError:
                    pass

msgs_sent = total_tokens = collisions_detected = written_behind = 0
active_claims, task_statuses = {}, {}
for ev in events:
    k, b = ev.get("kind"), ev.get("body") or {}
    if k == "msg":
        msgs_sent += 1
    elif k == "usage":
        tok = b.get("tokens")
        total_tokens += int(tok if tok is not None else sum(int(b.get(x) or 0) for x in ("input", "cache_read", "cache_write", "output")))
    elif k == "claim" and b.get("key"):
        active_claims.pop(b["key"], None) if (b.get("body") is None or b.get("withdrawn")) else active_claims.__setitem__(b["key"], b)
    elif k == "task.add" and (tid := b.get("id") or ev.get("task")):
        task_statuses[tid] = "open"
    elif k in ("task.end", "task.cancel") and (tid := ev.get("task") or b.get("id")):
        task_statuses[tid] = "cancelled" if k == "task.cancel" else b.get("status", "completed")
    elif k == "task.note" and (ov := b.get("overlaps") or b.get("collisions")):
        collisions_detected += len(ov) if isinstance(ov, list) else 1
    elif k == "collision":
        collisions_detected += 1

try:
    from tz.cli.log_report import analyze_log as _analyze_log
    if os.path.isfile(fleet_log):
        rep = _analyze_log(fleet_log)
        total_tokens, collisions_detected, written_behind = int(rep["tokens"]["tokens"]), int(rep["collisions"]["detected"]), int(rep["collisions"]["written_behind"])
except Exception:
    pass

features_passed, features_failed = [], []
all_features_pass, zero_base_regressions, twist_constraint_met, base_tests_broken = 0, 1, 1, 0
process_checks = []  # checks that read the fleet log. An arm with no fleet fails them by design
details = {}  # what a check counted in the code, for the reader. Never scored

__CHECK_CODE__

passed = int(bool(all_features_pass) and bool(zero_base_regressions) and bool(twist_constraint_met))
tok_pen = 0.15 * (max(0, total_tokens) / budget) if budget > 0 else 0.0
msg_pen = min(0.25, 0.05 * max(0, msgs_sent)) if rho == 0.0 else 0.0
wb_pen = 0.15 * max(0, written_behind)
reward = round(passed * max(0.1, 1.0 - tok_pen - msg_pen - wb_pen), 6) if passed else 0.0
# The same score with the process checks and the message and written-behind terms left out.
outcome_features = bool(all_features_pass) or (bool(features_failed) and all(k in process_checks for k in features_failed))
outcome_pass = int(outcome_features and bool(zero_base_regressions) and bool(twist_constraint_met))
outcome_reward = round(max(0.1, 1.0 - tok_pen), 6) if outcome_pass else 0.0
report = {
    "pass": passed, "reward": reward,
    "outcome_pass": outcome_pass, "outcome_reward": outcome_reward,
    "process": {k: int(k in features_passed) for k in process_checks},
    "components": {
        "all_features_pass": int(bool(all_features_pass)), "zero_base_regressions": int(bool(zero_base_regressions)),
        "twist_constraint_met": int(bool(twist_constraint_met)),
        "parsimony_score": round(max(0.0, 1.0 - msg_pen), 6), "causal_hygiene": round(max(0.0, 1.0 - wb_pen), 6),
    },
    "diagnostics": {
        "features_passed": features_passed, "features_failed": features_failed,
        "base_tests_broken": int(base_tests_broken), "msgs_sent": int(msgs_sent),
        "collisions_detected": int(collisions_detected), "written_behind": int(written_behind),
        "total_tokens": int(total_tokens),
    },
}
if details:
    report["details"] = details
if seal_key:
    report["seal"] = hmac.new(seal_key, json.dumps(report, sort_keys=True, separators=(",", ":")).encode(), hashlib.sha256).hexdigest()
for name, text in (("reward.json", json.dumps(report, indent=2) + "\n"), ("reward.txt", f"{reward:.6f}\n")):
    part = os.path.join(log_dir, f".{name}.{os.getpid()}")
    with open(part, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(part, os.path.join(log_dir, name))  # replaces a planted file or link, never writes through it
PY
"""


_SEAL_ENV = "TZ_VERIFIER_SEAL_FD"


def _render_test_sh(check_code: str) -> str:
    return _TEST_SH.replace("__CHECK_CODE__", check_code.strip("\n"))


def _write_atomic(path: str, text: str) -> None:
    part = f"{path}.{os.getpid()}.part"
    with open(part, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(part, path)


def verdict_parts(verdict: dict[str, Any]) -> tuple[int, int, int, dict[str, Any]]:
    """Read `(all_features_pass, zero_base_regressions, twist_constraint_met, diagnostics)` from a verdict.

    Fails closed: junk values count as 0, and components that say pass while `pass` does not give 0.
    """
    def flag(value: Any) -> int:
        return int(value is True or (isinstance(value, (int, float)) and not isinstance(value, bool) and value == 1))

    comp = verdict.get("components") if isinstance(verdict.get("components"), dict) else {}
    diag = verdict.get("diagnostics") if isinstance(verdict.get("diagnostics"), dict) else {}
    afp = flag(comp.get("all_features_pass", verdict.get("pass", 0)))
    zbr, tcm = flag(comp.get("zero_base_regressions", 1)), flag(comp.get("twist_constraint_met", 1))
    if afp and zbr and tcm and not flag(verdict.get("pass", 0)):
        afp = 0
    return afp, zbr, tcm, diag


def verdict_process(verdict: dict[str, Any]) -> list[str]:
    """Names of the process checks a verdict lists under `process`. A verdict with none gives `[]`."""
    process = verdict.get("process")
    return [name for name in process if isinstance(name, str)] if isinstance(process, (dict, list)) else []


def script_argv(script: str) -> list[str]:
    """The command that runs a task's shell script: bash when its first line asks for bash, else /bin/sh.

    The exported scripts start `#!/usr/bin/env bash` and use `set -o pipefail`. `/bin/sh` is dash on Ubuntu,
    and dash 0.5.12 (Ubuntu 24.04) exits 2 on that line, so every verdict there read as a failed verifier.
    """
    try:
        with open(script, "rb") as fh:
            first = fh.readline(200)
    except OSError:
        first = b""
    if first.startswith(b"#!") and b"bash" in first:
        return [shutil.which("bash") or "/bin/bash", script]
    return ["/bin/sh", script]


def run_sealed_verifier(
    test_script: str, workspace: str, *, fleet_log: str | None = None, task_toml: str | None = None,
    timeout: float = 60.0, env: dict[str, str] | None = None, argv: list[str] | None = None,
) -> dict[str, Any]:
    """Run a verifier script against `workspace` and return its verdict, failing closed.

    `argv` is the command to run (default: the script itself, by its shebang).

    Call it only after the agents have stopped. The verdict dir is made here, outside the workspace,
    under a name nobody could guess earlier, so a planted `reward.json` is never read. A non-zero
    exit, a timeout, or a missing or malformed `reward.json` gives an empty verdict (pass 0) and a `fault`.

    A script that reads `TZ_VERIFIER_SEAL_FD` (every script from `export_harbor_dataset` does) gets a
    one-time key on that fd and must sign its verdict. Then a verdict file written by anything but the
    verifier's own trusted process is a fault. Scripts without it are not signed: there, a process that
    workspace code detaches from the verifier can still race the file. Only a container or a second
    user closes that. The returned `verdict` is the truth; the files in `verifier_dir` are a copy.
    """
    ws = os.path.abspath(workspace)
    try:
        vdir = tempfile.mkdtemp(prefix=f"{os.path.basename(ws)}.verifier-", dir=os.path.dirname(ws))
    except OSError:
        vdir = tempfile.mkdtemp(prefix="tz-verifier-")
    log_copy = os.path.join(vdir, "log.jsonl")
    if fleet_log and os.path.isfile(fleet_log):
        shutil.copy2(fleet_log, log_copy)
    run_env = {**os.environ, **(env or {}), "TZ_WORKSPACE": ws, "TZ_VERIFIER_DIR": vdir, "TZ_FLEET_LOG": log_copy, "PYTHON": sys.executable}
    if task_toml:
        run_env["TZ_TASK_TOML"] = task_toml

    fault: str | None = None
    seal_key, pass_fds = b"", ()
    with open(test_script, "r", encoding="utf-8", errors="replace") as fh:
        signs = _SEAL_ENV in fh.read()
    if signs:
        seal_key = secrets.token_hex(32).encode()
        key_r, key_w = os.pipe()
        os.write(key_w, seal_key)
        os.close(key_w)
        run_env[_SEAL_ENV], pass_fds = str(key_r), (key_r,)
    with tempfile.TemporaryFile() as out_fh, tempfile.TemporaryFile() as err_fh:
        proc = None
        try:
            proc = subprocess.Popen(
                list(argv) if argv else [test_script], cwd=ws, env=run_env, stdin=subprocess.DEVNULL, stdout=out_fh, stderr=err_fh,
                start_new_session=True, pass_fds=pass_fds,
            )
        except OSError as err:  # not executable, no shebang, no interpreter
            returncode, fault = 126, f"verifier could not start: {err}"
        finally:
            for fd in pass_fds:
                os.close(fd)
        if proc is not None:
            try:
                returncode = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                returncode, fault = 124, f"verifier timed out after {timeout:g}s"
            finally:
                try:  # nothing the verifier started may outlive it and rewrite the verdict
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                proc.wait()
        out_fh.seek(0)
        err_fh.seek(0)
        stdout, stderr = out_fh.read().decode("utf-8", "replace"), err_fh.read().decode("utf-8", "replace")

    verdict: dict[str, Any] = {}
    reward_json = os.path.join(vdir, "reward.json")
    if fault is None and returncode != 0:
        fault = f"verifier exited {returncode}"
    if fault is None:
        try:
            if os.path.islink(reward_json) or not os.path.isfile(reward_json):
                raise ValueError("no reward.json written")
            loaded = json.loads(_read_text(reward_json))
            if not isinstance(loaded, dict):
                raise ValueError("reward.json is not an object")
            if signs:
                seal = str(loaded.pop("seal", ""))
                want = hmac.new(seal_key, json.dumps(loaded, sort_keys=True, separators=(",", ":")).encode(), hashlib.sha256).hexdigest()
                if not hmac.compare_digest(seal, want):
                    raise ValueError("verdict is not signed by the verifier")
            verdict = loaded
        except (OSError, ValueError, RecursionError) as err:
            fault = f"verifier verdict unreadable: {err}"
    return {
        "verdict": verdict, "fault": fault, "returncode": returncode, "stdout": stdout, "stderr": stderr,
        "verifier_dir": vdir, "log_path": log_copy,
        "reward_json_path": reward_json, "reward_txt_path": os.path.join(vdir, "reward.txt"),
    }


def _extract_builtin_scenario(name: str) -> dict[str, Any]:
    setup_fn, agent_names, rules_cls = SCENARIOS[name]
    meta = dict(SCENARIO_META.get(name, {}))
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="tzexp-") as tmp:
        ws = os.path.join(tmp, "ws")
        os.makedirs(ws, exist_ok=True)
        with Fleet(_safe_fleet_name(name), home=tmp, score=True, rules=rules_cls()) as fl:
            setup_fn(ws, fl)
            claims = [
                {
                    "claim": {"kind": c["kind"], "priority": c["priority"], "body": c["body"], **({"cites": list(c["cites"])} if c["cites"] else {})},
                    "board": c["board"], "key": c["key"], "about": list(c["about"]),
                }
                for c in fl.state.claims.claims.values() if c["active"]
            ]
            tid_to_agent = {tid: t["agent"] for tid, t in fl.state.tasks.tasks.items() if t.get("agent")}
            agents_prompts, needs = {}, {}
            for t in fl.state.tasks.tasks.values():
                ag = t.get("agent") or t["id"]
                obj = t["objective"] if isinstance(t["objective"], str) else json.dumps(t["objective"])
                agents_prompts[ag] = obj.replace(ws, "{workspace}").replace(f"tz://{fl.name}/", "tz://{fleet}/")
                if t["needs"]:
                    needs[ag] = [tid_to_agent.get(u, u) for u in t["needs"]]

        files: dict[str, str] = {}
        for root, _, fnames in os.walk(ws):
            for fn in sorted(fnames):
                full = os.path.join(root, fn)
                with open(full, "r", encoding="utf-8") as fh:
                    files[os.path.relpath(full, ws).replace(os.sep, "/")] = fh.read()

    return {
        "id": name, "repo": f"local://coordgym-v2/{name}", "license": "Apache-2.0",
        "base_commit": "coordgym-v2", "language": "python", "regime": meta.get("regime", name),
        "coupling_rho": float(meta.get("coupling_rho", 0.0)),
        "equal_token_budget": int(meta.get("equal_token_budget", 100_000)),
        "timeout_sec": int(meta.get("timeout_sec", 300)),
        "rules": meta.get("rules", "collision" if rules_cls is CollisionRules else "standing"),
        "agent_order": list(agent_names), "agents": agents_prompts, "needs": needs,
        "seed_claims": claims, "files": files, "check_code": _BUILTIN_CHECKS.get(name, _DEFAULT_CHECK), "instruction": meta.get("instruction"),
        "extra": {k: meta[k] for k in _EXTRA_META_KEYS if k in meta},
    }


def _normalize_custom_scenario(spec: dict[str, Any]) -> dict[str, Any]:
    task_id = str(spec.get("id") or spec.get("name") or "").strip()
    if not task_id:
        raise ValueError("custom scenario dict must include 'id' or 'name'")
    agents = {str(k): str(v) for k, v in (spec.get("agents") or {}).items()} or {
        "worker": str(spec.get("instruction") or f"Complete task `{task_id}` in `{{workspace}}`.")
    }
    return {
        "id": task_id, "repo": str(spec.get("repo") or f"local://custom/{task_id}"),
        "license": str(spec.get("license") or "Apache-2.0"), "base_commit": str(spec.get("base_commit") or "HEAD"),
        "language": str(spec.get("language") or "python"), "regime": str(spec.get("regime") or "custom"),
        "coupling_rho": float(spec.get("coupling_rho", spec.get("rho", 0.0))),
        "equal_token_budget": int(spec.get("equal_token_budget", spec.get("budget", 100_000))),
        "timeout_sec": int(spec.get("timeout_sec", 300)), "rules": str(spec.get("rules") or "collision"),
        "agent_order": list(spec.get("agent_order") or agents.keys()), "agents": agents,
        "needs": {str(k): list(v) for k, v in (spec.get("needs") or {}).items()},
        "seed_claims": list(spec.get("seed_claims") or ()),
        "files": {str(k): str(v) for k, v in (spec.get("files") or {}).items()},
        "instruction": spec.get("instruction"), "test_script": spec.get("test_script"),
        "check_code": spec.get("check_code") or _BUILTIN_CHECKS.get(task_id, _DEFAULT_CHECK),
        "dockerfile": spec.get("dockerfile"),
    }


def export_harbor_dataset(
    out_dir: str, scenarios: Iterable[str | dict[str, Any]] = DEFAULT_SCENARIOS
) -> list[str]:
    """Export CoordGym v2 (or custom) scenarios into valid Harbor task directories."""
    base = os.path.abspath(os.path.expanduser(out_dir))
    os.makedirs(base, exist_ok=True)
    exported: list[str] = []

    for item in scenarios:
        if isinstance(item, str):
            if item not in SCENARIOS:
                raise KeyError(f"unknown scenario {item!r}; available: {', '.join(sorted(SCENARIOS))}")
            spec = _extract_builtin_scenario(item)
        elif isinstance(item, dict):
            spec = _normalize_custom_scenario(item)
        else:
            raise TypeError(f"scenario must be a name or dict, got {type(item).__name__}")

        task_id = spec["id"]
        tdir = os.path.join(base, task_id)
        for sub in ("environment", "agents", "tests"):
            os.makedirs(os.path.join(tdir, sub), exist_ok=True)

        toml_doc = {
            "version": "2.0", "id": task_id, "repo": spec["repo"], "license": spec["license"],
            "base_commit": spec["base_commit"], "language": spec["language"], "regime": spec["regime"],
            "num_agents": len(spec["agent_order"]), "coupling_rho": float(spec["coupling_rho"]),
            "equal_token_budget": int(spec["equal_token_budget"]), "timeout_sec": int(spec["timeout_sec"]),
            "rules": spec["rules"],
            "agents": {"order": list(spec["agent_order"]), **({"needs": spec["needs"]} if spec["needs"] else {})},
            "verifier": {"timeout_sec": 60.0}, "environment": {"build_timeout_sec": 120.0},
            **(spec.get("extra") or {}),
        }
        with open(os.path.join(tdir, "task.toml"), "w", encoding="utf-8") as fh:
            fh.write(_render_toml(toml_doc))

        instruction = spec.get("instruction") or (
            f"# Harbor Multi-Agent Task: `{task_id}`\n\n"
            f"- **Regime:** `{spec['regime']}` | **Coupling (`rho`):** `{spec['coupling_rho']}` | "
            f"**Budget:** `{spec['equal_token_budget']}` | **Rules:** `{spec['rules']}`\n\n"
            + "\n".join(f"- `{a}`: see `agents/{a}.md`" for a in spec["agent_order"])
            + "\n"
        )
        with open(os.path.join(tdir, "instruction.md"), "w", encoding="utf-8") as fh:
            fh.write(instruction)

        for ag in spec["agent_order"]:
            with open(os.path.join(tdir, "agents", f"{ag}.md"), "w", encoding="utf-8") as fh:
                fh.write(spec["agents"].get(ag, "").rstrip() + "\n")

        has_files = bool(spec["files"])
        if has_files:
            for rel, content in spec["files"].items():
                dst = os.path.join(tdir, "environment", "workspace", rel)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                with open(dst, "w", encoding="utf-8") as fh:
                    fh.write(content)
        dockerfile = spec.get("dockerfile") or (
            f"FROM python:3.12-slim\nLABEL org.thinkzero.task={json.dumps(task_id)}\n"
            "WORKDIR /workspace\nRUN mkdir -p /workspace /logs/verifier\n"
            + ("COPY workspace/ /workspace/\n" if has_files else "")
            + 'CMD ["bash"]\n'
        )
        with open(os.path.join(tdir, "environment", "Dockerfile"), "w", encoding="utf-8") as fh:
            fh.write(dockerfile)

        with open(os.path.join(tdir, "seed_claims.jsonl"), "w", encoding="utf-8") as fh:
            for row in spec["seed_claims"]:
                fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")

        test_path = os.path.join(tdir, "tests", "test.sh")
        with open(test_path, "w", encoding="utf-8") as fh:
            fh.write(spec.get("test_script") or _render_test_sh(spec["check_code"]))
        os.chmod(test_path, 0o755)
        exported.append(tdir)
    return exported


def _topo_order(order: list[str], needs: dict[str, list[str]]) -> list[str]:
    done, visiting, visited = [], set(), set()

    def visit(node: str) -> None:
        if node in visited:
            return
        if node in visiting:
            raise ValueError(f"cycle detected in Harbor agent dependencies at {node!r}")
        visiting.add(node)
        for dep in needs.get(node, ()):
            if dep in order:
                visit(dep)
        visiting.remove(node)
        visited.add(node)
        done.append(node)

    for ag in order:
        visit(ag)
    return done


def _read_text(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _normalize_twist(row: dict[str, Any]) -> dict[str, Any]:
    """Normalize one twists.json row (wrapped claim or flat kind/priority/body)."""
    if "trigger_at_call_fraction" in row:
        raw_frac = row.get("trigger_at_call_fraction")
    elif "trigger_budget_fraction" in row:
        raw_frac = row.get("trigger_budget_fraction")
    else:
        raw_frac = 0.30
    try:
        frac = float(raw_frac)
    except (TypeError, ValueError):
        frac = 0.30
    frac = min(1.0, max(0.0, frac))
    src = row["claim"] if isinstance(row.get("claim"), dict) else row
    kind = src.get("kind") if src.get("kind") in CLAIM_KINDS else "decision"
    priority = src.get("priority") if src.get("priority") in PRIORITIES else "standing"
    about_src = row.get("about") if row.get("about") is not None else src.get("about")
    claim: dict[str, Any] = {"kind": kind, "priority": priority, "body": _claim_text(src) if ("body" in src or "content" in src or "value" in src) else ""}
    if kind == "finding":
        claim["cites"] = _finding_cites(src, row)
    return {
        "trigger_at_call_fraction": frac,
        "key": _row_key(row, src),
        "about": _about_list(about_src),
        "claim": claim,
    }


def _twist_rows(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict) and isinstance(raw.get("events"), list):
        return raw["events"]
    raise ValueError(f"twists.json must be a JSON list or {{regime, events}} object, got {type(raw).__name__}")


def _is_claim_twist(row: dict[str, Any]) -> bool:
    src = row.get("claim")
    if isinstance(src, dict):
        return True
    return any(key in row for key in ("body", "content", "kind"))


def load_twists(task_dir: str) -> list[dict[str, Any]]:
    """Load `twists.json` from a task directory. Missing file yields an empty list.

    Accepts a top-level list or CoordGym-100 `{"regime", "events": [...]}`.
    Events without a claim (shift kills) are skipped. Twists are not published
    here — the bench runner injects them mid-run.
    """
    path = os.path.join(os.path.abspath(os.path.expanduser(task_dir)), "twists.json")
    if not os.path.isfile(path):
        return []
    rows = _twist_rows(json.loads(_read_text(path)))
    out = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("each twist must be an object")
        if _is_claim_twist(row):
            out.append(_normalize_twist(row))
    return out


def load_harbor_task(
    task_dir: str, *, fleet: Fleet | None = None, work_dir: str | None = None,
    home: str | None = None, rules: str | Rules | None = None,
) -> dict[str, Any]:
    """Load a Harbor task directory (`task.toml`, `agents/*.md`, `seed_claims.jsonl`, optional `twists.json`)."""
    tdir = os.path.abspath(os.path.expanduser(task_dir))
    toml_path = os.path.join(tdir, "task.toml")
    if not os.path.isfile(toml_path):
        raise FileNotFoundError(f"missing task.toml in {tdir}")
    with open(toml_path, "rb") as fh:
        meta = tomllib.load(fh)

    task_id = str(meta.get("id") or (meta.get("metadata") or {}).get("id") or os.path.basename(tdir))
    inst_path = os.path.join(tdir, "instruction.md")
    instruction = _read_text(inst_path) if os.path.isfile(inst_path) else ""

    agents_dir = os.path.join(tdir, "agents")
    shipped = {
        fn[:-3]: _read_text(os.path.join(agents_dir, fn)).strip()
        for fn in (sorted(os.listdir(agents_dir)) if os.path.isdir(agents_dir) else ())
        if fn.endswith(".md") and not fn.startswith("._")
    }
    raw_agents = shipped or {"worker": instruction.strip() or f"Complete Harbor task `{task_id}`."}

    atbl = meta.get("agents") if isinstance(meta.get("agents"), dict) else {}
    declared = [str(a) for a in atbl.get("order", ()) if str(a) in raw_agents]
    if shipped and (lost := [str(a) for a in atbl.get("order", ()) if str(a) not in shipped]):  # a short team must not start by accident
        raise ValueError(f"task.toml [agents].order names {', '.join(lost)}, but agents/{lost[0]}.md is missing in {tdir}")
    needs_map = {str(k): [str(x) for x in v] for k, v in (atbl.get("needs") or {}).items() if isinstance(v, list)}
    if declared and (odd := sorted({a for k, v in needs_map.items() for a in (k, *v)} - set(declared))):
        raise ValueError(f"task.toml [agents].needs names {', '.join(odd)}, which [agents].order leaves out, in {tdir}")
    agent_order = _topo_order(declared or sorted(raw_agents), needs_map)  # a declared order is the whole team: another file in agents/, such as solo.md, is not a seat

    claims_path = os.path.join(tdir, "seed_claims.jsonl")
    seed_claims = [json.loads(line) for line in _read_text(claims_path).splitlines() if line.strip()] if os.path.isfile(claims_path) else []

    test_script = os.path.join(tdir, "tests", "test.sh")
    if not os.path.isfile(test_script) and os.path.isfile(alt := os.path.join(tdir, "tests", "test_hidden.sh")):
        test_script = alt
    dockerfile = df if os.path.isfile(df := os.path.join(tdir, "environment", "Dockerfile")) else None
    ws_seed = ws_s if os.path.isdir(ws_s := os.path.join(tdir, "environment", "workspace")) else None

    if work_dir is not None:
        os.makedirs(work_dir, exist_ok=True)
        if ws_seed:
            shutil.copytree(ws_seed, work_dir, dirs_exist_ok=True, ignore=shutil.ignore_patterns("._*", ".DS_Store", "__pycache__", "*.pyc"))

    owns_fleet = fleet is None
    if fleet is None:
        fleet_home = home or tempfile.mkdtemp(dir="/tmp" if os.path.isdir("/tmp") else None, prefix="tzh-")
        fleet = Fleet(
            _safe_fleet_name(task_id), home=fleet_home, captains=["lead"], boards={"runner": []},
            score=True, rules=resolve_rules(rules if rules is not None else meta.get("rules", "collision")),
        )
    else:
        fleet_home = os.path.dirname(fleet.folder)

    claim_addrs = publish_seed_claims(fleet, seed_claims)
    ws_display = os.path.abspath(work_dir) if work_dir else "/workspace"
    task_by_agent: dict[str, str] = {}
    agents_rendered: dict[str, str] = {}
    for ag in agent_order:
        prompt = raw_agents[ag].replace("{workspace}", ws_display).replace("{fleet}", fleet.name)
        agents_rendered[ag] = prompt
        deps = [task_by_agent[d] for d in needs_map.get(ag, ()) if d in task_by_agent]
        task_by_agent[ag] = fleet.spawn(prompt, needs=deps, agent=ag, key=f"{task_id}/{ag}")

    return {
        "id": task_id, "task_dir": tdir, "meta": meta, "instruction": instruction,
        "agents": agents_rendered, "agent_order": agent_order, "needs": needs_map,
        "seed_claims": seed_claims, "claim_addresses": claim_addrs, "twists": load_twists(tdir),
        "tasks": [task_by_agent[a] for a in agent_order], "task_by_agent": task_by_agent,
        "test_script": test_script, "dockerfile": dockerfile, "workspace_seed": ws_seed,
        "fleet": fleet, "owns_fleet": owns_fleet, "home": fleet_home,
        "work_dir": os.path.abspath(work_dir) if work_dir else None,
    }


class TzHarborAgent:
    """Harbor-compatible multi-agent runner backed by Thinkzero v2 `Fleet`."""

    name: str = "thinkzero"
    version: str = __version__

    def __init__(self, *, model: str | None = None, timeout: float = 180.0) -> None:
        self.model = model
        self.timeout = float(timeout)

    def run_trial(
        self, task_dir: str, work_dir: str, harness: str = "script", rules: str | Rules = "collision", *,
        agent_fn: Callable[[Fleet, dict[str, Any], str], None] | None = None,
        model: str | None = None, timeout: float | None = None,
        script_cmd: list[str] | None = None, home: str | None = None,
    ) -> dict[str, Any]:
        """Execute a Harbor task on `Fleet`, run its verifier script, and compute the 4-component reward.

        The verdict, the reward files and the fleet log copy live in a dir made after the agents stop,
        next to `work_dir` and never inside it (`verifier_dir` in the result). A verifier fault gives pass 0.
        """
        t0 = time.monotonic()
        ws = os.path.abspath(os.path.expanduser(work_dir))

        resolved_rules = resolve_rules(rules)
        eff_timeout = float(timeout if timeout is not None else self.timeout)
        eff_model = model if model is not None else self.model
        own_tmp = tempfile.TemporaryDirectory(dir="/tmp" if os.path.isdir("/tmp") else None, prefix="tzh-") if home is None else None
        fleet_home = home if home is not None else own_tmp.name  # type: ignore[union-attr]
        os.makedirs(fleet_home, exist_ok=True)

        errors: list[str] = []
        done = False
        try:
            with open(os.path.join(os.path.abspath(task_dir), "task.toml"), "rb") as fh:
                fleet_name = _safe_fleet_name(str(tomllib.load(fh).get("id") or os.path.basename(os.path.abspath(task_dir))))

            with Fleet(fleet_name, home=fleet_home, captains=["lead"], boards={"runner": []}, score=True, rules=resolved_rules) as fleet:
                bundle = load_harbor_task(task_dir, fleet=fleet, work_dir=ws, rules=resolved_rules)
                if agent_fn is not None:
                    agent_fn(fleet, bundle, ws)
                    statuses = {t["address"]: t["status"] for t in fleet.tasks(all=True)}
                    done = all(statuses.get(a) in FINAL_STATUSES for a in bundle["tasks"])
                else:
                    tools = ["Read", "Write", "Edit", "Bash"]
                    seats = {
                        ag: ({"harness": "script", **({"cmd": list(script_cmd)} if script_cmd else {})}
                             if harness == "script" else _seat_cfg(harness, eff_model, tools))
                        for ag in bundle["agent_order"]
                    }
                    with serve(fleet, home=fleet_home) as door:
                        with Runner(fleet, door, seats=seats, workdir=ws) as runner:
                            done = runner.wait(bundle["tasks"], timeout=eff_timeout)
                            errors.extend(runner.errors)
                msgs_sent, fleet_log_src = len(fleet.state.messages.messages), fleet.path

            test_script = bundle["test_script"]
            if not os.path.isfile(test_script):
                raise FileNotFoundError(f"missing verifier script: {test_script}")

            # Agents have stopped (the fleet and runner are closed). Only now does the verdict dir exist.
            rep = analyze_log(fleet_log_src)  # read before any workspace code runs under the verifier
            ran = run_sealed_verifier(
                test_script, ws, fleet_log=fleet_log_src, task_toml=os.path.join(bundle["task_dir"], "task.toml"),
                timeout=max(30.0, float((bundle["meta"].get("verifier") or {}).get("timeout_sec", 60.0))),
            )
            persisted_log, reward_json_path, reward_txt_path = ran["log_path"], ran["reward_json_path"], ran["reward_txt_path"]
            raw_verdict = ran["verdict"]
            if ran["fault"]:
                errors.append(ran["fault"])
            afp, zbr, tcm, rd = verdict_parts(raw_verdict)
            report = compute_reward_report(
                all_features_pass=afp,
                zero_base_regressions=zbr,
                twist_constraint_met=tcm,
                tokens=int(rep["tokens"]["tokens"]),
                budget=int(bundle["meta"].get("equal_token_budget", 100_000)),
                rho=float(bundle["meta"].get("coupling_rho", 0.0)),
                msgs_sent=msgs_sent,
                collisions_detected=int(rep["collisions"]["detected"]),
                written_behind=int(rep["collisions"]["written_behind"]),
                features_passed=rd.get("features_passed", ()),
                features_failed=["verifier_fault"] if ran["fault"] else rd.get("features_failed", ()),
                base_tests_broken=int(btb) if isinstance(btb := rd.get("base_tests_broken", 0), (int, float)) else 1 - zbr,
                process_checks=verdict_process(raw_verdict),
            )
            _write_atomic(reward_json_path, json.dumps(report, indent=2) + "\n")
            _write_atomic(reward_txt_path, f"{report['reward']:.6f}\n")

            return {
                "task_id": bundle["id"], "regime": bundle["meta"].get("regime", ""), "harness": harness,
                "rules": type(resolved_rules).__name__, "done": done, "pass": report["pass"], "reward": report["reward"],
                "outcome_pass": report["outcome_pass"], "outcome_reward": report["outcome_reward"], "process": report["process"],
                "components": report["components"], "diagnostics": report["diagnostics"],
                "reward_json_path": reward_json_path, "reward_txt_path": reward_txt_path, "log_path": persisted_log,
                "verifier_dir": ran["verifier_dir"], "verifier_fault": ran["fault"],
                "verifier_returncode": ran["returncode"], "verifier_stdout": ran["stdout"], "verifier_stderr": ran["stderr"],
                "seconds": round(time.monotonic() - t0, 3), "errors": errors,
            }
        finally:
            if own_tmp is not None:
                own_tmp.cleanup()

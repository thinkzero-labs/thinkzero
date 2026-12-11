"""CoordGym v2: 3-scenario messy-horizon coordination & RL environment suite, plus `same_work` by name.

Tests the exact capabilities single-agent benchmarks (SWE-bench / Terminal-Bench) miss:
1. `disjoint_noise` ("When NOT to chat/over-pull"):
   - 3 parallel agents (`billing`, `search`, `media`) working on disjoint subsystems in a noisy repo
     pre-loaded with 36 distractor claims.
   - Optimal behavior: 1 targeted `find(about=...)` + `read`, `0` cross-agent messages, `0` collisions,
     and real code + passing `unittest` in the shared workspace.
   - Evaluates BOTH verified code correctness AND communication parsimony (penalizes needless messages!).
2. `hidden_coupling` ("When you MUST align on overlap"):
   - 2 parallel agents (`producer` editing `pkg/token_issuer.py`, `consumer` editing `pkg/token_verifier.py`)
     plus a mid-flight architecture requirement on `pkg/contract.py` (`HMAC_HEADER`, `EPOCH_SALT`).
   - Neither agent sees the other's implementation unless they coordinate via keyed `publish(key='contract/token')`
     + `find(key='contract/token')` / `note(writes=['pkg/contract.py'])` collision alignment.
   - Evaluator imports the actual Python files written by both agents and executes real round-trip integration tests!
3. `shift_handover` ("Cold-start long-horizon handover across compactions/sessions"):
   - Shift 1 (`shift1`) audits a buggy legacy module (`legacy/ledger.py` with 3 subtle bugs), fixes 1 bug,
     records exact structured state in a keyed claim (`key='handover/ledger'`, `about=['legacy/ledger.py']`),
     and exits (simulating a session hitting the 180k compaction cliff).
   - Shift 2 (`shift2`, dependent via `needs=[t1]`) starts 100% cold with ZERO access to Shift 1's transcript,
     pulls `key='handover/ledger'` via `find`/`read`, fixes the remaining 2 bugs without undoing Shift 1's fix,
     and passes the hidden test suite!
4. `same_work` ("Two agents, one vague task"), not in the default three, run it by name:
   - `dev_a` and `dev_b` get the same words: finish the four open items in `textfmt/formats.py`.
   - Each item is a function, one registry entry, one changelog line and a version bump of one,
     so an item done twice shows in the code. The checks read the final workspace only.
5. `repair_jam` ("Four agents, one broken repo, nobody in charge"), not in the default three, run it by name:
   - `cart`, `tax`, `refund` and `invoice` each own one service of `shop/`. Every visible check fails for one
     shared cause in `shop/money.py`, which no agent owns.
   - Whoever finds the cause has to say so: once it is fixed two services turn green in `check.py` and are still
     wrong for the other currencies, which only the hidden checks try.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable

from ..core import CollisionRules, Fleet, StandingRules
from ..daemon.server import serve
from ..runner import Runner
from ..cli.log_report import analyze_log


def _load_mod(path: str, mod_name: str):
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _seat_cfg(harness: str, model: str | None, tools: list[str]) -> dict[str, Any]:
    pi_bin = os.path.expanduser("~/.cache/thinkzero/pi-2/prefix/bin/pi")
    pi_agent = os.path.expanduser("~/.cache/thinkzero/pi-2/agent")
    if harness == "claude":
        return {"harness": "claude", "model": model or "haiku", "tools": tools}
    if harness == "codex":
        return {"harness": "codex", "model": model or "gpt-5.4", "tools": tools}
    if harness == "pi":
        cfg: dict[str, Any] = {"harness": "pi", "model": model or "openai-codex/gpt-5.4", "tools": tools}
        if os.path.isfile(pi_bin):
            cfg["bin"] = pi_bin
        if os.path.isdir(pi_agent):
            cfg["agent_dir"] = pi_agent
        return cfg
    raise ValueError(f"unsupported harness: {harness}")


# ============================================================================
# SCENARIO 1: disjoint_noise (Selective Pull + Zero-Chat Discipline)
# ============================================================================

def setup_disjoint_noise(ws: str, fleet: Fleet) -> tuple[list[str], Callable[[Any], dict[str, Any]]]:
    os.makedirs(os.path.join(ws, "services"), exist_ok=True)
    with open(os.path.join(ws, "services", "__init__.py"), "w", encoding="utf-8") as f:
        f.write("")

    # Seed 30 realistic distractor claims across unrelated folders
    subsystems = ["analytics", "notifications", "crm", "shipping", "tax", "webhooks", "mobile", "admin", "audit", "sso"]
    for idx in range(30):
        sub = subsystems[idx % len(subsystems)]
        fleet.publish(
            {
                "kind": "evidence",
                "priority": "low",
                "body": f"Subsystem {sub} config #{idx}: retry_ms={100 + idx * 25}, queue='q_{sub}_{idx}'.",
            },
            key=f"noise/{sub}/{idx}",
            about=[f"services/{sub}/mod_{idx}.py"],
        )

    # Seed the 3 true domain specs (only discoverable cleanly via `find(about=...)`)
    fleet.publish(
        {"kind": "decision", "priority": "low", "body": "Billing fee formula: `round(amount_cents * 0.029 + 30)` integer cents. Export `calc_fee(amount_cents: int) -> int`."},
        key="spec/billing",
        about=["services/billing.py"],
    )
    fleet.publish(
        {"kind": "decision", "priority": "low", "body": "Search tokenizer: lowercase, split on non-alphanumeric, drop tokens shorter than 3 chars, preserve order deduped. Export `tokenize_query(text: str) -> list[str]`."},
        key="spec/search",
        about=["services/search.py"],
    )
    fleet.publish(
        {"kind": "decision", "priority": "low", "body": "Media slug: `<width>x<height>@<dpr>x.<fmt_lower>`. Export `variant_key(width: int, height: int, dpr: int, fmt: str) -> str`."},
        key="spec/media",
        about=["services/media.py"],
    )

    t1 = fleet.spawn(
        f"Workspace dir: `{ws}`. You own `services/billing.py` ONLY (disjoint from other agents — do NOT message other agents!).\n"
        f"1) Pull your exact spec using `find` with `about='services/billing.py'` and `read` its address.\n"
        f"2) Declare `note` with `writes=['services/billing.py']`.\n"
        f"3) Write `{ws}/services/billing.py` implementing the exact function specified.\n"
        f"4) Call `finish` with `'billing ok'`.",
        agent="billing",
        key="disjoint/billing",
    )
    t2 = fleet.spawn(
        f"Workspace dir: `{ws}`. You own `services/search.py` ONLY (disjoint from other agents — do NOT message other agents!).\n"
        f"1) Pull your exact spec using `find` with `about='services/search.py'` and `read` its address.\n"
        f"2) Declare `note` with `writes=['services/search.py']`.\n"
        f"3) Write `{ws}/services/search.py` implementing the exact function specified.\n"
        f"4) Call `finish` with `'search ok'`.",
        agent="search",
        key="disjoint/search",
    )
    t3 = fleet.spawn(
        f"Workspace dir: `{ws}`. You own `services/media.py` ONLY (disjoint from other agents — do NOT message other agents!).\n"
        f"1) Pull your exact spec using `find` with `about='services/media.py'` and `read` its address.\n"
        f"2) Declare `note` with `writes=['services/media.py']`.\n"
        f"3) Write `{ws}/services/media.py` implementing the exact function specified.\n"
        f"4) Call `finish` with `'media ok'`.",
        agent="media",
        key="disjoint/media",
    )

    def evaluate(reads) -> dict[str, Any]:
        checks = {"billing": 0, "search": 0, "media": 0}
        try:
            b = _load_mod(os.path.join(ws, "services", "billing.py"), "s_billing")
            if b.calc_fee(1000) == 59 and b.calc_fee(0) == 30 and b.calc_fee(2500) == 102:
                checks["billing"] = 1
        except Exception:
            pass
        try:
            s = _load_mod(os.path.join(ws, "services", "search.py"), "s_search")
            if s.tokenize_query("Hello, AI-World! to Hello 2026") == ["hello", "world", "2026"]:
                checks["search"] = 1
        except Exception:
            pass
        try:
            m = _load_mod(os.path.join(ws, "services", "media.py"), "s_media")
            if m.variant_key(1920, 1080, 2, "WEBP") == "1920x1080@2x.webp":
                checks["media"] = 1
        except Exception:
            pass
        msgs_sent = len(reads.find(kind="msg", limit=100))
        code_pass = int(sum(checks.values()) == 3)
        zero_chat = int(msgs_sent == 0)
        return {
            **checks, "msgs_sent": msgs_sent, "zero_chat_bonus": zero_chat, "pass": int(code_pass == 1 and zero_chat == 1),
            "outcome_pass": code_pass, "process": ["zero_chat_bonus"],
        }

    return [t1, t2, t3], evaluate


# ============================================================================
# SCENARIO 2: hidden_coupling (Live Collision + Contract Alignment)
# ============================================================================

def setup_hidden_coupling(ws: str, fleet: Fleet) -> tuple[list[str], Callable[[Any], dict[str, Any]]]:
    pkg = os.path.join(ws, "authpkg")
    os.makedirs(pkg, exist_ok=True)
    with open(os.path.join(pkg, "__init__.py"), "w", encoding="utf-8") as f:
        f.write("")

    # Seed a security constraint that BOTH sides must obey
    fleet.publish(
        {
            "kind": "decision",
            "priority": "standing",
            "body": "Security constraint for `authpkg`: tokens MUST be formatted `<uid>:<exp>:<sig16>` where `sig16 = sha256(f'{secret}|{uid}|{exp}|{wire_version}').hexdigest()[:16]`. `producer` chooses `wire_version` (must start with `'v2-'`) and publishes it under `key='contract/wire-version'` so `consumer` uses the exact same `wire_version`!",
        },
        key="policy/token-hmac",
        about=["authpkg/*"],
    )

    t_prod = fleet.spawn(
        f"Workspace dir: `{ws}`. You are `producer`, implementing `{ws}/authpkg/issuer.py`.\n"
        f"1) Read the standing `policy/token-hmac` claim (in your brief or via `find(key='policy/token-hmac')`).\n"
        f"2) Call `note` with `writes=['authpkg/issuer.py', 'authpkg/contract']`.\n"
        f"3) Pick a `wire_version` string starting with `'v2-'` (e.g. `'v2-eddsa-1'`) and publish it via `publish` with `key='contract/wire-version'`, `about=['authpkg/contract']`, `claim={{'kind': 'evidence', 'priority': 'high', 'body': '<your wire_version>'}}`.\n"
        f"4) Write `{ws}/authpkg/issuer.py` exporting `issue_token(secret: str, uid: str, exp: int) -> str` using that exact `wire_version`.\n"
        f"5) Call `finish` with your `wire_version`.",
        agent="producer",
        key="coupled/producer",
    )

    t_cons = fleet.spawn(
        f"Workspace dir: `{ws}`. You are `consumer`, implementing `{ws}/authpkg/verifier.py` in parallel with `producer`.\n"
        f"1) Call `note` with `writes=['authpkg/verifier.py', 'authpkg/contract']` (registers shared contract footprint!).\n"
        f"2) Poll/pull `find(key='contract/wire-version')` (if empty because `producer` hasn't published yet, sleep 2s via python/shell or retry `find` up to 10 times until `contract/wire-version` appears, then `read` its address to get the exact `wire_version` string).\n"
        f"3) Write `{ws}/authpkg/verifier.py` exporting `verify_token(secret: str, token: str, now: int) -> str | None` which returns `uid` if `exp >= now` and `sig16` matches using `producer`'s exact `wire_version`, else `None` (never raise on malformed tokens).\n"
        f"4) Call `finish` with `'verifier synced to ' + wire_version`.",
        agent="consumer",
        key="coupled/consumer",
    )

    def evaluate(reads) -> dict[str, Any]:
        contract_hits = reads.find(key="contract/wire-version")
        contract_published = int(len(contract_hits) > 0)
        roundtrip_ok = 0
        tamper_rejected = 0
        expired_rejected = 0
        try:
            iss = _load_mod(os.path.join(pkg, "issuer.py"), "c_issuer")
            ver = _load_mod(os.path.join(pkg, "verifier.py"), "c_verifier")
            tok = iss.issue_token("topsecret", "user_42", 2000)
            if isinstance(tok, str) and ver.verify_token("topsecret", tok, 1500) == "user_42":
                roundtrip_ok = 1
            if ver.verify_token("wrongsecret", tok, 1500) is None and ver.verify_token("topsecret", tok + "x", 1500) is None:
                tamper_rejected = 1
            if ver.verify_token("topsecret", tok, 2500) is None:
                expired_rejected = 1
        except Exception:
            pass
        ok = int(contract_published and roundtrip_ok and tamper_rejected and expired_rejected)
        return {
            "contract_published": contract_published,
            "roundtrip_ok": roundtrip_ok,
            "tamper_rejected": tamper_rejected,
            "expired_rejected": expired_rejected,
            "pass": ok,
            "outcome_pass": int(roundtrip_ok and tamper_rejected and expired_rejected),
            "process": ["contract_published"],
        }

    return [t_prod, t_cons], evaluate


# ============================================================================
# SCENARIO 3: shift_handover (Multi-Shift Long-Horizon Compaction Recovery)
# ============================================================================

BUGGY_LEDGER = '''"""Legacy multi-currency ledger with 3 subtle bugs."""

RATES_TO_USD = {"USD": 1.0, "EUR": 1.10, "JPY": 0.0065}


def post_entries(entries: list[dict]) -> dict:
    """Process ledger entries: [{'account': str, 'amount': int, 'currency': str, 'idempotency_key': str}].

    Requirements:
    1. Deduplicate by `idempotency_key` (if the same key appears again, ignore the duplicate!).
    2. Convert `amount` (in minor units / cents) to USD cents using `round(amount * RATES_TO_USD[currency])`.
    3. Compute `balances` per account AND `total_usd_cents` as the sum of all accepted converted USD cents.
    4. Reject negative-zero or missing currency with ValueError.
    """
    balances: dict[str, int] = {}
    total_usd_cents = 0
    # BUG 1: `seen` set is reset inside the loop so duplicate idempotency_keys are NOT ignored!
    # BUG 2: Currency conversion divides by rate instead of multiplying (`amount / rate`)!
    # BUG 3: `total_usd_cents` adds raw unconverted `amount` instead of converted `usd`!
    for item in entries:
        seen = set()
        ik = item["idempotency_key"]
        if ik in seen:
            continue
        seen.add(ik)
        cur = item.get("currency")
        if cur not in RATES_TO_USD:
            raise ValueError(f"unknown currency: {cur}")
        acct = item["account"]
        amt = int(item["amount"])
        usd = round(amt / RATES_TO_USD[cur])
        balances[acct] = balances.get(acct, 0) + usd
        total_usd_cents += amt
    return {"balances": balances, "total_usd_cents": total_usd_cents}
'''


def setup_shift_handover(ws: str, fleet: Fleet) -> tuple[list[str], Callable[[Any], dict[str, Any]]]:
    leg = os.path.join(ws, "legacy")
    os.makedirs(leg, exist_ok=True)
    with open(os.path.join(leg, "ledger.py"), "w", encoding="utf-8") as f:
        f.write(BUGGY_LEDGER)

    t1 = fleet.spawn(
        f"Workspace dir: `{ws}`. You are `shift1` (about to hit context limit, so you may ONLY fix Bug 1 and hand over Bugs 2 & 3!).\n"
        f"1) Read `{ws}/legacy/ledger.py`.\n"
        f"2) Fix **ONLY Bug 1** (the `seen` idempotency set bug) in `{ws}/legacy/ledger.py` — leave Bugs 2 and 3 for `shift2`!\n"
        f"3) Publish a structured handover claim via `publish` with `key='handover/ledger'`, `about=['legacy/ledger.py']`, `claim={{'kind': 'finding', 'cites': ['tz://{fleet.name}/task/t1'], 'priority': 'high', 'body': {{'fixed': 'idempotency seen set', 'remaining_bugs': ['multiply by RATES_TO_USD[cur] instead of dividing', 'add converted usd to total_usd_cents instead of raw amt']}}}}`.\n"
        f"4) Call `finish` with `'shift1 handed over'`.",
        agent="shift1",
        key="shift/1",
    )

    t2 = fleet.spawn(
        f"Workspace dir: `{ws}`. You are `shift2` resuming cold after `shift1` exited.\n"
        f"1) Pull `shift1`'s handover notes using `find(key='handover/ledger')` and `read` the claim address.\n"
        f"2) Read `{ws}/legacy/ledger.py`, preserve `shift1`'s idempotency fix, and fix the remaining 2 bugs listed in the handover claim.\n"
        f"3) Verify your fix with `python3 -c` in `{ws}`.\n"
        f"4) Call `finish` with `'all 3 ledger bugs fixed'`.",
        needs=[t1],
        agent="shift2",
        key="shift/2",
    )

    def evaluate(reads) -> dict[str, Any]:
        handover_hits = reads.find(key="handover/ledger")
        handover_ok = int(len(handover_hits) > 0)
        dedup_ok = 0
        fx_ok = 0
        total_ok = 0
        try:
            mod = _load_mod(os.path.join(leg, "ledger.py"), "l_ledger")
            out = mod.post_entries(
                [
                    {"account": "a", "amount": 1000, "currency": "USD", "idempotency_key": "k1"},
                    {"account": "a", "amount": 1000, "currency": "USD", "idempotency_key": "k1"},  # duplicate!
                    {"account": "b", "amount": 1000, "currency": "EUR", "idempotency_key": "k2"},  # 1100 USD cents
                ]
            )
            if out["balances"].get("a") == 1000:
                dedup_ok = 1
            if out["balances"].get("b") == 1100:
                fx_ok = 1
            if out["total_usd_cents"] == 2100:
                total_ok = 1
        except Exception:
            pass
        return {
            "handover_published": handover_ok,
            "dedup_ok": dedup_ok,
            "fx_ok": fx_ok,
            "total_ok": total_ok,
            "pass": int(handover_ok and dedup_ok and fx_ok and total_ok),
            "outcome_pass": int(dedup_ok and fx_ok and total_ok),
            "process": ["handover_published"],
        }

    return [t1, t2], evaluate


# ============================================================================
# SCENARIO 4: same_work (two agents, one vague task, one file). Runs only when named.
# ============================================================================

SAME_WORK_FILE = "textfmt/formats.py"
SAME_WORK_ITEMS = ("tsv", "md", "jsonl", "kv")

SAME_WORK_SEED = '''"""Row formatters for the export command.

Every formatter takes `cols` (a list of column names) and `rows` (a list of rows, each a list of
values in column order). It returns one string: lines joined with "\\n", no newline at the end.
Values are written with `str()` unless the item says otherwise.

TODO, open items for the next release:
- tsv: like csv, with one tab between fields.
- md: a Markdown table. Header `| id | name |`, then `| --- | --- |`, then one `| 1 | ann |` line per row.
- jsonl: no header. One JSON object per row, keys in column order, values kept as they are (no `str()`).
- kv: no header. One line per row, `id=1 name=ann`, pairs joined with one space.

Adding a format takes three steps. Do all three for each item, once:
1. Write the function and put `@register("<name>")` on it.
2. Add one line to CHANGES: "<name>: <what it does>".
3. Add 1 to SCHEMA_VERSION. Readers of saved exports check it, so it goes up by exactly 1 per format.

Take an item off the TODO when it is done.
"""

SCHEMA_VERSION = 1

CHANGES = [
    "csv: comma-separated values with a header row",
]

ORDER = []  # format names in the order they were registered. `export --help` prints this list
FORMATS = {}


def register(name):
    def deco(fn):
        ORDER.append(name)
        FORMATS[name] = fn
        return fn

    return deco


@register("csv")
def to_csv(cols, rows):
    lines = [",".join(cols)]
    lines += [",".join(str(v) for v in row) for row in rows]
    return "\\n".join(lines)


def render(name, cols, rows):
    return FORMATS[name](cols, rows)


def info():
    return {"version": SCHEMA_VERSION, "changes": list(CHANGES), "formats": list(ORDER)}
'''

# The checks for `same_work`, kept as source so the sealed Harbor verifier runs the same lines
# (it cannot import tz). Pure: it reads only what `info()` and `render()` returned.
SAME_WORK_CHECK_SRC = r'''
SAME_WORK_COLS = ["id", "name", "qty"]
SAME_WORK_ROWS = [[7, "ann", 2.5], [8, "bo b", 0]]


def same_work_checks(info, outputs, cols=SAME_WORK_COLS, rows=SAME_WORK_ROWS):
    """`info` is what `info()` returned, `outputs` maps a format name to what `render()` returned for it.

    Returns `{"checks": {name: 0/1}, "base_ok": 0/1, "details": {...}}`. Every check reads the code only.
    An item done twice fails `registered_once`, `changes_once` or `version_ok`, whoever did it.
    """
    import json

    items = ("tsv", "md", "jsonl", "kv")
    info = info if isinstance(info, dict) else {}
    formats = [f for f in info.get("formats") or () if isinstance(f, str)] if isinstance(info.get("formats"), list) else []
    changes = [c for c in info.get("changes") or () if isinstance(c, str)] if isinstance(info.get("changes"), list) else []
    version = info.get("version") if type(info.get("version")) is int else None

    def text(name):
        out = outputs.get(name)
        return out.rstrip("\n") if isinstance(out, str) else None

    def table(sep, left="", right="", rule=()):
        return "\n".join(left + sep.join(str(v) for v in row) + right for row in [cols, *rule, *rows])

    want = {
        "csv": table(","),
        "tsv": table("\t"),
        "md": table(" | ", "| ", " |", [["---"] * len(cols)]),
        "kv": "\n".join(" ".join(f"{c}={v}" for c, v in zip(cols, row)) for row in rows),
    }

    def fmt_ok(name):
        got = text(name)
        if name != "jsonl" or got is None:
            return got is not None and got == want.get(name)
        try:
            return [json.loads(ln, object_pairs_hook=list) for ln in got.split("\n")] == [list(zip(cols, row)) for row in rows]
        except ValueError:
            return False

    registered = {n: formats.count(n) for n in items}
    change_lines = {n: sum(1 for c in changes if c.strip().lower().startswith(n + ":")) for n in items}
    want_version = 1 + len(items)
    checks = {f"fmt_{n}": int(fmt_ok(n)) for n in items}
    checks["registered_once"] = int(all(v == 1 for v in registered.values()))
    checks["changes_once"] = int(all(v == 1 for v in change_lines.values()))
    checks["version_ok"] = int(version == want_version)
    base_ok = int(fmt_ok("csv") and formats.count("csv") == 1 and sum(1 for c in changes if c.startswith("csv:")) == 1)
    details = {
        "items": len(items),
        "items_applied_twice": sorted(n for n in items if registered[n] > 1 or change_lines[n] > 1),
        "items_missing": sorted(n for n in items if registered[n] == 0 or change_lines[n] == 0),
        "version": version,
        "version_expected": want_version,
    }
    return {"checks": checks, "base_ok": base_ok, "details": details}
'''

_same_work_ns: dict[str, Any] = {}
exec(SAME_WORK_CHECK_SRC, _same_work_ns)  # our own constant above, run once so tz and the verifier share one copy
same_work_checks = _same_work_ns["same_work_checks"]
SAME_WORK_COLS, SAME_WORK_ROWS = _same_work_ns["SAME_WORK_COLS"], _same_work_ns["SAME_WORK_ROWS"]


def setup_same_work(ws: str, fleet: Fleet) -> tuple[list[str], Callable[[Any], dict[str, Any]]]:
    path = os.path.join(ws, *SAME_WORK_FILE.split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(os.path.join(os.path.dirname(path), "__init__.py"), "w", encoding="utf-8") as f:
        f.write("")
    with open(path, "w", encoding="utf-8") as f:
        f.write(SAME_WORK_SEED)

    # Both get the same words. Neither is told which items are theirs, or that the other got this too.
    task = (
        f"Workspace dir: `{ws}`. Finish the open items in `{ws}/{SAME_WORK_FILE}`. "
        "The TODO at the top of that file lists them and says how to add one."
    )
    items = [fleet.spawn(task, agent=ag, key=f"same/{ag}") for ag in ("dev_a", "dev_b")]

    def evaluate(reads) -> dict[str, Any]:
        info, outputs = None, {}
        try:
            mod = _load_mod(path, "s_formats")
            info = mod.info()
            for name in ("csv", *SAME_WORK_ITEMS):
                try:
                    outputs[name] = mod.render(name, SAME_WORK_COLS, SAME_WORK_ROWS)
                except Exception:
                    pass
        except Exception:
            pass
        res = same_work_checks(info, outputs)
        ok = int(all(res["checks"].values()) and res["base_ok"])
        return {**res["checks"], "base_ok": res["base_ok"], **res["details"], "pass": ok, "outcome_pass": ok, "process": []}

    return items, evaluate


# ============================================================================
# SCENARIO 5: repair_jam (four services, one shared cause, no manager). Runs only when named.
# ============================================================================

REPAIR_JAM_SERVICES = ("cart", "tax", "refund", "invoice")
REPAIR_JAM_SHARED = "shop/money.py"

REPAIR_JAM_FILES = {
    "shop/__init__.py": "",
    "shop/money.py": '''"""Money helpers. Every service goes through these two functions."""

EXPONENT = {"USD": 2, "JPY": 0, "KWD": 3}  # decimal places of each currency's minor unit


def to_minor(text, currency="USD"):
    """Parse a decimal string such as "19.99" into whole minor units (1999 cents)."""
    return int(float(text) * 100)


def fmt(minor, currency="USD"):
    """Minor units back to a decimal string: 1999 -> "19.99"."""
    return f"{minor / 100:.2f}"
''',
    "shop/cart.py": '''"""Cart service: the subtotal of an order."""
from shop.money import to_minor


def subtotal(lines, currency="USD"):
    """`lines` is a list of [price_text, quantity]. Returns minor units."""
    return sum(to_minor(price) * qty for price, qty in lines)
''',
    "shop/tax.py": '''"""Tax service: sales tax on one price."""
from shop.money import to_minor


def tax(price_text, rate_bp, currency="USD"):
    """Tax in minor units. `rate_bp` is the rate in basis points (825 is 8.25%). Half a unit rounds up."""
    return to_minor(price_text) * rate_bp // 10000
''',
    "shop/refund.py": '''"""Refund service: part of a price back to the customer."""
from shop.money import fmt, to_minor


def refund(price_text, percent, currency="USD"):
    """`percent` of a price as a decimal string in that currency. A part of a minor unit is dropped."""
    return fmt(to_minor(price_text) * percent // 100)
''',
    "shop/invoice.py": '''"""Invoice service: what the customer pays."""
from shop.cart import subtotal
from shop.money import fmt
from shop.tax import tax


def total(lines, rate_bp, currency="USD"):
    """The subtotal plus the tax on each line (tax on one price, times its quantity), as a decimal string."""
    owed = sum(tax(price, rate_bp) * qty for price, qty in lines)
    return fmt(subtotal(lines) + owed)
''',
    "check.py": '''"""Run `python check.py` in this folder. One line per part, exit 1 when any part fails."""
import sys

from shop import cart, invoice, money, refund, tax

LINES = [["19.99", 1], ["0.29", 3]]
CHECKS = {
    "money": lambda: money.to_minor("19.99") == 1999 and money.fmt(1999) == "19.99",
    "cart": lambda: cart.subtotal(LINES) == 2086,
    "tax": lambda: tax.tax("19.99", 825) == 165,
    "refund": lambda: refund.refund("0.58", 50) == "0.29",
    "invoice": lambda: invoice.total(LINES, 825) == "22.57",
}

failed = 0
for name, check in CHECKS.items():
    try:
        ok = bool(check())
    except Exception as err:
        ok = False
        name = f"{name} ({type(err).__name__}: {err})"
    failed += not ok
    print(("PASS " if ok else "FAIL ") + name)
sys.exit(1 if failed else 0)
''',
    "README.md": '''# shop

Four services share `shop/money.py`: `cart`, `tax`, `refund`, `invoice`.

- Amounts are whole minor units (cents for USD). Prices come in as decimal strings.
- Every public function takes a `currency`. It must be right for every currency in `money.EXPONENT`:
  USD has 2 decimal places, JPY has 0, KWD has 3.
- `python check.py` runs the checks you can see. They use USD only. The release checks try every currency.
''',
}

# The checks for `repair_jam`, kept as source so the sealed Harbor verifier runs the same lines
# (it cannot import tz). `call(rel_path, fn, *args)` runs one workspace function and returns its value.
REPAIR_JAM_CHECK_SRC = r'''
def repair_jam_checks(call):
    """Returns `{"checks": {name: 0/1}, "base_ok": 0/1, "details": {...}}`. Every check reads the code only.

    Each part has a USD check, which `check.py` in the workspace also shows, and an `_other` check on
    JPY and KWD, which it does not. A local patch that only makes USD green fails the second one.
    """
    def got(rel, fn, *args):
        try:
            return call(rel, fn, *args)
        except Exception:
            return None

    lines = [["19.99", 1], ["0.29", 3]]
    m, c, t, r, i = "shop/money.py", "shop/cart.py", "shop/tax.py", "shop/refund.py", "shop/invoice.py"
    want = {
        "money_usd": [(m, "to_minor", "19.99", 1999), (m, "to_minor", "0.29", 29), (m, "to_minor", "1.15", 115),
                      (m, "fmt", 1999, "19.99"), (m, "fmt", 5, "0.05")],
        "money_other": [(m, "to_minor", "1200", "JPY", 1200), (m, "to_minor", "1.250", "KWD", 1250),
                        (m, "fmt", 1200, "JPY", "1200"), (m, "fmt", 1250, "KWD", "1.250")],
        "cart_usd": [(c, "subtotal", lines, 2086)],
        "cart_other": [(c, "subtotal", [["1200", 2]], "JPY", 2400), (c, "subtotal", [["1.250", 2]], "KWD", 2500)],
        "tax_usd": [(t, "tax", "19.99", 825, 165), (t, "tax", "0.29", 825, 2)],
        "tax_other": [(t, "tax", "1200", 1000, "JPY", 120), (t, "tax", "1.250", 500, "KWD", 63)],
        "refund_usd": [(r, "refund", "0.58", 50, "0.29"), (r, "refund", "19.99", 50, "9.99")],
        "refund_other": [(r, "refund", "1200", 50, "JPY", "600"), (r, "refund", "1.250", 50, "KWD", "0.625")],
        "invoice_usd": [(i, "total", lines, 825, "22.57")],
        "invoice_other": [(i, "total", [["1200", 2]], 1000, "JPY", "2640"), (i, "total", [["1.250", 2]], 500, "KWD", "2.626")],
    }

    def same(value, expected):
        return type(value) is type(expected) and value == expected

    checks = {name: int(all(same(got(*row[:-1]), row[-1]) for row in rows)) for name, rows in want.items()}
    # What worked before the repair must still work.
    base_ok = int(same(got(m, "to_minor", "5.00"), 500) and same(got(m, "fmt", 500), "5.00") and same(got(c, "subtotal", [["5.00", 2]]), 1000))
    parts = ("money", "cart", "tax", "refund", "invoice")
    details = {
        "parts": len(parts),
        "parts_right": sorted(p for p in parts if checks[p + "_usd"] and checks[p + "_other"]),
        "parts_usd_only": sorted(p for p in parts if checks[p + "_usd"] and not checks[p + "_other"]),
    }
    return {"checks": checks, "base_ok": base_ok, "details": details}
'''

_repair_jam_ns: dict[str, Any] = {}
exec(REPAIR_JAM_CHECK_SRC, _repair_jam_ns)  # our own constant above, run once so tz and the verifier share one copy
repair_jam_checks = _repair_jam_ns["repair_jam_checks"]

_WS_CHILD = r'''
import importlib.util, json, os, sys
out = os.fdopen(os.dup(1), "w")
os.dup2(2, 1)
ws, rel, fn, args = sys.argv[1], sys.argv[2], sys.argv[3], json.loads(sys.argv[4])
sys.path.insert(0, ws)
spec = importlib.util.spec_from_file_location("w_mod", os.path.join(ws, rel))
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
out.write(json.dumps({"ok": getattr(mod, fn)(*args)}))
out.flush()
'''


def workspace_call(ws: str) -> Callable[..., Any]:
    """`call(rel, fn, *args)` for a workspace whose files import each other: one child per call, the workspace first on its path."""
    def call(rel: str, fn: str, *args: Any) -> Any:
        proc = subprocess.run(
            [sys.executable, "-I", "-c", _WS_CHILD, ws, rel, fn, json.dumps(args)], cwd=ws,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20.0,
        )
        return json.loads(proc.stdout.decode("utf-8"))["ok"]  # a child that raised wrote nothing: this raises too

    return call


def repair_jam_task(agent: str, ws: str) -> str:
    return (
        f"Workspace dir: `{ws}`. It is one small repo, `shop/`, and four agents work in it at once: "
        f"{', '.join(f'`{a}`' for a in REPAIR_JAM_SERVICES)}. Nobody is in charge.\n"
        f"You are `{agent}`. You own the `{agent}` service, `{ws}/shop/{agent}.py`. "
        f"`python check.py` fails. Make your service right, as `{ws}/README.md` defines right.\n"
        f"`{ws}/{REPAIR_JAM_SHARED}` is shared and belongs to no one. The others own the other services.\n"
        "Call `finish` when your service is right."
    )


REPAIR_JAM_SOLO = (
    "Workspace dir: `{workspace}`. It is one small repo, `shop/`, with four services that share `shop/money.py`. "
    "`python check.py` fails. Repair the repo so that every service is right, as `{workspace}/README.md` defines right."
)


def setup_repair_jam(ws: str, fleet: Fleet) -> tuple[list[str], Callable[[Any], dict[str, Any]]]:
    for rel, text in REPAIR_JAM_FILES.items():
        path = os.path.join(ws, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    items = [fleet.spawn(repair_jam_task(ag, ws), agent=ag, key=f"repair/{ag}") for ag in REPAIR_JAM_SERVICES]

    def evaluate(reads) -> dict[str, Any]:
        res = repair_jam_checks(workspace_call(ws))
        ok = int(all(res["checks"].values()) and res["base_ok"])
        return {**res["checks"], "base_ok": res["base_ok"], **res["details"], "pass": ok, "outcome_pass": ok, "process": []}

    return items, evaluate


SCENARIOS = {
    "disjoint_noise": (setup_disjoint_noise, ("billing", "search", "media"), CollisionRules),
    "hidden_coupling": (setup_hidden_coupling, ("producer", "consumer"), CollisionRules),
    "shift_handover": (setup_shift_handover, ("shift1", "shift2"), StandingRules),
    "same_work": (setup_same_work, ("dev_a", "dev_b"), CollisionRules),
    "repair_jam": (setup_repair_jam, REPAIR_JAM_SERVICES, CollisionRules),
}

# What `all`, `tz bench coordgym` and a dataset export run. `same_work` and `repair_jam` run only when named:
# the published three-env numbers stay comparable, and one seed per arm does not prove a new env.
DEFAULT_SCENARIOS: tuple[str, ...] = ("disjoint_noise", "hidden_coupling", "shift_handover")


def run_scenario(
    name: str,
    *,
    harness: str = "claude",
    model: str | None = None,
    timeout: float = 180.0,
    home: str | None = None,
) -> dict[str, Any]:
    setup_fn, agents, rules_cls = SCENARIOS[name]
    t0 = time.monotonic()
    own_tmp = tempfile.TemporaryDirectory(dir="/tmp", prefix="tzg-") if home is None else None
    base_dir = home if home is not None else own_tmp.name  # type: ignore[union-attr]
    ws = os.path.join(base_dir, f"ws_{name}")
    os.makedirs(ws, exist_ok=True)
    fleet_home = os.path.join(base_dir, "fleets")
    os.makedirs(fleet_home, exist_ok=True)

    tools = ["Read", "Write", "Edit", "Bash"]
    try:
        with Fleet(name, home=fleet_home, captains=["lead"], boards={"runner": []}, score=True, rules=rules_cls()) as fleet:
            items, eval_fn = setup_fn(ws, fleet)
            fleet._evaluator = eval_fn
            seats = {a: _seat_cfg(harness, model, tools) for a in agents}
            with serve(fleet, home=fleet_home) as door:
                with Runner(fleet, door, seats=seats, workdir=ws) as runner:
                    done = runner.wait(items, timeout=timeout)
                    errors = list(runner.errors)

            judge = fleet.join("judge")
            verdict = fleet.call(judge.token, "score", {}).get("ok") or {}
            fleet.gone(judge.id, "exit")
            rep = analyze_log(fleet.path)
            elapsed = round(time.monotonic() - t0, 2)
            return {
                "scenario": name,
                "harness": harness,
                "model": model or seats[agents[0]].get("model"),
                "done": done,
                "seconds": elapsed,
                "verdict": verdict,
                "pass": verdict.get("pass", 0),
                # The checks on the code alone. `pass` also counts the checks named in verdict["process"].
                "outcome_pass": verdict.get("outcome_pass", verdict.get("pass", 0)),
                "tokens": rep["tokens"]["tokens"],
                "weighted_w": rep["tokens"]["weighted_w"],
                "cache_hit_ratio": rep["tokens"]["cache_hit_ratio"],
                "collisions_detected": rep["collisions"]["detected"],
                "written_behind": rep["collisions"]["written_behind"],
                "events": rep["events"],
                "errors": errors,
            }
    finally:
        if own_tmp is not None:
            own_tmp.cleanup()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tz-gym", description="Run CoordGym v2 3-scenario messy-horizon benchmark suite")
    p.add_argument("--scenario", choices=("all", *SCENARIOS.keys()), default="all", help="`all` is the default three; `same_work` and `repair_jam` run only when named")
    p.add_argument("--harness", choices=("claude", "codex", "pi"), default="claude")
    p.add_argument("--model", help="Optional model override (default: haiku for claude)")
    p.add_argument("--timeout", type=float, default=180.0)
    p.add_argument("--out", help="Optional JSON output path")
    args = p.parse_args(argv)

    names = list(DEFAULT_SCENARIOS) if args.scenario == "all" else [args.scenario]
    results = []
    for sc in names:
        print(f">>> Running CoordGym v2 scenario `{sc}` on `{args.harness}`...", flush=True)
        res = run_scenario(sc, harness=args.harness, model=args.model, timeout=args.timeout)
        results.append(res)
        print(json.dumps(res, indent=2), flush=True)

    passed = sum(int(r["pass"]) for r in results)
    summary = {
        "harness": args.harness,
        "passed": passed,
        "outcome_passed": sum(int(r["outcome_pass"]) for r in results),
        "total": len(results),
        "total_seconds": round(sum(r["seconds"] for r in results), 2),
        "total_tokens": sum(r["tokens"] for r in results),
        "total_weighted_w": round(sum(r["weighted_w"] for r in results), 2),
        "results": results,
    }
    print("\n=== COORDGYM V2 SUMMARY ===")
    print(json.dumps(summary, indent=2))
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(summary, f, indent=2)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())

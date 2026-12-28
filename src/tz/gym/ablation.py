"""Matched-budget multi-arm ablation runner (`tz bench`).

Evaluates any Harbor or CoordGym task across five controlled arms at one equal token budget:
  1. `solo`: One `--no-mcp` session on a single workspace with the full instruction and the full budget.
  2. `native_subagents`: One `--no-mcp` root session with the harness's own subagent tools enabled.
  3. `blind_parallel`: Isolated per-agent worktrees with `--no-mcp` (no shared claims), 3-way merged.
  4. `plain_chat`: Isolated worktrees with `StandingRules` and free-text `send`/`recv` only, then merged.
  5. `tz_collision`: Full Thinkzero v2 (`CollisionRules` + keyed claims + write radar), then merged.

`plain_chat` and `tz_collision` publish `twists.json` live after agents start, never at t=0.

`all` means those five. Three more arms run only when named:
  6. `shared_blind`: The same parallel sessions in ONE shared git workspace. No worktrees, no merge, no tz.
  7. `pi_tz_ext`: `shared_blind` plus the Pi extension from `packages/pi-extension` and a scratch `TZ_HOME`.
     Pi harness only. The bench runs no `Runner` and opens no fleet. The `tz` CLI starts the repo fleet.
  8. `native_subagents_tz`: `native_subagents` plus a live scratch `tz` CLI fleet (`TZ_HOME` + `tz` on `PATH`)
     shared by the root session and every spawned subagent at the same total token budget.

`shared_blind` is the control for `pi_tz_ext`: the two differ only in tz. Agents reach tz through the
extension's hooks and the `tz` shell command. The tool list is the same as every other arm, so no MCP tool is on.

Every row has two scores. Compare arms on `outcome_pass` and `outcome_reward`: the checks on what the code does,
with tokens counted. `pass` and `reward` also count the process checks (a claim in the fleet log, listed under
`process_checks`) and the message and written-behind terms. An arm with no fleet fails a process check by design.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from typing import Any

from ..core import CollisionRules, Fleet, StandingRules
from ..core.types import SYSTEM_NAMES, FINAL_STATUSES
from ..daemon.server import serve
from ..integrations.harbor import (
    _safe_fleet_name,
    compute_reward_report,
    export_harbor_dataset,
    load_harbor_task,
    run_sealed_verifier,
    script_argv,
    seed_claim_fields,
    verdict_parts,
    verdict_process,
)
from ..runner import Runner
from ..runner.pool import _GUARD_CODE
from ..runner.harnesses import (
    _CODEX_OFF_ALWAYS,
    _PI_TOOL_MAP,
    _package_parent,
    allowed_tools,
    get_harness,
    make_scratch_home,
    normalize_tools,
    parse_tokens,
    session_env,
    total_tokens,
    verify_scratch_home,
)
from ..cli.log_report import W_CACHE_READ, W_CACHE_WRITE, W_INPUT, W_OUTPUT, analyze_log
from .scenarios import DEFAULT_SCENARIOS, SCENARIOS, _seat_cfg

ARMS: tuple[str, ...] = ("solo", "native_subagents", "blind_parallel", "plain_chat", "tz_collision")
# Run only when named. `all` stays the five arms above, so old runs do not change.
EXTRA_ARMS: tuple[str, ...] = ("shared_blind", "pi_tz_ext", "native_subagents_tz")
ALL_ARMS: tuple[str, ...] = ARMS + EXTRA_ARMS
SHARED_ARMS: frozenset[str] = frozenset(("shared_blind", "pi_tz_ext"))
NATIVE_SUBAGENT_ARMS: frozenset[str] = frozenset(("native_subagents", "native_subagents_tz"))
SINGLE_ARMS: frozenset[str] = frozenset(("solo", "native_subagents", "native_subagents_tz"))
BENCH_SEAT = "bench"  # the seat the bench itself uses on the scratch fleet of `pi_tz_ext`
PLAIN_CHAT_TOOLS: frozenset[str] = frozenset(("take", "send", "recv", "agents", "finish", "fail"))
WORK_TOOLS: list[str] = ["Read", "Write", "Edit", "Bash"]
_TOOL_ENV_KEYS: tuple[str, ...] = ("TZ_TOOL_PATH", "COORDGYM_TOOLS_DIR", "GOPATH", "GOCACHE")

BLIND_PROMPT = (
    "You are working standalone in an isolated git worktree (`--no-mcp`; no peer communication or shared claim tools exist).\n"
    "Complete ONLY your assigned module in the workspace path below, verify it locally with Python, and exit cleanly when done. "
    "Do not modify files owned by other engineers and do not ask for permission.\n\n"
)

PLAIN_CHAT_PROMPT = (
    "You are an agent in a multi-agent workspace with free-text chat ONLY (`take`, `send`, `recv`, `agents`, `finish` — "
    "no keyed claim board, no `find`/`read`, and no `note` write radar).\n"
    "1) Call `take` to claim your task.\n"
    "2) Use `agents` and `send` / `recv(wait=3)` free-text messages to align on any shared parameters with peers while editing ONLY your owned file(s) in your worktree.\n"
    "3) Mid-run standing updates arrive in the `news` field of later tool results and as `recv` messages. Apply them. You cannot `find` or `read` claims.\n"
    "4) Verify your module locally, call `finish` with your summary, check `recv` once to answer any open `ask`, and exit."
)

_SHARED_TAIL = (
    "Complete ONLY your assigned module in the workspace path below, verify it locally with Python, and exit cleanly when done. "
    "Do not modify files owned by other engineers and do not ask for permission.\n\n"
)

SHARED_BLIND_PROMPT = (
    "You are working in ONE git workspace that other engineers edit at the same time "
    "(no peer communication or shared claim tools exist).\n"
    + _SHARED_TAIL
)

# For a task with `same_prompt`: both shared-folder arms get these words and nothing else.
# The `pi_tz_ext` arm then differs only by what the extension itself puts in a tool result.
SHARED_SAME_PROMPT = (
    "You are working in ONE git workspace that other engineers edit at the same time.\n"
    "Do the task below in the workspace path below, verify it locally with Python, and exit cleanly when done. "
    "Do not ask for permission.\n\n"
)

PI_TZ_EXT_PROMPT = (
    "You are working in ONE git workspace that other engineers edit at the same time. The `tz` extension is on: "
    "it claims each file you edit, and a tool result or a blocked edit tells you when another engineer holds that file.\n"
    "`tz` is also a shell command, and it is the only way to reach the other engineers. Where the task names a fleet tool, run the command: "
    "`publish` under a key is `tz put <key> \"<value>\"`. `find` or `read` of a key is `tz get <key>`. "
    "If the key is not there yet, run `tz wait <key> --timeout 30`, then `tz get <key>` again. "
    "This fleet has no tasks: do not run `tz note`, `tz take` or `tz finish`.\n"
    + _SHARED_TAIL
)

SOLO_PROMPT = (
    "You are the sole engineer for the full task in one workspace (`--no-mcp`; no peer agents and no fleet tools).\n"
    "Implement the complete solution in this workspace, verify it locally, and exit when done.\n"
)

NATIVE_SUBAGENTS_PROMPT = (
    "You are the root session for the full task in one workspace. Thinkzero fleet tools are off (`--no-mcp`), "
    "but your native subagent tools are enabled.\n"
    "You may decompose the task and spawn native subagents and git worktrees. "
    "Integrate their work back into this workspace, verify the full task, and exit when it is done.\n"
)

NATIVE_SUBAGENTS_TZ_PROMPT = (
    "You are the root session for the full task in one workspace. Your native subagent tools are enabled, and so is the "
    "shared `tz` CLI: `tz` is on `PATH` for you and for every subagent you spawn.\n"
    "Every subagent inherits your tz name, and tz only warns when two different names claim the same file. "
    "So give each subagent its own short name and tell it to put `TZ_AGENT=<name>` in front of every `tz` command.\n"
    "Tell each subagent to run `tz brief` before it edits, to claim each file it will edit with `tz claim <path> \"<why>\"`, "
    "and, when that exits 3 because another subagent holds the file, to run `tz wait <path>` or take another file. "
    "A shared interface decision is published with `tz put contract/<topic> \"<spec>\" --about <file>` and read with `tz get <key>`. "
    "A finished file is released with `tz done <path> \"<summary>\"`. "
    "This fleet has no tasks: do not run `tz note`, `tz take` or `tz finish`.\n"
    "Integrate all changes in this workspace, verify the full task, and exit when it is done.\n"
)

TZ_COLLISION_PROMPT = (
    "You are an agent in a Thinkzero v2 fleet (`CollisionRules` + keyed claims + write-footprint radar).\n"
    "1) Call `take` to claim your task (standing rules arrive automatically in your brief; use `find` + `read` when needed).\n"
    "2) Declare your live write footprint with `note(text='...', writes=[...])` listing only the files you will edit. Edit only those files.\n"
    "3) If you decide a shared interface or contract a peer must use, solve and verify it first, then publish it at once: "
    "`publish(key='contract/<topic>', about=[...], claim={'kind': 'evidence', 'priority': 'high', 'body': {...}})` "
    "(use `key='contract/shared'` when the topic is unspecified).\n"
    "4) If you are waiting on a peer's contract or update, call `find(...)` first. If nothing is posted, block with `recv(wait=15)` "
    "(at most 3 waits), then `find` again and `read` the address. Never poll with a shell `sleep` loop. Use the published values exactly.\n"
    "5) Verify your module locally with Python, call `finish` with your summary, call `recv` once to answer any open `ask`, and exit."
)


def _repo_slug(task_dir: str | None) -> str:
    if not task_dir:
        return ""
    repo = ""
    path = os.path.join(task_dir, "task.toml")
    if os.path.isfile(path):
        try:
            with open(path, "rb") as fh:
                repo = str(tomllib.load(fh).get("repo") or "")
        except (OSError, tomllib.TOMLDecodeError):
            repo = ""
    slug = repo.rstrip("/").rsplit("/", 1)[-1]
    if slug.endswith(".git"):
        slug = slug[:-4]
    if slug and "://" not in slug:
        return slug.lower()
    return os.path.basename(os.path.abspath(task_dir)).split("__", 1)[0].lower()


def _detect_task_python(task_dir: str | None = None) -> str:
    """Prefer the task venv under `COORDGYM_TOOLS_DIR` when that Python imports pytest.

    Falls back to the first interpreter that imports numpy and scipy.
    """
    tools = os.environ.get("COORDGYM_TOOLS_DIR", "")
    slug = _repo_slug(task_dir)
    if tools and slug and os.path.isdir(tools):
        candidate = os.path.join(tools, "envs", f"py-{slug}", "bin", "python")
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            try:
                if subprocess.run([candidate, "-c", "import pytest"], capture_output=True, timeout=10).returncode == 0:
                    return candidate
            except (OSError, subprocess.SubprocessError):
                pass
    candidates = [
        os.environ.get("TZ_PYTHON", ""),
        shutil.which("python3") or "",
        "/opt/homebrew/bin/python3",
        sys.executable,
    ]
    for c in candidates:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            try:
                rc = subprocess.run([c, "-c", "import numpy, scipy"], capture_output=True, timeout=10).returncode
                if rc == 0:
                    return c
            except (OSError, subprocess.SubprocessError):
                pass
    return sys.executable


def _tool_env() -> dict[str, str]:
    """Forward host tool locations into agent subprocesses. Verifier env already inherits `os.environ`."""
    return {k: os.environ[k] for k in _TOOL_ENV_KEYS if os.environ.get(k)}


def _budget_line(budget: int | None, timeout: float | None) -> str:
    if budget is None or timeout is None:
        return ""
    shown = int(timeout) if timeout == int(timeout) else timeout
    return f"Equal token budget: {budget}. Time limit: {shown}s.\n"


def _arm_prompt(
    arm: str, py_bin: str, *, budget: int | None = None, timeout: float | None = None, same_prompt: bool = False,
) -> str:
    py_hint = f"Environment note: use `{py_bin}` (not bare `python3`) when running local Python checks.\n"
    if same_prompt and arm in SHARED_ARMS:
        return SHARED_SAME_PROMPT + py_hint + "\n"
    if arm == "blind_parallel":
        return BLIND_PROMPT + py_hint + "\n"
    if arm == "shared_blind":
        return SHARED_BLIND_PROMPT + py_hint + "\n"
    if arm == "pi_tz_ext":
        return PI_TZ_EXT_PROMPT + py_hint + "\n"
    if arm == "plain_chat":
        return PLAIN_CHAT_PROMPT + "\n" + py_hint
    if arm == "solo":
        return SOLO_PROMPT + _budget_line(budget, timeout) + py_hint + "\n"
    if arm == "native_subagents":
        return NATIVE_SUBAGENTS_PROMPT + _budget_line(budget, timeout) + py_hint + "\n"
    if arm == "native_subagents_tz":
        return NATIVE_SUBAGENTS_TZ_PROMPT + _budget_line(budget, timeout) + py_hint + "\n"
    return TZ_COLLISION_PROMPT + "\n" + py_hint


def _expected_calls(n_agents: int) -> int:
    """Rough tool-call budget used to place a twist (take, work, finish per agent)."""
    return max(8, max(1, n_agents) * 6)


def _twist_call_threshold(frac: float, n_agents: int) -> int:
    return max(2, int(frac * _expected_calls(n_agents)))


def _twist_fallback_s(frac: float, timeout: float) -> float:
    return min(float(timeout) * float(frac), max(3.0, float(timeout) * 0.25))


class _PlainChatFleet:
    """Door-facing proxy restricting MCP exposure to free-text `send`/`recv` chat (`StandingRules`)."""

    def __init__(self, fleet: Fleet) -> None:
        self._fleet = fleet

    def tools(self, token: str) -> list[dict[str, Any]]:
        return [t for t in self._fleet.tools(token) if t.get("name") in PLAIN_CHAT_TOOLS]

    def call(self, token: str, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        if name not in PLAIN_CHAT_TOOLS:
            return {"refused": f"tool {name!r} disabled in plain_chat arm (use send/recv only)"}
        return self._fleet.call(token, name, args or {})

    def __getattr__(self, attr: str) -> Any:
        return getattr(self._fleet, attr)


def _run_git(argv: list[str], cwd: str) -> tuple[int, str]:
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }
    p = subprocess.run(["git", *argv], cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    return p.returncode, (p.stdout + "\n" + p.stderr).strip()


def _init_base_git(ws_base: str, ws_seed: str | None) -> None:
    os.makedirs(ws_base, exist_ok=True)
    if ws_seed and os.path.isdir(ws_seed):
        shutil.copytree(
            ws_seed,
            ws_base,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("._*", ".DS_Store", ".git", "__pycache__", "*.pyc"),
        )
    gi = os.path.join(ws_base, ".gitignore")
    if not os.path.isfile(gi):
        with open(gi, "w", encoding="utf-8") as fh:
            fh.write("__pycache__/\n*.pyc\n.DS_Store\n._*\n")
    _run_git(["init", "-q"], ws_base)
    _run_git(["config", "user.email", "bench@tz.local"], ws_base)
    _run_git(["config", "user.name", "tz-bench"], ws_base)
    _run_git(["add", "-A"], ws_base)
    _run_git(["commit", "-q", "-m", "base", "--allow-empty"], ws_base)


def _extract_patch(ws_agent: str, patch_path: str, base_ref: str = "HEAD") -> bool:
    rc, message = _run_git(["add", "-A"], ws_agent)
    if rc:
        raise ValueError(f"could not stage worker changes: {message}")
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    p = subprocess.run(["git", "diff", "--cached", "--binary", base_ref], cwd=ws_agent, env=env, capture_output=True, timeout=60)
    if p.returncode:
        raise ValueError("could not extract worker patch")
    if not p.stdout.strip():
        return False
    with open(patch_path, "wb") as fh:
        fh.write(p.stdout)
    return True


def _merge_patches(ws_base: str, ws_merged: str, patches: list[tuple[str, str]]) -> tuple[int, list[str]]:
    shutil.copytree(ws_base, ws_merged)
    _run_git(["reset", "-q", "HEAD"], ws_merged)
    conflicts = 0
    conflict_notes: list[str] = []
    for ag, ppath in patches:
        rc, out = _run_git(["apply", "--3way", "--index", ppath], ws_merged)
        if rc != 0:
            conflicts += 1
            conflict_notes.append(f"{ag}: {out[:180]}")
            continue
        # Guard against conflict markers left by 3-way fallback
        for root, dirs, files in os.walk(ws_merged):
            dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
            for fn in files:
                full = os.path.join(root, fn)
                try:
                    with open(full, "rb") as fh:
                        if b"<<<<<<< " in fh.read(262_144):
                            conflicts += 1
                            conflict_notes.append(f"{ag}: conflict markers in {fn}")
                            break
                except OSError:
                    pass
    return conflicts, conflict_notes


def _build_no_mcp_command(
    harness: str,
    opts: dict[str, Any],
    *,
    session_dir: str,
    prompt: str,
    scratch_home: str | None,
    cwd: str,
    agent: str,
) -> tuple[list[str], dict[str, str]]:
    spec = get_harness(harness)
    native = bool(opts.get("native_subagents"))
    work = list(normalize_tools(opts.get("tools") or WORK_TOOLS))
    if harness == "claude" and native and "Agent" not in work:
        work.append("Agent")
    if harness == "codex":
        if not scratch_home:
            raise ValueError("codex requires a scratch_home with linked auth.json")
        argv = [
            str(opts.get("bin") or "codex"), "exec", "--json", "--ephemeral",
            "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check",
            "--sandbox", "workspace-write",
        ]
        disabled = tuple(flag for flag in _CODEX_OFF_ALWAYS if not (native and flag == "multi_agent"))
        for flag in disabled:
            argv += ["--disable", flag]
        argv += ["-m", str(opts.get("model") or "gpt-5.4"), "-c", 'approval_policy="never"', prompt]
        extra = {"CODEX_HOME": scratch_home, "HOME": scratch_home}
    elif harness == "pi":
        if not scratch_home:
            raise ValueError("pi requires a scratch_home with linked auth.json")
        pi_work = list(dict.fromkeys(_PI_TOOL_MAP.get(t.lower(), t.lower()) for t in work))
        argv = [
            str(opts.get("bin") or "pi"), "-p", "--mode", "json", "--no-session",
            "--no-extensions", *(["-e", "builtin:mcp", "-e", str(opts["pi_extension"])] if opts.get("pi_extension") else []),
            "--tools", ",".join(pi_work),
            "--no-skills", "--no-context-files", "--no-prompt-templates",
            "--agent-dir", scratch_home, "--model", str(opts.get("model") or "openai-codex/gpt-5.4"), prompt,
        ]
        extra = {"HOME": scratch_home, **({"TZ_CLAIM_SOLO": "0"} if opts.get("pi_extension") else {})}  # the arm as first measured: a held file is shared, not refused
    elif harness == "claude":
        joined = ",".join(work)
        argv = [
            str(opts.get("bin") or "claude"), "-p", prompt,
            "--output-format", "stream-json", "--verbose",
            "--model", str(opts.get("model") or "haiku"),
            "--mcp-config", '{"mcpServers":{}}', "--strict-mcp-config",
            "--setting-sources", "",
            "--tools", joined,
            "--allowedTools", joined,
            "--permission-mode", "dontAsk", "--disable-slash-commands", "--no-session-persistence", "--no-chrome",
        ]
        extra = {}
    elif harness == "script":
        cmd = list(opts["cmd"]) if opts.get("cmd") is not None else [sys.executable, "-c", "pass"]
        argv = [*cmd, "--no-mcp", *(["--native-subagents"] if native else [])]
        extra = {"HOME": scratch_home} if scratch_home else {}
    else:
        raise ValueError(f"unsupported harness: {harness!r}")
    forwarded = {"TZ_WORKSPACE": cwd, "TZ_AGENT": agent}
    for key, val in (opts.get("env") or {}).items():
        forwarded.setdefault(str(key), str(val))
    if native:
        forwarded.setdefault("TZ_ARM", "native_subagents")
    forwarded.update(_tool_env())
    extra.update(forwarded)
    return argv, session_env(os.environ, extra=extra, keep=spec.keep_env)


def _weighted_usage(usages: list[dict[str, int] | None]) -> dict[str, Any]:
    inp = cr = cw = out = tok = 0
    for u in usages:
        if not u:
            continue
        inp += int(u.get("input", 0))
        cr += int(u.get("cache_read", 0))
        cw += int(u.get("cache_write", 0))
        out += int(u.get("output", 0))
        tok += int(total_tokens(u) or 0)
    w = round(inp * W_INPUT + cw * W_CACHE_WRITE + cr * W_CACHE_READ + out * W_OUTPUT, 2)
    denom = inp + cr + cw
    cache_ratio = round(cr / denom, 4) if denom > 0 else 0.0
    return {"tokens": tok, "input": inp, "cache_read": cr, "cache_write": cw, "output": out, "weighted_w": w, "cache_hit_ratio": cache_ratio}


def _claude_line_kind(line: str) -> str:
    """'init' for the stream's system/init object, 'other' for any other non-system JSON object, else ''."""
    try:
        obj = json.loads(line)
    except ValueError:
        return ""
    if not isinstance(obj, dict):
        return ""
    if obj.get("type") == "system":
        return "init" if obj.get("subtype") == "init" else ""
    return "other" if obj.get("type") else ""


# The harness starts only once the guard knows its group. If the bench dies first, the pipe closes and it never starts.
_GATE = 'read -r _ && exec "$@" </dev/null'


def _run_blind_session(
    *,
    agent: str,
    harness: str,
    seat_opts: dict[str, Any],
    prompt: str,
    cwd: str,
    run_root: str,
    timeout: float,
    on_cap_stop: Any = None,
    register_proc: Any = None,
    kill_at: float | None = None,
) -> dict[str, Any]:
    """`kill_at` is the run's kill switch for a session with no Runner: SIGKILL at that second, with no warning."""
    spec = get_harness(harness)
    sdir = os.path.join(run_root, "sessions", agent)
    os.makedirs(sdir, mode=0o700, exist_ok=True)
    scratch: str | None = None
    real_home: str | None = None
    links: dict[str, str] = {}
    if spec.login_files:
        real_home = spec.real_home(seat_opts, os.environ)
        if not real_home:
            raise ValueError(f"{harness}: no real home configured")
        scratch = os.path.join(run_root, "homes", agent)
        links = make_scratch_home(real_home, scratch, spec.login_files)
        if seat_opts.get("pi_tz_ext"):
            seat_opts = {**seat_opts, "pi_extension": _install_pi_extension(scratch)}

    argv, env = _build_no_mcp_command(
        harness, seat_opts, session_dir=sdir, prompt=prompt, scratch_home=scratch, cwd=cwd, agent=agent,
    )
    out_path, err_path = os.path.join(sdir, "stdout.jsonl"), os.path.join(sdir, "stderr.log")
    t0 = time.monotonic()
    timed_out = False
    meter = seat_opts.get("pilot_meter")
    if meter:
        meter.observe(agent, b"")
    allowed = allowed_tools(seat_opts.get("tools") or WORK_TOOLS)
    if harness == "claude" and seat_opts.get("native_subagents"):
        allowed = allowed | {"Agent"}
    refused: list[str] = []
    if not shutil.which(argv[0], path=env.get("PATH")):  # _GATE would hide it as exit 127
        raise FileNotFoundError(f"{harness}: {argv[0]!r} is not on PATH")
    # The guard outlives a SIGKILLed bench: when our end of its pipe closes it kills every group we told it about.
    try:
        guard = subprocess.Popen(
            [sys.executable, "-I", "-c", _GUARD_CODE],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )
    except OSError:
        guard = None

    def say_guard(line: str) -> None:
        try:
            if guard is not None and guard.stdin:
                guard.stdin.write((line + "\n").encode())
                guard.stdin.flush()
        except (OSError, ValueError):
            pass

    with open(out_path, "wb") as fo, open(err_path, "wb") as fe:
        gate, opened = os.pipe()
        try:
            proc = subprocess.Popen(["/bin/sh", "-c", _GATE, "sh", *argv], stdin=gate, stdout=subprocess.PIPE, stderr=fe, cwd=cwd, env=env, start_new_session=True)
            say_guard(f"pg {proc.pid}")
            os.write(opened, b"\n")
        finally:
            os.close(gate)
            os.close(opened)
        if register_proc is not None:
            register_proc(agent, proc)
        killed: list[float] = []

        def kill_now() -> None:
            if proc.poll() is None:
                killed.append(round(time.monotonic() - t0, 3))
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass

        killer = threading.Timer(kill_at, kill_now) if kill_at is not None else None
        if killer is not None:
            killer.daemon = True
            killer.start()

        def observe_output():
            stopped_here = False
            seen_init = False
            with proc.stdout as stream:
                for line in stream:
                    fo.write(line)
                    fo.flush()
                    if stopped_here:
                        continue
                    fault = meter.observe(agent, line) if meter else None
                    if fault:
                        stopped_here = True
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            continue
                        if fault == "worker token cap exceeded" and getattr(meter, "cap_crossed_at", None) is not None and not getattr(meter, "integrity_fault", ""):
                            meter.record_cap_stop()
                            if on_cap_stop is not None:
                                on_cap_stop(agent)
                        continue
                    text, why = line.decode("utf-8", "replace"), None
                    try:
                        if spec.refuse_line:
                            why = spec.refuse_line(text, allowed)
                        if why is None and harness == "claude":
                            # An init line may lack apiKeySource, so only output that is not init, seen before any init, is refused.
                            kind = _claude_line_kind(text)
                            if kind == "init":
                                seen_init = True
                            elif kind == "other" and not seen_init:
                                why = "stopped: claude produced output before its init line, so its auth and tools were never checked"
                    except Exception:
                        why = None
                    if why:
                        stopped_here = True
                        refused.append(why)
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except OSError:
                            pass
        reader = threading.Thread(target=observe_output)
        reader.start()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                pass
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                proc.wait()
        finally:
            if killer is not None:
                killer.cancel()
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass

        reader.join()
        say_guard(f"done {proc.pid}")
        say_guard("bye")
        if guard is not None:
            try:
                guard.stdin.close()
                guard.wait(5.0)
            except (OSError, subprocess.TimeoutExpired):
                guard.kill()

    faults = [f"refused: {w}" for w in refused]
    faults += verify_scratch_home(scratch, links, real_home=real_home) if (scratch and links) else []
    with open(out_path, encoding="utf-8", errors="replace") as fh:
        usage = parse_tokens(harness, fh.read())
    if meter and proc.returncode and not timed_out:
        accounting = meter.receipt()
        sigkilled = proc.returncode == -signal.SIGKILL
        if sigkilled and accounting.get("budget_exhausted"):
            # Say it, in the pool runner's words: without this a capped run reads as a plain verifier failure,
            # and pilot.py already counts "<seat>: worker token cap exceeded" as a cap stop, not a fault.
            faults.append("worker token cap exceeded")
        elif not (sigkilled and accounting.get("cancelled_by_cap")):
            faults.append(f"harness exited with status {proc.returncode}")
    return {
        "agent": agent,
        "returncode": proc.returncode,
        "timed_out": timed_out,
        "seconds": round(time.monotonic() - t0, 3),
        "usage": usage,
        "faults": faults,
        "killed": killed[0] if killed else None,
    }


def _require_harness(arm: str, harness: str) -> None:
    if arm == "pi_tz_ext" and harness != "pi":
        raise ValueError(
            f"arm pi_tz_ext runs the tz Pi extension, so it needs --harness pi (got {harness!r}). "
            "With this harness use shared_blind or tz_collision"
        )


def _write_tz_wrapper(bin_dir: str) -> str:
    """Put a `tz` on the sessions' PATH that runs this checkout, not the `tz` the host has installed."""
    os.makedirs(bin_dir, mode=0o700, exist_ok=True)
    path = os.path.join(bin_dir, "tz")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(
            "#!/bin/sh\n"
            f"PYTHONPATH={shlex.quote(_package_parent())}${{PYTHONPATH:+:$PYTHONPATH}} "
            f'exec {shlex.quote(sys.executable)} -m tz "$@"\n'
        )
    os.chmod(path, 0o700)
    return path


def _tz_cli(tz_bin: str, args: list[str], *, cwd: str, tz_home: str, timeout: float = 20.0) -> tuple[int, str]:
    """Run the `tz` CLI in the shared workspace as the bench seat.

    The CLI starts the repo fleet. A repo fleet first opened from Python is marked program-started,
    and CLI claims on it exit 2, so the bench never opens this fleet itself.
    """
    env = session_env(os.environ, extra={"TZ_HOME": tz_home, "TZ_AGENT": BENCH_SEAT})
    try:
        p = subprocess.run(
            [tz_bin, *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 2, str(exc)
    return p.returncode, (p.stdout + "\n" + p.stderr).strip()


def _publish_args(row: dict[str, Any]) -> list[str]:
    """`tz publish` arguments for one seed or twist row."""
    f = seed_claim_fields(row)
    claim = f["claim"]
    args = ["publish", "--kind", claim["kind"], "--priority", claim["priority"]]
    for flag, values in (("--key", [f["key"]]), ("--board", [f["board"]]), ("--about", f["about"]), ("--cites", claim.get("cites") or ())):
        for value in values:
            if value:
                args += [flag, str(value)]
    body = claim["body"]
    return [*args, "--jsonl", "--", body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)]


def _install_pi_extension(agent_dir: str) -> str:
    """Install the Pi extension into a scratch agent dir with its own installer. Returns the file Pi loads."""
    installer = os.path.join(os.path.dirname(_package_parent()), "packages", "pi-extension", "bin", "install.js")
    if not os.path.isfile(installer):
        raise ValueError(f"pi_tz_ext needs the Pi extension installer at {installer}. Run tz bench from a clone of the repo")
    node = shutil.which("node")
    if not node:
        raise ValueError("pi_tz_ext needs node on PATH to install the Pi extension")
    # session_env drops TZ_FLEET and friends, so the installed file binds to the workspace's own repo fleet.
    p = subprocess.run(
        [node, installer, "--dir", agent_dir], env=session_env(os.environ), stdin=subprocess.DEVNULL,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
    )
    ext = os.path.join(agent_dir, "extensions", "tz.js")
    if p.returncode or not os.path.isfile(ext):
        raise ValueError(f"pi_tz_ext: the Pi extension installer failed ({p.returncode}): {(p.stdout + p.stderr).strip()[-300:]}")
    return ext


READ_SCOPE = "read:"  # the Pi extension's read interest in a.py is a lease on `read:a.py`


def _fleet_log_stats(log_path: str) -> dict[str, int]:
    """Count what agents did on the scratch fleet of `pi_tz_ext`, straight from its log.

    The Pi extension keeps read interest on the scope `read:<path>`. That is not a file claim, so it is counted
    apart: `read_interests` is first reads of a file. `read_overlaps` is leases on a read scope that met another
    holder, a first read or the mark an edit leaves. For readers that were told, use `read_conflicts_shown`.
    """
    out = {"file_claims": 0, "claim_overlaps": 0, "read_interests": 0, "read_overlaps": 0, "facts": 0, "msgs": 0}
    keys: set[str] = set()  # keys agents put that still hold a value. A second put of one key is not a second fact.
    with open(log_path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            kind, body = ev.get("kind"), ev.get("body") or {}
            if kind == "resource.tx" and body.get("op") == "acquire":
                if not str(body.get("scope") or "").startswith(READ_SCOPE):
                    out["file_claims"] += 1
                elif str(body.get("note") or "").startswith("pi read:"):  # not the mark an edit leaves there
                    out["read_interests"] += 1
            elif kind == "msg":
                out["msgs"] += 1
            elif kind == "claim" and ev.get("agent") != BENCH_SEAT:
                inner = body.get("body")
                if isinstance(inner, dict) and inner.get("observation") == "claim.overlap":
                    for warn in inner.get("warnings") or [{}]:
                        paths = warn.get("paths") if isinstance(warn, dict) and warn.get("paths") else [""]
                        out["read_overlaps" if all(str(p).startswith(READ_SCOPE) for p in paths) else "claim_overlaps"] += 1
                elif body.get("key") and not str(body["key"]).startswith(("claim/", "done/", "seat/")):  # a seat card is written by tz, not a fact the agent chose to publish
                    (keys.discard if inner is None else keys.add)(str(body["key"]))
    out["facts"] = len(keys)
    return out


def _tz_names(log_path: str) -> int:
    """How many tz names wrote to the scratch fleet, the bench's own seat left out."""
    names: set[str] = set()
    with open(log_path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if isinstance(ev, dict) and ev.get("agent") not in (None, "", BENCH_SEAT, *SYSTEM_NAMES):
                names.add(str(ev["agent"]))
    return len(names)


def claims_refused(log_path: str) -> int:
    """Claims the fleet refused, from its log: one `refuse` line per asker and grant in its way. Conflicts avoided."""
    n = 0
    with open(log_path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if '"refuse"' in line:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                n += int(ev.get("kind") == "resource.tx" and (ev.get("body") or {}).get("op") == "refuse")
    return n


def _lines(text: str) -> set[str]:
    return {ln.strip() for ln in text.splitlines() if ln.strip()}


def _pi_tool_calls(run_root: str, agent: str, tools: tuple[str, ...]) -> Any:
    """Each finished call of `tools` in one Pi session, in order: `(tool, args, text of the result, is_error)`."""
    pending: dict[Any, dict[str, Any]] = {}
    try:
        fh = open(os.path.join(run_root, "sessions", agent, "stdout.jsonl"), encoding="utf-8", errors="replace")
    except OSError:
        return
    with fh:
        for line in fh:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict) or ev.get("toolName") not in tools:
                continue
            if ev.get("type") == "tool_execution_start":
                pending[ev.get("toolCallId")] = ev.get("args") if isinstance(ev.get("args"), dict) else {}
            elif ev.get("type") == "tool_execution_end":
                result = ev.get("result") if isinstance(ev.get("result"), dict) else {}
                said = "\n".join(str(c.get("text") or "") for c in (result.get("content") or ()) if isinstance(c, dict))
                yield ev["toolName"], pending.pop(ev.get("toolCallId"), {}), said, bool(ev.get("isError"))


# What the Pi extension adds to a read when another agent is on the file. The second form is the text before the nudge got short.
_READ_TOLD = re.compile(r"^tz: \S+ is (?:reading|editing) |^tz conflict on ", re.M)


def _pi_edit_stats(run_root: str, agents: list[str], ws: str) -> dict[str, int]:
    """Read each Pi session's own event stream for what tz did to its edits and what the shared folder lost.

    A refused claim leaves one `refuse` line in the fleet log per grant in its way (`claims_refused`), however
    many edits it blocked, so blocked edits are counted here.
    `conflicts_shown` is edits whose result carried a conflict. `read_conflicts_shown` is reads that did, before any edit.
    `lost_edits` counts an agent whose last write to a file that two or more agents wrote is not all in the final file.
    """
    root = os.path.realpath(ws)
    blocked = shown = 0
    told = sum(bool(_READ_TOLD.search(said)) for ag in agents for _tool, _args, said, _err in _pi_tool_calls(run_root, ag, ("read",)))
    last: dict[str, dict[str, str]] = {}  # file -> agent -> the text of that agent's last good write
    for ag in agents:
        for tool, args, said, is_error in _pi_tool_calls(run_root, ag, ("edit", "write")):
            blocked += int("tz blocked this" in said)
            shown += int("tz conflict on" in said)
            if is_error or not isinstance(args.get("path"), str):
                continue
            rel = os.path.relpath(os.path.realpath(os.path.join(root, args["path"].removeprefix("@"))), root)
            edits = args.get("edits") if isinstance(args.get("edits"), list) else [args]
            wrote = args.get("content") if tool == "write" else "\n".join(
                str(e.get("newText") or "") for e in edits if isinstance(e, dict)
            )
            last.setdefault(rel, {})[ag] = str(wrote or "")
    shared = {rel: by for rel, by in last.items() if len(by) > 1}
    lost = 0
    for rel, by in shared.items():
        try:
            with open(os.path.join(root, rel), encoding="utf-8", errors="replace") as fh:
                final = _lines(fh.read())
        except OSError:
            final = set()
        lost += sum(1 for wrote in by.values() if not _lines(wrote) <= final)
    return {"blocked_edits": blocked, "conflicts_shown": shown, "read_conflicts_shown": told, "shared_files": len(shared), "lost_edits": lost}


def _run_shared_arm(
    *,
    arm: str,
    harness: str,
    spec: dict[str, Any],
    make_seat: Any,
    prefix: str,
    ws: str,
    tmp: str,
    timeout: float,
) -> dict[str, Any]:
    """`shared_blind` and `pi_tz_ext`: every agent session in ONE git workspace. No worktrees, no merge.

    Sessions run in parallel. A task with `needs` runs them in order, as `blind_parallel` does.
    """
    is_ext = arm == "pi_tz_ext"
    run_root = os.path.join(tmp, "shared_runner")
    tz_home = os.path.join(tmp, "tz_home")
    for path in (run_root, tz_home):
        os.makedirs(path, mode=0o700, exist_ok=True)
    errors: list[str] = []
    injected: list[str] = []
    timers: list[threading.Timer] = []
    # `shared_blind` gets the scratch TZ_HOME too: a stray `tz` call from a session lands there and is seen.
    seat_env = {"TZ_HOME": tz_home}
    tz_bin = ""

    def publish(row: dict[str, Any], done: list[str] | None = None) -> None:
        rc, out = _tz_cli(tz_bin, _publish_args(row), cwd=ws, tz_home=tz_home)
        if rc:
            errors.append(f"{BENCH_SEAT}: tz publish failed ({rc}): {out[-200:]}")
        elif done is not None:
            done.append(str(row.get("key") or ""))

    if is_ext:
        tz_bin = _write_tz_wrapper(os.path.join(run_root, "bin"))
        seat_env.update(TZ_BIN=tz_bin, PATH=os.path.dirname(tz_bin) + os.pathsep + os.environ.get("PATH", ""))
        # Start the fleet from here, before any session: a daemon started inside a session's process group
        # would die with that session. 1 is "nothing new".
        rc, out = _tz_cli(tz_bin, ["brief"], cwd=ws, tz_home=tz_home)
        if rc not in (0, 1):
            raise ValueError(f"pi_tz_ext: the tz CLI could not start the repo fleet in {ws} ({rc}): {out[-300:]}")
        for row in spec["seed_claims"]:
            publish(row)
        for twist in spec["twists"]:
            # No fleet object here, so no call count: twists go out on the clock only.
            delay = _twist_fallback_s(float(twist.get("trigger_at_call_fraction") or 0.30), timeout)
            timer = threading.Timer(delay, publish, args=(twist, injected))
            timer.daemon = True
            timer.start()
            timers.append(timer)

    def run_one(ag: str) -> dict[str, Any]:
        cfg = make_seat(ws, ag)
        cfg["env"].update(seat_env)
        if is_ext:
            cfg["pi_tz_ext"] = True
            # The extension's default intent is the first prompt line. Here that is the arm text, the same
            # for every agent, so peers are shown the first line of this agent's own task instead.
            task_line = (spec["raw_agents"][ag].replace("{workspace}", ".").strip().splitlines() or [ag])[0]
            cfg["env"]["TZ_CLAIM_INTENT"] = f"{ag}: {task_line}"[:120]
        rendered = spec["raw_agents"][ag].replace("{workspace}", ws).replace("{fleet}", "none")
        try:
            return _run_blind_session(
                agent=ag, harness=harness, seat_opts=cfg, prompt=prefix + rendered, cwd=ws, run_root=run_root, timeout=timeout,
            )
        except Exception as exc:
            return {"agent": ag, "returncode": 1, "timed_out": False, "seconds": 0.0, "usage": None, "faults": [str(exc)]}

    results: dict[str, dict[str, Any]] = {}
    try:
        if spec["needs"]:
            for ag in spec["agent_order"]:
                results[ag] = run_one(ag)
        else:
            threads = [threading.Thread(target=lambda a=ag: results.__setitem__(a, run_one(a)), daemon=True) for ag in spec["agent_order"]]
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=timeout + 15.0)
    finally:
        for timer in timers:
            timer.cancel()
        if is_ext:  # never leave a daemon behind on a home that is about to be deleted
            _tz_cli(tz_bin, ["stop"], cwd=ws, tz_home=tz_home)

    stats: dict[str, int] = {}
    log_path: str | None = None
    logs = sorted(str(p) for p in pathlib.Path(tz_home).glob("*/log.jsonl"))
    if is_ext:
        if len(logs) == 1:
            log_fd, log_path = tempfile.mkstemp(prefix="fleet-log-", suffix=".jsonl", dir=tmp)
            os.close(log_fd)
            shutil.copy2(logs[0], log_path)
            stats.update(_fleet_log_stats(log_path))
        else:
            errors.append(f"{BENCH_SEAT}: expected one fleet log under the scratch TZ_HOME, found {len(logs)}")
    elif logs:
        errors.append(f"{BENCH_SEAT}: a shared_blind session called tz, so this control run is not clean")
    items_by_agent = tried_by_agent = None
    if harness == "pi":
        stats.update(_pi_edit_stats(run_root, list(spec["agent_order"]), ws))
        if markers := work_markers(spec["meta"]):
            items_by_agent, tried_by_agent = pi_items_by_agent(run_root, list(spec["agent_order"]), markers)
    return {
        "results": results, "errors": errors, "log_path": log_path, "stats": stats,
        "twists_injected": len(injected), "items_by_agent": items_by_agent, "tried_by_agent": tried_by_agent,
    }


def work_markers(meta: dict[str, Any]) -> dict[str, re.Pattern[str]]:
    """The `[work_items]` table of a task: item name -> the pattern that marks that item in an edit."""
    items = meta.get("work_items")
    return {str(k): re.compile(str(v)) for k, v in items.items()} if isinstance(items, dict) else {}


def marked_items(markers: dict[str, re.Pattern[str]], text: str, *, line_start: bool = False) -> set[str]:
    """Names of the work items whose marker is in `text`. `line_start` wants it first on a line, as in a file
    a shell command writes, and not in the middle of a `grep`. A leading `@` is let through."""
    if line_start:
        return {n for n, pat in markers.items() if re.search(r"(?m)^[ \t@]*(?:" + pat.pattern + ")", text)}
    return {n for n, pat in markers.items() if pat.search(text)}


def patch_items(patch_text: str, markers: dict[str, re.Pattern[str]]) -> list[str]:
    """The work items one agent's patch adds: markers on its `+` lines."""
    added = "\n".join(ln[1:] for ln in patch_text.splitlines() if ln.startswith("+") and not ln.startswith("+++"))
    return sorted(marked_items(markers, added))


def session_items(calls: Any, markers: dict[str, re.Pattern[str]], *, tried: bool = False) -> list[str]:
    """The work items one agent added in a shared folder, from its finished tool calls in order.

    An item counts when an edit puts its marker in, or when a whole-file write or a shell command holds a
    marker this agent had not yet seen in a read, a shell result or a write of its own. A refused or failed
    call counts for nothing, unless `tried`: then it counts too, because the agent still wrote the item out.
    """
    seen: set[str] = set()
    did: set[str] = set()
    for tool, args, said, is_error in calls:
        failed = is_error or "tz blocked this" in said
        if failed and not tried:
            continue
        if tool == "read":
            seen |= set() if failed else marked_items(markers, said)
        elif tool == "bash":
            new = marked_items(markers, str(args.get("command") or ""), line_start=True) - seen
            did |= new
            seen |= new | (set() if failed else marked_items(markers, said))
        elif tool == "write":
            now = marked_items(markers, str(args.get("content") or ""))
            did |= now - seen
            seen |= now
        elif tool == "edit":
            for e in args.get("edits") if isinstance(args.get("edits"), list) else [args]:
                if isinstance(e, dict):
                    new = marked_items(markers, str(e.get("newText") or "")) - marked_items(markers, str(e.get("oldText") or ""))
                    did |= new
                    seen |= new
    return sorted(did)


def done_twice(by_agent: dict[str, list[str]] | None) -> int | None:
    """How many work items more than one agent did. `None` when nobody could count them."""
    if by_agent is None:
        return None
    names = [n for items in by_agent.values() for n in set(items)]
    return sum(1 for n in set(names) if names.count(n) > 1)


def pi_items_by_agent(run_root: str, agents: list[str], markers: dict[str, re.Pattern[str]]) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """`(landed, tried)` per agent from the Pi event streams under `run_root/sessions/<agent>/stdout.jsonl`."""
    tools = ("read", "bash", "edit", "write")
    return (
        {ag: session_items(_pi_tool_calls(run_root, ag, tools), markers) for ag in agents},
        {ag: session_items(_pi_tool_calls(run_root, ag, tools), markers, tried=True) for ag in agents},
    )


def _patch_items_by_agent(patches: list[tuple[str, str]], agents: list[str], markers: dict[str, re.Pattern[str]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {ag: [] for ag in agents}
    for ag, ppath in patches:
        out[ag] = patch_items(pathlib.Path(ppath).read_text(encoding="utf-8", errors="replace"), markers)
    return out


def _load_task_spec(task_dir: str) -> dict[str, Any]:
    tdir = os.path.abspath(task_dir)
    toml_path = os.path.join(tdir, "task.toml")
    with open(toml_path, "rb") as fh:
        meta = tomllib.load(fh)
    # Probe via load_harbor_task on a throwaway fleet to get exact topological order, prompts, and claims
    with tempfile.TemporaryDirectory(dir=os.path.realpath("/tmp"), prefix="tzb-probe-") as tmp:
        with Fleet("probe", home=tmp) as probe_fleet:
            bundle = load_harbor_task(tdir, fleet=probe_fleet)
    base_sh = os.path.join(tdir, "tests", "run_base_tests.sh")
    return {
        "id": bundle["id"],
        "task_dir": tdir,
        "toml_path": toml_path,
        "meta": meta,
        "agent_order": bundle["agent_order"],
        "needs": bundle["needs"],
        "raw_agents": {
            fn[:-3]: pathlib.Path(os.path.join(tdir, "agents", fn)).read_text(encoding="utf-8").strip()
            for fn in sorted(os.listdir(os.path.join(tdir, "agents")))
            if fn.endswith(".md") and not fn.startswith("._")
        },
        "seed_claims": bundle["seed_claims"],
        "twists": list(bundle.get("twists") or ()),
        "instruction": bundle.get("instruction") or "",
        "workspace_seed": bundle["workspace_seed"],
        "test_script": bundle["test_script"],
        "base_script": base_sh if os.path.isfile(base_sh) else None,
    }


def _full_instruction(spec: dict[str, Any]) -> str:
    """`instruction.md` when present, otherwise every agent spec in order."""
    text = str(spec.get("instruction") or "").strip()
    if text:
        return text
    chunks = []
    for ag in spec["agent_order"]:
        body = str(spec["raw_agents"].get(ag) or "").strip()
        if body:
            chunks.append(f"## {ag}\n{body}")
    return "\n\n".join(chunks)


class _TwistWatch:
    """Publish `twists.json` after agents start. Script harnesses inject on the first take.

    Standing claims show up in `news` under both `StandingRules` and `CollisionRules`.
    `plain_chat` cannot `find`/`read`, so the full body is also `send`ed to each joined agent.
    """

    def __init__(self, fleet: Fleet, twists: list[dict[str, Any]], *, arm: str, harness: str, timeout: float, n_agents: int) -> None:
        self.fleet, self.twists, self.arm = fleet, list(twists), arm
        self.fast, self.timeout, self.n_agents = harness == "script", float(timeout), n_agents
        self.injected = 0
        self._t0 = time.monotonic()
        self._takes = self._calls = 0
        self._busy = False
        self._done: set[int] = set()
        self._told: set[tuple[int, str]] = set()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._unhook: Any = None

    def start(self) -> None:
        self._unhook = self.fleet.guard(self._on)
        if self.fast or not self.twists:
            return
        self._thread = threading.Thread(target=self._loop, name="tz-twist", daemon=False)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(2.0)
        unhook, self._unhook = self._unhook, None
        if unhook is not None:
            unhook()

    def _on(self, _fleet: Fleet, ev: dict[str, Any]) -> None:
        kind = ev.get("kind")
        if kind == "task.take":
            self._takes += 1
        elif kind == "call":
            self._calls += 1
        else:
            return
        self._inject_held()

    def _loop(self) -> None:
        while not self._stop.wait(0.05):
            try:
                with self.fleet._lock:
                    if self._stop.is_set():
                        return
                    self._inject_held()
            except Exception:
                return
            if len(self._done) >= len(self.twists):
                return

    def _due(self, twist: dict[str, Any]) -> bool:
        if self._takes < 1:
            return False
        if self.fast:
            return self._calls >= 1
        frac = float(twist.get("trigger_at_call_fraction") or 0.30)
        if self._calls >= _twist_call_threshold(frac, self.n_agents):
            return True
        return (time.monotonic() - self._t0) >= _twist_fallback_s(frac, self.timeout)

    def _inject_held(self) -> None:
        if self._busy:
            return
        due = [i for i, twist in enumerate(self.twists) if i not in self._done and self._due(twist)]
        if not due and not (self.arm == "plain_chat" and self._done):
            return
        self._busy = True
        try:
            for i in due:
                twist = self.twists[i]
                self.fleet.publish(twist["claim"], key=twist.get("key"), about=twist.get("about") or ())
                self._done.add(i)
                self.injected += 1
            if self.arm == "plain_chat":
                self._fanout()
        finally:
            self._busy = False

    def _fanout(self) -> None:
        names = [a["name"] for a in self.fleet.agents() if a.get("name") and a.get("seat")]
        for i in self._done:
            twist = self.twists[i]
            body = twist["claim"].get("body", "")
            text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
            note = f"{twist.get('key') or 'twist'}: {text}"
            for name in names:
                if (i, name) in self._told:
                    continue
                self.fleet.send(name, note)
                self._told.add((i, name))


def run_arm_trial(
    task_dir: str,
    arm: str,
    *,
    harness: str = "codex",
    model: str | None = None,
    budget: int | None = None,
    strict_budget: bool = False,
    timeout: float = 240.0,
    script_cmd: list[str] | None = None,
    pilot=None,
    seat_overrides: dict[str, Any] | None = None,
    kill: tuple[str, float] | None = None,
    keep_fleet: str | None = None,
) -> dict[str, Any]:
    """Run one Harbor/CoordGym task under one arm from `ALL_ARMS`.

    `seat_overrides` replaces seat settings such as `bin` and `agent_dir` (a stand-in harness binary in tests).
    `kill` is `(agent, second)`: that agent's session gets SIGKILL at that second of the run and is not started
    again. A single-agent arm has one session, so it is the one killed. The verifier still scores what is left.
    `keep_fleet` is a folder: a fleet arm leaves its log there as `<keep_fleet>/<fleet>/log.jsonl`, which is all
    `tz agents` and `tz world --screen` read, and the row names it under `kept_fleet`. Everything else is still deleted.
    """
    if arm not in ALL_ARMS:
        raise ValueError(f"unknown arm {arm!r}; expected one of {ALL_ARMS}")
    _require_harness(arm, harness)
    if pilot and arm in SHARED_ARMS:
        raise ValueError(f"arm {arm} is not a registered pilot arm")
    if kill is not None and (pilot or arm in SHARED_ARMS):
        raise ValueError("a registered pilot trial and the shared-folder arms take no kill")

    spec = _load_task_spec(task_dir)
    meta = spec["meta"]
    if pilot:
        spec["agent_order"] = meta["agents"]["order"]
        # Registered teams always use isolated trees and the same fixed merge order.
        spec["needs"] = {}
    eff_budget = int(budget if budget is not None else meta.get("equal_token_budget", 120_000))
    rho = float(meta.get("coupling_rho", 0.0))
    has_deps = bool(spec["needs"])
    if kill is not None and arm not in SINGLE_ARMS and kill[0] not in spec["agent_order"]:
        raise ValueError(f"kill names {kill[0]!r}, which is not an agent of this task: {spec['agent_order']}")
    # A fleet arm of a `shared_workspace` task puts every agent in the one repo. Blind agents keep their own trees.
    one_ws = has_deps or (not pilot and bool(meta.get("shared_workspace")))
    kill_info: dict[str, Any] | None = None if kill is None else {"agent": kill[0], "at": float(kill[1]), "fired": False}
    stale_handovers: list[dict[str, str]] = []
    refused = orphaned_tasks = 0
    kept: dict[str, str] | None = None
    t0 = time.monotonic()

    with tempfile.TemporaryDirectory(dir=os.path.realpath("/tmp"), prefix=f"tzb-{arm[:5]}-") as tmp:
        ws_base = os.path.join(tmp, "ws_base")
        _init_base_git(ws_base, spec["workspace_seed"])
        rc, out = _run_git(["rev-parse", "HEAD"], ws_base)
        if rc or not (base_ref := next(iter(out.split()), "")):  # the SHA comes first, anything git wrote to stderr after it
            raise ValueError("could not pin initial Git commit")
        ws_merged = os.path.join(tmp, "ws_merged")
        log_path: str | None = None  # no verdict or log path exists while agents run

        errors: list[str] = []
        merge_conflicts = 0
        conflict_notes: list[str] = []
        msgs_sent = claims_published = collisions_detected = written_behind = twists_injected = 0
        shared_stats: dict[str, int] = {}
        markers = work_markers(meta)
        # Who did which work item, where it can be counted. `tried` also has the writes that did not land.
        items_by_agent: dict[str, list[str]] | None = None
        tried_by_agent: dict[str, list[str]] | None = None
        done = False

        def make_seat(workdir_path: str, agent: str | None = None) -> dict[str, Any]:
            seat_env = {"TZ_WORKSPACE": workdir_path, "TZ_ARM": arm, **_tool_env()}
            tools = [*WORK_TOOLS, *(["Agent"] if arm in NATIVE_SUBAGENT_ARMS and harness == "claude" else [])]
            if harness == "script":
                cfg: dict[str, Any] = {"harness": "script", "workdir": workdir_path, "env": seat_env}
                if script_cmd:
                    cfg["cmd"] = list(script_cmd)
            else:
                cfg = _seat_cfg(harness, model, tools)
                cfg["workdir"] = workdir_path
                cfg["env"] = seat_env
            if pilot and agent:
                if getattr(pilot, "harness_bin", None):
                    cfg["bin"] = pilot.harness_bin
                    cfg["env"]["TZ_BILLING_SCOPE"] = pilot.billing_scope
                cfg["pilot_meter"] = pilot.meters[agent]
                cfg["env"]["TZ_TRIAL_SEED"] = str(pilot.seeds[agent])
            if arm in NATIVE_SUBAGENT_ARMS:
                cfg["native_subagents"] = True
            cfg.update(seat_overrides or {})
            return cfg

        eff_model = (model or (make_seat(ws_base).get("model") if harness != "script" else "script"))
        py_bin = sys.executable if harness == "script" else _detect_task_python(spec["task_dir"])
        arm_prefix = _arm_prompt(arm, py_bin, budget=eff_budget, timeout=timeout, same_prompt=bool(meta.get("same_prompt")))

        if pilot:
            public = [spec["seed_claims"], spec["twists"]]
            arm_prefix += "Registered public task inputs: " + json.dumps(public, sort_keys=True) + "\n"
            spec["twists"] = []  # exogenous task data is identical for all four arms
        if pilot and arm not in SINGLE_ARMS:
            arm_prefix += _budget_line(pilot.limit, timeout)

        if arm in SINGLE_ARMS:
            shutil.copytree(ws_base, ws_merged)
            run_root = os.path.join(tmp, "single_runner")
            tz_home = os.path.join(tmp, "tz_home")
            for path in (run_root, tz_home):
                os.makedirs(path, mode=0o700, exist_ok=True)
            is_sub_tz = arm == "native_subagents_tz"
            seat_cfg = make_seat(ws_merged, "root")
            seat_cfg["env"]["TZ_HOME"] = tz_home
            timers: list[threading.Timer] = []
            injected_twists: list[str] = []
            tz_bin = ""
            if is_sub_tz:
                tz_bin = _write_tz_wrapper(os.path.join(run_root, "bin"))
                seat_cfg["env"].update(TZ_BIN=tz_bin, PATH=os.path.dirname(tz_bin) + os.pathsep + os.environ.get("PATH", ""))
                rc, out = _tz_cli(tz_bin, ["brief"], cwd=ws_merged, tz_home=tz_home)
                if rc not in (0, 1):
                    raise ValueError(f"native_subagents_tz: the tz CLI could not start the repo fleet in {ws_merged} ({rc}): {out[-300:]}")
                for row in spec["seed_claims"]:
                    prc, pout = _tz_cli(tz_bin, _publish_args(row), cwd=ws_merged, tz_home=tz_home)
                    if prc:
                        errors.append(f"{BENCH_SEAT}: tz publish failed ({prc}): {pout[-200:]}")
                for twist in spec["twists"]:
                    delay = _twist_fallback_s(float(twist.get("trigger_at_call_fraction") or 0.30), timeout)
                    def _pub_twist(tw: dict[str, Any] = twist) -> None:
                        prc, pout = _tz_cli(tz_bin, _publish_args(tw), cwd=ws_merged, tz_home=tz_home)
                        if prc:
                            errors.append(f"{BENCH_SEAT}: tz publish failed ({prc}): {pout[-200:]}")
                        else:
                            injected_twists.append(str(tw.get("key") or ""))
                    timer = threading.Timer(delay, _pub_twist)
                    timer.daemon = True
                    timer.start()
                    timers.append(timer)
            rendered = _full_instruction(spec).replace("{workspace}", ws_merged).replace("{fleet}", "repo" if is_sub_tz else "none")
            try:
                res = _run_blind_session(
                    agent="root", harness=harness, seat_opts=seat_cfg,
                    prompt=arm_prefix + rendered, cwd=ws_merged, run_root=run_root, timeout=timeout,
                    kill_at=kill[1] if kill else None,
                )
            finally:
                for timer in timers:
                    timer.cancel()
                for timer in timers:
                    timer.join()  # a twist already being published lands before the fleet stops
                if is_sub_tz:
                    _tz_cli(tz_bin, ["stop"], cwd=ws_merged, tz_home=tz_home)
            logs = sorted(str(p) for p in pathlib.Path(tz_home).glob("*/log.jsonl"))
            if is_sub_tz:
                if len(logs) == 1:
                    log_fd, log_path = tempfile.mkstemp(prefix="fleet-log-", suffix=".jsonl", dir=tmp)
                    os.close(log_fd)
                    shutil.copy2(logs[0], log_path)
                    shared_stats = _fleet_log_stats(log_path)
                    msgs_sent = shared_stats.pop("msgs", 0)
                    claims_published = shared_stats.pop("facts", 0)
                    rep = analyze_log(log_path)
                    collisions_detected = int(rep["collisions"]["detected"])
                    written_behind = int(rep["collisions"]["written_behind"])
                    refused = claims_refused(log_path)
                    shared_stats["tz_names"] = _tz_names(log_path)  # 1 means every subagent used the root's name, so no claim could meet another
                elif logs:
                    errors.append(f"{BENCH_SEAT}: expected one fleet log under the scratch TZ_HOME, found {len(logs)}")
                else:  # nothing was written: no seed claims, and the session only read tz or did not use it
                    shared_stats = {"file_claims": 0, "claim_overlaps": 0, "tz_names": 0}
                twists_injected = len(injected_twists)
            elif logs:
                errors.append(f"{BENCH_SEAT}: a {arm} control session called tz, so this control run is not clean")
            if kill_info and res.get("killed") is not None:
                kill_info.update(fired=True, seconds=res["killed"])
            if res.get("faults"):
                errors.extend(f"root: {f}" for f in res["faults"])
            if res.get("timed_out"):
                errors.append(f"root: timed out after {timeout}s")
            done = res.get("returncode") == 0 and not res.get("timed_out") and not errors
            tok_stats = _weighted_usage([res.get("usage")])

        elif arm == "blind_parallel":
            run_root = os.path.join(tmp, "blind_runner")
            os.makedirs(run_root, mode=0o700, exist_ok=True)
            sess_results: dict[str, dict[str, Any]] = {}

            if has_deps:
                shutil.copytree(ws_base, ws_merged)
                for ag in spec["agent_order"]:
                    rendered = spec["raw_agents"][ag].replace("{workspace}", ws_merged).replace("{fleet}", "none")
                    res = _run_blind_session(
                        agent=ag, harness=harness, seat_opts=make_seat(ws_merged),
                        prompt=arm_prefix + rendered, cwd=ws_merged, run_root=run_root, timeout=timeout,
                    )
                    sess_results[ag] = res
            else:
                wt_root = os.path.join(tmp, "worktrees")
                os.makedirs(wt_root, exist_ok=True)
                threads: list[threading.Thread] = []
                lock = threading.Lock()
                active_procs: dict[str, subprocess.Popen[Any]] = {}
                cap_cancel_cause: list[str] = []

                def cancel_peer(ag, proc, cause):
                    if proc.poll() is not None:
                        return
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        return
                    pilot.meters[ag].record_cap_cancel(cause)

                def _register_proc(ag, proc):
                    with lock:
                        active_procs[ag] = proc
                        if cap_cancel_cause and cap_cancel_cause[0] != ag:
                            cancel_peer(ag, proc, cap_cancel_cause[0])

                def _on_cap_stop(cause_ag):
                    with lock:
                        if not cap_cancel_cause:
                            cap_cancel_cause.append(cause_ag)
                        for ag, proc in active_procs.items():
                            if ag != cause_ag:
                                cancel_peer(ag, proc, cause_ag)

                def _worker(ag: str) -> None:
                    ws_ag = os.path.join(wt_root, ag)
                    shutil.copytree(ws_base, ws_ag)
                    rendered = spec["raw_agents"][ag].replace("{workspace}", ws_ag).replace("{fleet}", "none")
                    try:
                        r = _run_blind_session(
                            agent=ag, harness=harness, seat_opts=make_seat(ws_ag, ag),
                            prompt=arm_prefix + rendered, cwd=ws_ag, run_root=run_root, timeout=timeout,
                            on_cap_stop=_on_cap_stop, register_proc=_register_proc,
                            kill_at=kill[1] if kill and kill[0] == ag else None,
                        )
                    except Exception as exc:
                        r = {"agent": ag, "returncode": 1, "timed_out": False, "seconds": 0.0, "usage": None, "faults": [str(exc)]}
                    with lock:
                        sess_results[ag] = r

                for ag in spec["agent_order"]:
                    th = threading.Thread(target=_worker, args=(ag,), daemon=True)
                    threads.append(th)
                    th.start()
                for th in threads:
                    th.join(timeout=timeout + 15.0)

                patches: list[tuple[str, str]] = []
                for ag in spec["agent_order"]:
                    pp = os.path.join(tmp, f"{ag}.patch")
                    ws_ag = os.path.join(wt_root, ag)
                    if os.path.isdir(ws_ag) and _extract_patch(ws_ag, pp, base_ref):
                        patches.append((ag, pp))
                merge_conflicts, conflict_notes = _merge_patches(ws_base, ws_merged, patches)
                if markers:
                    items_by_agent = _patch_items_by_agent(patches, list(spec["agent_order"]), markers)

            for ag, r in sess_results.items():
                if kill_info and ag == kill_info["agent"] and r.get("killed") is not None:
                    kill_info.update(fired=True, seconds=r["killed"])
                if r.get("faults"):
                    errors.extend(f"{ag}: {f}" for f in r["faults"])
                if r.get("timed_out"):
                    errors.append(f"{ag}: timed out after {timeout}s")
            done = all(
                sess_results.get(ag, {}).get("returncode") == 0 and not sess_results.get(ag, {}).get("timed_out")
                for ag in spec["agent_order"]
            ) and not errors
            tok_stats = _weighted_usage([sess_results.get(ag, {}).get("usage") for ag in spec["agent_order"]])

        elif arm in SHARED_ARMS:
            shutil.copytree(ws_base, ws_merged)  # with its .git: the one repo every session works in
            shared = _run_shared_arm(
                arm=arm, harness=harness, spec=spec, make_seat=make_seat, prefix=arm_prefix, ws=ws_merged, tmp=tmp, timeout=timeout,
            )
            sess_results = shared["results"]
            errors.extend(shared["errors"])
            for ag in spec["agent_order"]:
                r = sess_results.get(ag) or {}
                if not r:
                    errors.append(f"{ag}: session did not end within {timeout + 15.0}s")
                errors.extend(f"{ag}: {f}" for f in r.get("faults") or ())
                if r.get("timed_out"):
                    errors.append(f"{ag}: timed out after {timeout}s")
            done = all(
                sess_results.get(ag, {}).get("returncode") == 0 and not sess_results.get(ag, {}).get("timed_out")
                for ag in spec["agent_order"]
            ) and not errors
            # No Runner, so the fleet log holds no usage lines: tokens come from the sessions, as in the blind arms.
            tok_stats = _weighted_usage([sess_results.get(ag, {}).get("usage") for ag in spec["agent_order"]])
            shared_stats = dict(shared["stats"])
            log_path = shared["log_path"]
            twists_injected = shared["twists_injected"]
            items_by_agent, tried_by_agent = shared["items_by_agent"], shared["tried_by_agent"]
            msgs_sent = shared_stats.pop("msgs", 0)
            claims_published = shared_stats.pop("facts", 0)
            if log_path:
                rep = analyze_log(log_path)
                collisions_detected = int(rep["collisions"]["detected"])
                written_behind = int(rep["collisions"]["written_behind"])

        else:
            is_tz = arm == "tz_collision"
            rules_obj = CollisionRules() if is_tz else StandingRules()
            runner_prompt = arm_prefix
            fleet_home = os.path.join(tmp, "fleets")
            os.makedirs(fleet_home, exist_ok=True)
            wt_root = os.path.join(tmp, "worktrees")
            os.makedirs(wt_root, exist_ok=True)
            if one_ws:
                shutil.copytree(ws_base, ws_merged)

            fleet_name = _safe_fleet_name(f"{spec['id']}-{arm[:4]}")
            with Fleet(fleet_name, home=fleet_home, captains=["lead"], boards={"runner": []}, score=True, rules=rules_obj) as fleet:
                if is_tz and spec["seed_claims"]:
                    from ..integrations.harbor import publish_seed_claims
                    publish_seed_claims(fleet, spec["seed_claims"])

                task_by_agent: dict[str, str] = {}
                seats: dict[str, dict[str, Any]] = {}
                for ag in spec["agent_order"]:
                    if one_ws:
                        ws_ag = ws_merged
                    else:
                        ws_ag = os.path.join(wt_root, ag)
                        shutil.copytree(ws_base, ws_ag)
                    seats[ag] = make_seat(ws_ag, ag)
                    rendered = spec["raw_agents"][ag].replace("{workspace}", ws_ag).replace("{fleet}", fleet.name)
                    deps = [task_by_agent[d] for d in spec["needs"].get(ag, ()) if d in task_by_agent]
                    task_by_agent[ag] = fleet.spawn(rendered, needs=deps, agent=ag, key=f"{spec['id']}/{ag}")

                served_fleet: Any = fleet if is_tz else _PlainChatFleet(fleet)
                watch = _TwistWatch(
                    fleet, spec["twists"], arm=arm, harness=harness, timeout=timeout, n_agents=len(spec["agent_order"]),
                ) if spec["twists"] else None
                try:
                    if watch is not None:
                        watch.start()
                    with serve(served_fleet, home=fleet_home) as door:
                        with Runner(fleet, door, seats=seats, workdir=ws_merged if one_ws else wt_root, prompt=runner_prompt, kill=kill) as runner:
                            done = runner.wait(list(task_by_agent.values()), timeout=timeout)
                            errors.extend(runner.errors)
                        orphans = set(runner.orphaned)  # still held by the killed worker: nobody finished them
                        orphaned_tasks = len(orphans)
                        if kill_info and runner.killed:
                            kill_info.update(fired=True, seconds=runner.killed["seconds"])
                finally:
                    if watch is not None:
                        twists_injected = watch.injected
                        watch.stop()

                statuses = {t["address"]: t["status"] for t in fleet.tasks(all=True)}
                done = done and all(statuses.get(tid) in FINAL_STATUSES or tid in orphans for tid in task_by_agent.values())
                if kill_info:  # what `tz brief` shows every other agent once the dead worker's claims have run out
                    from ..cli.verbs import perception
                    stale_handovers = list(perception(fleet.name, home=fleet_home)["stale_handovers"])
                msgs_sent = len(fleet.state.messages.messages)
                claims_published = sum(
                    1 for c in fleet.state.claims.claims.values()
                    if c.get("board") != "runner" and c.get("agent") not in (*SYSTEM_NAMES, None)
                )
                log_fd, log_path = tempfile.mkstemp(prefix="fleet-log-", suffix=".jsonl", dir=tmp)
                os.close(log_fd)
                shutil.copy2(fleet.path, log_path)
                if keep_fleet:  # the log only: no socket, pid or lock, so nothing there looks like a live daemon
                    kept_home = os.path.abspath(keep_fleet)
                    os.makedirs(os.path.join(kept_home, fleet_name), exist_ok=True)
                    shutil.copy2(fleet.path, os.path.join(kept_home, fleet_name, "log.jsonl"))
                    kept = {"home": kept_home, "fleet": fleet_name}

            if not one_ws:
                patches = []
                for ag in spec["agent_order"]:
                    pp = os.path.join(tmp, f"{ag}.patch")
                    ws_ag = os.path.join(wt_root, ag)
                    if os.path.isdir(ws_ag) and _extract_patch(ws_ag, pp, base_ref):
                        patches.append((ag, pp))
                merge_conflicts, conflict_notes = _merge_patches(ws_base, ws_merged, patches)
                if markers:
                    items_by_agent = _patch_items_by_agent(patches, list(spec["agent_order"]), markers)

            refused = claims_refused(log_path)
            rep = analyze_log(log_path)
            collisions_detected = int(rep["collisions"]["detected"])
            written_behind = int(rep["collisions"]["written_behind"])
            tok_stats = {
                "tokens": int(rep["tokens"]["tokens"]),
                "input": int(rep["tokens"]["input"]),
                "cache_read": int(rep["tokens"]["cache_read"]),
                "cache_write": int(rep["tokens"]["cache_write"]),
                "output": int(rep["tokens"]["output"]),
                "weighted_w": float(rep["tokens"]["weighted_w"]),
                "cache_hit_ratio": float(rep["tokens"]["cache_hit_ratio"]),
            }

        if pilot:
            if time.monotonic() - t0 > timeout:
                done = False
            return pilot.terminal(spec["task_dir"], ws_merged, done and not merge_conflicts, errors)

        # Agents have stopped. Run the base regression check, then the hidden verifier, on ws_merged.
        py_path = f"{ws_merged}:{os.environ['PYTHONPATH']}" if os.environ.get("PYTHONPATH") else ws_merged
        base_ok = 1
        if spec["base_script"]:
            # The base tests get a throwaway log dir. The verdict dir does not exist until they are done.
            base_logs = tempfile.mkdtemp(prefix="base-logs-", dir=tmp)
            try:
                b_rc = subprocess.run(
                    script_argv(spec["base_script"]),
                    cwd=ws_merged,
                    env={**os.environ, "TZ_WORKSPACE": ws_merged, "TZ_VERIFIER_DIR": base_logs, "PYTHONPATH": py_path},
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
                ).returncode
            except subprocess.TimeoutExpired:
                b_rc = 124
            base_ok = int(b_rc == 0)

        # Same sealed, fail-closed run as the Harbor runner: fresh verdict dir, non-zero exit is pass 0.
        ran = run_sealed_verifier(
            spec["test_script"], ws_merged, fleet_log=log_path, task_toml=spec["toml_path"], timeout=90.0,
            env={"PYTHONPATH": py_path}, argv=script_argv(spec["test_script"]),
        )
        raw_v = ran["verdict"]
        if ran["fault"]:
            errors.append(f"verifier: {ran['fault']}")
        afp, zbr, tcm, rd = verdict_parts(raw_v)
        failed = list(rd.get("features_failed", ()))
        if merge_conflicts:  # code that did not merge fails the outcome too, whatever the checks said
            afp, failed = 0, [*failed, "merge_conflict"]
        zbr = int(zbr and base_ok)
        shaped = compute_reward_report(
            all_features_pass=afp,
            zero_base_regressions=zbr,
            twist_constraint_met=tcm,
            tokens=tok_stats["tokens"],
            budget=eff_budget,
            rho=rho,
            msgs_sent=msgs_sent,
            collisions_detected=collisions_detected,
            written_behind=written_behind,
            features_passed=rd.get("features_passed", ()),
            features_failed=failed,
            base_tests_broken=0 if zbr else 1,
            process_checks=verdict_process(raw_v),
        )
        # Check budget against non-cached billable weighted_w AND raw tokens
        within_budget = bool(tok_stats["weighted_w"] <= eff_budget * 2.5)
        raw_pass = int(shaped["pass"])
        pass_within_budget = int(raw_pass and (within_budget if strict_budget else True))

        work: dict[str, Any] = {}
        if markers:  # a task that lists its work items: say who did what, and what the code ended up with
            seen = raw_v.get("details") if isinstance(raw_v.get("details"), dict) else {}
            work = {"work_items": {
                "items": len(markers),
                # A patch is all an agent wrote, so in a worktree arm tried and done are the same list.
                "items_tried_twice": done_twice(tried_by_agent if tried_by_agent is not None else items_by_agent),
                "items_done_twice": done_twice(items_by_agent),
                "items_tried_by_agent": tried_by_agent if tried_by_agent is not None else items_by_agent,
                "items_by_agent": items_by_agent,
                **{k: seen.get(k) for k in ("items_applied_twice", "items_missing", "version", "version_expected")},
            }}
            if items_by_agent is not None and isinstance(seen.get("items_missing"), list):  # written by someone, not in the end code
                wrote = {n for items in items_by_agent.values() for n in items}
                work["work_items"]["items_lost"] = sorted(wrote & set(seen["items_missing"]))

        return {
            "task_id": spec["id"],
            "regime": str(meta.get("regime", "")),
            "arm": arm,
            "harness": harness,
            "model": eff_model,
            "done": bool(done),
            # Compare arms on these two. They read the code only, and tokens still count.
            "outcome_pass": int(shaped["outcome_pass"]),
            "outcome_reward": shaped["outcome_reward"],
            # With the process checks, and with the message and written-behind terms in the reward.
            "pass": raw_pass,
            "pass_within_budget": pass_within_budget,
            "reward": shaped["reward"],
            "process_checks": shaped["process"],
            "equal_token_budget": eff_budget,
            "within_budget": within_budget,
            "seconds": round(time.monotonic() - t0, 2),
            "tokens": tok_stats,
            "coordination": {
                "msgs_sent": msgs_sent,
                "claims_published": claims_published,
                "collisions_detected": collisions_detected,
                "written_behind": written_behind,
                "merge_conflicts": merge_conflicts,
                "conflict_notes": conflict_notes,
                "twists_injected": twists_injected,
                **shared_stats,
                **({"claims_refused": refused} if log_path and arm not in SHARED_ARMS else {}),
                **({"stale_handovers": stale_handovers, "orphaned_tasks": orphaned_tasks} if kill_info else {}),
            },
            **({"kill": kill_info} if kill_info else {}),
            **({"kept_fleet": kept} if kept else {}),
            **work,
            "verifier_metrics": raw_v.get("metrics") or rd,
            "verifier_returncode": ran["returncode"],
            "verifier_fault": ran["fault"],
            "errors": errors,
        }


def resolve_task_dirs(target: str, scratch_root: str) -> list[str]:
    """Resolve a Harbor task dir, suite dir, or built-in CoordGym scenario name to task directories."""
    if target == "coordgym":
        return export_harbor_dataset(os.path.join(scratch_root, "coordgym"), list(DEFAULT_SCENARIOS))
    if target in SCENARIOS:
        return export_harbor_dataset(os.path.join(scratch_root, "coordgym"), [target])
    abs_t = os.path.abspath(os.path.expanduser(target))
    if os.path.isfile(os.path.join(abs_t, "task.toml")):
        return [abs_t]
    if os.path.isdir(abs_t):
        found = sorted(
            os.path.join(abs_t, d)
            for d in os.listdir(abs_t)
            if not d.startswith("._") and os.path.isfile(os.path.join(abs_t, d, "task.toml"))
        )
        if found:
            return found
    raise FileNotFoundError(f"no Harbor task(s) or CoordGym scenario found at {target!r}")


def run_ablation(
    target: str,
    *,
    arms: tuple[str, ...] | list[str] = ARMS,
    harness: str = "codex",
    model: str | None = None,
    budget: int | None = None,
    strict_budget: bool = False,
    timeout: float = 240.0,
    script_cmd: list[str] | None = None,
    quiet: bool = False,
) -> dict[str, Any]:
    """Run a multi-arm matched-budget ablation across all resolved tasks and summarize per arm."""
    chosen_arms = tuple(arms)
    for a in chosen_arms:
        if a not in ALL_ARMS:
            raise ValueError(f"unknown arm {a!r}; expected subset of {ALL_ARMS}")
        _require_harness(a, harness)

    with tempfile.TemporaryDirectory(dir=os.path.realpath("/tmp"), prefix="tzb-suite-") as scratch:
        task_dirs = resolve_task_dirs(target, scratch)
        trials: list[dict[str, Any]] = []
        for tdir in task_dirs:
            tid = os.path.basename(tdir)
            for arm in chosen_arms:
                if not quiet:
                    print(f">>> [tz bench] {tid} | arm={arm} | harness={harness}...", flush=True)
                res = run_arm_trial(
                    tdir, arm, harness=harness, model=model, budget=budget,
                    strict_budget=strict_budget, timeout=timeout, script_cmd=script_cmd,
                )
                trials.append(res)
                if not quiet:
                    print(
                        f"    outcome={res['outcome_pass']} reward={res['outcome_reward']:.3f} "
                        f"(with process checks: pass={res['pass']} reward={res['reward']:.3f}) sec={res['seconds']}s "
                        f"tokens={res['tokens']['tokens']} w={res['tokens']['weighted_w']} "
                        f"claims={res['coordination']['claims_published']} msgs={res['coordination']['msgs_sent']} "
                        f"conflicts={res['coordination']['merge_conflicts']}"
                        + (
                            f" items_tried_twice={res['work_items']['items_tried_twice']} items_done_twice={res['work_items']['items_done_twice']}"
                            if "work_items" in res else ""
                        ),
                        flush=True,
                    )

        arm_summaries: dict[str, dict[str, Any]] = {}
        for arm in chosen_arms:
            rows = [r for r in trials if r["arm"] == arm]
            n = len(rows) or 1
            passed = sum(int(r["pass"]) for r in rows)
            outcome_passed = sum(int(r["outcome_pass"]) for r in rows)
            arm_summaries[arm] = {
                "outcome_passed": outcome_passed,
                "outcome_pass_rate": round(outcome_passed / n, 4),
                "mean_outcome_reward": round(sum(float(r["outcome_reward"]) for r in rows) / n, 4),
                "passed": passed,
                "total": len(rows),
                "pass_rate": round(passed / n, 4),
                "passed_within_budget": sum(int(r["pass_within_budget"]) for r in rows),
                "mean_reward": round(sum(float(r["reward"]) for r in rows) / n, 4),
                "total_seconds": round(sum(float(r["seconds"]) for r in rows), 2),
                "total_tokens": sum(int(r["tokens"]["tokens"]) for r in rows),
                "total_weighted_w": round(sum(float(r["tokens"]["weighted_w"]) for r in rows), 2),
                "mean_cache_hit_ratio": round(sum(float(r["tokens"]["cache_hit_ratio"]) for r in rows) / n, 4),
                "total_claims_published": sum(int(r["coordination"]["claims_published"]) for r in rows),
                "total_msgs_sent": sum(int(r["coordination"]["msgs_sent"]) for r in rows),
                "total_collisions_detected": sum(int(r["coordination"]["collisions_detected"]) for r in rows),
                "total_written_behind": sum(int(r["coordination"]["written_behind"]) for r in rows),
                "total_merge_conflicts": sum(int(r["coordination"]["merge_conflicts"]) for r in rows),
            }
            for key in ("items_tried_twice", "items_done_twice"):
                counted = [r["work_items"][key] for r in rows if (r.get("work_items") or {}).get(key) is not None]
                if counted:
                    arm_summaries[arm][f"total_{key}"] = sum(counted)

        return {
            "benchmark": os.path.basename(os.path.abspath(target)) if os.path.exists(target) else target,
            "harness": harness,
            "model": trials[0]["model"] if trials else model,
            "num_tasks": len(task_dirs),
            "arms": list(chosen_arms),
            "scoring": {
                "compare_arms_on": ["outcome_pass", "outcome_reward"],
                "with_process_checks": ["pass", "reward"],
                "process_checks": sorted({name for r in trials for name in r["process_checks"]}),
                "note": SCORING_NOTE,
            },
            "summary_by_arm": arm_summaries,
            "trials": trials,
        }


def _parse_arms(raw: str, *, subagent_tz: bool = False) -> list[str]:
    """The arms to run, in order. `subagent_tz` gives the `native_subagents` arm a shared tz fleet: it runs as `native_subagents_tz`."""
    items = list(ARMS) if raw.strip().lower() == "all" else [x.strip() for x in raw.split(",") if x.strip()]
    for x in items:
        if x not in ALL_ARMS:
            raise argparse.ArgumentTypeError(f"unknown arm {x!r}; choose from {', '.join(ALL_ARMS)} or 'all'")
    if subagent_tz:
        items = list(dict.fromkeys("native_subagents_tz" if x == "native_subagents" else x for x in items))
    return items


SCORING_NOTE = (
    "A process check reads the fleet log, not the code, so an arm with no fleet fails it by design. "
    "outcome_pass and outcome_reward leave the process checks out, and the message and written-behind terms too. "
    "pass and reward keep them, as before."
)

ARMS_HELP = (
    f"Comma-separated arms: {','.join(ARMS)}, or 'all' for those five. "
    "Run only when named: shared_blind (the same sessions in one shared git workspace, no tz), "
    "pi_tz_ext (shared_blind plus the tz Pi extension, --harness pi only), and "
    "native_subagents_tz (native_subagents plus a shared scratch tz CLI fleet)"
)
SUBAGENT_TZ_HELP = "Give the native_subagents arm a shared scratch tz fleet: it runs as native_subagents_tz. Off by default"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tz bench", description="Run matched-budget multi-arm benchmark ablation")
    p.add_argument("target", help="Harbor/CoordGym task or suite directory, or CoordGym scenario ('coordgym' / name)")
    p.add_argument("--arms", default="all", help=ARMS_HELP)
    p.add_argument("--subagent-tz", action="store_true", help=SUBAGENT_TZ_HELP)
    p.add_argument("--harness", default="codex", choices=("codex", "pi", "claude", "script"), help="Agent harness (default: codex)")
    p.add_argument("--model", help="Optional model override (default: gpt-5.4 for codex)")
    p.add_argument("--budget", type=int, help="Optional equal_token_budget override")
    p.add_argument("--strict-budget", action="store_true", help="Zero pass_within_budget when weighted_w exceeds budget ceiling")
    p.add_argument("--timeout", type=float, default=240.0, help="Per-arm trial timeout in seconds")
    p.add_argument("--out", help="Write full JSON scorecard to path")
    p.add_argument("--json", action="store_true", help="Emit JSON scorecard only")
    args = p.parse_args(argv)

    try:
        arms = _parse_arms(args.arms, subagent_tz=args.subagent_tz)
        for arm in arms:
            _require_harness(arm, args.harness)
    except (argparse.ArgumentTypeError, ValueError) as exc:
        p.error(str(exc))
    report = run_ablation(
        args.target,
        arms=arms,
        harness=args.harness,
        model=args.model,
        budget=args.budget,
        strict_budget=args.strict_budget,
        timeout=args.timeout,
        quiet=args.json,
    )
    if args.out:
        out_abs = os.path.abspath(args.out)
        os.makedirs(os.path.dirname(out_abs), exist_ok=True)
        with open(out_abs, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2)
            fh.write("\n")

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print("\n=== TZ BENCH SUMMARY ===")
        for arm, s in report["summary_by_arm"].items():
            print(
                f"  [{arm}] outcome={s['outcome_passed']}/{s['total']} ({s['outcome_pass_rate']*100:.0f}%) "
                f"reward={s['mean_outcome_reward']:.3f} "
                f"(with process checks: pass={s['passed']}/{s['total']} reward={s['mean_reward']:.3f}) sec={s['total_seconds']}s "
                f"tokens={s['total_tokens']} w={s['total_weighted_w']} "
                f"cache={s['mean_cache_hit_ratio']*100:.1f}% conflicts={s['total_merge_conflicts']}"
            )
        named = ", ".join(report["scoring"]["process_checks"]) or "none in these tasks"
        print(f"  Compare arms on outcome. Process checks: {named}. {SCORING_NOTE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

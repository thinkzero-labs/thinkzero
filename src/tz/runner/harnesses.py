"""Data-driven harness adapters, scratch-home symlink isolation, scoped work-tool allowlists, and token parsers."""

from __future__ import annotations

import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from ..mcp.stdio import LOCAL_NAMES

ENV_KEEP: tuple[str, ...] = ("PATH", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TMPDIR")
SECRET_RE = re.compile(r"KEY|TOKEN|SECRET|PASSW|CREDENTIAL|AUTH", re.I)

MCP_SERVER = "tz"
MCP_PREFIX = f"mcp__{MCP_SERVER}__"
MCP_WILDCARD = f"{MCP_PREFIX}*"

# Every tool the MCP door serves, read from the door so the two lists cannot drift apart.
FLEET_TOOLS: frozenset[str] = frozenset(LOCAL_NAMES)

_CODEX_OFF_ALWAYS = (
    "multi_agent", "sleep_tool", "view_image", "apps", "plugins", "browser_use",
    "computer_use", "image_generation", "goals", "hooks", "skill_search", "tool_suggest",
)
_CODEX_SHELL_FLAGS = ("shell_tool", "unified_exec")
_CODEX_OWN = frozenset((
    "exec", "wait", "request_user_input", "request_user_input_async",
    "followup_task", "interrupt_agent", "list_agents", "send_message", "spawn_agent", "wait_agent",
))
_CODEX_NON_TOOL = frozenset(("agent_message", "reasoning", "todo_list", "error"))
_WRITE_TOOLS = frozenset(("edit", "write", "patch", "file_change", "apply_patch", "notebookedit"))
_SHELL_TOOLS = frozenset(("bash", "shell", "exec", "command_execution"))
_READ_TOOLS = frozenset(("read", "grep", "glob", "find", "ls"))
_PI_TOOL_MAP = {
    "read": "read", "edit": "edit", "write": "write",
    "bash": "bash", "shell": "bash", "grep": "grep", "glob": "find", "find": "find", "ls": "ls",
}
_USAGE_KEYS = ("input", "cache_read", "cache_write", "output")


def _package_parent() -> str:
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _nonneg_int(v: object) -> int | None:
    return v if type(v) is int and v >= 0 else None


def normalize_tools(tools: Any) -> tuple[str, ...]:
    if not tools:
        return ()
    if isinstance(tools, str):
        items = [t.strip() for t in tools.split(",") if t.strip()]
    elif isinstance(tools, (list, tuple, set, frozenset)):
        items = [str(t).strip() for t in tools if str(t).strip()]
    else:
        raise ValueError(f"tools must be a list/tuple of tool names, got {type(tools).__name__}")
    out: list[str] = []
    for name in items:
        if any(ch in name for ch in ("\0", "\n", "\r", ",")):
            raise ValueError(f"invalid tool name: {name!r}")
        if name not in out:
            out.append(name)
    return tuple(out)


def allowed_tools(work_tools: Any = ()) -> frozenset[str]:
    return FLEET_TOOLS | frozenset(normalize_tools(work_tools))


def session_env(
    environ: dict[str, str] | None = None,
    *,
    extra: dict[str, str] | None = None,
    keep: tuple[str, ...] = (),
) -> dict[str, str]:
    """Allowlisted subprocess env; strips all secret vars and rejects secret names in `keep`/`extra`."""
    src = os.environ if environ is None else environ
    bad = sorted(k for k in (*keep, *(extra or ())) if SECRET_RE.search(k))
    if bad:
        raise ValueError(f"session env may not hold secret env vars: {bad}")
    env = {k: src[k] for k in (*ENV_KEEP, *keep) if k in src and not SECRET_RE.search(k)}
    env["PYTHONPATH"] = _package_parent()
    if extra:
        env.update(extra)
    return env


def _is_inside(path: str, base: str) -> bool:
    b = base.rstrip(os.sep)
    return path == b or path.startswith(b + os.sep)


def make_scratch_home(
    real_home: str,
    scratch_dir: str,
    login_files: tuple[str, ...] = ("auth.json",),
) -> dict[str, str]:
    """Create a 0700 scratch home containing ONLY symlinks to `login_files` in `real_home`.

    Never opens, reads, prints, or copies any login file (stat/lstat/realpath/symlink only).
    """
    abs_real = os.path.abspath(os.path.expanduser(real_home))
    abs_scratch = os.path.abspath(scratch_dir)
    parent = os.path.dirname(abs_scratch)

    if os.path.islink(abs_scratch):
        raise ValueError(f"{abs_scratch} is a symlink; scratch home must be a real new directory")
    if os.path.islink(parent) and os.path.dirname(parent) != os.sep:
        raise ValueError(f"{parent} is a symlink; scratch home parent must be a real directory")

    true_real, true_scratch = os.path.realpath(abs_real), os.path.realpath(abs_scratch)
    if _is_inside(true_scratch, true_real) or _is_inside(true_real, true_scratch):
        raise ValueError(f"scratch home {scratch_dir!r} overlaps real home {real_home!r}")

    targets: dict[str, str] = {}
    for name in login_files:
        if not name or os.sep in name or name in (".", ".."):
            raise ValueError(f"invalid login filename: {name!r}")
        target = os.path.join(abs_real, name)
        if not os.path.isfile(target):
            raise ValueError(f"{name} not found as a file in {abs_real}; log in first")
        targets[os.path.join(abs_scratch, name)] = target

    os.makedirs(parent, mode=0o700, exist_ok=True)
    if os.path.islink(parent) and os.path.dirname(parent) != os.sep:
        raise ValueError(f"{parent} became a symlink; refusing to create scratch home")
    os.mkdir(abs_scratch, 0o700)
    for link, target in targets.items():
        os.symlink(target, link)

    faults = verify_scratch_home(abs_scratch, targets, real_home=abs_real)
    if faults:
        raise ValueError(f"scratch home verification failed: {'; '.join(faults)}")
    return targets


def verify_scratch_home(
    scratch_dir: str,
    links: dict[str, str],
    *,
    real_home: str | None = None,
) -> list[str]:
    """Verify scratch home isolation and symlink integrity without ever opening login files."""
    abs_scratch = os.path.abspath(scratch_dir)
    if os.path.islink(abs_scratch) or not os.path.isdir(abs_scratch):
        return [f"scratch home missing or symlinked: {abs_scratch}"]

    real_roots = {os.path.realpath(os.path.dirname(os.path.abspath(t))) for t in links.values()}
    if real_home:
        real_roots.add(os.path.realpath(os.path.abspath(os.path.expanduser(real_home))))

    faults: list[str] = []
    true_scratch = os.path.realpath(abs_scratch)
    if any(_is_inside(true_scratch, r) for r in real_roots):
        faults.append(f"scratch home resolves inside real home: {abs_scratch}")

    expected: set[str] = set()
    for link, target in links.items():
        abs_link = os.path.abspath(link)
        expected.add(abs_link)
        try:
            ok = os.path.islink(abs_link) and os.readlink(abs_link) == target
        except OSError:
            ok = False
        if not ok:
            faults.append(f"login link moved or replaced: {abs_link}")

    try:
        for root, dirs, files in os.walk(abs_scratch, followlinks=False):
            for name in sorted(dirs + files):
                entry = os.path.abspath(os.path.join(root, name))
                if entry in expected:
                    continue
                if root == abs_scratch and name.lower().startswith("auth"):
                    faults.append(f"unexpected auth file in scratch home: {entry}")
                if os.path.islink(entry) and any(_is_inside(os.path.realpath(entry), r) for r in real_roots):
                    faults.append(f"rogue symlink into real home: {entry}")
    except OSError as err:
        faults.append(f"cannot inspect scratch home {abs_scratch}: {err}")
    return faults


# ---- Usage extraction ----

def _iter_json_lines(out: str) -> list[dict[str, Any]]:
    objs: list[dict[str, Any]] = []
    for line in out.splitlines():
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            objs.append(obj)
    return objs


def _extract_usage(u: dict[str, Any], key_map: dict[str, tuple[str, ...]]) -> dict[str, int] | None:
    parsed: dict[str, int] = {}
    found = False
    for norm, aliases in key_map.items():
        val = None
        for k in aliases:
            val = _nonneg_int(u.get(k))
            if val is not None:
                found = True
                break
        parsed[norm] = val or 0
    return parsed if found else None


def _parse_stream_usage(
    out: str,
    select: Callable[[dict[str, Any]], dict[str, Any] | None],
    key_map: dict[str, tuple[str, ...]],
    *,
    accumulate: bool,
) -> dict[str, int] | None:
    totals = {k: 0 for k in _USAGE_KEYS}
    last: dict[str, int] | None = None
    seen = False
    for obj in _iter_json_lines(out):
        u = select(obj)
        if not isinstance(u, dict):
            continue
        row = _extract_usage(u, key_map)
        if row is None:
            continue
        seen = True
        if accumulate:
            for k in _USAGE_KEYS:
                totals[k] += row[k]
        else:
            last = row
    return (totals if accumulate else last) if seen else None


# ---- Harness command builders & stream guards ----

def _claude_build(relay: list[str], opts: dict[str, Any], sdir: str, prompt: str, scratch: str | None = None) -> dict[str, Any]:
    work = normalize_tools(opts.get("tools"))
    mcp = {"mcpServers": {MCP_SERVER: {"command": relay[0], "args": list(relay[1:])}}}
    argv = [
        str(opts.get("bin") or "claude"), "-p", prompt,
        "--output-format", "stream-json", "--verbose",
        "--model", str(opts.get("model") or "haiku"),
        "--mcp-config", json.dumps(mcp, separators=(",", ":")), "--strict-mcp-config",
        "--setting-sources", "",
        "--tools", ",".join(work) if work else "",
        "--allowedTools", ",".join((MCP_WILDCARD, *work)) if work else MCP_WILDCARD,
        "--permission-mode", "dontAsk", "--disable-slash-commands", "--no-session-persistence", "--no-chrome",
    ]
    return {"argv": argv, "env": {"MCP_TOOL_TIMEOUT": "120000"}}


def _claude_init(line: str) -> dict[str, Any] | None:
    try:
        obj = json.loads(line)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) and obj.get("type") == "system" and obj.get("subtype") == "init" else None


def _claude_extract_tools(line: str) -> list[str] | None:
    obj = _claude_init(line)
    if obj is None or not isinstance(obj.get("tools"), list):
        return None
    return [t[len(MCP_PREFIX):] if isinstance(t, str) and t.startswith(MCP_PREFIX) else str(t) for t in obj["tools"]]


def _claude_refuse(line: str, allowed: frozenset[str]) -> str | None:
    obj = _claude_init(line)
    if obj is None:
        return None
    src = obj.get("apiKeySource")
    if src not in (None, "none"):
        return f"stopped: subscription-only invariant violated (apiKeySource={src!r})"
    tools = _claude_extract_tools(line)
    extra = [t for t in (tools or ()) if t not in allowed]
    return f"stopped: disallowed tools reported by claude: {', '.join(extra)}" if extra else None


def _claude_tokens(out: str) -> dict[str, int] | None:
    return _parse_stream_usage(
        out,
        lambda o: o.get("usage") if o.get("type") == "result" else None,
        {
            "input": ("input_tokens",),
            "cache_read": ("cache_read_input_tokens",),
            "cache_write": ("cache_creation_input_tokens",),
            "output": ("output_tokens",),
        },
        accumulate=False,
    )


def _codex_build(relay: list[str], opts: dict[str, Any], sdir: str, prompt: str, scratch: str | None = None) -> dict[str, Any]:
    if not scratch:
        raise ValueError("codex requires a scratch_home with linked auth.json")
    lower = {t.lower() for t in normalize_tools(opts.get("tools"))}
    needs_write = bool(lower & (_WRITE_TOOLS | _SHELL_TOOLS))
    needs_shell = bool(lower & (_WRITE_TOOLS | _SHELL_TOOLS | _READ_TOOLS))
    argv = [
        str(opts.get("bin") or "codex"), "exec", "--json", "--ephemeral",
        "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check",
        "--sandbox", "workspace-write" if needs_write else "read-only",
    ]
    for flag in _CODEX_OFF_ALWAYS + (() if needs_shell else _CODEX_SHELL_FLAGS):
        argv += ["--disable", flag]
    argv += [
        "-m", str(opts.get("model") or "gpt-5.4"),
        "-c", 'approval_policy="never"',
        "-c", f"mcp_servers.{MCP_SERVER}.command={json.dumps(relay[0])}",
        "-c", f"mcp_servers.{MCP_SERVER}.args={json.dumps(list(relay[1:]))}",
        "-c", f"mcp_servers.{MCP_SERVER}.env.PYTHONPATH={json.dumps(_package_parent())}",
        "-c", f"mcp_servers.{MCP_SERVER}.tool_timeout_sec=120",
        "-c", f'mcp_servers.{MCP_SERVER}.default_tools_approval_mode="approve"',
        prompt,
    ]
    return {"argv": argv, "env": {"CODEX_HOME": scratch, "HOME": scratch}}


def _codex_refuse(line: str, allowed: frozenset[str]) -> str | None:
    try:
        obj = json.loads(line)
    except ValueError:
        return None
    if not isinstance(obj, dict) or not str(obj.get("type", "")).startswith("item."):
        return None
    item = obj.get("item")
    kind = item.get("type") if isinstance(item, dict) else None
    if not kind or kind in _CODEX_NON_TOOL:
        return None
    if kind == "mcp_tool_call":
        if item.get("server") == MCP_SERVER and item.get("tool") in FLEET_TOOLS:
            return None
        return f"stopped: disallowed MCP tool call: {item.get('server')}/{item.get('tool')}"
    if kind == "collab_tool_call" and item.get("tool") in _CODEX_OWN:
        return None
    lower_work = {t.lower() for t in allowed - FLEET_TOOLS}
    if kind in ("command_execution", "shell_call"):
        return None if (lower_work & (_SHELL_TOOLS | _READ_TOOLS | _WRITE_TOOLS)) else f"stopped: shell tool not allowed: {kind}"
    if kind in ("file_change", "apply_patch"):
        return None if (lower_work & (_WRITE_TOOLS | _SHELL_TOOLS)) else f"stopped: file edit not allowed: {kind}"
    return f"stopped: disallowed codex item type: {kind}"


def _codex_tokens(out: str) -> dict[str, int] | None:
    return _parse_stream_usage(
        out,
        lambda o: o.get("usage") if o.get("type") == "turn.completed" else None,
        {
            "input": ("input_tokens",),
            "cache_read": ("cached_input_tokens", "cache_read_input_tokens"),
            "cache_write": ("cache_write_input_tokens", "cache_creation_input_tokens"),
            "output": ("output_tokens",),
        },
        accumulate=True,
    )


def _pi_build(relay: list[str], opts: dict[str, Any], sdir: str, prompt: str, scratch: str | None = None) -> dict[str, Any]:
    if not scratch:
        raise ValueError("pi requires a scratch_home with linked auth.json")
    server = {
        "command": relay[0], "args": list(relay[1:]),
        "env": {"PYTHONPATH": _package_parent()}, "timeout": 120, "exposure": "direct",
    }
    os.makedirs(sdir, mode=0o700, exist_ok=True)
    ext = os.path.join(sdir, "tz.ts")
    with open(ext, "w", encoding="utf-8") as fh:
        fh.write(f'export default function (pi) {{\n  pi.registerMcpServer("{MCP_SERVER}", {json.dumps(server)});\n}}\n')
    pi_work = list(dict.fromkeys(_PI_TOOL_MAP.get(t.lower(), t.lower()) for t in normalize_tools(opts.get("tools"))))
    argv = [str(opts.get("bin") or "pi"), "-p", "--mode", "json", "--no-session"]
    if not pi_work:
        argv.append("--no-builtin-tools")
    argv += [
        "--no-extensions", "-e", "builtin:mcp", "-e", ext,
        "--tools", ",".join((MCP_WILDCARD, *pi_work)) if pi_work else MCP_WILDCARD,
        "--no-skills", "--no-context-files", "--no-prompt-templates",
        "--agent-dir", scratch, "--model", str(opts.get("model") or "openai-codex/gpt-5.4"), prompt,
    ]
    return {"argv": argv, "env": {"HOME": scratch}}


def _pi_refuse(line: str, allowed: frozenset[str]) -> str | None:
    try:
        obj = json.loads(line)
    except ValueError:
        return None
    if not isinstance(obj, dict) or obj.get("type") not in ("tool_execution_start", "tool_call"):
        return None
    name = obj.get("toolName") or obj.get("name")
    if not isinstance(name, str):
        return None
    if name.startswith(MCP_PREFIX):
        return None if name[len(MCP_PREFIX):] in FLEET_TOOLS else f"stopped: disallowed pi MCP tool: {name}"
    allowed_pi = {_PI_TOOL_MAP.get(t.lower(), t.lower()) for t in allowed - FLEET_TOOLS}
    return None if name.lower() in allowed_pi else f"stopped: disallowed pi built-in tool: {name}"


def _pi_tokens(out: str) -> dict[str, int] | None:
    return _parse_stream_usage(
        out,
        lambda o: (o.get("message") or {}).get("usage")
        if o.get("type") == "message_end" and isinstance(o.get("message"), dict) and o["message"].get("role") == "assistant"
        else None,
        {"input": ("input",), "cache_read": ("cacheRead",), "cache_write": ("cacheWrite",), "output": ("output",)},
        accumulate=True,
    )


def _script_build(relay: list[str], opts: dict[str, Any], sdir: str, prompt: str, scratch: str | None = None) -> dict[str, Any]:
    if opts.get("cmd") is not None:
        argv = list(opts["cmd"]) + ["--"] + list(relay)
    elif opts.get("bin"):
        argv = [str(opts["bin"]), "--"] + list(relay)
    else:
        argv = [sys.executable, "-m", "tz.runner.harnesses", "--script", "--"] + list(relay)
    env = {str(k): str(v) for k, v in (opts.get("env") or {}).items()}
    if scratch:
        env["HOME"] = scratch
    return {"argv": argv, "env": env}


def _script_tokens(out: str) -> dict[str, int] | None:
    return _parse_stream_usage(
        out,
        lambda o: o.get("usage"),
        {
            "input": ("input", "input_tokens"),
            "cache_read": ("cache_read", "cache_read_input_tokens"),
            "cache_write": ("cache_write", "cache_creation_input_tokens"),
            "output": ("output", "output_tokens"),
        },
        accumulate=False,
    )


@dataclass(frozen=True, slots=True)
class HarnessSpec:
    name: str
    default_bin: str
    default_model: str | None = None
    login_files: tuple[str, ...] = ()
    keep_env: tuple[str, ...] = ()
    home_opt: str | None = None
    home_env: str | None = None
    default_real_home: str | None = None
    build: Callable[..., dict[str, Any]] = _script_build
    parse_tokens: Callable[[str], dict[str, int] | None] = _script_tokens
    extract_tools: Callable[[str], list[str] | None] | None = None
    refuse_line: Callable[[str, frozenset[str]], str | None] | None = None

    def real_home(self, opts: dict[str, Any] | None = None, environ: dict[str, str] | None = None) -> str | None:
        if not self.login_files:
            return None
        opts, env = opts or {}, (os.environ if environ is None else environ)
        raw = (opts.get(self.home_opt) if self.home_opt else None) or (env.get(self.home_env) if self.home_env else None) or self.default_real_home
        return os.path.expanduser(raw) if raw else None

    def check(self, opts: dict[str, Any] | None = None, environ: dict[str, str] | None = None) -> str | None:
        opts = opts or {}
        if self.name != "script":
            binary = str(opts.get("bin") or self.default_bin)
            if not shutil.which(binary):
                return f"{self.name}: {binary!r} not found on PATH"
            if not isinstance(opts.get("model", self.default_model), str) or not opts.get("model", self.default_model):
                return f"{self.name}: model must be a non-empty string"
        if self.login_files:
            rh = self.real_home(opts, environ)
            if not rh:
                return f"{self.name}: no real home configured"
            for name in self.login_files:
                if not os.path.isfile(os.path.join(rh, name)):
                    return f"{self.name}: missing {name} in {rh}; log in first"
        return None

    def version(self, opts: dict[str, Any] | None = None, scratch: str | None = None) -> str | None:
        if self.name == "script":
            return "tz-script 2.0"
        cmd = [str((opts or {}).get("bin") or self.default_bin), "--version"]
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        if scratch:
            env["HOME"] = scratch
            if self.name == "codex":
                env["CODEX_HOME"] = scratch
            elif self.name == "pi":
                cmd += ["--agent-dir", scratch]
                env["PI_OFFLINE"] = "1"
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, env=env, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            return None
        return (p.stdout.strip() or p.stderr.strip() or None) if p.returncode == 0 else None


HARNESSES: dict[str, HarnessSpec] = {
    "script": HarnessSpec("script", sys.executable, build=_script_build, parse_tokens=_script_tokens),
    "claude": HarnessSpec(
        "claude", "claude", default_model="haiku", keep_env=("HOME", "TZ_ZERO_CENT_CONFIG"),
        build=_claude_build, parse_tokens=_claude_tokens, extract_tools=_claude_extract_tools, refuse_line=_claude_refuse,
    ),
    "codex": HarnessSpec(
        "codex", "codex", default_model="gpt-5.4", login_files=("auth.json",),
        home_opt="home", home_env="CODEX_HOME", default_real_home="~/.codex",
        build=_codex_build, parse_tokens=_codex_tokens, refuse_line=_codex_refuse,
    ),
    "pi": HarnessSpec(
        "pi", "pi", default_model="openai-codex/gpt-5.4", login_files=("auth.json",),
        home_opt="agent_dir", home_env="PI_CODING_AGENT_DIR", default_real_home="~/.pi/agent",
        build=_pi_build, parse_tokens=_pi_tokens, refuse_line=_pi_refuse,
    ),
}


def get_harness(name: str) -> HarnessSpec:
    if name not in HARNESSES:
        raise KeyError(f"unknown harness {name!r}; expected one of {', '.join(sorted(HARNESSES))}")
    return HARNESSES[name]


def build_command(
    harness: str,
    relay: list[str],
    opts: dict[str, Any] | None = None,
    *,
    session_dir: str,
    prompt: str,
    scratch_home: str | None = None,
    environ: dict[str, str] | None = None,
) -> tuple[list[str], dict[str, str]]:
    spec = get_harness(harness)
    opts = dict(opts or {})
    built = spec.build(relay, opts, session_dir, prompt, scratch_home)
    extra = {"TZ_HARNESS": harness} if harness in ("claude", "codex", "pi") else {}
    extra.update({str(k): str(v) for k, v in (opts.get("env") or {}).items()})
    extra.update({str(k): str(v) for k, v in (built.get("env") or {}).items()})
    return list(built["argv"]), session_env(environ, extra=extra, keep=spec.keep_env)


def parse_tokens(harness: str, out: str) -> dict[str, int] | None:
    return get_harness(harness).parse_tokens(out)


def total_tokens(usage: dict[str, int] | None) -> int | None:
    return None if usage is None else sum(v for v in usage.values() if type(v) is int and v >= 0)


def _run_builtin_script(relay: list[str]) -> int:
    proc = subprocess.Popen(relay, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    ids, got, cv, eof = itertools.count(1), {}, threading.Condition(), False

    def reader() -> None:
        nonlocal eof
        assert proc.stdout is not None
        for raw in proc.stdout:
            try:
                msg = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            if isinstance(msg, dict) and "id" in msg:
                with cv:
                    got[msg["id"]] = msg
                    cv.notify_all()
        with cv:
            eof = True
            cv.notify_all()

    threading.Thread(target=reader, daemon=True).start()

    def req(method: str, params: dict[str, Any] | None = None) -> Any:
        rid = next(ids)
        assert proc.stdin is not None
        proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}) + "\n").encode())
        proc.stdin.flush()
        end = time.monotonic() + 60.0
        with cv:
            while rid not in got and not eof and time.monotonic() < end:
                cv.wait(max(0.0, end - time.monotonic()))
            msg = got.pop(rid, None)
        if msg is None or "error" in msg:
            raise RuntimeError(f"relay error on {method}: {msg}")
        return msg["result"]

    def call(tool: str, **args: Any) -> dict[str, Any]:
        return json.loads(req("tools/call", {"name": tool, "arguments": args})["content"][0]["text"])

    code = 0
    try:
        req("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "tz-script", "version": "2.0"}})
        assert proc.stdin is not None
        proc.stdin.write((json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n").encode())
        proc.stdin.flush()
        while (task := call("take").get("ok")):
            call("finish", result={"done": task.get("objective")}, task=task.get("address"))
        while (msg := call("recv").get("ok")):
            if isinstance(msg, dict) and msg.get("ask") and msg.get("from"):
                call("send", to=msg["from"], body="ok", re=msg.get("address"))
    except Exception as err:
        sys.stderr.write(f"tz-script: {err}\n")
        code = 1
    finally:
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    print(json.dumps({"usage": {k: 0 for k in _USAGE_KEYS}, "exit": code}), flush=True)
    return code


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--script" in args and "--" in args:
        sys.exit(_run_builtin_script(args[args.index("--") + 1:]))
    sys.stderr.write("usage: python -m tz.runner.harnesses --script -- RELAY...\n")
    sys.exit(2)

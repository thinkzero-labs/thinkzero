"""Executable verification suite for Thinkzero docs, SVGs, MCP registry & Claude plugin. The Pi extension runs in test_pi_runtime."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import types
import unittest
import xml.etree.ElementTree as ET

import tz
from tz import CollisionRules, Fleet
from tz.__main__ import build_parser
from tz.daemon.auth import make_invite
from tz.daemon.server import serve

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SRC_DIR = os.path.join(REPO_ROOT, "src")
DOCS_DIR = os.path.join(REPO_ROOT, "docs")
PI_DIR = os.path.join(REPO_ROOT, "packages", "pi-extension")

REQUIRED_DOCS = (
    os.path.join(REPO_ROOT, "README.md"),
    os.path.join(DOCS_DIR, "PROTOCOL.md"),
    os.path.join(DOCS_DIR, "ARCHITECTURE.md"),
    os.path.join(DOCS_DIR, "operations.md"),
)


def _extract_python_blocks(md_text: str) -> list[str]:
    return [m.group(1) for m in re.finditer(r"```python\n(.*?)```", md_text, flags=re.DOTALL)]


def _extract_sh_blocks(md_text: str) -> list[str]:
    return [m.group(1) for m in re.finditer(r"```sh\n(.*?)```", md_text, flags=re.DOTALL)]


def _extract_svg_blocks(md_text: str) -> list[str]:
    return [m.group(0) for m in re.finditer(r'<svg\b[^>]*class="[^"]*\bdg\b[^"]*"[^>]*>.*?</svg>', md_text, flags=re.DOTALL)]


def _make_optional_shims() -> dict[str, types.ModuleType]:
    """Minimal in-memory shims for optional external libraries (langgraph, verifiers) if absent."""
    shims: dict[str, types.ModuleType] = {}

    if "langgraph" not in sys.modules:
        lg = types.ModuleType("langgraph")
        lg_graph = types.ModuleType("langgraph.graph")
        END = "__end__"

        class StateGraph:
            def __init__(self, _state_type=dict):
                self._nodes: dict[str, object] = {}
                self._edges: dict[str, str] = {}
                self._entry: str | None = None

            def add_node(self, name: str, fn):
                self._nodes[name] = fn

            def set_entry_point(self, name: str):
                self._entry = name

            def add_edge(self, src: str, dst: str):
                self._edges[src] = dst

            def compile(self):
                nodes, edges, entry = dict(self._nodes), dict(self._edges), self._entry

                class _Compiled:
                    def invoke(self, state: dict) -> dict:
                        cur = entry
                        out = dict(state)
                        while cur and cur != END:
                            out = nodes[cur](out)  # type: ignore[operator]
                            cur = edges.get(cur, END)
                        return out

                return _Compiled()

        lg_graph.StateGraph = StateGraph  # type: ignore[attr-defined]
        lg_graph.END = END  # type: ignore[attr-defined]
        lg.graph = lg_graph  # type: ignore[attr-defined]
        shims["langgraph"] = lg
        shims["langgraph.graph"] = lg_graph

    if "verifiers" not in sys.modules:
        vf = types.ModuleType("verifiers")

        class Rubric:
            def __init__(self, funcs=None):
                self.funcs = list(funcs or [])

        vf.Rubric = Rubric  # type: ignore[attr-defined]
        shims["verifiers"] = vf

    return shims


class TestPackagingAndManifests(unittest.TestCase):
    def test_every_version_copy_matches_tz_version(self) -> None:
        done = subprocess.run([sys.executable, os.path.join(REPO_ROOT, "tools", "bump_version.py"), "--check"],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, "run python3 tools/bump_version.py <version>:\n" + done.stderr)

    def test_server_json_mcp_registry_schema(self) -> None:
        path = os.path.join(REPO_ROOT, "server.json")
        self.assertTrue(os.path.isfile(path), "missing root server.json")
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)

        self.assertEqual(data["name"], "io.github.thinkzero-labs/tz")
        self.assertIsInstance(data["description"], str)
        self.assertLessEqual(len(data["description"]), 100, "MCP registry description must be <= 100 chars")
        self.assertGreater(len(data["description"]), 10)
        self.assertIn("$schema", data)

        pkgs = data.get("packages") or []
        self.assertGreaterEqual(len(pkgs), 1)
        pypi = next((p for p in pkgs if p.get("registryType") == "pypi"), None)
        self.assertIsNotNone(pypi, "server.json must declare a pypi package")
        assert pypi is not None
        self.assertEqual(pypi["identifier"], "thinkzero")
        self.assertEqual(pypi["transport"]["type"], "stdio")
        arg_vals = [a.get("value") or a.get("name") for a in pypi.get("packageArguments", [])]
        self.assertIn("relay", arg_vals)
        self.assertFalse(any(a.get("name") == "--fleet" for a in pypi.get("packageArguments", [])), "the relay picks the repo fleet")

    def test_claude_plugin_and_marketplace_manifests(self) -> None:
        plugin_path = os.path.join(REPO_ROOT, ".claude-plugin", "plugin.json")
        market_path = os.path.join(REPO_ROOT, ".claude-plugin", "marketplace.json")
        self.assertTrue(os.path.isfile(plugin_path))
        self.assertTrue(os.path.isfile(market_path))

        with open(plugin_path, encoding="utf-8") as fh:
            plugin = json.load(fh)
        self.assertEqual(plugin["name"], "tz")
        self.assertEqual(plugin["license"], "Apache-2.0")
        tz_mcp = plugin["mcpServers"]["tz"]
        self.assertEqual(tz_mcp["command"], "tz")
        self.assertEqual(tz_mcp["args"], ["relay"])
        from tz.hooks.install import claude_hooks

        self.assertNotIn("hooks", plugin)  # Codex reads only the file, and Claude Code would run both
        with open(os.path.join(REPO_ROOT, "hooks", "hooks.json"), encoding="utf-8") as fh:
            hooks = json.load(fh)["hooks"]
        for entry in (e for entries in hooks.values() for e in entries):
            for hook in entry["hooks"]:
                hook["command"] = hook["command"].removeprefix('[ -z "$CLAUDE_CODE_SESSION_ID" ] || exit 0; ')
                self.assertTrue(hook["command"].startswith("command -v tz >/dev/null 2>&1 || "))  # quiet where tz is not installed
                hook["command"] = hook["command"].rpartition("; exec ")[2]  # exec: the mail wait watches its parent, the harness
        self.assertTrue(hooks["Stop"][1]["hooks"][0].pop("async"))  # Codex's word for a background hook
        edit = hooks["PreToolUse"][0]  # Codex and Grok Build also edit with apply_patch and from the shell, and Grok gets its brief with the first call
        self.assertEqual([e.pop("matcher") for e in hooks["PreToolUse"]], ["Edit|Write|apply_patch", "Bash", "read_file|list_dir"])
        self.assertEqual(hooks["PreToolUse"], [edit] * 3)
        hooks["PreToolUse"] = [edit]
        same = claude_hooks({}, "tz hook")
        del same["PreToolUse"][0]["matcher"]
        self.assertEqual(hooks, same)  # beyond that, the plugin guards a repo the way tz init does

        with open(market_path, encoding="utf-8") as fh:
            market = json.load(fh)
        self.assertEqual(market["name"], "thinkzero")
        entries = market.get("plugins") or []
        self.assertTrue(any(p.get("name") == "tz" and p.get("source") == "./" for p in entries))

    def test_pyproject_and_readme_packaging(self) -> None:
        with open(os.path.join(REPO_ROOT, "pyproject.toml"), "rb") as fh:
            pyproj = tomllib.load(fh)
        proj = pyproj["project"]
        self.assertEqual(proj["name"], "thinkzero")
        self.assertEqual(proj["dynamic"], ["version"])
        self.assertEqual(pyproj["tool"]["setuptools"]["dynamic"]["version"], {"attr": "tz.__version__"})
        self.assertEqual(proj["dependencies"], [])
        self.assertEqual(proj["scripts"]["tz"], "tz.__main__:main")
        self.assertEqual(proj["scripts"]["thinkzero"], "tz.__main__:main")

        with open(os.path.join(REPO_ROOT, "README.md"), encoding="utf-8") as fh:
            readme = fh.read()
        self.assertIn("mcp-name: io.github.thinkzero-labs/tz", readme)

    def test_pi_extension_package_json_zero_deps(self) -> None:
        pkg_path = os.path.join(PI_DIR, "package.json")
        self.assertTrue(os.path.isfile(pkg_path))
        with open(pkg_path, encoding="utf-8") as fh:
            pkg = json.load(fh)

        self.assertEqual(pkg["name"], "@thinkzero/pi")
        self.assertEqual(pkg["license"], "Apache-2.0")
        self.assertEqual(pkg["main"], "index.js")
        self.assertEqual(pkg["types"], "index.d.ts")
        self.assertEqual(pkg["bin"]["tz-pi-install"], "./bin/install.js")
        self.assertFalse(pkg.get("dependencies"), "@thinkzero/pi must have zero external runtime dependencies")
        self.assertFalse(pkg.get("devDependencies"), "@thinkzero/pi must have zero external dev dependencies")

        for rel in ("index.js", "index.d.ts", "bin/install.js", "README.md"):
            self.assertTrue(os.path.isfile(os.path.join(PI_DIR, rel)), f"missing packages/pi-extension/{rel}")

    def test_package_readmes_use_absolute_links(self) -> None:
        # PyPI and npm show these READMEs away from the repo, where a relative link or image is a dead route.
        blob = "https://github.com/thinkzero-labs/thinkzero/blob/main/"
        # Safari can fail to load raw.githubusercontent.com images in a README. GitHub and PyPI proxy these.
        media = "https://thinkzero.ai/readme/"
        targets = re.compile(r'\]\(\s*<?([^)\s>]+)|(?:src|href|srcset)\s*=\s*"([^"]+)"|^\s*\[[^\]]+\]:\s*(\S+)', re.M)
        for readme in (os.path.join(REPO_ROOT, "README.md"), os.path.join(PI_DIR, "README.md")):
            with open(readme, encoding="utf-8") as fh:
                text = fh.read()
            urls = [u.strip().split()[0] for m in targets.finditer(text) for g in m.groups() if g for u in g.split(",") if u.strip()]
            self.assertTrue(urls or readme.startswith(PI_DIR), readme)
            for url in urls:
                with self.subTest(readme=os.path.relpath(readme, REPO_ROOT), url=url):
                    self.assertRegex(url, r"^(https?:|mailto:|#)", "use an absolute URL: PyPI and npm cannot follow a relative one")
                    self.assertNotIn("raw.githubusercontent.com", url, f"serve README images from {media}")
                    for prefix, folder in ((blob, ""), (media, "docs/media/")):
                        if url.startswith(prefix):
                            path = folder + url[len(prefix):].split("#")[0]
                            self.assertTrue(os.path.exists(os.path.join(REPO_ROOT, path)), f"{url} names no file in the repo")


class TestDocsDiagramsAndExecutableExamples(unittest.TestCase):
    def test_public_docs_clean_links_and_no_internal_artifacts(self) -> None:
        for forbidden in (os.path.join("docs", "site"), os.path.join("docs", "L2-PILOT.md")):
            self.assertFalse(os.path.exists(os.path.join(REPO_ROOT, forbidden)), f"internal/AI artifact still present: {forbidden}")
        # AGENTS.md and CLAUDE.md are public agent docs: no local paths or private fleet records in them
        for name in ("AGENTS.md", "CLAUDE.md"):
            with open(os.path.join(REPO_ROOT, name), encoding="utf-8") as fh:
                text = fh.read()
            for leak in ("/Users/", "/home/", "contract/now", "proposal/sam", "@thinkzero.ai"):
                self.assertNotIn(leak, text, f"{name} carries private material: {leak}")
        with open(os.path.join(REPO_ROOT, "CLAUDE.md"), encoding="utf-8") as fh:
            self.assertEqual(fh.readline().strip(), "@AGENTS.md", "CLAUDE.md must load AGENTS.md first")

        for path in REQUIRED_DOCS:
            rel = os.path.relpath(path, REPO_ROOT)
            self.assertTrue(os.path.isfile(path), f"missing {rel}")
            with open(path, encoding="utf-8") as fh:
                md = fh.read()
            self.assertNotIn("<svg", md, f"{rel} contains raw <svg> HTML that GitHub strips into mangled text")
            base = os.path.dirname(path)
            for m in re.finditer(r"\[[^\]]+\]\(([^)]+)\)", md):
                target = m.group(1).strip()
                if target.startswith(("http://", "https://", "#", "mailto:")):
                    continue
                file_part = target.split("#", 1)[0]
                if not file_part:
                    continue
                resolved = os.path.normpath(os.path.join(base, file_part))
                self.assertTrue(os.path.exists(resolved), f"broken relative link {target!r} in {rel}")

    def test_execute_all_python_code_blocks_in_docs(self) -> None:
        shims = _make_optional_shims()
        inserted = [k for k in shims if k not in sys.modules]
        for k in inserted:
            sys.modules[k] = shims[k]
        executed = 0
        try:
            for path in REQUIRED_DOCS:
                rel = os.path.relpath(path, REPO_ROOT)
                with open(path, encoding="utf-8") as fh:
                    md = fh.read()
                for idx, code in enumerate(_extract_python_blocks(md), start=1):
                    label = f"{rel}#py{idx}"
                    compiled = compile(code, label, "exec")
                    ns: dict[str, object] = {"__name__": "__main__"}
                    exec(compiled, ns, ns)
                    executed += 1
        finally:
            for k in inserted:
                sys.modules.pop(k, None)

        self.assertGreaterEqual(executed, 5, "expected at least 5 executable Python blocks across public docs")

    def test_skill_matches_the_cli(self) -> None:
        """The shipped skill names only real verbs and flags, and is packaged."""
        path = os.path.join(REPO_ROOT, "skills", "tz", "SKILL.md")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        head = re.match(r"---\n(.*?)\n---\n", text, re.S)
        self.assertIsNotNone(head, "SKILL.md needs YAML frontmatter")
        assert head is not None
        self.assertRegex(head.group(1), r"(?m)^name: tz$")
        self.assertRegex(head.group(1), r"(?m)^description: \S")

        parser = build_parser()
        verbs = next(a for a in parser._actions if getattr(a, "choices", None)).choices
        seen: set[str] = set()
        for block in _extract_sh_blocks(text):
            for line in block.splitlines():
                for m in re.finditer(r"(?:^|\s)tz\s+([a-z][a-z-]*)((?:\s+(?:\"[^\"]*\"|\S+))*)", line.split("#")[0]):
                    verb, rest = m.group(1), m.group(2)
                    self.assertIn(verb, verbs, f"skill names an unknown verb: {line.strip()}")
                    seen.add(verb)
                    known = {o for act in verbs[verb]._actions for o in act.option_strings}
                    for flag in re.findall(r"(?<=\s)--[a-z-]+", rest):
                        self.assertIn(flag, known, f"skill names an unknown flag for tz {verb}: {line.strip()}")
        self.assertTrue({"claim", "done", "brief", "ask", "recv", "send", "put", "get", "doctor", "init"} <= seen)
        with open(os.path.join(REPO_ROOT, "MANIFEST.in"), encoding="utf-8") as fh:
            self.assertIn("graft skills", fh.read())
        with open(os.path.join(SRC_DIR, "tz", "SKILL.md"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), text, "src/tz/SKILL.md must match skills/tz/SKILL.md")
        with open(os.path.join(SRC_DIR, "tz", "pi_extension.js"), encoding="utf-8") as shipped, open(os.path.join(REPO_ROOT, "packages", "pi-extension", "index.js"), encoding="utf-8") as fh:
            self.assertEqual(shipped.read(), fh.read(), "src/tz/pi_extension.js must match packages/pi-extension/index.js")  # tz init loads the shipped one

    def test_packages_ship_the_same_copies(self) -> None:
        def read(*parts: str) -> str:
            with open(os.path.join(REPO_ROOT, *parts), encoding="utf-8") as fh:
                return fh.read()

        for package in ("agent-plugin", "hermes-plugin", "openclaw-plugin", "opencode-plugin"):
            self.assertEqual(read("packages", package, "skills", "tz", "SKILL.md"), read("skills", "tz", "SKILL.md"), package)
        self.assertEqual(read("packages", "openclaw-plugin", "tz.js"), read("packages", "opencode-plugin", "tz.js"))

    def test_cli_verbs_and_unix_pipe_example(self) -> None:
        parser = build_parser()
        subparsers_action = next(a for a in parser._actions if getattr(a, "choices", None))
        valid_cmds = set(subparsers_action.choices.keys()) | {"init"}  # `init` lands in parallel Lane 1 (`v2/dx`)

        found_cmds: set[str] = set()
        for path in REQUIRED_DOCS:
            rel = os.path.relpath(path, REPO_ROOT)
            with open(path, encoding="utf-8") as fh:
                md = fh.read()
            for block in _extract_sh_blocks(md):
                for line in block.splitlines():
                    stripped = line.strip()
                    if not stripped or stripped.startswith("#"):
                        continue
                    for m in re.finditer(r"(?:^|\|\s*|&&\s*)(?:tz|uvx\s+thinkzero)\s+([a-z][a-z0-9-]*)", stripped):
                        cmd = m.group(1)
                        found_cmds.add(cmd)
                        self.assertIn(cmd, valid_cmds, f"unknown tz CLI subcommand {cmd!r} in {rel}: {stripped}")

        self.assertTrue({"claim", "put", "get", "done", "find", "read", "optimize"}.issubset(found_cmds))

        # Execute the documented `tz find --about src/auth/ --kind decision --jsonl | tz read --jsonl` pipeline live!
        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tzdoc-") as tmp:
            with Fleet("docpipe", home=tmp, rules=CollisionRules()) as fleet:
                fleet.publish(
                    {"kind": "decision", "priority": "standing", "body": {"alg": "EdDSA"}},
                    key="contract/jwt",
                    about=["src/auth/jwt.py"],
                )
                with serve(fleet, home=tmp):
                    inv = make_invite(os.path.join(tmp, "docpipe"), "docpipe", "alice")
                    env = {
                        **os.environ,
                        "PYTHONPATH": SRC_DIR,
                        "TZ_SEAT_FILE": os.path.join(tmp, "seat.json"),
                    }
                    join_res = subprocess.run(
                        [sys.executable, "-m", "tz", "join", inv["code"], "-f", "docpipe", "--home", tmp],
                        capture_output=True, text=True, encoding="utf-8", env=env, check=False,
                    )
                    self.assertEqual(join_res.returncode, 0, join_res.stderr)

                    find_res = subprocess.run(
                        [sys.executable, "-m", "tz", "find", "--about", "src/auth/", "--kind", "decision", "--jsonl", "-f", "docpipe", "--home", tmp],
                        capture_output=True, text=True, encoding="utf-8", env=env, check=False,
                    )
                    self.assertEqual(find_res.returncode, 0, find_res.stderr)
                    self.assertIn("contract/jwt", find_res.stdout)

                    read_res = subprocess.run(
                        [sys.executable, "-m", "tz", "read", "--jsonl", "-f", "docpipe", "--home", tmp],
                        input=find_res.stdout, capture_output=True, text=True, encoding="utf-8", env=env, check=False,
                    )
                    self.assertEqual(read_res.returncode, 0, read_res.stderr)
                    items = [json.loads(line) for line in read_res.stdout.splitlines() if line.strip()]
                    self.assertEqual(len(items), 1)
                    self.assertEqual(items[0]["body"], {"alg": "EdDSA"})


if __name__ == "__main__":
    unittest.main()

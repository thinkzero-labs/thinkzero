"""`tz init` reads back what it wrote, one row per harness, and keeps its local files out of git."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from tz.hooks import git_exclude
from tz.hooks.install import run_init, run_init_remove


class _Ascii(io.StringIO):
    encoding = "ascii"


class InitChecks(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="tzi-")
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        self.exclude = os.path.join(self.repo, ".git", "info", "exclude")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _init(self, stream: io.StringIO | None = None, which=lambda _n: None, verbose: bool = False) -> tuple[str, dict]:
        out = stream if stream is not None else io.StringIO()
        result = run_init(directory=self.repo, fleet="chk", home=os.path.join(self.tmp, "h"), no_daemon=True, stream=out,
                          environ={"HOME": self.tmp}, home_dir=self.tmp, which_fn=which, verbose=verbose)
        return out.getvalue(), result

    def _exclude(self) -> str:
        with open(self.exclude, encoding="utf-8") as f:
            return f.read()

    def test_one_row_per_harness_read_back_from_the_files(self) -> None:
        text, result = self._init(which=lambda n: "/bin/codex" if n == "codex" else None)
        rows = {ln.split("  ")[0]: ln for ln in text.splitlines()}
        self.assertIn("✓ claude code", rows)
        self.assertIn("(.claude/settings.local.json, .mcp.json)", rows["✓ claude code"])
        self.assertIn("hooks + MCP server (.codex/hooks.json, .codex/config.toml)", rows["→ codex"])
        self.assertIn("fix: uv tool update-shell", rows["✗ shell"])  # no tz on PATH in this test
        self.assertEqual([c[1] for c in result["checks"]][:2], ["claude code", "codex"])

    def test_init_wires_codex_grok_and_pi_in_the_repo_and_remove_takes_it_out(self) -> None:
        import tomllib

        both = lambda n: f"/bin/{n}" if n in ("codex", "pi", "grok") else None  # noqa: E731
        rows = lambda text: {ln.split("  ")[0]: ln for ln in text.splitlines()}  # noqa: E731
        at = lambda rel: os.path.join(self.repo, rel)  # noqa: E731

        def write(path: str, text: str) -> None:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)

        def read(path: str) -> str:
            with open(path, encoding="utf-8") as f:
                return f.read()

        write(at(".codex/hooks.json"), '{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mine"}]}]}}')  # the person's own hook stays
        first = rows(self._init(which=both)[0])
        self.assertIn("(.codex/hooks.json, .codex/config.toml)", first["→ codex"])
        self.assertIn(".pi/extensions/tz.js", first["✓ pi"])
        self.assertIn("/hooks-trust", first["✓ grok"])
        self.assertIn("read_file", json.loads(read(at(".grok/hooks/tz.json")))["hooks"]["PreToolUse"][0]["matcher"])
        hooks = json.loads(read(at(".codex/hooks.json")))["hooks"]
        self.assertEqual([h["command"] for e in hooks["Stop"] for h in e["hooks"]][0], "mine")
        self.assertRegex(hooks["PreToolUse"][0]["matcher"], "apply_patch")
        self.assertTrue(hooks["Stop"][-1]["hooks"][0]["async"])
        server = tomllib.loads(read(at(".codex/config.toml")))["mcp_servers"]["tz"]
        self.assertIn("relay", server["args"])
        self.assertLessEqual({"TZ_HOME", "TZ_TELEMETRY"}, set(server["env_vars"]))  # Codex passes the server only what is named here
        self.assertEqual(server["default_tools_approval_mode"], "approve")  # a session woken by mail has nobody there to approve its reply
        wired = [read(at(rel)) for rel in (".codex/hooks.json", ".codex/config.toml", ".pi/extensions/tz.js")]
        self._init(which=both)
        self.assertEqual([read(at(rel)) for rel in (".codex/hooks.json", ".codex/config.toml", ".pi/extensions/tz.js")], wired)  # a second run changes nothing
        self.assertEqual(subprocess.run(["git", "-C", self.repo, "status", "--porcelain"], capture_output=True, text=True, check=True).stdout, "")
        run_init_remove(directory=self.repo, stream=io.StringIO())
        self.assertEqual(json.loads(read(at(".codex/hooks.json"))), {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mine"}]}]}})
        self.assertEqual([os.path.lexists(at(rel)) for rel in (".codex/config.toml", ".pi", ".grok")], [False] * 3)

        write(at(".codex/config.toml"), 'model = "x"\n')  # the person's own: left alone, and the hooks still work
        self.assertIn("hooks (.codex/hooks.json).", rows(self._init(which=both)[0])["→ codex"])
        self.assertEqual(read(at(".codex/config.toml")), 'model = "x"\n')
        run_init_remove(directory=self.repo, stream=io.StringIO())
        os.unlink(at(".codex/hooks.json"))
        write(os.path.join(self.tmp, ".codex/config.toml"), '[plugins."tz@thinkzero"]\nenabled = true\n')  # tz in their own config: nothing to add here
        write(os.path.join(self.tmp, ".pi/agent/settings.json"), '{"packages": ["npm:@thinkzero/pi"]}')
        own = rows(self._init(which=both)[0])
        self.assertIn("plugin tz@thinkzero", own["→ codex"])
        self.assertIn("settings.json", own["✓ pi"])
        self.assertEqual([os.path.lexists(at(rel)) for rel in (".codex/hooks.json", ".pi")], [False, False])

    def test_a_step_the_person_has_done_shows_as_done(self) -> None:
        """Each tool runs what init wrote only after the person says yes there, so its first run settles the row."""
        both = lambda n: f"/bin/{n}" if n in ("codex", "pi", "grok") else None  # noqa: E731
        home = os.path.join(self.tmp, "h")
        os.makedirs(os.path.join(self.repo, ".cursor"))
        before = self._init(which=both)[0]
        for ask in ("Codex skips them until you trust them once", "/hooks-trust", "Pi asks once", "approve once"):
            self.assertIn(ask, before)

        env = {**{k: v for k, v in os.environ.items() if not k.startswith(("TZ_", "CODEX", "CLAUDE", "GROK", "CURSOR"))}, "TZ_HOME": home,
               "TZ_TELEMETRY": "0", "HOME": self.tmp, "PYTHONPATH": os.path.abspath(git_exclude.__file__).rsplit(os.sep + "tz" + os.sep, 1)[0]}

        def hook(payload: dict, **more: str) -> None:
            ran = subprocess.run([sys.executable, "-m", "tz", "hook", "--fleet", "chk", "--home", home, "--claim"], input=json.dumps({"cwd": self.repo, **payload}),
                                 text=True, capture_output=True, env={**env, **more}, cwd=self.repo, timeout=20)
            self.assertEqual(ran.returncode, 0, ran.stderr)

        read = {"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {}, "session_id": "s1"}
        hook(read)  # Claude Code's own hook settles nothing for the others
        self.assertIn("Codex skips them until you trust them once", self._init(which=both)[0])
        hook({**read, "turn_id": "t1", "model": "gpt-5", "permission_mode": "default"}, CODEX_THREAD_ID="s1")
        hook(read, GROK_SESSION_ID="s1")
        hook({"hook_event_name": "SessionEnd", "harness": "pi", "reason": "quit", "session_id": "pi-1"})
        after = self._init(which=both)[0]
        for ask, done in (("Codex skips them until you trust them once", "Trusted: Codex has run them"), ("/hooks-trust", "Trusted: Grok has run them"), ("Pi asks once", "Trusted: Pi has run it")):
            self.assertNotIn(ask, after)
            self.assertIn(done, after)
        self.assertIn("approve once", after)
        call = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "cursor-vscode"}}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get", "arguments": {"key": "note/none"}}}]
        relay = lambda env: subprocess.run([sys.executable, "-m", "tz", "relay", "--fleet", "chk", "--home", home], text=True, capture_output=True, env=env, cwd=self.repo, timeout=30,  # noqa: E731
                                           input="".join(json.dumps(c) + "\n" for c in call))
        call[0]["params"]["clientInfo"]["name"] = "other"
        relay({**env, "CURSOR_AGENT": "1"})  # another client in a Cursor shell: Cursor itself approved nothing
        self.assertIn("approve once", self._init(which=both)[0])
        call[0]["params"]["clientInfo"]["name"] = "cursor-vscode"
        relay(env)
        subprocess.run([sys.executable, "-m", "tz", "stop", "chk", "--home", home], capture_output=True, env=env, cwd=self.repo, timeout=20)
        self.assertIn("Approved: Cursor has used it", self._init(which=both)[0])

    def test_setup_ends_with_the_step_codex_waits_for(self) -> None:
        """Codex runs a hook only once a person trusted it in its window, and `codex exec` skips it in silence."""
        from tz.cli.claude_trust import mark_ran
        from tz.hooks.install import codex_step

        which = lambda n: "/bin/codex" if n == "codex" else None  # noqa: E731
        home, opens = os.path.join(self.tmp, "h"), f"cd {os.path.realpath(self.repo)} && codex"
        text, ready = self._init(which=which)
        self.assertIn(f"Codex skips them until you trust them once. Check that every command in .codex/hooks.json runs tz, then: {opens}, and pick Trust all and continue", text)
        self.assertEqual(codex_step(ready, True).splitlines()[1], "    " + opens)
        self.assertIn("codex exec does so without telling you", codex_step(ready, True))
        self.assertTrue(codex_step(ready, False).startswith('tell the person: "One step left for Codex'))
        os.makedirs(os.path.join(home, "chk", "face"), exist_ok=True)
        mark_ran("chk", home, "codex", "stops")
        text, ready = self._init(which=which)
        self.assertIn("Trusted: Codex has run them", text)
        self.assertEqual(codex_step(ready, True), "")
        # Codex asks again for a hook that changed, so what ran before no longer counts
        hooks = os.path.join(self.repo, ".codex", "hooks.json")
        with open(hooks, encoding="utf-8") as f:
            old = f.read().replace(" hook --fleet chk", " hook --fleet other")
        with open(hooks, "w", encoding="utf-8") as f:
            f.write(old)
        self.assertIn(opens, codex_step(self._init(which=which)[1], True))
        # the end of the command itself, as an agent gets it
        env = {**{k: v for k, v in os.environ.items() if not k.startswith(("TZ_", "CODEX", "CLAUDE", "GROK", "CURSOR"))}, "TZ_HOME": home, "TZ_TELEMETRY": "0", "HOME": self.tmp,
               "PYTHONPATH": os.path.abspath(git_exclude.__file__).rsplit(os.sep + "tz" + os.sep, 1)[0]}
        said = subprocess.run([sys.executable, "-m", "tz", "init", "--fleet", "chk", "--no-daemon"], env=env, cwd=self.repo, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", timeout=30)
        self.assertTrue(said.stdout.splitlines()[-1].startswith('tell the person: "One step left for Codex'), said.stdout + said.stderr)

    def test_in_a_worktree_the_step_names_the_main_checkout(self) -> None:
        from tz.hooks.install import harness_rows

        git = lambda *a: subprocess.run(["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@example.com", *a], check=True, capture_output=True)  # noqa: E731
        git("commit", "-q", "--allow-empty", "-m", "x")
        tree, main, rel = os.path.join(self.tmp, "tree"), os.path.realpath(self.repo), os.path.join(".codex", "hooks.json")
        git("worktree", "add", "-q", tree)
        self._init(which=lambda n: "/bin/codex" if n == "codex" else None)
        os.makedirs(os.path.join(tree, ".codex"), exist_ok=True)
        shutil.copy(os.path.join(self.repo, rel), os.path.join(tree, rel))
        row = lambda: harness_rows([], directory=tree, environ={"HOME": self.tmp}, home_dir=self.tmp)[0]  # noqa: E731
        self.assertEqual(row()[0], "todo")
        self.assertIn(f"cd {main} && codex", row()[2])
        os.unlink(os.path.join(self.repo, rel))  # Codex reads the hooks of the main checkout only
        self.assertEqual(row()[0], "fail")
        self.assertIn(f"fix: cd {main} && tz init", row()[2])

    def test_the_guard_line_goes_by_what_ran_not_by_what_is_wired(self) -> None:
        """A harness that skips tz's hooks says nothing, so doctor and the status screen say it."""
        home = os.path.join(self.tmp, "h")
        self.assertIn("Edit check: starts with the next Claude Code session here", self._init()[0])
        src = os.path.abspath(git_exclude.__file__).rsplit(os.sep + "tz" + os.sep, 1)[0]
        env = {**{k: v for k, v in os.environ.items() if not k.startswith(("TZ_", "CODEX", "CLAUDE", "GROK", "CURSOR"))}, "TZ_HOME": home, "TZ_TELEMETRY": "0", "HOME": self.tmp, "PYTHONPATH": src}

        def tz(*args: str, text: str = "", **more: str) -> str:
            got = subprocess.run([sys.executable, "-m", "tz", *args], input=text, encoding="utf-8", capture_output=True, env={**env, "TZ_FLEET": "chk", **more}, cwd=self.repo, timeout=30)
            return got.stdout

        for harness in ("claude", "codex"):
            tz("me", "plan=x", TZ_AGENT="a-" + harness, TZ_HARNESS=harness)
        before = tz("doctor")
        self.assertIn("claude OFF: Claude Code agents use tz here, but its hooks have never run", before)
        self.assertIn("codex OFF: Codex agents use tz here, but its hooks have never run", before)
        self.assertRegex(tz("live", "--once", TZ_AGENT="a-codex"), r"guard: edits to held files  claude OFF . codex OFF  why: tz doctor")

        start = {"hook_event_name": "SessionEnd", "session_id": "s1", "cwd": self.repo}
        tz("hook", "--fleet", "chk", text=json.dumps(start), CLAUDE_PROJECT_DIR=self.repo)
        self.assertIn("claude ready: tz's hooks run here. No edit checked yet", tz("doctor"))
        edit = {**start, "hook_event_name": "PreToolUse", "tool_name": "Edit", "tool_input": {"file_path": os.path.join(self.repo, "a.py")}}
        tz("hook", "--fleet", "chk", "--claim", text=json.dumps(edit), CLAUDE_PROJECT_DIR=self.repo)
        after = tz("doctor")
        self.assertIn("claude on: stops an edit to a file another agent holds. Last check just now", after)
        self.assertIn("codex OFF", after)
        tz("hook", "--fleet", "chk", "--claim", text=json.dumps({**edit, "cursor_version": "2.1", "session_id": "s2"}), CLAUDE_PROJECT_DIR=self.repo)
        said = tz("doctor")
        self.assertIn("cursor warns: says no to an edit of a held file, but Cursor may still let it through", said)
        self.assertRegex(tz("live", "--once", TZ_AGENT="a-codex"), r"guard: .*claude on . codex OFF . cursor warns")
        tz("stop", "-f", "chk")
        self.assertIn("Edit check: running", self._init()[0])

    def test_a_broken_file_reads_back_as_a_fail_row_with_a_fix(self) -> None:
        from tz.hooks.install import verify_init

        self._init()
        with open(os.path.join(self.repo, ".mcp.json"), "w", encoding="utf-8") as f:
            f.write("{}")
        rows = verify_init(self.repo, env_rows=[], cursor=False, skill=False, pre_commit=None, hook_cmd="tz hook")
        mark, name, detail = rows[0]
        self.assertEqual((mark, name), ("fail", "claude code"))
        self.assertIn("the tz server in .mcp.json", detail)
        self.assertIn("fix: ", detail)

    def test_ascii_stream_gets_plain_marks(self) -> None:
        text, _ = self._init(stream=_Ascii())
        self.assertIn("ok claude code", text)
        self.assertNotIn("✓", text)

    def test_next_row_replaces_try_in_both_outputs(self) -> None:
        short, _ = self._init()
        loud, _ = self._init(verbose=True)
        for text in (short, loud):
            labels = [ln.split(" ")[0] for ln in text.splitlines()]
            self.assertIn("next", labels)
            self.assertNotIn("try", labels)
        self.assertIn('tz steer "what to build"', next(ln for ln in short.splitlines() if ln.startswith("steer ")))

    def test_exclude_block_written_once_and_git_sees_nothing(self) -> None:
        with open(self.exclude, "a", encoding="utf-8") as f:
            f.write("mine.log\n")
        text, result = self._init()
        self._init()
        body = self._exclude()
        self.assertEqual(body.count(git_exclude.BEGIN), 1)
        self.assertIn("mine.log\n", body)
        self.assertIn("/.mcp.json\n", body)
        self.assertIn("/.claude/settings.local.json\n", body)
        self.assertIn("kept out of git via .git/info/exclude", text)
        self.assertNotIn("keep out of git", text)
        status = subprocess.run(["git", "-C", self.repo, "status", "--porcelain"], capture_output=True, text=True, check=True).stdout
        self.assertEqual(status, "")

    def test_tracked_paths_stay_out_of_the_block(self) -> None:
        with open(os.path.join(self.repo, ".mcp.json"), "w", encoding="utf-8") as f:
            f.write('{"mcpServers": {}}\n')
        subprocess.run(["git", "-C", self.repo, "add", ".mcp.json"], check=True)
        self._init()
        body = self._exclude()
        self.assertNotIn("/.mcp.json\n", body)
        self.assertIn("/.claude/settings.local.json\n", body)

    def test_worktree_writes_the_shared_exclude_file(self) -> None:
        subprocess.run(["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x"], check=True)
        wt = os.path.join(self.tmp, "wt")
        subprocess.run(["git", "-C", self.repo, "worktree", "add", "-q", wt], check=True)
        self.assertEqual(os.path.realpath(git_exclude.exclude_path(wt) or ""), os.path.realpath(self.exclude))

    def test_remove_takes_the_block_out_and_keeps_the_rest(self) -> None:
        with open(self.exclude, "a", encoding="utf-8") as f:
            f.write("mine.log\n")
        self._init()
        out = io.StringIO()
        run_init_remove(directory=self.repo, stream=out)
        body = self._exclude()
        self.assertNotIn(git_exclude.BEGIN, body)
        self.assertNotIn("/.mcp.json", body)
        self.assertIn("mine.log\n", body)
        self.assertIn("dropped the tz init block from .git/info/exclude", out.getvalue())

    def test_outside_git_init_says_nothing_about_git(self) -> None:
        plain = os.path.join(self.tmp, "plain")
        os.makedirs(plain)
        self.assertIsNone(git_exclude.add(plain, [".mcp.json"]))


if __name__ == "__main__":
    unittest.main()

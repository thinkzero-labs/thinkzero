"""`tz init` reads back what it wrote, one row per harness, and keeps its local files out of git."""

from __future__ import annotations

import glob
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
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
        self.assertIn("Codex skips them until", self._init(which=both)[0])
        hook({**read, "turn_id": "t1", "model": "gpt-5", "permission_mode": "default"}, CODEX_THREAD_ID="s1")
        hook(read, GROK_SESSION_ID="s1")
        hook({"hook_event_name": "SessionEnd", "harness": "pi", "reason": "quit", "session_id": "pi-1"})
        after = self._init(which=both)[0]
        for ask, done in (("Codex skips them until", "Trusted: Codex has run them"), ("/hooks-trust", "Trusted: Grok has run them"), ("Pi asks once", "Trusted: Pi has run it")):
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

    def test_codex_says_nothing_when_it_skips_the_hooks_so_tz_does(self) -> None:
        """Codex runs a hook only once a person trusted it in its window, and `codex exec` skips it in silence."""
        from tz.cli.claude_trust import ran
        from tz.hooks.install import codex_step, harness_rows, wire_prompts

        which = lambda n: "/bin/codex" if n == "codex" else None  # noqa: E731
        home, main = os.path.join(self.tmp, "h"), os.path.realpath(self.repo)
        text, ready = self._init(which=which)
        self.assertIn("→ codex", text)
        opens = f"cd {shlex.quote(main)} && codex"
        self.assertIn(f"Codex skips them until you trust them once. Check that every command in .codex/hooks.json runs tz, then: cd {shlex.quote(self.repo)} && codex, and pick Trust all and continue", text)
        self.assertEqual(codex_step(ready, True).splitlines()[1], f"    cd {shlex.quote(self.repo)} && codex")
        self.assertIn("codex exec does so without telling you", codex_step(ready, True))
        self.assertTrue(codex_step(ready, False).startswith('tell the person: "One step left for Codex'))

        src = os.path.abspath(git_exclude.__file__).rsplit(os.sep + "tz" + os.sep, 1)[0]
        env = {**{k: v for k, v in os.environ.items() if not k.startswith(("TZ_", "CODEX", "CLAUDE", "GROK", "CURSOR"))}, "TZ_HOME": home, "TZ_TELEMETRY": "0", "HOME": self.tmp, "PYTHONPATH": src}

        def tz(*args: str, text: str = "", at: str = self.repo, **more: str) -> subprocess.CompletedProcess:
            return subprocess.run([sys.executable, "-m", "tz", *args], input=text, encoding="utf-8", capture_output=True, env={**env, **more}, cwd=at, timeout=30)

        def git(*args: str, **more: str) -> subprocess.CompletedProcess:
            return subprocess.run(["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@example.com", *args], encoding="utf-8", capture_output=True, env={**env, **more}, timeout=30)

        said = "tz: Codex skipped tz's hooks in this session"
        self.assertIn(f"Codex skips them until you trust them once. Check that every command in .codex/hooks.json runs tz, then: {opens}, and pick Trust all and continue", tz("doctor", TZ_FLEET="chk").stdout)
        first = tz("me", "plan=x", CODEX_THREAD_ID="t1")
        self.assertIn(said, first.stderr)
        self.assertIn(opens, first.stderr)
        self.assertNotIn(said, first.stdout)
        self.assertNotIn(said, tz("me", "plan=y", CODEX_THREAD_ID="t1").stderr)  # once a session
        self.assertNotIn(said, tz("me", "plan=x", "--json", CODEX_THREAD_ID="t2").stderr)  # a program reads this
        self.assertNotIn(said, tz("me", "plan=x", CLAUDE_CODE_SESSION_ID="c1", CODEX_THREAD_ID="t2").stderr)  # another tool, opened from a Codex shell
        self.assertNotIn(said, tz("me", "plan=x").stderr)
        from tz.runner.host import fleet_join
        from tz.runner.keep import running

        fleet_join({"seat": "hosty", "harness": "codex", "session": "t8", "env": {**env, "TZ_FLEET": "chk", "TZ_AGENT": "hosty"}, "cwd": self.repo})
        os.makedirs(os.path.join(home, "chk", "host"))
        with open(os.path.join(home, "chk", "host", "hosty.json"), "w", encoding="utf-8") as f:
            json.dump({"seat": "hosty", "session": "t8", "harness": "codex", "cwd": self.repo}, f)
        full = said + ", so your edits are not claimed and mail does not reach you by itself. Before"
        off = tz("brief", CODEX_THREAD_ID="t8").stderr  # tz host's own join did not use up the one notice
        self.assertIn(full, off)  # no tz host runs, so nothing brings its mail
        self.assertIn("For your mail: tz recv", off)

        def notice() -> str:
            for f in glob.glob(os.path.join(home, "*", "face", "heard", "codex-*.json")):
                os.unlink(f)  # said once a session
            return tz("me", "plan=x", CODEX_THREAD_ID="t8").stderr

        run = subprocess.Popen([sys.executable, "-m", "tz", "host", "run", "--fleet", "chk", "--poll", "0.2"], cwd=self.repo, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               env={**env, "TZ_HOST_NOTIFY": "true", "CODEX_HOME": os.path.join(self.tmp, "no-codex")})
        self.addCleanup(lambda: run.poll() is None and (run.terminate(), run.wait(30)))
        for _ in range(200):
            if running(os.path.join(home, "chk", "host")):
                break
            time.sleep(0.1)
        on = notice()
        self.assertIn(said + ", so your edits are not claimed. Before", on)
        self.assertNotIn("mail", on.split("Tell the person")[0])  # tz host brings it
        run.kill()  # no clean stop
        run.wait(30)
        self.assertIn(full, notice())
        call = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "codex-mcp-client"}}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "put", "arguments": {"key": "note/a", "fact": "x"}, "_meta": {"threadId": "t3"}}}]
        self.assertIn(said, tz("relay", "--fleet", "chk", text="".join(json.dumps(c) + "\n" for c in call)).stdout)
        with open(os.path.join(self.repo, "a.py"), "w", encoding="utf-8") as f:
            f.write("1\n")
        git("add", "a.py")
        done = git("commit", "-qm", "a", CODEX_THREAD_ID="t4")  # a run that never calls tz hears it here
        self.assertEqual((done.returncode, done.stderr.count(said)), (0, 1), done.stderr)
        tree = os.path.join(self.tmp, "tree")
        self.assertEqual(git("worktree", "add", "-q", tree).returncode, 0)
        self.assertIn(opens, tz("me", "plan=x", at=tree, CODEX_THREAD_ID="t5").stderr)  # the main checkout's hooks run there

        edit = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "ls"}, "turn_id": "u1", "session_id": "t6", "cwd": self.repo}
        tz("hook", "--fleet", "chk", "--claim", text=json.dumps(edit))  # the person trusted them
        self.assertNotIn(said, tz("me", "plan=x", CODEX_THREAD_ID="t6").stderr)
        text, ready = self._init(which=which)
        self.assertIn("Trusted: Codex has run them", text)
        self.assertEqual(codex_step(ready, True), "")
        # a second clone that shares the fleet has a hooks file of its own, and Codex asks for it there
        clone = os.path.join(self.tmp, "clone")
        subprocess.run(["git", "clone", "-q", self.repo, clone], check=True, capture_output=True)
        there = lambda: run_init(directory=clone, fleet="chk", home=home, no_daemon=True, stream=io.StringIO(), environ={"HOME": self.tmp}, home_dir=self.tmp, which_fn=which)  # noqa: E731
        self.assertRegex(codex_step(there(), True), r"/clone.? && codex")  # a folder with a space is quoted
        self.assertIn("Trusted: Codex has run them", self._init(which=which)[0])
        self.assertNotIn(said, tz("brief", at=clone, CODEX_THREAD_ID="t6").stderr)  # its hooks run in the first clone
        self.assertIn(said, tz("brief", at=clone, CODEX_THREAD_ID="t7").stderr)
        tz("hook", "--fleet", "chk", "--claim", text=json.dumps({**edit, "cwd": clone}), at=clone)
        self.assertEqual(codex_step(there(), True), "")
        # Codex asks again for a hook that changed, so what ran before no longer counts
        hooks = os.path.join(self.repo, ".codex", "hooks.json")
        with open(hooks, encoding="utf-8") as f:
            old = f.read().replace(" hook --fleet chk", " hook --fleet other")
        with open(hooks, "w", encoding="utf-8") as f:
            f.write(old)
        self.assertIn("Codex skips them until", self._init(which=which)[0])
        # the same when `tz prompts` is what writes the changed hook, and a worktree with no hooks file of its own goes by the main checkout
        row = lambda: next(r for r in harness_rows([{"name": "codex", "installed": True}], directory=tree, environ={"HOME": self.tmp}, home_dir=self.tmp, ran=ran("chk", home)) if r[1] == "codex")  # noqa: E731
        os.unlink(os.path.join(tree, ".codex", "hooks.json"))
        self.assertEqual(row()[0], "todo")
        tz("hook", "--fleet", "chk", "--claim", text=json.dumps(edit))
        self.assertEqual(row()[0], "ok")
        wire_prompts(self.repo, "chk", home, True)  # adds a hook of its own and leaves the edit check as it was
        self.assertEqual(row()[0], "ok")
        with open(hooks, "w", encoding="utf-8") as f:
            f.write(old)
        wire_prompts(self.repo, "chk", home, True)
        self.assertEqual(row()[0], "todo")
        tz("stop", "-f", "chk")

    def test_the_guard_line_goes_by_what_ran_not_by_what_is_wired(self) -> None:
        """A harness that skips tz's hooks says nothing, so doctor and the status screen say it."""
        home = os.path.join(self.tmp, "h")
        self.assertIn("Edit check: starts with the next edit, in open sessions too", self._init()[0])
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
        # Codex edits from its shell too, and Pi's extension runs `tz claim --solo` before each edit and blocks a refused one
        shell = {**start, "hook_event_name": "PreToolUse", "tool_name": "Bash", "turn_id": "t1", "session_id": "s3"}
        tz("hook", "--fleet", "chk", "--claim", text=json.dumps({**shell, "tool_input": {"command": "git status"}}))
        self.assertIn("codex ready: ", tz("doctor"))
        tz("hook", "--fleet", "chk", "--claim", text=json.dumps({**shell, "tool_input": {"command": "echo 1 >> b.py"}}))
        def pi(file: str, **env: str) -> None:
            tz("claim", "--solo", file, "pi: x", TZ_AGENT="a-pi", TZ_HARNESS="pi", **env)

        pi("c.py")  # typed in Pi's shell: no edit waits for it
        pi("d.py", TZ_EDIT_CHECK_BY=str(int(time.time() * 1000)))  # answered too late to stop the edit
        self.assertNotIn("pi on", tz("doctor"))
        pi("e.py", TZ_EDIT_CHECK_BY=str(int(time.time() * 1000) + 30_000))
        said = tz("doctor")
        for harness in ("codex", "pi"):
            self.assertIn(f"{harness} on: stops an edit to a file another agent holds. Last check just now", said)
        tz("stop", "-f", "chk")
        self.assertIn("Edit check: running", self._init()[0])

    def test_doctor_says_when_the_hook_that_wakes_an_idle_session_is_gone(self) -> None:
        from tz.cli.output import run_doctor

        def wake(at: str = self.repo) -> list[str]:
            out = io.StringIO()
            run_doctor("chk", os.path.join(self.tmp, "h"), cwd=at, out=out)
            return [line for line in out.getvalue().splitlines() if line.startswith("wake")]

        def cut(path: str) -> None:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            data["hooks"]["Stop"] = [e for e in data["hooks"]["Stop"] if "--wake" not in json.dumps(e)]
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f)

        self.assertEqual(wake(), [])  # nothing is wired here, so nothing is missing
        which = lambda n: "/bin/codex" if n == "codex" else None  # noqa: E731
        self._init(which=which)
        self.assertEqual(wake(), [])
        for rel, name in ((".claude/settings.local.json", "claude"), (".codex/hooks.json", "codex")):
            cut(os.path.join(self.repo, rel))
            self.assertEqual(wake(), [f"wake     {name}: mail does not wake an idle session, because the Stop hook with --wake is missing from {rel}. Put it back: tz init"])
            self._init(which=which)
            self.assertEqual(wake(), [])
        # in a worktree Codex runs the main checkout's hooks, and never the copy beside them
        tree, rel = os.path.join(self.tmp, "tree"), os.path.join(".codex", "hooks.json")
        subprocess.run(["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.hooksPath=/dev/null", "commit", "-q", "--allow-empty", "-m", "x"], check=True)
        subprocess.run(["git", "-C", self.repo, "worktree", "add", "-q", tree], check=True, capture_output=True)
        os.makedirs(os.path.join(tree, ".codex"), exist_ok=True)
        shutil.copy(os.path.join(self.repo, rel), os.path.join(tree, rel))
        cut(os.path.join(tree, rel))
        self.assertEqual(wake(tree), [])
        cut(os.path.join(self.repo, rel))
        main = os.path.realpath(self.repo)
        self.assertEqual(wake(tree), [f"wake     codex: mail does not wake an idle session, because the Stop hook with --wake is missing from {main}/.codex/hooks.json. Put it back: cd {shlex.quote(main)} && tz init"])
        self._init(which=which)
        self.assertEqual(wake(tree), [])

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

    def test_next_row_leaves_out_a_harness_that_needs_a_login(self) -> None:
        def row(*found: str) -> str:
            text, _ = self._init(which=lambda n: f"/bin/{n}" if n in found else None)
            return next(ln for ln in text.splitlines() if ln.startswith("next "))

        self.assertIn("open your agent here", row("codex"))
        self.assertIn("open Cursor here", row("codex", "cursor"))  # Cursor's login is never checked, so it stays
        os.makedirs(os.path.join(self.tmp, ".codex"))
        with open(os.path.join(self.tmp, ".codex", "auth.json"), "w", encoding="utf-8") as f:
            f.write("{}")
        self.assertIn("open Codex here", row("codex", "pi"))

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
        text, _ = self._init()
        body = self._exclude()
        self.assertNotIn("/.mcp.json\n", body)
        self.assertIn("/.claude/settings.local.json\n", body)
        flat = " ".join(text.split())  # a row wraps at the screen's width
        self.assertIn("kept out of git via .git/info/exclude: fleet_program.py, .claude/", flat)
        self.assertIn("tracked init also wrote .mcp.json. This repo's git tracks it, so init cannot keep it out. It can hold paths on this computer: leave tz's lines out of your commits", flat)
        self.assertIn("kept out of git via .git/info/exclude, but for the tracked ones below", " ".join(self._init(verbose=True)[0].split()))

    def test_a_reader_that_leaves_early_gets_no_error_line(self) -> None:
        """`tz init | head -1`: setup stands, and init ends like any Unix filter."""
        src = os.path.abspath(git_exclude.__file__).rsplit(os.sep + "tz" + os.sep, 1)[0]
        env = {**{k: v for k, v in os.environ.items() if not k.startswith("TZ_")}, "TZ_HOME": os.path.join(self.tmp, "h"), "TZ_TELEMETRY": "0", "HOME": self.tmp, "PYTHONPATH": src}
        r, w = os.pipe()
        os.close(r)
        try:
            p = subprocess.run([sys.executable, "-m", "tz", "init", "--fleet", "chk", "--no-daemon"], stdin=subprocess.DEVNULL, stdout=w, stderr=subprocess.PIPE, encoding="utf-8", env=env, cwd=self.repo, timeout=30)
        finally:
            os.close(w)
        self.assertEqual((p.returncode, p.stderr), (141, ""))
        self.assertIn("/.mcp.json\n", self._exclude())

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

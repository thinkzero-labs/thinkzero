"""A claim ends at tz done, but the branch lives until it merges. tz claim, the edit hook and tz brief name another seat's unmerged branch on the file."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

from tz.cli.unmerged import _stands, footprint
from tz.daemon.autostart import resolve_repo_fleet
from tz.daemon.paths import fleet_dir
from tz.hooks.install import CURSOR_EVENTS, _cursor_hooks

from . import test_world_cli as base  # a class imported by name would run its tests twice


class UnmergedBranch(base.WorldTest):
    def test_claim_names_another_seats_unmerged_branch_until_it_merges(self) -> None:
        main, home = os.path.join(self.tmp, "main"), os.path.join(self.tmp, "home")
        os.makedirs(home)
        base.TestRepoFleet._commit_repo(self, main)  # type: ignore[arg-type]
        base._git(main, "branch", "-M", "main")
        with open(os.path.join(main, "SKILL.md"), "w", encoding="utf-8") as handle:
            handle.write("brief shows offers.\n")
        base._git(main, "add", "SKILL.md")
        base._git(main, "commit", "-qm", "skill")
        a, b = os.path.join(self.tmp, "wt-a"), os.path.join(self.tmp, "wt-b")
        base._git(main, "worktree", "add", "-q", "-b", "feat-a", a)
        base._git(main, "worktree", "add", "-q", "-b", "feat-b", b)

        def tz(seat: str, cwd: str, *args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, "-m", "tz", *args], cwd=cwd, env={**self._env(home, seat), "TZ_HOME": home},
                                  capture_output=True, text=True, encoding="utf-8", timeout=30)

        # ann claims and edits SKILL.md, and also edits notes.md, which she never claims
        self.assertEqual(tz("ann", a, "claim", "SKILL.md", "brief text").returncode, 0, "claim")
        self._track(resolve_repo_fleet(main)[0], home)
        with open(os.path.join(a, "SKILL.md"), "a", encoding="utf-8") as handle:
            handle.write("brief shows facts.\n")
        with open(os.path.join(a, "notes.md"), "w", encoding="utf-8") as handle:
            handle.write("why\n")
        base._git(a, "add", "SKILL.md", "notes.md")
        base._git(a, "commit", "-qm", "facts")
        done = tz("ann", a, "done", "brief shows facts")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

        # bob, on his own branch, claims both files after ann released hers
        claim = tz("bob", b, "claim", "SKILL.md", "notes.md", "offer text")
        self.assertEqual(claim.returncode, 0, claim.stdout + claim.stderr)
        warned = [line for line in claim.stdout.splitlines() if line.startswith("unmerged:")]
        self.assertEqual(len(warned), 1, claim.stdout)
        self.assertIn("ann changed SKILL.md, notes.md on branch feat-a", warned[0])
        self.assertIn("not in main here", warned[0])
        self.assertRegex(warned[0], r"\(\w{7}, \d+[smh] ago\)")

        # while bob holds the files, his brief says it too, and never as a raw branch/ fact
        brief = tz("bob", b, "brief")
        self.assertIn("unmerged: ann changed SKILL.md, notes.md on branch feat-a", brief.stdout)
        self.assertNotIn("fact branch/", brief.stdout)

        # bob's first edit of SKILL.md says it once; the next edit stays quiet
        def edit(path: str) -> str:
            payload = json.dumps({"session_id": "bob-unmerged", "tool_name": "Edit", "tool_input": {"file_path": path}, "cwd": b})
            run = subprocess.run([sys.executable, "-m", "tz", "hook", "--fleet", resolve_repo_fleet(main)[0], "--home", home], input=payload, cwd=b,
                                 env={**self._env(home, "bob"), "TZ_HOME": home}, capture_output=True, text=True, encoding="utf-8", timeout=30)
            self.assertEqual(run.returncode, 0, run.stderr)
            return json.loads(run.stdout)["hookSpecificOutput"]["additionalContext"] if run.stdout.strip() else ""

        first = edit(os.path.join(b, "SKILL.md"))
        self.assertIn("unmerged: ann changed SKILL.md on branch feat-a", first)
        self.assertNotIn("unmerged:", edit(os.path.join(b, "SKILL.md")))
        self.assertEqual(tz("bob", b, "done", "SKILL.md", "notes.md").returncode, 0)

        # ann's own claim does not warn her about her own branch
        mine = tz("ann", a, "claim", "SKILL.md", "more")
        self.assertNotIn("unmerged:", mine.stdout)
        self.assertEqual(tz("ann", a, "done", "SKILL.md").returncode, 0)

        # once feat-a is in main, the warning goes away
        base._git(main, "merge", "-q", "--no-edit", "feat-a")
        again = tz("bob", b, "claim", "SKILL.md", "offer text")
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertNotIn("unmerged:", again.stdout)

    def test_done_on_the_default_branch_writes_no_branch_record(self) -> None:
        main, home = os.path.join(self.tmp, "main"), os.path.join(self.tmp, "home")
        os.makedirs(home)
        base.TestRepoFleet._commit_repo(self, main)  # type: ignore[arg-type]
        base._git(main, "branch", "-M", "main")

        def tz(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, "-m", "tz", *args], cwd=main, env={**self._env(home, "ann"), "TZ_HOME": home},
                                  capture_output=True, text=True, encoding="utf-8", timeout=30)

        self.assertEqual(tz("claim", "a.txt", "edit").returncode, 0)
        self._track(resolve_repo_fleet(main)[0], home)
        with open(os.path.join(main, "a.txt"), "a", encoding="utf-8") as handle:
            handle.write("b\n")
        base._git(main, "commit", "-qam", "b")
        self.assertEqual(tz("done", "edit a").returncode, 0)
        self.assertEqual(tz("get", "branch/").returncode, 1)

    def test_two_seats_that_never_run_tz_still_hear_a_changed_definition(self) -> None:
        main, home = os.path.join(self.tmp, "main"), os.path.join(self.tmp, "home")
        os.makedirs(home)
        base.TestRepoFleet._commit_repo(self, main)  # type: ignore[arg-type]
        base._git(main, "branch", "-M", "main")

        def write(folder: str, name: str, text: str) -> None:
            with open(os.path.join(folder, name), "w", encoding="utf-8") as handle:
                handle.write(text)

        write(main, "lib.py", "def key_of(a):\n    return a\n")
        write(main, "app.py", "from lib import key_of\nprint(key_of(1))\n")
        base._git(main, "add", "lib.py", "app.py")
        base._git(main, "commit", "-qm", "lib")
        a, b = os.path.join(self.tmp, "wt-a"), os.path.join(self.tmp, "wt-b")
        base._git(main, "worktree", "add", "-q", "-b", "feat-a", a)
        base._git(main, "worktree", "add", "-q", "-b", "feat-b", b)
        fleet = resolve_repo_fleet(main)[0]
        self.assertEqual(subprocess.run([sys.executable, "-m", "tz", "put", "note/start", "x"], cwd=main, env={**self._env(home, "lead"), "TZ_HOME": home, "TZ_FLEET": fleet}, capture_output=True, timeout=30).returncode, 0)
        self._track(fleet, home)

        def hook(seat: str, cwd: str, event: str, name: str = "") -> str:
            """The hook as `tz init` wires it. Nothing here runs a tz verb."""
            said = {"tool_name": "Edit", "tool_input": {"file_path": os.path.join(cwd, name)}} if name else {}
            run = subprocess.run([sys.executable, "-m", "tz", "hook", "--claim", "--fleet", fleet, "--home", home], input=json.dumps({"session_id": f"s-{seat}", "hook_event_name": event, "cwd": cwd, **said}),
                                 cwd=cwd, env={**self._env(home, seat), "TZ_HOME": home}, capture_output=True, text=True, encoding="utf-8", timeout=30)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertLessEqual(run.stdout.count("\n"), 1, run.stdout)  # one JSON answer, whatever it had to say
            return json.loads(run.stdout)["hookSpecificOutput"]["additionalContext"] if run.stdout.strip() and name else ""

        def branches() -> list[str]:
            with open(os.path.join(fleet_dir(fleet, home), "log.jsonl"), encoding="utf-8") as handle:
                return [ev["body"]["key"] for ev in map(json.loads, handle) if ev["kind"] == "claim" and str(ev["body"].get("key")).startswith("branch/")]

        write(b, "app.py", "from lib import key_of\nprint(key_of(2))\n")
        base._git(b, "commit", "-qam", "somebody's commit, with git only")
        time.sleep(1.1)  # git keeps whole seconds
        self.assertEqual(hook("ann", a, "PreToolUse", "lib.py"), "")
        write(a, "lib.py", "def key_of(a, b):\n    return a, b\n")
        hook("ann", a, "Stop")
        self.assertEqual(branches(), [])  # not committed: the file stays hers and there is nothing to read yet
        self.assertEqual(hook("bob", b, "PreToolUse", "app.py"), "")
        base._git(a, "commit", "-qam", "key_of takes b")
        hook("ann", a, "Stop")
        self.assertEqual(branches(), ["branch/ann/feat-a"])
        hook("ann", a, "Stop")
        self.assertEqual(branches(), ["branch/ann/feat-a"])  # a turn that committed nothing writes nothing

        told = hook("bob", b, "PreToolUse", "app.py")
        self.assertIn("uses: app.py uses key_of, which ann changed to `def key_of(a, b):` in lib.py on branch feat-a", told)
        self.assertEqual(hook("bob", b, "PreToolUse", "app.py"), "")  # once
        self.assertIn("unmerged: ann changed lib.py on branch feat-a", hook("bob", b, "PreToolUse", "lib.py"))
        self.assertEqual(hook("ann", a, "PreToolUse", "lib.py"), "")  # never about her own branch
        hook("bob", b, "Stop")
        self.assertEqual(branches(), ["branch/ann/feat-a"])  # bob claimed app.py and left it as it was: the commit before his claim is not his

        # a Cursor chat, where Cursor's own hook says a new direction: this one leaves that to it and still tells the rest
        _cursor_hooks(b, f"tz hook --fleet {fleet}", dict.fromkeys(CURSOR_EVENTS, True))
        chat = {"session_id": "s-cur", "conversation_id": "s-cur", "cursor_version": "3.1", "cwd": b}
        env = {**self._env(home, "cur"), "TZ_HOME": home}

        def cursor(event: str, *flags: str, **more: object) -> str:
            run = subprocess.run([sys.executable, "-m", "tz", "hook", *flags, "--fleet", fleet, "--home", home], input=json.dumps({**chat, "hook_event_name": event, **more}),
                                 cwd=b, env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)
            self.assertEqual(run.returncode, 0, run.stderr)
            return run.stdout

        cursor("sessionStart", "--cursor")
        cursor("postToolUse", "--cursor", tool_name="Read")
        self.assertEqual(subprocess.run([sys.executable, "-m", "tz", "steer", "freeze main", "-f", fleet], cwd=main, env={**self._env(home, "lead"), "TZ_HOME": home}, capture_output=True, timeout=30).returncode, 0)
        told = cursor("PreToolUse", "--claim", tool_name="Edit", tool_input={"file_path": os.path.join(b, "app.py")})
        self.assertIn("uses: app.py uses key_of", told)
        self.assertNotIn("freeze main", told)
        self.assertIn("freeze main", cursor("postToolUse", "--cursor", tool_name="Edit"))

        def free(name: str) -> None:
            for args in (["claim", name, "x"], ["done", name]):
                ran = subprocess.run([sys.executable, "-m", "tz", *args], cwd=a, env={**self._env(home, "ann"), "TZ_HOME": home, "TZ_FLEET": fleet}, capture_output=True, text=True, timeout=30)
                self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)

        free("one.py")
        said = branches()
        free("two.py")
        self.assertEqual(branches(), said)  # the same commit and paths: freeing files one by one writes the branch once
        write(a, "lib.py", "def key_of(a, b, c):\n    return a, b, c\n")
        base._git(a, "commit", "-qam", "key_of takes c")
        free("two.py")
        self.assertEqual(branches(), [*said, "branch/ann/feat-a"])  # a new commit is written
        now = json.dumps(footprint(a), ensure_ascii=False, separators=(",", ":"))
        self.assertTrue(_stands(fleet, home, "branch/ann/feat-a", now))
        self.assertFalse(_stands(fleet, home, "branch/ann/feat-a", now, time.time() + 90_000))  # a day on it is written again: a clone without the commit drops the line by age

    def test_another_copy_is_a_note_and_a_changed_name_is_said_where_it_is_used(self) -> None:
        main, home = os.path.join(self.tmp, "main"), os.path.join(self.tmp, "home")
        os.makedirs(home)
        base.TestRepoFleet._commit_repo(self, main)  # type: ignore[arg-type]
        base._git(main, "branch", "-M", "main")

        def write(folder: str, name: str, text: str) -> None:
            with open(os.path.join(folder, name), "w", encoding="utf-8") as handle:
                handle.write(text)

        write(main, "lib.py", "def key(a):\n    return a\n\n\n\n\n\ndef other():\n    return 1\n")
        write(main, "app.py", "from lib import key\nprint(key(1))\n")
        base._git(main, "add", "lib.py", "app.py")
        base._git(main, "commit", "-qm", "lib")
        a, b, clone = (os.path.join(self.tmp, n) for n in ("wt-a", "wt-b", "clone"))
        base._git(main, "worktree", "add", "-q", "-b", "feat-a", a)
        base._git(main, "worktree", "add", "-q", "-b", "feat-b", b)
        base._git(self.tmp, "clone", "-q", main, clone)
        fleet = resolve_repo_fleet(main)[0]

        def tz(seat: str, cwd: str, *args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, "-m", "tz", *args], cwd=cwd, env={**self._env(home, seat), "TZ_HOME": home, "TZ_FLEET": fleet},
                                  capture_output=True, text=True, encoding="utf-8", timeout=30)

        def hook(seat: str, cwd: str, name: str) -> int:
            payload = json.dumps({"session_id": f"s-{seat}", "hook_event_name": "PreToolUse", "tool_name": "Edit", "tool_input": {"file_path": os.path.join(cwd, name)}, "cwd": cwd})
            run = subprocess.run([sys.executable, "-m", "tz", "hook", "--claim", "--fleet", fleet, "--home", home], input=payload, cwd=cwd,
                                 env={**self._env(home, seat), "TZ_HOME": home}, capture_output=True, text=True, encoding="utf-8", timeout=30)
            return run.returncode

        # ann holds lib.py in her worktree. In bob's worktree that is a note; in ann's own folder it stops cat
        self.assertEqual(tz("ann", a, "claim", "lib.py", "key takes b").returncode, 0)
        self._track(fleet, home)
        for args in (("claim", "lib.py", "other"), ("claim", "--solo", "lib.py", "other")):
            got = tz("bob", b, *args)
            self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
            self.assertIn("note: ann has lib.py in ", got.stdout)
            self.assertNotIn("overlap:", got.stdout)
            self.assertEqual(tz("bob", b, "done", "lib.py").returncode, 0)
        self.assertEqual(tz("bob", b, "claim", ".", "all of it").returncode, 0)  # a folder is a copy too
        self.assertEqual(tz("bob", b, "claim", "new.py", "create it").returncode, 0)
        self.assertEqual(tz("ann", a, "claim", "new.py", "create it").returncode, 3)  # neither has it yet: two new files do not merge
        tz("ann", a, "done", "new.py")
        self.assertEqual(tz("bob", b, "done", ".", "new.py").returncode, 0)
        # the hook lets bob edit his copy without a word, and the meeting is on the log once, for whoever asks
        met = lambda: json.loads(tz("dan", b, "find", "claim.overlap", "--about", "lib.py", "--limit", "50").stdout or "[]")
        before = len(met())
        for _ in range(2):
            self.assertEqual(hook("bob", b, "lib.py"), 0)
        rows = sorted(met(), key=lambda r: r["seq"])
        self.assertEqual(len(rows), before + 1)
        body = tz("dan", b, "read", rows[-1]["address"]).stdout
        for said in ("claim.overlap", '"ann"', '"apart"', os.path.realpath(a), os.path.realpath(b)):
            self.assertIn(said, body.replace('\\"', '"'))
        tz("bob", b, "done", "lib.py")
        self.assertEqual(tz("cat", a, "claim", "lib.py", "other").returncode, 3)
        tz("cat", a, "done", "lib.py")
        self.assertEqual(hook("cat", a, "lib.py"), 2)

        # --block asks for more: it stops a claim in every copy
        tz("ann", a, "done", "lib.py")
        self.assertEqual(tz("ann", a, "claim", "--block", "lib.py", "key takes b").returncode, 0)
        self.assertNotEqual(tz("bob", b, "claim", "lib.py", "other").returncode, 0)
        self.assertEqual(hook("bob", b, "lib.py"), 2)

        tz("ann", a, "done", "lib.py")
        self.assertEqual(tz("ann", a, "claim", "lib.py", "key takes b").returncode, 0)

        # a contract about lib.py reaches the seat that claims app.py, which imports it, and nobody else
        tz("ann", a, "put", "contract/key", "key() returns cents", "--about", "lib.py")
        self.assertIn("contract/key, about lib.py, which app.py imports: key() returns cents", tz("bob", b, "claim", "app.py", "a call").stdout)
        write(b, "f.py", "x = 'lib'\n")
        self.assertNotIn("contract/key", tz("bob", b, "claim", "f.py", "no import").stdout)
        self.assertEqual(tz("bob", b, "claim", "lib.py", "itself").stdout.count("contract/key"), 1)
        self.assertEqual(tz("bob", b, "done", "app.py", "f.py", "lib.py").returncode, 0)

        # ann changes key() and commits. app.py calls it, and no file is shared
        write(a, "lib.py", "def key(a, b):\n    return a\n\n\n\n\n\ndef other():\n    return 1\n")
        base._git(a, "commit", "-qam", "key takes b")
        self.assertEqual(tz("ann", a, "done", "key takes b").returncode, 0)
        lib = tz("bob", b, "claim", "lib.py", "other").stdout
        self.assertIn("Git merges it with your branch cleanly.", lib)
        self.assertNotIn("uses:", lib)  # the file that defines it is not a use of it
        app = tz("bob", b, "claim", "app.py", "one more call").stdout
        self.assertIn("uses: app.py uses key, which ann changed to `def key(a, b):` in lib.py on branch feat-a", app)
        self.assertIn("uses: app.py uses key", tz("bob", b, "brief").stdout)
        write(b, "caller.py", "import lib\nlib.key(3)\n")  # a new file git does not track yet
        self.assertIn("uses: caller.py uses key", tz("bob", b, "claim", "caller.py", "new").stdout)
        write(b, "app.py", "from lib import key\nprint(key(1), key(2))\n")
        base._git(b, "commit", "-qam", "one more call")
        self.assertIn("uses: app.py uses key", tz("bob", b, "done", "one more call").stdout)

        # fay runs no tz command: the edit hook says it on her first edit of a file that uses key, once, and stays quiet elsewhere
        def edit(name: str) -> str:
            payload = json.dumps({"session_id": "s-fay", "hook_event_name": "PreToolUse", "tool_name": "Edit", "tool_input": {"file_path": os.path.join(b, name)}, "cwd": b})
            run = subprocess.run([sys.executable, "-m", "tz", "hook", "--fleet", fleet, "--home", home], input=payload, cwd=b,
                                 env={**self._env(home, "fay"), "TZ_HOME": home}, capture_output=True, text=True, encoding="utf-8", timeout=30)
            self.assertEqual(run.returncode, 0, run.stderr)
            return run.stdout

        self.assertIn("uses: app.py uses key, which ann changed to `def key(a, b):` in lib.py on branch feat-a", edit("app.py"))
        self.assertNotIn("uses:", edit("app.py") + edit("f.py") + edit("lib.py"))
        self.assertIn("uses: caller.py uses key", edit("caller.py"))
        again = lambda text: [tz("ann", a, *args).returncode for args in (("claim", "lib.py", text), ("done", text))]
        self.assertEqual(again("key takes b"), [0, 0])  # a newer record that changed nothing more
        self.assertNotIn("uses:", edit("app.py"))
        write(a, "lib.py", "def key(a, b, c):\n    return a\n\n\n\n\n\ndef other():\n    return 1\n")
        base._git(a, "commit", "-qam", "key takes c too")
        self.assertEqual(again("key takes c"), [0, 0])
        self.assertIn("`def key(a, b, c):`", edit("app.py"))  # changed again: said again
        write(a, "lib.py", "def key(a, b):\n    return a\n\n\n\n\n\ndef other():\n    return 1\n")
        base._git(a, "commit", "-qam", "back to two")
        self.assertEqual(again("key takes b"), [0, 0])

        # a clone that never fetched ann's commit, as on another machine, is told from the record alone
        far = tz("dee", clone, "claim", "app.py", "lib.py", "far").stdout
        self.assertIn("unmerged: ann changed lib.py on branch feat-a", far)
        self.assertIn("Its commit is not in this clone", far)
        self.assertIn("uses: app.py uses key, which ann changed to `def key(a, b):` in lib.py", far)

        # a local trunk that is not main already holds ann's branch, so a branch cut from it hears nothing
        trunk = os.path.join(self.tmp, "wt-trunk")
        base._git(main, "worktree", "add", "-q", "-b", "trunk", trunk, "feat-a")
        quiet = tz("eve", trunk, "claim", "app.py", "lib.py", "on the trunk").stdout
        self.assertNotIn("ann changed", quiet)

        # a branch cut from the trunk names its own files, not what the trunk has ahead of main
        late = os.path.join(self.tmp, "wt-late")
        base._git(main, "worktree", "add", "-q", "-b", "late", late, "trunk")
        write(late, "app.py", "from lib import key\nprint(key(1, 2))\n")
        base._git(late, "commit", "-qam", "both arguments")
        self.assertEqual(tz("eve", late, "done", "both arguments").returncode, 0)
        self.assertEqual(json.loads(tz("eve", late, "get", "branch/eve/late", "--raw").stdout)["paths"], ["app.py"])

    def test_changed_defs_leaves_out_moves_tests_and_bodies(self) -> None:
        from tz.cli.unmerged import changed_defs

        repo = os.path.join(self.tmp, "names")
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        path = os.path.join(repo, "m.py")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("def moved():\n    pass\ndef body():\n    return 1\ndef sig(\n    a,\n):\n    pass\ndef test_x():\n    pass\nLIMIT = 3\nclass Gone:\n    pass\n")
        base._git(repo, "add", "m.py")
        base._git(repo, "commit", "-qm", "one")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("def body():\n    return 2\ndef sig(\n    a,\n    b,\n):\n    pass\ndef test_y():\n    pass\nLIMIT = 4\ndef moved():\n    pass\n")
        base._git(repo, "commit", "-qam", "two")
        got = changed_defs(repo, "HEAD~1", "HEAD", ["m.py", "a.txt"])
        self.assertEqual({n: c[1] for n, c in got["m.py"].items()}, {"sig": "def sig( a, b, ):", "LIMIT": "LIMIT = 4", "Gone": ""})

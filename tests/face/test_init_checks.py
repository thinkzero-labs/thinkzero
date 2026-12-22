"""`tz init` reads back what it wrote, one row per harness, and keeps its local files out of git."""

from __future__ import annotations

import io
import os
import shutil
import subprocess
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
        self.assertIn("run: codex mcp add tz -- ", rows["→ codex"])
        self.assertIn("fix: uv tool update-shell", rows["✗ shell"])  # no tz on PATH in this test
        self.assertEqual([c[1] for c in result["checks"]][:2], ["claude code", "codex"])

    def test_codex_and_pi_read_back_as_done_once_the_person_added_tz(self) -> None:
        both = lambda n: f"/bin/{n}" if n in ("codex", "pi") else None  # noqa: E731
        rows = lambda text: {ln.split("  ")[0]: ln for ln in text.splitlines()}  # noqa: E731

        def write(rel: str, text: str) -> None:
            path = os.path.join(self.tmp, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)

        before = rows(self._init(which=both)[0])
        self.assertIn("→ codex", before)
        self.assertIn("→ pi", before)
        write(".codex/config.toml", '[mcp_servers.tz]\ncommand = "/bin/tz"\nargs = ["relay", "--fleet", "chk"]\n')
        write(".pi/agent/settings.json", '{"packages": ["npm:@thinkzero/pi"]}')
        after = rows(self._init(which=both)[0])
        self.assertIn("config.toml", after["✓ codex"])
        self.assertIn("settings.json", after["✓ pi"])
        write(".codex/config.toml", '[mcp_servers.tz]\ncommand = "/bin/tz"\nargs = ["relay", "--fleet", "other"]\n')
        moved = rows(self._init(which=both)[0])["→ codex"]
        self.assertIn("set to fleet other", moved)
        self.assertIn("run: codex mcp add tz -- ", moved)
        for broken in ("not toml [", 'mcp_servers = 3\n', '[mcp_servers.tz]\nurl = "https://x"\n'):
            write(".codex/config.toml", broken)
            self.assertIn("→ codex", rows(self._init(which=both)[0]))

    def test_a_broken_file_reads_back_as_a_fail_row_with_a_fix(self) -> None:
        from tz.hooks.install import verify_init

        self._init()
        with open(os.path.join(self.repo, ".mcp.json"), "w", encoding="utf-8") as f:
            f.write("{}")
        rows = verify_init(self.repo, env_rows=[], cursor=False, skill=False, pre_commit=None, hook_cmd="tz hook", spec={"command": "tz", "args": []})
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

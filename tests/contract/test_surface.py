"""The verb list and every verb's argv, frozen in surface.json.

After a deliberate change, file change/<branch> with --notify, then rewrite the fixture: TZ_REGEN_CONTRACT=1.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest

from .harness import BIN, SRC, Scratch, env_for, interpreter as _interpreter

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURE = os.path.join(HERE, "surface.json")

# The least argv each verb on `tz help --all` accepts. A new verb fails here until it has a line.
MINIMAL_ARGV = {
    "live": [], "fleet": [], "launch": [], "history": [], "agents": [], "world": [], "find": ["x"], "query": [], "read": ["tz://f/msg/m1"],
    "doctor": [], "brief": [], "steer": ["x"], "heard": [], "handoff": ["next steps"], "claim": ["a.py"], "renew": [],
    "put": ["k/x", "v"], "get": [], "ask": ["b", "q"], "bug": ["x"], "bugs": [], "wait": ["k"], "watch": [], "done": [], "sub": [], "send": ["b", "m"],
    "broadcast": ["m"], "recv": [], "me": [], "leave": [], "close": ["b"], "wt": [], "init": [], "up": [], "stop": [],
    "join": ["code"], "invite": ["b"], "scratch": [], "board": [], "stats": [], "optimize": [], "narrate": [], "telemetry": [], "prompts": [],
    "offer": ["goal"], "take": [], "note": ["t"], "finish": ["result"], "tasks": [], "cancel": ["m1"],
    "publish": ["--key", "k/x", "body"], "hook": [], "peek": [], "head": [], "verify": [], "relay": [], "git-hook": [],
    "link": ["--host", "h", "--remote-dir", "/r"], "check-agent": ["--list", "l", "--ticket-file", "t", "--socket", "s", "--repo", "r"],
    "wake-driver": [], "host": [], "alive": ["b"], "thread": [], "gym": [], "bench": ["t"], "audit-tasks": ["p"], "status": [], "dogfood": [],
}

# Flags something outside tz passes today: the Pi extension, Claude hooks, Codex, harbor, skills and prompts.
DEPENDED_ON = {
    "claim": ["--ttl", "--mode", "--fleet", "-f", "--home", "--depends-on", "--solo"], "brief": ["--json", "--keep", "-f", "--home"],
    "get": ["--raw", "--full", "--about", "--jsonl"], "wait": ["--mail", "--since", "--timeout", "--scope", "--for"],
    "done": ["--etag", "--produces", "-f", "--home"], "put": ["--about", "--notify", "--file", "--if-seq"], "renew": ["--ttl", "-f", "--home"],
    "send": ["--re", "--task", "--wake", "--ask"], "recv": ["--all", "--wait", "--jsonl"], "hook": ["--block", "--exit-2", "--repo", "--socket", "--fleet", "--claim", "--git-pre-commit", "--git-post-checkout", "--git-pre-push", "--wake"],
    "peek": ["--claude-hook", "--news", "--home", "--socket", "--agent", "--seat", "--session"], "relay": ["--fleet", "--home", "--profile"],
    "find": ["--jsonl"], "read": ["--jsonl"], "steer": ["--accept", "--answer"], "handoff": ["--left", "--ask", "--decider", "--made", "--used"],
    "up": ["--fleet"], "stop": ["--fleet"], "head": ["--at"], "agents": ["--json"], "world": ["--agent"], "board": ["--json"],
}


def _env() -> dict[str, str]:
    home = tempfile.mkdtemp(prefix="tz-surface-")
    return env_for(os.path.join(home, "home"), "surface")


def _help_listing(*args: str) -> list[list]:
    """(group, [verbs]) as the printed help shows them, which is what agents read."""
    cmd = [BIN] if BIN else [sys.executable, "-m", "tz"]
    out = subprocess.run([*cmd, "help", *args], env=_env(), capture_output=True, text=True, timeout=30).stdout
    groups: list[list] = []
    for line in out.splitlines():
        if m := re.fullmatch(r"([a-z ]+):", line):
            groups.append([m.group(1), []])
        elif groups and (m := re.match(r"  ([a-z][a-z0-9-]*)\s{2,}\S", line)):
            groups[-1][1].append(m.group(1))
    return [g for g in groups if g[0] not in ("options", "examples")]


def _dump_parser() -> dict:
    p = subprocess.run([*_interpreter(), os.path.join(HERE, "dump_surface.py")], input=json.dumps(MINIMAL_ARGV),
                       env={**_env(), **({} if BIN else {"PYTHONPATH": SRC})}, capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        raise AssertionError(f"dump_surface.py failed: {p.stderr}")
    return json.loads(p.stdout)


def _dump(now: dict) -> str:
    """One line per group and per verb, so a diff of the fixture reads as the contract change it is."""
    j = lambda x: json.dumps(x, separators=(", ", ": "))  # noqa: E731
    lines = ["{"]
    for key in ("help", "help_all"):
        lines += [f' "{key}": [', ",\n".join("  " + j(g) for g in now[key]), " ],"]
    lines += [f' "aliases": {j(now["aliases"])},', ' "verbs": {']
    lines.append(",\n".join(f"  {j(n)}: {j(v)}" for n, v in now["verbs"].items()))
    lines += [" }", "}", ""]
    return "\n".join(lines)


class Surface(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        parsed = _dump_parser()
        cls.parses = parsed.pop("parses")
        cls.now = {"help": _help_listing(), "help_all": _help_listing("--all"), **parsed}
        if os.environ.get("TZ_REGEN_CONTRACT"):
            with open(FIXTURE, "w", encoding="utf-8") as fh:
                fh.write(_dump(cls.now))
        with open(FIXTURE, encoding="utf-8") as fh:
            cls.want = json.load(fh)

    def test_help_lists_these_verbs_in_these_groups(self) -> None:
        self.assertEqual(self.now["help"], self.want["help"], "tz help changed: file change/<branch> --notify, then TZ_REGEN_CONTRACT=1")
        self.assertEqual(self.now["help_all"], self.want["help_all"], "tz help --all changed")

    def test_the_first_screen_has_29_verbs_and_help_all_68(self) -> None:
        self.assertEqual(sum(len(v) for _g, v in self.want["help"]), 29)
        self.assertEqual(sum(len(v) for _g, v in self.want["help_all"]), 68)

    def test_every_verbs_flags_and_positionals(self) -> None:
        for verb in sorted(set(self.now["verbs"]) | set(self.want["verbs"])):
            with self.subTest(verb=verb):
                self.assertEqual(self.now["verbs"].get(verb), self.want["verbs"].get(verb), f"argv of tz {verb} changed")

    def test_aliases_share_a_parser(self) -> None:
        self.assertEqual(self.now["aliases"], self.want["aliases"])

    def test_every_listed_verb_parses_its_minimal_argv(self) -> None:
        listed = {v for _g, vs in self.want["help_all"] for v in vs} | {"status", "dogfood"}  # the last two: kept for scripts, off the help
        self.assertEqual(set(MINIMAL_ARGV), listed, "a verb on tz help --all has no line in MINIMAL_ARGV")
        for verb, code in self.parses.items():
            with self.subTest(verb=verb):
                self.assertEqual(code, 0, f"tz {verb} {' '.join(MINIMAL_ARGV[verb])} no longer parses")

    def test_the_flags_other_programs_pass_still_exist(self) -> None:
        for verb, flags in DEPENDED_ON.items():
            have = {s for names in self.now["verbs"][verb]["flags"] for s in names.split("|")}
            for f in flags:
                with self.subTest(verb=verb, flag=f):
                    self.assertIn(f, have)


class Basics(Scratch):
    def test_unknown_verb_exits_2_with_a_hint(self) -> None:
        r = self.tz("a", "frobnicate")
        self.assertEqual((r.rc, r.out, r.err), (2, "", "tz frobnicate: unknown verb. Try: tz --help\n"))

    def test_v3_names_are_unknown_today_and_their_hints(self) -> None:
        # Step 4 of verbs v3 makes these real. Until then each is exit 2 with this hint, so the switch is deliberate.
        hints = {"log": "tz history", "seat": "tz stats", "task": "tz tasks", "msg": "tz --help", "ui": "tz --help"}
        for verb, hint in hints.items():
            with self.subTest(verb=verb):
                r = self.tz("a", verb)
                self.assertEqual((r.rc, r.out, r.err), (2, "", f"tz {verb}: unknown verb. Try: {hint}\n"))

    def test_version(self) -> None:
        v = self.tz("a", "--version")
        self.assertEqual((v.rc, v.err), (0, ""))
        self.assertRegex(v.out, r"^tz \d+\.\d+\.\d+\S*\n$")

    def test_help_footer_says_what_bare_tz_does_and_the_exit_codes(self) -> None:
        r = self.tz("a", "help", "--all")
        self.assertEqual(r.rc, 0)
        self.assertIn("A bare tz prints the banner and the fleet screen. Piped, it prints the JSON snapshot agents read.\n", r.out)
        self.assertIn("Exit codes: 0 ok, 1 nothing found or timed out, 2 refused or failed, 3 overlap.\nA refused take, note, finish, cancel or publish exits 1.\n", r.out)

    def test_a_bad_flag_is_argparse_exit_2_on_stderr(self) -> None:
        r = self.tz("a", "claim")
        self.assertEqual((r.rc, r.out), (2, ""))
        self.assertTrue(r.err.startswith("usage: tz claim "))
        self.assertIn("tz claim: error: the following arguments are required: target\n", r.err)
        r = self.tz("a", "sub", "src/")
        self.assertEqual((r.rc, r.out), (2, ""))
        self.assertIn("tz: error: unrecognized arguments: src/\n", r.err)


if __name__ == "__main__":
    unittest.main()

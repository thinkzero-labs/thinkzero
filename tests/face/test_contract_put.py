"""Contract replacement through real CLI clients and a temporary program fleet."""

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .test_world_cli import WorldTest

KEY = "contract/now-2"


class TestContractPut(WorldTest):
    def setUp(self):
        super().setUp()
        program = Path(self.tmp, "program.py")
        program.write_text(
            'NAME = "contracts"\n'
            'FLEET = {"rights": {"amy": ["steer"], "ben": ["steer"]}, '
            '"boards": {"private": ["eve", "member"]}}\nTASKS = []\n',
            encoding="utf-8",
        )
        self._track("contracts", self.tmp)
        up = self._tz(self.tmp, "up", str(program), "--daemon", "--home", self.tmp)
        self.assertEqual(up.returncode, 0, up.stderr)
        self.call("ann", "put", KEY, "original")
        self.old = self.current()

    def call(self, agent, *args, code=0):
        result = self._tz(self.tmp, *args, "-f", "contracts", "--home", self.tmp, agent=agent)
        self.assertEqual(result.returncode, code, result.stderr)
        return result

    def current(self):
        record = json.loads(self.call("bob", "get", KEY, "--full", "--jsonl").stdout)
        return {k: record[k] for k in ("address", "seq", "agent", "body", "kind", "replaces")}

    def test_closed_author_does_not_grant_write_even_after_restart(self):
        self.call("ann", "leave")
        for restart in (False, True):
            if restart:
                self.call("bob", "stop")
            denied = self.call("bob", "put", KEY, "attempt", "--if-seq", str(self.old["seq"]), code=2)
            self.assertNotIn(KEY + "-2", denied.stderr)
            self.assertNotIn("tz ask ann", denied.stderr)
            self.assertIn("fleet operator", denied.stderr)
            self.assertIn("ann", denied.stderr)
            self.assertIn("steer", denied.stderr)
            self.assertIn("leave it unchanged", denied.stderr)
            self.assertIn(f"tz get {self.old['address']} --full --jsonl", denied.stderr)
            self.assertIn(f"--if-seq {self.old['seq']}", denied.stderr)
            self.assertEqual(self.current(), self.old)

        review = self.call("amy", "get", self.old["address"], "--full", "--jsonl")
        record = json.loads(review.stdout)
        self.assertEqual({k: record[k] for k in self.old}, self.old)
        Path(self.tmp, "revised.txt").write_text("revised", encoding="utf-8")
        self.call("amy", "put", KEY, "--file", "revised.txt", "--if-seq", str(record["seq"]))
        self.assertEqual(self.current()["body"], "revised")

    def test_decision_requires_steer_not_just_authorship(self):
        self.call("amy", "put", KEY, "protected", "--kind", "decision")
        denied = self.call("bob", "put", KEY, "ordinary", code=2)
        self.assertIn("only a seat with steer", denied.stderr)
        self.assertNotIn("amy or", denied.stderr)
        self.assertEqual(self.current()["kind"], "decision")

    def test_two_steering_writers_one_revision_one_winner(self):
        self.call("ann", "leave")

        def replace(agent):
            return self._tz(self.tmp, "put", KEY, agent, "--if-seq", str(self.old["seq"]),
                            "-f", "contracts", "--home", self.tmp, agent=agent)

        with ThreadPoolExecutor(2) as pool:
            winner, loser = sorted(pool.map(replace, ("amy", "ben")), key=lambda r: r.returncode)
        self.assertEqual((winner.returncode, loser.returncode), (0, 2), (winner.stderr, loser.stderr))
        self.assertIn("after your --if-seq", loser.stderr)
        self.call("bob", "stop")
        new = self.current()
        self.assertEqual(new["replaces"], self.old["address"])
        self.assertEqual(new["agent"], new["body"])
        self.assertIn(new["address"], winner.stdout)
        self.call("ann", "put", KEY, "back", "--if-seq", str(new["seq"]), code=2)
        self.assertEqual(self.current(), new)

    def test_update_of_a_record_about_no_file_stays_about_no_file(self):
        subprocess.run(["git", "init", "-q", "."], cwd=self.tmp, check=True, capture_output=True)
        Path(self.tmp, "unrelated.txt").write_text("changed", encoding="utf-8")
        put = self.call("ann", "put", KEY, "revised")
        self.assertNotIn("covers", put.stderr)
        record = json.loads(self.call("bob", "get", KEY, "--full", "--jsonl").stdout)
        self.assertEqual((record["body"], record.get("about") or []), ("revised", []))
        first = self.call("ann", "put", "contract/first", "new")  # no last version: git still supplies the files
        self.assertIn("unrelated.txt", first.stderr)

    def test_private_namesake_is_not_the_public_writer(self):
        self.call("eve", "publish", "private text", "--board", "private", "--key", KEY)
        for agent in ("member", "bob"):
            denied = self.call(agent, "put", KEY, "attempt", code=2)
            self.assertIn("only ann or a seat with steer", denied.stderr)
            self.assertNotIn("eve", denied.stderr)
            self.assertNotIn("private text", denied.stderr)
            self.assertIn("fleet operator", denied.stderr)
            self.assertNotIn(KEY + "-2", denied.stderr)
        self.assertEqual(self.current(), self.old)

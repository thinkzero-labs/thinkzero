"""`tz steer`, `tz handoff` and the short brief: who wins, who must wait, and what a second repository can read."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from tz.cli.handoff import build, render
from tz.daemon.lifecycle import stand_stop

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))
ROOTS = {"/w/api": "api", "/w/web": "web"}


def put(seq: int, agent: str, key: str, body: object) -> dict:
    text = None if body is None else body if isinstance(body, str) else json.dumps(body)
    return {"seq": seq, "t": "2026-12-16T12:00:00.000Z", "kind": "claim", "agent": agent, "body": {"key": key, "board": None, "body": text}}


def view(events: list[dict], here: str = "/w/api", files: dict[str, str] | None = None) -> dict:
    return build(events, fleet="f", here=here, roots=ROOTS, sha_of=(files or {}).get)


class ViewTest(unittest.TestCase):
    def test_a_direction_newer_than_the_handoff_wins(self) -> None:
        v = view([put(1, "claude", "handoff/claude", {"next": "finish the CSV writer"}), put(2, "sam", "steer/now", {"text": "Export JSON."})])
        self.assertTrue(v["handoffs"][0]["superseded"])
        self.assertTrue(v["now"].startswith("Follow the direction from sam: Export JSON."))
        self.assertIn("the direction wins", render(v, now=0))
        older = view([put(1, "sam", "steer/now", {"text": "Export CSV."}), put(2, "claude", "handoff/claude", {"next": "add tests"})])
        self.assertFalse(older["handoffs"][0]["superseded"])
        self.assertEqual(older["now"], "Continue the handoff from claude: add tests")

    def test_an_open_decision_stops_work_until_its_decider_answers(self) -> None:
        events = [put(1, "codex", "handoff/codex", {"next": "ship", "ask": "Keep order_id?", "decider": "sam"})]
        self.assertTrue(view(events)["now"].startswith("Stop. sam has not decided: Keep order_id?"))
        events.append(put(2, "sam", "steer/now", {"text": "Also fix the README."}))  # a direction that does not answer
        events.append(put(3, "claude", "steer/now", {"text": "Drop it.", "answers": "handoff/codex"}))  # not the decider
        v = view(events)
        self.assertEqual([n["key"] for n in v["needs_you"]], ["handoff/codex"])
        self.assertIn('tz steer --answer handoff/codex "your decision"', render(v, now=0))
        events.append(put(4, "sam", "steer/now", {"text": "Keep it.", "answers": "handoff/codex"}))
        v = view(events)
        self.assertEqual((v["needs_you"], v["handoffs"][0]["decision"]["text"], v["now"]), ([], "Keep it.", "Continue the handoff from codex: ship"))
        events.append(put(5, "codex", "handoff/codex", {"next": "ship", "ask": "And the v1 URL?"}))  # a new question is open again
        self.assertEqual(view(events)["needs_you"][0]["ask"], "And the v1 URL?")

    def test_pinned_files_are_checked_here_and_in_the_other_repository(self) -> None:
        handoff = {"next": "wire it", "workspace": "api",
                   "outputs": [{"root": "api", "path": "export.py", "sha256": "a"}, {"root": "api", "path": "gone.py", "sha256": "b"}],
                   "inputs": [{"root": "web", "path": "schema.json", "sha256": "c"}, {"root": "web", "path": "hidden.json", "sha256": "d"}]}
        v = view([put(1, "claude", "handoff/claude", handoff)], files={"/w/api/export.py": "a", "/w/web/schema.json": "CHANGED"})
        states = {f["path"]: f["state"] for f in v["handoffs"][0]["outputs"] + v["handoffs"][0]["inputs"]}
        self.assertEqual(states, {"export.py": "same", "gone.py": "missing", "schema.json": "changed", "hidden.json": "elsewhere"})
        self.assertEqual(v["now"], "Files changed since the handoff (schema.json, gone.py). Check them, then: wire it")

    def test_other_notes_and_withdrawals_do_not_move_the_brief(self) -> None:
        events = [put(1, "sam", "steer/now", {"text": "Export JSON."}), put(2, "claude", "handoff/claude", {"next": "add tests"})]
        clean = view(events)
        noisy = events + [put(10 + n, f"seat{n}", f"status/seat{n}", f"note {n} says export CSV instead") for n in range(21)]
        self.assertEqual({k: v for k, v in view(noisy).items() if k != "seq"}, {k: v for k, v in clean.items() if k != "seq"})
        self.assertEqual(view(events + [put(40, "claude", "handoff/claude", None)])["handoffs"], [])
        self.assertTrue(view([put(1, "sam", "steer/now", "plain text put")])["now"].endswith("plain text put"))


class MirrorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="tzh", dir=tempfile.gettempdir())
        self.home = os.path.join(self.tmp, "home")
        for name in ("api", "web"):
            os.makedirs(os.path.join(self.tmp, name))
            subprocess.check_call(["git", "-C", os.path.join(self.tmp, name), "init", "-q"])
        with open(os.path.join(self.tmp, "api", "export.py"), "w") as f:
            f.write("def export(): pass\n")

    def tearDown(self) -> None:
        try:
            stand_stop("pair", home=self.home, wait=3)
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def tz(self, repo: str, agent: str, *args: str) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if k not in ("TZ_FLEET_HOME", "TZ_SESSION")}
        env |= {"PYTHONPATH": SRC, "TZ_HOME": self.home, "TZ_FLEET": "pair", "TZ_AGENT": agent, "TZ_TELEMETRY": "0",
                "TZ_SEAT_FILE": os.path.join(self.home, f"seat-{agent}.json")}
        return subprocess.run([sys.executable, "-m", "tz", *args], cwd=os.path.join(self.tmp, repo), env=env,
                              capture_output=True, text=True, encoding="utf-8", timeout=30)

    def test_a_second_repository_reads_the_handoff_and_the_later_direction_from_a_file(self) -> None:
        web_brief = os.path.join(self.tmp, "web", ".tz", "brief.md")
        self.assertEqual(self.tz("web", "codex", "brief").returncode, 1)  # joins the fleet: nothing to read yet
        done = self.tz("api", "claude", "handoff", "finish the CSV writer", "--made", "export.py", "--ask", "Keep order_id?", "--decider", "sam")
        self.assertEqual((done.returncode, done.stderr), (0, ""), done.stdout)
        with open(web_brief, encoding="utf-8") as f:
            text = f.read()
        self.assertIn("Now: Stop. sam has not decided: Keep order_id?", text)
        self.assertIn("From claude in api", text)
        self.assertIn("Made: export.py (same)", text)
        self.assertEqual(self.tz("api", "sam", "steer", "--answer", "claude", "Keep it. Export JSON, not CSV.").returncode, 0)
        with open(os.path.join(self.tmp, "api", "export.py"), "a") as f:
            f.write("# edited\n")
        shown = self.tz("web", "codex", "brief")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertIn("Decided by sam", shown.stdout)
        self.assertIn("Made: export.py (changed)", shown.stdout)
        self.assertNotIn("steer/now", shown.stdout.split("## Handoff")[-1].split("\n\n", 1)[-1])  # no bare key list for what is shown in full
        with open(os.path.join(self.tmp, "web", ".tz", "brief.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["direction"]["text"], "Keep it. Export JSON, not CSV.")
        status = subprocess.run(["git", "-C", os.path.join(self.tmp, "web"), "status", "--porcelain"], capture_output=True, text=True)
        self.assertEqual(status.stdout, "")  # the mirror never dirties the repository


if __name__ == "__main__":
    unittest.main()

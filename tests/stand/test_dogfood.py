import json
import tempfile
import unittest
from pathlib import Path

from tz.core import Fleet
from tz.core.types import Caller
from tz.cli.daily_stats import daily_stats


class DailyDogfoodTest(unittest.TestCase):
    def test_day_of_ask_and_first_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            with Fleet("sample", home=tmp) as fleet:
                alice, bob = Caller("alice", program=True), Caller("bob", program=True)
                fleet.send("bob", "question", ask=True, _caller=alice)
                fleet.send("alice", "answer", _caller=bob)
                for text in ("evidence", "updated evidence"):
                    fleet.publish({"kind": "evidence", "body": text}, key="finding/dogfood-clobber-1")
                fleet.publish({"kind": "evidence", "body": {"observation": "claim.overlap",
                                                           "warnings": [{"seat": "alice", "paths": ["a"]}]}})
                fleet.publish({"kind": "evidence", "body": json.dumps({"lapsed_count": 2})}, key="done/alice")
            log = Path(tmp, "sample", "log.jsonl")
            events = [json.loads(line) for line in log.read_text().splitlines()]
            tomorrow = False
            for ev in events:
                if ev["kind"] == "msg" and ev["agent"] == "bob":
                    tomorrow = True
                ev["t"] = "2026-12-09T00:00:01.000Z" if tomorrow else "2026-12-08T23:59:59.000Z"
            log.write_text("".join(json.dumps(ev) + "\n" for ev in events))
            first, second = daily_stats(str(log))
            self.assertEqual((first["asks"], first["answered"], first["median_answer_seconds"]), (1, 1, 2))
            self.assertIsNone(first["lapsed_at_done"])
            self.assertEqual((second["findings"], second["confirmed_clobbers"]), (1, 1))
            self.assertEqual((second["lease_warnings"], second["lapsed_at_done"]), (1, 2))
            with log.open("a") as f:
                f.write('{"v":')
            with self.assertRaisesRegex(ValueError, "unreadable log"):
                daily_stats(str(log))

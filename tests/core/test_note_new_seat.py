import tempfile
import unittest

from tz.core.fleet import Fleet


class NoteNewSeat(unittest.TestCase):
    def test_note_finds_the_agents_running_task_from_a_new_seat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Fleet("p", home=tmp, captains=("lead",)) as f:
                f.spawn("do a thing", agent="alice", key="own/alice")
                self.assertEqual(f.join("alice").call("take")["ok"]["status"], "running")
            with Fleet("p", home=tmp, captains=("lead",)) as f:
                self.assertIn("ok", f.join("alice").call("note", {"text": "after restart"}))
                self.assertEqual(f.join("bob").call("note", {"text": "no task"}).get("refused"), 'no task taken by this agent. Get one: tz take. Status without a task: tz put status/<name> "..."')


if __name__ == "__main__":
    unittest.main()

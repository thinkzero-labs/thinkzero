import unittest

from tz.runner.narrate import parse_reply, read_digest


class ReplyTests(unittest.TestCase):
    """Claude's reply is untrusted text; only a well-formed digest gets posted."""

    def test_json_inside_a_fence_or_a_sentence_is_read(self) -> None:
        text = 'Here you go:\n```json\n{"headline": "Quiet day.", "done": ["Fixed the log view."]}\n```'
        d = parse_reply(text)
        self.assertEqual((d["headline"], d["done"], d["next"], d["milestones"]), ("Quiet day.", ["Fixed the log view."], [], []))

    def test_no_json_or_no_headline_posts_nothing(self) -> None:
        for text in ("I could not summarize this.", '{"done": ["x"]}', "{not json}", "[1, 2]"):
            self.assertIsNone(parse_reply(text), text)

    def test_lists_are_capped_and_junk_dropped(self) -> None:
        d = read_digest({"headline": "h", "done": [f"item {i}" for i in range(20)] + [None, {"x": 1}], "next": "not a list",
                         "milestones": [{"t": "13:05:59", "text": "Shipped."}, {"t": "14:00"}, "bare"]})
        self.assertEqual(len(d["done"]), 8)
        self.assertEqual(d["next"], [])
        self.assertEqual(d["milestones"], [{"t": "13:05", "text": "Shipped."}])

    def test_now_keeps_only_entries_that_say_what(self) -> None:
        d = read_digest({"headline": "h", "now": [{"who": "lead", "doing": "Building the screen."}, {"who": "lead"}, "x"]})
        self.assertEqual(d["now"], [{"who": "lead", "doing": "Building the screen."}])

    def test_a_plain_text_post_becomes_the_headline(self) -> None:
        self.assertEqual(read_digest("All quiet.")["headline"], "All quiet.")


if __name__ == "__main__":
    unittest.main()

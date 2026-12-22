import argparse
import contextlib
import io
import unittest

from tz.__main__ import build_parser, main
from tz.cli.output import _GROUPS, _HIDDEN, _INTERNAL, _LIST_ONLY, _MORE, _SHORT, _unknown


class HelpGroupTests(unittest.TestCase):
    def test_every_verb_has_a_place_in_the_help(self) -> None:
        parser = build_parser()
        sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        listed = {n for _g, names in (*_GROUPS, *_MORE) for n in names} | set(_INTERNAL) | set(_HIDDEN)
        aliases = {"report", "check-seat"}  # share a parser with a listed verb
        self.assertEqual(set(sub.choices) - listed - aliases, set(), "a new verb needs a group in cli/output.py")
        self.assertEqual(listed - set(sub.choices), set(), "a group names a verb that does not exist")

    def test_list_only_lines_never_replace_a_verbs_own_help(self) -> None:
        parser = build_parser()
        sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        self.assertEqual(sub.choices["claim"].description, _SHORT["claim"])
        for name, line in _LIST_ONLY.items():
            self.assertNotEqual(sub.choices[name].description, line, name)
        self.assertIn("never an API key", sub.choices["narrate"].format_help())

    def test_find_key_help_shows_exact_subtree_and_prefix_examples(self) -> None:
        sub = next(a for a in build_parser()._actions if isinstance(a, argparse._SubParsersAction))
        help_text = " ".join(sub.choices["find"].format_help().split())
        for example in ("status/agent", "Use finding/ for", "'finding/*'", "'finding/dogfood-*'"):
            with self.subTest(example=example):
                self.assertIn(example, help_text)

    def test_spawn_points_to_an_existing_seat_or_the_python_task_api(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stderr(output):
            self.assertEqual(main(["spawn", "coordinate staging"]), 2)
        self.assertIn("Python Fleet.spawn()", output.getvalue())
        self.assertIn('tz ask <seat> "take this task"', output.getvalue())

    def test_verbs_people_guess_point_at_the_one_that_answers(self) -> None:
        sub = next(a for a in build_parser()._actions if isinstance(a, argparse._SubParsersAction))
        hints = {verb: _unknown(verb, sub)[2] for verb in ("reply", "answer", "log", "top", "who", "tell")}
        self.assertEqual(hints["reply"], hints["answer"])
        self.assertTrue(hints["reply"].startswith("tz send ") and "--re" in hints["reply"])
        self.assertEqual(hints["tell"], 'tz send <seat> "text"')
        self.assertEqual((hints["log"], hints["top"], hints["who"]), ("tz history", "tz live", "tz agents"))


if __name__ == "__main__":
    unittest.main()

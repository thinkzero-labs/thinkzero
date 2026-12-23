import unittest

from tz.ui.banner import COLS, EMBER, ROWS, banner, mark

HALF_TURN = {1: 8, 2: 6, 3: 5, 4: 7, 5: 3, 6: 2, 7: 4, 8: 1}  # each Braille dot, and where a half turn puts it


class BannerTests(unittest.TestCase):
    def test_plain_banner_has_no_escape_codes_and_a_fixed_shape(self) -> None:
        text = banner()
        self.assertNotIn("\033", text)
        self.assertEqual(len(text.splitlines()), ROWS)
        self.assertTrue(all(len(row) == COLS for row in mark()))

    def test_the_mark_is_two_full_bars_and_a_curve_between_them(self) -> None:
        top, upper, lower, foot = mark()
        self.assertEqual({top, foot}, {"\u28ff" * COLS})
        self.assertTrue(upper.startswith("\u2800") and lower.endswith("\u2800"))  # it falls from the right to the left
        dots = lambda c: {n for n in range(1, 9) if ord(c) - 0x2800 >> n - 1 & 1}
        self.assertEqual([dots(c) for c in lower], [{HALF_TURN[n] for n in dots(c)} for c in reversed(upper)])

    def test_only_the_curve_is_ember(self) -> None:
        rows = mark(color=True)
        self.assertEqual([EMBER in row for row in rows], [False, True, True, False])

    def test_color_banner_paints_the_ember_curve(self) -> None:
        self.assertIn("255;75;31", banner(color=True))
        self.assertIn("38;5;202", banner(color=True, deep=False))

    def test_banner_keeps_to_the_screen(self) -> None:
        for width in (80, 40, 20, 19, 8):
            self.assertTrue(all(len(line) <= width for line in banner(width=width).splitlines()), width)
        self.assertNotIn("\u2800", banner(width=19))  # too narrow for the mark: words only


if __name__ == "__main__":
    unittest.main()

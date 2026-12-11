import unittest

from tz.ui.banner import COLS, ROWS, banner, mark


class BannerTests(unittest.TestCase):
    def test_plain_banner_has_no_escape_codes_and_a_fixed_shape(self) -> None:
        text = banner()
        self.assertNotIn("\033", text)
        self.assertEqual(len(text.splitlines()), ROWS)
        self.assertTrue(all(len(row) == COLS for row in mark()))

    def test_color_banner_paints_the_ember_curve(self) -> None:
        self.assertIn("255;75;31", banner(color=True))
        self.assertIn("38;5;202", banner(color=True, deep=False))

    def test_banner_keeps_to_the_screen(self) -> None:
        for width in (80, 40, 20, 8):
            self.assertTrue(all(len(line) <= width for line in banner(width=width).splitlines()), width)
        self.assertNotIn("\u2800", banner(width=20))  # too narrow for the mark: words only


if __name__ == "__main__":
    unittest.main()

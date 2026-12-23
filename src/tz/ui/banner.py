"""The banner bare `tz` prints on a terminal: the thinkzero mark drawn in Braille dots, and words beside it.

The mark is the site's, Flow: an ember curve between two bars (public/brand/tz-mark-ink.svg). Each dot is looked up
in that same shape, so no art is stored. Pure: no files, no clock.
"""

from __future__ import annotations

from collections.abc import Mapping

EMBER, INK, DIM, BOLD, RST = "\033[38;2;255;75;31m", "\033[38;2;170;170;165m", "\033[2m", "\033[1m", "\033[0m"
EMBER_256, INK_256 = "\033[38;5;202m", "\033[38;5;248m"  # the nearest 256-colour cells, for a terminal that does not say COLORTERM=truecolor
TAGLINE = "Keep your agents in sync."  # the same line as the site
COLS, ROWS = 8, 4  # cells; each cell is 2 dots wide and 4 high, so the mark is 16 x 16 dots, near its own 16 x 16.8
_BIT = {(0, 0): 0x01, (0, 1): 0x02, (0, 2): 0x04, (1, 0): 0x08, (1, 1): 0x10, (1, 2): 0x20, (0, 3): 0x40, (1, 3): 0x80}
# The mark in its 24 x 24 view box, from tz-mark-ink.svg: where it starts, how big it is, the bars and the curve
_LEFT, _TOP, _WIDE, _HIGH = 4, 3.6, 16, 16.8
_BAR, _PEN = 4, 4.7  # how thick each bar and the curve are
_CURVE = (16.8, 5.6), (16.8, 13.28), (7.2, 10.72), (7.2, 18.4)


def _curve(steps: int = 80) -> list[tuple[float, float]]:
    """Points along the curve, a cubic Bezier."""
    out = []
    for i in range(steps + 1):
        t = i / steps
        k = (1 - t) ** 3, 3 * t * (1 - t) ** 2, 3 * t * t * (1 - t), t ** 3
        out.append((sum(a * p[0] for a, p in zip(k, _CURVE)), sum(a * p[1] for a, p in zip(k, _CURVE))))
    return out


def truecolor(environ: Mapping[str, str]) -> bool:
    return environ.get("COLORTERM", "").lower() in ("truecolor", "24bit")


def mark(color: bool = False, deep: bool = True) -> list[str]:
    """The mark as four lines of 8 Braille cells. An ember dot colors its cell. `deep`: 24-bit colour, else 256."""
    ember_c, ink_c = (EMBER, INK) if deep else (EMBER_256, INK_256)
    dots: dict[tuple[int, int], int] = {}
    ember: set[tuple[int, int]] = set()
    curve = _curve()
    for dy in range(ROWS * 4):
        for dx in range(COLS * 2):
            x, y = _LEFT + (dx + .5) / (COLS * 2) * _WIDE, _TOP + (dy + .5) / (ROWS * 4) * _HIGH  # the middle of the dot
            bar = min(y - _TOP, _TOP + _HIGH - y) < _BAR
            if bar or any((x - a) ** 2 + (y - b) ** 2 <= (_PEN / 2) ** 2 for a, b in curve):
                cell = (dx // 2, dy // 4)
                dots[cell] = dots.get(cell, 0) | _BIT[(dx % 2, dy % 4)]
                if not bar:
                    ember.add(cell)
    lines = []
    for r in range(ROWS):
        out = []
        for c in range(COLS):
            ch = chr(0x2800 + dots.get((c, r), 0))
            out.append(f"{ember_c if (c, r) in ember else ink_c}{ch}{RST}" if color else ch)
        lines.append("".join(out))
    return lines


def banner(tagline: str = TAGLINE, *, color: bool = False, deep: bool = True, width: int | None = None) -> str:
    """The mark on the left; the name and the tagline beside its middle rows.

    `width` cuts each line to the screen. Too narrow for the mark and the name, it leaves the mark out.
    """
    from .top import cut

    words = ("thinkzero", tagline)
    room = None if width is None else width - COLS - 3
    if room is not None and room < len(words[0]):
        return "\n".join(cut(w, width or 0) for w in words)
    words = tuple(cut(w, room) if room is not None else w for w in words)
    bold, dim, rst = (BOLD, DIM, RST) if color else ("", "", "")
    beside = ("", f"{bold}{words[0]}{rst}", f"{dim}{words[1]}{rst}", "")
    return "\n".join(f"{a}   {w}".rstrip() for a, w in zip(mark(color, deep), beside))

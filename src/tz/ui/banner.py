"""The banner bare `tz` prints on a terminal: the thinkzero mark drawn in Braille dots, and words beside it.

The mark is the site's: two rails, a dark curve and an ember curve (site/brand/tz-mark-ink.svg). The curves are
sampled from the same Bezier points and set as dots, so no art is stored. Pure: no files, no clock.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping

EMBER, INK, DIM, BOLD, RST = "\033[38;2;255;75;31m", "\033[38;2;170;170;165m", "\033[2m", "\033[1m", "\033[0m"
EMBER_256, INK_256 = "\033[38;5;202m", "\033[38;5;248m"  # the nearest 256-colour cells, for a terminal that does not say COLORTERM=truecolor
TAGLINE = "A queryable world for agent fleets."  # Sam, proposal/sam-banner-tagline-20261210: the name and this sentence only
COLS, ROWS = 16, 4  # cells; each cell is 2 dots wide and 4 high
_BIT = {(0, 0): 0x01, (0, 1): 0x02, (0, 2): 0x04, (1, 0): 0x08, (1, 1): 0x10, (1, 2): 0x20, (0, 3): 0x40, (1, 3): 0x80}
# Bezier control points in the mark's 24 x 24 view box, from tz-mark-ink.svg
_INK = ((6, 17.5), (8, 17.5), (9, 15), (9.9, 12.4)), ((9.9, 12.4), (10.8, 9.8), (11.6, 6.5), (14.6, 6.5))
_EMBER = ((9.4, 17.5), (12.4, 17.5), (13.2, 14.2), (14.1, 11.6)), ((14.1, 11.6), (15, 9), (16, 6.5), (18, 6.5))
_RAILS = (((6, 6.5), (18, 6.5)), ((6, 17.5), (18, 17.5)))


def _points(curve: tuple[tuple[float, float], ...], steps: int = 80) -> Iterator[tuple[float, float]]:
    for i in range(steps + 1):
        t = i / steps
        n = len(curve) - 1
        # de Casteljau for a line (2 points) or a cubic (4 points)
        pts = list(curve)
        for _ in range(n):
            pts = [((1 - t) * a[0] + t * b[0], (1 - t) * a[1] + t * b[1]) for a, b in zip(pts, pts[1:])]
        yield pts[0]


def _dot(x: float, y: float) -> tuple[int, int]:
    return round((x - 6) / 12 * (COLS * 2 - 1)), round((y - 6.5) / 11 * (ROWS * 4 - 1))


def truecolor(environ: Mapping[str, str]) -> bool:
    return environ.get("COLORTERM", "").lower() in ("truecolor", "24bit")


def mark(color: bool = False, deep: bool = True) -> list[str]:
    """The mark as four lines of 16 Braille cells. An ember dot colors its cell. `deep`: 24-bit colour, else 256."""
    ember_c, ink_c = (EMBER, INK) if deep else (EMBER_256, INK_256)
    dots: dict[tuple[int, int], int] = {}
    ember: set[tuple[int, int]] = set()
    strokes = [(c, False) for c in (*_RAILS, *_INK)] + [(c, True) for c in _EMBER]
    for curve, hot in strokes:
        for x, y in _points(curve):
            dx, dy = _dot(x, y)
            cell = (dx // 2, dy // 4)
            dots[cell] = dots.get(cell, 0) | _BIT[(dx % 2, dy % 4)]
            if hot:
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

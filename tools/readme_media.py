"""Draw the README pictures in docs/media, one dark and one light copy of each.

    python3 tools/readme_media.py

GitHub shows the copy that matches the reader's theme. The fleet picture plays its steps with CSS alone,
and stands still for readers who ask for reduced motion. Edit the text and timings here, then run it again.
"""
from __future__ import annotations

import html
import pathlib

OUT = pathlib.Path(__file__).resolve().parent.parent / "docs" / "media"
SANS = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Inter, Helvetica, Arial, sans-serif"
MONO = "ui-monospace, SFMono-Regular, 'SF Mono', Menlo, Consolas, monospace"
THEMES = {
    "dark": dict(bg="#121211", card="#191918", edge="#2c2c2a", edge2="#45453f", fg="#f3f3ee", mid="#a3a39c",
                 dim="#74746e", hot="#ff4b1f", hot2="#ff7d59", tint="rgba(255,75,31,.16)"),
    "light": dict(bg="#f5f4ef", card="#fbfaf7", edge="#dcdad1", edge2="#bdbbb1", fg="#151514", mid="#5b5b55",
                  dim="#8a8a83", hot="#ff4b1f", hot2="#cc3a10", tint="rgba(255,75,31,.12)"),
}
# The mark: two rails and two curves, as Bezier control points on a 12 by 11 field.
STROKES = [
    ("rail", [(6, 6.5), (18, 6.5)]), ("rail", [(6, 17.5), (18, 17.5)]),
    ("ink", [(6, 17.5), (8, 17.5), (9, 15), (9.9, 12.4)]), ("ink", [(9.9, 12.4), (10.8, 9.8), (11.6, 6.5), (14.6, 6.5)]),
    ("hot", [(9.4, 17.5), (12.4, 17.5), (13.2, 14.2), (14.1, 11.6)]), ("hot", [(14.1, 11.6), (15, 9), (16, 6.5), (18, 6.5)]),
]


def esc(text: str) -> str:
    return html.escape(text, quote=False)


def sheet(t: dict[str, str], extra: str = "") -> str:
    return f"""<style>
text {{ font-family: {SANS}; fill: {t['fg']}; }}
.mono {{ font-family: {MONO}; }}
.mid {{ fill: {t['mid']}; }} .dim {{ fill: {t['dim']}; }} .hot {{ fill: {t['hot']}; }} .hot2 {{ fill: {t['hot2']}; }}
.page {{ fill: {t['bg']}; stroke: {t['edge']}; }}
.card {{ fill: {t['card']}; stroke: {t['edge']}; }}
.box {{ fill: {t['bg']}; stroke: {t['edge2']}; }}
.soft {{ fill: {t['bg']}; stroke: {t['edge']}; }}
.dash {{ fill: none; stroke: {t['edge2']}; stroke-dasharray: 4 4; }}
.line {{ stroke: {t['edge']}; }} .wire {{ stroke: {t['edge2']}; stroke-width: 1.5; }}
.layer {{ fill: {t['tint']}; stroke: {t['hot']}; stroke-width: 1.5; }}
.arrow {{ fill: none; stroke: {t['hot']}; stroke-width: 1.5; stroke-linecap: round; stroke-linejoin: round; }}
{extra}</style>"""


def svg(w: int, h: int, label: str, style: str, body: str) -> str:
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" role="img" '
            f'aria-label="{html.escape(label)}">\n{style}\n<rect class="page" x=".5" y=".5" width="{w - 1}" height="{h - 1}" rx="22"/>\n{body}\n</svg>\n')


def dots(t: dict[str, str], n: int, x: float, y: float, cell: float, r: float, fade: bool = False) -> str:
    """The mark as a grid of dots, like the CLI banner. Each curve is sampled onto the nearest cell."""
    m = round(n * 11 / 12)
    cells: dict[tuple[int, int], str] = {}
    for kind, pts in STROKES:
        for i in range(241):
            p, s = list(pts), i / 240
            while len(p) > 1:
                p = [((1 - s) * a[0] + s * b[0], (1 - s) * a[1] + s * b[1]) for a, b in zip(p, p[1:])]
            cells[(round((p[0][0] - 6) / 12 * (n - 1)), round((p[0][1] - 6.5) / 11 * (m - 1)))] = kind
    fill = {"rail": f'fill="{t["fg"]}" fill-opacity=".38"', "ink": f'fill="{t["fg"]}"', "hot": f'fill="{t["hot"]}"'}
    out = []
    for (i, j), kind in sorted(cells.items()):
        delay = f' class="dot" style="animation-delay:{i * 22}ms"' if fade else ""
        out.append(f'<circle cx="{x + i * cell:.1f}" cy="{y + j * cell:.1f}" r="{r}" {fill[kind]}{delay}/>')
    return "".join(out)


def hero(t: dict[str, str]) -> str:
    css = "@keyframes dot { from { opacity: 0; } } .dot { animation: dot .6s both; }\n@media (prefers-reduced-motion: reduce) { .dot { animation: none; } }\n"
    body = "\n".join([
        dots(t, 9, 58, 52, 4.6, 1.5),
        '<text x="112" y="82" font-size="36" font-weight="300" letter-spacing="-1.4">thinkzero</text>',
        '<text class="mono mid" x="58" y="158" font-size="17" letter-spacing="2.4">A CLI FOR AGENT FLEETS</text>',
        '<text x="56" y="236" font-size="70" font-weight="500" letter-spacing="-3.4">Keep your agents</text>',
        '<text x="56" y="310" font-size="70" font-weight="500" letter-spacing="-3.4">in sync<tspan class="hot">.</tspan></text>',
        dots(t, 34, 902, 62, 7.2, 1.9, fade=True),
    ])
    return svg(1200, 360, "thinkzero. A CLI for agent fleets. Keep your agents in sync.", sheet(t, css), body)


# The fleet picture. Each row: step, seat, kind, text. A log row and a terminal line may share a step.
TERMS = [("claude", "Claude Code"), ("codex", "Codex"), ("pi", "Pi")]
LINES = [
    (1, "claude", "cmd", "tz claim billing.py"),
    (4, "claude", "say", "renames total to amount"),
    (5, "claude", "cmd", 'tz done billing.py "total → amount"'),
    (2, "codex", "cmd", "tz claim billing.py"),
    (3, "codex", "out", "exit 3 · claude holds it"),
    (4, "codex", "say", "takes the tests instead"),
    (8, "codex", "cmd", "tz brief"),
    (9, "codex", "out", "claude: total → amount"),
    (6, "pi", "cmd", "tz brief"),
    (7, "pi", "out", "claude: total → amount"),
    (10, "pi", "cmd", "tz claim report.py"),
    (11, "pi", "say", "writes amount in the report"),
]
LOG = [(1, "claude", "claim", "billing.py"), (2, "codex", "overlap", "billing.py"),
       (5, "claude", "done", "billing.py · total → amount"), (10, "pi", "claim", "report.py")]
LOOP, FIRST, GAP = 18.0, 0.8, 1.1
START = 14.0  # the loop opens on its full frame, so a paused or still render shows every line


def fleet(t: dict[str, str]) -> str:
    at = lambda step: (FIRST + (step - 1) * GAP) / LOOP * 100
    css = [".s, .p { opacity: 0; }"]
    for step in range(1, 12):
        p = at(step)
        css.append(f"@keyframes s{step} {{ 0%, {p:.2f}% {{ opacity: 0; }} {p + 1.6:.2f}%, 97% {{ opacity: 1; }} 100% {{ opacity: 0; }} }}")
        css.append(f".s{step} {{ animation: s{step} {LOOP}s linear -{START}s infinite; }}")
        # The ember dot on the wire: down for a write, up for a read.
        for name, a, b in (("w", 0, 38), ("r", 38, 0)):
            css.append(f"@keyframes {name}{step} {{ 0%, {p:.2f}% {{ opacity: 0; transform: translateY({a}px); }} {p + .1:.2f}% {{ opacity: 1; transform: translateY({a}px); }} "
                       f"{p + 4:.2f}% {{ opacity: 1; transform: translateY({b}px); }} {p + 4.1:.2f}%, 100% {{ opacity: 0; transform: translateY({b}px); }} }}")
            css.append(f".{name}{step} {{ animation: {name}{step} {LOOP}s linear -{START}s infinite; }}")
    css.append("@media (prefers-reduced-motion: reduce) { .s { animation: none; opacity: 1; } .p { animation: none; opacity: 0; } }")
    out, xs = [], {}
    for k, (seat, name) in enumerate(TERMS):
        x = 40 + k * 384
        xs[seat] = x
        out.append(f'<rect class="card" x="{x}" y="40" width="352" height="196" rx="12"/><line class="line" x1="{x}" y1="80" x2="{x + 352}" y2="80"/>')
        out.append(f'<circle cx="{x + 20}" cy="60" r="4" fill="{t["edge2"]}"/><text x="{x + 34}" y="65" font-size="15" font-weight="500">{name}</text>')
        out.append(f'<text class="mono dim" x="{x + 336}" y="65" font-size="13" text-anchor="end">{seat}</text>')
        out.append(f'<line class="wire" x1="{x + 176}" y1="237" x2="{x + 176}" y2="283"/>')
        rows = [row for row in LINES if row[1] == seat]
        for i, (step, _, kind, text) in enumerate(rows):
            lead, cls = {"cmd": ("$ ", ""), "out": ("↑ ", " hot2"), "say": ("# ", " dim")}[kind]
            lead = f'<tspan class="dim">{lead}</tspan>' if kind == "cmd" else lead
            out.append(f'<text class="mono s s{step}{cls}" x="{x + 18}" y="{108 + i * 25}" font-size="13.5" xml:space="preserve">{lead}{esc(text)}</text>')
            if kind == "out":
                out.append(f'<circle class="p r{step}" cx="{x + 176}" cy="241" r="4" fill="{t["hot"]}"/>')
    out.append(f'<rect x="40" y="284" width="1120" height="212" rx="12" fill="{t["card"]}" stroke="{t["edge2"]}"/>')
    out.append('<text x="64" y="318" font-size="16" font-weight="500">Shared log</text><text class="dim" x="1136" y="318" font-size="14" text-anchor="end">One local file. Append only.</text>')
    for i, (step, seat, verb, what) in enumerate(LOG):
        y = 336 + i * 38
        out.append(f'<line class="line" x1="64" y1="{y}" x2="1136" y2="{y}"/>')
        out.append(f'<g class="mono s s{step}" font-size="14"><text class="dim" x="64" y="{y + 25}">{i + 1}</text><text x="100" y="{y + 25}">{seat}</text>'
                   f'<text class="hot2" x="196" y="{y + 25}">{verb}</text><text class="mid" x="300" y="{y + 25}">{esc(what)}</text></g>')
        out.append(f'<circle class="p w{step}" cx="{xs[seat] + 176}" cy="241" r="4" fill="{t["hot"]}"/>')
    label = "Claude Code, Codex and Pi work in one repository. Each writes to one shared log and reads it before it edits."
    return svg(1200, 536, label, sheet(t, "\n".join(css) + "\n"), "\n".join(out))


def shift(t: dict[str, str]) -> str:
    out = ['<rect class="card" x="40" y="40" width="440" height="380" rx="16"/>',
           '<text class="mono dim" x="64" y="80" font-size="12" letter-spacing="2">ALONE</text>',
           '<text x="64" y="112" font-size="21" font-weight="500" letter-spacing="-.4">Each agent sees only its own context</text>']
    for k in range(3):
        x = 64 + k * 134
        out.append(f'<rect class="dash" x="{x}" y="158" width="124" height="156" rx="12"/><line class="wire" x1="{x + 62}" y1="214" x2="{x + 62}" y2="258"/>')
        out.append(f'<rect class="soft" x="{x + 12}" y="170" width="100" height="44" rx="9"/><text class="mid" x="{x + 62}" y="197" font-size="14" text-anchor="middle">Context</text>')
        out.append(f'<rect class="box" x="{x + 12}" y="258" width="100" height="44" rx="9"/><text x="{x + 62}" y="285" font-size="14" font-weight="500" text-anchor="middle">Agent</text>')
    out.append('<text class="mid" x="64" y="372" font-size="14.5">Three partial copies of the work.</text><text class="mid" x="64" y="393" font-size="14.5">Each copy goes stale on its own.</text>')
    out += ['<rect class="card" x="504" y="40" width="656" height="380" rx="16"/>',
            '<text class="mono hot2" x="528" y="80" font-size="12" letter-spacing="2">WITH TZ</text>',
            '<text x="528" y="112" font-size="21" font-weight="500" letter-spacing="-.4">Agents share one live log</text>']
    for k, (name, feed) in enumerate(zip(("Claude Code", "Codex", "Cursor", "Pi"), ("Claims", "Changes", "Decisions", "Handoffs"))):
        x, mid = 528 + k * 156, 528 + k * 156 + 70
        out.append(f'<rect class="box" x="{x}" y="140" width="140" height="44" rx="9"/><text x="{mid}" y="167" font-size="14" font-weight="500" text-anchor="middle">{name}</text>')
        out.append(f'<path class="arrow" d="M{mid} 191V209M{mid - 4} 195l4-4 4 4M{mid - 4} 205l4 4 4-4"/>')
        out.append(f'<line class="wire" x1="{mid}" y1="301" x2="{mid}" y2="321"/><rect class="soft" x="{x}" y="322" width="140" height="40" rx="9"/>'
                   f'<text class="mid" x="{mid}" y="347" font-size="14" text-anchor="middle">{feed}</text>')
    out.append('<rect class="layer" x="528" y="216" width="608" height="84" rx="12"/><text x="832" y="252" font-size="22" font-weight="500" letter-spacing="-.4" text-anchor="middle">Shared log</text>')
    out.append('<text class="mid" x="832" y="278" font-size="14.5" text-anchor="middle">Who holds what · What changed · What is free</text>')
    out.append('<text class="mid" x="528" y="393" font-size="14.5">The record outlives any one session. Each agent reads it when it needs to.</text>')
    label = "Alone, each agent sees only its own context. With tz, Claude Code, Codex, Cursor and Pi read and write one shared log of claims, changes, decisions and handoffs."
    return svg(1200, 460, label, sheet(t), "\n".join(out))


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for theme, colors in THEMES.items():
        for name, draw in (("hero", hero), ("fleet", fleet), ("shift", shift)):
            path = OUT / f"{name}-{theme}.svg"
            path.write_text(draw(colors), encoding="utf-8")
            print(path.relative_to(OUT.parent.parent))


if __name__ == "__main__":
    main()

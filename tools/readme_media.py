"""Draw the README and docs pictures in docs/media, one dark and one light copy of each.

    python3 tools/readme_media.py

GitHub shows the copy that matches the reader's theme. Colors and type follow the thinkzero design system:
a warm dark ground, Inter and JetBrains Mono, one ember accent for the protocol layer or a conflict, and one
color per harness. The fleet picture plays its steps with CSS alone, and stands still for readers who ask for
reduced motion. Edit the text and timings here, then run it again.
"""
from __future__ import annotations

import html
import pathlib

OUT = pathlib.Path(__file__).resolve().parent.parent / "docs" / "media"
SANS = "Inter, -apple-system, BlinkMacSystemFont, 'Helvetica Neue', 'Segoe UI', Arial, sans-serif"
MONO = "'JetBrains Mono', ui-monospace, 'SF Mono', SFMono-Regular, Menlo, Consolas, monospace"
THEMES = {
    "dark": dict(bg="#1a1917", surface="#211f1d", card="#242220", edge="#35322e", edge2="#4c4943", fg="#f6f4ef",
                 mid="#bfbcb4", dim="#a3a098", faint="#8d8a82", hot="#ff4b1f", hot2="#ff8a63", tint="#3a2016",
                 claude="#e8c07d", codex="#6aa6ff", cursor="#ab95ff", pi="#45c9aa", shell="#b5b5ae"),
    "light": dict(bg="#fafaf8", surface="#f2f2ef", card="#ffffff", edge="#e5e5e0", edge2="#d4d4ce", fg="#161616",
                  mid="#55555a", dim="#6e6e73", faint="#85858a", hot="#d93c16", hot2="#b8320f", tint="#ffe6dc",
                  claude="#8a6414", codex="#2563c9", cursor="#6d4fd8", pi="#0c7a6c", shell="#55555a"),
}
AGENTS = ("claude", "codex", "cursor", "pi", "shell")
# The mark: two rails and two curves, as Bezier control points on a 12 by 11 field.
STROKES = [
    ("rail", [(6, 6.5), (18, 6.5)]), ("rail", [(6, 17.5), (18, 17.5)]),
    ("ink", [(6, 17.5), (8, 17.5), (9, 15), (9.9, 12.4)]), ("ink", [(9.9, 12.4), (10.8, 9.8), (11.6, 6.5), (14.6, 6.5)]),
    ("hot", [(9.4, 17.5), (12.4, 17.5), (13.2, 14.2), (14.1, 11.6)]), ("hot", [(14.1, 11.6), (15, 9), (16, 6.5), (18, 6.5)]),
]


def esc(text: str) -> str:
    return html.escape(text, quote=False)


def sheet(t: dict[str, str], extra: str = "") -> str:
    agents = "".join(f".{a} {{ fill: {t[a]}; }} .{a}-box {{ fill: {t[a]}; fill-opacity: .14; stroke: {t[a]}; stroke-width: 1.4; }} " for a in AGENTS)
    return f"""<style>
text {{ font-family: {SANS}; fill: {t['fg']}; }}
.mono {{ font-family: {MONO}; }}
.mid {{ fill: {t['mid']}; }} .dim {{ fill: {t['dim']}; }} .faint {{ fill: {t['faint']}; }} .hot {{ fill: {t['hot']}; }} .hot2 {{ fill: {t['hot2']}; }}
.page {{ fill: {t['bg']}; stroke: {t['edge']}; }}
.surface {{ fill: {t['surface']}; stroke: {t['edge']}; }}
.card {{ fill: {t['card']}; stroke: {t['edge']}; }}
.knob {{ fill: {t['edge2']}; }}
.dash {{ fill: none; stroke: {t['edge2']}; stroke-dasharray: 4 4; }}
.line {{ stroke: {t['edge']}; }} .wire {{ stroke: {t['edge2']}; stroke-width: 1.4; fill: none; }}
.band {{ fill: {t['tint']}; stroke: {t['hot']}; stroke-width: 1.6; }}
{agents}
{extra}</style>"""


def svg(w: int, h: int, label: str, style: str, body: str) -> str:
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" role="img" '
            f'aria-label="{html.escape(label)}">\n{style}\n<rect class="page" x=".5" y=".5" width="{w - 1}" height="{h - 1}" rx="20"/>\n{body}\n</svg>\n')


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
        '<text x="112" y="82" font-size="32" font-weight="400" letter-spacing="-.6">thinkzero</text>',
        '<text class="mono dim" x="58" y="156" font-size="15" letter-spacing="2.6">A CLI FOR AGENT FLEETS</text>',
        '<text x="54" y="234" font-size="74" font-weight="300" letter-spacing="-3.3">Keep your agents</text>',
        '<text x="54" y="310" font-size="74" font-weight="300" letter-spacing="-3.3">in sync<tspan class="hot">.</tspan></text>',
        dots(t, 34, 902, 62, 7.2, 1.9, fade=True),
    ])
    return svg(1200, 360, "thinkzero. A CLI for agent fleets. Keep your agents in sync.", sheet(t, css), body)


# The fleet picture. Each row: step, seat, kind, text. A log row and a terminal line may share a step.
TERMS = [("claude", "claude-1", "Claude Code"), ("codex", "codex-1", "Codex"), ("pi", "pi-1", "Pi")]
LINES = [
    (1, "claude", "cmd", "tz claim billing.py"),
    (4, "claude", "say", "renames total to amount"),
    (5, "claude", "cmd", 'tz done "total → amount"'),
    (2, "codex", "cmd", "tz claim billing.py"),
    (3, "codex", "out", "exit 3 · claude-1 holds it"),
    (4, "codex", "say", "takes the tests instead"),
    (8, "codex", "cmd", "tz brief"),
    (9, "codex", "out2", "claude-1: total → amount"),
    (6, "pi", "cmd", "tz brief"),
    (7, "pi", "out2", "claude-1: total → amount"),
    (10, "pi", "cmd", "tz claim report.py"),
    (11, "pi", "say", "writes amount in the report"),
]
LOG = [(1, "claude", "claim", "billing.py"), (2, "codex", "overlap", "billing.py · held by claude-1"),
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
        # The dot on the wire: down for a write, up for a read.
        for name, a, b in (("w", 0, 38), ("r", 38, 0)):
            css.append(f"@keyframes {name}{step} {{ 0%, {p:.2f}% {{ opacity: 0; transform: translateY({a}px); }} {p + .1:.2f}% {{ opacity: 1; transform: translateY({a}px); }} "
                       f"{p + 4:.2f}% {{ opacity: 1; transform: translateY({b}px); }} {p + 4.1:.2f}%, 100% {{ opacity: 0; transform: translateY({b}px); }} }}")
            css.append(f".{name}{step} {{ animation: {name}{step} {LOOP}s linear -{START}s infinite; }}")
    css.append("@media (prefers-reduced-motion: reduce) { .s { animation: none; opacity: 1; } .p { animation: none; opacity: 0; } }")
    out, xs = [], {}
    for k, (agent, seat, name) in enumerate(TERMS):
        x = 40 + k * 384
        xs[agent] = x
        out.append(f'<rect class="card" x="{x}" y="40" width="352" height="196" rx="14"/><line class="line" x1="{x}" y1="78" x2="{x + 352}" y2="78"/>')
        out.append("".join(f'<circle class="knob" cx="{x + 20 + i * 14}" cy="59" r="4"/>' for i in range(3)))
        out.append(f'<text class="mono {agent}" x="{x + 68}" y="63.5" font-size="12.5" font-weight="500">{seat}</text>')
        out.append(f'<text class="mono dim" x="{x + 336}" y="63.5" font-size="11.5" text-anchor="end">{name}</text>')
        out.append(f'<line class="wire" x1="{x + 176}" y1="237" x2="{x + 176}" y2="283"/>')
        rows = [row for row in LINES if row[1] == agent]
        for i, (step, _, kind, text) in enumerate(rows):
            lead, cls = {"cmd": ("$ ", ""), "out": ("  ", " hot2"), "out2": ("  ", " mid"), "say": ("# ", " dim")}[kind]
            lead = f'<tspan class="faint">{lead}</tspan>' if kind == "cmd" else lead
            out.append(f'<text class="mono s s{step}{cls}" x="{x + 18}" y="{106 + i * 25}" font-size="13" xml:space="preserve">{lead}{esc(text)}</text>')
            if kind in ("out", "out2"):
                out.append(f'<circle class="p r{step}" cx="{x + 176}" cy="241" r="4" fill="{t["mid"]}"/>')
    out.append('<rect class="surface" x="40" y="284" width="1120" height="212" rx="14"/>')
    out.append('<text class="mono dim" x="64" y="318" font-size="11.5" letter-spacing="1.8">SHARED LOG</text>'
               '<text class="mono dim" x="1136" y="318" font-size="11.5" text-anchor="end">one local file · append only</text>')
    for i, (step, agent, verb, what) in enumerate(LOG):
        y = 336 + i * 38
        seat = next(s for a, s, _ in TERMS if a == agent)
        vcls = "hot2" if verb == "overlap" else "mid"
        out.append(f'<line class="line" x1="64" y1="{y}" x2="1136" y2="{y}"/>')
        out.append(f'<g class="s s{step}" font-size="13.5"><text class="mono faint" x="64" y="{y + 25}">{i + 1}</text><text class="mono {agent}" x="100" y="{y + 25}">{seat}</text>'
                   f'<text class="mono {vcls}" x="220" y="{y + 25}">{verb}</text><text class="mono mid" x="330" y="{y + 25}">{esc(what)}</text></g>')
        out.append(f'<circle class="p w{step}" cx="{xs[agent] + 176}" cy="241" r="4" fill="{t[agent]}"/>')
    label = "Claude Code, Codex and Pi work in one repository. Each writes to one shared log and reads it before it edits."
    return svg(1200, 536, label, sheet(t, "\n".join(css) + "\n"), "\n".join(out))


def shift(t: dict[str, str]) -> str:
    out = ['<rect class="card" x="40" y="40" width="440" height="380" rx="16"/>',
           '<text class="mono dim" x="64" y="80" font-size="11.5" letter-spacing="1.8">ALONE</text>',
           '<text x="64" y="112" font-size="20" font-weight="500" letter-spacing="-.3">Each agent sees only its own context</text>']
    for k, agent in enumerate(("claude", "codex", "pi")):
        x = 64 + k * 134
        out.append(f'<rect class="dash" x="{x}" y="158" width="124" height="156" rx="12"/><line class="wire" x1="{x + 62}" y1="214" x2="{x + 62}" y2="258"/>')
        out.append(f'<rect class="card" x="{x + 12}" y="170" width="100" height="44" rx="9"/><text class="mid" x="{x + 62}" y="197" font-size="14" text-anchor="middle">Context</text>')
        out.append(f'<rect class="{agent}-box" x="{x + 12}" y="258" width="100" height="44" rx="9"/><text class="{agent}" x="{x + 62}" y="285" font-size="14" font-weight="500" text-anchor="middle">Agent</text>')
    out.append('<text class="mid" x="64" y="372" font-size="14.5">Two reach for the same file,</text><text class="mid" x="64" y="393" font-size="14.5">and neither knows.</text>')
    out += ['<rect class="card" x="504" y="40" width="656" height="380" rx="16"/>',
            '<text class="mono dim" x="528" y="80" font-size="11.5" letter-spacing="1.8">TOGETHER</text>',
            '<text x="528" y="112" font-size="20" font-weight="500" letter-spacing="-.3">Every agent sees one shared world</text>']
    for k, (agent, name) in enumerate((("claude", "Claude Code"), ("codex", "Codex"), ("cursor", "Cursor"), ("pi", "Pi"))):
        x = 528 + k * 156
        out.append(f'<rect class="{agent}-box" x="{x}" y="150" width="140" height="44" rx="10"/>'
                   f'<text class="mono {agent}" x="{x + 70}" y="177" font-size="13" font-weight="500" text-anchor="middle">{name}</text>')
        out.append(f'<line class="wire" x1="{x + 70}" y1="194" x2="{x + 70}" y2="226"/>')
    out.append('<rect class="band" x="528" y="226" width="608" height="44" rx="9"/>'
               '<text class="mono hot2" x="832" y="253" font-size="12.5" font-weight="500" letter-spacing=".9" text-anchor="middle">TZ · read · claim · act · cite · wake</text>')
    out.append('<rect class="surface" x="528" y="282" width="608" height="44" rx="9"/>'
               '<text class="mono mid" x="552" y="309" font-size="12">WORLD · who holds what · what changed · what is free</text>')
    out.append('<text class="mid" x="528" y="372" font-size="14.5">Each harness keeps its own loop. tz is the layer underneath,</text>'
               '<text class="mid" x="528" y="393" font-size="14.5">and every agent reads it before it acts.</text>')
    label = "Alone, each agent sees only its own context. With tz, Claude Code, Codex, Cursor and Pi share one layer underneath: they read the world, claim what they touch, act, cite what they read and wake whoever is next."
    return svg(1200, 460, label, sheet(t), "\n".join(out))


def handoff(t: dict[str, str]) -> str:
    out = []
    for x, agent, who, what in ((40, "claude", "claude-1 · Claude Code", "Finds the bug, stops"), (600, "codex", "codex-1 · Codex", "Verifies the fix")):
        out.append(f'<rect class="{agent}-box" x="{x}" y="44" width="240" height="82" rx="12"/>'
                   f'<text class="mono {agent}" x="{x + 20}" y="76" font-size="12.5" font-weight="500">{who}</text>'
                   f'<text x="{x + 20}" y="104" font-size="16">{what}</text>')
    out.append('<rect class="band" x="330" y="44" width="220" height="82" rx="12"/>'
               '<text class="mono hot2" x="350" y="76" font-size="12" font-weight="500" letter-spacing=".9">TZ · SHARED NOTE</text>'
               '<text x="350" y="104" font-size="16">Goal and next check</text>')
    out.append('<path class="wire" d="M286 85h38m-8-7 8 7-8 7M556 85h38m-8-7 8 7-8 7"/>')
    label = "The first agent leaves the goal and next check in a shared note. The next agent, in another harness, reads it and verifies the fix."
    return svg(880, 170, label, sheet(t), "\n".join(out))


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for theme, colors in THEMES.items():
        for name, draw in (("hero", hero), ("fleet", fleet), ("shift", shift), ("handoff", handoff)):
            path = OUT / f"{name}-{theme}.svg"
            path.write_text(draw(colors), encoding="utf-8")
            print(path.relative_to(OUT.parent.parent))


if __name__ == "__main__":
    main()

"""Draw the README and docs pictures in docs/media, one dark and one light copy of each.

    python3 tools/readme_media.py

GitHub shows the copy that matches the reader's theme. Colors and type follow the thinkzero design system:
a warm dark ground, Inter and JetBrains Mono, one ember accent for the layer tz adds or a conflict, and one color
per harness. The pictures match thinkzero.ai: hero is its home page, fleet and moments its Build page, layers and
query its essay. They are 880 wide, close to the width GitHub gives a README, so the text stays readable.
Edit the text here, then run it again. Keep the file names: the README on PyPI for older releases loads them
from main.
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
                 wire="#6d6a63", claude="#e8c07d", codex="#6aa6ff", cursor="#ab95ff", pi="#45c9aa", shell="#b5b5ae"),
    "light": dict(bg="#fafaf8", surface="#f2f2ef", card="#ffffff", edge="#e5e5e0", edge2="#d4d4ce", fg="#161616",
                  mid="#55555a", dim="#6e6e73", faint="#85858a", hot="#d93c16", hot2="#b8320f", tint="#ffe6dc",
                  wire="#a9a9a2", claude="#8a6414", codex="#2563c9", cursor="#6d4fd8", pi="#0c7a6c", shell="#55555a"),
}
AGENTS = ("claude", "codex", "cursor", "pi", "shell")
# The mark on a 24 by 24 grid: two bars, and the ember curve that joins them.
CURVE, BARS = "M16.8 5.6C16.8 13.28 7.2 10.72 7.2 18.4", "M4 3.6h16v4H4zM4 16.4h16v4H4z"


def esc(text: str) -> str:
    return html.escape(text, quote=False)


def sheet(t: dict[str, str], extra: str = "") -> str:
    agents = "".join(f".{a} {{ fill: {t[a]}; }} .{a}-box {{ fill: {t[a]}; fill-opacity: .14; stroke: {t[a]}; stroke-width: 1.4; }} " for a in AGENTS).rstrip()
    return f"""<style>
text {{ font-family: {SANS}; fill: {t['fg']}; }}
.mono {{ font-family: {MONO}; }}
.mid {{ fill: {t['mid']}; }} .dim {{ fill: {t['dim']}; }} .faint {{ fill: {t['faint']}; }} .hot {{ fill: {t['hot']}; }} .hot2 {{ fill: {t['hot2']}; }}
.page {{ fill: {t['bg']}; stroke: {t['edge']}; }}
.surface {{ fill: {t['surface']}; stroke: {t['edge']}; }}
.card {{ fill: {t['card']}; stroke: {t['edge']}; }}
.knob {{ fill: {t['edge2']}; }}
.dash {{ fill: none; stroke: {t['edge2']}; stroke-dasharray: 4 4; }}
.line {{ stroke: {t['edge']}; }} .wire {{ stroke: {t['wire']}; stroke-width: 1.4; fill: none; }}
.band {{ fill: {t['tint']}; stroke: {t['hot']}; stroke-width: 1.6; }}
{agents}
{extra}</style>"""


def svg(w: int, h: int, label: str, style: str, body: str) -> str:
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" role="img" '
            f'aria-label="{html.escape(label)}">\n{style}\n<rect class="page" x=".5" y=".5" width="{w - 1}" height="{h - 1}" rx="12"/>\n{body}\n</svg>\n')


def mark(t: dict[str, str], x: float, y: float, k: float) -> str:
    return (f'<g transform="translate({x:.1f} {y:.1f}) scale({k})"><path d="{CURVE}" fill="none" stroke="{t["hot"]}" stroke-width="4.7"/>'
            f'<path d="{BARS}" fill="{t["fg"]}"/></g>')


def mix(a: str, b: str, k: float) -> str:
    return "#" + "".join(f"{round(int(a[i:i + 2], 16) * (1 - k) + int(b[i:i + 2], 16) * k):02x}" for i in (1, 3, 5))


def cube(color: str, x: float, y: float, r: float) -> str:
    w, q = r * .88, r * .5
    faces = ((f"M{x} {y - r}L{x + w:.1f} {y - r + q}L{x} {y - r + 2 * q}L{x - w:.1f} {y - r + q}Z", 0),
             (f"M{x - w:.1f} {y - r + q}L{x} {y}V{y + r}L{x - w:.1f} {y + q}Z", .26), (f"M{x + w:.1f} {y - r + q}L{x} {y}V{y + r}L{x + w:.1f} {y + q}Z", .48))
    return "".join(f'<path d="{d}" fill="{mix(color, "#121110", k)}"/>' for d, k in faces)


def hero(t: dict[str, str]) -> str:
    """The home page: five harnesses above, one world below, and the mark where their lines meet."""
    cx, half, deep, top, plate, meet, k = 644, 184, 44, 250, 7, 158, 3.6
    dark = t["bg"] == "#1a1917"
    at = lambda a, c, dy=0: (cx + (a - c) * half / 2, top + (a + c) * deep / 2 + dy)
    poly = lambda pts, fill, line, extra="": f'<path d="M{"L".join(f"{x:.1f} {y:.1f}" for x, y in pts)}Z" fill="{fill}" stroke="{line}" {extra}/>'
    g = lambda i: -1 + i / 4
    cell = lambda i, j, fill, extra: poly([at(g(i), g(j)), at(g(i + 1), g(j)), at(g(i + 1), g(j + 1)), at(g(i), g(j + 1))], fill, "none", extra)
    out = [mark(t, 30, 24, 1.33), '<text x="70" y="48" font-size="20" letter-spacing="-.4">thinkzero</text>',
           '<text x="36" y="164" font-size="52" font-weight="300" letter-spacing="-2.2">Keep your</text>',
           f'<text x="36" y="220" font-size="52" font-weight="300" letter-spacing="-2.2">agents in sync<tspan class="hot">.</tspan></text>',
           '<text class="mid" x="38" y="262" font-size="16.5">Connect agents across harnesses through</text>',
           '<text class="mid" x="38" y="286" font-size="16.5">one shared world they can query.</text>']
    sides = ("#23211f", "#171615", "#262422", "#6d6a63") if dark else ("#ecece7", "#dfdfd9", "#ffffff", "#b9b9b2")
    for n in (2, 1, 0):  # three stacked plates, the top one a grid where each harness leaves its record
        dy = n * (plate + 5)
        out.append(f'<g opacity="{(1, .55, .3)[n]}">' + poly([at(-1, 1, dy), at(1, 1, dy), at(1, 1, dy + plate), at(-1, 1, dy + plate)], sides[0], sides[3])
                   + poly([at(1, 1, dy), at(1, -1, dy), at(1, -1, dy + plate), at(1, 1, dy + plate)], sides[1], sides[3])
                   + poly([at(-1, -1, dy), at(1, -1, dy), at(1, 1, dy), at(-1, 1, dy)], sides[2], sides[3]) + "</g>")
    for n in range(1, 8):
        (a, b), (c, d), (e, f), (h, i) = at(g(n), -1), at(g(n), 1), at(-1, g(n)), at(1, g(n))
        out.append(f'<path class="line" d="M{a:.1f} {b:.1f}L{c:.1f} {d:.1f}M{e:.1f} {f:.1f}L{h:.1f} {i:.1f}"/>')
    for i, j, op in ((0, 3, .2), (1, 1, .1), (3, 7, .14), (5, 6, .22), (6, 4, .1), (7, 1, .16), (5, 0, .1), (0, 6, .1), (3, 1, .2), (6, 7, .1), (1, 4, .12), (7, 5, .14)):
        out.append(cell(i, j, t["fg"], f'opacity="{op if dark else op * .7:.2f}"'))
    names = (("claude", "Claude", "Code"), ("codex", "", "Codex"), ("pi", "", "Pi"), ("cursor", "Grok", "Build"), ("shell", "Any", "shell"))
    y0, up, down = 84, meet - 8.4 * k, meet + 8.4 * k
    for n, ((agent, above, below), spot) in enumerate(zip(names, ((2, 6), (2, 4), (4, 4), (4, 2), (6, 2)))):
        x, a, c = cx + (n - 2) * 80, cx + (n - 2) * 3.3 * k, cx + (n - 2) * 3 * k
        mx, my = at(g(spot[0] + .5), g(spot[1] + .5))
        v, w = up - y0, my - down
        out.append(cell(*spot, t[agent], 'opacity=".92"'))
        out.append(f'<path d="M{x} {y0}C{x} {y0 + v * .62:.1f} {a:.1f} {up - v * .5:.1f} {a:.1f} {up:.1f}M{c:.1f} {down:.1f}C{c:.1f} {down + w * .5:.1f} {mx:.1f} {my - w * .62:.1f} {mx:.1f} {my:.1f}" '
                   f'fill="none" stroke="{t[agent]}" stroke-width="1.7" stroke-linecap="round"/>')
        out.append(cube(t[agent], x, 74, 10))
        out += [f'<text class="{agent}" x="{x}" y="{y}" font-size="14" text-anchor="middle">{word}</text>' for word, y in ((above, 38), (below, 55)) if word]
    out.append(mark(t, cx - 12 * k, meet - 12 * k, k))
    label = "thinkzero. Keep your agents in sync. Claude Code, Codex, Pi, Grok Build and any shell connect through tz to one shared world."
    return svg(880, 340, label, sheet(t), "\n".join(out))


# What tz prints, shortened to the words that matter. Checked against tz 2.6.6.
TURNS = [("claude", "Claude Code", 'tz claim api.py "rename a field"', "ok claim api.py", ""),
         ("codex", "Codex", 'tz claim api.py "fix rounding"', "overlap: claude is editing api.py (rename a field)", "exit 3"),
         ("pi", "Pi", 'tz claim tests.py "cover the rename"', "ok claim tests.py", ""),
         ("claude", "Claude Code", 'tz done "the field is renamed"', "", ""),
         ("codex", "Codex", "tz brief", "done claude: the field is renamed", "")]


def fleet(t: dict[str, str]) -> str:
    out, y = [], 46
    for agent, name, command, answer, code in TURNS:
        out.append(f'<text class="mono {agent}" x="32" y="{y}" font-size="16">{name}</text><text class="mono" x="190" y="{y}" font-size="16"><tspan class="faint">$ </tspan>{esc(command)}</text>')
        if answer:
            y += 25
            out.append(f'<text class="mono mid" x="190" y="{y}" font-size="16">{esc(answer)}{f"<tspan class={chr(34)}hot2{chr(34)}>  {code}</tspan>" if code else ""}</text>')
        y += 35
    label = "Three agents in one repository. Claude Code claims a file. Codex claims the same file, is told Claude Code holds it and why, and the claim exits with code 3. Pi claims another file. Claude Code finishes, and Codex reads that in its brief."
    return svg(880, y - 10, label, sheet(t), "\n".join(out))


def moments(t: dict[str, str]) -> str:
    out = ['<text class="dim" x="32" y="42" font-size="14" letter-spacing="1.2">YOUR HARNESS</text><text class="dim" x="604" y="42" font-size="14" letter-spacing="1.2">THE SHARED LOG</text>',
           '<rect class="surface" x="590" y="58" width="258" height="284" rx="8"/><path class="wire" d="M62 90V300"/>',
           '<path class="wire" d="M48 300h-8a16 16 0 0 1-16-16V176a16 16 0 0 1 16-16h5m-5-5 5 5-5 5"/>']
    rows = (("A session starts", "What changed?", "Direction, mail, news", 0), ("Before an edit", "Is the file free?", "Who holds it, and why", 0),
            ("Work goes on", "Only what touches the work", "A new direction or message", 1), ("The session idles", "Mail starts the next turn", "Mail for this session", 1))
    for n, (moment, say, held, tell) in enumerate(rows):
        y, color = 92 + n * 70, t["hot"] if tell else t["fg"]
        out.append(f'<circle cx="62" cy="{y - 2}" r="14" fill="{t["bg"]}" stroke="{t["fg"]}"/><text x="62" y="{y + 3}" font-size="15" text-anchor="middle">{n + 1}</text><text x="88" y="{y + 4}" font-size="17">{moment}</text>')
        arrow = f"M574 {y + 6}H270m7-6-7 6 7 6" if tell else f"M270 {y + 6}H574m-7-6 7 6-7 6"
        out.append(f'<text x="422" y="{y - 5}" font-size="15.5" text-anchor="middle">{say}</text><path d="{arrow}" fill="none" stroke="{color}" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>')
        out.append(f'<rect class="card" x="602" y="{y - 21}" width="234" height="42" rx="6"/><text x="618" y="{y + 5}" font-size="15.5">{held}</text>')
    for x, text, color, arrow in ((32, "The agent asks", t["fg"], "M32 367h24m-5-4 5 4-5 4"), (200, "tz tells it", t["hot"], "M224 367h-24m5-4-5 4 5 4")):
        out.append(f'<path d="{arrow}" fill="none" stroke="{color}" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/><text class="mid" x="{x + 34}" y="372" font-size="15">{text}</text>')
    label = "tz touches a harness at four moments. When a session starts, the agent asks what changed. Before an edit, it asks if the file is free. While work goes on, tz tells it only what touches the work. When the session idles, mail starts the next turn."
    return svg(880, 392, label, sheet(t), "\n".join(out))


def layers(t: dict[str, str]) -> str:
    out = []
    for n, (agent, name) in enumerate((("claude", "Claude Code"), ("codex", "Codex"), ("pi", "Pi"))):
        x = 28 + n * 192
        out.append(f'<rect class="{agent}-box" x="{x}" y="28" width="180" height="226" rx="8"/><text class="{agent}" x="{x + 14}" y="54" font-size="16" font-weight="500">{name}</text>')
        for inset, y in ((12, 66), (24, 104)):
            out.append(f'<rect x="{x + inset}" y="{y}" width="{180 - 2 * inset}" height="{254 - inset - y}" rx="7" fill="{t["bg"]}" fill-opacity=".7" stroke="{t["edge2"]}"/>')
        out.append(f'<text class="{agent}" x="{x + 24}" y="90" font-size="14">its own plans</text><rect class="{agent}-box" x="{x + 36}" y="148" width="108" height="70" rx="6"/>'
                   f'<text class="{agent}" x="{x + 90}" y="188" font-size="15" text-anchor="middle">model</text>')
        out.append(f'<path d="M{x + 64} 254v24m26-24v24m26-24v24M{x + 64} 312v24m26-24v24m26-24v24" stroke="{t[agent]}" stroke-opacity=".8"/>')
    out.append('<rect class="band" x="28" y="278" width="564" height="34" rx="8"/><text class="hot2" x="310" y="300" font-size="15.5" text-anchor="middle">query  ·  leave a trace</text>')
    out.append('<rect class="surface" x="28" y="336" width="564" height="76" rx="8"/>')
    for n, word in enumerate(("Shared plan", "Claims", "Decisions", "Evidence", "History")):
        x = 84 + n * 113
        out.append(f'<rect x="{x - 4}" y="356" width="8" height="8" rx="2" fill="{t["fg"]}"/><text x="{x}" y="392" font-size="15" text-anchor="middle">{word}</text>')
    notes = ((44, "Harness engineering", ("one agent’s loop, plans,", "tasks and subagents"), 42), (126, "Context engineering", ("what one model sees",), 124),
             (190, "Prompt engineering", ("what you say to one model",), 188), (272, "Coordination engineering", ("what each agent queries,", "and the trace it leaves"), 294), (362, "The world", ("the state every", "harness shares"), 374))
    for y, name, lines, wire in notes:
        start = 582 if y in (126,) else 556 if y == 190 else 594
        out.append(f'<path class="wire" d="M{start} {wire}H624"/><text class="{"hot2" if name.startswith("Coord") else ""}" x="636" y="{y + 4}" font-size="16.5" font-weight="500">{name}</text>')
        out += [f'<text class="mid" x="636" y="{y + 25 + i * 20}" font-size="15">{line}</text>' for i, line in enumerate(lines)]
    label = "Prompt, context and harness engineering each work inside one agent. Coordination engineering works between harnesses: Claude Code, Codex and Pi query one shared world of plans, claims, decisions, evidence and history, and leave a trace in it."
    return svg(880, 440, label, sheet(t), "\n".join(out))


def query(t: dict[str, str]) -> str:
    out = ['<text class="mid" x="32" y="44" font-size="15.5">An agent asks, from any harness</text>',
           '<text class="mid" x="430" y="44" font-size="15.5">The world log answers with <tspan fill="' + t["fg"] + '">2 of 8 records</tspan></text>',
           '<path class="wire" d="M397 28V148M397 240V400"/><text class="hot2" transform="translate(402 194) rotate(-90)" font-size="15" text-anchor="middle">The edge</text>']
    for n, ask in enumerate(("Who holds what?", "What changed since I last looked?", "What was decided?")):
        y = 62 + n * 54
        out.append(f'<rect class="card" x="32" y="{y}" width="332" height="44" rx="6"{f" style={chr(34)}stroke:{t["fg"]}{chr(34)}" if n == 0 else ""}/><text class="{"" if n == 0 else "dim"}" x="48" y="{y + 27}" font-size="16">{ask}</text>')
    rows = (("shell", "Plan", "You set the plan"), ("claude", "Claim", "Claude Code holds a file"), ("claude", "Decision", "Claude Code picks an interface"), ("codex", "Evidence", "Codex runs the tests"),
            ("pi", "Claim", "Pi holds another file"), ("shell", "Plan", "You change the plan"), ("codex", "Decision", "Codex changes the interface"), ("pi", "Handoff", "Pi says who is next"))
    out.append('<rect class="surface" x="430" y="62" width="418" height="336" rx="8"/>')
    for n, (agent, kind, text) in enumerate(rows):
        y, hit = 62 + n * 42, kind == "Claim"
        if hit:
            out.append(f'<rect class="card" x="430" y="{y}" width="418" height="42"/>')
        elif n:
            out.append(f'<path class="line" d="M430 {y}h418"/>')
        cls = "" if hit else "dim"
        out.append(f'<rect class="{agent}" x="446" y="{y + 16}" width="10" height="10" rx="2.5" opacity="{1 if hit else .45}"/><text class="{cls}" x="470" y="{y + 26}" font-size="15.5"{" font-weight=" + chr(34) + "500" + chr(34) if hit else ""}>{kind}</text>'
                   f'<text class="{cls}" x="558" y="{y + 26}" font-size="15.5">{text}</text>')
    label = "An agent in any harness asks the world log who holds what. The log answers with the two claims out of its eight records of plans, claims, decisions, evidence and handoffs."
    return svg(880, 426, label, sheet(t), "\n".join(out))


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
        for name, draw in (("hero", hero), ("fleet", fleet), ("moments", moments), ("layers", layers), ("shift", layers), ("query", query), ("handoff", handoff)):
            path = OUT / f"{name}-{theme}.svg"
            path.write_text(draw(colors), encoding="utf-8")
            print(path.relative_to(OUT.parent.parent))


if __name__ == "__main__":
    main()

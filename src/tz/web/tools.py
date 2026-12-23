"""What to call an agent: the coding tool it runs in and its model, beside its seat name. Only what the log says, never a guess."""

from __future__ import annotations

import re
from typing import Any

from tz.cli import cards

from .reader import safe

TOOLS = {"claude": "Claude Code", "codex": "Codex", "cursor": "Cursor", "pi": "Pi", "hermes": "Hermes", "opencode": "OpenCode", "qwen": "Qwen Code", "crush": "Crush",
         "openclaw": "OpenClaw", "grok": "Grok Build", "cloud": "Cloud thread"}
CLAUDE = re.compile(r"claude-(?:(?P<old>\d+(?:-\d+)?)-)?(?P<name>[a-z]+)(?:-(?P<new>\d+(?:-\d{1,2})?))?(?P<rest>(?:-[a-z][\w.]*)*)")


def card(state: Any, seat: str) -> dict[str, str]:
    """The seat's own card (`tz me`). A note under its name that another seat wrote is not one."""
    c = state.claims.claims.get(state.claims.by_board_key.get((None, cards.PREFIX + seat)) or "") or {}
    return cards.parse(c["body"]) if c.get("agent") == seat else {}


def harness(state: Any, seat: str, joined: object) -> str:
    """What the seat says it runs in (`tz me harness=...`), as `tz agents` and `tz live` read it, else what it joined with."""
    return card(state, seat).get("harness") or (joined if isinstance(joined, str) else "")


def tool(harness: object) -> str:
    """`claude` is Claude Code. A tool with no name here keeps the label it joined with."""
    h = harness if isinstance(harness, str) and harness != "unknown" else ""
    return TOOLS.get(h, safe(h, 32))


def model(raw: object) -> str:
    """The model id as people say it: `claude-opus-5-6[1m]` is Opus 5.6, `openai/gpt-5.4-codex` is GPT-5.4 Codex."""
    text = safe(raw, 60) if isinstance(raw, str) else ""
    slug = re.sub(r"\[[^\]]*\]$|[-@]20\d{6}$", "", re.sub(r"\[[^\]]*\]$", "", text.rsplit("/", 1)[-1]))
    if not re.fullmatch(r"(?=.*[a-z])[a-z0-9][a-z0-9._-]*", slug):
        return text  # already words, or a shape this does not know
    if m := CLAUDE.fullmatch(slug):
        slug = "-".join(x for x in (m["name"], (m["new"] or m["old"] or "").replace("-", "."), m["rest"].strip("-")) if x)
    words = " ".join(w[:1].upper() + w[1:] for w in slug.split("-") if w)
    return re.sub(r"^Gpt (?=\d)", "GPT-", words)


def kind(harness: object, said: object) -> str:
    return " · ".join(x for x in (tool(harness), model(said)) if x)

"""`tz narrate`: read what the fleet did since the last digest, ask Claude for a plain summary, post it.

The digest is a `status/digest` post, so it lands in the log like any other post and `tz get status/digest` reads it.
Claude runs on the subscription login only: secret env vars are stripped, no tools, no MCP,
no settings, and the run stops if Claude reports any API key source.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import time
from typing import Any

from ..ui import top
from ..core.types import head_line
from ..ui.fold import DIGEST_KEY, Reader

AGENT = "narrator"
SKIP_KINDS = ("join", "call")  # comings and goings are noise in a summary
MAX_ROWS = 300
WIDTH = 500  # characters per row; a cut-off note leaves Claude guessing
NOTICE = re.compile(r"^\S+/\S+  ")  # a wake notice repeats a post that is already in the rows
FAILED = "failed: "
LIMITS = {"now": 8, "done": 8, "next": 5, "look": 4, "milestones": 6}

PROMPT = """You write a short update for the owner of a team of AI coding agents. They check in now and then
and want to know exactly what the team is building, fixing and testing, and who is doing what.

Rules:
- Be concrete. Name the real thing: the feature, the bug, the page, the experiment, the release step.
  Say what it does or what changed, and give the number when there is one (score, runs, tests passed).
  Bad: "Made progress on the tool." Good: "The live screen now shows which agent started which."
- Name the agent who did it, like "alice built ..." or "bob fixed ...".
- Plain words, grade 8. No commit hashes, file paths, key names, or fleet words
  (claim, lease, handback, seat, board, notify). Say "finished", "sent for review", "got stuck".
- Group small things. Skip chatter and bookkeeping. Only say what the events show.
- "now" is what each busy agent is doing at this moment, from the Right now list and the latest events.
- "look" is for surprises, problems, repeated failures, or decisions that need the owner.

Reply with JSON only, no fences:
{"headline": "one sentence on the main work", "now": [{"who": "agent", "doing": "..."}],
 "done": ["..."], "next": ["..."], "look": ["..."], "milestones": [{"t": "HH:MM", "text": "..."}]}
At most 8 now, 8 done, 5 next, 4 look, 6 milestones. Milestones are the few moments that mattered, with the time from the event.
"""


# --- pure parts ------------------------------------------------------------------


def last_digest(events: list[dict], now: float) -> tuple[float, dict[str, Any]] | None:
    """The newest digest in the log: (time, data), or None."""
    for ev in reversed(events):
        body = ev.get("body") if isinstance(ev.get("body"), dict) else {}
        if ev.get("kind") == "claim" and body.get("key") == DIGEST_KEY and body.get("body") is not None:
            return top._ts(ev.get("t"), now), read_digest(body.get("body"))
    return None


def read_digest(text: Any) -> dict[str, Any]:
    """A digest body as a dict with every field present. Plain text becomes the headline."""
    try:
        raw = json.loads(text) if isinstance(text, str) else text
    except ValueError:
        raw = None
    if not isinstance(raw, dict):
        return {"headline": str(text or "")[:300], **{name: [] for name in LIMITS}}
    out: dict[str, Any] = {"headline": str(raw.get("headline") or "")[:300]}
    for name, cap in LIMITS.items():
        items = raw.get(name) if isinstance(raw.get(name), list) else []
        if name == "now":
            out[name] = [{"who": str(m.get("who") or "")[:40], "doing": str(m.get("doing") or "")[:240]} for m in items if isinstance(m, dict) and m.get("doing")][:cap]
        elif name == "milestones":
            out[name] = [{"t": str(m.get("t") or "")[:5], "text": str(m.get("text") or "")[:240]} for m in items if isinstance(m, dict) and m.get("text")][:cap]
        else:
            out[name] = [str(x)[:240] for x in items if isinstance(x, (str, int, float)) and str(x).strip()][:cap]
    for name in ("from", "to", "events"):
        if isinstance(raw.get(name), (int, float)):
            out[name] = raw[name]
    return out


def lines(rows: list[dict]) -> list[str]:
    """Log rows (oldest first) as one plain line each, for the prompt."""
    out = []
    for r in rows:
        to = r.get("to") or []
        arrow = f" -> {', '.join(to) if len(to) < 4 else f'{len(to)} agents'}" if to else ""
        out.append(f"{time.strftime('%H:%M', time.localtime(r['t']))} {r['who']}{arrow}: {r['text']}")
    return out


def busy(seats: list[dict], now: float, within: float = 1800) -> list[str]:
    """One line per agent seen lately: its thread, what it said it is doing, and the files it holds."""
    out = []
    for x in seats:
        if x.get("name") == AGENT or now - float(x.get("seen") or 0) > within:
            continue
        files = [str(f).rsplit("/", 1)[-1] for f in x.get("files") or []]
        bits = [f"on {x['thread']}" if x.get("thread") else "", str(x.get("intent") or x.get("status") or "")[:160],
                f"editing {', '.join(files[:4])}" if files else ""]
        out.append(f"- {x.get('name')}: " + "; ".join(b for b in bits if b))
    return out


def fuller(rows: list[dict], events: list[dict]) -> list[dict]:
    """Posts are the meat of a summary, and the log view cuts them at 80 characters. Put the longer text back."""
    by_seq = {ev.get("seq"): ev for ev in events if ev.get("kind") == "claim"}
    out = []
    for r in rows:
        ev = by_seq.get(r.get("seq")) if r["kind"] in ("post", "ask") else None
        body = ev.get("body") if ev and isinstance(ev.get("body"), dict) else {}
        if body.get("body") is not None:
            r = {**r, "text": f"put {body.get('key')}: {head_line(body.get('body'), WIDTH)}"}
        out.append(r)
    return out


def build_prompt(rows: list[dict], prev: dict[str, Any] | None, right_now: list[str] = ()) -> str:
    said = ""
    if prev:
        said = "\nThe last update said next would be: " + ("; ".join(prev.get("next") or []) or "nothing") + "\n"
    now = "\nRight now:\n" + ("\n".join(right_now) if right_now else "- nobody active in the last 30 minutes") + "\n"
    return PROMPT + said + now + "\nEvents, oldest first:\n" + "\n".join(lines(rows))


def parse_reply(text: str) -> dict[str, Any] | None:
    """The JSON object in Claude's reply, or None. Tolerates a fence or a sentence around it."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        raw = json.loads(text[start:end + 1])
    except ValueError:
        return None
    return read_digest(raw) if isinstance(raw, dict) and raw.get("headline") else None


# --- side effects ----------------------------------------------------------------


def ask_claude(prompt: str, model: str, timeout: float = 300.0) -> str:
    """Run `claude -p` with no tools on the subscription login. Returns the reply text or raises RuntimeError."""
    from .harnesses import session_env

    argv = [
        "claude", "-p", "--output-format", "stream-json", "--verbose", "--model", model,
        "--setting-sources", "", "--tools", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
        "--permission-mode", "dontAsk", "--disable-slash-commands", "--no-session-persistence", "--no-chrome",
    ]
    with tempfile.TemporaryDirectory(prefix="tz-narrate-") as cwd:  # isolated temp dir so no project config loads
        try:
            p = subprocess.run(argv, input=prompt, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, cwd=cwd, env=session_env(keep=("HOME",)))
        except FileNotFoundError:
            raise RuntimeError("claude is not on PATH; install Claude Code and log in") from None
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"claude gave no answer in {int(timeout)} s") from None
    reply = None
    for raw in p.stdout.splitlines():
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("type") == "system" and obj.get("subtype") == "init" and obj.get("apiKeySource") not in (None, "none"):
            raise RuntimeError(f"stopped: claude is set to use an API key ({obj.get('apiKeySource')}); narrate runs on the subscription only")
        if obj.get("type") == "result":
            if obj.get("is_error"):
                raise RuntimeError(f"claude failed: {str(obj.get('result') or obj.get('subtype'))[:200]}")
            reply = str(obj.get("result") or "")
    if reply is None:
        raise RuntimeError(f"claude exited {p.returncode} with no answer: {(p.stderr or '').strip()[:200]}")
    return reply


def post(fleet: str, data: dict[str, Any], key: str = DIGEST_KEY, home: str | None = None) -> None:
    from .put import put

    put(fleet, key, json.dumps(data, ensure_ascii=False), agent=AGENT, home=home)


def once(fleet: str, *, model: str, hours: float, least: int, dry: bool, home: str | None = None) -> list[str]:
    """One turn: the digest. Returns what happened, one line."""
    reader = Reader(fleet, home)
    now = time.time()
    events = reader._load()[0]
    start = now - hours * 3600
    rows = [r for r in reversed(reader.log(window=now - start, now=now, limit=10**6, width=WIDTH)["rows"])
            if r["who"] != AGENT and r["kind"] not in SKIP_KINDS and not (r["kind"] == "talk" and NOTICE.match(r["text"]))]
    right_now = busy(reader.state(now=now).get("seats") or [], now)
    try:
        return [digest(fleet, reader, events, rows, right_now, now=now, start=start, model=model, least=least, dry=dry)]
    except RuntimeError as err:
        return [f"{FAILED}{err}"]


def digest(fleet: str, reader: Reader, events: list[dict], rows: list[dict], right_now: list[str], *, now: float, start: float, model: str, least: int, dry: bool) -> str:
    prev = last_digest(events, now)
    since = max(prev[0] if prev else 0.0, start)
    rows = [r for r in rows if r["t"] > since]
    if len(rows) < least:
        return f"skipped: {len(rows)} new events since {time.strftime('%H:%M', time.localtime(since))}, need {least}"
    rows = fuller(rows[-MAX_ROWS:], events)
    prompt = build_prompt(rows, prev[1] if prev else None, right_now)
    if dry:
        return prompt
    data = parse_reply(ask_claude(prompt, model))
    if data is None:
        raise RuntimeError("claude's answer was not the JSON asked for; nothing posted")
    data.update({"from": rows[0]["t"], "to": now, "events": len(rows)})
    post(fleet, data, home=reader.home)
    return f"posted: {data['headline']}"


def run(fleet: str, *, every: float = 0, model: str = "haiku", hours: float = 24, least: int = 5, dry: bool = False, home: str | None = None) -> int:
    """Exit 2 when a one-shot turn failed to post, else 0. A loop keeps going after a failure."""
    while True:
        bad = False
        try:
            for line in once(fleet, model=model, hours=hours, least=least, dry=dry, home=home):
                bad = bad or line.startswith(FAILED)
                print(f"narrate: {line}", file=sys.stderr if line.startswith(FAILED) else sys.stdout, flush=True)
        except RuntimeError as err:
            print(f"narrate: {err}", file=sys.stderr, flush=True)
            bad = True
        if not every or dry:
            return 2 if bad else 0
        try:
            time.sleep(every)
        except KeyboardInterrupt:
            return 0

"""Ultra-fast (<2ms) hook helper (`tz peek`) for urgent asks, cancels, and write collisions."""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
from typing import TextIO

from ..daemon.auth import TicketError, find_fleet_dir
from ..daemon.auth import sock_path as _face_sock

DEFAULT_TIMEOUT = 0.05  # 50ms hard ceiling so hooks never stall a harness
MAX_ALERT_LEN = 279


def format_alert(info: dict) -> str:
    """Format a compact `<280`-char urgent alert string."""
    parts: list[str] = []
    if info.get("cancelled"):
        parts.append("task cancelled")
    if cols := (info.get("collisions") or []):
        shown = ", ".join(str(c) for c in cols[:3]) + (f" (+{len(cols) - 3})" if len(cols) > 3 else "")
        parts.append(f"write collision({shown})")
    if (owes := int(info.get("owes") or 0)) > 0:
        parts.append(f"{owes} ask{'s' if owes != 1 else ''} owed (a reply to the asker clears it)")
    if (unread := int(info.get("inbox_unread") or 0)) > 0:
        parts.append(f"{unread} unread msg{'s' if unread != 1 else ''}")
    if unread > 0:  # an ask already read is not in `tz recv` again: the preview names it
        parts[-1] += ", read in full: tz recv --all"  # before the preview, so a cut keeps the command
    if preview := (info.get("preview") or []):
        first = preview[0]
        if isinstance(first, dict):
            who = first.get("from") or first.get("agent") or ""
            body = first.get("head") or first.get("body") or first.get("text") or ""
            snip = f"{who}: {body}" if who else str(body)
        else:
            snip = str(first)
        if snip := " ".join(snip.split()):
            parts.append(snip)

    alert = "tz alert: " + ("; ".join(parts) if parts else "urgent fleet update (call recv/tasks)")
    return (alert[: MAX_ALERT_LEN - 3].rstrip() + "...") if len(alert) > MAX_ALERT_LEN else alert


def query_peek(
    socket_path: str,
    *,
    agent: str | None = None,
    seat: str | None = None,
    session: str | None = None,
    ticket: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict | None:
    req: dict[str, object] = {"tz": 2, "peek": True}
    for k, v in (("seat", seat), ("agent", agent), ("session", session), ("ticket", ticket)):
        if v:
            req[k] = v
    raw = (json.dumps(req, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(socket_path)
        sock.sendall(raw)
        buf = bytearray()
        while len(buf) < 65_536 and (chunk := sock.recv(4096)):
            buf.extend(chunk)
            if b"\n" in chunk:
                break
    except OSError:
        return None
    finally:
        sock.close()
    line = bytes(buf.split(b"\n", 1)[0])
    try:
        reply = json.loads(line.decode("utf-8")) if line else None
    except (UnicodeDecodeError, ValueError):
        return None
    return reply if isinstance(reply, dict) else None


def run_peek(
    fleet_name: str,
    home: str | os.PathLike[str] | None = None,
    agent: str | None = None,
    seat: str | None = None,
    hook_json: bool = True,
    *,
    socket_path: str | os.PathLike[str] | None = None,
    session: str | None = None,
    ticket: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    stream: TextIO | None = None,
) -> int:
    """Query fast `peek`; print alert only when urgent, else stay silent (`0` tokens) and exit `0`."""
    if socket_path is not None:
        sock_path = os.path.abspath(os.fspath(socket_path))
    else:
        try:
            sock_path = _face_sock(find_fleet_dir(fleet_name, home=home, prefer=("sock", "joins")))
        except TicketError:
            return 0

    if seat is None and agent is None and session is None:
        session = os.environ.get("CLAUDE_CODE_SESSION_ID") or None
    if ticket is None:  # the daemon only names a seat for a caller holding its ticket
        from ..cli.client import held_ticket

        ticket = held_ticket(fleet_name, agent=agent, session=session).get("ticket")

    reply = query_peek(sock_path, agent=agent, seat=seat, session=session, ticket=ticket, timeout=timeout)
    if (not reply or not reply.get("ok")) and seat is None and agent is None:
        from ..cli.client import _load_cli_seat, _state_path

        saved = _load_cli_seat(_state_path(fleet_name))
        if saved.get("fleet") == fleet_name and isinstance(saved.get("seat"), str):
            reply = query_peek(sock_path, seat=saved["seat"], ticket=ticket or saved.get("ticket"), timeout=timeout)
    if not reply or not reply.get("ok"):
        return 0
    urgent = (
        bool(reply["urgent"])
        if "urgent" in reply
        else bool(reply.get("cancelled") or reply.get("collisions") or (reply.get("owes") or 0) > 0 or (reply.get("inbox_unread") or 0) > 0)
    )
    if not urgent:
        return 0

    alert = format_alert(reply)
    out = stream if stream is not None else sys.stdout
    if hook_json:
        payload = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": alert}}
        out.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
    else:
        out.write(alert + "\n")
    out.flush()
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tz-peek", description="Fast urgent-update peek for Thinkzero v2 hooks")
    p.add_argument("fleet_pos", nargs="?", metavar="fleet", help="Fleet name")
    p.add_argument("--fleet", "-f", default=None, help="Fleet name (default: $TZ_FLEET or tz)")
    p.add_argument("--home", help="Parent fleet home directory")
    p.add_argument("--socket", help="Explicit Unix socket path")
    p.add_argument("--agent", help="Agent name")
    p.add_argument("--seat", help=argparse.SUPPRESS)  # connection id; hooks pass it, people use --agent
    p.add_argument("--session", help="Session id")
    p.add_argument("--claude-hook", action="store_true", help="Emit Claude Code PreToolUse JSON")
    args = p.parse_args(argv)
    fleet = args.fleet or args.fleet_pos or os.environ.get("TZ_FLEET", "tz")
    return run_peek(
        fleet, home=args.home, agent=args.agent, seat=args.seat, hook_json=args.claude_hook, socket_path=args.socket, session=args.session
    )


if __name__ == "__main__":
    raise SystemExit(main())

"""Old name of the daemon, hook and MCP code. Everything here moved; these names stay so old imports keep working."""

from ..hooks.install import check_socket_health, format_radar, inspect_environment, normalize_hook_path, query_radar, run_hook, run_init
from ..mcp.session import INVITE_TOOL, JOIN_TOOL, PROTOCOL_VERSION, SERVER_INFO, McpSession
from ..hooks.urgent import format_alert, query_peek, run_peek
from ..mcp.stdio import TranscriptTailer, run_join_relay, run_ticket_relay
from ..daemon.server import FaceServer, serve
from ..daemon.auth import (
    DEFAULT_TTL,
    MAX_CLI_TTL,
    MAX_MCP_TTL,
    TicketError,
    default_home,
    ensure_key,
    find_fleet_dir,
    issue_ticket,
    make_invite,
    read_join_code,
    resolve_fleet_dir,
    valid_code,
    verify_ticket,
)

__all__ = [
    "DEFAULT_TTL",
    "INVITE_TOOL",
    "JOIN_TOOL",
    "MAX_CLI_TTL",
    "MAX_MCP_TTL",
    "PROTOCOL_VERSION",
    "SERVER_INFO",
    "FaceServer",
    "McpSession",
    "TicketError",
    "TranscriptTailer",
    "check_socket_health",
    "default_home",
    "ensure_key",
    "find_fleet_dir",
    "format_alert",
    "format_radar",
    "inspect_environment",
    "issue_ticket",
    "make_invite",
    "normalize_hook_path",
    "query_peek",
    "query_radar",
    "read_join_code",
    "resolve_fleet_dir",
    "run_hook",
    "run_init",
    "run_join_relay",
    "run_peek",
    "run_ticket_relay",
    "serve",
    "valid_code",
    "verify_ticket",
]

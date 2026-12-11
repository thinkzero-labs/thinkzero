"""Old name of the daemon and report code. Everything here moved; these names stay so old imports keep working."""

from __future__ import annotations

from ..core.types import valid_name
from ..daemon.paths import default_home, fleet_dir, fleet_log_path
from ..cli.status_table import build_board, render_board_markdown, render_now_block, update_board_markers
from ..hooks.git_commit import emit_post_commit, extract_commit_info, install_post_commit_hook
from ..cli.log_report import analyze_log, format_report
from ..daemon.lifecycle import (
    ConfigMismatchError,
    Program,
    Stand,
    StandBusyError,
    StandError,
    check_pinned_config,
    load_program,
    not_back,
    stand_status,
    stand_stop,
    start_stand_daemon,
)

__all__ = [
    "ConfigMismatchError",
    "Program",
    "Stand",
    "StandBusyError",
    "StandError",
    "analyze_log",
    "build_board",
    "check_pinned_config",
    "default_home",
    "emit_post_commit",
    "extract_commit_info",
    "fleet_dir",
    "fleet_log_path",
    "format_report",
    "install_post_commit_hook",
    "load_program",
    "not_back",
    "render_board_markdown",
    "render_now_block",
    "stand_status",
    "stand_stop",
    "start_stand_daemon",
    "update_board_markers",
]

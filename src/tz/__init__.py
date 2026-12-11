"""Thinkzero v2: minimal transactional coordination kernel for multi-agent fleets."""

__version__ = "2.1.1"  # the one typed version. pyproject.toml reads it; tools/bump_version.py copies it into the manifests

import os
import sys

# Checked before any import that needs fcntl, Unix sockets or 3.12 syntax. Run as the CLI, the user gets
# one line and exit 2. Imported as a library, the host gets an ImportError it can catch.
_why = (
    "Windows not supported, use WSL" if sys.platform == "win32"
    else "needs Python 3.12 or newer, this is %d.%d (%s). Fix: uv tool install thinkzero" % (sys.version_info[0], sys.version_info[1], sys.executable)
    if sys.version_info < (3, 12) else ""
)
if _why:
    if os.path.basename(sys.argv[0] if sys.argv else "") in ("-m", "tz", "thinkzero", "__main__.py"):
        sys.stderr.write("tz: %s\n" % _why)
        raise SystemExit(2)
    raise ImportError("tz: " + _why)

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .core import BatchPoolRules, Busy, CollisionRules, Fleet, Refused, Rules, Seat, StandingRules, State, TournamentRules

    Agent = Seat


def __getattr__(name: str) -> object:
    """Load the kernel on first use. `from tz import Fleet` works as before, and `tz --version` does not pay for it."""
    if name.startswith("_") or name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from . import core

    value = getattr(core, "Seat" if name == "Agent" else name)  # Agent is the plain name. Seat stays: logs and old code use it
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})


__all__ = [
    "Agent",
    "BatchPoolRules",
    "Busy",
    "CollisionRules",
    "Fleet",
    "Refused",
    "Rules",
    "Seat",
    "StandingRules",
    "State",
    "TournamentRules",
    "__version__",
]

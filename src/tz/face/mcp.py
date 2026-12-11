"""Moved to `tz.mcp.session`. This name stays so old imports keep working."""
import sys

from ..mcp import session as _new

sys.modules[__name__] = _new

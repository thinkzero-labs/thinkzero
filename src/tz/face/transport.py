"""Moved to `tz.mcp.transport`. This name stays so old imports keep working."""
import sys

from ..mcp import transport as _new

sys.modules[__name__] = _new

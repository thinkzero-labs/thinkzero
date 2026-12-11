"""Moved to `tz.mcp.stdio`. This name stays so old imports keep working."""
import sys

from ..mcp import stdio as _new

sys.modules[__name__] = _new

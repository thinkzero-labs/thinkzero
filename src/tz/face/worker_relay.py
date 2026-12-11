"""Moved to `tz.mcp.worker_stdio`. This name stays so old imports keep working."""
import sys

from ..mcp import worker_stdio as _new

sys.modules[__name__] = _new

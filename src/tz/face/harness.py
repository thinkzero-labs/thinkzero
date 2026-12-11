"""Moved to `tz.mcp.detect_harness`. This name stays so old imports keep working."""
import sys

from ..mcp import detect_harness as _new

sys.modules[__name__] = _new

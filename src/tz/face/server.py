"""Moved to `tz.daemon.server`. This name stays so old imports keep working."""
import sys

from ..daemon import server as _new

sys.modules[__name__] = _new

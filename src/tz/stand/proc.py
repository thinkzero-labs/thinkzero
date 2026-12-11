"""Moved to `tz.daemon.process`. This name stays so old imports keep working."""
import sys

from ..daemon import process as _new

sys.modules[__name__] = _new

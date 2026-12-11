"""Moved to `tz.daemon.worker`. This name stays so old imports keep working."""
import sys

from ..daemon import worker as _new

sys.modules[__name__] = _new

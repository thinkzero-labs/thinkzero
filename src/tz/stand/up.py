"""Moved to `tz.daemon.lifecycle`. This name stays so old imports keep working."""
import sys

from ..daemon import lifecycle as _new

sys.modules[__name__] = _new

"""Moved to `tz.daemon.auth`. This name stays so old imports keep working."""
import sys

from ..daemon import auth as _new

sys.modules[__name__] = _new

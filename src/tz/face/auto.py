"""Moved to `tz.daemon.autostart`. This name stays so old imports keep working."""
import sys

from ..daemon import autostart as _new

sys.modules[__name__] = _new

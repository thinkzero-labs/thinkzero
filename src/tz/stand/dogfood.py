"""Moved to `tz.cli.daily_stats`. This name stays so old imports keep working."""
import sys

from ..cli import daily_stats as _new

sys.modules[__name__] = _new

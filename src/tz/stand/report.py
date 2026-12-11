"""Moved to `tz.cli.log_report`. This name stays so old imports keep working."""
import sys

from ..cli import log_report as _new

sys.modules[__name__] = _new

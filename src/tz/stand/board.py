"""Moved to `tz.cli.status_table`. This name stays so old imports keep working."""
import sys

from ..cli import status_table as _new

sys.modules[__name__] = _new

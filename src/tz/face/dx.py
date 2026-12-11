"""Moved to `tz.cli.output`. This name stays so old imports keep working."""
import sys

from ..cli import output as _new

sys.modules[__name__] = _new

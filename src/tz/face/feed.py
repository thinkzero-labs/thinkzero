"""Moved to `tz.cli.inbox`. This name stays so old imports keep working."""
import sys

from ..cli import inbox as _new

sys.modules[__name__] = _new

"""Moved to `tz.cli.verbs`. This name stays so old imports keep working."""
import sys

from ..cli import verbs as _new

sys.modules[__name__] = _new

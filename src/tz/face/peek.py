"""Moved to `tz.hooks.urgent`. This name stays so old imports keep working."""
import sys

from ..hooks import urgent as _new

sys.modules[__name__] = _new

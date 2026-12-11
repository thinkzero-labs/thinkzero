"""Moved to `tz.hooks.install`. This name stays so old imports keep working."""
import sys

from ..hooks import install as _new

sys.modules[__name__] = _new

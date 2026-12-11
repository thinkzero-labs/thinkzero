"""Moved to `tz.ui.top`. This name stays so old imports keep working."""
import sys

from ..ui import top as _new

sys.modules[__name__] = _new

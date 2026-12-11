"""Moved to `tz.cli.client`. This name stays so old imports keep working."""
import sys

from ..cli import client as _new

sys.modules[__name__] = _new

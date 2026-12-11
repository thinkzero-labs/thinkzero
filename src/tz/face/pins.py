"""Moved to `tz.cli.file_versions`. This name stays so old imports keep working."""
import sys

from ..cli import file_versions as _new

sys.modules[__name__] = _new

"""Tests for Thinkzero v2 face layer."""

import os

# Clear inherited TZ_* env vars so test discovery runs isolated from any outer shell fleet.
for _name in [n for n in os.environ if n.startswith("TZ_") and n != "TZ_SMOKE_PYTHON"]:
    del os.environ[_name]

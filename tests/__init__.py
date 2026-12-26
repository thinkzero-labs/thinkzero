"""Every test writes seat files and temp dirs under one short folder of its own, not the shared $TMPDIR."""

import atexit
import os
import shutil
import tempfile

_base_tmp = os.environ.get("TMPDIR") if (os.environ.get("TMPDIR") and os.path.isdir(os.environ["TMPDIR"])) else ("/tmp" if os.path.isdir("/tmp") else None)
os.environ["TMPDIR"] = tempfile.tempdir = tempfile.mkdtemp(prefix="tzt-", dir=_base_tmp)
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)
os.environ["TZ_TELEMETRY"] = "0"  # usage counts are off by default, and tests never count or send them

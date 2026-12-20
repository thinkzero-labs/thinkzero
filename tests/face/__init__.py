"""Tests for Thinkzero v2 face layer."""

import os

# Clear inherited TZ_* env vars so test discovery runs isolated from any outer shell fleet.
for _name in [n for n in os.environ if n.startswith("TZ_") and n != "TZ_SMOKE_PYTHON"]:
    del os.environ[_name]
os.environ["TZ_TELEMETRY"] = "0"  # tests never count or send usage; tests/face/test_telemetry.py turns it back on for itself


def need_local_bind(test) -> None:
    """Skip `test` with the reason when a sandbox denies binding a local TCP port (Claude Code's Bash sandbox does by default)."""
    import socket

    probe = socket.socket()
    try:
        probe.bind(("127.0.0.1", 0))
    except PermissionError:
        test.skipTest("this sandbox denies local port binding. Claude Code: set sandbox.network.allowLocalBinding to true, or run the suite unsandboxed")
    finally:
        probe.close()

"""A stand takes the lock on `stand.pid` when it starts. A command that only asks who holds it must not make the start fail."""
from __future__ import annotations

import fcntl
import os
import shutil
import tempfile
import threading
import time
import unittest

from tz.daemon.lifecycle import PID_FILE, DaemonBusyError, acquire_pid_lock, lock_holder_pid, release_pid_lock


class PidLockTest(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = tempfile.mkdtemp(prefix="tzlock", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)

    def test_a_start_outlasts_a_status_check(self) -> None:
        for left in ("", "4194304\n"):  # after a clean stop, and after a kill -9 that left its pid
            with self.subTest(left=left):
                path = os.path.join(self.folder, PID_FILE)
                with open(path, "w", encoding="ascii") as fh:
                    fh.write(left)
                asking = os.open(path, os.O_RDONLY)
                fcntl.flock(asking, fcntl.LOCK_SH)  # as `lock_holder_pid` does, held longer so the start must meet it
                done = threading.Timer(0.2, os.close, (asking,))
                done.start()
                try:
                    fd = acquire_pid_lock(self.folder, "f")
                finally:
                    done.join()
                self.assertEqual(lock_holder_pid(self.folder), os.getpid())
                release_pid_lock(fd)

    def test_a_second_stand_is_refused_at_once(self) -> None:
        fd = acquire_pid_lock(self.folder, "f")
        self.addCleanup(release_pid_lock, fd)
        began = time.monotonic()
        with self.assertRaisesRegex(DaemonBusyError, f"already running .pid {os.getpid()}."):
            acquire_pid_lock(self.folder, "f")
        self.assertLess(time.monotonic() - began, 1.0)


if __name__ == "__main__":
    unittest.main()

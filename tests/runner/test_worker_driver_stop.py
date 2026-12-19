"""An idle driver's cancelled wait can retire its registration before cleanup."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from tz.runner import worker_driver


class IdleStop(unittest.TestCase):
    def run_until_stop(self, stop, cleanup_error):
        args = SimpleNamespace(fleet="demo", home=None, command=["resume"], once=True, release=False)
        calls = []

        def rpc(_transport, method, params, *args):
            calls.append(method)
            if method == "tz/driver.register":
                return {"driver": "fixture"}
            if method == "tz/driver.next":
                raise stop
            self.assertEqual(method, "tz/driver.unregister")
            raise cleanup_error

        with (patch.object(worker_driver, "rpc", rpc),
              patch.object(worker_driver, "local_transport"),
              patch.object(worker_driver.signal, "signal")):
            try:
                worker_driver.run_driver(args)
            finally:
                self.assertEqual(calls, ["tz/driver.register", "tz/driver.next", "tz/driver.unregister"])

    def test_idle_termination_keeps_exit_status_after_daemon_cancel(self):
        for stop in (SystemExit(143), KeyboardInterrupt()):
            with self.subTest(stop=stop):
                with self.assertRaises(type(stop)) as caught:
                    self.run_until_stop(stop, ValueError("unknown driver"))
                self.assertIs(caught.exception, stop)

    def test_other_cleanup_failures_surface(self):
        with self.assertRaisesRegex(ValueError, "daemon closed"):
            self.run_until_stop(SystemExit(143), ValueError("daemon closed"))

    def test_unknown_driver_outside_shutdown_is_visible(self):
        with self.assertRaisesRegex(ValueError, "unknown driver"):
            self.run_until_stop(ValueError("unknown driver"), ValueError("unknown driver"))

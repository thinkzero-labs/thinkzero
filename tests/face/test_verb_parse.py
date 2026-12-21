import contextlib
import io
import time
import unittest

from tz.__main__ import build_parser, main
from tz.cli.output import flag_misuse


class OptionBetweenArgs(unittest.TestCase):
    """Python 3.12.3 refused an option placed before the last optional positional. Every verb of that shape must take it."""

    def parse(self, *argv):
        return build_parser().parse_args(list(argv))

    def test_claim(self):
        a = self.parse("claim", "a.txt", "--mode", "exclusive", "own it")
        self.assertEqual((a.target, a.mode, a.intent), ("a.txt", "exclusive", ["own it"]))

    def test_claim_many_paths(self):
        a = self.parse("claim", "a.txt", "b.txt", "--ttl", "5", "own it")
        self.assertEqual((a.target, a.ttl, a.intent), ("a.txt", 5.0, ["b.txt", "own it"]))

    def test_send(self):
        a = self.parse("send", "bob", "--ask", "hello")
        self.assertEqual((a.to, a.ask, a.body), ("bob", True, "hello"))

    def test_put(self):
        a = self.parse("put", "k", "--about", "x.py", "the fact")
        self.assertEqual((a.key, a.about, a.fact), ("k", ["x.py"], ["the fact"]))

    def test_done(self):
        a = self.parse("done", "a.txt", "--etag", "e1", "made it")
        self.assertEqual((a.etag, a.summary), ("e1", ["a.txt", "made it"]))

    def test_done_notify_points_to_handback(self):
        for notify in (["--notify", "lead"], ["--notify=lead"], ["--notify"]):
            with self.subTest(notify=notify), contextlib.redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(main(["done", "a.txt", "made it", *notify]), 2)
                message = stderr.getvalue()
                self.assertIn("tz done: does not take --notify", message)
                self.assertIn('tz put handback/<name> "what changed" --notify <seat>', message)

    def test_done_notify_can_be_literal_after_separator(self):
        a = self.parse("done", "a.txt", "--", "--notify")
        self.assertEqual(a.summary, ["a.txt", "--notify"])
        self.assertIsNone(flag_misuse(["done", "a.txt", "--", "--notify"]))
        self.assertIsNone(flag_misuse(["done", "--notify", "--help"]))

    def test_remainder_verbs_still_pass_the_rest_through(self):
        a = self.parse("link", "--host", "h", "--remote-dir", "/r", "--", "tz", "brief")
        self.assertEqual(a.far[-2:], ["tz", "brief"])


class ReportWindow(unittest.TestCase):
    def test_durations_count_back_from_now(self):
        from tz.cli.log_report import _parse_ts

        now = time.time()
        for text, secs in (("90m", 5400), ("24h", 86400), ("7d", 604800)):
            self.assertAlmostEqual(_parse_ts(text), now - secs, delta=5)

    def test_iso_time_still_works(self):
        from tz.cli.log_report import _parse_ts

        self.assertEqual(_parse_ts("2026-12-10T00:00:00Z"), 1796860800.0)

    def test_bad_time_names_the_forms(self):
        from tz.cli.log_report import _parse_ts

        with self.assertRaisesRegex(ValueError, "90m, 24h, 7d"):
            _parse_ts("soon")


class WaitTimeout(unittest.TestCase):
    def wait(self, seconds, kind="free"):
        from unittest.mock import patch
        from tz.cli.verbs import run_wait

        clock = [0.0]

        def slept(_transport, _method, params, timeout=None):  # the daemon holds each call for its full timeout
            clock[0] += params["timeout_ms"] / 1000
            return {"status": "timeout"}

        err = io.StringIO()
        with contextlib.redirect_stderr(err), patch("tz.mcp.worker_stdio.local_transport"), \
                patch("tz.cli.verbs.time.monotonic", new=lambda: clock[0]), \
                patch("tz.mcp.worker_stdio.rpc", side_effect=slept) as rpc:
            code = run_wait("example", None, "a b", timeout=seconds, kind=kind)
        return code, err.getvalue(), rpc

    def test_bad_timeout_is_explained_before_connecting(self):
        for seconds in (680, -1, float("inf"), float("nan")):
            with self.subTest(seconds=seconds):
                code, err, rpc = self.wait(seconds)
                self.assertEqual(code, 2)
                self.assertIn("--timeout", err)
                self.assertIn("0 to 600 seconds", err)
                self.assertIn("tz wait --scope 'a b' --timeout 60", err)
                rpc.assert_not_called()

    def test_timeout_hint_can_be_retried(self):
        for seconds, retry in ((0, 60), (30, 120), (151, 600), (600, 600)):
            code, err, rpc = self.wait(seconds, "changed")
            self.assertEqual(code, 1)
            # The wait is asked in slices of at most ALONE_S, so it can stop once every other seat has left.
            slices = [c.args[2]["timeout_ms"] for c in rpc.call_args_list]
            self.assertEqual(sum(slices), seconds * 1000)
            self.assertLessEqual(max(slices), 5000)
            self.assertIn(f"tz wait --key 'a b' --timeout {retry}", err)


class ReplyTarget(unittest.TestCase):
    def test_short_id_as_recv_prints_it(self):
        from tz.__main__ import _msg_address

        self.assertEqual(_msg_address("tz", "m592"), "tz://tz/msg/m592")
        self.assertEqual(_msg_address("tz", "tz://tz/msg/m592"), "tz://tz/msg/m592")
        self.assertEqual(_msg_address("tz", "other"), "other")


if __name__ == "__main__":
    unittest.main()

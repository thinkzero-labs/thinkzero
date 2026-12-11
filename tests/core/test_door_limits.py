from __future__ import annotations

import tempfile
import unittest

from tz.core import Fleet
from tz.core.resources import MAX_TTL_MS


class TestDoorLimits(unittest.TestCase):
    def test_caller_cannot_set_the_clock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, Fleet("door", home=tmp) as fl:
            a, b = fl.join("alice"), fl.join("bob")
            self.assertEqual(a.call("acquire_resource", {"scope": "src/a.py", "mode": "exclusive"})["ok"]["status"], "granted")
            r = b.call("acquire_resource", {"scope": "src/a.py", "mode": "exclusive", "now_ms": 10**15})
            self.assertIn("now_ms", r["refused"])
            self.assertEqual([g["holder"] for g in fl.resources("src/a.py")], ["alice"])
            gid = fl.resources("src/a.py")[0]["id"]
            for tool, args in (("renew_resource", {"grant_id": gid}), ("expire_resource", {"grant_id": gid}), ("resources", {})):
                self.assertIn("now_ms", a.call(tool, {**args, "now_ms": 0})["refused"], tool)

    def test_ttl_has_a_cap_and_bad_types_are_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, Fleet("door", home=tmp) as fl:
            a = fl.join("alice")
            self.assertIn(str(MAX_TTL_MS), a.call("acquire_resource", {"scope": "y", "ttl_ms": MAX_TTL_MS + 1})["refused"])
            self.assertIn(str(MAX_TTL_MS), a.call("acquire_resource", {"scope": "y", "ttl_ms": 10**400})["refused"])
            gid = a.call("acquire_resource", {"scope": "y", "ttl_ms": MAX_TTL_MS})["ok"]["grant"]["id"]
            self.assertIn(str(MAX_TTL_MS), a.call("renew_resource", {"grant_id": gid, "ttl_ms": MAX_TTL_MS + 1})["refused"])
            self.assertTrue(a.call("wait_resource", {"scope": "y", "timeout": 0.05})["ok"]["free"])
            self.assertIn("refused", a.call("acquire_resource", {"scope": "z", "ttl_ms": "abc"}))
            self.assertIn("refused", a.call("acquire_resource", {"scope": "z\ud800"}))


if __name__ == "__main__":
    unittest.main()

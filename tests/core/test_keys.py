"""Text shaped like a key never reaches the log. Every key here is made up, and put together at run time so no scanner takes it for a real one."""

from __future__ import annotations

import hashlib
import os
import tempfile
import time
import unittest
import zlib

from tz.core import Fleet, Refused
from tz.core.keys import ALLOW, KeyShaped, found, hide
from tz.core.log import read_log

GH = "ghp_" + "Zq7" * 12
SHAPED = {
    GH: "github token", "github_pat_" + "a1B2" * 8: "github token", "AKIA" + "QRSTUVWX23456789": "aws key",
    "sk-ant-" + "api03-" + "x9Y" * 10: "api key", "xoxb-" + "123456789012-ab": "api key",
    "ghs_" + "123456_" + "eyJ" + "a1B2" * 30: "github token", "glpat-" + "x9Y-" * 6: "access token", "hf_" + "Zq7" * 11 + "a": "access token",
    "npm_" + "Zq7" * 12: "access token", "pypi-" + "AgEI" * 15: "access token",
    "-----BEGIN RSA " + "PRIVATE KEY-----\nMIIabc\nxyz\n-----END RSA " + "PRIVATE KEY-----": "private key",
    "-----BEGIN PGP " + "PRIVATE KEY BLOCK-----\n\nlQOYabc\n=ab12\n-----END PGP " + "PRIVATE KEY BLOCK-----": "private key", "sk-" + "Zq7x" * 12: "api key", "sk-" + "0a1b" * 8: "api key",
    "postgres://app:" + "s3cretpass@db.example.invalid": "password in a url",
    "sk_live_" + "Zq7" * 8: "api key", "rk_live_" + "x9Y" * 8: "api key", "sk-svcacct-" + "x9Y_" * 8: "api key", "sk-admin-" + "x9Y-" * 8: "api key",
    "tskey-auth-" + "kZq7x9CNTRL-" + "Zq7" * 8: "api key", "AIza" + "Sy" + "Zq7" * 11: "api key",
}
SECRET = "Zq7/" * 9 + "x9+Y"  # as long as an AWS secret key. It has no mark of its own, so only its name gives it away
PLAIN = ("", "use signed tokens", "sign_token(user, ttl)", "ghp_short", "task-runner", "https://example.invalid/a?b=c", "https://user:password@host/x",
         "postgres://user:<password1>@host/x", "postgres://u:${DB_PASS1}@h/x", "a" * 64, "0123456789abcdef" * 4, "tz://f/claim/77eef01ec00c709c", "ssh://git@github.com/o/r.git",
         "xoxb-" + "your-token-here", "sk-ant-" + "your-key-goes-in-this-place", "sk_live_" + "x" * 24, "sk_test_" + "Zq7" * 8, "sk_live_ is how they start", "task-" + "a1B2" * 9, "a-sk-" + "a1B2" * 9, "sk-" + "a1B2" * 9 + "-more", "sk-" + "x" * 40, "-----BEGIN PGP " + "PUBLIC KEY BLOCK-----\nabc", "tskey-auth-" + "your-key-here",
         "disk_live_" + "Zq7" * 8, "AIza" + "Short1", "a1B2" * 9 + "AIza" + "a1B2" * 20, "export AWS_SECRET_ACCESS_KEY=$SECRET", "aws_secret_access_key = <the key, forty letters>",
         "aws_secret_access_key=" + "x" * 40, "aws_secret_access_key: " + "0123456789abcdef" * 4, "a commit " + "0123456789" * 4, SECRET)


class Keys(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        self.fleet = Fleet("k", home=self.home, captains=("ann",))
        self.addCleanup(lambda: self.fleet.close())
        self.ann = self.fleet.join("ann")

    def call(self, tool: str, **args: object) -> dict:
        return self.fleet.call(self.ann.token, tool, args)

    def kept(self, text: str) -> list[str]:
        """Files under the fleet's home that hold the text, as typed or as JSON writes it."""
        forms, out = (text.encode(), text.replace("\n", "\\n").encode()), []
        for folder, _dirs, names in os.walk(self.home):
            for name in names:
                with open(os.path.join(folder, name), "rb") as fh:
                    data = fh.read()
                if any(f in data for f in forms):
                    out.append(name)
        return out

    def test_each_shape_is_found_wherever_it_sits(self) -> None:
        for text, rule in SHAPED.items():
            for value in (text, f"see {text}, ok", f"line\n{text}", {"a": [1, {"b": text}]}, {text: None}, ("x", [text])):
                self.assertEqual(list(found(value).values()), [rule], rule)
            self.assertNotIn(text, hide(f"see {text} and {text}"))
        for text in PLAIN:
            self.assertEqual(found(text), {}, text)
            self.assertEqual(hide(text), text)

    def test_an_aws_secret_key_is_found_by_its_name_and_only_the_key_is_hidden(self) -> None:
        for text in (f"aws_secret_access_key = {SECRET}", f"AWS_SECRET_ACCESS_KEY={SECRET}", f'AWS_SECRET_KEY: "{SECRET}"', f'{{"SecretAccessKey": "{SECRET}", "b": 1}}', f"secretAccessKey='{SECRET}'"):
            self.assertEqual(found(text), {hashlib.sha256(SECRET.encode()).hexdigest()[:16]: "aws secret key"}, text)  # one yes covers each way to write it
            self.assertEqual(hide(text), text.replace(SECRET, "[aws secret key]"))

    def test_a_private_key_of_any_length_is_found_and_hidden_whole(self) -> None:
        begin, end = "-----BEGIN RSA " + "PRIVATE KEY-----", "-----END RSA " + "PRIVATE KEY-----"
        for size in (8000, 8192, 8193, 12000, 60000):
            body = "\n".join("Zq7+/x0B" * 8 for _ in range(size // 65 + 1))[:size]
            for key in (f"{begin}\n{body}\n{end}", f"{begin}\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-256-CBC,0A1B\n\n{body}\n{end}",
                        f"{begin}\r\n{body}\r\n{end}".replace("\n", "\\n").replace("\r", "\\r")):  # as it is, with a password, and inside a JSON text
                with self.subTest(size=size, start=key[32:50]):
                    self.assertEqual(found(f"it is {key} there; thanks!"), {hashlib.sha256(key.encode()).hexdigest()[:16]: "private key"})
                    self.assertEqual(hide(f"it is {key} there; thanks!"), "it is [private key] there; thanks!")
            self.assertEqual(set(found(f"it is {begin}\n{body}").values()), {"private key"}, "one without its end")
        code = f'if text.startswith("{begin}"):\n    key = load(text); use(key)\n' + "# and then a lot of other code; see [1]\n" * 600
        for text in (code, code + end):
            self.assertEqual(found(text), {}, "code that names the first line of a key holds none")

    def test_a_text_full_of_marks_is_read_in_one_pass(self) -> None:
        for mark in ("tskey-auth-", "sk_live_" + "x" * 20 + " ", "aws_secret_key=" + "x" * 40 + "\n", "AIza", "sk-admin-", ("-----BEGIN RSA " + "PRIVATE KEY-----\n") * 200 + "!", "-----BEGIN RSA " + "PRIVATE KEY-----!"):
            start = time.process_time()
            found(mark * (400_000 // len(mark)))
            self.assertLess(time.process_time() - start, 5, mark)  # about 0.02 s. A pattern that reads on from every mark takes minutes

    def test_every_act_is_refused_and_nothing_keeps_the_text(self) -> None:
        self.call("spawn", objective="work", agent="ann")
        self.call("take")
        for text in SHAPED:
            acts = {"publish": dict(claim={"kind": "evidence", "body": text}, key="note/a"), "send": dict(to="ann", body=text), "spawn": dict(objective=text),
                    "note": dict(text=text), "finish": dict(result={"r": [text]}), "fail": dict(note=text), "leave": dict(why=text),
                    "acquire_resource": dict(scope="a.py", note=text)}
            for tool, args in acts.items():
                before = self.fleet.seq
                got = self.call(tool, **args)
                self.assertIn("looks like it holds a key", str(got.get("refused")), tool)
                self.assertNotIn(text, str(got), tool)
                new = {ev["kind"] for ev in read_log(self.fleet.path)[0] if ev["seq"] > before}
                self.assertLessEqual(new, {"refused", "call", "log.head"}, tool)  # no part of the act
            self.assertEqual(self.kept(text), [])

    def test_a_name_a_key_and_a_big_value_are_checked_too(self) -> None:
        for args in (dict(claim={"kind": "evidence", "body": "x"}, key=f"note/{GH}"), dict(claim={"kind": "evidence", "body": "x", "cites": [GH]}),
                     dict(claim={"kind": "evidence", "body": "a " * 20_000 + GH}, key="note/big"), dict(claim={"kind": "evidence", "body": "x"}, key="a", about=[GH])):
            self.assertIn("refused", self.call("publish", **args))
        self.assertIn("refused", self.call(GH))
        self.assertIn("refused", self.call("cancel", item=GH))
        self.assertIn("refused", self.call("send", to=GH, body="hi"))
        with self.assertRaises(Refused):
            self.fleet.join(GH)
        with self.assertRaises(Refused):
            self.fleet.publish({"kind": "evidence", "body": "a " * 20_000 + GH})  # the program's own way in, past `call`
        self.assertEqual(self.kept(GH), [])

    def test_reading_is_never_refused(self) -> None:
        self.assertEqual(self.call("find", query=GH).get("ok"), [])
        self.assertEqual(self.kept(GH), [])

    def test_a_made_up_test_key_goes_in_once_it_is_named_and_no_other_does(self) -> None:
        note = {"kind": "evidence", "body": f"the test uses {GH}"}
        why = str(self.call("publish", claim=note, key="note/a")["refused"])
        self.assertIn("stop and ask a person", why)
        self.assertNotIn(ALLOW, why)  # an agent is not told how to let itself through
        ident = why.split("by its id (")[1].split(")")[0]
        self.assertEqual([ident], list(found(GH)))
        self.assertIn("ok", self.call("publish", claim={"kind": "evidence", "body": "made up, for tests"}, key=ALLOW + ident))
        self.assertIn("ok", self.call("publish", claim=note, key="note/a"))
        self.assertIn("refused", self.call("publish", claim={"kind": "evidence", "body": GH[:-1] + "x"}, key="note/b"))
        self.fleet.close()
        self.fleet = Fleet("k", home=self.home)  # a restart remembers it
        self.ann = self.fleet.join("ann")
        self.assertIn("ok", self.call("publish", claim=note, key="note/c"))
        self.assertIn("ok", self.call("publish", claim={"kind": "evidence", "body": None}, key=ALLOW + ident))  # taken back
        self.assertIn("refused", self.call("publish", claim=note, key="note/d"))

    def test_only_a_seat_with_the_steer_right_may_allow_one(self) -> None:
        bob = self.fleet.join("bob")
        yes = {"claim": {"kind": "evidence", "body": "fine by me"}, "key": ALLOW + next(iter(found(GH)))}
        self.assertIn("a person's yes", str(self.fleet.call(bob.token, "publish", yes)["refused"]))
        self.assertIn("refused", self.fleet.call(bob.token, "publish", {"claim": {"kind": "evidence", "body": GH}}))
        self.assertIn("ok", self.call("publish", **yes))
        self.assertIn("ok", self.fleet.call(bob.token, "publish", {"claim": {"kind": "evidence", "body": GH}}))

    def test_a_mark_inside_long_encoded_text_is_no_key_unless_its_checksum_is_right(self) -> None:
        run = "Zq7x" * 10
        self.assertEqual(found(run + GH), {})
        self.assertEqual(len(found(run + " " + GH)), 1)
        body = "Zq7" * 10
        n, end = zlib.crc32(body.encode()), ""
        for _ in range(6):
            n, r = divmod(n, 62)
            end = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"[r] + end
        self.assertEqual(list(found(run + "ghp_" + body + end).values()), ["github token"])
        self.assertEqual(len(found(run + "ghp_" + "a" * 10 + "ghp_" + body + end)), 1)  # a real one that starts inside a chance match

    def test_the_log_keeps_the_kind_of_key_and_no_id(self) -> None:
        self.call("publish", claim={"kind": "evidence", "body": GH})
        with open(self.fleet.path, encoding="utf-8") as fh:
            log = fh.read()
        self.assertIn("github token", log)
        self.assertNotIn(next(iter(found(GH))), log)

    def test_a_log_that_already_holds_one_still_opens_and_moves_on(self) -> None:
        ident = next(iter(found(GH)))
        self.call("publish", claim={"kind": "evidence", "body": "made up"}, key=ALLOW + ident)
        self.call("publish", claim={"kind": "evidence", "body": GH}, key="note/old")
        self.call("publish", claim={"kind": "evidence", "body": None}, key=ALLOW + ident)
        self.fleet.close()
        self.fleet = Fleet("k", home=self.home)  # as a log from before this check
        self.ann = self.fleet.join("ann")
        self.assertIn(GH, str(self.call("find", key="note/old")))
        self.assertIn("ok", self.call("publish", claim={"kind": "evidence", "body": "see the vault"}, key="note/old"))

    def test_the_message_counts_the_others(self) -> None:
        with self.assertRaisesRegex(KeyShaped, r"aws key, github token.*\([0-9a-f]{16}, and 1 more\)"):
            self.fleet.publish({"kind": "evidence", "body": " ".join(k for k, r in SHAPED.items() if r in ("aws key",)) + " " + GH})


if __name__ == "__main__":
    unittest.main()

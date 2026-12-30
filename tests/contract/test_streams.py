"""stdout, stderr, exit codes and cursor effects of the verbs on `tz help`, frozen against a scratch fleet.

Each test takes fresh seat names and paths (Seats.seat, Seats.path), so the tests in a class share one fleet but no state.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import unittest

from .harness import BIN, Seats, addr, env_for, interpreter

LEASE = r"lease=[0-9a-f]{16}"
AT = r"at: \d+:[0-9a-f]{16}\n"
BRIEF_KEYS = ["facts", "fleet", "held", "lapsed", "leases_status", "news", "offers", "overlaps", "seat", "seq", "since", "unread"]
MSG_KEYS = ["address", "body", "from", "id", "seq", "t", "to"]


class Claim(Seats):
    def test_granted_claim_is_one_ok_line_then_a_next_hint_on_stderr(self) -> None:
        a, p = self.seat(), self.path()
        r = self.tz(a, "claim", p, "rotate keys")
        self.assertEqual(r.rc, 0)
        self.assertRegex(r.out, rf"^ok claim {p} agent={a} {LEASE} ttl=120s\n$")  # Pi's readClaim reads `ttl=` from this line
        self.assertEqual(r.err, f'next: edit {p}, then tz done "what changed". The claim lapses after 120s with no tz call from this agent. Long run: tz renew --ttl 900\n')

    def test_ttl_and_exclusive_mode_show_in_the_ok_line(self) -> None:
        a, p = self.seat(), self.path()
        r = self.tz(a, "claim", "--ttl", "30", "--mode", "exclusive", p, "x")
        self.assertEqual(r.rc, 0)
        self.assertRegex(r.out, rf"^ok claim {p} exclusive agent={a} {LEASE} ttl=30s\n$")
        self.assertRegex(self.tz(a, "claim", "--block", self.path(), "x").out, r"^ok claim \S+ exclusive ")  # --block is the old spelling

    def test_reclaiming_your_own_file_is_a_clean_grant(self) -> None:
        a, p = self.seat(), self.path()
        self.ok(a, "claim", p, "x")
        self.assertEqual(self.tz(a, "claim", p, "x").rc, 0)

    def test_shared_overlap_exits_3_with_both_lines_on_stdout_and_no_tz_claim_on_stderr(self) -> None:
        a, b, p = self.seat(), self.seat(), self.path()
        self.ok(a, "claim", p, "intent one")
        r = self.tz(b, "claim", p, "intent two")
        self.assertEqual(r.rc, 3)
        lines = r.out.splitlines()
        self.assertEqual(len(lines), 2, r.out)
        self.assertRegex(lines[0], rf"^overlap: {a} is editing {p} \(intent one\), active \d+s ago, held \d+s, lapses in \S+\. Wait: tz wait {p}  Ask: tz ask {a} 'are you done with {p}\?'$")
        self.assertRegex(lines[1], rf"^not exclusive: {a} holds {p}, which meets your claim\. It is shared \(agent={b} {LEASE} ttl=120s\)\. Do not edit those until they are done or say yes$")
        # Pi: exit 3 and no `tz claim:` line on stderr means shared and granted. A refusal prints one.
        self.assertEqual(r.err, "")

    def test_advisory_mode_on_a_held_file_is_also_exit_3_shared(self) -> None:
        a, b, p = self.seat(), self.seat(), self.path()
        self.ok(a, "claim", p, "one")
        r = self.tz(b, "claim", "--mode", "advisory", p, "two")
        self.assertEqual((r.rc, r.err), (3, ""))
        self.assertIn("\nnot exclusive: ", r.out)

    def test_exclusive_conflict_exits_3_with_tz_claim_on_stderr_and_nothing_on_stdout(self) -> None:
        a, b, p = self.seat(), self.seat(), self.path()
        self.ok(a, "claim", "--mode", "exclusive", p, "ex")
        r = self.tz(b, "claim", p, "no")
        self.assertEqual((r.rc, r.out), (3, ""))
        self.assertRegex(r.err, rf"^tz claim: exclusive conflict: {p} held by {a} \(ex\), held \d+s, lapses in \S+\. Try: tz wait --scope {p}\n$")

    def test_done_by_path_releases_one_claim_and_a_stranger_gets_exit_2(self) -> None:
        a, b, p = self.seat(), self.seat(), self.path()
        self.ok(a, "claim", p, "x")
        stranger = self.tz(b, "done", p)
        self.assertEqual((stranger.rc, stranger.out, stranger.err), (2, "", f"tz done: no open key or claim {p}. Try: tz find --key claim/{b}/\n"))
        r = self.tz(a, "done", p, "fin")  # Pi's session shutdown names its paths, then a reason
        self.assertEqual((r.rc, r.err), (0, ""))
        self.assertRegex(r.out, rf"^ok done {p} released\nok put done/{a} tz://fx/claim/[0-9a-f]{{16}}\n$")

    def test_done_with_nothing_held_exits_2(self) -> None:
        a = self.seat()
        r = self.tz(a, "done")
        self.assertEqual((r.rc, r.out, r.err), (2, "", f"tz done: {a} holds no claim or task. Try: tz claim <path>\n"))

    def test_done_releases_everything_and_records_a_done_key(self) -> None:
        a = self.seat()
        self.ok(a, "claim", self.path(), "x")
        self.ok(a, "claim", self.path(), "y")
        r = self.tz(a, "done", "all done")
        self.assertEqual(r.rc, 0)
        self.assertRegex(r.out, rf"^ok put done/{a} tz://\S+\nok done {a} (sha=[0-9a-f]{{40}} )?released=2 files\n$")
        self.assertEqual(r.err, "next: tz claim <path> for the next task\n")
        record = json.loads(self.tz(a, "get", f"done/{a}", "--raw").out)
        self.assertEqual(sorted(record), ["committed", "dirty", "lapsed_count", "sha", "summary"])
        self.assertEqual((record["summary"], record["dirty"], record["lapsed_count"]), ("all done", [], 0))

    def test_done_withdraws_a_key(self) -> None:
        a, k = self.seat(), f"k/{self.seat('n')}"
        self.ok(a, "put", k, "v")
        r = self.tz(a, "done", k)
        self.assertEqual(r.rc, 0, self.show(r, "done", k))
        self.assertEqual(self.tz(a, "get", k).rc, 1)

    def test_done_on_a_record_you_claimed_frees_the_claim_and_keeps_the_record(self) -> None:
        a, b = self.seat(), self.seat()
        for seat, ttl in ((a, "600"), (b, "1")):  # the writer with a live claim, then another seat whose claim lapsed
            key = f"contract/{seat}"
            self.ok(a, "put", key, "the text")
            self.ok(seat, "claim", key, "edit it", "--ttl", ttl)
            if ttl == "1":
                time.sleep(1.5)
            r = self.ok(seat, "done", key)
            self.assertIn(f"ok done {key} released", r.out)
            self.assertIn(f"the record {key} stays", r.out)
            self.assertIn("the text", self.ok(b, "get", key).out)
            self.assertEqual(self.tz(b, "get", f"claim/{seat}/{key}").rc, 1)
        self.assertIn("closed", self.ok(a, "done", f"contract/{a}").out)  # no claim left: now it closes the record

    def test_done_finds_the_claim_from_a_subfolder_with_a_slash_or_after_leaving(self) -> None:
        a = self.seat()
        key, sub = f"contract/{a}", os.path.join(self.repo, "sub", a)
        os.makedirs(sub)
        self.ok(a, "put", key, "the text")
        for claimed, folder in ((key, sub), (key + "/", self.repo)):
            for args in (("claim", claimed, "edit it", "--ttl", "600"), ("done", key)):
                p = subprocess.run([*interpreter(), *([BIN] if BIN else ["-m", "tz"]), *args], cwd=folder, env=env_for(self.home, a), capture_output=True, text=True)
                self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("released", p.stdout)
            self.assertIn("the text", self.ok(a, "get", key).out)
        self.ok(a, "claim", key, "edit it", "--ttl", "600")
        self.ok(a, "leave", "back later")
        self.assertIn("closed", self.ok(a, "done", key).out)  # leaving gave the claim up, so this closes the record

    def test_done_cites_keeps_the_revision_it_acted_on(self) -> None:
        a, b, k = self.seat(), self.seat(), f"k/{self.seat('n')}"
        rev = addr(self.ok(a, "put", k, "v1").out)
        self.ok(b, "claim", self.path(), "x")
        r = self.tz(b, "done", "followed it", "--cites", rev)
        self.assertEqual(r.rc, 0, self.show(r, "done"))
        self.assertRegex(r.out, rf"^ok put done/{b} tz://fx/claim/[0-9a-f]{{16}}\nok done {b} ")
        self.assertEqual(self.ok(b, "read", addr(r.out)).json()["cites"], [rev])

    def test_done_on_one_path_with_cites_keeps_a_done_record_and_a_key_alone_has_nothing_to_cite(self) -> None:
        a, b, p, k = self.seat(), self.seat(), self.path(), f"k/{self.seat('n')}"
        rev = addr(self.ok(a, "put", k, "v1").out)
        self.ok(b, "claim", p, "x")
        r = self.tz(b, "done", p, "--cites", rev)
        self.assertEqual((r.rc, r.err), (0, ""), self.show(r, "done", p))
        self.assertRegex(r.out, rf"^ok done {p} released\nok put done/{b} tz://fx/claim/[0-9a-f]{{16}}\n$")
        self.assertEqual(self.ok(b, "read", addr(r.out.splitlines()[1])).json()["cites"], [rev])
        mine = f"k/{self.seat('n')}"
        self.ok(b, "put", mine, "v")
        r = self.tz(b, "done", mine, "--cites", rev)
        self.assertEqual((r.rc, r.out), (2, ""))  # closing a key is not work to cite on, and a refused call does nothing
        self.assertEqual(r.err, f'tz done: {mine} is a key and stays open: --cites needs work to keep it with, a released file or a whole tz done. Try: tz done {mine}, then tz done "what you did" --cites {rev}\n')
        self.assertIn("v", self.ok(b, "get", mine).out)
        self.assertEqual(self.ok(b, "done", mine).out, f"ok done {mine} closed\n")

    def test_done_with_a_citation_nobody_knows_releases_nothing(self) -> None:
        a, p, k = self.seat(), self.path(), f"k/{self.seat('n')}"
        rev, gone = addr(self.ok(a, "put", k, "v1").out), "tz://fx/claim/00000000deadbeef"
        self.ok(a, "claim", p, "x")
        for said in ((p,), (p, "why"), ("all of it",)):
            r = self.tz(a, "done", *said, "--cites", rev, "--cites", gone)
            self.assertEqual((r.rc, r.out), (2, ""), said)
            self.assertIn(f"--cites {gone}. Nothing was released. Try: tz find", r.err)
        self.assertEqual(self.tz(a, "renew").rc, 0)  # still held
        self.assertEqual(self.ok(a, "done", p, "why", "--cites", rev).err, "")

    def test_renew_exit_1_without_a_lease_and_0_with_one(self) -> None:
        a = self.seat()
        gone = self.tz(a, "renew")
        self.assertEqual((gone.rc, gone.out, gone.err), (1, "", f'tz renew: {a} holds no live lease. Try: tz claim <path> "what you will change"\n'))
        self.ok(a, "claim", self.path(), "x")
        self.assertEqual(self.tz(a, "renew", "--ttl", "900").rc, 0)


class Brief(Seats):
    def test_a_clear_brief_exits_1_and_says_since_which_seq(self) -> None:
        b = self.fresh()
        self.tz(b, "brief")  # the first look says where the seat is, and exits 0
        r = self.tz(b, "brief")
        self.assertEqual((r.rc, r.err), (1, ""))
        self.assertRegex(r.out, rf"^nothing new for {b} since seq \d+\. Every stored key: tz get\n$")

    def test_what_others_hold_is_set_apart_from_nothing_new(self) -> None:
        a, b = self.seat(), self.fresh()
        p = self.path()
        self.ok(a, "claim", p, "x")
        self.tz(b, "brief")
        r = self.tz(b, "brief")
        self.assertEqual((r.rc, r.err), (1, ""))
        self.assertRegex(r.out, rf"^nothing new for {b} since seq \d+\. Every stored key: tz get\. Others now:\n")
        self.assertIn(f"held {p} by {a}: x", r.out)
        self.ok(a, "leave")
        self.assertNotIn(a, self.tz(b, "world", "--json").json()["active_seats"])

    def test_news_topics_go_to_news_and_other_keys_to_facts(self) -> None:
        a, b, n = self.seat(), self.fresh(), self.seat("n")
        for key in (f"contract/{n}", f"finding/{n}", f"k/{n}", f"claim/{a}/{n}.py", f"done/{a}"):
            self.ok(a, "put", key, "v")
        self.ok(b, "put", f"contract/{n}-own", "mine")  # a seat never gets news of its own writes
        doc = self.tz(b, "brief", "--json", "--keep").json()
        self.assertEqual(sorted(r["key"] for r in doc["news"]), [f"contract/{n}", f"finding/{n}"])
        self.assertEqual([r["key"] for r in doc["facts"]], [f"k/{n}"])  # housekeeping keys (claim/, done/) are neither
        text = self.tz(b, "brief", "--keep").out
        self.assertRegex(text, rf"(?m)^news contract/{n} {a} \d+s: v$")
        self.assertRegex(text, rf"(?m)^fact k/{n} {a} \d+s: v$")

    def test_a_question_to_you_is_news(self) -> None:
        a, b = self.seat(), self.fresh()
        self.ok(a, "ask", b, "q?")
        doc = self.tz(b, "brief", "--json", "--keep").json()
        self.assertEqual([r["key"] for r in doc["news"]], [f"ask/{b}/{a}-1"])

    def test_sub_key_makes_a_prefix_news_and_turns_facts_off(self) -> None:
        a, b, n = self.seat(), self.fresh(), self.seat("n")
        self.ok(b, "sub", "--key", f"s{n}/")
        self.ok(a, "put", f"s{n}/x", "subbed")
        self.ok(a, "put", f"z{n}/x", "not subbed")
        doc = self.tz(b, "brief", "--json", "--keep").json()
        self.assertEqual(([r["key"] for r in doc["news"]], doc["facts"]), ([f"s{n}/x"], []))

    def test_exit_0_when_there_is_news(self) -> None:
        a, b = self.seat(), self.fresh()
        self.ok(a, "put", f"contract/{self.seat('n')}", "v")
        self.assertEqual(self.tz(b, "brief", "--keep").rc, 0)
        self.assertEqual(self.tz(b, "brief", "--json", "--keep").rc, 0)

    def test_text_and_json_disagree_on_the_exit_code_when_only_facts_changed(self) -> None:
        # Pinned as it is, not as it should be (finding/contract-brief-exit): text exits 0, --json exits 1.
        # Pi injects a text brief only on exit 0. harbor_prime_adapter runs `brief --json` with check=True.
        a, b = self.seat(), self.fresh()
        self.ok(a, "put", f"k/{self.seat('n')}", "a plain fact")
        self.assertEqual(self.tz(b, "brief", "--keep").rc, 0)
        self.assertEqual(self.tz(b, "brief", "--json", "--keep").rc, 1)

    def test_brief_advances_the_news_cursor_and_keep_does_not(self) -> None:
        a, b, k = self.seat(), self.fresh(), f"contract/{self.seat('n')}"
        self.ok(a, "put", k, "hello")
        for _ in range(2):
            self.assertIn(k, self.ok(b, "brief", "--keep").out)
        self.assertIn(k, self.ok(b, "brief").out)
        after = self.tz(b, "brief")
        self.assertEqual(after.rc, 1)
        self.assertNotIn(k, after.out)

    def test_json_advances_the_cursor_too_and_keep_holds_it(self) -> None:
        a, b, k = self.seat(), self.fresh(), f"contract/{self.seat('n')}"
        self.ok(a, "put", k, "v")
        kept = [self.tz(b, "brief", "--json", "--keep").json() for _ in range(2)]
        self.assertEqual(kept[0]["since"], kept[1]["since"])
        first = self.tz(b, "brief", "--json").json()
        second = self.tz(b, "brief", "--json").json()
        self.assertEqual([r["key"] for r in first["news"]], [k])
        self.assertEqual((second["news"], second["since"]), ([], first["seq"]))

    def test_brief_does_not_acknowledge_mail_and_recv_does(self) -> None:
        a, b = self.seat(), self.fresh()
        self.ok(a, "send", b, "hi there")
        for _ in range(2):
            r = self.tz(b, "brief")
            self.assertEqual(r.rc, 0)
            self.assertRegex(r.out, rf"(?m)^unread m\d+ {a}: hi there$")
            self.assertEqual(r.err, "next: tz recv\n")
        self.assertEqual(self.ok(b, "recv").json()["ok"]["body"], "hi there")
        self.assertNotIn("unread", self.tz(b, "brief").out)

    def test_json_keys_and_row_shapes(self) -> None:
        a, b, p, k = self.seat(), self.fresh(), self.path(), f"contract/{self.seat('n')}"
        self.ok(a, "claim", "--mode", "exclusive", p, "ex")
        self.ok(a, "put", k, "hello", "--about", p)
        self.ok(a, "send", b, "m")
        self.ok(a, "offer", "do a thing", "--to", b)
        r = self.tz(b, "brief", "--json")
        self.assertEqual(r.rc, 0)
        self.assertEqual(r.err, "next: tz recv\n")
        doc = r.json()
        self.assertEqual(sorted(doc), BRIEF_KEYS)  # plus "steer_proposals" and "plans", each present only while there is one
        self.assertEqual((doc["fleet"], doc["seat"], doc["leases_status"]), ("fx", b, "ok"))
        self.assertTrue(all(isinstance(doc[f], int) for f in ("since", "seq")))
        self.assertEqual(sorted(doc["news"][0]), ["agent", "head", "key", "seq", "t"])  # harbor_prime_adapter reads news[].key
        self.assertEqual(sorted(doc["unread"][0]), ["ask", "from", "head", "id", "seq"])
        self.assertEqual(sorted(doc["offers"][0]), ["address", "goal", "id"])
        self.assertEqual(doc["held"], [{"seat": a, "path": p, "intent": "ex"}])
        self.assertEqual((doc["overlaps"], doc["lapsed"]), ([], []))
        self.assertTrue(r.out.endswith("}\n") and "\n" not in r.out[:-1])  # one compact line

    def test_overlaps_are_lines_and_count_as_something_to_say(self) -> None:
        a, b, p = self.seat(), self.fresh(), self.path()
        self.ok(a, "claim", p, "one")
        self.tz(b, "claim", p, "two")
        self.tz(b, "brief")
        r = self.tz(b, "brief", "--json")
        self.assertEqual((r.rc, r.json()["overlaps"]), (0, [f"{a} also holds {p}"]))
        self.assertIn(f"overlap {a} also holds {p}\n", self.tz(b, "brief").out)


class BriefDirection(Seats):
    """Handoff and steer lead the text brief. Its own fleet, since a steer or handoff shows to every seat after it."""

    def test_handoff_then_steer_in_the_text_brief_and_json_calls_them_facts(self) -> None:
        a, b, c = self.seat(), self.seat(), self.seat()
        for _ in range(2):
            self.tz(b, "brief")
        self.ok(c, "handoff", "do the next thing", "--left", "one more")
        r = self.tz(b, "brief", "--keep")
        self.assertEqual(r.rc, 0)
        self.assertRegex(r.out, rf"^# Brief: fx at seq \d+\n\nNow: Continue the handoff from {c}: do the next thing\n\n## Handoff\nFrom {c}, just now \(seq \d+\)\.\nNext: do the next thing\nLeft: one more\n\nNothing else is new for {b} since seq \d+\.\n$")
        as_json = self.tz(b, "brief", "--json", "--keep")
        self.assertEqual((as_json.rc, [f["key"] for f in as_json.json()["facts"]]), (1, [f"handoff/{c}"]))  # same disagreement as plain facts
        self.tz(b, "brief")
        self.ok(a, "steer", "go north")
        r = self.tz(b, "brief", "--keep")
        self.assertEqual(r.rc, 0)
        self.assertRegex(r.out, rf"^# Brief: fx at seq \d+\n\nNow: Follow the direction from {a}: go north It is newer than the handoff\. \(Set just now\. What your user asked you after that comes first where the two differ\.\)\n\n## Direction\n{a}, just now \(seq \d+\): go north\n"
                                rf"If you act on it, cite it: tz done --cites tz://fx/claim/[0-9a-f]{{16}}\nSay what your work used of it, so that a change finds only that work: tz done --used \"<its words>\", or --used none\n\n"
                                rf"## Handoff\nFrom {c}, just now \(seq \d+\)\.\nWritten before the direction above\. Where they differ, the direction wins\.\nNext: do the next thing\nLeft: one more\n\nNothing else is new for {b} since seq \d+\.\n$")
        as_json = self.tz(b, "brief", "--json", "--keep")
        self.assertEqual((as_json.rc, [f["key"] for f in as_json.json()["facts"]]), (1, ["steer/now"]))


class Cursors(Seats):
    """What moves the news cursor and what acknowledges mail, besides brief and recv."""

    def test_bare_tz_and_world_agent_advance_the_news_cursor_but_leave_mail(self) -> None:
        # verbs v3 calls bare tz a passive snapshot. Today it moves the brief cursor (finding/contract-bare-tz-cursor).
        a, b = self.seat(), self.fresh()
        for args in ((), ("world", "--agent")):
            k = f"contract/{self.seat('n')}"
            self.ok(a, "put", k, "v")
            self.ok(a, "send", b, "still unread")
            snap = self.tz(b, *args).json()
            self.assertIn(f"{k} {a} ", " ".join(snap["news"]))
            doc = self.tz(b, "brief", "--json", "--keep").json()
            self.assertEqual((doc["news"], doc["since"]), ([], snap["seq"]))
            self.assertTrue(doc["unread"])
            self.ok(b, "recv", "--all")

    def test_get_find_peek_and_views_move_nothing(self) -> None:
        a, b = self.seat(), self.fresh()
        self.tz(b, "me")
        k = f"contract/{self.seat('n')}"
        self.ok(a, "put", k, "v")
        self.ok(a, "send", b, "m")
        for args in (("get", k), ("find", k, "--jsonl"), ("peek",), ("agents",), ("agents", "--json"), ("board", "--json"),
                     ("tasks",), ("history",), ("launch",), ("status",), ("head",), ("me",), ("doctor",)):
            self.tz(b, *args)
        doc = self.tz(b, "brief", "--json", "--keep").json()
        self.assertEqual(([r["key"] for r in doc["news"]], len(doc["unread"])), ([k], 1))

    def test_reading_a_message_by_its_address_acknowledges_it(self) -> None:
        a, b = self.seat(), self.fresh()
        address = addr(self.ok(a, "send", b, "m").out)
        self.ok(a, "read", address)  # the sender reading it does not
        self.assertEqual(len(self.tz(b, "brief", "--json", "--keep").json()["unread"]), 1)
        self.ok(b, "read", address)
        self.assertEqual(self.tz(b, "brief", "--json", "--keep").json()["unread"], [])
        self.assertEqual(self.ok(b, "recv").json(), {"ok": None})


class Recv(Seats):
    def test_recv_prints_one_message_with_a_preview_of_the_rest_then_null(self) -> None:
        a, b = self.seat(), self.seat()
        self.tz(b, "me")
        self.ok(a, "send", b, "one")
        self.ok(a, "send", b, "two")
        first = self.ok(b, "recv")
        doc = first.json()
        self.assertEqual(sorted(doc), ["inbox_preview", "inbox_unread", "ok"])
        self.assertEqual(sorted(doc["ok"]), MSG_KEYS)
        self.assertEqual((doc["ok"]["from"], doc["ok"]["to"], doc["ok"]["body"]), (a, b, "one"))
        self.assertRegex(doc["ok"]["address"], r"^tz://fx/msg/m\d+$")
        self.assertEqual(doc["inbox_unread"], 1)
        self.assertEqual(doc["inbox_preview"], [{"address": doc["inbox_preview"][0]["address"], "from": a, "ask": False, "head": "two"}])
        self.assertTrue(first.out.startswith('{\n  "ok": {\n'))  # pretty JSON, two-space indent
        last = self.ok(b, "recv").json()
        self.assertEqual(sorted(last), ["ok"])
        self.assertEqual(last["ok"]["body"], "two")
        end = self.ok(b, "recv")  # empty is exit 0, not 1
        self.assertEqual((end.out, end.err), ('{\n  "ok": null\n}\n', "no unread mail\n"))

    def test_recv_jsonl_is_one_compact_line(self) -> None:
        a, b = self.seat(), self.seat()
        self.tz(b, "me")
        self.ok(a, "send", b, "x")
        r = self.ok(b, "recv", "--jsonl")
        self.assertEqual(r.out.count("\n"), 1)
        self.assertEqual(sorted(json.loads(r.out)["ok"]), MSG_KEYS)
        self.assertEqual(self.ok(b, "recv", "--jsonl").out, '{"ok": null}\n')

    def test_recv_all_drains_into_a_list_and_a_reply_closes_what_it_answers(self) -> None:
        a, b = self.seat(), self.seat()
        self.tz(b, "me")
        first = addr(self.ok(a, "send", b, "x").out)
        self.ok(a, "send", b, "y", "--re", first)  # replying to x marks x answered, so it is no longer unread
        got = self.ok(b, "recv", "--all").json()["ok"]
        self.assertEqual([m["body"] for m in got], ["y"])
        self.assertEqual(got[0]["re"], first)
        self.assertEqual(self.ok(b, "recv", "--all").json(), {"ok": []})

    def test_an_ask_arrives_flagged_with_a_reply_hint(self) -> None:
        a, b = self.seat(), self.seat()
        self.tz(b, "me")
        self.ok(a, "ask", b, "q?")
        r = self.ok(b, "recv")
        self.assertIs(r.json()["ok"]["ask"], True)
        self.assertEqual(r.err, f'next: tz send {a} "<your answer>" --re {r.json()["ok"]["id"]} (the reply closes the ask)\n')

    def test_send_prints_the_address_and_wake_adds_a_stderr_note(self) -> None:
        a, b = self.seat(), self.seat()
        self.tz(b, "me")
        plain = self.tz(a, "send", b, "m")
        self.assertEqual(plain.rc, 0)
        self.assertRegex(plain.out, r"^ok send tz://fx/msg/m\d+\n$")
        self.assertEqual(plain.err, "")
        woke = self.tz(a, "send", b, "m", "--wake")
        self.assertEqual(woke.err, f"wake {b}: queued_no_driver\n")

    def test_sending_to_a_seat_nobody_has_seen_warns_on_stderr(self) -> None:
        a, ghost = self.seat(), self.seat("ghost")
        r = self.tz(a, "send", ghost, "m")
        self.assertEqual(r.rc, 0)
        self.assertRegex(r.err, rf"^warn send: no agent is named {ghost}\. It is stored, nobody is told\. ")

    def test_send_to_a_missing_reply_target_exits_2(self) -> None:
        a, b = self.seat(), self.seat()
        r = self.tz(a, "send", b, "m", "--re", "m99999")
        self.assertEqual((r.rc, r.out, r.err), (2, "", "tz send: no such item, or not yours to read. Try: tz send -h\n"))

    def test_a_message_goes_by_its_short_id(self) -> None:
        a, b = self.seat(), self.seat()
        self.tz(b, "me")
        ref = addr(self.ok(a, "send", b, "one short text").out)
        short = ref.rpartition("/")[2]
        self.assertEqual(self.ok(b, "read", short).out, self.ok(b, "read", ref).out)
        self.assertIn("one short text", self.ok(b, "get", short).out)
        gone = self.tz(a, "get", "m99999")
        self.assertEqual((gone.rc, gone.out), (1, ""))
        self.assertIn("nothing matches m99999", gone.err)
        self.assertEqual(self.ok(a, "cancel", short).out, f"ok cancel {ref} cancelled\n")
        self.ok(a, "put", short, "a record with this very name")
        self.assertIn("a record with this very name", self.ok(a, "get", short).out)

    def test_broadcast_reaches_active_seats(self) -> None:
        a, b = self.seat(), self.seat()
        self.tz(b, "me")
        r = self.tz(a, "broadcast", "all hands")
        self.assertEqual(r.rc, 0)
        self.assertRegex(r.out, rf"^ok sent to \d+ seats? as {a}: .*\b{b}\b.*\. Replies come to you: tz recv\n$")
        self.assertIn("(to every seat) all hands", self.ok(b, "recv", "--all").out)


class Wait(Seats):
    def test_a_key_timeout_exits_1_with_a_try_hint(self) -> None:
        r = self.tz(self.seat(), "wait", "nothing/here", "--timeout", "1")
        self.assertEqual((r.rc, r.out, r.err), (1, "", "tz wait: no change on nothing/here in 1s. Try: tz wait nothing/here --timeout 60\n"))

    def test_scope_on_a_free_path_returns_at_once_and_a_held_one_times_out(self) -> None:
        a, b, p = self.seat(), self.seat(), self.path()
        free = self.tz(b, "wait", "--scope", p, "--timeout", "1")
        self.assertEqual((free.rc, free.out, free.err), (0, f"ok wait {p} is free\n", f"next: tz claim {p}\n"))
        self.ok(a, "claim", p, "x")
        held = self.tz(b, "wait", "--scope", p, "--timeout", "1")
        self.assertEqual((held.rc, held.out, held.err), (1, "", f"tz wait: no change on {p} in 1s. Try: tz wait --scope {p} --timeout 60\n"))

    def test_a_prefix_wakes_on_a_key_under_it_and_since_picks_the_start(self) -> None:
        a, b, pre = self.seat(), self.seat(), f"w{self.seat('p')}/"
        self.ok(a, "put", pre + "one", "v")
        r = self.tz(b, "wait", pre, "--since", "0", "--timeout", "5")
        self.assertEqual(r.rc, 0)
        self.assertRegex(r.out, rf"^ok wait {pre}one \d+\n$")
        self.assertEqual(r.err, f"next: tz get {pre}one\n")

    def test_since_beyond_the_log_exits_2(self) -> None:
        r = self.tz(self.seat(), "wait", "k/", "--since", "99999999", "--timeout", "1")
        self.assertEqual((r.rc, r.out, r.err), (2, "", "tz wait: invalid since. Try: tz doctor\n"))

    def test_mail_times_out_with_exit_1(self) -> None:
        a = self.seat()
        r = self.tz(a, "wait", "--mail", "--timeout", "1")
        self.assertEqual((r.rc, r.out, r.err), (1, "", f"tz wait: no mail for {a} in 1s. Try: tz wait --mail\n"))

    def test_mail_wakes_exit_0_lists_senders_and_acknowledges_it(self) -> None:
        a, b = self.seat(), self.seat()
        self.tz(b, "me")
        self.ok(a, "send", b, "ping")
        self.ok(a, "send", b, "pong")
        r = self.tz(b, "wait", "--mail", "--timeout", "5")
        self.assertEqual(r.rc, 0)
        self.assertEqual(r.out, f"ok wait mail: 2 for {b}\nfrom {a}: ping\nfrom {a}: pong\n")
        self.assertEqual(r.err, "next: act on it, then run tz wait --mail in the background again before you end your turn\n")
        # The wake is the read: recv then has nothing. Seats relying on recv after a wake see the text only here.
        self.assertEqual(self.ok(b, "recv").json(), {"ok": None})

    def test_a_record_notice_waits_and_a_handback_or_a_message_wakes(self) -> None:
        a, b = self.seat(), self.seat()
        self.tz(b, "me")
        self.ok(a, "put", "finding/parser", "seen", "--notify", b)
        self.ok(a, "put", "change/parser", "new flag", "--notify", b)
        r = self.tz(b, "wait", "--mail", "--timeout", "2")
        self.assertEqual((r.rc, r.out), (1, ""), r.err)  # two notices about records: b sleeps on
        self.assertRegex(self.ok(b, "send", a, "still here").out, r"\. 2 unread: tz recv\n$")  # and they wait in its mail
        self.ok(a, "send", b, "ping")
        r = self.tz(b, "wait", "--mail", "--timeout", "5")
        self.assertEqual(r.rc, 0)
        self.assertEqual(r.out.splitlines()[0], f"ok wait mail: 3 for {b}")  # his words wake b, and the notices come along
        self.ok(a, "put", "handback/parser", f"parser done, {b} reviews", "--notify", b)
        r = self.tz(b, "wait", "--mail", "--timeout", "5")
        self.assertEqual(r.rc, 0)
        self.assertRegex(r.out, rf"^ok wait mail: 1 for {b}\nfrom {a}: handback/parser from {a}: parser done")  # a handback names who acts next

    def test_your_own_mail_does_not_wake_you(self) -> None:
        a = self.seat()
        self.assertRegex(self.ok(a, "send", a, "self").out, r"^ok send tz://fx/msg/m\d+\. 1 unread: tz recv\n$")
        self.assertEqual(self.tz(a, "wait", "--mail", "--timeout", "1").rc, 1)


class WaitAlone(Seats):
    """A wait ends early once every other seat has left: no one is left to send, write or free anything."""

    def test_a_wait_ends_once_every_other_seat_has_left_and_runs_again_when_one_is_back(self) -> None:
        a, b, p = self.seat(), self.seat(), self.path()
        self.tz(a, "me")
        self.ok(b, "claim", p, "x")
        self.assertEqual(self.tz(a, "wait", "--mail", "--timeout", "1").err, f"tz wait: no mail for {a} in 1s. Try: tz wait --mail\n")  # b is here
        cmd = [BIN] if BIN else [sys.executable, "-m", "tz"]
        waiting = subprocess.Popen([*cmd, "wait", "k/never", "--timeout", "60"], cwd=self.repo, env=env_for(self.home, a), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
        time.sleep(1)
        t0 = time.monotonic()
        self.ok(b, "leave", "done")
        out, err = waiting.communicate(timeout=30)
        self.assertLess(time.monotonic() - t0, 15)  # one slice, not the whole minute
        self.assertEqual((waiting.returncode, out, err), (1, "", f"tz wait: no change on k/never: every other seat left ({b}), so nothing more will come. Try: tz get k/never\n"))
        r = self.tz(a, "wait", "--mail", "--timeout", "30")
        self.assertEqual((r.rc, r.out, r.err), (1, "", f"tz wait: no mail for {a}: every other seat left ({b}), so nothing more will come. Try: tz brief\n"))
        r = self.tz(a, "wait", "rep/1/", "--for", "x,y", "--timeout", "30")
        self.assertEqual((r.rc, r.out, r.err), (1, "", f"tz wait: rep/1/ still waiting on x, y: every other seat left ({b}), so nothing more will come. Try: tz get rep/1/\n"))
        free = self.tz(a, "wait", "--scope", p, "--timeout", "30")  # leaving released b's file: free beats alone
        self.assertEqual((free.rc, free.out), (0, f"ok wait {p} is free\n"))
        self.ok(b, "put", f"k/{b}", "back")  # b is back, so a waits the whole time again
        self.assertEqual(self.tz(a, "wait", "--mail", "--timeout", "1").err, f"tz wait: no mail for {a} in 1s. Try: tz wait --mail\n")


class PutGet(Seats):
    def test_put_prints_ok_and_a_get_hint(self) -> None:
        a, k = self.seat(), f"k/{self.seat('n')}"
        r = self.tz(a, "put", k, "hello")
        self.assertEqual(r.rc, 0)
        self.assertRegex(r.out, rf"^ok put {k} tz://fx/claim/[0-9a-f]{{16}}\n$")
        self.assertEqual(r.err, f"next: tz get {k}\n")

    def test_put_reads_stdin_and_file(self) -> None:
        a, k1, k2 = self.seat(), f"k/{self.seat('n')}", f"k/{self.seat('n')}"
        self.ok(a, "put", k1, "-", stdin="from stdin\n")
        self.assertEqual(self.ok(a, "get", k1, "--raw").out.strip(), "from stdin")
        self.ok(a, "put", k2, "--file", "/dev/stdin", stdin="from file\n")
        self.assertEqual(self.ok(a, "get", k2, "--raw").out.strip(), "from file")

    def test_put_without_text_exits_2(self) -> None:
        a, k = self.seat(), f"k/{self.seat('n')}"
        r = self.tz(a, "put", k)
        self.assertEqual((r.rc, r.out, r.err), (2, "", f"tz put: nothing to put: give the text, --file PATH, or - for stdin. To close {k} instead. Try: tz done {k}\n"))

    def test_put_if_seq_refuses_a_stale_write_with_exit_2(self) -> None:
        a, k = self.seat(), f"k/{self.seat('n')}"
        self.ok(a, "put", k, "one")
        r = self.tz(a, "put", k, "two", "--if-seq", "1")
        self.assertEqual((r.rc, r.out), (2, ""))
        self.assertRegex(r.err, rf"^tz put: tz://fx/claim/\S+ was written at seq (\d+), after your --if-seq 1\. Try: tz read tz://fx/claim/\S+, then tz put {k} \.\.\. --if-seq \1\n$")
        self.assertEqual(self.ok(a, "get", k, "--raw").out, "one")
        seq = re.search(r"--if-seq (\d+)\n", r.err).group(1)
        self.assertEqual(self.tz(a, "put", k, "two", "--if-seq", seq).rc, 0)

    def test_put_notify_prints_told_and_the_seat_gets_mail(self) -> None:
        a, b, k = self.seat(), self.seat(), f"k/{self.seat('n')}"
        early = self.tz(a, "put", f"{k}-early", "x", "--notify", b)  # a name no agent has: the mail is kept for it, and nobody is told
        self.assertEqual((early.rc, "told" in early.out), (0, False))
        self.assertIn(f"no agent is named {b}", early.err)
        self.assertIn(f"{k}-early from {a}", self.ok(b, "recv").json()["ok"]["body"])
        r = self.tz(a, "put", k, "x", "--notify", b)
        self.assertEqual(r.rc, 0)
        self.assertRegex(r.out, rf"^ok put {k} tz://\S+\ntold {b}\n$")
        self.assertEqual(self.ok(b, "recv").json()["ok"]["body"], f"{k} from {a}: x Read it: tz get {k} --full. If you act on it, cite it: tz done --cites {addr(r.out)}")

    def test_publish_prints_json_ok_with_a_brief_on_the_seats_first_call(self) -> None:
        a, k = self.seat(), f"pk/{self.seat('n')}"
        first = self.tz(a, "publish", "--key", k, "body")
        self.assertEqual((first.rc, sorted(first.json())), (0, ["brief", "ok"]))  # the daemon adds a brief to any seat's first call
        self.assertRegex(first.json()["ok"], r"^tz://fx/claim/[0-9a-f]{16}$")
        again = self.tz(a, "publish", "--key", k, "body two")
        self.assertEqual((again.rc, sorted(again.json())), (0, ["ok"]))

    def test_publish_refusal_is_json_on_stdout_and_exit_1(self) -> None:
        # Every other refusal is exit 2. publish says 1 (finding/contract-exit-codes).
        a, k = self.seat(), f"pk/{self.seat('n')}"
        self.ok(a, "publish", "--key", k, "one")
        r = self.tz(a, "publish", "--key", k, "two", "--if-seq", "1")
        self.assertEqual((r.rc, r.err), (1, ""))
        self.assertEqual(sorted(r.json()), ["refused"])

    def test_get_is_key_tab_value_with_an_at_stamp_on_stderr(self) -> None:
        a, k = self.seat(), f"g{self.seat('n')}/x"
        self.ok(a, "put", k, "hello")
        r = self.tz(a, "get", k)
        self.assertEqual((r.rc, r.out), (0, f"{k}\thello\n"))
        self.assertRegex(r.err, rf"^{AT}$")

    def test_get_prefix_lists_keys_newest_first_and_full_keeps_the_shape(self) -> None:
        a, pre = self.seat(), f"g{self.seat('n')}/"
        self.ok(a, "put", pre + "one", "1")
        self.ok(a, "put", pre + "two", "2")
        for flags in ((), ("--full",)):
            r = self.tz(a, "get", pre, *flags)
            self.assertEqual((r.rc, r.out), (0, f"{pre}two\t2\n{pre}one\t1\n"))
            self.assertRegex(r.err, rf"^{AT}$")

    def test_get_jsonl_rows(self) -> None:
        a, k = self.seat(), f"g{self.seat('n')}/x"
        self.ok(a, "put", k, "hello")
        r = self.tz(a, "get", k, "--jsonl")
        self.assertEqual(r.rc, 0, self.show(r, "get", k, "--jsonl"))
        row = json.loads(r.out.splitlines()[0])
        self.assertEqual(row["key"], k)

    def test_get_raw_is_the_bare_value_with_no_newline_and_no_at_stamp(self) -> None:
        a, k = self.seat(), f"g{self.seat('n')}/x"
        self.ok(a, "put", k, "hello")
        self.assertEqual(self.tz(a, "get", k, "--raw").__dict__, {"rc": 0, "out": "hello", "err": ""})

    def test_get_raw_refuses_to_mix_with_about_exit_2(self) -> None:
        r = self.tz(self.seat(), "get", "--about", "a.py", "--raw")
        self.assertEqual((r.rc, r.out, r.err), (2, "", "tz get: --raw reads one key alone, so it takes no --full, --jsonl or --about. Try: tz get KEY --raw\n"))

    def test_get_miss_exits_1_with_the_hint_then_the_at_stamp(self) -> None:
        r = self.tz(self.seat(), "get", "nothing/here")
        self.assertEqual((r.rc, r.out), (1, ""))
        self.assertRegex(r.err, rf"^tz get: nothing matches nothing/here\. Try: tz get\n{AT}$")
        about = self.tz(self.seat(), "get", "--about", "nothing.py")
        self.assertEqual((about.rc, about.out), (1, ""))
        self.assertRegex(about.err, rf"^tz get: nothing stored about nothing\.py\. Try: tz get\n{AT}$")

    def test_get_about_lists_keys_and_claims_on_a_file(self) -> None:
        a, p, k = self.seat(), self.path(), f"k/{self.seat('n')}"
        self.ok(a, "claim", p, "editing")
        self.ok(a, "put", k, "fact", "--about", p)
        r = self.tz(a, "get", "--about", p)
        self.assertEqual(r.rc, 0)
        self.assertEqual(sorted(r.out.splitlines()), sorted([f"{k}\tfact", f"claim/{a}/{p}\tediting"]))
        self.assertRegex(r.err, rf"^{AT}$")

    def test_bare_get_lists_every_key_including_seat_cards(self) -> None:
        a = self.seat()
        self.ok(a, "me")
        r = self.tz(a, "get")
        self.assertEqual(r.rc, 0)
        self.assertRegex(r.out, rf"(?m)^seat/{a}\tworktree: repo branch: main$")  # with no harness markers in the env, the card leads with the worktree

    def test_find_text_is_a_json_array_and_jsonl_pipes_into_read(self) -> None:
        a, pre = self.seat(), f"f{self.seat('n')}/"
        self.ok(a, "put", pre + "x", "found me")
        text = self.tz(a, "find", pre + "*")
        self.assertEqual(text.rc, 0)
        self.assertEqual(sorted(text.json()[0]), ["about", "address", "agent", "head", "key", "kind", "priority", "score", "seq", "status"])
        self.assertRegex(text.err, rf"^{AT}$")
        r = self.tz(a, "find", pre + "*", "--jsonl")
        self.assertEqual(r.rc, 0)
        self.assertEqual(sorted(json.loads(r.out.splitlines()[0])), sorted(text.json()[0]))
        read = self.tz(a, "read", "--jsonl", stdin=r.out)
        self.assertEqual(read.rc, 0, self.show(read, "read", "--jsonl"))
        self.assertEqual(json.loads(read.out.splitlines()[0])["key"], pre + "x")

    def test_find_with_no_hit_exits_1(self) -> None:
        r = self.tz(self.seat(), "find", "zzzz-no-such-thing", "--jsonl")
        self.assertEqual((r.rc, r.out), (1, ""))
        self.assertRegex(r.err, rf"^{AT}$")

    def test_read_one_address_prints_the_item_and_a_miss_is_exit_2_json(self) -> None:
        a, b = self.seat(), self.seat()
        address = addr(self.ok(a, "send", b, "q").out)
        got = self.tz(a, "read", address)
        self.assertEqual(got.rc, 0)
        self.assertEqual(sorted(got.json()), sorted(["id", "address", "seq", "t", "from", "to", "target_kind", "target", "board", "task", "body", "re",
                                                     "ask", "wake", "key", "expires_at", "answered_by", "cancelled", "thread"]))
        self.assertRegex(got.err, rf"^{AT}$")
        miss = self.tz(a, "read", "tz://fx/claim/zzzz")
        self.assertEqual(miss.rc, 2)
        self.assertEqual(miss.json(), {"at": miss.json()["at"], "refused": "no such item, or not yours to read"})
        self.assertRegex(miss.err, rf"^{AT}$")


class Tasks(Seats):
    def test_offer_take_note_tasks_finish(self) -> None:
        a, b = self.seat(), self.seat()
        offer = self.tz(a, "offer", "do a thing")
        tid = re.search(r"tz://fx/task/(t\d+)", offer.out).group(1)
        self.assertEqual((offer.rc, offer.out, offer.err), (0, f"ok offer tz://fx/task/{tid}. Every seat sees it in tz brief. The first tz take gets it\n", ""))
        take = self.tz(b, "take")
        self.assertRegex(take.out, rf"^ok take tz://fx/task/{tid} attempt \d+\ndo a thing\n$")
        self.assertEqual(self.tz(b, "note", "doing it").out, f"ok note tz://fx/task/{tid}\n")
        listed = self.tz(a, "tasks")
        row = next(t for t in listed.json() if t["address"].endswith("/" + tid))
        self.assertEqual(sorted(row), ["address", "agent", "head", "holder", "key", "status", "writes"])
        self.assertEqual((row["status"], row["holder"], row["head"]), ("running", b, "doing it"))
        self.assertRegex(listed.err, rf"^{AT}$")
        self.assertEqual(self.tz(b, "finish", "ok").out, f"ok finish tz://fx/task/{tid} completed\n")

    def test_note_takes_one_quoted_text(self) -> None:
        a = self.seat()
        self.ok(a, "offer", "n")
        self.ok(a, "take")
        r = self.tz(a, "note", "two", "words")
        self.assertEqual((r.rc, r.out, r.err), (2, "", "tz note: tz note takes one quoted text, not 2 words. Try: tz note 'two words'\n"))

    def test_take_with_nothing_open_is_exit_0(self) -> None:
        r = self.tz(self.seat(), "take")
        self.assertEqual((r.rc, r.out, r.err), (0, "ok take: nothing to take. Open tasks: tz tasks\n", ""))

    def test_offer_to_a_seat_and_cancel(self) -> None:
        a, b = self.seat(), self.seat()
        offer = self.tz(a, "offer", "t", "--to", b)
        self.assertRegex(offer.out, rf"^ok offer tz://fx/task/t\d+\. {b} sees it in tz brief and takes it with tz take\n$")
        tid = re.search(r"task/(t\d+)", offer.out).group(1)
        c = self.tz(b, "cancel", tid)
        self.assertEqual((c.rc, c.out), (0, f"ok cancel tz://fx/task/{tid} cancelled\n"))

    def test_cancel_of_nothing_exits_1(self) -> None:
        r = self.tz(self.seat(), "cancel", "m99999")
        self.assertEqual((r.rc, r.out, r.err), (1, "", "tz cancel: no such item, or not yours to read. Try: tz tasks\n"))


class Seat(Seats):
    def test_me_prints_the_card_and_sets_pairs(self) -> None:
        a = self.seat()
        r = self.tz(a, "me")
        self.assertEqual(r.rc, 0)
        self.assertTrue(r.out.startswith(f"seat/{a}\n"), r.out)
        self.assertEqual(r.err, 'next: tz me model=<your model id> plan="what you are doing"\n')
        r = self.tz(a, "me", "model=opus", "plan=p")
        self.assertIn("\nmodel: opus\n", r.out)
        self.assertIn("\nplan: p\n", r.out)
        self.assertEqual(r.err, f"next: tz agents --tree. A subagent you start takes the name <label>.{a}\n")

    def test_close_and_leave(self) -> None:
        a, b, c = self.seat(), self.seat(), self.seat()
        self.tz(b, "me")
        closed = self.tz(a, "close", b)
        self.assertEqual((closed.rc, closed.out, closed.err), (0, f"ok close {b}: closed by {a}\n", "next: tz agents\n"))
        self.tz(c, "me")
        self.assertEqual(self.tz(c, "leave").__dict__, {"rc": 0, "out": f"ok leave {c}: left\n", "err": "next: nothing. Your next tz call brings this seat back\n"})

    def test_closing_a_seat_returns_its_open_asks(self) -> None:
        a, b = self.seat(), self.seat()
        self.tz(b, "me")
        self.ok(a, "ask", b, "q?")
        self.assertEqual(self.tz(a, "close", b).out, f"ok close {b}: closed by {a}. 1 open ask sent back to the asker\n")

    def test_sub_prints_the_filter(self) -> None:
        a = self.seat()
        self.assertEqual(self.tz(a, "sub").out, f"ok sub agent={a} all news (no filter)\n")
        self.assertEqual(self.tz(a, "sub", "--key", "contract/").rc, 0)
        self.assertEqual(self.tz(a, "sub", "--clear").rc, 0)
        self.assertEqual(self.tz(a, "sub").out, f"ok sub agent={a} all news (no filter)\n")

    def test_invite_and_join(self) -> None:
        a, c = self.seat(), self.seat()
        inv = self.tz(a, "invite", c)
        self.assertEqual(inv.rc, 0)
        self.assertRegex(inv.out, r"^[a-z0-9]{4}-[a-z0-9]{4}-[a-z0-9]{4}\n$")  # the code alone on stdout, for scripts
        self.assertRegex(inv.err, rf"^tz invite: code for {c} of fleet fx, until \d{{4}}-\d\d-\d\dT[\d:]+Z\n$")
        joined = self.tz(c, "join", inv.out.strip())
        self.assertEqual((joined.rc, joined.out), (0, f"Joined fleet fx as {c} — 0 open tasks, 0 standing claims\n"))
        bad = self.tz(c, "join", "aaaa-bbbb-cccc")
        self.assertEqual((bad.rc, bad.out, bad.err), (2, "", "tz join: join code not found or already used: aaaa-bbbb-cccc. A code works on the machine that made it. From another machine: tz join you@that-machine:path/to/repo\n"))


class Views(Seats):
    WORLD_KEYS = ["active_seats", "contracts", "dead_ends", "fleet", "frontiers", "hot_files", "news", "rules", "seq", "stale_handovers", "unread"]

    def test_world_and_bare_tz_are_one_compact_json_line_when_piped(self) -> None:
        for args in (("world",), ("world", "--agent"), ()):
            with self.subTest(args=args):
                r = self.tz(self.seat(), *args)
                self.assertEqual((r.rc, r.err), (0, ""))
                self.assertEqual(sorted(r.json()), self.WORLD_KEYS)
                self.assertEqual(r.out.count("\n"), 1)

    def test_agents_json_and_text(self) -> None:
        a = self.seat()
        self.tz(a, "me")
        doc = self.tz(a, "agents", "--json").json()
        self.assertEqual(sorted(doc), ["agents", "fleet", "seq"])
        row = next(r for r in doc["agents"] if r["seat"] == a)
        self.assertEqual(sorted(row), sorted(["seat", "acted_s", "behind", "unread", "owes", "holds", "card", "parent", "harness", "joined", "closed", "stale", "state", "state_reason", "label", "topic"]))
        self.assertRegex(self.tz(a, "agents").out, r"^tz agents  fx  seq \d+\nSEAT +ACTED +BEHIND +UNREAD +OWES +HOLDS +STATE +WHY\n")

    def test_board_json_and_markdown(self) -> None:
        a = self.seat()
        self.assertEqual(sorted(self.tz(a, "board", "--json").json()), ["agents", "collisions", "fleet", "seq", "standing_claims", "tasks"])
        self.assertRegex(self.tz(a, "board").out, r"^### Tasks\n.*\n\n### Agents\n\| name \| phase \| idle \| holds \| inbox_unread \| behind \| tokens \| ctx_window \|\n")

    def test_head_is_seq_colon_sha256_and_at_checks_exit_0_1_2(self) -> None:
        a = self.seat()
        r = self.tz(a, "head")
        self.assertRegex(r.out, r"^\d+:[0-9a-f]{64}\n$")
        seq, sha = r.out.strip().split(":")
        self.assertEqual(self.tz(a, "head", "--at", f"{seq}:{sha[:16]}").rc, 0)
        self.assertEqual(self.tz(a, "head", "--at", f"{int(seq) + 1000}:{sha[:16]}").rc, 1)
        self.assertEqual(self.tz(a, "head", "--at", f"{seq}:{'0' * 16}").rc, 2)

    def test_status_prints_the_pid_and_a_line_on_stderr(self) -> None:
        r = self.tz(self.seat(), "status")
        self.assertEqual(r.rc, 0)
        self.assertRegex(r.out, r"^\d+\n$")
        self.assertRegex(r.err, r"^tz status: the daemon of fleet fx is up, pid \d+\. More: tz doctor\n$")
        self.assertEqual(sorted(self.tz(self.seat(), "status", "--json").json()), ["dir", "fleet", "log", "log_exists", "pid", "running", "seq", "socket", "socket_exists"])

    def test_history_lines_and_json(self) -> None:
        a = self.seat()
        self.ok(a, "offer", "h")
        self.ok(a, "take")
        self.ok(a, "finish", "history result")
        self.assertRegex(self.tz(a, "history").out, rf"(?m)^\d{{4}}-\d\d-\d\d \d\d:\d\d  {a}  task  history result$")
        row = json.loads(next(ln for ln in self.tz(a, "history", "--json").out.splitlines() if "history result" in ln))
        self.assertEqual(sorted(row), ["kind", "paths", "seat", "seq", "t", "text"])

    def test_launch_stats_doctor_optimize_and_dogfood_open_with_their_headers(self) -> None:
        a = self.seat()
        self.assertRegex(self.tz(a, "launch").out, r"^tz launch  fx  seq \d+  PID hints cannot confirm worker identity\nSEAT +PID HINT +PATHS +OWES +ACTED +NEXT +PURPOSE\n")
        self.assertRegex(self.tz(a, "stats").out, r"^Fleet: fx  events=\d+  last_seq=\d+  torn=0\n")
        d = self.tz(a, "doctor")
        self.assertEqual(d.rc, 0)
        self.assertRegex(d.out, r"^cli +fx +\$TZ_FLEET\nhook +- +not wired\nmcp +- +not wired\n(?:(?:codex|pi) .*\n)*daemon +up, pid \d+\nagent +" + a + "\n")
        self.assertEqual(sorted(self.tz(a, "optimize", "--json").json()), sorted(["fleet", "seq", "done_runs", "lapsed_runs", "lapse_rate", "current_file_ttl_s", "recommend_ttl_s",
                                                                              "hotspots", "dead_shell_seats", "orphan_asks", "superseded_keys", "stale_pinned_keys"]))
        self.assertIn("utc_day", self.tz(a, "dogfood").json())

    def test_telemetry_status_reports_off_in_these_fixtures(self) -> None:
        r = self.tz(self.seat(), "telemetry", "status")
        self.assertEqual(r.rc, 0)
        self.assertTrue(r.out.startswith("telemetry: off (TZ_TELEMETRY=0 is set)\n"), r.out)

    def test_watch_with_none_says_so(self) -> None:
        r = self.tz(self.seat(), "watch")
        self.assertEqual((r.rc, r.out), (0, "ok watch: none of yours. Add one: tz watch pr70 --pr o/r#70 --is merged\n"))

class Watch(Seats):
    """Its own fleet: the handbacks and statuses these write would grow the shared world snapshot in Views."""

    def test_a_pr_in_your_own_output_offers_the_exact_watch(self) -> None:
        a, b = self.seat(), self.seat()
        self.tz(b, "me")
        r = self.ok(a, "put", f"handback/{a}", "PR open: https://github.com/o/r/pull/103")
        self.assertEqual(r.err, "next: tz watch pr103-merged --pr o/r#103 --is merged (one tz mail when it merges)\n")
        r = self.ok(a, "put", f"status/{a}", "blocked on o/r#102")
        self.assertEqual(r.err, "next: tz watch pr102-merged --pr o/r#102 --is merged (one tz mail when it merges)\n")
        r = self.ok(a, "put", f"status/{a}", "reviewing o/r#102")  # a status that waits on nothing offers no watch
        self.assertEqual(r.err, f"next: tz get status/{a}\n")
        r = self.ok(a, "send", b, "I will tell you when o/r#103 merges")
        self.assertTrue(r.err.endswith(f"next: tz watch pr103-{b} --pr o/r#103 --is merged --for {b} (mails {b} when it merges, so nobody keeps a promise)\n"), r.err)
        r = self.ok(b, "recv")
        self.assertTrue(r.err.endswith("next: tz watch pr103-merged --pr o/r#103 --is merged (one tz mail when it merges)\n"), r.err)

    def test_watch_for_another_seat_tells_it_now_and_mails_it_when_it_fires(self) -> None:
        import os
        import stat
        import sys

        a, b = self.seat(), self.seat()
        self.tz(b, "me")
        r = self.ok(a, "watch", "pr7-x", "--pr", "o/r#7", "--is", "merged", "--for", b)
        self.assertRegex(r.out, rf"^ok watch pr7-x: pr o/r#7 is merged, until \S+\. One tz mail to {b} when it happens\ntold {b}\n$")
        self.assertTrue(r.err.endswith(f"next: nothing to keep: the relay mails {b}. Cancel it: tz watch --cancel pr7-x\n"), r.err)
        told = self.ok(b, "recv").json()["ok"]
        self.assertEqual(told["from"], a)
        self.assertIn(f"{a} set a watch for you: one tz mail when pr o/r#7 is merged", told["body"])
        self.assertRegex(self.ok(a, "watch").out, rf"pr7-x +waiting +pr o/r#7 is merged, for {b}\n")
        gh = os.path.join(self.tmp, "fake-gh")
        with open(gh, "w", encoding="utf-8") as fh:
            fh.write(f"#!{sys.executable}\nimport json\nprint(json.dumps({{'merged_at': '2026-12-20T10:00:00Z', 'state': 'closed', 'html_url': 'https://github.com/o/r/pull/7', 'title': 'Fix'}}))\n")
        os.chmod(gh, os.stat(gh).st_mode | stat.S_IEXEC)
        self.tz("watch", "me")
        self.ok(b, "ask", "watch", "is the relay up?")
        self.ok("watch", "watch", "--run", "--once", "--gh", gh)
        fired = self.ok(b, "recv").json()["ok"]
        self.assertEqual(fired["from"], "watch")
        self.assertEqual(self.tz(b, "get", f"ask/watch/{b}-1").rc, 0)  # the relay's mail is a notice: it answers no ask sent to seat watch
        self.assertTrue(fired["body"].startswith(f"[watch pr7-x] o/r#7 is merged. https://github.com/o/r/pull/7 Set for you by {a}."), fired["body"])
        self.assertEqual(self.ok(a, "recv").json(), {"ok": None})  # the setter keeps no promise and gets no mail
        self.assertRegex(self.ok(a, "watch").out, r"pr7-x +fired ")
        bad = self.tz(a, "watch", "x", "--pr", "o/r#7", "--is", "merged", "--for", "no one")
        self.assertEqual((bad.rc, bad.out), (2, ""))
        self.assertIn("--for takes a seat name", bad.err)
        for argv in (("rep", "--every", "1h", "--for", b), ("rep", '{"when": {"every": "1h"}, "for": "%s"}' % b)):
            r = self.tz(a, "watch", *argv)
            self.assertEqual((r.rc, r.out), (2, ""), r.err)
            self.assertIn("--for takes a one-shot watch, not --every", r.err)


class Worktrees(Seats):
    def test_wt_list_json_keys_and_retire_without_a_target_is_exit_2(self) -> None:
        doc = self.tz(self.seat(), "wt", "list", "--json").json()
        self.assertEqual(sorted(doc), ["repos", "total"])
        self.assertEqual(sorted(doc["total"]), ["look", "open", "retire", "sync", "unregister"])
        self.assertEqual(sorted(doc["repos"][0]), ["ref", "repo", "worktrees"])
        r = self.tz(self.seat(), "wt", "retire")
        self.assertEqual((r.rc, r.out, r.err), (2, "", "tz wt retire: name a worktree folder, or pass --merged or --moved. List them: tz wt\n"))


class SteerAskHandoff(Seats):
    def test_steer_says_where_it_lands(self) -> None:
        r = self.tz(self.seat(), "steer", "new direction")
        self.assertEqual(r.rc, 0)
        self.assertRegex(r.out, r"^ok steer seq=\d+\. Every seat reads it in tz brief and in \.tz/brief\.md\n$")

    def test_steer_needs_text_even_with_answer(self) -> None:
        r = self.tz(self.seat(), "steer", "--answer", "h1")
        self.assertEqual((r.rc, r.out), (2, ""))
        self.assertIn("tz steer: error: the following arguments are required: text\n", r.err)

    def test_ask_prints_the_ask_key_and_says_the_answer_comes_as_mail(self) -> None:
        a, b = self.seat(), self.seat()
        self.tz(b, "me")
        r = self.tz(a, "ask", b, "q?")
        self.assertEqual(r.rc, 0)
        self.assertRegex(r.out, rf"^ok put ask/{b}/{a}-1 tz://fx/claim/[0-9a-f]{{16}}\n$")
        self.assertEqual(r.err, "next: tz recv --wait 60 (the answer comes as mail)\n")

    def test_handoff_publishes_without_releasing_claims(self) -> None:
        a, p = self.seat(), self.path()
        self.ok(a, "claim", p, "x")
        r = self.tz(a, "handoff", "next steps", "--left", "one")
        self.assertEqual(r.rc, 0, self.show(r, "handoff"))
        held = self.tz(self.seat(), "brief", "--json", "--keep").json()["held"]
        self.assertIn({"seat": a, "path": p, "intent": "x"}, held)

    def test_handoff_made_must_name_a_readable_file(self) -> None:
        r = self.tz(self.seat(), "handoff", "next", "--made", "no-such-file.txt")
        self.assertEqual((r.rc, r.out, r.err), (2, "", "tz handoff: no-such-file.txt is not a readable file in a workspace of this fleet. Try: tz handoff -h\n"))


if __name__ == "__main__":
    unittest.main()

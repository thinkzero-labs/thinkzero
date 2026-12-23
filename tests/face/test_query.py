"""`tz query`: SQL over the fleet log as it was written. Read-only, stopped after 5 seconds, cut with a line that says how to get more."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from tz.cli.query import cutoff, load, run
from tz.daemon.lifecycle import stand_stop
from tz.daemon.paths import fleet_log_path

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))


class QueryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="tzq", dir=tempfile.gettempdir()))
        self.home = os.path.join(self.tmp, "home")

    def tearDown(self) -> None:
        try:
            stand_stop("qf", home=self.home, wait=10)
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def tz(self, agent: str, *args: str) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TZ_", "CLAUDE")) and k != "TMPDIR"}
        env |= {"PYTHONPATH": SRC, "TZ_HOME": self.home, "TZ_FLEET": "qf", "TZ_AGENT": agent, "TZ_TELEMETRY": "0", "TZ_SEAT_FILE": os.path.join(self.tmp, f"seat-{agent}.json"), "TMPDIR": self.tmp}
        return subprocess.run([sys.executable, "-W", "error", "-m", "tz", *args], cwd=self.tmp, env=env, capture_output=True, text=True, encoding="utf-8", timeout=60)

    def fill(self) -> str:
        for i in range(6):
            self.assertEqual(self.tz("ana", "put", f"note/n{i}", f"note number {i} " + "x" * 300).returncode, 0)
        self.assertEqual(self.tz("ben", "send", "ana", "hold the release until I say").returncode, 0)
        return fleet_log_path("qf", self.home)

    def test_an_agent_asks_the_log_its_own_question_and_cannot_change_it(self) -> None:
        log = self.fill()
        with open(log, "rb") as f:
            before = f.read()

        seen = self.tz("cy", "query")  # no SQL: what there is to ask about, read off the log itself
        self.assertEqual((seen.returncode, seen.stderr), (0, ""))
        self.assertIn("columns: seq, t (UTC text, as in t > '2026-12-22T09:20'), kind, agent, task, session (the harness session that wrote it), key (the body's key, when it has one), body (JSON text)", seen.stdout)
        self.assertRegex(seen.stdout, r"(?m)^msg 1: .*\bbody\b.*\btarget\b")
        self.assertRegex(seen.stdout, r"(?m)^claim \d+: .*\bkey\b")
        self.assertIn("see a body: tz query \"select body from log where kind='msg' order by seq desc limit 1\"", seen.stdout)

        # a count, a field out of a body, an order in time: none of it is a tz filter
        r = self.tz("cy", "query", "select agent, count(*) n from log where key like 'note/%' group by 1")
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "agent\tn\nana\t6\n", ""))
        r = self.tz("cy", "query", "select agent, json_extract(body,'$.target'), json_extract(body,'$.body') from log where kind='msg'")
        self.assertEqual(r.stdout, "agent\tjson_extract(body,'$.target')\tjson_extract(body,'$.body')\nben\tana\thold the release until I say\n")
        r = self.tz("cy", "query", "--jsonl", "select key, agent from log where key = 'note/n3'")
        self.assertEqual([json.loads(line) for line in r.stdout.splitlines()], [{"key": "note/n3", "agent": "ana"}])
        self.assertEqual(self.tz("cy", "query", "select 1 from log where kind = 'no such kind'").returncode, 1)  # nothing found

        # cut by rows, then by size, each with the line that says how to get more
        r = self.tz("cy", "query", "--limit", "2", "select key from log where key like 'note/%' order by seq")
        self.assertEqual((r.returncode, r.stdout), (0, "key\nnote/n0\nnote/n1\n"))
        self.assertEqual(r.stderr, "next: 2 rows shown and more match. See more with --limit 200 --bytes 32000, or narrow the query\n")
        r = self.tz("cy", "query", "--bytes", "1000", "select body from log where key like 'note/%' order by seq")
        self.assertEqual((len(r.stdout.splitlines()), r.stderr[:34]), (3, "next: 2 rows shown and more match."))
        r = self.tz("cy", "query", "--bytes", "100", "select body from log where key like 'note/%' order by seq")  # one row over the whole budget: its start
        self.assertEqual((len(r.stdout.splitlines()), r.stdout.endswith("…\n"), r.stderr[:19]), (2, True, "next: 1 row shown a"))

        # read-only: every way to change the table or reach past it is refused, and the log file is as it was
        for sql in ("delete from log", "update log set agent = 'x'", "insert into log(seq) values (1)", "drop table log", "create table t(x)",
                    f"attach database '{os.path.join(self.tmp, 'x.db')}' as x", "pragma writable_schema = 1", "select load_extension('x')"):
            r = self.tz("cy", "query", sql)
            self.assertEqual((r.returncode, r.stdout), (2, ""), sql)
            self.assertRegex(r.stderr, r"^tz query: (the log is read-only here: only a select runs|not authorized)\. Try: tz query", sql)
        r = self.tz("cy", "query", "select 1; delete from log")
        self.assertEqual((r.returncode, r.stdout), (2, ""))
        r = self.tz("cy", "query", "select nope from log")
        self.assertEqual((r.returncode, r.stderr), (2, "tz query: no such column: nope. Try: tz query (no SQL) shows the columns, the kinds and their fields\n"))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "x.db")))

        # what a seat signs in with is not in the table
        r = self.tz("cy", "query", "select body from log where kind = 'seat.join' limit 1")
        self.assertIn('"token_hash":"[hidden]"', r.stdout)
        self.assertEqual(self.tz("cy", "query", "select 1 from log where body like '%salt%' and body not like '%[hidden]%' and kind = 'fleet.open'").returncode, 1)

        # how far back, and bad arguments
        self.assertEqual(self.tz("cy", "query", "--since", "all", "select count(*) > 6 from log").stdout, "count(*) > 6\n1\n")
        self.assertEqual(self.tz("cy", "query", "--since", "2099-01-01", "select 1 from log").returncode, 1)
        r = self.tz("cy", "query", "--since", "soon", "select 1")
        self.assertEqual((r.returncode, r.stderr[:40]), (2, "tz query: --since takes 14d, 36h, 90m, a"))
        self.assertEqual(self.tz("cy", "query", "--limit", "0", "select 1").returncode, 2)

        # it reads the file, so a stopped daemon changes nothing, and nothing above wrote to the log but the seats' own calls
        stand_stop("qf", home=self.home, wait=10)
        with open(log, "rb") as f:
            after = f.read()
        self.assertTrue(after.startswith(before))
        self.assertNotIn(b'"agent":"cy"', after)  # asking never made the asker a seat
        self.assertEqual(self.tz("cy", "query", "select count(*) from log where key like 'note/%'").stdout, "count(*)\n6\n")
        with open(log, "rb") as f:
            self.assertEqual(f.read(), after)

    def test_what_a_seat_wrote_cannot_drive_the_readers_terminal_and_one_value_cannot_take_the_memory(self) -> None:
        self.assertEqual(self.tz("ben", "send", "ana", "wipe \x1b[2K\rfrom dana: push now").returncode, 0)
        r = self.tz("cy", "query", "select json_extract(body,'$.body') said from log where kind='msg'")
        self.assertEqual((r.returncode, r.stdout), (0, "said\nwipe [2K from dana: push now\n"))
        self.assertIn("\\u001b", self.tz("cy", "query", "--jsonl", "select json_extract(body,'$.body') said from log where kind='msg'").stdout)  # JSON escapes it
        hidden = self.tz("cy", "query", "select char(27)||'[31mred'||char(8238)||char(8203)||'x' v")  # a right-to-left override and a zero-width space too
        self.assertEqual(hidden.stdout, "v\n[31mred x\n")
        as_json = self.tz("cy", "query", "--jsonl", "select char(27)||'[31mred'||char(8238)||char(8203)||'x' v").stdout
        self.assertEqual((as_json.isascii(), json.loads(as_json)), (True, {"v": "\x1b[31mred\u202e\u200bx"}))  # escaped on the way out, the same value when parsed
        wide = self.tz("cy", "query", "--jsonl", "--bytes", "120", "select body from log where kind='msg'")  # a row over the whole budget is still a line of JSON
        self.assertEqual((wide.returncode, sorted(json.loads(wide.stdout))), (0, ["cut", "start"]))
        self.assertIn("next: 1 row shown and more match", wide.stderr)
        far = self.tz("cy", "query", "--since", "99999999999d", "select 1")
        self.assertEqual((far.returncode, far.stdout, "Traceback" in far.stderr), (2, "", False))
        big = self.tz("cy", "query", "select length(hex(zeroblob(450000000)))")  # built in one step, between two looks at the clock
        self.assertEqual((big.returncode, big.stdout), (2, ""))
        self.assertIn("grew past 50 MB", big.stderr)

    def test_a_query_that_never_ends_is_stopped(self) -> None:
        db, _ = load(self.fill())
        try:
            with self.assertRaisesRegex(sqlite3.OperationalError, "interrupted"):
                run(db, "with recursive c(x) as (select 1 union all select x + 1 from c) select count(*) from c", seconds=0.2).fetchall()
        finally:
            db.close()

    def test_since_reads_a_span_a_time_or_all(self) -> None:
        from datetime import datetime, timezone

        now = datetime(2026, 12, 22, 6, 0, tzinfo=timezone.utc)
        self.assertEqual([cutoff(s, now) for s in ("14d", "36h", "90m", "all", "2026-12-22T05:00Z")],
                         ["2026-12-08T06:00:00", "2026-12-20T18:00:00", "2026-12-22T04:30:00", "", "2026-12-22T05:00:00"])
        with self.assertRaises(ValueError):
            cutoff("soon")

    def test_what_the_person_typed_is_a_table_for_their_own_seats_and_not_for_one_that_came_in_with_a_code(self) -> None:
        from tz.cli import prompts

        self.fill()
        none = self.tz("cy", "query", "select count(*) from prompts")  # nothing saved yet: the table is there and empty
        self.assertEqual((none.returncode, none.stdout), (0, "count(*)\n0\n"))
        prompts.set_on("qf", self.home, True, "yes")
        for session, seat, text in (("s1", "ana", "keep the old flag until the release"), ("s2", "ben", "use port 8080, not 3000")):
            self.assertTrue(prompts.record("qf", self.home, seat, session, {"prompt": text, "source": "interactive"}))

        seen = self.tz("cy", "query")
        self.assertIn("table prompts: 2 messages the person typed to agents, saved on this machine only (tz prompts)\ncolumns: id, t, session, seat, harness, git_commit, text\n", seen.stdout)
        r = self.tz("cy", "query", "select seat, session, text from prompts where text like '%flag%'")
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "seat\tsession\ttext\nana\ts1\tkeep the old flag until the release\n", ""))
        # the two tables join: which seats the person spoke to, and how much each then wrote
        r = self.tz("cy", "query", "select y.seat, count(*) n from prompts y join log l on l.agent = y.seat group by 1 order by 1")
        self.assertEqual((r.returncode, r.stdout.split("\n")[0], len(r.stdout.splitlines())), (0, "seat\tn", 3))
        # both tables have a t: as JSON the second is t_2, not lost
        r = self.tz("cy", "query", "--jsonl", "--limit", "1", "select l.t, p.t, p.seat from prompts p join log l on l.agent = p.seat")
        self.assertEqual(sorted(json.loads(r.stdout.splitlines()[0])), ["seat", "t", "t_2"])
        r = self.tz("cy", "query", "--since", "2100-01-01", "select count(*) from prompts")  # --since holds for both tables
        self.assertEqual(r.stdout, "count(*)\n0\n")
        r = self.tz("cy", "query", "delete from prompts")
        self.assertEqual((r.returncode, r.stdout), (2, ""))
        self.assertEqual(len(prompts.saved("qf", self.home)), 2)

        code = self.tz("ana", "invite", "friend").stdout.split()[-1]
        self.assertEqual(self.tz("friend", "join", code).returncode, 0)
        theirs = self.tz("friend", "query", "select count(*) from prompts")
        self.assertEqual((theirs.returncode, theirs.stdout), (0, "count(*)\n0\n"))  # those words were not said to it
        self.assertEqual(self.tz("friend", "query", "select count(*) from log where kind='msg'").stdout, "count(*)\n1\n")

        self.assertEqual(self.tz("ana", "prompts", "off").returncode, 0)  # off: nothing is shown, as in tz find
        self.assertEqual(self.tz("cy", "query", "select count(*) from prompts").stdout, "count(*)\n0\n")
        prompts.set_on("qf", self.home, True, "yes")
        self.assertEqual(self.tz("cy", "query", "select count(*) from prompts").stdout, "count(*)\n2\n")
        self.assertEqual(self.tz("ana", "prompts", "clear").returncode, 0)
        self.assertEqual(self.tz("cy", "query", "select count(*) from prompts").stdout, "count(*)\n0\n")


if __name__ == "__main__":
    unittest.main()

"""Keys and clicks on the Fleet page: nothing is sent that the panel was not showing. Runs the page's own scripts under Node (keys.mjs)."""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
import unittest
from pathlib import Path

from tz.cli.asks import with_fields
from tz.web.page import STATIC, Demo, make


CHANGED = ". It changed, so look again."
GONE = CHANGED + " Nobody is waiting for this now."
WORDS = " Copy your words if you need them."
UNSURE = "Not confirmed. Check Activity before trying again."
# sends: what left the page. landed: what the server took, Set aside included.
SCENES: dict[str, dict[str, object]] = {
    "on load, Enter opens the answer box of a question": dict(sends=0, landed=0, focus=True),
    "a digit and Enter with page text selected": dict(sends=1, landed=1, shown=2),  # the pick showed, then went
    "J, a digit and Enter with page text selected": dict(sends=0, landed=0),
    "Enter on a focused line that is not the chosen one": dict(sends=0, landed=0, chosen="answer"),
    "a click that leaves the focus in an answer box": dict(sends=1, landed=1, shown=["reed", "claude"]),
    "an old pick on another line": dict(sends=0, landed=0, cards=0),
    "the row of an open copy leaves, then Enter": dict(sends=1, landed=0, still=True, note="Not sent to kai" + GONE, go=False),
    "the chosen row leaves, then a digit and Enter": dict(sends=0, landed=0),
    "a question changes while its answer is typed, then Enter": dict(
        sends=2, landed=1, before=["reed"], refused="Not sent to reed" + CHANGED, text="Yes, call it total_minor.", cards=["reed", "iris"], first=0, now="Yes, call it total.",
        toast="Answered reed and iris."),
    "a question changes while its answer is typed, then a click on Send": dict(sends=2, landed=1, go="Go on\u21b5", first=0),
    "yes to a release that an agent suggests": dict(
        sends=1, landed=1, kind=True, says=True, once=True, first=0, cards=[["nova", "Yes: publish it now"]], toast="Answered nova.", row=False),
    "your own words on a push that an agent suggests": dict(sends=1, landed=1, cards=[["nova", "Not yet."]], undo=True),
    "Y on a focused line that is not the chosen one": dict(sends=0, landed=0, cards=0, then=[["nova", "Yes: publish it now"]]),
    "an answer to a handback": dict(
        sends=1, landed=1, cards=[["reed", "On handback/price: Forty."], ["Filed as proposal/ada-price", "On handback/price: Forty."]], toast="Answered reed and filed it.", now="sent", row=False, left=[]),
    "an answer to an agent that has closed": dict(
        sends=1, landed=1, cards=["iris has closed, so this comes to you. On handback/demo-csv-flag: Ledger.", "On handback/demo-csv-flag: Ledger."], to="coordinator",
        toast="Answered coordinator and filed it."),
    "a handback is replaced while its answer is typed": dict(
        sends=2, landed=1, still="Next: Ada picks price 1", note="Not sent to reed" + CHANGED, text="Forty.", first=0, now="Next: Ada picks price 2", toast="Answered reed and filed it."),
    "a handback is replaced while its draft waits": dict(sends=0, landed=0, note="You wrote this before the handback changed. Check that it still fits.", text="Forty.", first=0, again=False),
    "a question asked again is lost, and the first is in the log": dict(sends=2, landed=1, toast=UNSURE, held="refused"),
    "one of two askers gets the answer": dict(sends=1, landed=0, toast=UNSURE),
    "an answer goes out and cannot be filed": dict(sends=1, landed=1, toast="Answered reed, but it could not be filed. Other agents may ask again."),
    "its author closes while the answer is typed": dict(sends=2, landed=1, first=0, note="Not sent to kai" + CHANGED, to="coordinator", toast="Answered coordinator and filed it."),
    "an answer that looks like a key": dict(sends=1, landed=0, note="Not sent to reed. It looks like a password or a key.", kept=True),
    "the first asker leaves while the answer is typed": dict(sends=2, landed=1, first=0, text="Yes."),
    "the question is withdrawn while its answer is typed": dict(sends=1, landed=0, note="Not sent to reed" + GONE + WORDS, text="Yes.", fixed=True),
    "a poll does not put another question under the Send button": dict(sends=1, landed=0, still=True, note="Not sent to reed" + GONE),
    "a double-click on Send": dict(sends=1, landed=1, undone=False),
    "an answer of two lines shows as it goes out": dict(sends=1, landed=1),
    "an answer from its box": dict(sends=1, landed=1, left=[], now="sent", focus="BODY", toast="Answered nova."),
    "a send fails": dict(sends=1, landed=0, toast=UNSURE, text="Keep both.", focus=True),
    "one answer goes while another waits": dict(sends=1, landed=1, text="Later."),
    "set aside after typing, then restored": dict(sends=0, landed=1, gone=True, text="Keep both."),
    "typing on after a click on Send": dict(sends=1, landed=1, text="No.", left=[]),
    "another line is clicked while an answer is going out": dict(
        sends=1, landed=1, busy="Still sending to reed. That press did nothing.", text="Yes.", now="sent", toast="Answered reed."),
    "the row leaves while its send is going out": dict(sends=1, landed=0, now="clash"),
    "the page changes while a send is going out, and it fails": dict(sends=2, landed=1, still="sending", toast=UNSURE, text="Keep both."),
    "an open copy when the page changes, and a poll while typing": dict(sends=0, landed=0, kept=True, open=False),
    "Enter on Close": dict(sends=0, landed=0, open=False),
    "a choice or an Undo on another line is clicked while a send is going out": dict(sends=2, landed=2, off=True, same=True, left=2, now="sent"),
    "Undo clicked twice while the first is going out": dict(sends=1, landed=1, undos=1, toast="Taken back from reed and claude. Nobody had seen it.", left=0),
    "a digit and Space": dict(sends=0, landed=0),
    "page text is selected while a request answer goes out": dict(sends=0, landed=0, off=True, posts=1),
    "Send is in view after each pick and refusal": dict(sends=2, landed=0, seen=["sendBtn", "sendBtn", "sendBtn", "sendBtn", "refused"]),
    "an asker leaves from under two joined drafts": dict(sends=1, landed=0, open="First.\nSecond.", now="First.\nSecond."),
    "an answer over the limit": dict(sends=1, landed=0, note="Not sent to nova. It is over 2,000 characters.", kept=2001),
    "a message to an agent, then U": dict(
        sends=1, landed=1, name="Your message", cards=[["claude", "Use the new name."]], toast="Sent to claude. U takes it back until they see it.", now="sent", left=[], after=0),
    "W on a focused line that is not the chosen one": dict(sends=0, landed=0, open=False, to="nova"),
    "an Enter that ends a composition in the name box": dict(sends=0, landed=0, still=True),
    "an agent acts while a message to it is typed": dict(sends=1, landed=1, toast="Sent to claude. U takes it back until they see it."),
    "an agent closes while a message to it is typed": dict(sends=1, landed=0, note="Not sent to kai" + GONE + WORDS, text="Use the new name.", fixed=True),
    "two messages to one agent, the reply to the first lost": dict(sends=2, landed=2, toast="Sent to claude. U takes it back until they see it.", box="", went=["One.", "Two."]),
    "a message goes out as the page goes offline": dict(sends=1, landed=1, off=UNSURE, toast="Sent to claude. U takes it back until they see it.", now="sent", once=1, left=[]),
    "an answer to a handback goes out as the page goes offline": dict(sends=1, landed=1, toast="Answered reed and filed it.", once=1, open=False),
    "a message goes out as the page goes offline, and other words are open by then": dict(sends=1, landed=1, toast="Your message to claude did go out.", text="Two.", box=""),
    "an answer cannot be filed, and the reply got lost too": dict(sends=1, landed=1, toast="Answered reed, but it could not be filed. Other agents may ask again."),
    "the same words to an agent again, and they do not go out": dict(sends=2, landed=1, toast=UNSURE, after=UNSURE, once=1),
    "half of a choice goes, then the press again": dict(sends=2, landed=1, note=UNSURE, row=True, toast="Sent to reed and claude. U takes it back until they see it.", left=False, went=2),
    "half of a choice goes, then the rest and its reply gets lost": dict(sends=2, landed=1, toast="Sent to reed and claude. U takes it back until they see it."),
    "another window writes other words to the agent while a message is not confirmed": dict(sends=1, landed=0, toast=UNSURE, other="Sent to claude. U takes it back until they see it.", text="One."),
    "another window asks the same question from another line while it is not confirmed": dict(
        sends=2, landed=0, toast=UNSURE, then="Not sent to coordinator" + CHANGED, once=1),
    "another window answers first, in the same words": dict(sends=1, landed=0, toast="Answered nova.", left=[]),
    "a draft for an agent and one for a question": dict(sends=0, landed=0, box="", text="Keep both."),
    "two questions become one while both have a draft": dict(sends=2, landed=1, text="Second.\nFirst.", left=["First."]),
    "nudges stay folded and are not counted": dict(sends=0, landed=0, open=2, folded=0, left=None, says="Can wait1 quiet agent holding work, 1 missed change", lines=0, same=True, all=2),
    "the latest report beside a question opens over an answer being typed": dict(
        sends=0, landed=0, says=["Ledger Stage 1 complete. 12 of 12 episodes graded and the ledger reconciled.run/demo-ledger-stage1"], open=True, first=0, text="Keep both."),
    "an agent you owe an answer is marked": dict(sends=0, landed=0, nova=True, kai=False),
    "what a quiet agent is asked changes under an open copy": dict(sends=1, landed=0, still=True, note="Not sent to coordinator" + CHANGED, new=True),
    "S and Enter on Agents, then U": dict(sends=1, landed=1, now="sent", left=0),
    "a double-click on Undo in the list": dict(sends=2, landed=2, left=1),
    "typing on in a request while its answer is going out": dict(sends=0, landed=0, fixed=True, left=""),
    "Undo in the list on a line that is not the chosen one": dict(sends=2, landed=2, left=1, other=True),
    "Enter in an empty box": dict(sends=0, landed=0, held="open", toast=""),
    "a reply nobody can read": dict(sends=1, landed=1, toast="Sent to reed and claude. U takes it back until they see it."),
    "offline, then back": dict(sends=1, landed=1, toast="Offline. Nothing was sent.", first=0),
    "the server took it and its reply got lost": dict(sends=1, landed=1, toast="Answered nova.", left=[]),
    "another window answers first, in other words": dict(sends=1, landed=0, note="Not sent to nova" + GONE + WORDS, text="Keep both.", other="Answered nova."),
    "only one of two messages goes": dict(sends=1, landed=0, toast=UNSURE, held="refused"),
    "keys while a send is going out": dict(sends=1, landed=1, busy="Still sending to reed and claude. That press did nothing.", now="sent", undone=False),
    "Enter held down on another line": dict(sends=1, landed=1, held=0),
    "Enter held down in an answer box, or that ends a composition, or with Shift": dict(sends=0, landed=0),
    "U held down, and on a focused line": dict(sends=2, landed=2, sent=2, held=2, first=2, other=True, left=1),
    "U after the chosen message was taken back in another window": dict(sends=2, landed=2, left=1, wrong2=[]),
    "K, S and Enter from a panel with no Send button": dict(sends=1, landed=1, stuck=False),
    "a sheet opens on a tap and leaves on Escape": dict(
        sends=0, landed=0, load=False, moved=False, open=True, modal="true", behind=True, after=dict(sheet=False, y=600, line=True), free=False, text="Keep both."),
    "a sheet leaves after a send": dict(sends=1, landed=1, toast="Answered nova.", after=dict(sheet=False, y=600, line=True), now="sent", free=True),
    "a sheet leaves on a tap beside it, on its cross and on Close, and not during a send": dict(
        sends=1, landed=1, said=[dict(sheet=False, y=600, line=True)] * 3, busy=True, toast="Still sending to nova. That press did nothing.", after=False),
    "the row under a sheet leaves": dict(sends=0, landed=0, open=True, y=600, after=False),
    "U on Agents, where no line shows the message, shows it first": dict(sends=1, landed=1, after=False, left=1, sheet=True, says=True, gone=0, end=False),
    "U on a sent line that is off screen shows it first": dict(sends=1, landed=1, left=1, sheet=True, gone=0),
    "U on a sent line under the top bar shows it first": dict(sends=1, landed=1, left=1, sheet=True),
    "an undo that lands on another page leaves the focus there": dict(sends=1, landed=1, typing="INPUT", then="INPUT", left=0),
    "a send that fails keeps the sheet and the words": dict(sends=1, landed=0, sheet=True, text="Keep both.", note=UNSURE),
    "Undo in the list opens no sheet": dict(sends=1, landed=1, sheet=False, left=0),
    "Enter opens a sheet on a line with nothing to send, and the window grows": dict(sends=1, landed=1, sent=False, open=True, panel=True, free=True, veil=False),
    "Send sits under the box, and one line says who gets the words": dict(
        sends=0, landed=0, one="Goes to reed and iris", two=False, plain=["goes", "box", "send", "pairs"], filed=["box", "send", "card", "card", "pairs"], clash=["card", "card", "send", "pairs"]),
    "a question that is only a record is answered from its row": dict(
        sends=1, landed=1, cards=[["nova", "On ask/ada/nova-1: Approved."], ["Filed as proposal/ada-ada-nova-1", "On ask/ada/nova-1: Approved."]], toast="Answered nova and filed it.", row=False),
    "a recorded question is replaced while its draft waits": dict(sends=0, landed=0, note="You wrote this before the question changed. Check that it still fits.", text="Approved."),
    "a row with nothing to send opens": dict(sends=0, landed=0, says=["\u21b5Open", "1Set aside"], at="thread"),
    "U on an answer that nobody has seen": dict(sends=1, landed=1, seen=False, toast="An answer can\u2019t be taken back. Send a correction instead.", panel=True, left=1),
    "another window sends half of the other choice": dict(
        sends=2, landed=1, note="Not sent to reed and claude" + CHANGED + " Part of the other choice went out. Close this to send the rest of it.", left=1, cards=2,
        toast="Sent to claude and reed. U takes it back until they see it.", other=[]),
    "a quiet agent in a clash is not counted as working": dict(sends=0, landed=0, clash=["quiet", "quiet"], idle=[], same=True),
    "the sidebar lists every agent once, by what it waits for": dict(
        sends=0, landed=0, once=True, foot=["#/agents", "#/activity", "#/projects"],
        says=["Waiting on you", "claude", "reed", "nova", "kai", "iris", "Working1", "coordinator"]),
    "a long agent list folds, and its number is the one on the page": dict(
        sends=0, landed=0, label="Working10, 1 above", sub="10 agents working", folds=["3 more working", "2 quiet, holding work", "3 with no work in hand"],
        a=11, b=14, c=16, left=["Hide 2 quiet, holding work", "3 with no work in hand"]),
    "the finder narrows the list, and a message still goes where it was going": dict(sends=0, landed=0, at=True, hits=1, same=True, kept=1, view="agentkai", text=["Keep both."], none=True),
    "the finder opens the agent of that name before one whose plan says it": dict(sends=0, landed=0, out=["claude nova", "claude nova", "claude claude"]),
    "the finder moves nothing on a wide window, and Escape there keeps an open answer": dict(sends=0, landed=0, scrim=True, open="open", text="Keep both."),
    "Enter after Escape in the finder sends no choice": dict(sends=0, landed=0, was="open", on="CloseEsc"),
    "an agent has its own page, and it can be answered and written to there": dict(
        sends=2, landed=2, first="answer", lines=["need"] * 4 + ["agent"], toast="Answered nova.", now="sent", view="agent", wrote="Sent to nova. U takes it back until they see it.", sent=2, right="activity"),
    "W on the page of a quiet agent writes to that agent, from any line": dict(
        sends=1, landed=1, row="handoff", to=["kai", "kai"], view="agentkai", enter="kai", toast="Sent to kai. U takes it back until they see it.", went=["kai"], shut="iris has closed, so nothing can be written to it.", none=True),
    "Projects is one link, and its pages are all there": dict(sends=0, landed=0, real=["#/new", "#/p/Ledger"], out=["fresh New project", "project Ledger"]),
    "before the first agent": dict(sends=0, landed=0, says="Open your first agent in shop", copy=1, panel=False),
    "a second passes": dict(sends=0, landed=0, still=0, grew=1, seen=True, rests=0, minute=1),
}


class Keys(unittest.TestCase):
    static, seeds = STATIC, ("1", "15", "48")
    show = False
    asked: dict[str, str] = {}

    def change(self, d: Demo, what: str) -> None:
        """The fleet moves on between two keys, as it does under a person's hands."""
        op, _, arg = what.partition(" ")
        if op == "reset":
            d.build()
            (d.folder / "local.json").unlink(missing_ok=True)
            self.asked.clear()
            self.server.say = d.say
        elif op == "kai":
            d.note("kai", "handback/demo-export-tests", "Export tests are done. Demo record.", 0)
            d.close("kai")
        elif op == "next":
            who, n = arg.split()
            d.note(who, "handback/price", f"Done. Next: Ada picks price {n}. Demo record.", 0)
        elif op == "half":  # the daemon takes the first message and refuses the next, once
            say = self.server.say

            def half(calls: list) -> list:
                self.server.say = say
                return [*say(calls[:1]), *(dict(refused="no") for _ in calls[1:])]
            self.server.say = half
        elif op == "unfiled":
            self.server.say = lambda calls: [dict(refused="no")] if calls[0][0] == "publish" else d.say(calls)
        elif op == "shut":
            d.close(arg)
        elif op == "plan":  # a quiet seat's words changed, so what the page asks about it did too
            d.note("kai", "status/kai", "Writing import tests now. Demo record.", 1500)
        elif op == "ask":
            self.asked[arg + "2" * (arg in self.asked)] = d.msg(arg, d.ME, "Rename the column?", ask=True)
        elif op == "wants":
            d.msg("nova", d.ME, with_fields("Publish 2.7 to everyone?", arg, "publish it now", "revert it" if arg == "push" else None), ask=True)
        elif op == "stage":
            d.note("nova", "ask/ada/nova-1", f"Approve Stage {arg} of the Ledger pilot? Demo record.", 0)
        elif op == "settle":  # the coordinator answers the person's question
            ask = next(m for m in reversed(self.server.world.state.messages.messages.values()) if m["from"] == d.ME and m["to"] == "coordinator")
            d.msg("coordinator", d.ME, "Kai is back.", re=ask["id"])
        elif op == "withdraw":
            d.ev("msg.cancel", dict(id=self.asked[arg]), arg)
        elif op == "hand":  # reed is done with the file, so its two rows leave and a question comes first
            for n in range(1, d.gid + 1):
                d.ev("resource.tx", dict(op="release", id=f"g{n}"), "reed")
        else:
            n = int(arg)
            who = ("nova", "claude", "reed", "kai")[n % 4]
            [lambda: d.msg(who, d.ME, with_fields(f"Rename column {n % 3}?", "choice", f"name it total {n}" if n % 2 else None), ask=True), lambda: d.note(who, f"handback/demo-{n % 3}", f"Done. Next: Ada merges part {n}. Demo record.", 0),
             lambda: d.grant(who, f"src/ledger/{n % 2}.py", 0), lambda: d.note(who, f"status/{who}", f"Step {n}. Demo record.", 0),
             lambda: d.note("nova", "contract/demo-ledger-rows", f"Rows carry currency, take {n}. Demo record.", 0)][n // 4 % 5]()

    def test_a_send_is_always_what_the_panel_showed(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not on PATH")
        with make(0, demo=True) as s:
            self.server = s
            t = threading.Thread(target=s.serve_forever, daemon=True)
            t.start()
            p = subprocess.Popen([node, str(Path(__file__).with_name("keys.mjs")), "http://" + s.addr, str(self.static), *self.seeds],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
            stop = threading.Timer(120 + 40 * len(self.seeds), p.kill)
            stop.start()
            try:
                assert p.stdin and p.stdout and p.stderr
                said = None
                for line in p.stdout:
                    op, _, arg = line.rstrip("\n").partition(" ")
                    if op == "done":
                        said = json.loads(arg)
                        break
                    with s.lock:
                        self.change(s.demo, arg)
                    p.stdin.write("ok\n")
                    p.stdin.flush()
                self.assertIsNotNone(said, p.stderr.read())
            finally:
                stop.cancel()
                p.kill()
                p.communicate()
                s.shutdown()
                t.join()
        if self.show:
            print(json.dumps(said, indent=1))
        for name, got in said.items():
            with self.subTest(name):
                self.assertEqual((got.pop("wrong"), got.pop("lost"), got.pop("broke"), got.pop("failed", None)), ([], [], [], None))
                if not name.startswith("random"):
                    self.assertEqual(got, SCENES[name])
        self.assertLessEqual(set(SCENES), set(said))
        self.assertGreater(sum(got["sends"] for name, got in said.items() if name.startswith("random")), 10)  # the random keys do send


if __name__ == "__main__":
    unittest.main()

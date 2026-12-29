"""Keys and clicks on the Fleet page: nothing is sent that the panel was not showing. Runs the page's own scripts under Node (keys.mjs)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
import unittest
from pathlib import Path

from tz.cli.asks import with_fields
from tz.web.hosts import Hosts
from tz.web.page import STATIC, Demo, make


CHANGED = ". It changed, so look again."
GONE = CHANGED + " Nobody is waiting for this now."
WORDS = " Copy your words if you need them."
AWAY = "iris has closed, so it reads nothing sent from here."
UNSURE = "Not confirmed. Check Activity before trying again."
HUB_GETS, READS, PLAIN = "Goes to coordinator, as one line. ", "It reads this on its next tz call.", " is no agent here, so it goes as plain words. "
# sends: what left the page. landed: what the server took, Set aside included.
SCENES: dict[str, dict[str, object]] = {
    "on load, Enter opens the answer box of a question": dict(sends=0, landed=0, focus=True),
    "a digit and Enter with page text selected": dict(sends=1, landed=1, shown=1),  # the pick showed, then went
    "J, a digit and Enter with page text selected": dict(sends=0, landed=0),
    "Enter on a focused line that is not the chosen one": dict(sends=0, landed=0, chosen="answer"),
    "a click that leaves the focus in an answer box": dict(sends=1, landed=1, shown=["kai"]),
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
        sends=1, landed=1, cards=[["reed", "On handback/price: Forty."], ["Filed as proposal/ada-price", "On handback/price: Forty."]], toast="Answered reed and filed it.", row=False, left=[]),
    "Details opens beside an answer, and the words stay": dict(
        sends=1, landed=1, line="Goes to reed, and is filed as your answer. Details shows the exact text.", before=False, after=True, still=True, text="Forty.", toast="Answered reed and filed it."),
    "a note that is not plain folds away, is not counted, and goes back": dict(sends=1, landed=1, same=True, fold=True, to=["reed"], toast="Sent to reed. U takes it back until they see it."),
    "two reports that wait on the same go are answered once": dict(sends=1, landed=1, lines=1, to=["nova", "reed", "Filed as proposal/ada-nova-says"], toast="Answered nova and reed and filed it.", left=False),
    "Y takes what a handback suggests, and 1 still answers": dict(sends=1, landed=1, one=True, said=["On handback/reed-says: Yes: 40 dollars"] * 2, toast="Answered reed and filed it."),
    "words typed before the box has the keys send no yes": dict(sends=1, landed=1, all=True, suggests=True, once=0, toast="Press Enter again to send it to reed.", again=0),
    "the first Enter on a choice with no box does not wait for long": dict(sends=1, landed=1, on=True, click=0, late=0, copy=0),
    "a condition in brackets shows beside what waits": dict(sends=0, landed=0, says="The release. Next: Ada merges the docs (only after the backup)"),
    "an answer to an agent that has closed": dict(
        sends=1, landed=1, cards=["iris has closed, so this comes to you. On handback/demo-csv-flag: Ledger.", "On handback/demo-csv-flag: Ledger."], to="coordinator",
        toast="Answered coordinator and filed it."),
    "a handback is replaced while its answer is typed": dict(
        sends=2, landed=1, still="Pick price 1", note="Not sent to reed" + CHANGED, text="Forty.", first=0, now="Pick price 2", toast="Answered reed and filed it."),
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
    "an answer from its box": dict(sends=1, landed=1, left=[], focus="BODY", toast="Answered nova."),
    "a send fails": dict(sends=1, landed=0, toast=UNSURE, text="Keep both.", focus=True),
    "one answer goes while another waits": dict(sends=1, landed=1, text="Later."),
    "set aside after typing, then restored": dict(sends=0, landed=1, gone=True, text="Keep both."),
    "typing on after a click on Send": dict(sends=1, landed=1, text="No.", left=[]),
    "another line is clicked while a message is going out": dict(
        sends=1, landed=1, busy="Still sending to claude. That press did nothing.", text="Yes.", now="sent", toast="Sent to claude. U takes it back until they see it."),
    "the row leaves while its send is going out": dict(sends=1, landed=0, now="answer"),
    "the page changes while a send is going out, and it fails": dict(sends=2, landed=1, toast=UNSURE, text="Keep both."),
    "an open copy when the page changes, and a poll while typing": dict(sends=0, landed=0, kept=True, open=False),
    "Enter on Close": dict(sends=0, landed=0, open=False),
    "a choice or an Undo on another line is clicked while a send is going out": dict(sends=2, landed=2, off=True, same=True, left=2, now="sent"),
    "Undo clicked twice while the first is going out": dict(sends=1, landed=1, undos=1, toast="Taken back from kai. Nobody had seen it.", left=0),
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
    "an answer to a handback goes out as the page goes offline": dict(sends=1, landed=1, toast="Your answer to reed did go out.", once=1, open=False),
    "a message goes out as the page goes offline, and other words are open by then": dict(sends=1, landed=1, toast="Your message to claude did go out.", text="Two.", box=""),
    "an answer cannot be filed, and the reply got lost too": dict(sends=1, landed=1, toast="Answered reed, but it could not be filed. Other agents may ask again."),
    "the same words to an agent again, and they do not go out": dict(sends=2, landed=1, toast=UNSURE, after=UNSURE, once=1),
    "half of an answer goes, then the press again": dict(sends=2, landed=1, note=UNSURE, row=True, toast="Answered iris.", left=False, went=2),
    "half of an answer goes, then the rest and its reply gets lost": dict(sends=2, landed=1, toast="Answered iris."),
    "another window writes other words to the agent while a message is not confirmed": dict(sends=1, landed=0, toast=UNSURE, other="Sent to claude. U takes it back until they see it.", text="One."),
    "another window asks the same question from another line while it is not confirmed": dict(
        sends=2, landed=0, toast=UNSURE, then="Not sent to coordinator" + CHANGED, once=1),
    "another window answers first, in the same words": dict(sends=1, landed=0, toast="Answered nova.", left=[]),
    "a draft for an agent and one for a question": dict(sends=0, landed=0, box="", text="Keep both."),
    "two questions become one while both have a draft": dict(sends=2, landed=1, text="Second.\nFirst.", left=["First."]),
    "a quiet agent is not counted as working": dict(sends=0, landed=0, quiet=True, idle=[], same=True),
    "nudges stay folded and are not counted": dict(sends=0, landed=0, open=2, folded=0, left=None, says="Can wait1 quiet agent holding work, 1 missed change", lines=0, same=True, all=3),
    "the latest report beside a question opens over an answer being typed": dict(
        sends=0, landed=0, says=["Ledger Stage 1 complete. 12 of 12 episodes graded and the ledger reconciled.run/demo-ledger-stage1"], open=True, first=0, text="Keep both."),
    "an agent you owe an answer is marked": dict(sends=0, landed=0, nova=True, kai=False),
    "what a quiet agent is asked changes under an open copy": dict(sends=1, landed=0, still=True, note="Not sent to coordinator" + CHANGED, new=True),
    "S and Enter on Agents, then U": dict(sends=1, landed=1, now="sent", left=0),
    "a double-click on Undo in the list": dict(sends=2, landed=2, left=1),
    "typing on in a request while its answer is going out": dict(sends=0, landed=0, fixed=True, left=""),
    "Undo in the list on a line that is not the chosen one": dict(sends=2, landed=2, left=1, other=True),
    "Enter in an empty box": dict(sends=0, landed=0, held="open", toast=""),
    "a reply nobody can read": dict(sends=1, landed=1, toast="Sent to kai. U takes it back until they see it."),
    "offline, then back": dict(sends=1, landed=1, toast="Offline. Nothing was sent.", first=0),
    "the server took it and its reply got lost": dict(sends=1, landed=1, toast="Answered nova.", left=[]),
    "another window answers first, in other words": dict(sends=1, landed=0, note="Not sent to nova" + GONE + WORDS, text="Keep both.", other="Answered nova."),
    "only one of two messages goes": dict(sends=1, landed=0, toast=UNSURE, held="refused"),
    "keys while a send is going out": dict(sends=1, landed=1, busy="Still sending to kai. That press did nothing.", now="sent", undone=False),
    "Enter held down on another line": dict(sends=1, landed=1, held=0),
    "Enter held down in an answer box, or that ends a composition, or with Shift": dict(sends=0, landed=0),
    "U held down, and on a focused line": dict(sends=2, landed=2, sent=2, held=2, first=2, other=True, left=1),
    "U after the chosen message was taken back in another window": dict(sends=2, landed=2, left=1, wrong2=[]),
    "K, S and Enter from a panel with no Send button": dict(sends=1, landed=1, stuck=False),
    "a sheet opens on a tap and leaves on Escape": dict(
        sends=0, landed=0, load=False, moved=False, open=True, modal="true", behind=True, after=dict(sheet=False, y=600, line=True), free=False, text="Keep both."),
    "a sheet leaves after a send": dict(sends=1, landed=1, toast="Answered nova.", after=dict(sheet=False, y=600, line=True), free=True),
    "a sheet leaves on a tap beside it, on its cross and on Close, and not during a send": dict(
        sends=1, landed=1, said=[dict(sheet=False, y=600, line=True)] * 3, busy=True, toast="Still sending to kai. That press did nothing.", after=False),
    "the row under a sheet leaves": dict(sends=0, landed=0, open=True, y=600, after=False),
    "U on Agents, where no line shows the message, shows it first": dict(sends=1, landed=1, after=False, left=1, sheet=True, says=True, gone=0, end=False),
    "U on a sent line that is off screen shows it first": dict(sends=1, landed=1, left=1, sheet=True, gone=0),
    "U on a sent line under the top bar shows it first": dict(sends=1, landed=1, left=1, sheet=True),
    "an undo that lands on another page leaves the focus there": dict(sends=1, landed=1, typing="INPUT", then="INPUT", left=0),
    "a send that fails keeps the sheet and the words": dict(sends=1, landed=0, sheet=True, text="Keep both.", note=UNSURE),
    "Undo in the list opens no sheet": dict(sends=1, landed=1, sheet=False, left=0),
    "Enter opens a sheet on a line with nothing to send, and the window grows": dict(sends=1, landed=1, sent=False, open=True, panel=True, free=True, veil=False),
    "Send sits under the box, and one line says who gets the words": dict(
        sends=0, landed=0, one="Goes to reed and iris", two=False, plain=["goes", "box", "send"], filed=["sends", "box", "send"], nudge=["card", "send"]),
    "a question that is only a record is answered from its row": dict(
        sends=1, landed=1, cards=[["nova", "On ask/ada/nova-1: Approved."], ["Filed as proposal/ada-ada-nova-1", "On ask/ada/nova-1: Approved."]], toast="Answered nova and filed it.", row=False),
    "a recorded question is replaced while its draft waits": dict(sends=0, landed=0, note="You wrote this before the question changed. Check that it still fits.", text="Approved."),
    "a row with nothing to send opens": dict(sends=0, landed=0, says=["\u21b5Open", "1Set aside"], at="thread"),
    "U on an answer that nobody has seen": dict(sends=1, landed=1, seen=False, toast="An answer can\u2019t be taken back. Send a correction instead.", panel=True, left=1),
    "another window sends half of another answer": dict(sends=2, landed=1, note="Not sent to reed and iris" + CHANGED, text="Yes.", toast="Answered iris.", other=[]),
    "who goes first on a file is shown on the agents, and asks nothing": dict(
        sends=0, landed=0, work=["nova", "coordinator"], asks=False, tag=["Waits on you", "After reed", "Waiting at a prompt"], claude=["reed on src/ledger/export.py"], reed=["on src/ledger/export.py, then claude"]),
    "what tz host says of each session": dict(
        sends=0, landed=0, squares=['nova, working, 3 waiting on you | orange', 'reed, quiet, waiting at a prompt for 6 min | orange'], key='3 agents wait on you, 1 waits at a prompt', side='Waiting at a prompt for 6 min', needs=0, copy='tz host open reed --fleet demo',
        nova=['working', [], 'Working | tz host open nova --fleet demo'],
        claude=['quiet', [], 'Idle | tz host open claude --fleet demo'],
        reed=['quiet', ['Waiting at a prompt in its terminal for 6 min. Open it to answer.'], 'Waiting at a prompt | tz host open reed --fleet demo'],
        kai=['quiet', ['Waiting for you to drive.', 'Needs a look: wake held: cannot tell whether the session is busy. Open it and look. If it is gone, run stop kai, then start it again'], 'Can’t tell | tz host open kai --fleet demo'],
        iris=['closed', [], 'Closed | tz host open iris --fleet demo'],
        coordinator=['working', [], '']),
    "the page says one thing of an agent whose session works": dict(
        sends=0, landed=0, page=["working", [], "Working | tz host open iris --fleet demo"], square="iris, working, 2 waiting on you | orange", drive=["Waiting for you to drive", "", ""], play=[True, True, False]),
    "a note of tz host is shown as text": dict(
        sends=0, landed=0, notes=['Waiting for you to drive.', 'Needs a look: <img src=x onerror=alert(1)><b>look</b>'], made=0, bold=0),
    "a prompt is orange after two minutes, and the page sees it with no change in the log": dict(
        sends=0, landed=0, same=True,
        new=['reed, quiet, waiting at a prompt', '3 agents wait on you'],
        long=['reed, quiet, waiting at a prompt for 3 min | orange', '3 agents wait on you, 1 waits at a prompt'],
        unseen=['reed, quiet, waiting at a prompt | orange', '3 agents wait on you, 1 waits at a prompt'],
        answered=['reed, working', '3 agents wait on you'],
        closed=['reed, quiet', '3 agents wait on you'],
        unsure=['reed, quiet', '3 agents wait on you'],
        gone=['reed, quiet', '3 agents wait on you']),
    "an agent behind a file you hold is a row that opens the agent, and sends nothing": dict(
        sends=0, landed=1, rows=[["kai waits for a file you hold", "You hold src/mine.py. kai goes on when you run tz done.", "#/a/kai", "skip"]], count=1, tag="Waits on you", me=0, label="You hold it",
        btns=["↵Open", "1Set aside"], left=0, after=0),
    "a coordinator that a driver starts is not called gone": dict(
        sends=0, landed=0, gone=["coordinator has closed, so it reads nothing sent from here.", "no coordinator is running"],
        there=["Goes to coordinator, as one line. It is not running, and this message starts it.", "the coordinator starts when it is asked", "closed"]),
    "the dial is set elsewhere to the open pick, and a digit past three picks nothing": dict(
        sends=0, landed=0, none="", pick="review", toast="It is set to that now.", open=0, now=["1Ask me", "2Reviewnow", "3Autopilot"]),
    "the finder narrows the list, and a message still goes where it was going": dict(sends=0, landed=0, at=True, hits=1, same=True, kept=1, view="agentkai", text=["Keep both."], none=True),
    "the finder opens the agent of that name before one whose plan says it": dict(sends=0, landed=0, out=["claude nova", "claude nova", "claude claude"]),
    "the finder moves nothing on a wide window, and Escape there keeps an open answer": dict(sends=0, landed=0, scrim=True, open="open", text="Keep both."),
    "Enter after Escape in the finder sends no choice": dict(sends=0, landed=0, was="open", on="CloseEsc"),
    "an agent has its own page, and it can be answered and written to there": dict(
        sends=2, landed=2, first=[["nova"], "message", True], lines=["need"] * 4, ask=["Answering: Keep both for one release, or switch now?", True], toast="", now=["message", True, ""],
        wrote="", mine=["Keep both.", "Thanks."], asks=False, right="activity"),
    "W, words and Enter on the page of a quiet agent go to that agent": dict(
        sends=1, landed=1, on="handoff", to=["kai"], at="agent kai", text="What is a good next step?", went=["kai"], toast="", after="agent kai", next=["kai"], all=["kai"]),
    "words typed on an agent’s page before the box has the keys": dict(sends=0, landed=0, at=True, place="agent kai", to=["kai"], about="message", empty=True),
    "W from any line of an agent’s page, and after a choice": dict(
        sends=0, landed=0, to=["kai", True, "kai", "message", True], choice=["Quiet: kai is quiet holding work", 1], shut=AWAY, note=AWAY, box=False),
    "words are kept for each agent and for each question": dict(
        sends=1, landed=1, empty="", other="", back=["message", "For nova."], ask="An answer.", esc=["message", "For nova."], went=["nova"], left=["An answer.", "For claude."]),
    "Enter twice on an answer sends no draft for the same agent": dict(sends=1, landed=1, first=1, on=True, text="Half a thought"),
    "a second click on Send sends no draft that took its place": dict(
        sends=2, landed=2, first=1, says="This is a draft from before. Nothing was sent. Send it again if you mean it.", text="Half a thought", went=["nova"], left=""),
    "an agent acts while a message is typed on its page": dict(sends=1, landed=1, moved=True, focus=True, toast="", went=["kai"]),
    "an agent closes while a message is typed on its page": dict(sends=1, landed=0, text="Hello kai.", note="kai has closed, so it reads nothing sent from here." + WORDS, box="Hello kai.", again="Hello kai.", to=[]),  # why it did not go is on its line
    "a question leaves while it is answered on its agent’s page": dict(sends=1, landed=0, still=["Answering: Rename the column?", "Yes."], note="Not sent to nova" + GONE + WORDS, then="message", text="", to=["nova"]),
    "a message fails after its person went to another agent’s page": dict(
        sends=1, landed=0, busy="", now=["agent nova", "nova", ""], toast=UNSURE, back="Hello kai."),  # a message on its way holds up no other page
    "an agent’s page on a small window has the box in view and no sheet": dict(sends=1, landed=1, see=[True, True, False, True], sheet=True, went=["kai"], to=["kai"], place="agent kai"),
    "a send lands while its person types in the finder": dict(sends=1, landed=1, now=["agent kai", "kai", "", "find"]),
    "a send fails while its person types in the finder": dict(sends=1, landed=0, now=["agent kai", "kai", "Hello kai.", "find"]),
    # The next agent's box is its own from the start, and the person clicked into it: that draft is theirs to send, whatever the first message does.
    "a send lands while the next agent’s box has a draft": dict(sends=2, landed=2, now=["agent nova", "nova", "", "box"]),
    "a send fails while the next agent’s box has a draft": dict(sends=2, landed=1, now=["agent nova", "nova", "", "box"]),
    "the finder opens the agent that is already open": dict(sends=0, landed=0, now=["agent kai", "kai", "Half", "box"]),
    "Escape in the finder leaves a draft alone": dict(sends=0, landed=0, on="main", now=["agent kai", "kai", "Half", "box"]),
    "a question is withdrawn, then Escape and W outside the box": dict(sends=1, landed=0, esc="message", now=["agent nova", "nova", "", "box"]),
    "words typed on a page that opens with a draft": dict(sends=1, landed=1, on="main", said=["Halfhat is next"], undo=1),  # a message, which Undo takes back. Never the answer to a question
    "a path typed on an agent’s page opens no finder": dict(sends=0, landed=0, now=["agent kai", "kai", "", "box"]),
    "a held Enter on a choice sends nothing": dict(sends=0, landed=0, shows=1),
    "a digit on a line that has the focus but is not chosen": dict(sends=0, landed=0, first=["need", "reed"], then=["reed"]),
    "the coordinator’s page opens while an undo is on its way": dict(sends=1, landed=1, drawn=3, left=0),
    "the page changes while an undo is on its way": dict(sends=1, landed=1, locked=True, now=["agent nova", "nova", "", "box"], drafts=0),
    "a double-click on Undo takes back one message": dict(sends=2, landed=2, left=1),
    "a sent message taller than the window is taken back": dict(sends=1, landed=1, left=0),
    "a question that went to the coordinator from another page": dict(sends=1, landed=1, toast="Sent to coordinator. On Activity, U takes it back until they see it.", undo=0),
    **{f"words typed outside the box, with {what}": dict(sends=0, landed=0, now=[f"agent {seat}", seat, text, "box"], shows="message") for what, seat, text in (
        ("a digit", "nova", ""), ("a k and a digit", "nova", ""), ("a digit on a nudge", "reed", ""), ("a k, then a sentence", "nova", "Thanks, that is all."))},
    "an undo lands on a page whose draft has the keys": dict(sends=1, landed=1, now=["agent nova", "nova", "Half a thought", "box"]),
    "a send lands on a page whose draft has the keys, then Send is clicked": dict(sends=2, landed=2, now=["agent nova", "nova", "", "box"]),
    "a send fails on a page whose draft has the keys, then Send is clicked": dict(sends=2, landed=1, now=["agent nova", "nova", "", "box"]),
    "another agent takes over the record while an answer is typed": dict(sends=1, landed=0, to=[], note="Not sent to nova" + GONE + WORDS, kept=True),
    "a send lands while a line has the keys": dict(sends=1, landed=1, line=True),
    # A message is in the conversation at the press, on its way. Nothing else is drawn then or when tz answers: the same nodes, the same box, no toast.
    "a message is in the conversation at the press, and only its line changes when it lands": dict(
        sends=2, landed=2, press=[[["sending", "Hello kai.", "Sending to kai\u2026"]], "", True, True, "", 1], lands=[[["sent", "Hello kai.", "Sent to kai"]], "And", True, True, "", 2], reads=1,
        then=[[], ["First.", "Hello kai."], 2, "And", True, True, ""]),
    "the first message to an agent shows at the press too": dict(sends=1, landed=1, empty=True, press=[[["sending", "Hello kai.", "Sending to kai\u2026"]], "", True], then=[[], ["Hello kai."]]),
    "a click on Send leaves the keys in the empty box": dict(sends=2, landed=2, press=[1, "", True], mine=["First.", "Hello kai."]),
    "messages pressed one after the other go one at a time, in that order": dict(
        sends=3, landed=3, press=[["One.", "Two.", "Three."], 1, ""], mine=["One.", "Two.", "Three."], log=["One.", "Two.", "Three."], flies=[]),
    "a message that does not go is back in the box, in front of what was typed since": dict(
        sends=2, landed=1, fails=[[["failed", "One.", UNSURE], ["failed", "Two.", "Not sent to kai. The message before it did not go."]], "One.\nTwo.\nThr", True, "", 1],
        warns=["What did not go is back in the box, in front of what you wrote since. Nothing was sent. Send it again if you mean it.", 1], flies=[], log=["One. Two. Thr"]),
    "a message that went after all leaves the box, and is not sent a second time": dict(
        sends=2, landed=2, fails=[[["failed", "One.", UNSURE], ["failed", "Two.", "Not sent to kai. The message before it did not go."]], "One.\nTwo.\nThr"],
        found=[[["failed", "Two.", "Not sent to kai. It is back in the box."]], "Two.\nThr", "Your message to kai did go out."],
        warns=["The box changed. What went out was taken from it. Nothing was sent. Send it again if you mean it.", 1], log=["One.", "Two. Thr"]),
    "a message that went after all takes no letters out of other words": dict(sends=1, landed=1, back="ok", found=["look, Two. Thr", "Your message to kai did go out. Its words may still be in the box. Take them out before you send."]),
    "a message that went after all and was changed in the box is not sent again unread": dict(sends=2, landed=2, back='Alpha\nBeta', found=['Alpha\nNote\nBeta', 'Your message to kai did go out. Its words may still be in the box. Take them out before you send.'], warns=['The box may still hold what already went out to kai. Take those words out. Nothing was sent. Send it again if you mean it.', 1], log=['Alpha Beta', 'Alpha Note Beta']),
    "a message found to have gone while another page was open is not sent again unread": dict(sends=2, landed=2, found='Your message to kai did go out. Its words may still be in the box. Take them out before you send.', box='ok then more', warns=['The box may still hold what already went out to kai. Take those words out. Nothing was sent. Send it again if you mean it.', 1], log=['ok then', 'ok then more']),
    "a message found to have gone is not sent again unread from the Write box of another view": dict(sends=2, landed=2, box='ok then more', warns=['The box may still hold what already went out to kai. Take those words out. Nothing was sent. Send it again if you mean it.', 1], log=['ok then', 'ok then more']),
    "typing on after a message came back does not send it unread": dict(
        sends=2, landed=1, back="One.\nThr", warns=["What did not go is back in the box, in front of what you wrote since. Nothing was sent. Send it again if you mean it.", 1], log=["One. Three."]),
    "a message that is refused comes back with the reason, and Enter sends it again": dict(
        sends=3, landed=2, fails=[[["failed", "Not sent to kai. It looks like a password or a key."]], True, True, ""], flies=[], mine=["First.", "Use the other key."]),
    "an answer that does not go is back under its question": dict(
        sends=2, landed=1, press=[["Sending to nova\u2026"], "message", False], fails=[[UNSURE], "Answering: Keep both for one release, or switch now?", UNSURE, "Keep both.", True, ""],
        on=[0, "open", "Keep both."], then=[[], ["Keep both."], False, "message"]),
    "an answer that does not go waits under its question while a message is written": dict(
        sends=1, landed=0, fails=[[UNSURE], "message", "Also", ""], under=["Answering: Keep both for one release, or switch now?", "Keep both."]),
    "a message lands after its person left the page, and is there on the way back": dict(sends=1, landed=1, back=[["sent", "Hello kai.", "Sent to kai"]], then=[[], ["Hello kai."]], toast=""),
    "Undo while the page is offline": dict(sends=1, landed=1, undos=0, toast="Offline. Nothing was taken back."),
    "Projects is one link, and its pages are all there": dict(sends=0, landed=0, real=["#/new", "#/p/Ledger"], out=["fresh New project", "project Ledger"]),
    "autopilot is set from the coordinator’s page, and the panel shows what it files": dict(
        sends=0, landed=1, at=["agent coordinator", True, "dial"], was="Off", cards=[["Filed as rule/autonomy", "level: autopilot, until 4 hours after you press"]], button="Set it", head=["Autopilot", "How long?"], first=0, on="peek",
        toast="Autopilot is on for 4 hours.", now=True, side=True, note=True, has=["Ask me", "Review", "Autopilot for 4 hours", "Autopilot for 12 hours", "Autopilot, no end"]),
    "the three levels keep their places and keys, and how long comes after": dict(
        sends=0, landed=2, off=["1Ask menow", "2Review", "3Autopilot"], same=["It is set to that now. Nothing changed.", "dial", 0], long=["4 hours", "12 hours", "No end"], digit="auto4",
        cards=[["Filed as rule/autonomy", "level: autopilot, until 12 hours after you press"]], head=["Autopilot", "How long?"], on=["1Ask me", "2Review", "3Autopilotnow"], keys=True,
        two=[["Filed as rule/autonomy", "level: review"]], one=[["Filed as rule/autonomy", "level: ask"]], now=["4 hours", "12 hours", "No endnow"], toast="It is set to that now. Nothing changed.", level="autopilot"),
    "autopilot is turned off from Needs you": dict(sends=0, landed=1, head=["Autopilot", "Ask me"], cards=[["Filed as rule/autonomy", "level: ask"]], toast="Autopilot is off. Every question comes to you.", level="ask", note=False),
    "a sentence typed on the Autopilot line sets nothing": dict(sends=0, landed=0, level="ask"),
    "Enter does not set Review either": dict(sends=0, landed=0, shows=["Filed as rule/autonomy"], level="ask"),
    "a digit and Enter on Needs you set nothing either": dict(sends=0, landed=1, level="ask"),
    "the setting changes while a choice is open": dict(sends=0, landed=0, note="Not set" + CHANGED, level="review"),
    "an answer given without you is undone": dict(
        sends=1, landed=1, cards=["reed", "Filed as proposal/ada-undo-auto-reed-2-#"], says="Undo proposal/auto-reed-2 (number # in the log). The answer is no to: rebuild it. To undo it: restore data/index.bak. Tell me when it is done.",
        toast="Told reed to undo it.", left=["claude"], words="Half a thought"),
    "the second undo in a row turns autopilot off": dict(
        once=0, sends=2, landed=2, one=["nova", "Filed as proposal/ada-undo-auto-nova-3-#"], still="autopilot", two=["claude", "Filed as proposal/ada-undo-auto-claude-4-#", "Filed as rule/autonomy"],
        toast="Told claude to undo it, and autopilot is off.", level="ask"),
    "an undo whose agent has closed goes to the coordinator": dict(sends=1, landed=1, cards=["coordinator", "Filed as proposal/ada-undo-auto-reed-2-#"], toast="Told coordinator to undo it."),
    "an undo fails, and the press again lands once": dict(sends=2, landed=1, note=UNSURE, toast="Told reed to undo it.", left=["claude"]),
    "autopilot on a small window": dict(sends=0, landed=2, on="autopilot", ends="auto", sheet=True, off="ask", after=False),
    "before the first agent": dict(sends=0, landed=0, says="Open your first agent in shop", copy=1, panel=False),
    "typing @ offers agents by name, and Enter picks one without sending": dict(sends=1, landed=1, all=['@coordinator*', '@nova', '@claude', '@reed', '@kai'], one=['@nova*'], tool=['@nova', '@kai'], said=['Codex · GPT-5.4 @nova working', 'Codex @kai 52m'], last='@nova', picked=['@nova ', None, 'Goes to nova only, not to kai. It reads this on its next tz call.', 0], flies=[['sending', '@nova look at this', 'Sending to nova…']], sent=['nova'], got=[[], ['@nova look at this']]),
    "the arrows move in the list of agents, Escape closes only the list, and a program’s seat is not offered": dict(sends=0, landed=0, all=['@coordinator*', '@nova', '@claude', '@reed', '@kai'], down=['@coordinator', '@nova*', '@claude', '@reed', '@kai'], up=['@coordinator', '@nova', '@claude', '@reed', '@kai*'], shut=[None, 'see @', True, 'agent kai'], tab=['see @reed ', 'Goes to reed only, not to kai. It is quiet, and reads this when it next runs.']),
    "several tags are all named over the box, and each agent gets the same words": dict(sends=2, landed=[['sent', '@nova and @reed: sync up', 'Sent to nova', 'Sent to reed']], line='Goes to nova and reed only, not to kai. ', shown=['nova', 'reed'], flies=[['sending', '@nova and @reed: sync up', 'Sending to nova…', 'Sending to reed…']], got=[[], ['@nova and @reed: sync up'], ['@nova and @reed: sync up']], box=''),
    "the page’s own agent gets a tagged message only when it is tagged too": dict(sends=2, landed=2, only='Goes to nova only, not to kai. It reads this on its next tz call.', both='Goes to kai and nova. ', got=[['@kai @nova fyi'], ['@kai @nova fyi']]),
    "a name that matches nobody is never sent as a tag": dict(sends=1, landed=1, line='Goes to kai. @dataclass is no agent here, so it goes as plain words. It is quiet and may need you to open its window.', list=None, first=['@dataclass is no agent here. Nothing was sent. Send it again to send those words to kai.', 0, 'use @dataclass and mail a@example.com'], sent=['kai'], got=[['use @dataclass and mail a@example.com']]),
    "when one of several does not go, the others are not sent it a second time": dict(sends=3, landed=2, fails=[[['failed', '@nova @reed go', 'Sent to nova', 'Not confirmed. Check Activity before trying again.']], '@nova @reed go', 'Goes to reed only, not to kai. nova already has it. It is quiet, and reads this when it next runs.', 2], toast='', sent=['reed'], got=[[], ['@nova @reed go'], ['@nova @reed go']], box='', lines=[['sent', '@nova @reed go', 'Sent to nova'], ['sent', '@nova @reed go', 'Sent to reed']]),
    "a name inside an address or after a second @ is not a tag": dict(sends=1, landed=1, plain=['Goes to kai. It is quiet and may need you to open its window.', None], tagged='Goes to reed only, not to kai. It is quiet, and reads this when it next runs.', none=None, list=['@nova*'], sent=['reed'], got=[[], ['mail pat@nova, then see:@reed'], []]),
    "a tag for an agent that has closed, for a program, or for more than eight stops the send": dict(sends=0, landed=0, line='nova has closed and reads nothing sent from here. Take the tag out to send.', shown=[], toast='Nothing was sent. nova has closed and reads nothing sent from here. Take the tag out to send.', prog='coordinator-driver is a program and reads no messages. Take the tag out to send.', many=['A message goes to 8 agents at most. Take some tags out to send.', []], last='Nothing was sent. A message goes to 8 agents at most. Take some tags out to send.', box='@extra0 @extra'),
    "an agent joins under a name that was tagged as plain words": dict(sends=1, landed=1, was='Goes to kai. @foo is no agent here, so it goes as plain words. It is quiet and may need you to open its window.', now='Goes to foo only, not to kai. It reads this on its next tz call.', first=['Who gets this has changed: it now goes to foo. Nothing was sent. Send it again if you mean it.', 0, '@foo hi there'], got=[[], ['@foo hi there']]),
    "it joins after the first Enter said that the name is no agent": dict(sends=1, landed=1, said='@foo is no agent here. Nothing was sent. Send it again to send those words to kai.', first=['Who gets this has changed: it now goes to foo. Nothing was sent. Send it again if you mean it.', 0], got=[[], ['@foo hi there']]),
    "an agent joins while the page cannot redraw, and the line catches up at the Enter": dict(sends=1, landed=1, stale='Goes to kai. @foo is no agent here, so it goes as plain words. It is quiet and may need you to open its window.', first=['Who gets this has changed: it now goes to foo. Nothing was sent. Send it again if you mean it.', 'Goes to foo only, not to kai. It reads this on its next tz call.', 0], got=[[], ['@foo hi there']]),
    "a tagged agent closes while the message is typed": dict(sends=1, landed=1, now='nova has closed and reads nothing sent from here. Take the tag out to send.', shut=['Nothing was sent. nova has closed and reads nothing sent from here. Take the tag out to send.', 0], got=[[], [], ['@reed hi']]),
    "a tagged agent leaves the list while the message is typed": dict(sends=1, landed=1, now='Goes to kai. @nova is no agent here, so it goes as plain words. It is quiet and may need you to open its window.', first=['Who gets this has changed: @nova is no agent here, and it now goes to kai. Nothing was sent. Send it again if you mean it.', 0], sent=['kai']),
    "a tagged agent comes back under another name while the message is typed": dict(sends=1, landed=1, was='Goes to nova only, not to kai. @nova2 is no agent here, so it goes as plain words. It reads this on its next tz call.', now='nova has closed and reads nothing sent from here. Take the tag out to send.', shut=0, got=[[], [], ['@nova2 hi']]),
    "a read that changes nobody holds up no Enter, and the caret stays": dict(sends=1, landed=1, same=[True, 3, True], got=[[], ['@nova hi']]),
    "one of several was not confirmed and then turns up in the log": dict(sends=2, landed=1, was=[[['failed', '@nova @reed go', 'Not confirmed. Check Activity before trying again.', 'Not sent to reed either.']], 'Goes to nova and reed only, not to kai. '], now=['Goes to reed only, not to kai. nova already has it. It is quiet, and reads this when it next runs.', 'Your message to nova did go out.'], first=['Who gets this has changed: it now goes to reed. Nothing was sent. Send it again if you mean it.', 1], got=[[], ['@nova @reed go']]),
    "more is typed after one of several did not go": dict(sends=4, landed=3, line='Goes to nova and reed only, not to kai, as one line. nova already has the words that came back. ', first=['nova already has the words that came back. Nothing was sent. Send it again if you mean it.', 2], got=[['@nova @reed go', '@nova @reed go also this'], ['@nova @reed go also this']]),
    "a tag is picked with the caret inside a name": dict(sends=0, landed=0, r=[['@nova hi', 6], ['@nova .', 6], ['see @reed -x, ok', 10], ['@nova fix this bug', 6], ['@coordinator fix this bug', 13]]),
    "a name inside a path or a word is not a tag": dict(sends=0, landed=0, r={'see lib/@nova': 'kai', 'x_@nova': 'kai', 'a.@nova': 'kai', 'a-@nova': 'kai', 'é@nova': 'kai', '(@nova)': 'nova', '"@nova"': 'nova', 'ok,@nova': 'nova', "@nova's": 'nova', '@nova.': 'nova', '@nova/ui': 'kai', '@nova@host': 'kai', '@novaé': 'kai', 'x?u=@nova': 'kai', '@nova-x/y': 'kai'}),
    "a tag in an answer is plain words to who asked": dict(sends=1, landed=1, list=None, sent=['nova'], got=[[]]),
    "the home shows every agent once, and with text in the finder the sidebar only those that match": dict(
        sends=0, landed=0, once=True, side=['#/', '#/activity', '#/a/iris', '#/a/claude', '#/a/nova', '#/a/reed', '#/needs', '#/a/coordinator', '#/a/kai'], found=['#/a/nova']),
    "the home in one look": dict(sends=0, landed=0, head=['6 things need your call\xa0›', '#/needs'], tiles=['BUTTON Code freezeOffNothing is frozen by rule.', 'A AutonomousOffEvery question comes to you.'], groups=['2 working', '3 quiet', '1 idle', '3 agents wait on you, 1 waits at a prompt', '2 asks with no answer'], wait=4, owes=True, over='Goes to coordinator, as one line. It reads this on its next tz call.', focus=True, title='(6) ThinkZero', bar='Home', count=['2 asks with no answer']),
    "what an agent wrote shows its formatting, and never as HTML": dict(sends=0, landed=0, same=True, home=[
        "B Result", "\n", "B Numbers", " and ", "CODE run/x", ":\n• ", "B first", ": 2**3\n• second <b onclick=\"x\">no</b>\n• src/**/a.js and **/b.js\n", "CODE - **as is**", "\nDone, **not closed"]),
    "text that comes as one line is no heading, and a fence loses no words": dict(sends=0, landed=0, report=["# Export tests Done: ", "B three", " files. ", "CODE sh make test "], seen=[
        ["# Result [redacted] was used It ", "B all", " passed."], ["Run\n```npm run build\nnpm test\n```"], ["Run ```\nmake\n``` then tell kai\nand push\n", "CODE ls"]]),
    "Send pressed while agents are still offered says who gets it first": dict(
        sends=0, landed=0, list=None, says=HUB_GETS + "@nov" + PLAIN + READS, toast="@nov is no agent here. Nothing was sent. Send it again to send those words to coordinator."),
    "a name still being typed is not called no agent while agents are offered for it": dict(
        sends=0, landed=0, typing=[["@nova*"], HUB_GETS + READS], shut=HUB_GETS + "@nov" + PLAIN + READS, none=[None, HUB_GETS + "@novx" + PLAIN + READS], other=HUB_GETS + "@zed" + PLAIN + READS,
        picked="Goes to nova only, not to coordinator, as one line. @zed" + PLAIN + "It reads this on its next tz call."),
    "the notice that nothing was sent leaves when the words do go": dict(
        sends=1, landed=1, first=["@nobody is no agent here. Nothing was sent. Send it again to send those words to coordinator.", True, 0], then=False, left=""),
    "code freeze goes on and off from its tile, and Enter alone sets nothing": dict(sends=0, landed=2, on={'heads': ['Code freeze', 'Turn it on'], 'cards': [['Filed as rule/code-freeze', 'on: Push, merge, release and deploy nothing until this rule is off.']], 'text': 'Set it', 'alone': 0, 'says': 'Click Set it, or press Tab to get to it. Enter here does not change this.', 'on': True, 'toast': 'Code freeze is on. Agents read it at their next tz call.', 'tile': 'Code freezeOnPush, merge, release and deploy nothing until this rule is off.', 'back': 'Goes to coordinator, as one line. It reads this on its next tz call.'}, off={'heads': ['Code freeze', 'Turn it off'], 'cards': [['Filed as rule/code-freeze', 'off']], 'text': 'Set it', 'alone': 1, 'says': 'Click Set it, or press Tab to get to it. Enter here does not change this.', 'on': False, 'toast': 'Code freeze is off. Agents read it at their next tz call.', 'tile': 'Code freezeOffNothing is frozen by rule.', 'back': 'Goes to coordinator, as one line. It reads this on its next tz call.'}),
    "Escape leaves the freeze as it is, and the words in the box stay": dict(sends=0, landed=0, cards=1, on=False, box='Hold on.'),
    "code freeze is set in another window while its panel is open": dict(sends=0, landed=0, still=1, toast='It is set to that now.', on=True, tile='Code freezeOnSet elsewhere.', over='Goes to coordinator, as one line. It reads this on its next tz call.'),
    "the answer to a freeze gets lost": dict(sends=0, landed=1, toast='It is set to that now.', on=True, tile='Code freezeOnPush, merge, release and deploy nothing until this rule is off.', send='Send↵'),
    "a seat that may not steer is told so, and has nothing to press": dict(sends=0, landed=0, tiles=['DIV Code freezeOffNothing is frozen by rule. Your seat can’t change it on this fleet.', 'DIV AutonomousOffEvery question comes to you. Your seat can’t change it on this fleet.'], press=0, sel=False),
    "the Autonomous tile opens the dial": dict(sends=0, landed=0, at='agent coordinator', sel='dial'),
    "a message from the home shows at the press and settles in its place": dict(sends=1, landed=1, at=[['sending', 'Who has the ledger?', 'Sending to coordinator…']], box='', on=True, then=[['', 'Who has the ledger?', 'Sent to coordinator · no answer yetUndo']], seen=[['', 'Who has the ledger?', 'Sent to coordinator · seen, not passed on · no answer yet']], passed=[['', 'Who has the ledger?', 'Sent to coordinator · passed on to kai · no answer yet']], back=[['', 'Who has the ledger?', 'Sent to coordinator · passed on to kai · answered'], ['', 'coordinator answered', 'Kai is back.']]),
    "tags from the home are one line, also when they land": dict(sends=2, landed=2, says='Goes to nova and reed only, not to coordinator, as one line. ', at=[['sending', '@nova @reed sync up', 'Sending to nova…', 'Sending to reed…']], land=[['', '@nova @reed sync up', 'Sent to nova · no answer yetUndo', 'Sent to reed · no answer yetUndo']], then=[['', '@nova @reed sync up', 'Sent to nova · no answer yetUndo', 'Sent to reed · no answer yetUndo']], again=[['', '@nova @reed sync up', 'Sent to nova · no answer yetUndo', 'Sent to reed · no answer yetUndo']], hub=0),
    "one of several does not go from the home, and the rest joins its line": dict(sends=3, landed=2, at=[['failed', '@nova @reed go', 'Sent to nova', 'Not confirmed. Check Activity before trying again.']], says='Goes to reed only, not to coordinator, as one line. nova already has it. It is quiet, and reads this when it next runs.', then=[['', '@nova @reed go', 'Sent to nova · no answer yetUndo', 'Sent to reed · no answer yetUndo']], box=''),
    "Undo on the home takes back the message of its own line": dict(sends=2, landed=2, toast='Taken back from coordinator. Nobody had seen it.', left=['Two.']),
    "with no coordinator the home sends only to a tag": dict(sends=1, landed=1, says='No coordinator is running. Type @ and an agent’s name to send.', first=['Nothing was sent. No coordinator is running. Type @ and an agent’s name to send.', 0, 'Hello.'], tag='Goes to reed, as one line. It is quiet, and reads this when it next runs.', sent=['reed'], line=['', '@reed Hello.', 'Sent to reed · no answer yetUndo']),
    "a message from the home starts a coordinator that a driver starts, with a tag and without": dict(sends=2, landed=2, says='Goes to coordinator, as one line. It is not running, and this message starts it.', line=['', 'Who has the ledger?', 'Sent to coordinator · no answer yetUndo'], tag='Goes to coordinator, as one line. It is not running, and this message starts it.', sent=['coordinator'], asks=[True, True]),
    "a note does not turn into a question that starts the coordinator": dict(sends=2, landed=1, says='Goes to coordinator, as one line. It reads this on its next tz call.', first=0, box='Just a note.', now='Goes to coordinator, as one line. It is not running, and this message starts it.', sent=['coordinator'], ask=True),
    "a message to two says which of them it starts": dict(sends=0, landed=0, says='Goes to coordinator and reed, as one line. coordinator is not running, and this message starts it.'),
    "the relay behind tz watch is a program, and a message to it is not sent": dict(sends=0, landed=0, says='watch is a program and reads no messages. Take the tag out to send.', toast='Nothing was sent. watch is a program and reads no messages. Take the tag out to send.', own='watch is a program and reads no messages.'),
    "the coordinator comes back while the home waits with words in its box": dict(sends=1, landed=1, says='Goes to coordinator, as one line. It reads this on its next tz call.', first=['Who gets this has changed: it now goes to coordinator. Nothing was sent. Send it again if you mean it.', 0], sent=['coordinator']),
    "a long answer folds on the home and opens in place": dict(sends=1, landed=1, was='body clamp', now='body'),
    "old links and the arrow keys find their pages": dict(sends=0, landed=0, out={'#/': 'home', '': 'home', '#/now': 'now', '#/needs': 'now', '#/activity': 'activity', '#/agents': 'agents', '#/projects': 'projects', '#/a/kai': 'agent', '#/%': 'home', '#/nonsense': 'home'}, turns=['now', 'agents', 'activity', 'home'], left='activity'),
    "the home of an empty fleet": dict(sends=0, landed=0, h='Open your first agent in shop', joined='No questions for you', groups=['0 working', '0 quiet'], over='No coordinator is running. Type @ and an agent’s name to send.'),
    "who already has a message is known after other sends, on this page and on another": dict(sends=5, landed=4, back='Goes to reed only, not to kai. nova already has it. It is quiet, and reads this when it next runs.', still='Goes to reed only, not to kai. nova already has it. It is quiet, and reads this when it next runs.', got=[['@nova @reed go'], ['@nova @reed go']], box=''),
    "the page’s own agent is the one that does not go, twice": dict(sends=4, landed=2, one='Goes to kai. nova already has it. It is quiet and may need you to open its window.', two='Goes to kai. nova already has it. It is quiet and may need you to open its window.', got=[['@nova @kai go'], ['@nova @kai go']]),
    "a word is typed on the same line after one of several did not go": dict(sends=4, landed=3, says='Goes to nova and reed only, not to kai. nova already has the words that came back. ', first=['nova already has the words that came back. Nothing was sent. Send it again if you mean it.', 2], got=[['@nova @reed go', '@nova @reed go now'], ['@nova @reed go now']]),
    "a copy turns up in the log after a word was added to what came back": dict(sends=3, landed=3, toast='Your message to nova did go out.', says='Goes to nova and reed only, not to kai. nova already has the words that came back. ', first=['nova already has the words that came back. Nothing was sent. Send it again if you mean it.', 1], got=[['@nova @reed go', '@nova @reed go now'], ['@nova @reed go now']]),
    "a box that was emptied forgets who had what": dict(sends=3, landed=2, says='Goes to nova only, not to kai. It reads this on its next tz call.', first=['', 3]),
    "a picked tag leaves the caret where the next Enter sends": dict(sends=2, landed=2, r=['@nova look at this', 6, None, 0], list=None, got=[['@nova look at this', '@nova look again']]),
    "the caret leaves a name, and the list goes with it": dict(sends=0, landed=0, was=['@nova*'], now=None, box='hi @no', toast='@no is no agent here. Nothing was sent. Send it again to send those words to kai.'),
    "an agent joins under a tagged name while the box is closed and opened": dict(sends=1, landed=1, says='Goes to foo only, not to kai. It reads this on its next tz call.', first=['Who gets this has changed: it now goes to foo. Nothing was sent. Send it again if you mean it.', 0], got=[[], ['@foo hi there']]),
    "an agent joins under a tagged name while another page is opened": dict(sends=1, landed=1, says='Goes to foo only, not to kai. It reads this on its next tz call.', first=['Who gets this has changed: it now goes to foo. Nothing was sent. Send it again if you mean it.', 0], got=[[], ['@foo hi there']]),
    "an agent joins under a tagged name while a question is opened": dict(sends=1, landed=1, says='Goes to foo only, not to kai. It reads this on its next tz call.', first=['Who gets this has changed: it now goes to foo. Nothing was sent. Send it again if you mean it.', 0], got=[[], ['@foo hi there']]),
    "an agent joins under a tagged name while the message fails": dict(sends=2, landed=1, says='Goes to foo only, not to kai. It reads this on its next tz call.', first=['Who gets this has changed: it now goes to foo. Nothing was sent. Send it again if you mean it.', 1], got=[[], ['@foo hi']]),
    "what comes back and ends in a tag opens no list": dict(sends=2, landed=1, list=None, got=[['ping @nova']]),
    "eight tags are the most": dict(sends=0, landed=0, eight=8, nine=0),
    "an answer to a question on the same page does not forget who already has a message": dict(sends=4, landed=3, says='Goes to claude only, not to nova. reed already has it. It is quiet, and reads this when it next runs.', got=[['@reed @claude go'], ['@reed @claude go']]),
    "words that are cut and pasted back still know who has them": dict(sends=3, landed=2, says='Goes to reed only, not to kai. nova already has it. It is quiet, and reads this when it next runs.', first=['', 3], got=[['@nova @reed go'], ['@nova @reed go']]),
    "part of a message is back, and the box of its agent is opened on Agents": dict(sends=2, landed=2, box='@kai @nova go', says='kai already has this message. It is for nova. Send it from kai’s own page. Nothing was sent.', back='Goes to nova. kai already has it. It reads this on its next tz call.', got=[['@kai @nova go'], ['@kai @nova go']]),
    "a message fails while the box of its agent is open on Agents": dict(sends=1, landed=0, box='Hello.\nals', unread='What did not go is back in the box, in front of what you wrote since.'),
    "Undo of the part that went puts that agent back on the line": dict(sends=4, landed=3, was='Goes to reed. kai already has it. It is quiet, and reads this when it next runs.', toast='Taken back from kai. Nobody had seen it.', now='Goes to kai and reed. ', got=[['@kai @reed go'], ['@kai @reed go']]),
    "an unconfirmed copy lands late, although another send failed since": dict(sends=2, landed=0, toast='Your message to nova did go out.', box='', got=[['@nova go'], []]),
    "a copy lands late after the page said who has the words": dict(sends=4, landed=3, one=['nova already has the words that came back. Nothing was sent. Send it again if you mean it.', 2], two=['nova and reed already have the words that came back. Nothing was sent. Send it again if you mean it.', 2], sent=4, got=[['@nova @reed go', '@nova @reed go now'], ['@nova @reed go', '@nova @reed go now']]),
    "a copy lands late after an Enter that was held": dict(sends=1, landed=0, held=['@foo is no agent here. Nothing was sent. Send it again to send those words to kai.', 1], toast='Your message to kai did go out.', box='', got=[['@foo hi']]),
    "the name of a closed agent offers no other": dict(sends=0, landed=0, list=None, box='ask @nova', toast='Nothing was sent. nova has closed and reads nothing sent from here. Take the tag out to send.'),
    "an answer to the coordinator shows under its question, and does not wait for one": dict(sends=1, landed=1, asked=[['', 'coordinator asked', 'Rename the column?']], then=[['', 'coordinator asked', 'Rename the column?'], ['', 'Yes, rename it.', 'Answered coordinator']], seen=[['', 'coordinator asked', 'Rename the column?'], ['', 'Yes, rename it.', 'Answered coordinator · seen']]),
    "what the coordinator writes unasked shows on the home": dict(sends=0, landed=0, line=[['', 'coordinator wrote', 'The build is broken on main.']]),
    "two windows of one browser both keep what went out from the home": dict(sends=1, landed=1, later=['@nova first', '@reed second']),
    "a read leaves the home where it is, and follows the end only for who went there": dict(sends=0, landed=0, fits=0, nearly=0, bit=10, end=1500, up=200),
    "words with tags that came back into the box on Agents do not go to its agent, also when more is typed": dict(sends=2, landed=1, first=['It is for nova and reed. Send it from kai’s own page. Nothing was sent.', 2], box='@nova @reed go\nalso', over='Goes to nova and reed only, not to kai, as one line. nova already has the words that came back. ', got=[[], ['@nova @reed go'], []]),
    "a message that all have by now can be sent once more": dict(sends=6, landed=5, was='nova and reed already have it. ', first=['nova and reed already have it. Nothing was sent. Send it again if you mean it.', 4, 'Goes to nova and reed only, not to kai. '], got=[['@nova @reed status', '@nova @reed status now', '@nova @reed status'], ['@nova @reed status', '@nova @reed status now', '@nova @reed status']]),
    "two messages that went in part are both known": dict(sends=6, landed=4, says='Goes to reed only, not to kai. nova already has it. It is quiet, and reads this when it next runs.', then='Goes to reed only, not to kai. claude already has it. It is quiet, and reads this when it next runs.', got=[['@nova @reed one'], ['@claude @reed two'], ['@nova @reed one', '@claude @reed two']]),
    "cut, pasted with more, and the rest lands late": dict(sends=4, landed=3, says='Goes to nova and reed only, not to kai. ', first=['The box may still hold what already went out to reed. Take those words out. Nothing was sent. Send it again if you mean it.', 2]),
    "Undo while the rest is on its way": dict(sends=4, landed=3, toast='Taken back from nova. Nobody had seen it.', says='Goes to nova and reed only, not to kai. ', got=[['@nova @reed go'], ['@nova @reed go']]),
    "Undo of an older message with the same words": dict(sends=4, landed=3, toast='Taken back from nova. Nobody had seen it.', left=[['@nova @reed go']], says='Goes to reed only, not to kai. nova already has it. It is quiet, and reads this when it next runs.'),
    "what the box on Agents did not say is still said on the agent’s page": dict(sends=4, landed=3, there='It is for nova and reed. Send it from kai’s own page. Nothing was sent.', draft='It is for nova and reed. Send it from kai’s own page. Nothing was sent.', says='Goes to nova and reed only, not to kai. nova already has the words that came back. ', first=['nova already has the words that came back. Nothing was sent. Send it again if you mean it.', 2]),
    "two sends are unconfirmed, and the older one lands": dict(sends=3, landed=1, toast='Your message to nova did go out.', says='nova already has it. ', first=['nova already has it. Nothing was sent. Send it again if you mean it.', 3]),
    "a send from Agents lands while words come back in front of it": dict(sends=2, landed=1, box='One.', got=[['Two.']]),
    "words cut on one page and pasted on another go only to who lacks them": dict(sends=3, landed=2, says='Goes to reed only, not to claude. nova already has it. It is quiet, and reads this when it next runs.', got=[['@nova @reed go'], ['@nova @reed go']]),
    "the same words stand in two boxes, and one of them sends the rest": dict(sends=3, landed=2, there='Goes to reed only, not to claude. nova already has it. It is quiet, and reads this when it next runs.', box='@nova @reed go', back='nova and reed already have it. ', first=['nova and reed already have it. Nothing was sent. Send it again if you mean it.', 3], got=[['@nova @reed go'], ['@nova @reed go']]),
    "the rest is sent from the box on Agents, and the words still stand on the page": dict(sends=3, landed=2, there='Sent to kai. U takes it back until they see it.', back='nova and kai already have it. ', first=['nova and kai already have it. Nothing was sent. Send it again if you mean it.', 3], got=[['@nova @kai go'], ['@nova @kai go']]),
    "text that stays selected holds the page only for a while": dict(sends=0, landed=0, held=0, soon=0, then=1),
    "the coordinator’s page of a seat that may not steer": dict(sends=0, landed=0, press=['1Undo it', '1Undo it'], says=True, at='agent coordinator', over='Goes to coordinator, as one line. It reads this on its next tz call.'),
    "one message to two stays one line while the clock ticks": dict(sends=2, landed=2, then=[['', '@nova @reed sync up', 'Sent to nova · no answer yetUndo', 'Sent to reed · no answer yetUndo']]),
    "a question of the coordinator is answered from the home": dict(sends=1, landed=1, on=['Answer: Rename the column?', True, '', ['Answering', 'Rename the column?', 'Details']], then=[['', 'coordinator asked', 'Rename the column?'], ['', 'Yes, rename it.', 'Answered coordinator']], left=0, box='Half a thought', passed=['', 'Yes, rename it.', 'Answered coordinator · passed on to kai'], open=0),
    "a second passes": dict(sends=0, landed=0, still=0, grew=1, seen=True, rests=0, minute=1),
    # The five seconds in which an answer can be taken back, and the sidebar.
    "an answer waits five seconds, and U in that time puts it back": dict(
        sends=1, landed=1, toast='Your answer goes to nova in 5 seconds.UndoU', line=['waiting Keep both. | Goes to nova in 5 secondsUndo'], left=1, sent=0, back=['Not sent to nova. Your answer is back under its question.', 'Keep both.', True, 0, 0], last='Answered nova.', hid=0),
    "Undo on the notice takes back a Yes, which has no words": dict(
        sends=0, landed=0, toast='Your answer goes to nova in 5 seconds.UndoU', now='Not sent to nova.', title='Yes: publish it now', waits=0, row=True),
    "two answers wait side by side, and U takes back the last one only": dict(
        sends=1, landed=1, both=['waiting nova: Keep both.', 'waiting reed: Later.'], one=['waiting nova: Keep both.'], sent=['nova'], left=['Later.']),
    "U while another answer is being written leaves that one in the panel": dict(
        sends=0, landed=0, box='Lat', toast='Not sent to nova. Your answer is back under its question.', text='Keep both.'),
    "a message to the same agent goes after the answer that waits": dict(
        sends=2, landed=2, line=['waiting Keep both. | Goes to nova in 5 secondsUndo'], waits=0, order=['Keep both.', 'And hurry.']),
    "Undo on an agent’s page brings the box back to the question": dict(
        sends=0, landed=0, line=['waiting Keep both. | Goes to nova in 5 secondsUndo'], left=1, about='Answering: Keep both for one release, or switch now?', text='Keep both.', waits=0),
    "a closed tab sends the answers that wait, at once": dict(
        sends=2, landed=2, waits=0, state=0),
    "the question is withdrawn while its answer waits, and Undo keeps the words": dict(
        sends=0, landed=0, note='Not sent to reed. Nobody is waiting for this now. Copy your words if you need them.', text='Later.'),
    "an answer that waited does not go, and is back under its question": dict(
        sends=2, landed=1, note='Not confirmed. Check Activity before trying again.', text='Keep both.', last='Answered nova.', open=False),
    "the sidebar has who waits on you first, and Done as a count": dict(
        sends=0, landed=0, all=['need iris', 'need claude', 'need nova', 'need reed', 'work coordinator', 'done kai'], labels=['Needs you', 'Working1', 'Done1'], folded=True, open=True, back=['need kai']),
    "a card opens its agent with the box on that question": dict(
        sends=1, landed=1, at='agent reed', box='Answering: Rename the column?', card=True),
    "the list stays as it is while the pointer is in it": dict(
        sends=0, landed=0, held=True, turned=['nav agent turned | Needs you', 'nav agent turned | Needs you'], then=['need iris', 'need claude', 'need nova', 'need reed']),
    "a press in the list is not lost when the page draws again": dict(
        sends=0, landed=0, same=True),
    "a note that may need you is said in the sidebar": dict(
        sends=0, landed=0, more='1 note may need you', opens=True),
    "home says what it knows and no more": dict(
        sends=0, landed=0, some='6 things need your call\xa0›', notes='1 note may need you\xa0›', opens=True, list='1 note may need you', none='No questions for you', more='Read the latest reports', home='No questions for you'),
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
            self.server.world.driven = lambda: False
            self.server.world.hosts, self.server.world.cached = d.sessions(), None
            self.server.say = d.say
        elif op == "kai":
            d.note("kai", "handback/demo-export-tests", "Export tests are done. Demo record.", 0)
            d.close("kai")
        elif op == "next":
            who, n = arg.split()
            d.note(who, "handback/price", f"Done. Next: Ada picks price {n}. Demo record.", 0)
        elif op == "says":
            who, text = arg.split(" ", 1)
            d.note(who, f"handback/{who}-says", text.replace("|", "\n"), 0)
        elif op == "half":  # the daemon takes the first message and refuses the next, once
            say = self.server.say

            def half(calls: list) -> list:
                self.server.say = say
                return [*say(calls[:1]), *(dict(refused="no") for _ in calls[1:])]
            self.server.say = half
        elif op == "unfiled":
            self.server.say = lambda calls: [dict(refused="no")] if calls[0][0] == "publish" else d.say(calls)
        elif op == "mine":  # the person's own seat holds a file, and an agent claims it after
            d.grant(d.ME, "src/mine.py", 0)
            d.grant("kai", "src/mine.py", 0)
        elif op == "shut":
            d.close(arg)
        elif op == "join":
            d.join(arg, "claude")
        elif op == "driver":  # the server saw a driver on this computer that starts the coordinator
            self.server.world.driven, self.server.world.cached = (lambda: True), None
        elif op == "host":  # what tz host says now: one session. A prompt began so many seconds ago, and with 0 nobody saw it begin
            ago, seat, state, note = [*arg.split(" ", 3), "", "", ""][:4]
            rows = [dict(seat=seat, state=state, note=note, attach=f"tz host open {seat} --fleet {d.FLEET}")] if seat else []
            h, now, rev = Hosts(lambda: rows), time.time(), self.server.world.hosts.rev
            for back in range(int(ago) + 60 if int(ago) else 0, -1, -30):
                h.take(rows if back <= int(ago) else [], now - back)
            h.rev += rev + 1
            self.server.world.hosts = h
        elif op == "plan":  # a quiet seat's words changed, so what the page asks about it did too
            d.note("kai", "status/kai", "Writing import tests now. Demo record.", 1500)
        elif op == "ask":
            self.asked[arg + "2" * (arg in self.asked)] = d.msg(arg, d.ME, "Rename the column?", ask=True)
        elif op == "wants":
            d.msg("nova", d.ME, with_fields("Publish 2.7 to everyone?", arg, "publish it now", "revert it" if arg == "push" else None), ask=True)
        elif op == "dial":  # the person sets it in another window
            self.server.say([("publish", dict(key="rule/autonomy", claim=dict(kind="decision", priority="standing", body=f"level: {arg}")))])
        elif op == "freeze":  # the person sets it in another window
            self.server.say([("publish", dict(key="rule/code-freeze", claim=dict(kind="decision", priority="standing", body=f"{arg}: Set elsewhere.")))])
        elif op == "nosteer":  # as on a fleet where the page's seat is no captain
            d.path.write_bytes(d.path.read_bytes().replace(b'"captains":["ada"]', b'"captains":[     ]', 1))
            self.server.world.reset()
        elif op in ("read", "pass"):  # the coordinator reads the person's newest message, or sends it on to another agent
            mid = next(m["id"] for m in reversed(self.server.world.state.messages.messages.values()) if m["from"] == d.ME and m["to"] == "coordinator")
            if op == "read":
                d.read("coordinator", mid)
            else:
                d.msg("coordinator", arg, "From ada. Please take this.", re=mid)
        elif op == "auto":
            d.settle(arg, "Name the column total?", "choice", "name it total", "name it back")
        elif op == "stage":
            d.note("nova", "ask/ada/nova-1", f"Approve Stage {arg} of the Ledger pilot? Demo record.", 0)
        elif op == "settle":  # the coordinator answers the person's question
            ask = next(m for m in reversed(self.server.world.state.messages.messages.values()) if m["from"] == d.ME and m["to"] == "coordinator")
            d.msg("coordinator", d.ME, "Kai is back.", re=ask["id"])
        elif op == "tell":  # the coordinator writes to the person unasked
            d.msg("coordinator", d.ME, arg.replace("|", "\n"))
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
             lambda: d.note("nova", "contract/demo-ledger-rows", f"Rows carry currency, take {n}. Demo record.", 0),
             lambda: d.settle(who, f"Name column {n % 3}?", "choice", f"name it total {n}", "name it back"), lambda: self.change(d, "dial " + ("ask", "autopilot")[n % 2])][n // 4 % 7]()

    def test_a_send_is_always_what_the_panel_showed(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not on PATH")
        with make(0, demo=True) as s:
            self.server = s
            t = threading.Thread(target=s.serve_forever, daemon=True)
            t.start()
            p = subprocess.Popen([node, str(Path(__file__).with_name("keys.mjs")), "http://" + s.addr, str(self.static), *self.seeds],
                                 env=os.environ | {"FLEET_KEY": s.door.key}, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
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

# Fleet page

`tz fleet` opens your fleet as a page in your browser. It opens on the state of the fleet, your switches and one conversation with the coordinator, and shows how much needs you.

```sh
tz fleet --demo     # a made-up fleet to look around in
tz fleet            # your fleet
tz fleet --stop     # stop the page that runs in the background
```

The first `tz init` or `tz join` you run in a terminal opens this page by itself and leaves it running in the background. `tz fleet` then opens the same page again and gives your prompt back. With no page running, `tz fleet` serves it until you press Ctrl-C. When its output is not a terminal, as when an agent or a script runs it, nobody can press Ctrl-C, so it starts the page in the background, prints the link and returns. `tz fleet --port N`, `--demo` and `--ask` always serve until stopped, and so does `--me` when an agent gives it, so an agent runs them in the background.

The page runs on your computer and listens on loopback only. It reads the fleet log. It sends and sets only what you pressed for, after it showed who gets it or the exact text.

The page has a key, and it shows the fleet and takes a message only from a browser that has it. The link that `tz fleet` opens or prints ends in a code. The first browser to open that link within ten minutes gets the key and keeps it, so a reload and a second tab work. The link then lets nobody else in. For another browser, run `tz fleet` again: it prints a new link each time.

The key ends when the page stops, and the next page has another address. So a bookmark or a tab from before does not come back: run `tz fleet`, which opens the page that runs or starts one. The background page stops after 8 hours with nobody looking, with `tz stop`, and when you run `tz fleet` after an upgrade, which starts a new one. Your theme and what you sent from the home stay.

## The page

The page opens on **Home**. From top to bottom it has:

- **What needs you**, as one line with the number: `3 things need your call`. It is a link to the list, [Needs you](#needs-you). With no question but a report that may hold one, it says `2 notes may need you` and opens those. With neither it says `No questions for you`: the page knows only what the records say, so it never says that nothing needs you. The number is also beside **Home** in the sidebar on every page.
- **Two switches**, [Code freeze](#code-freeze) and **Autonomous**. Each says whether it is on and what that means now. Point at one to see who set it, or when. Autonomous opens the setting on the coordinator's page: see [Autopilot](#autopilot).
- **The fleet**, one square for each agent, under the number that are working, quiet and idle. Idle is everyone else, such as agents that closed and programs, and folds until you click it. A square in orange waits on you, or has sat [at a prompt](#sessions-that-tz-host-keeps) for two minutes, and shows also when its group is folded. The line under the squares counts the two apart, and an agent that does both counts once, as waiting on you. Point at a square for the name and the plan, click it for the agent's page. Beside them is the number of questions between agents from the last week that have no answer, with the three agents that owe the most of them.
- **Your conversation with the coordinator**: the last six messages, with a button for earlier ones, and the box. It has what you and the coordinator wrote to each other in the last week, up to 60 messages, what you sent others from here with a tag, and their answers to that. An answer names the message it answers, and a long one folds. Bold, code, headings and lists show as such. A question of the coordinator that is still open has **Answer** under it: the box then answers that question, and Escape brings back your message.

Each message there says how it fared, only as far as the log shows it: **Sent to coordinator**, then **passed on to kai** when the coordinator sent kai a message that answers yours by its address (`--re`). It says the same for a role, a `#board` or a task. Or **seen, not passed on** when it read yours and did neither that nor answer. Then **no answer yet** or **answered**. A coordinator that told an agent in other words shows as not passed on, since the log does not link the two. A message to several agents is one line that says so for each. Which tagged messages you sent from Home is kept on this computer, so they show in any browser you open the page in.

The box writes to the coordinator, and works as on an agent's page. Type `@` and a name to write to an agent instead: with a tag the coordinator does not get it, and the line over the box says so. When no coordinator is running and a driver on this computer would start one (`tz wake-driver --fresh coordinator`), your message goes as a question, which starts it, and the line over the box says so. With no such driver, or when it has used its starts for today, the box says that no coordinator is running and sends only to a tag. `@watch` is refused: that seat is the relay behind `tz watch`, a program that reads no messages. Before the first agent joins, Home shows how to open one.

The sidebar has **Find an agent**, **Home**, **Activity**, and under them every agent once, by who has to act:

- **Needs you**: one card for each agent that waits on you, the longest wait first. It shows what the agent asked first, how long ago, and how many more there are. Click it, and the agent's page opens with the box on that question. An agent that has sat [at a prompt](#sessions-that-tz-host-keeps) for two minutes has a card too, though the number beside Home leaves it out. Under the cards is a link to the notes that [may need you](#needs-you) but do not say so plainly.
- **Working**: in the order they started, so an agent keeps its place while it works.
- **Quiet**: not at work, and nothing says that it is finished.
- **Done**: closed, or its last report is a handback and it holds no file and no task. It folds to a number. An agent that acts again leaves it by itself.

With no cards the sidebar says nothing about whether something waits on you: an agent can wait in a report that never names you. Programs, such as a wake driver, are left out here. Home and **Find an agent** have them.

While your pointer is in the list nobody changes place. An agent that starts to need you meanwhile gets an orange line where it stands, and moves up when the pointer leaves.

**Find an agent** (`/`, except on Home and an agent's page) shows only the agents that match what you type. Enter opens the agent of that name, else the first whose name starts so, else the first match.

The page shows what is new within a second or two. While text on it is selected it waits up to 20 seconds, so you can copy, and a page in a hidden tab catches up when you come back to it.

An agent leaves the page after a quiet day, unless it holds a file or a task, asks you something, waits for you to drive it, or got a message from you here in the last day. One whose session `tz host` keeps open stays until that session closes. When `tz host` can't tell any more, the agent stays if its session was open when last known, until the page's server starts again.

An agent's page is a conversation. At the top are its name, its coding tool, its model and what it is doing. The tool and the model are what the agent's session told tz. Where tz was told neither, the page leaves them out. Then comes what you and it wrote to each other in the last week and its reports, oldest first, with how each message of yours landed. What waits on you sits at the end. Under it is one box that is always there. It writes to that agent, or answers the question you chose, and it says which. **Details** folds away its last two hours, its files, its seat, its session if `tz host` keeps it, and its threads. The notes tz sends beside a report are left out, since the report itself is there.

**Waiting for you to drive** means that an agent has been quiet for 15 minutes, has not read a question that is 15 minutes old, and nothing on this computer listens for its mail. A Cursor agent is often in this state, since only you can wake it. Open its window and send it any message, or ask the coordinator to resume its work. Unread notes alone do not count. The state lasts at most seven days. The log does not say which computer an agent is on, so an agent on another computer can show this too. A page that shows a fleet from another computer leaves it out.

**Activity** has the summary, what you sent, new reports and what tz did. It links to **Timeline**, every agent on a two-hour line, and to **Projects**, which lists each project. A project's page has its threads. The arrow keys go through Home, Needs you, Timeline and Activity.

On a window narrower than 1,200 pixels the panel is a sheet over the page, except on Home and an agent's page, where the box stays at the bottom: from the right, and on a phone from the bottom. It opens when you choose a line. Closing it, Escape or a send puts you back on the line you were on.

The list of what needs you is at `#/needs`, and old links to `#/now` open it. Old links to `/view`, `/view#agents` and `/view#activity` open the same places here.

### Sessions that tz host keeps

For an agent that `tz host` on this computer keeps, the page also shows what its session is doing. An agent that `tz host` does not list shows nothing extra.

- **Waiting at a prompt**: its coding tool asks something in its terminal, and only a person can answer. The agent's row and page say so. It is not in the number of things that need your call, since many prompts clear by themselves. After two minutes its square turns orange. The time shown counts from when the page first saw the prompt. When it was already there at the first look, or after a gap, the square is orange at once and no time is shown.
- **Working**: the agent counts as working, also when it has written nothing to the log for a while. For this one and the one above, **Waiting for you to drive** is left out, since that is only a guess from the log.
- **Needs a look**: a note from `tz host`, such as a wake it holds back, as it wrote it.

The page says nothing more on its face for a session that is idle or closed, or when `tz host` can't tell. **Details** on the agent's page has the state in full, with the command that opens the session and a button to copy it. Can't tell never means closed. A Codex session says it when no Codex app-server answers where this page looks (`CODEX_HOME`), though `tz host` calls it closed: it may run under another home.

The page only looks. It never opens, closes, wakes or types into a session. It asks the coding tools beside its other work, about every 15 seconds and only while the page is open, so a slow answer does not hold the page up. When you come back to a tab after two minutes or more, the states say can't tell until the next look is in, a few seconds as a rule. When looking fails, the page is as it is without `tz host`. A page that shows a fleet from another computer leaves all of this out, and `tz host`'s remark that an agent still owes answers shows only in `tz host`.

## Needs you

There is one list, behind the line at the top of Home. Under it are what you sent and how it landed, who is working, your requests, and what tz handled without you. A thing that two places name, such as a question and the record of that question, is one row.

| Row | When | Buttons |
|---|---|---|
| Asked you | A seat's ask to you has no answer. The same question from two seats, word for word, is one row. An `ask/`, `needs/` or `request/` record addressed to you counts too | Yes when it suggests something, then Answer or Answer both |
| Stopped | A thread's seat closed, its wake failed, its reply names no request, or two hours passed with no answer | Open it |
| Your turn | A handback says you act next. Read from its text | Yes when it suggests something, then Answer |
| You hold it | An agent goes after you on a file that your own seat holds | Open it |
| Quiet | A seat holds files or a task and has not acted in 15 minutes | Ask coordinator to resume, or Ask `<seat>` |
| Missed | A `change/` or `contract/` about a file a seat holds landed after its last act | Sync `<seat>` |
| Names you | A recent report says it waits on you. A guess from its words, so it is under **Not clear yet** | Ask for a plain question |
| May need you | A `handback/`, `plan/`, `proposal/`, `finding/`, `note/` or `spec/` of the last seven days says in passing that it waits on you, now or after another step, or on a yes without saying whose. A guess from its words, under **Not clear yet** | Ask for a plain question |
| Replied | A thread got a reply you have not verified | Open it |

Asked you and Your turn lead with what you have to do, in plain words, and a tag: **Decide**, **Say go**, **Read** or **Do by hand**. The line under it says how many minutes when the agent did, then what waits on you, or who asks. The panel shows the title, what waits or the agent's own sentence, what it suggests and the choices. **Details** has the rest: the full text, the record's name, the exact text of what tz will send, and the latest report of the agent that asks.

An agent gives the title and what waits itself: `tz ask --title "Is the price page ready to show people?" --waits "The launch note"`, or the same lines as the last block of a handback, in this order: `title:`, `kind:`, `recommend:`, `undo:`, `waits:`. Without a title the page uses the step after `Next: Ada`, or the one question an ask holds. It never makes a meaning up. A path, a command, a commit, an agent's name, more than 14 words or a step like "reads it" or "says go" is not plain.

A handback that the page cannot make plain, one that holds several questions, a report that only names you, and one that waits on a yes in passing (`a push needs Ada's word`, `then reed asks Ada`, `not yet approved`, `Next: the owner merges`) fold under **Not clear yet**. A yes already given (`on Ada's yes`) and a wait for an agent do not count, and the page can miss other wordings. The last kind leaves as a handback row does: replaced, answered, handled, merged, or with **Catch up**. No count includes them. **Ask for a plain question** tells the seat that wrote it, or `coordinator` when that seat has closed, to ask you one question at a time in plain words, or to take your name off. A question sent with `tz ask` never folds: with no plain title it shows its whole text.

Reports whose whole step is to lift the same freeze or hold, in the same words, are one row with a count. One answer goes to each seat that wrote one, and is filed as one decision that cites them all. Nothing else is joined: two merges are two decisions, and so are "lift the site freeze" and "lift the freeze". A report with a suggestion of its own, with an aside in brackets, or with a next step or another sentence after it, stays its own row. A report you answered in the last day is not asked again when another one joins, also when your answer went out and could not be filed.

Quiet and Missed are nudges to an agent, not decisions. They fold under **Can wait**, and no count includes them. An agent you owe a decision says **Waits on you** wherever it is listed.

Who goes first on a file is not a question for you. When two seats hold one file in one checkout, the seat that held it first goes first, and tz tells the later one when it claims or edits. A seat that claimed the folder before it claimed the file counts from the folder. The page shows an order only for a file that both seats claimed by name: when one holds just the folder, tz still tells the other to wait, and the page does not show it. When it does not wait on you, the later seat's line says **After** and the first seat's name. Its panel says **Goes after** and **Goes first** with the file. When the two are in two checkouts of one repository, the page names no order: the line says **Same file, other checkout** and the panel says **Also edited by**.

The one case that is yours: an agent goes after a file that you hold yourself. That is a row, **You hold it**, because only you can run `tz done` on it.

Every row but Quiet also has **Set aside**, which hides it on this computer and sends nothing. It shows on the line you chose or point at, and in the panel. A row with nothing to send has **Open** as its main button.

A question can say what kind of yes it wants (`tz ask --kind release --recommend "publish it now" --undo "yank it"`). The row then names the kind, the panel shows what it suggests and how to undo it, and **Yes** answers with `Yes: ` and those words. Yes has its own key, `Y`, so `1` always means Answer.

**Answer** on Your turn does two things. The panel says so in one line, and Details shows the exact text of both before the press. It sends your words to the seat that wrote the handback, with the handback's name in front. It also files the same words as your decision, `proposal/<your name>-<handback>-<n>`, which cites the handback, so the row leaves for everyone and later seats can find what you said. An answer to a question that is only a record works the same way: the words go to the seat that wrote it, with the record's name in front, and are filed as your decision. When that seat has closed, the row says so and the words go to `coordinator` as a recorded question instead. If your words went out and the record could not be filed, the page says so and does not send them again. A filed answer cannot be taken back once its five seconds are over: send a correction. Words you typed for a handback that was replaced since come back with a note that says so. The page refuses text that looks like a password or a key.

**Your turn** reads the text, so agents should write it one way: `Next: Ada merges #12`, with your name as a name. `Next actor:`, `Who acts next:` and `Ada acts next` work too, and so do a bullet, bold or `@ada`. So do `Waiting on Ada:`, `Open for Ada:`, `Left for Ada:` and `Needs Ada:`, with the colon and what for. "Next: reed reviews, then Ada merges" is reed's turn, and "Ada can try it" is an offer, so neither makes a row. The row leaves when the handback is replaced or withdrawn, when a later `proposal/<you>-*` cites it, when a later `handled/` record cites it, when tz saw every pull request it names merge (it must say `owner/repo#12` once, and can say `#12` after that). tz sees a merge in two ways: a watch on the pull request fired, or the push log found it on GitHub (`tz find out --about owner/repo#12`). The push log writes that record at its next check and only for a merge that is still the branch's tip then, so of two merges between checks the first keeps its row until you handle it. A report's own word that they merged does not take it away, since "#12 merged as a1b2c3d" can be a local merge, another repository's number or a plan: replace the report without its `Next:` line, or file a `handled/` record that cites it. It also leaves when you press **Catch up**, or after seven days. A question sent with `tz ask` stays until you answer it, so it is the better way to ask.

Buttons name seats. Work that may need a new owner goes to the fixed seat `coordinator`. A quiet seat is unknown, not gone: it may sit in `tz wait --mail` and make no call, so it keeps its work until it answers or closes. **Ask coordinator to resume** sends the coordinator a recorded question, as `tz ask` does: it stays open as `ask/coordinator/<you>-<n>` until answered, and asks the coordinator to check with the quiet seat first. If the coordinator seat is closed, a configured `tz wake-driver --fresh coordinator` may start one for it. While that driver runs on this computer and has not reached its cap for the day, the page says **the coordinator starts when it is asked** where it would say **no coordinator is running**, and the coordinator's own page says the same. The page goes by the lock the driver holds while it runs, so it does not see a driver on another computer. Nothing moves work on its own. A question that was asked today and has no answer yet is not offered again. When only part of a choice went out, the row stays and offers the rest of that choice.

Every send shows first who gets it and what it says. Text that tz wrote is shown in full. When your own words go out, the box has them, one line above it says who gets them, and Details has what tz adds, that seat's state and the cost. Picking a choice opens a copy of that row, and nothing on the page changes the copy. Enter sends it and Escape closes it. A choice with no box, such as **Yes**, takes Enter twice: the first says who gets it, and any other key, a click or four seconds takes that back. So "not yet" typed on the page never sends the Yes its `y` picked. Turning autopilot off takes one. The row's id seals its recipients and text, so if the row changed meanwhile the server refuses: nothing goes out, your words stay, the panel shows the new version, and the next press only goes on. One send goes out at a time, and until a message lands nothing in it can be edited. A held key sends nothing. What you type stays with its question until the server takes those exact words, or you reload the page. When the line you chose leaves, nothing is chosen until you choose again. Nothing wakes anyone and nothing costs money. A note goes from your seat as a notice, which never answers an ask that seat owes you. Only Answer closes an ask. `U` takes a message back while nobody has seen it, and taking back a question closes its record.

**An answer waits five seconds before it goes**, since it closes the question and cannot be taken back after that. The question leaves the list at the press, the answer shows as a dashed line with **Undo**, and so does the notice at the bottom. **Undo**, or `U` with no sent line chosen, stops it: nothing was sent, and your words are back under the question. With several waiting, `U` stops the last one. You can go on meanwhile, and each answer has its own five seconds. Three things send it sooner: a message to the same agent, which goes after it, going to another tab, and closing or reloading the page. An answer is every choice that closes a question, so **Yes** waits too. Messages, **Set aside** and the switches do not wait. When an answer does not go, its question is back with the reason.

Sent rows track each recipient from the log alone: **Sent**, or **Queued** while a question is open, **Seen** (its tz call read it), **Replied** (it answered this message) and **Acted** (a later record of its cites this message, the only green). Other work by that seat does not count. Handled rows are `handled/` records the daemon wrote, like an ask it closed, and seats it closed. The page keeps which message each row sent in `page.json`.

On an agent's page the same rules hold, and a copy is always open. Choosing a question makes the box answer it, and closing or sending it brings back the message to that agent. What you typed is kept for each agent and each question. An agent's row changes as it works, and a message to it goes on to the new row, since the agent and the words are the same. When a draft from before comes back into the box by itself, the next Enter or Send only goes to it. If the agent has closed, the box says so and sends nothing.

Your own words on an agent's page do not wait for the server. At the press they are in the conversation as a dashed line marked **Sending to kai…**, the box is empty and keeps the keys, and you can write the next message. When it lands, only that line changes, to **Sent to kai**. There is no notice and the page is not drawn again. **Undo** and how the message landed come with the page's next read. For a message that went to other agents by their tags, they are on those agents' pages. Messages pressed one after the other go out one at a time, in the order you pressed them. If one does not go, its line says why in red and the words are back in the box, in front of what you typed since. A message pressed after it to the same agent comes back with it. When they join words you typed since, the next Enter sends nothing and says so, also after more typing, and the one after sends, unless it has something else to say first, such as that an agent already has some of the words. When they come back alone into a box that did not have the keys, the same holds until you click or type in it. If the page then finds that a message it called unconfirmed did go out, it takes those words out of the box and says so, so they are not sent a second time. It finds them only as whole lines, the way they came back, and a line you wrote yourself with the same words counts as them. If you edited them or wrote inside their lines since, it cannot find them: they stay in the box, and the next Enter in that box sends nothing and says the box may still hold what went out, or for a message with tags which agents already have it, also when you were on another page meanwhile. An answer that does not go is back under its question. A message tz wrote, such as **Sync**, and every message from another page still wait for the server and say **Sent to kai** in a notice.

In that box, `@` names who gets the message. Type `@` and the open agents are offered, each with its tool, its model and when it last did something. Those at work come first, and those whose connection ended come last. Type on to find one by name, tool or model, as in `@opus`: the arrows move, Enter or Tab picks, Escape closes the list. The line over the box says who gets it. It changes as you type, and also when an agent comes or goes. If it names someone else than when you last typed, the next Enter sends nothing and says who gets it now, and the one after sends. That holds too when you closed the box or left the page in between. One tag means only that agent gets it, and the agent whose page it is gets it only when you tag that one too. With several tags each agent gets the same words, tags and all, the line names them all, and the conversation shows one line with how each went. An `@` right after a letter, a digit, another `@` or one of `_ . / \ - =`, as in an address or a path, starts no tag, and a name that runs on into a letter, a `/`, a `\` or another `@`, as in `@nova/ui`, is none either. A name that matches no agent is never a tag: the line says it goes as plain words, though not while the list still offers agents for it, the first Enter sends nothing and says so, and the next sends it to whom the line names. A tag for an agent that has closed, or for the seat of a program that starts agents (a name ending in `-driver`), stops the send until you take the tag out, and so do tags for more than eight agents. If one of several does not go, the words come back, the line says who already has it, and the next send goes only to the rest. The page keeps who has each such message until the rest have it too or you reload the page, also when you send something else in between, or cut the words and paste them back, there or on another agent's page. If the rest got it after all while the words were cut or changed, the first Enter on those words says all have it and sends nothing, and the next sends them once more. Undo takes that agent off the list. The box of that agent on the Agents page does not send such a message, also not when you add to it: it says to send it from the agent's own page, unless that agent is the only one who still lacks it. If you change the words, it is a new message to all it names: the line says who already has the words that came back, and the first Enter says so again and sends nothing. Those program seats and your own seat are not offered. A tag in an answer to a question is plain words.

An agent's own row offers **Write**, a message in your words that it reads on its next tz call, then **Sync** and, when it has been quiet for 15 minutes, **Ask coordinator to resume**. An answer that went out cannot be taken back, because it closed the question: send a correction instead. Keys: `←` `→` change page, `J` `K` move, `1` `2` pick, Enter send or open (twice for a choice with no box), Escape close, `U` undo the answer that still waits, or the sent line you chose (on a small window that does not show it, the first press shows it), `Y` yes, `W` write, `S` sync, `H` ask coordinator to resume, `A` timeline, `/` find an agent, `T` theme, `?` list the keys. Home and an agent's page have fewer keys, so words typed before the box has the focus go nowhere: `W` and Enter go to the box from any line, a click or Tab chooses a line, a number picks what the chosen line offers, `U` takes a message back, and Escape, the arrows and `?` work as elsewhere. Enter there never writes to another agent.

## Code freeze

The switch on Home is one record, `rule/code-freeze`, which `tz brief` shows to every agent. Click it to see what will be written, then **Set it**. On writes `on: Push, merge, release and deploy nothing until this rule is off.` Off writes `off`. It takes a click on **Set it**, or Tab to it and Enter: Enter alone sets nothing, so typed words cannot do it. When someone else set or cleared it first, nothing is written and the page shows what holds now. Agents read it at their next tz call. It is a rule that agents follow, not a lock.

Only a seat that may steer the fleet, or that `rule/switches` names, can write these two records: see [operations.md](operations.md#rule-switches). When yours may not, both switches and the setting on the coordinator's page show their state and say `Your seat can’t change it on this fleet.`, with nothing to press. On a fleet that runs on another computer, the page says so too until your seat has written something there, since it does not know before then.

## Autopilot

This setting says what agents may settle without you. It is off until you set it, and it sits at the top of the coordinator's page, also when no coordinator has joined. The **Autonomous** switch on Home opens it. While it is on, Needs you says so and has **Turn it off**.

| Setting | An agent takes the option it recommends for |
|---|---|
| Ask me | Nothing. Every question comes to you |
| Review | A step on this computer (`--kind local`) that it says how to undo |
| Autopilot | Those steps, and choices between options (`--kind choice`) |

The three settings always show in that order, with `1`, `2` and `3` as their keys, and the one that holds says **now**. So a key never means another setting once the dial is set. Picking the one that holds changes nothing. **Autopilot** then asks how long: 4 hours, which is picked to start with, 12 hours or no end. A click picks a length and no key does, so a number on this line always means a setting.

Push, merge, deploy, release, spending, keys, accounts, public posts, emptying `.trash` and the setting itself always wait for you. This is a rule that agents follow, not a lock. Each coding tool still asks for its own permissions.

The setting is one record, `rule/autonomy`, which the page writes from your seat and shows before you press. When agents call you by another name, the record carries it as `names:`. Only a setting that you wrote counts for you, from your seat or under that name. A record written under that name answers only questions sent to that name, and one written from a seat other than your computer login answers only its own: the page says which name is left out. If the page only suggests a name for you and that name wrote the record, the page shows it as on, so you can turn it off. If another seat wrote the record, the page says so and shows Off. When its time runs out, when the record is missing or when tz cannot read it, every question comes to you. On the Autopilot line a number picks a setting, and turning it on takes a click on **Set it**, or Tab to it and Enter, so typed words cannot do it. That is why **Set it** shows no Enter key there. Turning it off takes one Enter.

`tz ask` applies the setting: see The dial in [operations.md](operations.md). It files each answer as `proposal/auto-<seat>-<n>` and sends you nothing. The last week of them is listed under **Answered without you**, with the option taken as its title, the question and how to undo it. Needs you counts the ones since your last Catch up. One that no setting of yours allowed says so. One that its agent withdrew or wrote over stays listed as tz first filed it, since the step was taken. The page lists the newest 60 and counts them all.

**Undo it** changes nothing itself. It tells the agent to undo that step, or tells `coordinator` when the agent has closed, and files `proposal/<your name>-undo-auto-<seat>-<n>-<log number>`. When the answer just before or after it under the same setting is undone too, the same press also turns autopilot off, and the panel shows that first.

## Model

```
you ──── coordinator ──┬── thread ── agent
          (an agent)   ├── thread ── agent
                       └── thread ── agent
```

- A **project** is a name, a goal and its threads.
- A **thread** is one request to one agent, with its replies and follow-ups.
- The **coordinator** is the agent the page sends as. You talk to the coordinator. It talks to the agents.

No agent coordinates until it offers. It runs this from its own session, with its own seat name in place of `nova`:

```sh
tz put page/coordinator/nova yes --notify none
```

The offer counts only when it is written under that seat's own name. tz trusts the seat name a local session gives, here as everywhere. `no` takes the offer back, and the threads that seat sent stay readable.

Whoever started a project keeps it until you switch on the Hand off page. A project you made or wrote to first is yours, and your requests go out in your name. A seat that offers later cannot take a project, by offering or by sending to it. A closed seat does not coordinate. Its old threads stay readable.

## Requests

A request is one task. Its row under Needs you shows the latest question or result and one action for you. A question in a request is in Needs you instead. Set it aside there and the request is back under In progress.

| Group | When | Action |
|---|---|---|
| Ready to review | It finished and you have not reviewed that result, or an input changed since | Review or Compare |
| In progress | A worker holds it | Open |
| Available | Nobody holds it yet | Open |

Open a request to see the goal, the question for you, its result, its inputs and its history: offer, takes with their attempt, checkpoints, handoffs and linked messages. **New request** runs `tz offer` as you, for anyone or one seat. **Answer** runs `tz send <asker> --re <question> --task <task>` as you. The answer goes to the asker only. **Mark reviewed** names the exact result rev and is stored on this computer only. A newer result needs its own review.

An agent links a message to a request with `tz send <seat> --task tz://<fleet>/task/<id>` or `tz ask <seat> --task ...`. Replies with `--re` join the thread. Nothing is inferred from titles or times.

## Threads from an agent

A coordinator can open a thread from its own session. The page shows it when the key and the first line match this form. Run it as the coordinator, here `nova` asking `iris` in project `Ledger`:

```sh
tid=$(openssl rand -hex 8)
tz send iris - --ask --wake --key "brief:Ledger:$tid:$tid" <<'EOF'
[Fleet/Ledger/Check the gates] Check the timing gates. Offline only.
Reply with evidence or a blocker using tz send nova --re <this message address>.
EOF
```

- The project is one word, up to 24 letters, numbers, dashes or underscores. It starts with a letter.
- The title is up to 68 letters, numbers and simple punctuation.
- To follow up, send to the same agent with the same project, title and `$tid`, and a new 16-character id at the end of the key.
- The sender must have offered to coordinate. A project it writes to first is its own.
- The agent answers with `tz send nova --re <address>`. Only that marks the thread Replied.

## States

A thread moves through four steps. Each one needs its own proof.

| State | What proves it |
|---|---|
| Queued | The request is in the fleet log |
| Read | The agent's session fetched it |
| Replied | A reply that names this request with `--re` |
| Verified | You checked the latest reply and marked it |

A read is not a resume. A wake driver that ran is not a resume either. Only a reply that names the request counts as an answer.

Three more states cover failure. **Seat closed** means the seat closed before it answered. Unread mail waits for it if it comes back, but nothing wakes it. **Unmatched** means a message came back that names no request. **Cancelled** means the request was withdrawn.

A thread with no answer after two hours shows under Needs you.

## Wakes

If a seat runs a wake driver, the page shows what the driver's records say.

| Line | Record |
|---|---|
| A wake driver took it | `worker.offer` |
| Its command ran | `worker.landed` |
| Its command failed, try 2 of 3 | `worker.release` |
| Resume failed 3 times | three `worker.release` in a row |
| Driver lost | `worker.lost` |

After a reply, an open offer means the agent is still working. When the offer lands, the turn is finished.

## Summaries

An agent writes the summary. The page never does. Copy the request from the page and paste it into the coordinator's session. It stores JSON under its own key, here project `ledger` and seat `nova`:

```sh
tz put summary/ledger/nova --file summary.json --notify none
```

Each line can cite a record. A cited line opens that record. A line with no cite is marked "no source".

## Local

These stay in `page.json` beside the fleet log and never reach the fleet: the other name agents call you, goals, who coordinates each project, what you verified, what you set aside, and where you caught up to.

## Flags

| Flag | What it does |
|---|---|
| `--demo` | Open a made-up fleet |
| `--me NAME` | The seat you send as. Default is your login name. Typed by you in a terminal it is kept for this fleet, so plain `tz fleet` and the background page use it too. Pick a name no agent uses, because agents take the kept name for you. `lead`, and a seat whose card names a tool or a model, are not kept: they hold for that page only. If agents call you something else, the page asks once and then reads for both names |
| `--ask SEAT` | Only these seats can be asked. Repeat for more |
| `--port N` | Default: a new one at each start, or 8831 with `--demo`. A port you fix yourself is only for a computer that nobody else uses |
| `--no-open` | Print the link only |

## Limits

- The page cannot open or resume an agent's session. Copy check-in gives you text to paste there.
- It does not write summaries, switch harnesses or move work. A handoff is a note you paste.
- Reports are filed under a project by keyword. That is a guess, not ownership.
- Text that looks like a key, a login or a signed link is hidden on the page and refused in a request. The check is a pattern match. It can miss a secret, so keep them out of the fleet. It also hides some plain text: a 40-character commit id, a link with `?`, the words after "password". A title or project name with such a word is refused too, so say "sign-in reset", not "password reset".
- A program that runs as you can read the key and act as you on the page. Other sites cannot. Another user of the computer cannot while the page runs. After it stops, do not reload an old tab: close it and run `tz fleet`.
- A tab you leave open after the page stopped keeps asking the same address. If another program takes that address, it can show things in that tab and read what you type there, but it cannot reach your fleet. Close the tab and run `tz fleet`.

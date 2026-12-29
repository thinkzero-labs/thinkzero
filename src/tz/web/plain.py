"""One row the person can read, from what an agent wrote for them: a title in plain words, what it asks of them, and how long it takes.

An agent can say all of it itself: `tz ask --title --waits`, or the same lines at the end of a handback. This is the
floor for text that does not. It only takes words away or turns "Ada reads" into "Read", and it never guesses at a
meaning. What it cannot make plain it says so about, and the page then keeps that row out of what needs the person.
"""

from __future__ import annotations

import re
from typing import Collection

WORDS = 14  # a title longer than this is a paragraph
WHAT = dict(push="Say go", merge="Say go", local="Say go", deploy="Say go", release="Say go", spend="Say go", choice="Decide")  # by an ask's own kind
# What a person cannot be expected to read in a title: a record key or a path, a file name, a commit, code, a flag.
# A slash alone is not a path: "$20/month" and "light/dark" read fine. A brand like Node.js is a name, not a file.
KEYED = r"(?:handback|handled|review|finding|proposal|change|contract|status|note|topic|plan|ask|needs|request|task|run|seat|rule|wt|src|tests?|docs|origin|refs|feature|fix)"
CODE = re.compile(rf"(?<![\w/]){KEYED}/[\w.-]|(?<!\w)[~.]?/\w[\w.-]*/|(?<!\w)[~.]{{1,2}}/\w|\w/[\w./-]*\.\w+\b|(?!go/no-go\b)(?<![\w/$])(?=[\w./-]*[A-Za-z])(?=[\w./-]*[-_\d])[A-Za-z][\w.-]*/[\w./-]+|" r"(?!(?:[A-Z][a-z]+\.js)\b)\b[\w-]+\.(?:py|js|mjs|ts|tsx|md|sh|json|diff|toml|ya?ml|html|css|txt|rs|go)\b"
                  r"|\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b|`|(?<!\w)--\w|\[redacted\]|https?:")
LEAD = re.compile(r"^(?:next(?: actor| step)?|who acts(?: next)?)(?: is|:)\s*|^(?:waiting on|waits on|open for|left for|needs)\s+", re.I)
MINUTES = re.compile(r"\b(?:about |~ ?)?(\d{1,3})(?: ?(?:to|-) ?(\d{1,3}))? ?min(?:ute)?s?\b", re.I)
BUNDLE = re.compile(r"\b(?:two|three|four|five|six|seven|eight|nine|ten|several|[2-9]|1\d) (?:\w+ ){0,2}(?:questions|decisions|choices|picks|asks)\b|\(1\).*\(2\)", re.I | re.S)
HOLD = re.compile(r"^(?:lift|end) (?:the |your )?(?:\w+ )?(?:freeze|hold)(?: on (?:push|pushes|pushing|releases)(?: and (?:releases|releasing))?)?$", re.I)  # the one yes that several things can wait on
GO = re.compile(HOLD.pattern + r"|^(?:say|give) (?:the |a |your )?go\b(?: (?:to|for|on) (?:the |start )?(?:push|pushing|pushes)$|:|$)", re.I)
AND = r"say|tell|trie|pick|decide|merge|push|read|run|lift|answer|approve|confirm|review|publish|choose|open|close|check|try|test|sign|send|post"

OWNER = r"(?:(?:the|a|its|our) )?(?:owner|maintainer|human|person|user)(?! of\b)(?:'s|’s)?"  # someone who is no agent, without a name
WHOSE = r"(?:(?:the|a|its|our) )?(?:(?:owner|maintainer|human)(?! of\b)(?:'s|’s)?|(?:person|user)(?:'s|’s))"  # "the form needs the user to sign in" is about a form
YES = r"(?:approval|sign-?off|go-ahead|a (?:go|yes|decision)|the go)"
UNNAMED = re.compile(rf"\b(?:next(?: actor| step)?|who acts(?: next)?)(?:\*\*)?(?::(?:\*\*)?| is) *{OWNER}\b(?!'|’| (?:can|may|could|might)\b)|\b{OWNER} acts next\b"
                     rf"|\b(?:needs?|awaiting|awaits|pending|blocked on|wait(?:s|ing)? (?:on|for)) (?:{WHOSE}\b|your\b|{YES}\b(?! (?:from|by|of) (?!{OWNER}\b|you\b)))"
                     rf"|\bnot (?:yet )?approved\b|\buntil (?:{OWNER}|you) (?:approves?|decides?|says?|agrees?|picks?|confirms?)\b|\byour (?:call|decision|go|approval)\b", re.I)
OVER = re.compile(r"(?:\b(?:no longer|not|never|nobody|nothing|no one|already|was|were|used to)|n[’']t)(?: (?!(?:and|but|so)\b)[\w-]+){0,2} *$|\b(?:if|when|whenever|which|shows?)\b[^.;,]*$", re.I)  # right before it: no longer so, or a rule about such cases
PART = re.compile(r"(?<=[.!?;])\s+|\n+")


def verb(word: str) -> str:
    """reads -> read, says -> say, tries -> try, publishes -> publish. Any other word comes back as it is."""
    if re.fullmatch(r"\w{2,}ies", word):
        return word[:-3] + "y"
    if re.fullmatch(r"\w+(?:sh|ch|ss|x|zz|o)es", word):
        return word[:-2]
    return {"has": "have", "is": "be"}.get(word) or (word[:-1] if re.fullmatch(r"\w+[^\Ws]s", word) else word)


def names(seats: Collection[str]) -> re.Pattern[str] | None:
    """Finds the name of an agent. Someone who is no part of the fleet's work does not know who that is."""
    return re.compile(r"(?<![\w-])(?:" + "|".join(sorted((re.escape(s) for s in seats), key=len, reverse=True)) + r")(?![\w-])") if seats else None  # as written: the seat claude is not Claude


def readable(text: str, seat: re.Pattern[str] | None) -> bool:
    return bool(text) and "…" not in text and len(text.split()) <= WORDS and not CODE.search(text) and not (seat and seat.search(text))


def step(turn: str, me: Collection[str], seat: re.Pattern[str] | None) -> str:
    """The person's own next step out of "Next: Ada reads the spec (10 min), then kai merges": Read the spec. Empty when it is not plain."""
    who = r"@?(?:" + "|".join(re.escape(m) for m in me) + r")\b"
    text = re.sub(rf"^{who}\s+acts next\b", "", LEAD.sub("", turn.strip()), flags=re.I)
    text = re.sub(rf"^{who}(?:'s|’s)?[\s:,*]*", "", text, flags=re.I)
    text = re.sub(r"^(?:call|turn|decision|choice|move)\s*:\s*", "", text, flags=re.I)
    text = re.sub(r"(?<![\w/])[\w.-]+/([\w.-]+#\d)", r"\1", text)  # two repos can both have a #12, so the repo stays
    text = re.sub(r"\b((?:says?|gives?) (?:the |a )?go) \(([^()]+)\)", r"\1: \2", text, flags=re.I)  # a go for what?
    text = re.sub(r"\s*\([^()]*\)", "", text)  # an aside: a path, a duration, a second thought
    text = re.split(r"[,;.]? (?:and )?then (?=\S+ (?!it\b)\w+s\b)", text)[0] if seat is None or not (m := re.search(r"[,;.]? (?:and )?then (\S+)", text)) or seat.fullmatch(m[1].strip(",.")) or seat.fullmatch(m[1].strip(",.").lower()) else text
    text = re.sub(r"^(?:to|must|should|please|needs to|has to)\s+", "", text.strip(" .,:;*"), flags=re.I)
    first, _, rest = text.partition(" ")
    if not first:
        return ""
    if re.match(r"(?:the|a|an|go|yes|no|which|whether|what|who|how|when)\b", text, re.I) and not text.endswith("?"):
        text = "Decide: " + text  # a thing, not a step
    elif not text.endswith("?"):
        text = (verb(first.lower()) + " " + re.sub(rf"\b(and|or|then) ((?:{AND})(?:e?s))\b", lambda m: f"{m[1]} {verb(m[2])}", rest)).strip()
    text = text[:1].upper() + text[1:]
    vague = len(text.split()) < 7 and re.search(r"\b(?:it|one|them|this|that|these|those)\b", text, re.I) or re.fullmatch(rf"(?:{AND}|give|go|and|or|a|the|pr|\s)+", text, re.I)  # "Push it" or "Review and merge" says nothing on its own
    return text if readable(text, seat) and len(text.split()) > 1 and not vague else ""


def question(text: str, seat: re.Pattern[str] | None) -> str:
    """The one question in an ask, when it reads on its own. Two questions are a bundle, which has no title."""
    asked = [s for s in re.split(r"(?<=[.!?:])\s+", " ".join(text.split())) if s.endswith("?")]
    return asked[0] if len(asked) == 1 and readable(asked[0], seat) else ""


def owed(by: str) -> re.Pattern[str]:
    """How a report says in passing that it waits on the person, or will after another step: "a push needs Ada's word", "then reed asks Ada". `by` finds the
    person's name as a name. "On Ada's standing yes" is a yes already given, so a yes alone is not enough."""
    who = rf"(?-i:{by})"
    return re.compile(rf"\b(?:needs?|awaiting|awaits|pending|blocked on|wait(?:s|ing)? (?:on|for)|asks?) {who}(?!\w)|\b(?:once|until) {who} (?:has |have )?\w+"
                      rf"|{who} (?:has not|hasn[’']t|did not|didn[’']t) (?:yet )?(?:said|say|seen|see|answered|answer|approved|approve|confirmed|confirm|decided|decide|picked|pick|agreed|agree|read)\b", re.I)


def waits(text: str, mine: re.Pattern[str], seat: re.Pattern[str] | None) -> tuple[str, bool]:
    """The first sentence in which a report waits on a yes from the person, and whether it names them. "Next: the owner approves the plan" names nobody.
    A bare "needs approval" beside an agent's name may wait on that agent, so it does not count. A guess from words, so it is only good for a row that says it is one."""
    for part in PART.split(text):
        for find in (mine, UNNAMED):
            m = find.search(part)
            if not m or OVER.search(part[:m.start()]) or re.search(r"\bany ?more\b", part[m.end():], re.I):
                continue
            if find is mine or re.search(rf"\b(?:{OWNER}|you|your)\b", m[0], re.I) or not (seat and seat.search(part)):
                part = part.replace("**", "").strip(" \t-*•>")
                return part[:1].upper() + part[1:], find is mine
    return "", False


def many(text: str) -> bool:
    """Several questions in one."""
    return bool(BUNDLE.search(text)) or len(re.findall(r"\?(?:\s|$)", text)) > 1 or len(re.findall(rf"(?:^|[,;] (?:and )?)(?:{AND}|name|rebuild|delete|start|stop) ", text, re.I)) > 2


def kind(title: str, said: str = "") -> str:
    """What the row asks of the person: Decide, Say go, Read or Do by hand."""
    if said in WHAT:
        return WHAT[said]
    word = title.split(" ")[0].lower().rstrip(":")
    if title.endswith("?") or word in ("pick", "decide", "choose", "answer", "confirm", "name", "set") or word in ("say", "tell") and not GO.match(title):
        return "Decide"
    if word in ("read", "review", "look", "watch", "check", "skim"):
        return "Read"
    return "Say go" if word in ("lift", "approve", "merge", "push", "publish", "release", "deploy", "ship", "give", "allow", "sign") or GO.match(title) else "Do by hand"


def minutes(text: str) -> str:
    m = MINUTES.search(text)
    return f"{m[2] or m[1]} min" if m else ""

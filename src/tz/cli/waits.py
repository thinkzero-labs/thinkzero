"""Does a report say in passing that it waits on the person? Then tz tells its writer to ask, when the report is filed.

A report such as `handback/x` that says "a push needs Ada's word" asks nobody: no mail goes out and nothing closes when Ada
says yes. A question sent with `tz ask` reaches the person, shows on the Fleet page and ends with its answer. So the wait
belongs in a question, and the report can name it.

The rule reads words, so it can be wrong. It only prints a line to the agent that wrote the report, who knows if it is true.
Plain functions: what the fleet knows of the person and of open questions is read in `verbs.run_put`.
"""

from __future__ import annotations

import re
from typing import Collection

REPORTS = ("handback/", "plan/", "finding/", "status/")  # where an agent says where its work stands
QUOTED = re.compile(r"```.*?(?:```|\Z)|`[^`\n]*`|\"[^\"\n]{1,300}\"|“[^”\n]{1,300}”|^[ \t]*>.*$", re.S | re.M)  # somebody else's words, an example or a command
PART = re.compile(r"(?<=[.!?;])\s+|\n+")
OVER = re.compile(r"(?:\b(?:no longer|not|never|nobody|nothing|no|already|was|were|used to|had)|n[’']t)(?: (?!(?:and|but|so)\b)[\w-]+){0,2} *$"  # right before it: no longer so
                  r"|\b(?:if|when|whenever|unless|which|every|each|any|always|shows?|says?|must|should)\b[^.;,]*$", re.I)  # or a rule about such cases
GIVES = r"(?:yes|go|go-ahead|ok|okay|word|say|say-so|approval|sign-?off|decision|answer|call|pick|choice|review|merge|confirmation|permission|input)"


def name_of(names: Collection[str]) -> str:
    """Finds one of these names as a name: Ada or @ada. A plain `ada` may be a path or a seat, and a login name can be a word."""
    each = "|".join(sorted((re.escape(n) for n in names), key=len, reverse=True))
    return rf"(?-i:(?![a-z])(?i:{each})|@(?i:{each}))(?![\w/-]|\.\w)"


def turn_of(by: str) -> str:
    """How a handback says who acts next, in one marked place: "Next: Ada merges #7", "Who acts: Ada, ...", "Ada acts next: ...".
    "on Ada's word" is history, "Next: review, then Ada merges" is somebody else's turn, "Ada can try it" is an offer.
    "Open for Ada: ..." and "Waiting on Ada: ..." count only with the colon that says what for. The mark may sit in a list or in bold."""
    mark = r"(?i:next(?: actor| step)?|who acts(?: next)?)"
    return (rf"(?:^[ \t]*(?:[-*•>] +)?|(?<=[.;!?\n] ))(?:\*\*)?(?:{mark}(?::(?:\*\*)? *|\*\*: *| is ){by}(?:(?:'s|’s)(?= *:)|\b(?!'|’| (?:can|may|could|might|does not|doesn[’']t|need not|is done)\b))|{by} acts next\b"
            rf"|(?i:(?:waiting|waits) on|(?:open|left) for|needs) {by}(?::(?:\*\*)?|\*\*:)(?![ *(]*(?i:none|nothing|n/a|no open)\b))"
            r"[^\n;]*?(?=\.\s|[;\n]|\.?$)")


def asks_already(key: str, text: str, names: Collection[str]) -> bool:
    """The report names the question it waits on, or it is a handback that says who acts next in the one place the Fleet page reads, which makes a row there."""
    if re.search(rf"\bask/(?i:{'|'.join(map(re.escape, names))}|human)/\S", text):
        return True
    return key.startswith("handback/") and bool(re.search(turn_of(name_of(names)), text, re.M))


def waits_on(text: str, names: Collection[str], kinds: Collection[str] = ("needs", "not yet", "waits")) -> tuple[str, str, str] | None:
    """The name a report waits on, the sentence that says so and which wording it was. None when it says no such thing.
    "until Ada ..." and "Next: Ada ..." are left out: on a real log about half of those were asked already, or were for another seat to ask."""
    if not names:
        return None
    who = rf"(?P<who>{name_of(names)})"
    finds = {
        "needs": rf"\bneeds? {who}(?:(?:'s|’s) (?:[\w-]+ ){{0,2}}{GIVES}\b| to (?!be\b)\w+)",
        "waits": rf"\b(?:awaiting|awaits|pending|blocked on|wait(?:s|ing)? (?:on|for)) {who}",
        "not yet": rf"{who} (?:has not|hasn[’']t) (?:yet )?(?:said|seen|answered|approved|confirmed|decided|picked|agreed|read)\b",
    }
    for part in PART.split(QUOTED.sub(" ", text)):
        for kind in kinds:
            m = re.search(finds[kind], part, re.I)
            if m and not OVER.search(part[:m.start()]) and not re.search(r"\bany ?more\b", part[m.end():], re.I):
                return m["who"].lstrip("@").lower(), part.replace("**", "").strip(" \t-*•"), kind
    return None

"""Text shaped like a key is refused before it is written: the log takes nothing back, and every joined machine gets a copy."""
import hashlib, re, zlib
from collections.abc import Callable, Iterator
from .types import Refused

# The shapes of known keys. A placeholder and a match by chance don't count, see below. A pattern can miss a key
SHAPES = {name: re.compile(rx, re.A) for name, rx in (
    ("private key", r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----[\s\S]{0,8192}?(?:-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----|\Z)"),
    ("github token", r"gh[pousr]_[A-Za-z0-9]{36}|ghs_[A-Za-z0-9]{1,40}_[A-Za-z0-9_.-]{40,}|github_pat_[A-Za-z0-9_]{22,}"),
    ("aws key", r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    ("aws secret key", r"(?:aws_secret_(?:access_)?key|AWS_SECRET_(?:ACCESS_)?KEY|[Ss]ecretAccessKey)[\"']?\s{0,4}[:=]\s{0,4}[\"']?(?P<key>[A-Za-z0-9/+]{40})(?![A-Za-z0-9/+=])"),
    ("api key", r"sk-(?:ant|proj|svcacct|admin)-[A-Za-z0-9_-]{20,}|(?<![A-Za-z0-9_-])sk-[A-Za-z0-9]{32,}(?![A-Za-z0-9_-])|xox[abprs]-[A-Za-z0-9-]{10,}|\b[rs]k_live_[A-Za-z0-9]{16,}|tskey-[a-z]{2,12}-[A-Za-z0-9-]{10,}"
                r"|(?<![A-Za-z0-9_/+-])AIza[0-9A-Za-z_-]{35}(?![0-9A-Za-z_-])"),
    ("access token", r"glpat-[A-Za-z0-9_-]{20,}|hf_[A-Za-z0-9]{34}|npm_[A-Za-z0-9]{36}|pypi-[A-Za-z0-9_-]{50,}"),
    ("password in a url", r"(?<![a-z0-9+.-])[a-z][a-z0-9+.-]{1,20}://[^/\s:@'\"]{1,200}:[^/\s:@'\"]{8,200}@[A-Za-z0-9.-]+"))}
_HINT = re.compile(r"PRIVATE KEY(?: BLOCK)?-----|gh[pousr]_|github_pat_|AKIA|ASIA|aws_secret_|AWS_SECRET_|ecretAccessKey|sk-ant-|sk-proj-|sk-svcacct-|sk-admin-|(?<![A-Za-z0-9_-])sk-[A-Za-z0-9]{32}|k_live_|tskey-|AIza|xox[abprs]-|glpat-|hf_|npm_|pypi-|://")  # one quick look: nearly every text ends here
_BEGIN, _END, _OTHER, _LAST = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----"), re.compile(r"-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----"), re.compile(r"[^A-Za-z0-9+/=\s\\\"',:.@<>()-]"), re.compile(r"\Z")  # _OTHER: what no key holds, also not one in quotes, in JSON or with headers
ALLOW = "allow/key/"  # a fact `allow/key/<id>` is a person's yes to this one text. It takes the steer right (claims.py)
_RUN, _B62 = re.compile(r"[A-Za-z0-9_-]{40}"), "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"

def _by_chance(text: str, m: "re.Match[str]") -> bool:
    """Long encoded text holds every short mark somewhere. A match counts for nothing when 40 letters run straight into it and its checksum
    is wrong: GitHub and npm put a CRC32 of the first 30 characters into the last six."""
    if not re.match(r"gh[opusr]_|hf_|npm_", hit := m[0]) or not _RUN.fullmatch(text[max(0, m.start() - 40):m.start()]):
        return False
    n = zlib.crc32(hit[4:34].encode())
    return hit[4:][30:] != "".join(_B62[n // 62 ** i % 62] for i in range(5, -1, -1))

def _finds(rx: "re.Pattern[str]", text: str) -> "Iterator[re.Match[str]]":
    at = 0
    while m := rx.search(text, at):
        if _by_chance(text, m):
            at = m.start() + 1  # a real one may start inside it
        else:
            at = m.end()
            yield m

def _hits(text: str) -> Iterator[tuple[str, str]]:
    if not _HINT.search(text):
        return
    at, end, other = 0, None, None
    while m := _BEGIN.search(text, at):  # as its pattern in SHAPES, one pass: the pattern alone rereads 8 KB per BEGIN line, seconds in a text full of them
        if end is None or end.start() < m.end():
            end = _END.search(text, m.end()) or _LAST.search(text)
        if other is None or other.start() < m.end():
            other = _OTHER.search(text, m.end()) or _LAST.search(text)
        # its end is near, or 8 KB of nothing but key letters follow: a key of any length. Else a text that only names the line
        at = stop = end.end() if end.start() - m.end() <= 8192 or other.start() - m.end() >= 8192 else m.end()
        if stop > m.end() or stop == len(text):
            yield "private key", text[m.start():stop]
    for rule, rx in list(SHAPES.items())[1:]:
        for m in _finds(rx, text):
            hit = m.groupdict().get("key") or m[0]
            if rule in ("api key", "aws secret key") and hit[4:] in (hit[4:].lower(), hit[4:].upper()) and not re.search(r"[0-9]", hit):
                continue  # all in one case and no digit: words, such as xoxb-your-token-here, or a row of x
            pw = m[0].split("://", 1)[1].rsplit("@", 1)[0].split(":", 1)[1] if rule == "password in a url" else ""
            if not pw or (not re.search(r"[<>{}$%*\[\]]", pw) and re.search(r"[A-Za-z]", pw) and re.search(r"[0-9]", pw)):  # else a placeholder such as user:password@
                yield rule, hit

def found(value: object) -> dict[str, str]:
    """`{id: rule}` for each key-like text anywhere in a JSON value, names of fields included. An id is the start of the text's SHA-256."""
    out, stack = {}, [value]
    while stack:
        if isinstance(cur := stack.pop(), str):
            out.update((hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:16], rule) for rule, text in _hits(cur))
        elif isinstance(cur, (dict, list, tuple, set, frozenset)):
            stack.extend((*cur, *cur.values()) if isinstance(cur, dict) else cur)
    return out

def hide(text: str) -> str:
    for rule, hit in list(_hits(text)):
        text = text.replace(hit, f"[{rule}]")
    return text

class KeyShaped(Refused):
    """`brief` is what the log may keep: no id, since the hash of a short password can be guessed."""
    def __init__(self, hits: dict[str, str]) -> None:
        self.brief = f"nothing was written: the text looks like it holds a key ({', '.join(sorted(set(hits.values())))})"
        more = f", and {len(hits) - 1} more" if len(hits) > 1 else ""
        super().__init__(f"{self.brief}. The log can't take it back. Say where the key is kept, not the key. If you think it is no key, or a test key that has to go in, stop and ask a person: they can allow it by its id ({next(iter(hits))}{more})")

def refuse(value: object, allowed: Callable[[str], bool]) -> None:
    if hits := {i: rule for i, rule in found(value).items() if not allowed(i)}:
        raise KeyShaped(hits)

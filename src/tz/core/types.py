"""Shared constants, types, errors, and scope/address helpers for Thinkzero v2 core."""
import json, math, re

V, SYSTEM, NOT_YOURS = 2, "_tz", "no such item, or not yours to read"  # no agent can hold a name that starts with "_", so no log has a seat by this name
SYSTEM_NAMES = frozenset((SYSTEM, "coach"))  # logs before 2.1 name the program "coach"; fold reads it as SYSTEM
ENVELOPE = ("v", "seq", "t", "fleet", "kind", "task", "agent", "trace", "body")
NAME_RE, ADDR_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z"), re.compile(r"tz://([^/]+)(?:/([a-z]+)/(.+))?\Z")
OPEN_STATUSES, FINAL_STATUSES = frozenset(("blocked", "ready", "running", "waiting")), frozenset(("completed", "failed", "cancelled"))
CLAIM_KINDS, PRIORITIES, RIGHTS = ("evidence", "finding", "row", "decision", "question"), ("low", "high", "standing"), ("view", "steer")
SWITCHES = ("rule/autonomy", "rule/code-freeze")  # the two records that a seat named in `rule/switches` may write too
WAIT_MODES, SEAT_PHASES = ("all", "any", "first_pass", "top_k"), ("working", "waiting", "idle", "gone")
HEAD_LEN, PREVIEW_LEN, MAX_DEPTH = 160, 4096, 100
DEFAULT_LIMITS = {"tasks": 50_000, "children": 500, "depth": 3, "running": None, "messages": 5_000, "wakes": None, "body": 65_536, "news": 50, "brief": 200, "wait": 600, "value": 32_768}

class Refused(Exception): pass
class Busy(Exception): pass

def require(ok: object, msg: str) -> None:
    if not ok:
        raise Refused(msg)

TYPE_CHECKING = False
if TYPE_CHECKING:
    from .caller import PROGRAM_CALLER, Caller

def __getattr__(name: str) -> object:
    """Caller is a dataclass, and `dataclasses` is a tenth of a hook call that checks a name and a path. It loads on first use."""
    if name not in ("Caller", "PROGRAM_CALLER"):
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from . import caller
    globals().update(Caller=caller.Caller, PROGRAM_CALLER=caller.PROGRAM_CALLER)
    return globals()[name]

# No newline, tab, escape, text-direction mark or broken character: a key is printed on its own line. A file name may hold an
# odd space or a joined emoji, and a claim on it has the name in its key.
UNSAFE_KEY = re.compile("[\x00-\x1f\x7f-\x9f\u200e\u200f\u2028-\u202e\u2066-\u2069\ud800-\udfff]")
def valid_name(x: object) -> bool: return isinstance(x, str) and NAME_RE.fullmatch(x) is not None
def valid_key(k: object) -> bool: return k is None or (isinstance(k, str) and 0 < len(k.strip()) and len(k) <= 256 and not UNSAFE_KEY.search(k))
def about_list(raw: object) -> list[str]:
    require(not isinstance(raw, str) and len(out := [s.strip() if isinstance(s, str) else "" for s in (raw or ())]) <= 64 and all(0 < len(s) <= 512 for s in out), "about must be a list of up to 64 non-empty strings of up to 512 chars")  # type: ignore[union-attr]
    return out
def make_address(fleet: str, kind: str, item_id: str) -> str: return f"tz://{fleet}/{kind}/{item_id}"

def parse_address(fleet: str, address: object) -> tuple[str, str] | None:
    m = ADDR_RE.fullmatch(address) if isinstance(address, str) else None
    return (m.group(2) or "", m.group(3) or "") if m and m.group(1) == fleet else None

def head_line(value: object, limit: int = HEAD_LEN) -> str:
    if isinstance(value, dict) and "$value" in value:
        if not (isinstance(p := value.get("head"), str) and p):
            return str(value["$value"])
        text = p.strip()
    else:
        text = (value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)).strip()
    first = text.split("\n", 1)[0].rstrip() if text else ""
    return "" if not text else (first if first == text and len(first) <= limit else first[:limit] + "...")

def check_json(value: object, max_depth: int = MAX_DEPTH) -> bytes:
    stack: list[tuple[object, int]] = [(value, 1)]
    while stack:
        cur, d = stack.pop()
        require(not (isinstance(cur, float) and not math.isfinite(cur)), "the value holds NaN or Infinity, which is not valid JSON")
        if isinstance(cur, (dict, list, tuple)):
            require(d <= max_depth, f"the value nests past {max_depth} levels")
            require(not isinstance(cur, dict) or all(isinstance(k, str) for k in cur), "JSON object keys must be strings")
            stack.extend((v, d + 1) for v in (cur.values() if isinstance(cur, dict) else cur))
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as err:
        raise Refused(f"the value is not UTF-8 JSON ({err})") from None

def whole_folder(path: str) -> str:
    """`src/**` and `src/**/*` name all of src, so they are spelled `src/*`, the form every check here knows. Anything else comes back as it was."""
    if "**" not in path:
        return path
    head, sep, sym = path.partition("#")
    base = head.rstrip("*/")
    tail = head[len(base):]
    if "**" not in tail or tail[0] != ("/" if base else "*") or base.endswith(":"):  # `src/a**`, `/**` and `gpu://**` name no folder
        return path
    return (f"{base}/*" if base else "*") + sep + sym

def _plain(path: str) -> str:
    """One spelling per path: a.py, ./a.py and .//a.py are one file, and src/** is src/*. Case is kept, since Linux keeps it."""
    head, sep, sym = whole_folder(path).partition("#")
    parts = [p for p in head.split("/") if p not in ("", ".")]
    return ("." if parts in ([], ["*"]) and head.strip("/ ") else "/".join(parts)) + sep + sym  # ".", "./" and "./*" are the whole tree


def overlap_scope(a: str, b: str, *, tails: bool = True) -> bool:
    """`tails`: `src/a.py` also meets `v2/src/a.py`, for callers that do not know the root of each path. Two paths from one root are two files."""
    a, b = a.strip(), b.strip()
    if "://" in a or "://" in b:
        if not ("://" in a and "://" in b):
            return False
        sa, pa = a.split("://", 1)
        sb, pb = b.split("://", 1)
        if sa != sb:
            return False
        pa, pb = pa.strip("/"), pb.strip("/")
        if not pa or not pb:
            return True
        a, b = pa, pb
    rooted = not tails or a.startswith("/") or b.startswith("/")  # an absolute path names one file: it is nobody's path tail
    a, b = _plain(a), _plain(b)
    if not a or not b or a == b:
        return bool(a and b and a == b)
    same_sym = "#" not in a or "#" not in b or a.split("#", 1)[1] == b.split("#", 1)[1]
    for x, y in ((a, b), (b, a)):
        xb, yb = (x[:-2] if x.endswith("/*") else x), (y[:-2] if y.endswith("/*") else y)
        xf, yf = xb.split("#", 1)[0], yb.split("#", 1)[0]
        if (x.endswith("/*") and (y == xb or y.startswith((xb + "/", xb + "#")))) or y.startswith((x + "/", x + "#")):
            return True
        if (xf == yf and ("#" not in x or "#" not in y)) or (not rooted and "/" in xf and ((same_sym and yf.endswith("/" + xf)) or ("#" not in x and f"/{xf}/" in f"/{yf}"))):
            return True
    return False

def scopes_intersect(writes_a: list[str] | set[str], writes_b: list[str] | set[str]) -> list[str]:
    return sorted({a if len(a) <= len(b) else b for a in writes_a for b in writes_b if overlap_scope(a, b)})

"""Content-addressed value store (`values/<sha256>`) with inline 4 KB head previews for O(1) search."""
import hashlib, json, os
from .types import PREVIEW_LEN, check_json, make_address, require

def is_ref(value: object) -> bool: return isinstance(value, dict) and isinstance(value.get("$value"), str) and isinstance(value.get("size"), int)  # a stored ref carries an int size, a caller's dict of strings never does

class ValueStore:
    def __init__(self, fleet_name: str, folder: str) -> None:
        self.fleet_name, self.folder = fleet_name, os.path.join(os.path.abspath(folder), "values")

    def stash(self, value: object, threshold: int, cap: int | None = None) -> tuple[object, dict | None]:
        raw = check_json(value)
        require(not (isinstance(value, dict) and "$value" in value), "`$value` is a reserved key")
        require(cap is None or len(raw) <= cap, f"body is over the {cap}-byte limit")
        if len(raw) <= threshold:
            return json.loads(raw.decode("utf-8")), None
        sha = hashlib.sha256(raw).hexdigest()
        os.makedirs(self.folder, exist_ok=True, mode=0o700)
        target = os.path.join(self.folder, sha)
        if not os.path.exists(target):
            tmp = f"{target}.{os.getpid()}.tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
            try:
                mv = memoryview(raw)
                while mv:
                    mv = mv[os.write(fd, mv):]
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, target)
        addr, head = make_address(self.fleet_name, "value", sha), (value if isinstance(value, str) else raw.decode("utf-8"))[:PREVIEW_LEN]
        return {"$value": addr, "sha": sha, "size": len(raw), "head": head}, {"sha": sha, "size": len(raw), "address": addr}

    def read(self, sha: str, offset: int = 0, limit: int = 65_536) -> dict:
        path = os.path.join(self.folder, sha)
        if not os.path.isfile(path) or os.path.islink(path):
            raise FileNotFoundError(sha)
        with open(path, "rb") as f:
            raw = f.read()
        if hashlib.sha256(raw).hexdigest() != sha:
            raise ValueError(f"value {sha} failed integrity check")
        decoded = json.loads(raw.decode("utf-8"))
        if offset == 0 and len(raw) <= limit:
            return {"sha": sha, "size": len(raw), "complete": True, "value": decoded}
        as_text = decoded if isinstance(decoded, str) else raw.decode("utf-8")
        chunk = as_text[offset : offset + limit]
        return {"sha": sha, "size": len(as_text), "offset": offset, "complete": offset + len(chunk) >= len(as_text), "slice": chunk}

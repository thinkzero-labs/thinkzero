"""Incremental in-memory inverted index with structured filters, prefix keys, and BM25 + recency `find()`."""
import json, math, re
from typing import Any, Callable
from .types import overlap_scope, parse_address

TOKEN_RE = re.compile(r"[a-z0-9_]+")

def _tokens(*parts: object) -> list[str]:
    out: list[str] = []
    for p in parts:
        for v in (p if isinstance(p, (list, tuple)) else (p,)):
            if v is not None and isinstance(txt := (v if isinstance(v, str) else (v.get("head", "") if isinstance(v, dict) and "$value" in v else json.dumps(v, ensure_ascii=False))), str):
                out.extend(TOKEN_RE.findall(txt.lower()))
    return out

class SearchIndex:
    def __init__(self, fleet_name: str) -> None:
        self.fleet_name, self.total_len, self.max_seq = fleet_name, 0, 0
        self.docs, self.postings, self.doc_tokens, self.doc_len = {}, {}, {}, {}
        self.by_key, self.by_about, self.by_kind, self.by_agent = {}, {}, {}, {}
        self._pending: dict[str, list[tuple[Any, ...]]] = {}  # text to tokenize at the first text query: most reads never rank by text

    def _later(self, addr: str, parts: tuple[Any, ...]) -> None:
        self._pending.setdefault(addr, []).append(tuple(tuple(v) if isinstance(v, list) else v for v in parts))  # a list may grow after this

    def _flush(self) -> None:
        pending, self._pending = self._pending, {}
        for addr, batches in pending.items():
            for parts in batches:
                self._index_tokens(addr, _tokens(*parts))

    def _fields(self, d: dict[str, Any]) -> tuple[tuple[dict[Any, set[str]], Any], ...]:
        return ((self.by_kind, (d["kind"], d["subkind"])), (self.by_key, (d["key"],)), (self.by_agent, (d["agent"],)), (self.by_about, d["about"]))

    def _index_tokens(self, addr: str, toks: list[str]) -> None:
        if not toks:
            return
        tset = self.doc_tokens.setdefault(addr, set())
        for t in toks:
            p = self.postings.setdefault(t, {})
            p[addr] = p.get(addr, 0) + 1
            tset.add(t)
        self.doc_len[addr], self.total_len = self.doc_len.get(addr, 0) + len(toks), self.total_len + len(toks)

    def put(self, addr: str, kind: str, subkind: str, seq: int, agent: str | None, key: str | None, about: list[str], status: str | None, head: str, *texts: object, priority: str | None = None) -> None:
        self.max_seq = max(self.max_seq, seq)
        doc = self.docs[addr] = {"address": addr, "kind": kind, "subkind": subkind, "seq": seq, "agent": agent, "key": key, "about": list(about), "status": status, "priority": priority, "head": head}
        for idx, vals in self._fields(doc):
            for v in vals:
                if v:
                    idx.setdefault(v, set()).add(addr)
        self._later(addr, (*texts, key, about))

    def touch(self, addr: str, *texts: object, add_about: list[str] | tuple[str, ...] = (), **updates: Any) -> None:
        if not (doc := self.docs.get(addr)):
            return
        self.max_seq, old_agent = max(self.max_seq, updates.get("seq", 0)), doc["agent"]
        doc.update(updates)
        if updates.get("agent") and updates["agent"] != old_agent:
            if old_agent:
                self.by_agent.get(old_agent, set()).discard(addr)
            self.by_agent.setdefault(updates["agent"], set()).add(addr)
        for s in add_about:
            if s not in doc["about"]:
                doc["about"].append(s)
                self.by_about.setdefault(s, set()).add(addr)
        self._later(addr, (*texts, add_about))

    def drop(self, addr: str) -> None:
        if not (doc := self.docs.pop(addr, None)):
            return
        self._pending.pop(addr, None)
        for idx, vals in self._fields(doc):
            for v in vals:
                if v:
                    idx.get(v, set()).discard(addr)
        self.total_len -= self.doc_len.pop(addr, 0)
        for t in self.doc_tokens.pop(addr, ()):
            if (p := self.postings.get(t)) is not None:
                p.pop(addr, None)
                if not p:
                    del self.postings[t]

    def _key_cands(self, key: str) -> set[str]:
        if key.endswith("/*"):
            return {a for k, s in self.by_key.items() if k == key[:-2] or k.startswith(key[:-1]) for a in s}
        if key.endswith("*") or key.endswith("/"):
            pfx = key[:-1] if key.endswith("*") else key
            return {a for k, s in self.by_key.items() if k.startswith(pfx) for a in s}
        return set(exact) if (exact := self.by_key.get(key)) else {a for k, s in self.by_key.items() if k.startswith(key + "/") for a in s}

    def find(self, query: str | None = None, *, kind: str | None = None, key: str | None = None, about: str | list[str] | tuple[str, ...] | None = None, agent: str | None = None, status: str | None = None, since: int = 0, limit: int = 20, all: bool = False, sees: Callable[[str], bool], task_statuses: dict[str, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        if (query is not None and not isinstance(query, str)) or (query and query.strip() and not TOKEN_RE.findall(query.lower())):
            return []
        q_set, ab_q = set(TOKEN_RE.findall(query.lower()) if query else ()), ([about] if isinstance(about, str) else list(about or ()))
        skip_leases = not all and key is None and not ab_q
        if q_set and self._pending:
            self._flush()
        cands: Any = self._key_cands(key) if key is not None else (set().union(*(self.postings.get(t, ()) for t in q_set)) if q_set else (self.by_kind.get(kind, ()) if kind is not None else (self.by_agent.get(agent, ()) if agent is not None else self.docs.keys())))
        n, max_seq = max(len(self.docs), 1), max(self.max_seq, 1)
        avgdl, idfs = max(self.total_len / n, 1.0), {t: math.log(1.0 + (n - len(self.postings.get(t, ())) + 0.5) / (len(self.postings.get(t, ())) + 0.5)) for t in q_set}
        rows: list[tuple[float, int, dict[str, Any]]] = []
        for addr in cands:
            if not (doc := self.docs.get(addr)) or doc["seq"] <= since or (kind and kind not in (doc["kind"], doc["subkind"])) or (agent and doc["agent"] != agent):
                continue
            if skip_leases and doc["kind"] == "claim" and isinstance(doc["key"], str) and doc["key"].startswith("claim/"):
                continue
            if q_set and not any(addr in self.postings.get(t, ()) for t in q_set):
                continue
            st = task_statuses[p[1]]["status"] if (doc["kind"] == "task" and task_statuses and (p := parse_address(self.fleet_name, addr)) and p[1] in task_statuses) else doc["status"]
            if (status and st != status) or (ab_q and not any(overlap_scope(q, s) for q in ab_q for s in doc["about"])) or not sees(addr):
                continue
            dl = self.doc_len.get(addr, 1)
            sc = (sum(idfs[t] * (tf * 2.5) / (tf + 1.5 * (0.25 + 0.75 * dl / avgdl)) for t in q_set if (tf := self.postings.get(t, {}).get(addr, 0))) + 0.05 * (doc["seq"] / max_seq)) if q_set else float(doc["seq"])
            rows.append((sc, doc["seq"], {"address": addr, "kind": doc["subkind"], "seq": doc["seq"], "agent": doc["agent"], "key": doc["key"], "about": list(doc["about"]), "status": st, "score": round(sc, 4), "head": doc["head"], **({"priority": doc["priority"]} if doc["priority"] is not None else {}), **({"session": doc["session"]} if "session" in doc else {})}))
        rows.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return [r for _, _, r in rows[:limit]]

"""What left this machine: a push, and later a pull request, a release, a publish. tz writes one record for each, itself.

    git push ─► pre-push hook ─► record("push", refs) ─► claim (evidence) {"observation": "out", ...} about each branch

The hook runs before git sends anything, so its record says `pushing`: the remote may still refuse it. The relay's look
at GitHub writes `landed` for a push that is there.

Nobody has to remember to announce it, and nothing is added to the commit or to anything public: the link from a commit
to the seat and session that sent it lives only in the fleet log. Find them: `tz find out --about <branch>`.
Record, never refuse. A push must not wait on tz or fail because of it, so every failure here is swallowed.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from typing import Any

OBSERVATION = "out"
ZERO = re.compile(r"^0+$")
_SHA = re.compile(r"^[0-9a-fA-F]{4,64}$")
_USERINFO = re.compile(r"^([a-z][a-z0-9+.-]*://)(?:[^/]*@|[^/@]*:[^/@]*/[^/]*@)", re.I)  # up to the last @ before the path: a password may hold one, or a /
_SCP_LOGIN = re.compile(r"^[^/@:]+:[^/]*@(?=[^/@]*:)")  # user:password@host:path. git@host:path has no password and stays
_HELPER = re.compile(r"([a-z0-9][a-z0-9+.-]*)::(.*)", re.I | re.S)
_ONE_URL = re.compile(r"[a-z][a-z0-9+.-]*://\S+", re.I)
MOST = 64  # the most one record may name in `about`, and the refs it spells out
ALSO_MOST = 400  # commits past those, kept by id alone so the look at GitHub still knows a seat sent them


def helper_url(url: str) -> tuple[str, str] | None:
    """A git remote helper's address (`<helper>::<address>`) as the helper and its address, or None for any other remote.
    The address may be a whole command (`ext::ssh -i key host %S`), so it is kept only where it is one plain url."""
    m = _HELPER.match(url)
    return (m[1] + "::", m[2] if _ONE_URL.fullmatch(m[2]) else "") if m else None


def clean_url(url: str) -> str:
    """A remote's address with no login in it and no query. `https://user:token@host/o/r.git?x=1` is `https://host/o/r.git`."""
    url = (url or "").strip()
    if helper := helper_url(url):
        return helper[0] + clean_url(helper[1])
    url = _SCP_LOGIN.sub("", _USERINFO.sub(r"\1", url))
    return url.split("?", 1)[0].split("#", 1)[0][:300]


def pushed(lines: str) -> list[dict[str, Any]]:
    """What git hands a pre-push hook on stdin, one ref a line: `<local ref> <local sha> <remote ref> <remote sha>`."""
    out: list[dict[str, Any]] = []
    for line in (lines or "").splitlines():
        parts = line.split()
        if len(parts) != 4 or not (_SHA.match(parts[1]) and _SHA.match(parts[3])):
            continue  # not a line git wrote
        _, sha, ref, was = parts
        row: dict[str, Any] = {"ref": ref[:200]}
        if ZERO.match(sha):
            row["deleted"] = True
        else:
            row["commit"] = sha[:64]
        if not ZERO.match(was):
            row["was"] = was[:64]
        out.append(row)
    return out


def short(ref: str) -> str:
    """`refs/heads/fix-login` is `fix-login`, and a tag keeps its `tags/`."""
    return ref[11:] if ref.startswith("refs/heads/") else ref[5:] if ref.startswith("refs/") else ref


def push_line(sent: list[dict[str, Any]], remote: str) -> str:
    """One line a seat can read in a search result: `pushing fix-login at 925854c8 to <remote>`. It is written before git
    sends anything, so it does not say the push landed."""
    def some(names: list[str]) -> str:
        return ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")

    ups = [f"{short(r['ref'])} at {r['commit'][:8]}" for r in sent if not r.get("deleted")]
    gone = [short(r["ref"]) for r in sent if r.get("deleted")]
    parts = ([f"pushing {some(ups)}"] if ups else []) + ([f"deleting {some(gone)}"] if gone else [])
    return (" and ".join(parts) + (f" {'to' if ups else 'on'} {remote}" if remote else ""))[:240]


def push_fields(sent: list[dict[str, Any]]) -> dict[str, Any]:
    """The refs of one push for its record: the first 64 spelled out, the commits of the next 400 by id, and a count of any left."""
    rest = [r["commit"] for r in sent[MOST:] if r.get("commit")]
    return {"refs": sent[:MOST], "also": rest[:ALSO_MOST], "left_out": max(0, len(sent) - MOST - ALSO_MOST) or None}


def sender(fleet: str, home: str | None, env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Who is acting: the seat, the harness and the session, as far as this process can tell."""
    from ..daemon.paths import session_id
    from ..mcp.detect_harness import detect_harness
    from .verbs import _held_agent

    env = os.environ if env is None else env
    who = {"seat": env.get("TZ_AGENT") or _held_agent(fleet, home)}
    if session := (env.get("CLAUDE_CODE_REMOTE_SESSION_ID") or "").strip() or session_id(env):
        who["session"] = session[:120]
    if (harness := detect_harness(environ=env)) and harness != "unknown":
        who["harness"] = harness
    return who


def record(fleet: str, home: str | None, what: str, *, about: list[str], where: str | None = None, **fields: Any) -> bool:
    """Write that `what` is leaving this machine. True when the log has it. Never raises."""
    try:
        from .verbs import _rpc

        body = {"observation": OBSERVATION, "what": what, **sender(fleet, home), **({"where": where} if where else {}), **{k: v for k, v in fields.items() if v not in (None, "", [])}}
        reply = _rpc(fleet, home, [("publish", {"claim": {"kind": "evidence", "priority": "low", "body": body}, "about": sorted(dict.fromkeys(a for a in about if a))[:MOST]})])[0]
        return "refused" not in reply
    except Exception:
        return False


# --- the check: what is on GitHub that no seat sent -------------------------------------------------------------------

CHECK_S = 600  # how often the relay compares GitHub with the log
REPOS_KEY = "out/repos"  # repos to watch besides those a recorded push names: `tz put out/repos "owner/repo owner/other"`
NEW_MOST = 20  # new things looked into per repo in one pass; the rest wait for the next
_GITHUB = re.compile(r"github\.com[:/]+([\w.-]+/[\w.-]+?)(?:\.git)?/?$")
_REPO = re.compile(r"^[\w.-]+/[\w.-]+$")


def github_repo(remote: object) -> str | None:
    """`owner/repo` for a GitHub address, in lower case as GitHub compares them, else None."""
    m = _GITHUB.search(str(remote or ""))
    return m[1].lower() if m else None


def _plain(text: object, most: int = 80) -> str:
    """Text GitHub handed back, written by anyone: folded to one line, redacted and cut."""
    from ..web.reader import _hide

    text = _hide(" ".join(str(text or "").split()))
    return text[: most - 1] + "…" if len(text) > most else text


class Check:
    """Compare what GitHub shows with what the log says left this fleet, and write down the difference.

    A branch tip, pull request or release that no seat's push accounts for gets one record, once, marked unclaimed.
    A seat is named only for the very commit it pushed, never for a branch name alone: anyone can push a branch of the
    same name. A pull request from a fork is somebody outside: it is written down, but not as unclaimed and with none of
    its words, so a stranger's title never reaches a brief. The first pass over a repo notes what is already there and
    names only what a seat's push accounts for. State is the log itself: nothing is kept elsewhere."""

    def __init__(self, store: Any, gh: Any, log: Any = None) -> None:
        self.store, self.gh, self.log = store, gh, log or (lambda **_row: None)
        self._reset()

    def _reset(self) -> None:
        self.offset = 0
        self.commits: set[str] = set()  # every commit some `out` record names
        self.sent: dict[str, dict[str, str]] = {}  # commit -> the seat that pushed it
        self.tag_sent: dict[tuple[str, str], tuple[str, dict[str, str]]] = {}  # (repo, tag) -> what a seat pushed as that tag, and the seat
        self.landed: set[tuple[str, str]] = set()  # (repo, commit) seen on GitHub already
        self.prs: set[tuple[str, int]] = set()
        self.tags: set[tuple[str, str]] = set()
        self.repos: set[str] = set()
        self.watching: set[str] = set()

    def read_log(self) -> bool:
        """Take in the `out` records written since the last pass. False when this fleet's log is not on this machine."""
        from ..daemon.paths import fleet_log_path

        path = fleet_log_path(self.store.fleet, self.store.home)
        if not os.path.isfile(path):
            return False
        if os.path.getsize(path) < self.offset:
            self._reset()
        with open(path, "rb") as f:
            f.seek(self.offset)
            for raw in f:
                if not raw.endswith(b"\n"):
                    break  # a line still being written: next pass
                self.offset += len(raw)
                if b'"observation":"out"' not in raw:
                    continue
                try:
                    ev = json.loads(raw)
                    body = ev["body"]["body"] if ev.get("kind") == "claim" else None
                except (ValueError, KeyError, TypeError):
                    continue
                if isinstance(body, dict) and body.get("observation") == OBSERVATION:
                    self._take(body, str(ev.get("agent") or ""))
        return True

    def _take(self, body: dict[str, Any], agent: str) -> None:
        repo = body["repo"].lower() if isinstance(body.get("repo"), str) else github_repo(body.get("remote"))
        who = {"seat": str(body.get("seat") or agent), **({"session": str(body["session"])} if body.get("session") else {})}
        what = body.get("what")
        mine = what == "push" and not body.get("unclaimed")
        refs = [r for r in body.get("refs") or [] if isinstance(r, dict) and isinstance(r.get("commit"), str)]
        for r in [*refs, *({"commit": c} for c in body.get("also") or [] if isinstance(c, str))]:
            c = r["commit"]
            if mine:  # a push a seat started: its commit is that seat's, wherever it shows up
                self.sent[c] = who
                if repo and (ref := str(r.get("ref") or "")).startswith("refs/tags/"):
                    self.tag_sent[(repo, ref[10:])] = (c, who)
            else:  # seen on GitHub: nothing more to say about it
                self.commits.add(c)
                if repo:
                    self.landed.add((repo, c))
        if not repo:
            return
        self.repos.add(repo)
        if body.get("what") == "watching":
            self.watching.add(repo)
        self.prs.update((repo, n) for n in ([body.get("number")] + list(body.get("prs") or [])) if isinstance(n, int))
        self.tags.update((repo, t) for t in ([body.get("tag")] + list(body.get("tags") or [])) if isinstance(t, str))

    def _write(self, did: str, what: str, repo: str, about: list[str], key: str | None = None, line: str | None = None, **fields: Any) -> None:
        """One record. With `key`, a keyed line too, so every seat's brief shows it and anyone who knows whose it is can
        say so there. `line` is what that keyed line says when `did` holds words somebody outside the fleet wrote."""
        body = {"observation": OBSERVATION, "what": what, "did": did[:400], "repo": repo, **{k: v for k, v in fields.items() if v not in (None, "", [])}}
        calls = [("publish", {"claim": {"kind": "evidence", "priority": "low", "body": body}, "about": sorted(dict.fromkeys(a[:120] for a in about if a))[:MOST]})]
        if key:
            name = "out/unclaimed/" + repo + "/" + re.sub(r"[^\w./-]", "-", key)[:120]
            calls.append(("publish", {"claim": {"kind": "evidence", "priority": "low", "body": f"{(line or did)[:400]}. If you know whose it is, write it here: tz put {name} \"<who, and from where>\""}, "key": name}))
        for res in self.store.call(calls):
            if "refused" in res:
                raise RuntimeError(f"out record refused: {str(res['refused'])[:200]}")
        self._take(body, "")
        self.log(out=what, repo=repo, did=did[:200])

    def run(self) -> None:
        if not self.read_log():
            return
        named = self.store.read(self.store.rows(REPOS_KEY)).get(REPOS_KEY) or {}
        extra = {w.lower() for w in str(named.get("body") or "").replace(",", " ").split() if _REPO.match(w)}
        for repo in sorted(self.repos | extra):
            try:
                self.one(repo)
            except Exception as err:  # GitHub is down, gh is signed out, the repo is gone: next pass
                self.log(out="check", repo=repo, error=str(err)[:200])

    def one(self, repo: str) -> None:
        api = self.gh.api
        branches = api(f"repos/{repo}/branches?per_page=100")
        pulls = api(f"repos/{repo}/pulls?state=all&sort=created&direction=desc&per_page=30")
        releases = api(f"repos/{repo}/releases?per_page=10")
        tips = [{"ref": f"refs/heads/{b['name']}", "commit": b["commit"]["sha"]} for b in branches]
        first = repo not in self.watching
        ours = [t for t in tips if t["commit"] in self.sent and (repo, t["commit"]) not in self.landed]  # a seat's push that is there
        new_pulls = [p for p in sorted(pulls, key=lambda p: p["number"]) if (repo, p["number"]) not in self.prs]
        new_releases = [r for r in releases if r.get("tag_name") and (repo, str(r["tag_name"])) not in self.tags]
        if first:  # what is there already is nobody's news, except what a seat's own push accounts for
            self._write(f"watching {repo} from now: {len(tips)} branches, {len(pulls)} pull requests and {len(releases)} releases were already there", "watching", repo, [repo],
                        refs=tips, prs=[p["number"] for p in pulls], tags=[r["tag_name"] for r in releases])
        left = NEW_MOST
        for tip in ours[:NEW_MOST]:
            who = self.sent[tip["commit"]]
            branch = short(tip["ref"])
            self._write(f"landed: {_plain(branch)} at {tip['commit'][:8]} is on {repo}, pushed by {who['seat']}", "landed", repo, [branch], refs=[tip], by=who)
        for tip in tips:
            if first or tip["commit"] in self.commits or tip["commit"] in self.sent or left <= 0:
                continue
            left -= 1
            self.tip(repo, short(tip["ref"]), tip["commit"])
        for p in new_pulls:
            if left <= 0:
                break
            head, n = p.get("head") or {}, p["number"]
            ref, sha = str(head.get("ref") or ""), str(head.get("sha") or "")
            inside = str((head.get("repo") or {}).get("full_name") or "").lower() == repo
            who = self.sent.get(sha) if inside else None  # the very commit, in this repo: a branch of the same name proves nothing
            if first and not who:
                continue
            left -= 1
            where = f"PR {n} opened on {repo} for {_plain(ref)} at {sha[:8]}, as GitHub account {_plain((p.get('user') or {}).get('login'), 40)}, {_plain(p.get('created_at'), 30)}"
            about, more = [ref, f"{repo}#{n}"], {"number": n, "link": p.get("html_url"), "title": _plain(p.get("title"))}
            if who:
                self._write(f"{where}. {who['seat']} pushed that commit", "pr", repo, about, by=who, **more)
            elif inside:
                self._write(f"unclaimed {where}: \"{more['title']}\". No seat on this fleet pushed that commit", "pr", repo, about, key=f"pr-{n}",
                            line=f"unclaimed {where}. No seat on this fleet pushed that commit", unclaimed=True, **more)
            else:  # from a fork: somebody outside, whom nobody expects a seat behind. Its words stay on GitHub
                self._write(f"PR {n} opened on {repo} from a fork, as GitHub account {_plain((p.get('user') or {}).get('login'), 40)}, {_plain(p.get('created_at'), 30)}", "pr", repo,
                            [f"{repo}#{n}"], number=n, link=p.get("html_url"), outside=True)
        for r in new_releases:
            if left <= 0:
                break
            tag = str(r["tag_name"])
            pushed_as, who = self.tag_sent.get((repo, tag)) or ("", None)
            if who:  # a seat pushed a tag of this name: it is that seat's only when the tag on GitHub is the same object
                try:
                    got = api(f"repos/{repo}/git/ref/tags/{tag}")
                except Exception:  # no such tag on GitHub yet, as with a draft: this one waits, the rest go on
                    continue
                who = who if str(((got or {}).get("object") or {}).get("sha") or "") == pushed_as else None
            if first and not who:
                continue
            left -= 1
            said = f"release {_plain(tag)} on {repo}, as GitHub account {_plain((r.get('author') or {}).get('login'), 40)}, {_plain(r.get('published_at') or r.get('created_at'), 30)}"
            if who:
                self._write(f"{said}. {who['seat']} pushed that tag", "release", repo, [tag], tag=tag, link=r.get("html_url"), by=who)
            else:
                self._write(f"unclaimed {said}. No seat on this fleet pushed that tag", "release", repo, [tag], key=f"release-{tag}", tag=tag, link=r.get("html_url"), unclaimed=True)

    def tip(self, repo: str, branch: str, sha: str) -> None:
        """A branch tip no record names. GitHub makes a merge commit itself, so that is a merge, not somebody's push."""
        commit = self.gh.api(f"repos/{repo}/commits/{sha}")
        when = (((commit.get("commit") or {}).get("committer") or {}).get("date")) or "?"
        account = _plain((commit.get("author") or {}).get("login") or "unknown", 40)
        merged = [p for p in self.gh.api(f"repos/{repo}/commits/{sha}/pulls") if p.get("merge_commit_sha") == sha and p.get("merged_at")]
        refs = [{"ref": f"refs/heads/{branch}", "commit": sha}]
        if merged:
            n = merged[0]["number"]
            self._write(f"PR {n} merged into {_plain(branch)} at {sha[:8]} on {repo}, on GitHub as account {account}, {_plain(when, 30)}. The log has no seat for it", "merge", repo, [branch, f"{repo}#{n}"],
                        number=n, refs=refs)
            return
        self._write(f"unclaimed push: {_plain(branch)} at {sha[:8]} on {repo}, committed {_plain(when, 30)} as GitHub account {account}. No seat on this fleet sent it", "push", repo, [branch],
                    key=branch, refs=refs, unclaimed=True)

"""One repo is one repo in every clone and on every machine, and a file has one name."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from typing import Any
from unittest import mock

from tz.core import Fleet
from tz.daemon.leases import LeaseStore, apply
from tz.daemon.remote import name_machine, repo_facts
from tz.daemon.repos import FACTS, git_facts, origin_url, same_clone, seen_repos, space_name, spell


def git(cwd: str, *args: str) -> str:
    return subprocess.run(["git", "-C", cwd, "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "protocol.file.allow=always", *args], check=True, capture_output=True, text=True).stdout


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="tzr", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def repo(self, name: str, *, commit: str | None = "first", origin: str = "") -> str:
        path = os.path.join(self.tmp, name)
        os.makedirs(path)
        git(path, "init", "-q")
        if commit:
            with open(os.path.join(path, "a.py"), "w", encoding="utf-8") as fh:
                fh.write(commit)
            git(path, "add", ".")
            git(path, "commit", "-qm", commit)
        if origin:
            git(path, "remote", "add", "origin", origin)
        return path


class TestFacts(Case):
    def test_origin_urls(self) -> None:
        same = ["git@github.com:A/b.git", "https://github.com/a/b", "ssh://git@github.com:22/a/b.git/", "https://user@github.com/a/b.git"]
        self.assertEqual({origin_url(u) for u in same}, {"github.com/a/b"})
        for folder in ("/srv/b.git", "../b", "./b", "~/b", "file:///srv/b", "C:\\src\\b"):  # the same folder name on two machines is not the same repo
            self.assertEqual(origin_url(folder), "", folder)

    def test_git_is_asked_once_and_again_when_the_config_changes(self) -> None:
        path = self.repo("one", commit=None)
        common = os.path.join(path, ".git")
        self.assertEqual(git_facts(path, common), {})
        with open(os.path.join(path, "a.py"), "w", encoding="utf-8") as fh:
            fh.write("x")
        git(path, "add", ".")
        git(path, "commit", "-qm", "first")
        root = git(path, "rev-parse", "HEAD").strip()
        self.assertEqual(git_facts(path, common), {"roots": [root]})
        path_was, os.environ["PATH"] = os.environ["PATH"], self.tmp  # no git to run: the answer is the one kept
        try:
            self.assertEqual(git_facts(path, common), {"roots": [root]})
        finally:
            os.environ["PATH"] = path_was
        git(path, "remote", "add", "origin", "https://github.com/a/one")
        self.assertEqual(git_facts(path, common), {"url": "github.com/a/one", "roots": [root]})

    def test_a_copied_folder_does_not_keep_the_facts_of_the_first(self) -> None:
        path = self.repo("one", origin="https://github.com/a/one")
        git_facts(path, os.path.join(path, ".git"))
        twin = os.path.join(self.tmp, "two")
        shutil.copytree(path, twin)
        git(twin, "remote", "set-url", "origin", "https://github.com/a/two")
        self.assertEqual(git_facts(twin, os.path.join(twin, ".git"))["url"], "github.com/a/two")

    def test_a_shallow_clone_names_no_first_commit(self) -> None:
        path = self.repo("one")
        with open(os.path.join(path, "a.py"), "a", encoding="utf-8") as fh:
            fh.write("more")
        git(path, "commit", "-qam", "second")
        git(self.tmp, "clone", "-q", "--depth", "1", f"file://{path}", "thin")
        thin = os.path.join(self.tmp, "thin")
        self.assertEqual(git_facts(thin, os.path.join(thin, ".git")), {})

    def test_a_damaged_file_is_read_again(self) -> None:
        path = self.repo("one")
        common = os.path.join(path, ".git")
        good = git_facts(path, common)
        for text in ("", "{", "[]", '{"of":1}', '{"of":[1,2,3,4,5]}', "null"):
            with open(os.path.join(common, FACTS), "w", encoding="utf-8") as fh:
                fh.write(text)
            self.assertEqual(git_facts(path, common), good, text)

    def test_which_clones_are_one_repo(self) -> None:
        def same(url: str, roots: str, urls: list[str], seen: str) -> bool:
            return same_clone({"name": "x", "url": url, "roots": list(roots)}, {"names": ["y"], "urls": urls, "roots": list(seen)})

        self.assertTrue(same("h/a/b", "", ["h/a/b"], ""))
        self.assertTrue(same("", "1", ["h/a/b"], "1"))  # one side has no origin
        self.assertTrue(same("alias/a/b", "1", ["h/a/b"], "1"))  # an SSH alias, a mirror or a fork
        self.assertFalse(same("h/a/shop", "1", ["h/a/blog"], "1"))  # two projects from one template
        self.assertFalse(same("h/a/b", "1", ["h/c/b"], "2"))  # the same name only
        self.assertFalse(same("", "", [], ""))


class TestSpaces(Case):
    """`apply` as the daemon runs it, with requests as clients on several machines send them."""

    def setUp(self) -> None:
        super().setUp()
        self.fl = Fleet("f", home=self.tmp)
        self.addCleanup(self.fl.close)

    def claim(self, seat: str, repo: Any, path: str = "a.py", **more: Any) -> dict[str, Any]:
        name, more = (repo, more) if isinstance(repo, str) else (repo["name"], {**more, "git": {k: v for k, v in repo.items() if k != "name"}})
        return apply(self.fl, {"op": "acquire", "seat": seat, "paths": [path], "root": name.removesuffix("/.git"), "repo": name, "intent": "x", "ttl": 600, **more})

    def seats(self, res: dict[str, Any]) -> list[str]:
        return [o["seat"] for o in res["overlaps"]]

    def test_clones_on_two_machines_meet_and_other_repos_do_not(self) -> None:
        self.claim("ada", {"name": "/u/app/.git", "url": "h/a/app", "roots": ["1"]})
        self.assertEqual(self.seats(self.claim("bob", {"name": "pc:/home/app/.git", "url": "h/a/app"})), ["ada"])
        self.assertEqual(self.seats(self.claim("cy", {"name": "pc:/home/other/.git", "url": "h/a/other", "roots": ["2"]})), [])
        self.assertEqual(self.claim("dee", {"name": "vm:/app/.git", "roots": ["1"]}, mode="exclusive")["ok"], False)  # one file, one exclusive holder

    def test_a_repo_that_gets_its_origin_later_stays_one(self) -> None:
        self.claim("ada", {"name": "/u/app/.git", "roots": ["1"]})
        self.claim("ada", {"name": "/u/app/.git", "url": "h/a/app", "roots": ["1"]})  # a renewal carries it too
        self.assertEqual(self.seats(self.claim("bob", {"name": "pc:/app/.git", "url": "h/a/app"})), ["ada"])

    def test_a_log_and_a_client_from_before(self) -> None:
        old = self.claim("ada", "/u/app/.git")  # an older tz sends the folder alone
        grant = self.fl.state.resources.grants[old["lease"]["lease_id"]]
        self.assertEqual((grant["space"], grant["meta"]["repo"]), (space_name("/u/app/.git"), "/u/app/.git"))
        self.assertNotIn("git", grant["meta"])
        self.claim("bob", {"name": "/u/app/.git", "url": "h/a/app", "roots": ["1"]}, "b.py")
        self.assertEqual(self.seats(self.claim("cy", {"name": "pc:/app/.git", "url": "h/a/app"})), ["ada"])

    def test_two_clones_that_claimed_before_the_upgrade_become_one_repo(self) -> None:
        """Each has a space of its own in the log, named by its folder. They meet once both have said what repo they are."""
        hub, late = {"name": "/u/one/.git", "url": "h/a/app", "roots": ["1"]}, {"name": "pc:/late/.git", "url": "h/a/app", "roots": ["1"]}
        self.claim("ada", hub["name"])
        self.claim("bob", late["name"])
        self.assertEqual(self.seats(self.claim("bob", late)), [])  # nothing in the log says what /u/one is
        self.assertEqual(self.seats(self.claim("ada", hub)), ["bob"])
        self.assertEqual(self.seats(self.claim("bob", late)), ["ada"])
        self.claim("ada", hub, "b.py", mode="exclusive")
        self.assertFalse(self.claim("bob", late, "b.py")["ok"])
        self.assertEqual(self.seats(self.claim("cy", {"name": "vm:/x/.git", "url": "h/a/app"}, "a.py")), ["ada", "bob"])
        self.assertEqual(self.seats(self.claim("dee", {"name": "/u/two/.git", "url": "h/a/two", "roots": ["1"]})), [])
        from tz.core.fleet import State

        live, again = self.fl.state.resources, State.from_log("f", self.fl.path).resources
        self.assertEqual((seen_repos(again), again.one), (seen_repos(live), live.one))

    def test_two_projects_from_one_template_never_become_one(self) -> None:
        for n in "ab":
            self.claim(n, f"/u/{n}/.git")
        self.claim("a", {"name": "/u/a/.git", "url": "h/x/a", "roots": ["t"]})
        self.assertEqual(self.seats(self.claim("b", {"name": "/u/b/.git", "url": "h/x/b", "roots": ["t"]})), [])

    def test_a_folder_on_this_machine_is_asked_what_repo_it_is(self) -> None:
        """An agent here that claimed before the upgrade may not claim again for an hour."""
        path = self.repo("one", origin="git@h:a/one.git")
        self.claim("ada", os.path.join(path, ".git"))
        late = {"name": "pc:/late/.git", "url": "h/a/one", "roots": [git(path, "rev-parse", "HEAD").strip()]}
        self.assertEqual(self.seats(self.claim("bob", {**late, "name": "pc:/o/.git", "url": "h/a/other", "roots": ["9"]})), [])
        self.assertEqual(self.seats(self.claim("bob", late)), ["ada"])

    def test_a_daemon_from_before_can_read_the_request(self) -> None:
        """After an upgrade the old daemon still runs. It takes `repo` as a string and `space` as an id."""
        path, sent = self.repo("one", origin="git@h:a/one.git"), []
        store = LeaseStore("g", home=self.tmp)
        store._do = lambda req: sent.append(req) or {"ok": True, "overlaps": [], "lease": {}}  # type: ignore[method-assign, func-returns-value]
        store.acquire("ada", None, ["a.py"], "x", path)
        self.assertEqual((sent[0]["repo"], sent[0]["git"]["url"]), (os.path.join(path, ".git"), "h/a/one"))

    def test_one_renewal_carries_what_the_clone_says_and_who_holds_the_file(self) -> None:
        """The edit hook claimed a file, then the agent claims it itself, just as its clone gets an origin. Both must land."""
        bare, whole = {"name": "/u/app/.git", "roots": ["1"]}, {"name": "/u/app/.git", "url": "h/a/app", "roots": ["1"]}
        self.claim("ada", bare, soft=True, hook="s-1", pid=os.getpid(), harness="claude")
        [grant] = self.fl.state.resources.grants.values()
        self.assertEqual({k: grant["meta"].get(k) for k in ("hook", "pid", "harness", "git", "repo")}, {"hook": "s-1", "pid": os.getpid(), "harness": "claude", "git": {"roots": ["1"]}, "repo": "/u/app/.git"})
        self.claim("ada", whole)
        [grant] = self.fl.state.resources.grants.values()
        self.assertEqual({k: grant["meta"].get(k) for k in ("hook", "pid", "git")}, {"hook": None, "pid": None, "git": {"url": "h/a/app", "roots": ["1"]}})
        self.assertEqual(self.seats(self.claim("bob", {"name": "pc:/app/.git", "url": "h/a/app"})), ["ada"])

    def test_the_log_alone_rebuilds_it_and_each_fact_is_written_once(self) -> None:
        for n in range(3):
            self.claim("ada", {"name": "/u/app/.git", "url": "h/a/app", "roots": ["1"]}, f"{n}.py")
        self.claim("bob", {"name": "pc:/app/.git", "url": "alias/a/app", "roots": ["1"]}, "9.py")
        grants = list(self.fl.state.resources.grants.values())
        self.assertEqual([g["meta"].get("git") for g in grants], [{"url": "h/a/app", "roots": ["1"]}, None, None, {"url": "alias/a/app", "roots": ["1"]}])
        self.assertEqual(len({g["space"] for g in grants}), 1)
        from tz.core.fleet import State

        again = State.from_log("f", self.fl.path).resources
        self.assertEqual(seen_repos(again), seen_repos(self.fl.state.resources))
        self.assertEqual(seen_repos(again), {grants[0]["space"]: {"names": ["/u/app/.git", "pc:/app/.git"], "urls": ["h/a/app", "alias/a/app"], "roots": ["1"]}})

    def test_odd_facts_from_a_client_are_dropped(self) -> None:
        for repo in ({"name": "/u/x/.git", "url": 5, "roots": "1"}, {"name": "/u/x/.git", "roots": [None]}, {"name": "/u/x/.git", "roots": ["1"] * 99}):
            self.assertTrue(self.claim("ada", repo)["ok"])
        self.assertTrue(apply(self.fl, {"op": "acquire", "seat": "ada", "paths": ["q"], "repo": {"name": 3}, "git": 3, "ttl": 60})["ok"])
        self.assertEqual({k: v for k, v in seen_repos(self.fl.state.resources)[space_name("/u/x/.git")].items() if k != "names"}, {"urls": [], "roots": []})  # type: ignore[index]

    def test_a_large_log_costs_a_claim_little(self) -> None:
        for n in range(3000):
            self.fl.state.resources.grants[f"g{n}"] = {"id": f"g{n}", "space": "s", "meta": {"repo": "/u/z/.git"}, "holder": "z", "scope": "z", "released_seq": 1, "expires_ms": 0, "board": None, "etag": None, "produces": [], "sub": None}
        seen_repos(self.fl.state.resources)
        start = time.perf_counter()
        for _ in range(1000):
            seen_repos(self.fl.state.resources)
        self.assertLess(time.perf_counter() - start, 0.5)  # each grant is read once, not on every claim


class TestSpelling(Case):
    def test_a_path_is_spelled_as_the_disk_has_it(self) -> None:
        path = self.repo("one")
        os.makedirs(os.path.join(path, "Src"))
        with open(os.path.join(path, "Src", "Main.py"), "w", encoding="utf-8"):
            pass
        blind = os.path.exists(os.path.join(path, ".GIT"))
        self.assertEqual(spell(path, "src/main.py"), "Src/Main.py" if blind else "src/main.py")
        self.assertEqual(spell(path, "src/New.py"), "Src/New.py" if blind else "src/New.py")  # not there yet: as typed, in the real folder
        self.assertEqual(spell(path, "Src/Main.py"), "Src/Main.py")
        self.assertEqual(spell(path, "gpu://Lab/1"), "gpu://Lab/1")
        self.assertEqual(spell(path, "caf\u0065\u0301.py"), "caf\u00e9.py")

    @unittest.skipUnless(os.path.exists(__file__.swapcase()), "this disk tells README.md from readme.md")
    def test_two_agents_typing_one_file_two_ways_meet(self) -> None:
        path = self.repo("one")
        store = LeaseStore("f", home=self.tmp)
        store.acquire("ada", None, [spell(path, "a.py")], "x", path, ttl=600)
        self.assertEqual([o["seat"] for o in store.acquire("bob", None, [spell(path, "A.PY")], "y", path, ttl=600)["overlaps"]], ["ada"])


class TestMachines(Case):
    def test_each_machine_gets_one_name_and_keeps_it(self) -> None:
        a, b = "a" * 16, "b" * 16
        with mock.patch("tz.daemon.remote.short_host", return_value="here"):
            self.assertEqual(name_machine(self.tmp, a, "mac"), ("here", "mac"))
        self.assertEqual(name_machine(self.tmp, b, "Mac"), ("here", "Mac-2"))
        self.assertEqual(name_machine(self.tmp, a, "renamed"), ("here", "mac"))
        self.assertEqual(name_machine(self.tmp, "c" * 16, "here")[1], "here-2")
        self.assertEqual(name_machine(self.tmp, "d" * 16, "a:/b c\n")[1], "abc")
        with open(os.path.join(self.tmp, "machines.json"), encoding="utf-8") as fh:
            self.assertEqual(len(json.load(fh)), 5)

    def test_a_folder_that_was_not_paired_says_which_machine_it_is_on(self) -> None:
        path = self.repo("one")
        link = {"here": "pc", "there": "mac"}
        self.assertEqual(repo_facts(path)["name"], os.path.join(path, ".git"))  # type: ignore[index]
        self.assertEqual(repo_facts(path, link)["name"], f"pc:{os.path.join(path, '.git')}")  # type: ignore[index]


if __name__ == "__main__":
    unittest.main()

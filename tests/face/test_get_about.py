import json
import os
import subprocess
import sys
import time

from tz.daemon.autostart import resolve_repo_fleet

from . import test_world_cli as base  # a class imported by name would run its tests twice


class GetOnADaemon(base.WorldTest):
    def test_put_explains_implicit_scope_overflow_without_dropping_paths(self) -> None:
        repo, home = os.path.join(self.tmp, 'repo'), os.path.join(self.tmp, 'home')
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)

        def tz(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, '-m', 'tz', *args], cwd=repo,
                                  env={**self._env(home, 'ann'), 'TZ_HOME': home},
                                  capture_output=True, text=True, timeout=20)

        for i in range(64):
            open(os.path.join(repo, f'new{i}'), 'x').close()
        self.assertEqual(tz('put', 'plan/ok', 'first').returncode, 0)
        self._track(resolve_repo_fleet(repo)[0], home)
        open(os.path.join(repo, 'extra'), 'x').close()
        refused = tz('put', 'plan/overflow', 'second')
        self.assertEqual(refused.returncode, 2)
        self.assertIn('65 changed paths', refused.stderr)
        self.assertIn('--about', refused.stderr)
        self.assertEqual(tz('get', 'plan/overflow').returncode, 1)
        self.assertEqual(tz('put', 'plan/overflow', 'second', '--about', 'extra').returncode, 0)
        self.assertEqual(tz('get', 'plan/overflow', '--about', 'extra').returncode, 0)

    def test_get_lists_a_key_prefix_without_the_slash(self) -> None:
        repo, home = os.path.join(self.tmp, 'repo'), os.path.join(self.tmp, 'home')
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)

        def tz(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, '-m', 'tz', *args], cwd=repo, env={**self._env(home, 'ann'), 'TZ_HOME': home},
                                  capture_output=True, text=True, encoding='utf-8', timeout=20)

        for key in ('finding/dogfood-gc-1', 'finding/dogfood-gc-2', 'finding/other'):
            self.assertEqual(tz('put', key, 'text ' + key).returncode, 0)
        self._track(resolve_repo_fleet(repo)[0], home)
        keys = lambda r: sorted(line.split('\t')[0] for line in r.stdout.splitlines() if '\t' in line)  # noqa: E731
        listed = tz('get', 'finding/dogfood')
        self.assertEqual((listed.returncode, keys(listed)), (0, ['finding/dogfood-gc-1', 'finding/dogfood-gc-2']), listed.stderr)
        self.assertEqual(keys(tz('get', 'finding/')), ['finding/dogfood-gc-1', 'finding/dogfood-gc-2', 'finding/other'])
        none = tz('get', 'finding/nope')
        self.assertEqual((none.returncode, none.stdout), (1, ''))
        self.assertIn('nothing matches finding/nope', none.stderr)
        self.assertEqual(tz('put', 'finding/dogfood', 'exact').returncode, 0)  # an exact key that prefixes others prints alone
        exact = tz('get', 'finding/dogfood')
        self.assertEqual((exact.returncode, keys(exact)), (0, ['finding/dogfood']), exact.stdout)

    def test_an_exact_key_named_like_a_path_prints_its_value_alone(self) -> None:
        repo, home = os.path.join(self.tmp, 'repo'), os.path.join(self.tmp, 'home')
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)

        def tz(seat: str, *args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, '-m', 'tz', *args], cwd=repo, env={**self._env(home, seat), 'TZ_HOME': home},
                                  capture_output=True, text=True, encoding='utf-8', timeout=20)

        self.assertEqual(tz('bob', 'claim', 'code/x.py', 'pricing').returncode, 0)
        self._track(resolve_repo_fleet(repo)[0], home)
        self.assertEqual(tz('bob', 'claim', 'code/y.py', 'pricing').returncode, 0)
        self.assertEqual(tz('ann', 'put', 'code/x.py', 'def price():\n    return 1').returncode, 0)
        for flags in (['--full'], []):  # a script that reads one key gets the value and nothing after it
            got = tz('ann', 'get', 'code/x.py', *flags)
            self.assertEqual((got.returncode, got.stdout), (0, 'code/x.py\tdef price():\n    return 1\n'), got.stderr)
        about = tz('ann', 'get', '--about', 'code/x.py')  # who holds the path is still one flag away
        self.assertIn('claim/bob/code/x.py', about.stdout)
        path = tz('ann', 'get', 'code/y.py')  # a path with no key of its name still shows its claims
        self.assertIn('claim/bob/code/y.py', path.stdout)

    def test_about_narrows_a_key_never_word_searches_and_lapsed_claims_say_so(self) -> None:
        repo, home = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "home")
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)

        def tz(agent: str, *args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, "-m", "tz", *args], cwd=repo, env={**self._env(home, agent), "TZ_HOME": home}, capture_output=True, text=True, encoding="utf-8", timeout=20)

        self.assertEqual(tz("alice", "claim", "a.txt", "edit a", "--ttl", "1").returncode, 0)
        self._track(resolve_repo_fleet(repo)[0], home)
        self.assertEqual(tz("bob", "put", "contract/app", "POST /x", "--about", "a.txt").returncode, 0)
        self.assertEqual(tz("bob", "put", "contract/db", "schema v2 txt", "--about", "b.txt").returncode, 0)

        both = tz("bob", "get", "contract/", "--about", "a.txt")
        self.assertEqual([line.split("\t")[0] for line in both.stdout.splitlines()], ["contract/app"])
        missing = tz("bob", "get", "--about", "future.txt")  # a top-level file not on disk: still a file, not the words "future" and "txt"
        self.assertEqual((missing.returncode, missing.stdout), (1, ""), missing.stderr)

        time.sleep(2)  # alice's lease lapses; her claim record stays until tz done
        self.assertEqual(tz("carol", "claim", "a.txt", "edit a too").returncode, 0)
        rows = {r["key"]: r for r in map(json.loads, tz("bob", "get", "a.txt", "--jsonl").stdout.splitlines())}
        self.assertEqual((rows["claim/alice/a.txt"].get("lapsed"), rows["claim/alice/a.txt"].get("held_by")), (True, ["carol"]))
        self.assertNotIn("lapsed", rows["claim/carol/a.txt"])
        self.assertIn("(lapsed; carol holds it now. Wait: tz wait a.txt)", tz("bob", "get", "a.txt").stdout)  # tz claim would exit 3 while carol holds it
        self.assertIn("(lapsed: tz claim b.txt to take it again)", self._lapse(tz, "b.txt"))

        worker = [sys.executable, "-c", "import os; from tz.cli.verbs import _rpc; _rpc(os.environ['TZ_FLEET'], os.environ['TZ_HOME'], [('acquire_resource', {'scope': 'exp://l3', 'note': 'gpu run', 'ttl_ms': 60000})])"]
        env = {**self._env(home, "worker"), "TZ_HOME": home, "TZ_FLEET": resolve_repo_fleet(repo)[0]}
        self.assertEqual(subprocess.run(worker, cwd=repo, env=env, capture_output=True, timeout=20).returncode, 0)
        uri = tz("bob", "get", "exp://l3")  # a worker's grant has no claim/ record, and it is no key
        self.assertEqual(uri.returncode, 0, uri.stderr)
        self.assertIn("worker holds exp://l3 (advisory grant, no claim record", uri.stdout)

    def test_root_grant_is_not_an_answer_to_an_unrelated_key(self) -> None:
        repo, home = os.path.join(self.tmp, 'repo'), os.path.join(self.tmp, 'home')
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)

        def tz(agent: str, *args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, '-m', 'tz', *args], cwd=repo,
                                  env={**self._env(home, agent), 'TZ_HOME': home},
                                  capture_output=True, text=True, timeout=20)

        self.assertEqual(tz('bob', 'put', 'contract/plan', 'ship').returncode, 0)
        self._track(resolve_repo_fleet(repo)[0], home)
        self.assertEqual(tz('alice', 'claim', '.', 'review checkout').returncode, 0)
        missing = tz('bob', 'get', 'contract/absent', '--jsonl')
        self.assertEqual((missing.returncode, missing.stdout), (1, ''))
        actual = tz('bob', 'get', 'contract/plan', '--jsonl')
        self.assertEqual(json.loads(actual.stdout)['key'], 'contract/plan')
        self.assertNotIn('holds .', tz('bob', 'get', 'contract/', '--full').stdout)
        os.mkdir(os.path.join(repo, 'src'))
        for query in [('a.txt',), ('src/future.py',), ('./contract/absent',), ('--about', 'contract/absent')]:
            result = tz('bob', 'get', *query)
            self.assertIn('alice holds .', result.stdout, (query, result.stderr))
        # Scopes are relative to the worktree, even when invoked from a subdirectory.
        os.mkdir(os.path.join(repo, 'docs'))
        open(os.path.join(repo, 'src', 'x.py'), 'x').close()
        base._git(repo, 'add', 'src/x.py')
        base._git(repo, 'commit', '-qm', 'pin x')
        # Moving a directory must not hide a holder of the old indexed path,
        # even without any published facts or narrower grants.
        os.rename(os.path.join(repo, 'src'), os.path.join(repo, 'pending'))
        for scope in ('src/x.py', 'src/x.py#f', 'src/*'):
            with self.subTest(indexed=scope):
                self.assertIn('alice holds .', tz('bob', 'get', scope).stdout)
        os.rename(os.path.join(repo, 'pending'), os.path.join(repo, 'src'))
        self.assertEqual(tz('bob', 'put', 'fact/x', 'tracked', '--about', 'src/x.py').returncode, 0)
        for target in ('src/x.py', 'src/future.py', 'src/', 'a.txt', 'src'):
            nested = subprocess.run([sys.executable, '-m', 'tz', 'get', target], cwd=os.path.join(repo, 'docs'),
                                    env={**self._env(home, 'bob'), 'TZ_HOME': home},
                                    capture_output=True, text=True, timeout=20)
            self.assertIn('alice holds .', nested.stdout, (target, nested.stderr))
        # A file pinned in a different checkout may not exist in this one.
        os.rename(os.path.join(repo, 'src'), os.path.join(repo, 'moved'))
        self.assertIn('alice holds .', tz('bob', 'get', 'src/x.py').stdout)
        # The original pin falls beyond first the 12 displayed bodies and
        # then the 20 search hits. Neither bound may erase the conflict.
        for i in range(1, 22):
            self.assertEqual(tz('bob', 'put', f'comment/{i}', 'newer', '--about', 'src/x.py').returncode, 0)
            if i in (11, 12, 20, 21):
                with self.subTest(newer=i):
                    self.assertIn('alice holds .', tz('bob', 'get', 'src/x.py', '--full').stdout)
        self.assertEqual(tz('alice', 'done', '.').returncode, 0)
        self.assertEqual(tz('alice', 'claim', './*', 'all paths', '--mode', 'exclusive').returncode, 0)
        self.assertEqual(tz('bob', 'get', 'contract/absent').returncode, 1)
        self.assertNotIn('holds', tz('bob', 'get', 'contract/plan').stdout)
        self.assertEqual(tz('alice', 'done', './*').returncode, 0)
        self.assertEqual(tz('alice', 'claim', '.', 'review checkout').returncode, 0)
        # A specific grant is evidence even if its top directory isn't on disk yet.
        self.assertEqual(tz('alice', 'claim', 'newdir/file', 'new module').returncode, 0)
        future = tz('bob', 'get', 'newdir/file')
        self.assertIn('alice holds .', future.stdout)
        self.assertIn('newdir/file', future.stdout)

    def _lapse(self, tz, path: str) -> str:  # type: ignore[no-untyped-def]
        with open(os.path.join(self.tmp, "repo", path), "w", encoding="utf-8") as fh:
            fh.write("x\n")
        self.assertEqual(tz("erin", "claim", path, "short", "--ttl", "1").returncode, 0)
        time.sleep(2)
        return tz("bob", "get", path).stdout

    def test_raw_round_trips_a_file_and_a_prefix_wait_names_the_key(self) -> None:
        repo, home = os.path.join(self.tmp, 'repo'), os.path.join(self.tmp, 'home')
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)
        env = lambda who: {**self._env(home, who), 'TZ_HOME': home}  # noqa: E731

        def tz(who: str, *args: str) -> subprocess.CompletedProcess[bytes]:
            return subprocess.run([sys.executable, '-m', 'tz', *args], cwd=repo, env=env(who), capture_output=True, timeout=20)

        src = os.path.join(self.tmp, 'rules.py')
        body = b'  first\n\tsecond caf\xc3\xa9\r\n\nlast   \n'
        with open(src, 'wb') as fh:
            fh.write(body)
        self.assertEqual(tz('ann', 'put', 'rules/pricing.py', '--file', src).returncode, 0)
        self._track(resolve_repo_fleet(repo)[0], home)
        got = tz('bob', 'get', 'rules/pricing.py', '--raw')
        self.assertEqual((got.returncode, got.stdout, got.stderr.count(b'\n')), (0, body, 0), got.stderr)  # no at: stamp
        self.assertEqual(tz('bob', 'get', 'rules/nope', '--raw').returncode, 1)
        self.assertEqual(tz('bob', 'get', 'rules/', '--raw').returncode, 2)
        waiter = subprocess.Popen([sys.executable, '-m', 'tz', 'wait', 'rules/', '--timeout', '15'], cwd=repo, env=env('cy'),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8')
        time.sleep(1)
        self.assertEqual(tz('ann', 'put', 'rules/tax', '8').returncode, 0)
        out, err = waiter.communicate(timeout=20)
        self.assertEqual(waiter.returncode, 0, err)
        key, seq = out.split()[2:4]
        self.assertEqual(key, 'rules/tax')
        self.assertEqual(tz('ann', 'put', 'rules/fee', '2').returncode, 0)  # made between two waits: --since still sees it
        late = subprocess.run([sys.executable, '-m', 'tz', 'wait', 'rules/', '--since', seq, '--timeout', '5'], cwd=repo, env=env('cy'),
                              capture_output=True, text=True, encoding='utf-8', timeout=20)
        self.assertEqual((late.returncode, late.stdout.split()[2]), (0, 'rules/fee'), late.stderr)

    def test_wait_for_releases_only_when_every_name_has_its_key(self) -> None:
        repo, home = os.path.join(self.tmp, 'repo'), os.path.join(self.tmp, 'home')
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)
        env = lambda who: {**self._env(home, who), 'TZ_HOME': home}  # noqa: E731

        def tz(who: str, *args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, '-m', 'tz', *args], cwd=repo, env=env(who), capture_output=True, text=True, encoding='utf-8', timeout=30)

        self.assertEqual(tz('a', 'put', 'rep/17/a', 'clean').returncode, 0)
        self._track(resolve_repo_fleet(repo)[0], home)
        waiter = subprocess.Popen([sys.executable, '-m', 'tz', 'wait', 'rep/17/', '--for', 'a,b,c', '--value', 'clean', '--timeout', '20'], cwd=repo, env=env('a'),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8')
        self.assertEqual(tz('b', 'put', 'rep/17/b', 'clean').returncode, 0)
        self.assertEqual(tz('c', 'put', 'rep/17/c', 'dirty').returncode, 0)
        time.sleep(1.5)
        self.assertIsNone(waiter.poll())  # c is not clean yet
        self.assertEqual(tz('c', 'put', 'rep/17/c', 'clean').returncode, 0)
        out, err = waiter.communicate(timeout=25)
        self.assertEqual(waiter.returncode, 0, err)
        word, prefix, seq = out.split()[1:4]
        self.assertEqual((word, prefix), ('wait', 'rep/17/'))
        again = tz('a', 'wait', 'rep/17/', '--for', 'a,b,c', '--since', seq, '--timeout', '1')  # reused keys: only writes after seq count
        self.assertEqual((again.returncode, again.stdout), (1, ''))
        self.assertIn('still waiting on a, b, c', again.stderr)
        short = tz('a', 'wait', 'rep/18/', '--for', 'a,b', '--timeout', '1')
        self.assertEqual(short.returncode, 1)
        self.assertIn('rep/18/ still waiting on a, b after 1s', short.stderr)
        self.assertEqual(tz('a', 'wait', 'rep/18', '--for', 'a', '--timeout', '1').returncode, 2)  # --for needs a prefix/
        self.assertEqual(tz('a', 'wait', 'rep/18/', '--value', 'clean', '--timeout', '1').returncode, 2)

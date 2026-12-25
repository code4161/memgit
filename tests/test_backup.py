"""Local backup: off by default, incremental, one run at a time, and it restores.

0.22 backed up by itself, and parallel sessions deleted each other's archives and then the
last good one (measured 2026-12-25). TestParallel and TestKilled reproduce that situation
with real processes.
"""
import gzip
import json
import os
import signal
import subprocess
import sys
import time
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from memgit import backup as bk
from memgit.models import Mnemonic
from memgit.repo import Repository

CORE = Path(__file__).resolve().parents[1]


def _add(repo, slug, rule=None, commit=True):
    repo.add(Mnemonic(type_code='lx', slug=slug, rule=rule or f'lesson {slug}', project='P',
                      body=f'body of {slug}, naïve ✓\nsecond line', timestamp=datetime.now(timezone.utc)))
    if commit:
        repo.commit(message=f'save: {slug}', trigger='explicit')


@pytest.fixture
def repo(tmp_path):
    r = Repository.init(tmp_path / 'store')
    for i in range(12):
        _add(r, f'm{i}')
    return r


@pytest.fixture
def dest(tmp_path):
    d = tmp_path / 'dest'
    d.mkdir()
    return d


def _on(repo, dest):
    folder = bk.folder_of(bk.turn_on(repo, dest))
    ok, msg = bk.run_backup(repo)
    assert ok, msg
    return folder


def _packs(folder):
    return sorted(p for p in folder.glob('*.mgbackup'))


def _objects(repo):
    return {p.parent.name + p.name: gzip.decompress(p.read_bytes())
            for p in (repo.path / 'objects').rglob('*') if p.is_file()}


def _same(repo, folder, to):
    bk.restore(folder, to)
    got = Repository(to / '.memgit')
    assert got.get_index() == repo.get_index()
    assert bk._refs(got) == bk._refs(repo)
    assert got.fsck(full=True) == []
    mine = _objects(repo)
    assert all(mine[k] == v for k, v in _objects(got).items())
    return got


class TestOffByDefault:
    def test_a_new_store_never_backs_up(self, repo, tmp_path, monkeypatch):
        home = tmp_path / 'home'
        (home / 'Dropbox').mkdir(parents=True)
        monkeypatch.setenv('HOME', str(home))
        assert bk.read_config(repo).enabled is False
        assert bk.maybe_auto_backup(repo) is None
        assert list((home / 'Dropbox').iterdir()) == []
        assert not (repo.path / 'backup.lock').exists()
        assert bk.status_line(repo) is None

    def test_run_refuses_while_off(self, repo):
        ok, msg = bk.run_backup(repo)
        assert not ok and 'off' in msg

    def test_an_upgraded_store_stops_and_says_so_once_settled(self, repo):
        (repo.path / 'backup.json').write_text(json.dumps(
            {'last_ok': '2026-12-24T04:03:10+00:00', 'last_target': '/x/memgit-backup',
             'disabled': False, 'pinned': None}))
        assert bk.maybe_auto_backup(repo) is None
        raw = json.loads((repo.path / 'backup.json').read_text())
        assert raw['disabled'] is True          # a 0.22 process still running obeys this
        assert 'off' in bk.status_line(repo) and bk.read_config(repo).old_target == '/x/memgit-backup'
        bk.turn_off(repo)
        assert bk.status_line(repo) is None

    def test_someone_who_had_turned_it_off_hears_nothing(self, repo):
        (repo.path / 'backup.json').write_text(json.dumps(
            {'last_ok': '2026-12-24T04:03:10+00:00', 'disabled': True}))
        assert bk.status_line(repo) is None

    def test_on_needs_an_existing_folder_outside_the_store(self, repo, tmp_path):
        for bad in (tmp_path / 'nope', repo.path, repo.path / 'objects', repo.path.parent):
            with pytest.raises(bk.BackupError):
                bk.turn_on(repo, bad)
        assert bk.read_config(repo).enabled is False


class TestIncremental:
    def test_round_trip(self, repo, dest, tmp_path):
        _same(repo, _on(repo, dest), tmp_path / 'back')

    def test_only_new_history_is_written_and_old_packs_never_change(self, repo, dest, tmp_path):
        folder = _on(repo, dest)
        first = _packs(folder)[0]
        before = (first.read_bytes(), first.stat().st_mtime_ns)
        for i in range(3):
            _add(repo, f'later{i}')
            assert bk.run_backup(repo)[0]
        packs = _packs(folder)
        assert len(packs) == 4 and '-full-' in packs[0].name
        assert all('-add-' in p.name for p in packs[1:])
        assert sum(k == 'ck' for k, _, _ in bk._read_pack(packs[1])) == 1
        assert (first.read_bytes(), first.stat().st_mtime_ns) == before
        assert len(_same(repo, folder, tmp_path / 'back').list()) == 15

    def test_nothing_new_writes_nothing(self, repo, dest):
        folder = _on(repo, dest)
        ok, msg = bk.run_backup(repo)
        assert ok and 'nothing new' in msg and len(_packs(folder)) == 1

    def test_uncommitted_threads_edits_and_removals(self, repo, dest, tmp_path):
        folder = _on(repo, dest)
        repo.thread_create('side')
        repo.thread_switch('side')
        _add(repo, 'on-side')
        repo.thread_switch('main')
        _add(repo, 'm1', rule='changed')
        repo.remove('m2')
        _add(repo, 'staged-only', commit=False)
        assert bk.run_backup(repo)[0]
        got = _same(repo, folder, tmp_path / 'back')
        assert got.get('staged-only') and got.get('m2') is None and got.get('m1').rule == 'changed'
        assert got.head_sha('side') == repo.head_sha('side')

    def test_after_a_squash_a_full_pack_starts_a_new_chain(self, repo, dest, tmp_path):
        folder = _on(repo, dest)
        old = _packs(folder)[0].read_bytes()
        repo.squash(3)
        repo.gc()
        _add(repo, 'after-squash')
        assert bk.run_backup(repo)[0]
        packs = _packs(folder)
        assert '-full-' in packs[-1].name and packs[0].read_bytes() == old
        _same(repo, folder, tmp_path / 'back')

    def test_a_missing_pack_starts_a_new_full_one(self, repo, dest, tmp_path):
        folder = _on(repo, dest)
        _packs(folder)[0].unlink()
        assert bk.run_backup(repo)[0]
        assert '-full-' in _packs(folder)[0].name
        _same(repo, folder, tmp_path / 'back')

    def test_a_pack_icloud_evicted_still_counts(self, repo, dest):
        folder = _on(repo, dest)
        p = _packs(folder)[0]
        p.rename(folder / f'.{p.name}.icloud')
        _add(repo, 'more')
        assert bk.run_backup(repo)[0]
        assert [q.name[:10] for q in _packs(folder)] == ['000002-add']

    def test_a_copy_leaves_the_settings_alone(self, repo, dest, tmp_path):
        ok, msg = bk.write_copy(repo, dest)
        assert ok, msg
        assert bk.read_config(repo).enabled is False and not (repo.path / 'backup-last.json').exists()
        _same(repo, dest, tmp_path / 'back')


class TestNoSecrets:
    def test_cloud_sign_in_is_never_copied(self, repo, dest, tmp_path):
        (repo.path / 'cloud').mkdir(exist_ok=True)
        (repo.path / 'cloud' / 'credentials.json').write_text('{"private_key": "SENTINEL-KEY"}')
        folder = _on(repo, dest)
        for p in folder.iterdir():
            data = gzip.decompress(p.read_bytes()) if p.suffix == '.mgbackup' else p.read_bytes()
            assert b'SENTINEL-KEY' not in data and b'credentials' not in data
        assert not (_same(repo, folder, tmp_path / 'back').path / 'cloud').exists()

    @pytest.mark.skipif(os.name == 'nt', reason='POSIX modes')
    def test_packs_are_private_to_the_user(self, repo, dest):
        assert _packs(_on(repo, dest))[0].stat().st_mode & 0o077 == 0


class TestFailure:
    def _fail(self, repo, folder, text):
        ok, msg = bk.run_backup(repo)
        assert not ok and text in msg, msg
        assert not list(folder.glob('.*'))
        return bk.read_last(repo)

    def test_a_failed_run_leaves_the_chain_usable(self, repo, dest, tmp_path, monkeypatch):
        folder = _on(repo, dest)
        good = _packs(folder)
        _add(repo, 'more')
        with monkeypatch.context() as m:
            m.setattr(bk.os, 'replace', _boom_on_pack(os.replace))
            last = self._fail(repo, folder, 'disk gone')
        assert last.failures == 1 and last.ok_at and _packs(folder) == good
        assert bk.run_backup(repo)[0] and bk.read_last(repo).failures == 0
        _same(repo, folder, tmp_path / 'back')

    def test_it_will_not_fill_the_disk(self, repo, dest, monkeypatch):
        folder = _on(repo, dest)
        _add(repo, 'more')
        usage = namedtuple('usage', 'total used free')
        monkeypatch.setattr(bk.shutil, 'disk_usage', lambda p: usage(10, 9, 1000))
        self._fail(repo, folder, 'GB free')

    def test_an_unplugged_drive_is_not_recreated(self, repo, dest):
        bk.turn_on(repo, dest)
        dest.rmdir()
        ok, msg = bk.run_backup(repo)
        assert not ok and 'not available' in msg and not dest.exists()

    def test_a_damaged_source_object_is_not_backed_up_as_good(self, repo, dest):
        sha = repo.get_index()['m3']
        with gzip.open(repo.store._obj_path(sha), 'wt') as f:
            f.write('mnem\nnot what was stored')
        folder = bk.folder_of(bk.turn_on(repo, dest))
        self._fail(repo, folder, 'does not match its id')
        assert _packs(folder) == []

    def test_retries_back_off_and_a_long_failure_reaches_the_digest(self, repo, dest):
        _on(repo, dest)
        now = datetime.now(timezone.utc)
        ago = lambda h: (now - timedelta(hours=h)).isoformat()
        assert not bk.is_due(bk.Last(ok_at=ago(23))) and bk.is_due(bk.Last(ok_at=ago(25)))
        assert not bk.is_due(bk.Last(attempt_at=ago(.5), failures=1))
        assert bk.is_due(bk.Last(attempt_at=ago(1.5), failures=1))
        assert not bk.is_due(bk.Last(attempt_at=ago(20), failures=99))
        assert bk.is_due(bk.Last(attempt_at=ago(25), failures=99))
        assert bk.status_line(repo) is None
        bk.write_last(repo, bk.Last(ok_at=ago(80), attempt_at=ago(1), failures=4, error='no room'))
        assert 'no room' in bk.status_line(repo)

    def test_off_during_a_run_stays_off_and_keeps_nothing(self, repo, dest, monkeypatch):
        folder = bk.folder_of(bk.turn_on(repo, dest))
        real = bk._records

        def records(*a):
            yield from real(*a)
            bk.turn_off(repo)
        monkeypatch.setattr(bk, '_records', records)
        ok, msg = bk.run_backup(repo)
        assert not ok and 'turned off' in msg
        assert bk.read_config(repo).enabled is False and _packs(folder) == []


def _boom_on_pack(real):
    def replace(src, dst):
        if str(dst).endswith('.mgbackup'):
            raise OSError('disk gone')
        return real(src, dst)
    return replace


class TestDamage:
    def test_every_kind_of_damage_is_found(self, repo, dest, tmp_path):
        folder = _on(repo, dest)
        _add(repo, 'more')
        bk.run_backup(repo)
        assert bk.verify(folder)['packs'] == 2
        first, second = _packs(folder)
        whole = first.read_bytes()
        for cut in (0, 1, len(whole) // 2, len(whole) - 1):
            first.write_bytes(whole[:cut])
            with pytest.raises(bk.BackupError):
                bk.verify(folder)
        for at in range(10, len(whole), max(1, len(whole) // 60)):
            first.write_bytes(whole[:at] + bytes([whole[at] ^ 0x40]) + whole[at + 1:])
            with pytest.raises(bk.BackupError):
                bk.verify(folder)
        first.unlink()
        with pytest.raises(bk.BackupError, match='missing'):
            bk.verify(folder)
        with pytest.raises(bk.BackupError):
            bk.restore(folder, tmp_path / 'back')
        assert [p.name for p in tmp_path.iterdir() if 'back' in p.name] == []
        first.write_bytes(whole)
        assert bk.verify(folder)['packs'] == 2

    def test_restore_never_writes_over_anything(self, repo, dest):
        folder = _on(repo, dest)
        with pytest.raises(bk.BackupError, match='not empty'):
            bk.restore(folder, repo.path.parent)

    def test_a_ref_name_cannot_leave_the_store(self, repo, dest, tmp_path):
        p = _packs(_on(repo, dest))[0]
        head, rest = gzip.decompress(p.read_bytes()).split(b'\n', 1)
        doc = json.loads(head)
        doc['refs']['../../escaped'] = repo.head_sha()
        p.write_bytes(gzip.compress(json.dumps(doc).encode() + b'\n' + rest))
        with pytest.raises(bk.BackupError, match='bad ref'):
            bk.restore(p, tmp_path / 'back')


RUN = ('import sys; from pathlib import Path; from memgit.repo import Repository; '
       'from memgit import backup as b; r = Repository(Path(sys.argv[1])); ')


def _spawn(repo, code):
    env = {**os.environ, 'PYTHONPATH': str(CORE)}
    return subprocess.Popen([sys.executable, '-c', RUN + code, str(repo.path)], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


class TestParallel:
    def test_many_session_ends_at_once_make_one_backup(self, repo, dest, tmp_path):
        folder = bk.folder_of(bk.turn_on(repo, dest))
        procs = [_spawn(repo, 'print(b.maybe_auto_backup(r))') for _ in range(8)]
        out = [p.communicate(timeout=60) for p in procs]
        assert all(p.returncode == 0 for p in procs), out
        assert sum('new objects' in o for o, _ in out) == 1, out
        assert len(_packs(folder)) == 1 and not list(folder.glob('.*'))
        assert bk.read_last(repo).failures == 0
        _same(repo, folder, tmp_path / 'back')

    def test_saves_during_backups_lose_nothing(self, repo, dest, tmp_path):
        folder = _on(repo, dest)
        procs = [_spawn(repo, '[b.run_backup(r) for _ in range(12)]') for _ in range(3)]
        for i in range(25):
            _add(repo, f'busy{i}')
        for p in procs:
            assert p.wait(60) == 0, p.stderr.read()
        ok, msg = bk.run_backup(repo)
        assert ok, msg
        assert bk.read_last(repo).failures == 0
        _same(repo, folder, tmp_path / 'back')


@pytest.mark.skipif(os.name == 'nt', reason='SIGKILL')
class TestKilled:
    def test_a_killed_run_frees_the_lock_and_costs_nothing(self, repo, dest, tmp_path):
        folder = _on(repo, dest)
        good = _packs(folder)[0].read_bytes()
        _add(repo, 'more')
        p = _spawn(repo, 'import time\nreal = b._read_pack\n'
                         'def slow(x):\n    print("ready", flush=True); time.sleep(60); yield from real(x)\n'
                         'b._read_pack = slow; b.run_backup(r)')
        assert p.stdout.readline().strip() == 'ready'
        ok, msg = bk.run_backup(repo)
        assert not ok and 'running' in msg
        assert len(list(folder.glob('.*.part'))) == 1
        p.send_signal(signal.SIGKILL)
        p.wait(10)
        ok, msg = bk.run_backup(repo)
        assert ok, msg
        assert not list(folder.glob('.*')) and _packs(folder)[0].read_bytes() == good
        _same(repo, folder, tmp_path / 'back')


class TestCommands:
    def _run(self, repo, monkeypatch, *args):
        from memgit.cli import cli
        monkeypatch.setenv('MEMGIT_STORE', str(repo.path.parent))
        monkeypatch.setenv('COLUMNS', '200')
        return CliRunner().invoke(cli, ['backup', *map(str, args)])

    def test_the_whole_path(self, repo, dest, tmp_path, monkeypatch):
        res = self._run(repo, monkeypatch)
        assert res.exit_code == 0 and 'off' in res.output
        assert self._run(repo, monkeypatch, 'on').exit_code == 2
        res = self._run(repo, monkeypatch, 'on', dest)
        assert res.exit_code == 0 and 'backup ok' in res.output, res.output
        assert 'on' in self._run(repo, monkeypatch, 'status').output
        assert 'complete' in self._run(repo, monkeypatch, 'verify').output
        res = self._run(repo, monkeypatch, 'restore', dest, '--to', tmp_path / 'back')
        assert res.exit_code == 0 and 'restored 12 memories' in res.output, res.output
        assert self._run(repo, monkeypatch, 'restore', dest, '--to', tmp_path / 'back').exit_code == 1
        assert self._run(repo, monkeypatch, 'off').exit_code == 0
        assert self._run(repo, monkeypatch, 'now').exit_code == 1
        assert len(_packs(bk.folder_of(bk.read_config(repo)))) == 1

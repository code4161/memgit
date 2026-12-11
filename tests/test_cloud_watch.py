"""The change watcher: an open session hears a teammate's save without polling.

Measured 2026-12-11 before it existed: an open session saw a fact another machine
saved only after 301 s, because reads pulled again only once the last sync was
300 s old. These tests pin the watcher's behaviour against a fake API: it starts
the ordinary pull when the ref moves, never loops on what it already saw, ignores
its own push, stops when idle, refused or talking to an older server, backs off
with jitter, honours Retry-After, and keeps to one watcher per store.
"""
import json
import os
import time

import pytest

from memgit import mcp_server as ms
from memgit.cloud import auto, watch
from memgit.repo import Repository


class Resp:
    def __init__(self, status, body=None, headers=None):
        self.status_code = status
        self._body = body or {}
        self.headers = headers or {}

    def json(self):
        return self._body


class Stop(Exception):
    pass


class FakeApi:
    """Answers from a script; raises Stop when the script runs out."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []

    def watch_ref(self, repo_id, ref_id, version, wait):
        self.calls.append(version)
        if not self.answers:
            raise Stop()
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv('MEMGIT_WATCH', '1')
    repo = Repository.init(tmp_path / 'store')
    d = repo.path / 'cloud'
    d.mkdir(parents=True, exist_ok=True)
    (d / 'state.json').write_text(json.dumps({
        'autosync': True, 'team_id': 't1', 'repo_id': 'r1',
        'threads': {'main': {'version': 5}}}))
    monkeypatch.setattr(auto, 'enabled', lambda md: True)
    triggers = []
    monkeypatch.setattr(auto, 'trigger', lambda md, force=False: triggers.append(md) or True)
    monkeypatch.setattr(watch, '_current_thread', lambda md: 'main')
    return repo, triggers


def _run(repo, api, monkeypatch, activity=None, sleeps=None):
    monkeypatch.setattr(watch, '_connect', lambda md: (api, 'r1', b'k' * 32))
    sleeps = [] if sleeps is None else sleeps
    return watch._run(repo.path, activity or time.monotonic, sleep=sleeps.append)


def _set_local(repo, version):
    p = repo.path / 'cloud' / 'state.json'
    s = json.loads(p.read_text())
    s['threads']['main']['version'] = version
    p.write_text(json.dumps(s))


def test_a_teammates_save_starts_a_pull_and_marks_it_pending(store, monkeypatch):
    repo, triggers = store
    api = FakeApi([Resp(200, {'changed': True, 'version': 6})])
    assert _run(repo, api, monkeypatch) == 'error Stop'
    assert triggers == [repo.path]
    assert watch.pending(repo.path)
    _set_local(repo, 6)                       # the pull landed
    assert not watch.pending(repo.path)


def test_it_never_loops_on_a_change_it_already_reported(store, monkeypatch):
    repo, triggers = store
    api = FakeApi([Resp(200, {'changed': True, 'version': 6}),
                   Resp(200, {'changed': False, 'version': 6})])
    _run(repo, api, monkeypatch)
    # Second wait asks from version 6, not the not-yet-pulled local 5.
    assert api.calls[:2] == [5, 6]
    assert len(triggers) == 1


def test_its_own_push_does_not_start_a_pull(store, monkeypatch):
    repo, triggers = store
    _set_local(repo, 7)                       # our push already recorded version 7
    api = FakeApi([Resp(200, {'changed': True, 'version': 7})])
    _run(repo, api, monkeypatch)
    assert triggers == []
    assert not watch.pending(repo.path)


def test_a_quiet_wait_changes_nothing(store, monkeypatch):
    repo, triggers = store
    api = FakeApi([Resp(200, {'changed': False, 'version': 5})] * 3)
    _run(repo, api, monkeypatch)
    assert triggers == [] and api.calls == [5, 5, 5, 5]


def test_an_older_server_parks_the_watcher_for_an_hour(store, monkeypatch):
    repo, _ = store
    api = FakeApi([Resp(404, {'detail': 'Not Found'})])
    assert _run(repo, api, monkeypatch) == 'server has no watch endpoint'
    assert watch._unsupported_recently(repo.path)
    assert watch.ensure_running(repo.path, time.monotonic) is False


@pytest.mark.parametrize('status', [401, 402, 403])
def test_a_refusal_stops_it(store, monkeypatch, status):
    repo, _ = store
    assert _run(repo, FakeApi([Resp(status)]), monkeypatch) == f'refused {status}'


def test_429_waits_the_servers_retry_after(store, monkeypatch):
    repo, _ = store
    sleeps = []
    _run(repo, FakeApi([Resp(429, headers={'Retry-After': '30'})]), monkeypatch, sleeps=sleeps)
    assert len(sleeps) == 1 and 30 <= sleeps[0] <= 35


def test_failures_back_off_with_jitter_up_to_the_cap(store, monkeypatch):
    from memgit.cloud.client import CloudError
    repo, _ = store
    sleeps = []
    _run(repo, FakeApi([CloudError('cannot reach')] * 12 + [Resp(503)] * 3), monkeypatch,
         sleeps=sleeps)
    assert len(sleeps) == 15
    assert all(1.0 <= s <= watch.BACKOFF_CAP_SECS for s in sleeps)
    assert max(sleeps) > watch.BACKOFF_FIRST_SECS * 4   # it grows


def test_a_success_resets_the_backoff(store, monkeypatch):
    from memgit.cloud.client import CloudError
    repo, _ = store
    monkeypatch.setattr(watch.random, 'uniform', lambda a, b: b)   # take the ceiling
    sleeps = []
    _run(repo, FakeApi([CloudError('x')] * 4 + [Resp(200, {'changed': False, 'version': 5}),
                        CloudError('x')]), monkeypatch, sleeps=sleeps)
    assert sleeps[-1] == watch.BACKOFF_FIRST_SECS


def test_it_stops_when_the_session_goes_idle_and_frees_the_lock(store, monkeypatch):
    repo, _ = store
    long_ago = time.monotonic() - watch.IDLE_STOP_SECS - 1
    api = FakeApi([])
    assert _run(repo, api, monkeypatch, activity=lambda: long_ago) == 'idle'
    assert api.calls == []
    assert not (repo.path / 'cloud' / watch.LOCK_NAME).exists()


def test_one_watcher_per_store(store, monkeypatch):
    repo, _ = store
    (repo.path / 'cloud' / watch.LOCK_NAME).write_text(str(os.getppid()))   # a live process
    assert _run(repo, FakeApi([]), monkeypatch) == 'another watcher'
    assert watch.ensure_running(repo.path, time.monotonic) is False


def test_a_dead_watchers_lock_is_taken_over(store, monkeypatch):
    repo, _ = store
    (repo.path / 'cloud' / watch.LOCK_NAME).write_text('999999')   # no such process
    assert _run(repo, FakeApi([]), monkeypatch) == 'error Stop'


def test_memgit_watch_0_turns_it_off(store, monkeypatch):
    repo, _ = store
    monkeypatch.setenv('MEMGIT_WATCH', '0')
    assert watch.ensure_running(repo.path, time.monotonic) is False


def test_the_next_read_waits_for_a_pull_the_watcher_reported(store, monkeypatch):
    repo, _ = store
    monkeypatch.setenv('MEMGIT_WATCH', '0')            # no real thread in this test
    monkeypatch.setattr(auto, 'due', lambda md: False)
    fetched = []
    monkeypatch.setattr(auto, 'fetch_for_session', lambda md, wait=None: fetched.append(md) or True)
    monkeypatch.setitem(ms._SESSION, 'fetched', True)   # past the session's first read
    ms.sync_before_read(repo, 'search_memories')
    assert fetched == []                                # nothing reported: no wait
    (repo.path / 'cloud' / watch.SIGNAL_NAME).write_text(
        json.dumps({'at': 'x', 'thread': 'main', 'version': 6}))
    ms.sync_before_read(repo, 'search_memories')
    assert len(fetched) == 1                            # reported: this read waits
    _set_local(repo, 6)
    ms.sync_before_read(repo, 'search_memories')
    assert len(fetched) == 1                            # pulled: no more waiting


def test_a_change_heard_during_its_own_push_is_not_pulled_again(store, monkeypatch):
    """Measured 2026-12-11 on the local API: the watch answered before the worker
    recorded its own push, and the watcher started a needless extra sync."""
    repo, triggers = store
    lock = repo.path / 'cloud' / 'autosync.lock'
    lock.write_text(str(os.getpid()))                 # our sync is running

    def worker_finishes(_secs):
        _set_local(repo, 6)                           # it records the version it pushed
        lock.unlink(missing_ok=True)

    monkeypatch.setattr(watch, '_connect', lambda md: (FakeApi([Resp(200, {'changed': True, 'version': 6})]), 'r1', b'k' * 32))
    watch._run(repo.path, time.monotonic, sleep=worker_finishes)
    assert triggers == []
    assert not watch.pending(repo.path)


def test_a_teammates_change_during_our_sync_is_still_pulled(store, monkeypatch):
    repo, triggers = store
    lock = repo.path / 'cloud' / 'autosync.lock'
    lock.write_text(str(os.getpid()))

    def worker_finishes(_secs):
        _set_local(repo, 6)                           # our push was version 6 ...
        lock.unlink(missing_ok=True)

    monkeypatch.setattr(watch, '_connect', lambda md: (FakeApi([Resp(200, {'changed': True, 'version': 7})]), 'r1', b'k' * 32))
    watch._run(repo.path, time.monotonic, sleep=worker_finishes)
    assert triggers == [repo.path]                    # ... and a teammate's 7 still comes down
    assert watch.pending(repo.path)

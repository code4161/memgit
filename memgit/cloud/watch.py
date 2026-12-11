"""Hear a teammate's save while a session is open.

A session pulls on its first read and on every save. Between those, before this
module, it pulled only once the last sync was FETCH_MAX_AGE_SECS (300 s) old, so a
fact a teammate saved mid-session reached an open session up to five minutes late
(measured 2026-12-11: 301 s).

The fix is a notification, not a faster poll. While an MCP session is active, one
thread per store holds GET /v1/repos/{repo}/refs/{ref}/watch, which the server
answers as soon as the thread's ref moves (or after about 50 s with "no change").
When it moves, the watcher starts the ordinary background sync, so the memory is
local before the agent's next read, and leaves a mark the read path uses to wait
for that pull.

What it is careful about:
- Only while someone works: it stops after IDLE_STOP_SECS without a tool call and
  starts again on the next one. An editor left open overnight holds nothing.
- One watcher per store, whatever the number of editor windows (a lock file with
  the same liveness rules as the sync worker's).
- The answer carries only a version number. Content still arrives through the
  end-to-end encrypted pull; the watch learns nothing the refs list does not.
- Failures back off with full jitter up to BACKOFF_CAP_SECS and honour Retry-After;
  a refused login or plan stops it (autosync records that error); a server without
  the endpoint (404/405) parks it for UNSUPPORTED_RETRY_SECS and the 300 s read
  rule carries on as before.
- MEMGIT_WATCH=0 turns it off.
"""
from __future__ import annotations

import json
import os
import random
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from . import auto

WATCH_ENV = 'MEMGIT_WATCH'
# Below the server's 55 s cap, so the server, not our read timeout, ends a quiet wait.
WAIT_SECS = 50.0
IDLE_STOP_SECS = 900.0
BACKOFF_FIRST_SECS = 2.0
BACKOFF_CAP_SECS = 300.0
UNSUPPORTED_RETRY_SECS = 3600.0
# A change heard while this machine's own sync runs is usually that sync's push,
# recorded a moment later. Wait this long for it to finish before deciding.
SETTLE_SECS = 5.0

LOCK_NAME = 'watch.lock'
SIGNAL_NAME = 'watch-changed.json'
UNSUPPORTED_NAME = 'watch-unsupported.json'

_guard = threading.Lock()
_thread: threading.Thread | None = None


def _d(memgit_dir: Path) -> Path:
    return Path(memgit_dir) / 'cloud'


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data))
    tmp.replace(path)


def turned_off() -> bool:
    return os.environ.get(WATCH_ENV, '').strip().lower() in ('0', 'false', 'no', 'off')


def _unsupported_recently(memgit_dir: Path) -> bool:
    try:
        age = time.time() - (_d(memgit_dir) / UNSUPPORTED_NAME).stat().st_mtime
    except OSError:
        return False
    return age < UNSUPPORTED_RETRY_SECS


def _local_version(memgit_dir: Path, thread: str) -> int:
    state = auto._read_json(_d(memgit_dir) / 'state.json')
    return int(((state.get('threads') or {}).get(thread) or {}).get('version') or 0)


def pending(memgit_dir: Path) -> bool:
    """The watcher saw the remote move past what this store has pulled. Never raises."""
    try:
        sig = auto._read_json(_d(memgit_dir) / SIGNAL_NAME)
        thread = sig.get('thread')
        return bool(thread) and int(sig.get('version') or 0) > _local_version(memgit_dir, thread)
    except Exception:
        return False


def ensure_running(memgit_dir: Path, last_activity: Callable[[], float]) -> bool:
    """Start this process's watcher if none is watching this store. Never raises."""
    global _thread
    try:
        if turned_off() or not auto.enabled(memgit_dir):
            return False
        with _guard:
            if _thread is not None and _thread.is_alive():
                return True
            if _unsupported_recently(memgit_dir):
                return False
            if auto.lock_held(_d(memgit_dir) / LOCK_NAME):
                return False  # another process on this machine watches this store
            _thread = threading.Thread(target=_run, args=(Path(memgit_dir), last_activity),
                                       name='memgit-watch', daemon=True)
            _thread.start()
            return True
    except Exception:
        return False


def _take_lock(lock: Path) -> bool:
    for _ in range(2):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if auto.lock_held(lock):
                return False
            lock.unlink(missing_ok=True)
            continue
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return True
    return False


def _release_lock(lock: Path) -> None:
    try:
        if lock.read_text().strip() == str(os.getpid()):
            lock.unlink(missing_ok=True)
    except OSError:
        pass


def _backoff(failures: int) -> float:
    """Full jitter: uniform over [0, min(cap, first * 2^n)], at least one second."""
    return max(1.0, random.uniform(0, min(BACKOFF_CAP_SECS, BACKOFF_FIRST_SECS * 2 ** failures)))


def _retry_after(r) -> float:
    try:
        return max(1.0, float(r.headers.get('Retry-After', '30')))
    except (TypeError, ValueError):
        return 30.0


def _settle(memgit_dir: Path, sleep: Callable[[float], None]) -> None:
    """Let a sync running on this machine finish, so its own push is not pulled again."""
    lock = _d(memgit_dir) / 'autosync.lock'
    waited = 0.0
    while waited < SETTLE_SECS and auto.lock_held(lock):
        sleep(0.2)
        waited += 0.2


def _connect(memgit_dir: Path):
    """(api, repo_id, team_key) for the linked store, or None when it cannot watch."""
    from .client import ApiClient, DEFAULT_API_URL
    from .state import CloudState
    from . import crypto
    cstate = CloudState(memgit_dir)
    link = cstate.link()
    if not link:
        return None
    team_id, repo_id = link
    key_b64 = (cstate.creds.get('team_keys') or {}).get(team_id)
    if not key_b64:
        return None  # the sync worker caches it on its first run
    api_url = os.environ.get('MEMGIT_CLOUD_API') or cstate.creds.get('api_url') or DEFAULT_API_URL
    return ApiClient(api_url, cstate), repo_id, crypto.b64u_decode(key_b64)


def _current_thread(memgit_dir: Path) -> str:
    from ..repo import Repository
    return Repository(memgit_dir).current_thread()


def _run(memgit_dir: Path, last_activity: Callable[[], float],
         sleep: Callable[[float], None] = time.sleep) -> str:
    """The watch loop. Returns why it stopped, for tests and the log."""
    from .client import CloudError
    from . import crypto
    d = _d(memgit_dir)
    lock = d / LOCK_NAME
    if not _take_lock(lock):
        return 'another watcher'
    failures = 0
    seen: dict[str, int] = {}
    conn = None
    try:
        while True:
            if time.monotonic() - last_activity() > IDLE_STOP_SECS:
                return 'idle'
            if turned_off() or not auto.enabled(memgit_dir):
                return 'autosync off'
            try:
                os.utime(lock)  # heartbeat, so lock_held keeps reading it as live
            except OSError:
                return 'lock lost'
            if conn is None:
                conn = _connect(memgit_dir)
                if conn is None:
                    return 'not linked or no team key'
            api, repo_id, team_key = conn
            thread = _current_thread(memgit_dir)
            local = _local_version(memgit_dir, thread)
            version = max(local, seen.get(thread, 0))
            try:
                r = api.watch_ref(repo_id, crypto.remote_id(team_key, thread), version, WAIT_SECS)
            except CloudError:
                sleep(_backoff(failures))
                failures += 1
                continue
            if r.status_code == 200:
                failures = 0
                body = r.json()
                remote = int(body.get('version') or 0)
                if body.get('changed') and remote != version:
                    seen[thread] = remote
                    if remote > local:
                        _settle(memgit_dir, sleep)
                        local = _local_version(memgit_dir, thread)
                    if remote > local:
                        _write_json(d / SIGNAL_NAME,
                                    {'at': _now_iso(), 'thread': thread, 'version': remote})
                        auto.trigger(memgit_dir)
                continue
            if r.status_code in (404, 405):
                _write_json(d / UNSUPPORTED_NAME, {'at': _now_iso(), 'status': r.status_code})
                return 'server has no watch endpoint'
            if r.status_code in (401, 402, 403):
                return f'refused {r.status_code}'
            if r.status_code == 429:
                sleep(_retry_after(r) + random.uniform(0, 5))
                continue
            sleep(_backoff(failures))
            failures += 1
    except Exception as e:  # never take the MCP server down with it
        return f'error {type(e).__name__}'
    finally:
        _release_lock(lock)

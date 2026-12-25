"""Local backup: off by default, incremental, and unable to damage an earlier backup.

memgit cloud is how a store reaches another machine. This module is for someone who wants
a copy in a folder of their own instead, and it runs only after `memgit backup on FOLDER`.

What it replaces, and why (measured 2026-12-25 on a 5.3 GB store). Until 0.22 a backup ran
by itself at session end and rewrote the whole store as one tar.gz. Nothing stopped two
sessions doing that at once: they shared one staging name, each deleted the other's file,
the rename failed, no success was recorded, so every later session end started again. The
disk filled and the last good archive was deleted. Each run also wrote back the settings it
had read at its start, which undid `memgit backup off`. The archive included
.memgit/cloud, so it carried sign-in tokens and decrypted keys.

The rules here:
  * Nothing happens until the user turns it on and names the folder.
  * One run at a time per store, by an operating system lock. The kernel drops it when the
    process ends, however it ends, so there is no stale lock to judge.
  * Each run writes one new pack with only the history added since the last one. A finished
    pack is never rewritten, renamed or deleted, so no failure can cost an earlier backup.
  * A pack is written under a temporary name, flushed, read back, then renamed.
  * Settings and run results are separate files, so a run cannot change a setting.
  * Only named things go in: objects, refs, uncommitted changes and the files in _FILES.
    Never cloud/. Reflogs and the text archive a squash leaves in logs/ are not included.
  * A folder belongs to one store. A copied or cloned store starts a folder of its own.

A pack is one gzip stream: a JSON header line, then records "<kind> <id> <length>\\n<bytes>\\n",
then a trailer with the record count and a SHA-256 of every record. Kinds: mnem and ck hold
the object text, ms a whole mindstate, msd a mindstate as edits on its parent's (cloud/wire.py).
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import shutil
import socket
import time
import uuid
import zlib
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator, Optional

from .cloud import wire

FORMAT = 2
SUFFIX = '.mgbackup'
FOLDER = 'memgit-backup'
INTERVAL_HOURS = 24
RETRY_HOURS = 1                      # after a failure; doubles up to INTERVAL_HOURS
MIN_FREE_BYTES = 1024 ** 3           # never take a disk below this
_CONFIG, _LAST, _LOCK = 'backup-settings.json', 'backup-last.json', 'backup.lock'
_OLD = 'backup.json'                 # settings and results of 0.22 and older
_FILES = ('config', 'trusted.json', 'packs.json')  # the only non-object files copied
_SHA = re.compile(r'[0-9a-f]{64}')


class BackupError(RuntimeError):
    pass


# ── settings and results ─────────────────────────────────────────────────────

@dataclass
class Config:
    enabled: bool = False
    path: Optional[str] = None       # the folder the user named
    notice: bool = False             # an automatic backup was running; say once that it stopped
    old_target: Optional[str] = None
    old_kind: Optional[str] = None
    old_last_ok: Optional[str] = None


@dataclass
class Last:
    id: Optional[str] = None         # this store's subfolder in the user's folder
    home: Optional[str] = None       # which store that id was made for
    ok_at: Optional[str] = None
    attempt_at: Optional[str] = None
    error: Optional[str] = None
    failures: int = 0
    folder: Optional[str] = None     # where the chain below lives
    chain: list = field(default_factory=list)   # [{'file', 'size'}], oldest first
    refs: dict = field(default_factory=dict)
    state: Optional[str] = None      # hash of everything the last pack recorded


def _load(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(path: Path, data: dict) -> None:
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}')
    try:
        tmp.write_text(json.dumps(data, indent=1), encoding='utf-8')
        for wait in (.05, .2, .5, None):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:       # Windows, while another process reads it
                if wait is None:
                    raise
                time.sleep(wait)
    finally:
        tmp.unlink(missing_ok=True)


def _only(cls, raw: dict):
    return cls(**{k: v for k, v in raw.items() if k in cls.__dataclass_fields__})


def read_config(repo) -> Config:
    raw = _load(repo.path / _CONFIG)
    if raw:
        return _only(Config, raw)
    # 0.22 and older ran by default. Here that history turns nothing on.
    old = _load(repo.path / _OLD)
    return Config(notice=bool(old.get('last_ok')) and not old.get('disabled'),
                  old_target=old.get('last_target'), old_kind=old.get('last_kind'),
                  old_last_ok=old.get('last_ok'))


def write_config(repo, cfg: Config) -> None:
    _save(repo.path / _CONFIG, asdict(cfg))
    _stop_old_version(repo)


def _stop_old_version(repo) -> None:
    """A 0.22 process still running on this store obeys "disabled" in its own file."""
    old = _load(repo.path / _OLD)
    if old.get('disabled') is not True:
        _save(repo.path / _OLD, {**old, 'disabled': True})


def read_last(repo) -> Last:
    return _only(Last, _load(repo.path / _LAST))


def write_last(repo, last: Last) -> None:
    _save(repo.path / _LAST, asdict(last))


def turn_on(repo, path: Path) -> Config:
    path = Path(path).expanduser().resolve()
    if not path.is_dir():
        raise BackupError(f'{path} is not an existing folder')
    if path == repo.path.parent.resolve() or repo.path.resolve() in (path, *path.parents):
        raise BackupError('that folder is inside the store; choose one outside it')
    cfg = read_config(repo)
    cfg.enabled, cfg.path, cfg.notice = True, str(path), False
    write_config(repo, cfg)
    return cfg


def turn_off(repo) -> None:
    cfg = read_config(repo)
    cfg.enabled = cfg.notice = False
    write_config(repo, cfg)


def old_archives(cfg: Config) -> list[Path]:
    """Whole-store archives an older version left where it last wrote."""
    if not cfg.old_target or cfg.old_kind == 'remote':
        return []
    try:
        return sorted(Path(cfg.old_target).glob('memgit-store.tar.gz*'))
    except OSError:
        return []


def suggested_folders(home: Optional[Path] = None) -> list[tuple[str, Path]]:
    """Folders worth naming in help text. Never used without the user choosing one."""
    home = home or Path.home()
    found = [('iCloud Drive', home / 'Library' / 'Mobile Documents' / 'com~apple~CloudDocs'),
             ('Dropbox', home / 'Dropbox'), ('OneDrive', home / 'OneDrive')]
    return [(label, p) for label, p in found if p.is_dir()]


# ── one run at a time ────────────────────────────────────────────────────────

@contextmanager
def _run_lock(repo) -> Iterator[bool]:
    """Yields False at once when another run holds the lock. The file itself stays in place."""
    fd = os.open(repo.path / _LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True
    finally:
        os.close(fd)      # releases the lock


# ── what to write ────────────────────────────────────────────────────────────

def _refs(repo) -> dict[str, str]:
    root = repo.path / 'refs'
    out = {}
    for p in sorted(root.rglob('*')):
        rel = p.relative_to(root).as_posix()
        # cloud-incoming is a cloud merge's own thread, gone when the merge ends
        if rel != 'threads/cloud-incoming' and p.is_file():
            try:
                sha = p.read_text(encoding='utf-8').strip()
            except UnicodeDecodeError:
                continue             # a file manager's own file, such as .DS_Store
            if _SHA.fullmatch(sha):
                out[rel] = sha
    return out


def _staged(repo) -> dict[str, Optional[str]]:
    """Memories saved or removed but not committed: slug -> id, or None when removed."""
    head = repo.head_sha()
    committed = repo._mindstate_map(head) if head else {}
    index = repo.get_index()
    out: dict[str, Optional[str]] = {s: h for s, h in index.items() if committed.get(s) != h}
    out.update({s: None for s in committed if s not in index})
    return out


def _snapshot(repo) -> dict:
    """Everything a pack records besides objects, read together under the store's lock."""
    with repo._lock():
        snap = {'refs': _refs(repo), 'staged': _staged(repo), 'index_base': repo.get_index_base(),
                'head': (repo.path / 'HEAD').read_text(encoding='utf-8').strip(), 'files': {}}
        for f in _FILES:
            try:
                snap['files'][f] = (repo.path / f).read_text(encoding='utf-8')
            except FileNotFoundError:
                pass
    _check_header(snap)
    return snap


def _check_header(head: dict) -> None:
    """Refuse, when writing as when reading, what a restore could not put back."""
    refs, staged, files = head.get('refs'), head.get('staged'), head.get('files')
    ok = (isinstance(refs, dict) and isinstance(staged, dict) and isinstance(files, dict)
          and all(isinstance(v, str) and _SHA.fullmatch(v) for v in refs.values())
          and all(v is None or isinstance(v, str) and _SHA.fullmatch(v) for v in staged.values())
          and all(k in _FILES and isinstance(v, str) for k, v in files.items()))
    if not ok:
        raise BackupError('the backup header is not valid')
    for rel in refs:
        parts = rel.split('/')
        if (len(parts) < 2 or parts[0] not in ('threads', 'tags') or {'', '.', '..'} & set(parts)
                or os.name == 'nt' and re.search(r'[\\:]', rel)):
            raise BackupError(f'bad ref name {rel!r}')
    if head.get('head') not in refs or not head['head'].startswith('threads/'):
        raise BackupError(f'the current thread ({head.get("head")!r}) has no history to back up')


def _history(repo, refs: dict[str, str], base: Optional[dict[str, str]]):
    """(checkpoints to write oldest first, whether they build on base).

    After a squash or a gc the earlier heads are gone or no longer ancestors; then the
    answer is the whole history and the pack stands alone.
    """
    store = repo.store
    known: set[str] = set()
    for head in set((base or {}).values()):
        sha = head
        while sha and sha not in known:
            if not store.exists(sha):
                base, known, sha = None, set(), None
                break
            known.add(sha)
            sha = store.read_checkpoint(sha).parent_sha
        if base is None:
            break

    def walk(stop):
        out, seen, joined = [], set(), False
        for head in dict.fromkeys(refs.values()):
            part, sha = [], head
            while sha and sha not in stop and sha not in seen:
                seen.add(sha)
                ck = store.read_checkpoint(sha)
                part.append((sha, ck))
                sha = ck.parent_sha
            joined = joined or sha in stop
            out.extend(reversed(part))
        return out, joined

    new, joined = walk(known)
    if known and not joined:
        return walk(set())[0], False
    return new, bool(known)


def _records(repo, checkpoints, staged) -> Iterator[tuple[str, str, bytes]]:
    store = repo.store
    texts: dict[str, str] = {}
    done: set[str] = set()

    def read(kind, sha):
        """An object's exact text, checked: a backup must not pass on damage as good."""
        try:
            found, content = store.read_exact(sha)
            if found != kind:
                raise BackupError(f'it is a {found}, expected {kind}')
            _check(kind, sha, content)
        except (OSError, EOFError, ValueError, zlib.error, BackupError) as e:
            raise BackupError(f'the store has a damaged object, {kind} {sha[:12]} ({e}). '
                              'Try: memgit fsck --full --repair') from None
        return content

    def text(sha):
        if sha not in texts:
            if len(texts) >= 4:
                texts.pop(next(iter(texts)))
            texts[sha] = read('ms', sha)
        return texts[sha]

    def memories(ids):
        for m in ids:
            if m not in done:
                done.add(m)
                yield 'mnem', m, read('mnem', m).encode('utf-8')

    for sha, ck in checkpoints:
        ms = ck.mindstate_sha
        if ms and ms not in done:
            parent = store.read_checkpoint(ck.parent_sha).mindstate_sha if ck.parent_sha else None
            if parent == ms:
                pass                       # the parent's pack or record holds it
            elif parent:
                old, new = text(parent), text(ms)
                ops = wire.line_ops(old, new)
                delta = wire.encode_ms_delta(parent, old, new, ops)
                if wire.decode(delta, old) != ('ms', new):
                    raise BackupError(f'mindstate {ms[:8]} did not survive encoding')
                yield from memories(wire.mnems_in_lines([l for op in ops for l in op[2]]))
                yield 'msd', ms, delta
            else:
                yield from memories(wire.mnems_in_lines(text(ms).split('\n')))
                yield 'ms', ms, text(ms).encode('utf-8')
            done.add(ms)
        yield 'ck', sha, read('ck', sha).encode('utf-8')
    yield from memories([h for h in staged.values() if h])


# ── packs ────────────────────────────────────────────────────────────────────

def _need_space(folder: Path) -> None:
    free = shutil.disk_usage(folder).free
    if free < MIN_FREE_BYTES:
        raise BackupError(f'only {free / 1024 ** 3:.1f} GB free at {folder}; a backup needs '
                          f'at least {MIN_FREE_BYTES / 1024 ** 3:.0f} GB and will not fill the disk')


def _write_pack(path: Path, part: Path, header: dict, records, still_wanted: Callable[[], bool],
                progress: Callable[[int], None]) -> int:
    digest, n = hashlib.sha256(), 0
    try:
        fd = os.open(part, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_BINARY', 0), 0o600)
        with os.fdopen(fd, 'wb') as raw:
            with gzip.GzipFile(filename='', fileobj=raw, mode='wb', compresslevel=6, mtime=0) as gz:
                gz.write(json.dumps(header, sort_keys=True).encode('utf-8') + b'\n')
                for kind, sha, data in records:
                    rec = f'{kind} {sha} {len(data)}\n'.encode('ascii') + data + b'\n'
                    gz.write(rec)
                    digest.update(rec)
                    n += 1
                    if n % 500 == 0:
                        _need_space(path.parent)
                        progress(n)
                gz.write(f'end {digest.hexdigest()} {n}\n'.encode('ascii'))
            raw.flush()
            os.fsync(raw.fileno())
        for _ in _read_pack(part):
            pass                           # raises unless the whole file reads back
        if not still_wanted():
            raise BackupError('backup was turned off during the run; nothing was kept')
        if path.exists():
            raise BackupError(f'{path.name} already exists')
        os.replace(part, path)
        _sync_dir(path.parent)
    finally:
        part.unlink(missing_ok=True)
    return n


def _sync_dir(folder: Path) -> None:
    if os.name == 'nt':
        return
    try:
        fd = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass          # some network and synced folders refuse this


def _header(path: Path) -> dict:
    try:
        with gzip.open(path, 'rb') as f:
            head = json.loads(f.readline(64 * 1024 * 1024))
    except (OSError, EOFError, ValueError, zlib.error) as e:
        raise BackupError(f'{path.name} is damaged: {e}') from None
    if not isinstance(head, dict) or head.get('memgit_backup') != FORMAT:
        raise BackupError(f'{path.name} is not a backup this version of memgit reads')
    _check_header(head)
    return head


def _read_pack(path: Path) -> Iterator[tuple[str, str, bytes]]:
    """Every record of a pack. Raises when it is truncated or any byte changed."""
    digest, n = hashlib.sha256(), 0
    try:
        with gzip.open(path, 'rb') as f:
            f.readline()
            while True:
                line = f.readline(200)
                kind, sha, size = line.decode('ascii').split()
                if kind == 'end':
                    if sha != digest.hexdigest() or int(size) != n or f.read(1):
                        raise ValueError('contents do not match the checksum')
                    return
                data = f.read(int(size))
                if len(data) != int(size) or f.read(1) != b'\n':
                    raise ValueError('record cut short')
                digest.update(line + data + b'\n')
                n += 1
                yield kind, sha, data
    except (OSError, EOFError, ValueError, zlib.error) as e:
        raise BackupError(f'{path.name} is damaged: {e}') from None


# ── running ──────────────────────────────────────────────────────────────────

def _placeholder(p: Path) -> Path:
    """What an older macOS leaves for a file iCloud moved off the disk."""
    return p.with_name(f'.{p.name}.icloud')


def _present(folder: Path, entry: dict) -> bool:
    p = folder / entry['file']
    try:
        return p.stat().st_size == entry['size']
    except OSError:
        return _placeholder(p).exists()


def _names(folder: Path) -> list[str]:
    """Every finished pack in a folder, downloaded or not, oldest first."""
    out = set()
    for p in folder.iterdir():
        name = p.name[1:-len('.icloud')] if p.name.startswith('.') and p.name.endswith('.icloud') else p.name
        if name.endswith(SUFFIX) and name[:6].isdigit():
            out.add(name)
    return sorted(out)


def _home(repo) -> str:
    """Names this very store folder: a copy has another inode, a moved one another path."""
    return hashlib.sha256(f'{repo.path.resolve()}|{repo.path.stat().st_ino}'.encode('utf-8')).hexdigest()[:16]


def _own_folder(repo, parent: Path, last: Last) -> Path:
    """This store's folder. A copied store, or a clone of the whole disk, gets a new one, so
    two stores never build on each other's files."""
    home = _home(repo)
    folder = parent / last.id if last.id else None
    foreign = bool(folder and last.chain and last.folder == str(folder) and folder.is_dir()
                   and max(_names(folder), default='') > last.chain[-1]['file'])
    if last.id is None or last.home != home or foreign:
        last.id, last.home = uuid.uuid4().hex[:12], home
        last.chain, last.refs, last.state, last.folder = [], {}, None, None
        folder = parent / last.id
    return folder


def _run(repo, folder: Path, last: Last, still_wanted=lambda: True,
         progress=lambda n: None) -> str:
    """Write what is new to folder. Updates last in place; the caller holds the lock."""
    from . import __version__
    if last.chain and last.folder == str(folder) and not folder.is_dir():
        raise BackupError(f'{folder} is gone. If it is on a drive, connect it; to start again '
                          'there: memgit backup on FOLDER')
    folder.mkdir(parents=True, exist_ok=True)
    _need_space(folder)
    mark = f'.{_home(repo)}.part'
    for dead in folder.glob(f'.*{SUFFIX}{mark}'):
        dead.unlink(missing_ok=True)       # this store's, from a killed run: the lock is held
    if last.folder != str(folder) or not all(_present(folder, e) for e in last.chain):
        last.chain, last.refs, last.state, last.folder = [], {}, None, str(folder)

    snap = _snapshot(repo)
    state = hashlib.sha256(json.dumps(snap, sort_keys=True).encode('utf-8')).hexdigest()
    if last.chain and state == last.state:
        return 'nothing new since the last backup'
    checkpoints, joined = _history(repo, snap['refs'], last.refs if last.chain else None)
    chain = last.chain if joined else []
    now = datetime.now(timezone.utc)
    seq = int(max(_names(folder), default='000000')[:6]) + 1
    name = f'{seq:06d}-{"add" if chain else "full"}-{now.strftime("%Y%m%dT%H%M%SZ")}{SUFFIX}'
    header = {'memgit_backup': FORMAT, 'memgit': __version__, 'created': now.isoformat(),
              'host': socket.gethostname(), 'store': str(repo.path.parent),
              'base': chain[-1]['file'] if chain else None, **snap}
    n = _write_pack(folder / name, folder / f'.{name}{mark}', header,
                    _records(repo, checkpoints, snap['staged']), still_wanted, progress)
    size = (folder / name).stat().st_size
    last.chain = [*chain, {'file': name, 'size': size}]
    last.refs, last.state = snap['refs'], state
    _write_readme(folder)
    return f'{n:,} new objects, {_mb(size)}, in {name}'


def _mb(size: int) -> str:
    return f'{size / 1e6:.1f} MB' if size >= 1e5 else f'{size / 1e3:.1f} KB'


def _write_readme(folder: Path) -> None:
    p = folder / 'RESTORE.txt'
    if not p.exists():
        p.write_text('memgit backup. Keep every .mgbackup file here: later ones build on earlier ones.\n\n'
                     'To check it:   memgit backup verify "THIS FOLDER"\n'
                     'To restore it: memgit backup restore "THIS FOLDER" --to NEW-FOLDER\n',
                     encoding='utf-8')


def run_backup(repo, auto: bool = False, progress=lambda n: None) -> tuple[bool, str]:
    """Back up to the configured folder. (ok, message). Failures are recorded, never raised."""
    with _run_lock(repo) as mine:
        if not mine:
            return False, 'another backup of this store is running'
        cfg = read_config(repo)
        if not cfg.enabled or not cfg.path:
            return False, 'backup is off; turn it on with: memgit backup on FOLDER'
        last = read_last(repo)
        if auto and not is_due(last):     # another session finished one while this one started
            return False, 'not due'
        # Counted as failed until it succeeds, so a run that is killed waits longer too.
        last.attempt_at = datetime.now(timezone.utc).isoformat()
        last.failures += 1
        last.error = 'the last run was interrupted'
        write_last(repo, last)
        try:
            if not Path(cfg.path).is_dir():
                raise BackupError(f'{cfg.path} is not available (is the drive connected?)')

            def wanted():
                now = read_config(repo)
                return now.enabled and now.path == cfg.path
            folder = _own_folder(repo, Path(cfg.path) / FOLDER, last)
            write_last(repo, last)        # keeps a new folder id if this run fails
            msg = _run(repo, folder, last, wanted, progress)
        except Exception as e:                               # noqa: BLE001
            failed = read_last(repo)
            failed.error = (str(e) if isinstance(e, BackupError) else f'{type(e).__name__}: {e}')[:400]
            write_last(repo, failed)
            return False, failed.error
        last.ok_at, last.error, last.failures = last.attempt_at, None, 0
        write_last(repo, last)
        return True, msg


def forget_missing(repo) -> None:
    """For an explicit `backup on`: a chain whose folder is gone starts again."""
    last = read_last(repo)
    if last.chain and not Path(last.folder).is_dir():
        last.chain, last.refs, last.state, last.folder = [], {}, None, None
        write_last(repo, last)


def write_copy(repo, path: Path, progress=lambda n: None) -> tuple[bool, str]:
    """One complete, standalone backup in a folder, without touching the settings."""
    path = Path(path).expanduser()
    if not path.is_dir():
        return False, f'{path} is not an existing folder'
    with _run_lock(repo) as mine:
        if not mine:
            return False, 'another backup of this store is running'
        try:
            return True, _run(repo, path / FOLDER / f'copy-{uuid.uuid4().hex[:12]}', Last(),
                              progress=progress)
        except Exception as e:                               # noqa: BLE001
            return False, str(e)[:300]


def _hours_since(stamp: Optional[str], now: Optional[datetime] = None) -> Optional[float]:
    try:
        then = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return ((now or datetime.now(timezone.utc)) - then).total_seconds() / 3600


def is_due(last: Last, now: Optional[datetime] = None) -> bool:
    if last.failures:
        wait = min(RETRY_HOURS * 2 ** min(last.failures - 1, 10), INTERVAL_HOURS)
        age = _hours_since(last.attempt_at, now)
    else:
        wait, age = INTERVAL_HOURS, _hours_since(last.ok_at, now)
    return age is None or age >= wait or age < 0


def maybe_auto_backup(repo) -> Optional[str]:
    """Called at session end. Does nothing unless the user turned backup on. Never raises."""
    try:
        cfg = read_config(repo)
        if not cfg.enabled:
            if (_load(repo.path / _OLD).get('disabled') is False
                    or cfg.notice and not (repo.path / _CONFIG).exists()):
                write_config(repo, cfg)     # keeps the notice, and stops a running 0.22 process
            return None
        if not is_due(read_last(repo)):
            return None
        if hasattr(os, 'nice'):
            os.nice(10)
        ok, msg = run_backup(repo, auto=True)
        return msg if ok else None
    except Exception:                                        # noqa: BLE001
        return None


def status_line(repo, now: Optional[datetime] = None) -> Optional[str]:
    """One line for the session digest, only when the user needs to act."""
    cfg = read_config(repo)
    if cfg.notice:
        return ('the automatic backup of older versions is now off and its archive is no longer '
                'updated. `memgit backup status`')
    if not cfg.enabled:
        return None
    last = read_last(repo)
    age = _hours_since(last.ok_at, now)
    if last.failures and (age is None or age >= INTERVAL_HOURS * 3):
        return f'backup is failing: {(last.error or "unknown error")[:120]}. `memgit backup status`'
    return None


# ── reading a backup ─────────────────────────────────────────────────────────

def _check(kind: str, sha: str, content: str) -> None:
    """The id must follow from the content, exactly as for an object pulled from the cloud."""
    if kind == 'mnem':
        got = hashlib.sha256(content.encode('utf-8')).hexdigest()
    elif kind == 'ms':
        got = wire.ms_sha_of(content, expected=sha)
    elif kind == 'ck':
        got = wire.ck_sha_of(content, sha)
    else:
        raise BackupError(f'unknown record {kind!r}')
    if got != sha:
        raise BackupError(f'{kind} {sha[:8]} does not match its id')


def find_chain(source: Path) -> list[Path]:
    """The packs to replay, oldest first. source is a pack, or a folder holding one backup."""
    source = Path(source).expanduser()
    if source.is_file():
        newest = source
    else:
        folders = sorted({p.parent for p in source.rglob(f'*{SUFFIX}*') if _names(p.parent)})
        if not folders:
            raise BackupError(f'no memgit backup in {source}')
        if len(folders) > 1:
            raise BackupError('more than one backup there; name one:\n  '
                              + '\n  '.join(_describe(f) for f in folders))
        newest = folders[0] / _names(folders[0])[-1]
    chain, name = [], newest.name
    while name:
        if not isinstance(name, str) or Path(name).name != name or newest.parent / name in chain:
            raise BackupError(f'{chain[-1].name} names a bad base')
        p = newest.parent / name
        if not p.is_file():
            raise BackupError(f'{name} is in iCloud and not on this disk; download it first'
                              if _placeholder(p).exists() else
                              f'{name} is missing; later backups build on it')
        chain.append(p)
        name = _header(p).get('base')
    return chain[::-1]


def _describe(folder: Path) -> str:
    try:
        head = _header(folder / _names(folder)[-1])
        return f'{folder}  ({head.get("host")}, {head.get("store")}, {str(head.get("created"))[:16]})'
    except BackupError:
        return str(folder)


def _replay(chain: list[Path]) -> Iterator[tuple[str, str, str]]:
    """(kind, id, content) of every object, each checked against its id and its references."""
    try:
        yield from _objects(chain)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, zlib.error) as e:
        raise BackupError(f'the backup holds something that is not valid: {type(e).__name__}: {e}') from None


def _objects(chain: list[Path]) -> Iterator[tuple[str, str, str]]:
    for p in chain:
        for _ in _read_pack(p):
            pass                    # checksums first: nothing below decodes a damaged file
    uses: dict[str, int] = {}
    for p in chain:
        for kind, _sha, data in _read_pack(p):
            if kind == 'msd':
                b = wire.delta_base(data)
                uses[b] = uses.get(b, 0) + 1
    texts: dict[str, str] = {}
    seen: set[str] = set()
    for p in chain:
        for kind, sha, data in _read_pack(p):
            if kind == 'msd':
                base = wire.delta_base(data)
                if base not in texts:
                    raise BackupError(f'mindstate {sha[:8]} builds on {base[:8]}, which is not in the backup')
                _, content = wire.decode(data, texts[base])
                named = wire.mnems_in_lines([l for op in wire.ops_of(data) for l in op[2]])
                uses[base] -= 1
                if not uses[base]:
                    del texts[base]
                kind = 'ms'
            else:
                content = data.decode('utf-8')
                named = wire.mnems_in_lines(content.split('\n')) if kind == 'ms' else []
            _check(kind, sha, content)
            if kind == 'ms' and uses.get(sha):
                texts[sha] = content
            if kind == 'ck':
                from .toon import parse_toon
                ck = parse_toon(content)[0]
                named = [x for x in (ck.parent_sha, ck.mindstate_sha) if x]
            lost = [x for x in named if x not in seen]
            if lost:
                raise BackupError(f'{kind} {sha[:8]} needs {lost[0][:8]}, which is not in the backup')
            seen.add(sha)
            yield kind, sha, content
    head = _header(chain[-1])
    for want in [*head['refs'].values(), *(h for h in head['staged'].values() if h)]:
        if want not in seen:
            raise BackupError(f'{want[:8]} is named by the backup and not in it')


def verify(source: Path, expect: Optional[list] = None) -> dict:
    """Rebuild every object in memory and check it. Writes nothing.

    expect is the chain this store remembers writing. A folder alone cannot show that its
    newest file was removed; with expect that is found too.
    """
    chain = find_chain(source)
    if expect and chain[-1].name != expect[-1]['file']:
        raise BackupError(f'{expect[-1]["file"]}, the newest backup this store made, is missing there')
    counts = {'mnem': 0, 'ms': 0, 'ck': 0}
    for kind, _sha, _content in _replay(chain):
        counts[kind] += 1
    return {'packs': len(chain), 'bytes': sum(p.stat().st_size for p in chain),
            'memories': counts['mnem'], 'checkpoints': counts['ck'],
            'created': _header(chain[-1])['created']}


def restore(source: Path, to: Path) -> dict:
    """Rebuild the store in a folder that does not exist yet or is empty."""
    from .repo import Repository
    to = Path(to).expanduser().absolute()
    if to.is_symlink() or to.exists() and (not to.is_dir() or any(to.iterdir())):
        raise BackupError(f'{to} is not empty; a restore never writes over anything')
    chain = find_chain(source)
    head = _header(chain[-1])
    to.parent.mkdir(parents=True, exist_ok=True)
    work = to.parent / f'.{to.name}.restoring-{uuid.uuid4().hex[:8]}'
    try:
        dot = work / '.memgit'
        for sub in ('objects', 'refs/threads', 'refs/tags', 'logs/threads'):
            (dot / sub).mkdir(parents=True, exist_ok=True)
        (dot / 'HEAD').write_text(head['head'] + '\n', encoding='utf-8')
        for name in _FILES:
            if name in head['files']:
                (dot / name).write_text(head['files'][name], encoding='utf-8')
        repo = Repository(dot)
        n = 0
        for kind, sha, content in _replay(chain):
            repo.store._write(sha, kind, content, compresslevel=1 if kind == 'ms' else 9)
            n += 1
            if n % 200 == 0:
                _need_space(work)
        for rel, sha in head['refs'].items():
            (dot / 'refs' / rel).parent.mkdir(parents=True, exist_ok=True)
            if rel.startswith('threads/'):
                repo._set_ref(rel[len('threads/'):], sha)
            else:
                (dot / 'refs' / rel).write_text(sha + '\n', encoding='utf-8')
        if _refs(repo) != head['refs']:
            raise BackupError('two threads or tags in this backup have names this disk cannot tell apart')
        repo._rebuild_index()
        base = head.get('index_base')
        if head['staged']:
            index = repo.get_index()
            for slug, sha in head['staged'].items():
                if sha is None:
                    index.pop(slug, None)
                else:
                    index[slug] = sha
            repo._write_index(index, base if base and repo.store.exists(base) else 'HEAD')
        problems = repo.fsck()
        if problems:
            raise BackupError(f'the restored store has problems: {problems[0]}')
        count = len(repo.get_index())
        if to.exists():
            to.rmdir()
        os.replace(work, to)
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    return {'memories': count, 'objects': n, 'created': head['created'], 'path': str(to)}

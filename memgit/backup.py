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
  * Only named things go in: objects, refs, uncommitted changes, config and trust. Never cloud/.

A pack is one gzip stream: a JSON header line, then records "<kind> <id> <length>\\n<bytes>\\n",
then a trailer with the record count and a SHA-256 of every record. Kinds: mnem and ck hold
the object text, ms a whole mindstate, msd a mindstate as edits on its parent's (cloud/wire.py).
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import shutil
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
_CONFIG, _LAST, _LOCK = 'backup.json', 'backup-last.json', 'backup.lock'
_FILES = ('config', 'trusted.json')  # the only non-object files copied


class BackupError(RuntimeError):
    pass


# ── settings and results ─────────────────────────────────────────────────────

@dataclass
class Config:
    enabled: bool = False
    path: Optional[str] = None       # the folder the user named
    id: Optional[str] = None         # this store's subfolder there
    notice: bool = False             # an old automatic backup existed; tell the user it stopped
    old_target: Optional[str] = None
    old_last_ok: Optional[str] = None


@dataclass
class Last:
    ok_at: Optional[str] = None
    attempt_at: Optional[str] = None
    error: Optional[str] = None
    failures: int = 0
    folder: Optional[str] = None     # where the chain below lives
    chain: list = field(default_factory=list)   # [{'file', 'size'}], oldest first
    refs: dict = field(default_factory=dict)
    staged: dict = field(default_factory=dict)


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
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _only(cls, raw: dict):
    return cls(**{k: v for k, v in raw.items() if k in cls.__dataclass_fields__})


def read_config(repo) -> Config:
    raw = _load(repo.path / _CONFIG)
    if raw.get('version') == FORMAT:
        return _only(Config, raw)
    # Written by 0.22 or older, where running was the default. It stays off here.
    return Config(notice=bool(raw.get('last_ok')) and not raw.get('disabled'),
                  old_target=raw.get('last_target'), old_last_ok=raw.get('last_ok'))


def write_config(repo, cfg: Config) -> None:
    # "disabled" is for a 0.22 process still running on this store: it reads that key and stops.
    _save(repo.path / _CONFIG, {'version': FORMAT, 'disabled': True, **asdict(cfg)})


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
    old = read_config(repo)
    cfg = Config(enabled=True, path=str(path), id=old.id or uuid.uuid4().hex[:12])
    write_config(repo, cfg)
    return cfg


def turn_off(repo) -> None:
    old = read_config(repo)
    write_config(repo, Config(path=old.path, id=old.id))


def folder_of(cfg: Config) -> Optional[Path]:
    return Path(cfg.path) / FOLDER / cfg.id if cfg.path and cfg.id else None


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
        # cloud-incoming is a cloud merge's own thread, gone when the merge ends
        if p.is_file() and not p.name.startswith('.') and p.name != 'cloud-incoming':
            sha = p.read_text(encoding='utf-8').strip()
            if sha:
                out[p.relative_to(root).as_posix()] = sha
    return out


def _staged(repo) -> dict[str, Optional[str]]:
    """Memories saved or removed but not committed: slug -> id, or None when removed."""
    head = repo.head_sha()
    committed = repo._mindstate_map(head) if head else {}
    index = repo.get_index()
    out: dict[str, Optional[str]] = {s: h for s, h in index.items() if committed.get(s) != h}
    out.update({s: None for s in committed if s not in index})
    return out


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

    def text(sha):
        if sha not in texts:
            if len(texts) >= 4:
                texts.pop(next(iter(texts)))
            kind, texts[sha] = store._read(sha)
            if kind != 'ms':
                raise BackupError(f'object {sha[:8]} is a {kind}, expected a mindstate')
        return texts[sha]

    def memories(ids):
        for m in ids:
            if m not in done:
                done.add(m)
                kind, content = store._read(m)
                _check('mnem', m, content if kind == 'mnem' else '')
                yield 'mnem', m, content.encode('utf-8')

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
        yield 'ck', sha, store._read(sha)[1].encode('utf-8')
    yield from memories([h for h in staged.values() if h])


# ── packs ────────────────────────────────────────────────────────────────────

def _need_space(folder: Path) -> None:
    free = shutil.disk_usage(folder).free
    if free < MIN_FREE_BYTES:
        raise BackupError(f'only {free / 1024 ** 3:.1f} GB free at {folder}; a backup needs '
                          f'at least {MIN_FREE_BYTES / 1024 ** 3:.0f} GB and will not fill the disk')


def _write_pack(path: Path, header: dict, records, still_wanted: Callable[[], bool],
                progress: Callable[[int], None]) -> int:
    part = path.with_name(f'.{path.name}.{uuid.uuid4().hex[:8]}.part')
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

def _present(folder: Path, entry: dict) -> bool:
    """Is this pack still there? An older macOS leaves .NAME.icloud for a file it evicted."""
    try:
        return (folder / entry['file']).stat().st_size == entry['size']
    except OSError:
        return (folder / f'.{entry["file"]}.icloud').exists()


def _next_seq(folder: Path) -> int:
    nums = [int(p.name.lstrip('.')[:6]) for p in folder.iterdir()
            if SUFFIX in p.name and p.name.lstrip('.')[:6].isdigit()]
    return max(nums, default=0) + 1


def _run(repo, folder: Path, last: Last, still_wanted=lambda: True,
         progress=lambda n: None) -> str:
    """Write what is new to folder. Updates last in place; the caller holds the lock."""
    from . import __version__
    folder.mkdir(parents=True, exist_ok=True)
    _need_space(folder)
    for dead in folder.glob(f'.*{SUFFIX}.*.part'):
        dead.unlink(missing_ok=True)       # ours, from a killed run: the lock is held
    if last.folder != str(folder) or not all(_present(folder, e) for e in last.chain):
        last.chain, last.refs, last.staged, last.folder = [], {}, {}, str(folder)

    with repo._lock():                     # a ref or index caught mid-write would be left out
        refs, staged = _refs(repo), _staged(repo)
    if last.chain and refs == last.refs and staged == last.staged:
        return 'nothing new since the last backup'
    checkpoints, joined = _history(repo, refs, last.refs if last.chain else None)
    chain = last.chain if joined else []
    now = datetime.now(timezone.utc)
    name = (f'{_next_seq(folder):06d}-{"add" if chain else "full"}-'
            f'{now.strftime("%Y%m%dT%H%M%SZ")}{SUFFIX}')
    files = {}
    for f in _FILES:
        try:
            files[f] = (repo.path / f).read_text(encoding='utf-8')
        except OSError:
            pass
    header = {'memgit_backup': FORMAT, 'memgit': __version__, 'created': now.isoformat(),
              'base': chain[-1]['file'] if chain else None, 'refs': refs, 'staged': staged,
              'head': (repo.path / 'HEAD').read_text(encoding='utf-8').strip(), 'files': files}
    n = _write_pack(folder / name, header, _records(repo, checkpoints, staged),
                    still_wanted, progress)
    size = (folder / name).stat().st_size
    last.chain = [*chain, {'file': name, 'size': size}]
    last.refs, last.staged = refs, staged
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
        folder = folder_of(cfg)
        if folder is None or not cfg.enabled:
            return False, 'backup is off; turn it on with: memgit backup on FOLDER'
        last = read_last(repo)
        if auto and not is_due(last):     # another session finished one while this one started
            return False, 'not due'
        last.attempt_at = datetime.now(timezone.utc).isoformat()
        try:
            if not Path(cfg.path).is_dir():
                raise BackupError(f'{cfg.path} is not available (is the drive connected?)')

            def wanted():
                now = read_config(repo)
                return now.enabled and folder_of(now) == folder
            msg = _run(repo, folder, last, wanted, progress)
        except Exception as e:                               # noqa: BLE001
            failed = read_last(repo)
            failed.attempt_at, failed.failures = last.attempt_at, last.failures + 1
            failed.error = f'{type(e).__name__}: {e}'[:300] if not isinstance(e, BackupError) else str(e)[:300]
            write_last(repo, failed)
            return False, failed.error
        last.ok_at, last.error, last.failures = last.attempt_at, None, 0
        write_last(repo, last)
        return True, msg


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
            if (repo.path / _CONFIG).exists() and _load(repo.path / _CONFIG).get('version') != FORMAT:
                write_config(repo, cfg)     # so a 0.22 process still running stops too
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
    else:
        from .store import ObjectStore
        from .toon import parse_toon
        objs = parse_toon(content)
        got = ObjectStore.checkpoint_sha(None, objs[0]) if objs else None
    if got != sha:
        raise BackupError(f'object {sha[:8]} does not match its id')


def find_chain(source: Path) -> list[Path]:
    """The packs to replay, oldest first. source is a pack, or a folder holding one backup."""
    source = Path(source).expanduser()
    if source.is_file():
        newest = source
    else:
        folders = sorted({p.parent for p in source.rglob(f'*{SUFFIX}') if not p.name.startswith('.')})
        if not folders:
            raise BackupError(f'no memgit backup in {source}')
        if len(folders) > 1:
            raise BackupError('more than one backup there; name one:\n  '
                              + '\n  '.join(str(f) for f in folders))
        newest = max(p for p in folders[0].glob(f'*{SUFFIX}') if not p.name.startswith('.'))
    chain, name = [], newest.name
    while name:
        p = newest.parent / name
        if Path(name).name != name or p in chain:
            raise BackupError(f'{chain[-1].name} names a bad base')
        if not p.is_file():
            raise BackupError(f'{name} is missing; later backups build on it')
        chain.append(p)
        name = _header(p).get('base')
    return chain[::-1]


def _replay(chain: list[Path]) -> Iterator[tuple[str, str, str]]:
    """(kind, id, content) of every object, each checked against its id and its references."""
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
    parents = {}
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
                parents[sha] = ck.parent_sha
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


def verify(source: Path) -> dict:
    """Rebuild every object in memory and check it. Writes nothing."""
    chain = find_chain(source)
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
    if to.exists() and (not to.is_dir() or any(to.iterdir())):
        raise BackupError(f'{to} is not empty; a restore never writes over anything')
    chain = find_chain(source)
    head = _header(chain[-1])
    for rel in head['refs']:
        if rel.startswith('/') or '\\' in rel or ':' in rel or '..' in rel.split('/'):
            raise BackupError(f'bad ref name {rel!r}')
    if not head['head'].startswith('threads/') or head['head'] not in head['refs']:
        raise BackupError('the backup does not name a current thread it holds')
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
            if rel.startswith('threads/'):
                repo._set_ref(rel[len('threads/'):], sha)
            else:
                (dot / 'refs' / rel).parent.mkdir(parents=True, exist_ok=True)
                (dot / 'refs' / rel).write_text(sha + '\n', encoding='utf-8')
        repo._rebuild_index()
        if head['staged']:
            index = repo.get_index()
            for slug, sha in head['staged'].items():
                if sha is None:
                    index.pop(slug, None)
                else:
                    index[slug] = sha
            repo._write_index(index)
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

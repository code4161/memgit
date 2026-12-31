"""Repository operations — init, add, commit, log, diff, show, squash, flat-export."""

from __future__ import annotations
import json
import os
import subprocess
import time
import tomllib
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from .models import (
    Checkpoint, DiffSummary, MindState, MindStateEntry, Mnemonic, Thread,
)
from .markup import clean_for_context
from .store import ObjectStore, object_cache as _object_cache


# ── git argument safety ───────────────────────────────────────────────────────
#
# `git_push` / `git_pull` / `memgit git init --remote` hand their `remote` and
# `branch` straight to `subprocess.run(['git', ...])`. No shell is involved, so
# there is nothing to quote — but argv is not inert either:
#
#   * git reads any argument starting with '-' as an OPTION, not as a
#     positional. That is how a remote name becomes `--upload-pack=<cmd>` or
#     `--receive-pack=<cmd>`, both of which are commands git then runs.
#   * a remote URL using the `ext::` transport IS a command line by definition —
#     git-remote-ext executes it. `fd::` is the same class.
#   * a newline in a branch name splits config and refspec parsing downstream.
#
# The values arrive from a CLI argument, a teammate's checked-in config or an
# MCP caller, so they are checked before they become argv. These return an error
# STRING rather than raising: every caller here already reports (ok, message).

_GIT_REMOTE_DENY_SCHEMES = ('ext::', 'fd::')

#: git check-ref-format, restricted to what a branch name may never contain.
_BRANCH_FORBIDDEN_CHARS = set(' \t~^:?*[\\')


def validate_git_remote(remote: str) -> Optional[str]:
    """Error message if `remote` is unsafe to pass to git as a remote, else None.

    Accepts both a remote NAME (`origin`) and a URL, because git's positional
    accepts either. Rejects option-shaped values and the transports whose URL is
    an executable command.
    """
    if not isinstance(remote, str) or not remote.strip():
        return 'Refusing git remote: empty'
    if remote.startswith('-'):
        return (f'Refusing git remote {remote!r}: a leading "-" makes git read '
                f'it as an option, not a remote')
    if any(c in remote for c in ('\n', '\r', '\0')):
        return f'Refusing git remote {remote!r}: contains a control character'
    lowered = remote.lower()
    for scheme in _GIT_REMOTE_DENY_SCHEMES:
        if lowered.startswith(scheme):
            return (f'Refusing git remote {remote!r}: the "{scheme}" transport '
                    f'runs its URL as a command')
    return None


def validate_git_branch(branch: str) -> Optional[str]:
    """Error message if `branch` is not a valid, safe branch name, else None.

    A subset of `git check-ref-format --branch`, applied without shelling out to
    git so the refusal happens before any process is spawned.
    """
    if not isinstance(branch, str) or not branch.strip():
        return 'Refusing git branch: empty'
    if branch.startswith('-'):
        return (f'Refusing git branch {branch!r}: a leading "-" makes git read '
                f'it as an option, not a branch')
    if any(c in branch for c in _BRANCH_FORBIDDEN_CHARS):
        return f'Refusing git branch {branch!r}: contains a character git forbids'
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in branch):
        return f'Refusing git branch {branch!r}: contains a control character'
    if '..' in branch or '@{' in branch:
        return f'Refusing git branch {branch!r}: contains ".." or "@{{"'
    if branch == '@' or branch.endswith('.lock') or branch.endswith('/'):
        return f'Refusing git branch {branch!r}: not a valid ref name'
    if branch.startswith('/') or branch.startswith('.') or branch.endswith('.'):
        return f'Refusing git branch {branch!r}: not a valid ref name'
    if '//' in branch:
        return f'Refusing git branch {branch!r}: not a valid ref name'
    return None


def default_store_candidates() -> list[Path]:
    """Well-known store locations, in the same order `memgit init` auto-detects.

    MEMGIT_STORE overrides everything: when set it is the ONLY candidate —
    an explicit store must never silently fall back to a different one
    (tests point it at a tmp dir precisely so they can never touch the
    live store).
    """
    env = os.environ.get('MEMGIT_STORE', '').strip()
    if env:
        return [Path(env).expanduser()]
    home = Path.home()
    return [
        home / '.claude' / 'memgit-store',
        home / '.cursor' / 'memgit-store',
        home / '.windsurf' / 'memgit-store',
        home / '.memgit-store',
    ]


#: A lock older than this is considered abandoned (crashed process) and broken.
#: Sentinel: stats(project=_UNSET) means "auto-detect the project", so callers
#: can still pass project=None to force a deliberately-global render.
_UNSET = object()

LOCK_STALE_SECONDS = 60.0
#: How long a writer waits for the lock before giving up.
LOCK_TIMEOUT_SECONDS = float(os.environ.get('MEMGIT_LOCK_TIMEOUT', '10'))


class LockTimeout(RuntimeError):
    """Could not acquire the store lock — another agent holds it."""



# detect_injection result per memory SHA. A SHA names its content, so the
# answer never goes stale; without this every listing re-ran the patterns on
# every memory, and a save lists the store more than once.
_INJECTION_BY_SHA: dict[str, bool] = {}


def _looks_injected(m: Mnemonic) -> bool:
    from .sanitize import detect_injection
    if not m.sha:
        return bool(detect_injection(m.rule or '', m.body or ''))
    hit = _INJECTION_BY_SHA.get(m.sha)
    if hit is None:
        hit = bool(detect_injection(m.rule or '', m.body or ''))
        _INJECTION_BY_SHA[m.sha] = hit
    return hit

#: Parsed TOON_INDEX per path, keyed by the file's stamp (see Repository.get_index).
_INDEX_CACHE: dict[str, tuple[tuple, dict[str, str]]] = {}


class Repository:
    """A memgit repository rooted at `.memgit/`."""

    def __init__(self, memgit_dir: Path):
        self.path = memgit_dir
        self.store = ObjectStore(memgit_dir)
        self._lock_depth = 0  # same-process re-entrancy for the store lock

    # ── Store lock (multi-agent write safety) ─────────────────────────────────

    @property
    def _lock_path(self) -> Path:
        return self.path / 'memgit.lock'

    def _try_break_stale_lock(self):
        """Remove the lockfile only when its owner is provably gone, or it aged out.

        🔴 An EMPTY lockfile is a lock being BORN, never an abandoned one.
        Acquisition is `os.open(O_CREAT|O_EXCL)` followed by `os.write` of the
        owner token, and between those two calls the file exists with zero
        bytes. The previous version read that empty file, computed `pid = 0`,
        skipped the liveness check because `pid > 0` was false, and fell
        through to `not pid_alive` — deleting a lock that was alive and about
        to be used. The thread then acquired the same lock, and two writers ran
        the read-modify-write of TOON_INDEX at once, so one memory was dropped
        from both the index and HEAD's MindState with no error raised and a
        clean fsck. Measured 2026-09-06: 3/120 runs lost a memory, and a
        holder-counter saw max 3 concurrent holders with 5 exclusion
        violations. Treating an unstamped lock as dead is the whole bug.
        """
        lp = self._lock_path
        try:
            raw = lp.read_text().split()
            age = time.time() - lp.stat().st_mtime
        except (OSError, ValueError):
            return  # vanished under us, or unreadable — not ours to break

        aged_out = age > LOCK_STALE_SECONDS
        if not raw:
            # Unstamped: someone is between O_EXCL and the write. Only an
            # aged-out lock this shape is genuinely abandoned (a crash in the
            # window), and LOCK_STALE_SECONDS is long enough to be safe.
            if aged_out:
                self._unlink_lock_if(lp, expect=None)
            return

        try:
            pid = int(raw[0])
        except ValueError:
            if aged_out:
                self._unlink_lock_if(lp, expect=None)
            return

        from .proc import pid_alive
        owner_dead = pid > 0 and not pid_alive(pid)
        if owner_dead or aged_out:
            self._unlink_lock_if(lp, expect=self._lock_token(raw))

    @staticmethod
    def _lock_token(raw: list[str]) -> str:
        """The owner identity inside a lockfile: `pid uuid`, ignoring the timestamp.

        The file is written as `pid uuid unixtime`. Comparing the WHOLE line
        against a token is a bug that costs the lock its release: the token has
        two fields, the file has three, so equality never held and every
        acquisition leaked until it aged out.
        """
        return ' '.join(raw[:2])

    @staticmethod
    def _unlink_lock_if(lp: Path, expect: Optional[str], wait: float = 0) -> None:
        """Delete the lockfile only if it is still the one we judged.

        Without this the breaker can delete a lock created by someone else in
        the microseconds since it decided to break, and a releasing holder can
        drop a lock that was taken over — either way turning one stale lock
        into a live race.

        Windows refuses to delete a file another process has open, and every
        waiter opens this one to see who holds it. A holder that gave up there
        left its lock behind, and no save worked until it aged out. So a release
        passes `wait` and tries again, for at most that many seconds.
        """
        deadline = time.monotonic() + wait
        while True:
            try:
                if expect is not None:
                    if Repository._lock_token(lp.read_text().split()) != expect:
                        return
                lp.unlink()
                return
            except PermissionError:
                if time.monotonic() >= deadline:
                    return
                time.sleep(0.005)
            except OSError:
                return

    @contextmanager
    def _lock(self, timeout: float = None):
        """Advisory whole-store write lock (git-style lockfile).

        Serializes index/ref mutations across processes so concurrent agents
        can't interleave read-modify-write cycles. Re-entrant within one
        Repository instance. Raises LockTimeout if the lock stays held.
        """
        if self._lock_depth > 0:
            self._lock_depth += 1
            try:
                yield
            finally:
                self._lock_depth -= 1
            return

        timeout = LOCK_TIMEOUT_SECONDS if timeout is None else timeout
        deadline = time.monotonic() + timeout
        # Token identifies THIS acquisition, not just this process: threads in
        # one process share a pid, and release must never delete a lock that
        # someone else has since taken.
        token = f'{os.getpid()} {uuid.uuid4().hex}'
        while True:
            try:
                fd = os.open(self._lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    os.write(fd, f'{token} {time.time():.0f}\n'.encode())
                finally:
                    os.close(fd)
                break
            except (FileExistsError, PermissionError) as e:
                # Windows answers PermissionError while the last holder's file is being deleted.
                if isinstance(e, PermissionError) and os.name != 'nt':
                    raise
                self._try_break_stale_lock()
                if time.monotonic() >= deadline:
                    raise LockTimeout(
                        f'store locked by another process ({self._lock_path}) — '
                        f'retried for {timeout:.0f}s'
                    )
                time.sleep(0.05)

        self._lock_depth = 1
        try:
            yield
        finally:
            self._lock_depth = 0
            # Only drop the lock if it is still OURS. If a breaker removed it
            # and another writer acquired, unlinking here would release THEIR
            # critical section and cascade the very race this lock prevents.
            self._unlink_lock_if(self._lock_path, expect=token, wait=5)

    # ── Discovery ─────────────────────────────────────────────────────────────

    @classmethod
    def find(cls, start: Path = None) -> Optional['Repository']:
        """Walk up from start looking for a `.memgit/` directory.

        If none is found, fall back to the well-known store locations that
        `memgit init` auto-detects, so commands work from any directory.
        """
        def is_store(candidate: Path) -> bool:
            # A directory this user may not read (a service account started
            # from another user's home, measured 2026-11-11) is not a store;
            # it used to end every command in a PermissionError traceback.
            try:
                return candidate.is_dir()
            except OSError:
                return False

        try:
            current = Path(start or Path.cwd())
        except OSError:      # the working directory was removed under us
            current = None
        while current is not None:
            candidate = current / '.memgit'
            if is_store(candidate):
                return cls(candidate)
            parent = current.parent
            if parent == current:
                break
            current = parent

        for store in default_store_candidates():
            candidate = store / '.memgit'
            if is_store(candidate):
                return cls(candidate)
        return None

    # ── Init ──────────────────────────────────────────────────────────────────

    @classmethod
    def init(cls, project_dir: Path) -> 'Repository':
        """Initialize a new repository in `project_dir`."""
        memgit = project_dir / '.memgit'
        for sub in ['objects', 'refs/threads', 'refs/tags', 'logs/threads']:
            (memgit / sub).mkdir(parents=True, exist_ok=True)

        (memgit / 'HEAD').write_text('threads/main\n')
        _write_config(memgit / 'config', {
            'core': {'author': os.environ.get('USER', 'unknown'), 'version': 1},
            'thread': {'default': 'main'},
        })

        repo = cls(memgit)

        # Create flat memories directory for git-native sync
        (project_dir / 'memories').mkdir(exist_ok=True)

        # Root checkpoint with empty MindState
        now = datetime.now(timezone.utc)
        ms = MindState(timestamp=now, entries=[])
        ms_sha = repo.store.write_mindstate(ms)

        ck = Checkpoint(
            mindstate_sha=ms_sha,
            timestamp=now,
            trigger='explicit',
            message='Initial checkpoint',
            author=_env_author(),
            session_id=str(uuid.uuid4()),
            parent_sha=None,
            diff_summary=DiffSummary(),
        )
        ck_sha = repo.store.write_checkpoint(ck)
        repo._set_ref('main', ck_sha)
        repo._write_index({})
        return repo

    # ── Thread / HEAD ─────────────────────────────────────────────────────────

    def current_thread(self) -> str:
        head = (self.path / 'HEAD').read_text().strip()
        return head.removeprefix('threads/')

    def head_sha(self, thread: str = None) -> Optional[str]:
        ref = self.path / 'refs' / 'threads' / (thread or self.current_thread())
        return ref.read_text().strip() if ref.exists() else None

    def _set_ref(self, thread: str, sha: str):
        ref = self.path / 'refs' / 'threads' / thread
        ref.parent.mkdir(parents=True, exist_ok=True)
        ref.write_text(sha + '\n')
        log = self.path / 'logs' / 'threads' / thread
        log.parent.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).isoformat()
        with open(log, 'a') as f:
            f.write(f'{ts} {sha}\n')

    # ── TOON_INDEX (staging area) ─────────────────────────────────────────────

    def get_index(self) -> dict[str, str]:
        """Load TOON_INDEX → {slug: mnem_sha}. The parse is kept per file stamp (inode,
        mtime, size): a save read the index five times (issue 2). Any write, by this process
        or another, changes the stamp; the caller gets its own copy."""
        idx_path = self.path / 'TOON_INDEX'
        try:
            st = idx_path.stat()
        except FileNotFoundError:
            return {}
        stamp = (str(idx_path), st.st_ino, st.st_mtime_ns, st.st_size)
        hit = _INDEX_CACHE.get(stamp[0])
        if hit and hit[0] == stamp:
            return dict(hit[1])
        result: dict[str, str] = {}
        for line in idx_path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            # rsplit tolerates legacy slugs containing spaces instead of
            # silently dropping the entry (the SHA is always the last field).
            parts = line.rsplit(None, 1)
            if len(parts) == 2:
                result[parts[0]] = parts[1]
        _INDEX_CACHE[stamp[0]] = (stamp, dict(result))
        return result

    def get_index_base(self) -> Optional[str]:
        """The checkpoint SHA the staging index was built from.

        Read from the `# checkpoint:` header. Used by commit() to detect that
        another agent moved HEAD since this index was staged (→ auto-merge).
        """
        idx_path = self.path / 'TOON_INDEX'
        if not idx_path.exists():
            return None
        for line in idx_path.read_text().splitlines():
            if line.startswith('# checkpoint:'):
                sha = line.split(':', 1)[1].strip()
                return None if sha in ('', 'none') else sha
        return None

    def _write_index(self, index: dict[str, str], base_sha: Optional[str] = 'HEAD'):
        """Write TOON_INDEX.

        base_sha: checkpoint the index derives from. Default 'HEAD' stamps the
        current head; staging ops pass the preserved base so a concurrent
        commit by another agent is still detected at commit time.
        """
        thread = self.current_thread()
        if base_sha == 'HEAD':
            base_sha = self.head_sha()
        lines = [
            '# TOON_INDEX v1',
            f'# thread: {thread}',
            f'# checkpoint: {base_sha or "none"}',
        ]
        for slug in sorted(index):
            lines.append(f'{slug} {index[slug]}')
        _INDEX_CACHE.pop(str(self.path / 'TOON_INDEX'), None)
        (self.path / 'TOON_INDEX').write_text('\n'.join(lines) + '\n')

    def _rebuild_index(self):
        """Rebuild TOON_INDEX from the HEAD checkpoint's MindState."""
        sha = self.head_sha()
        if not sha:
            self._write_index({})
            return
        ck = self.store.read_checkpoint(sha)
        ms = self.store.read_mindstate(ck.mindstate_sha)
        self._write_index({e.slug: e.mnem_sha for e in ms.entries})

    # ── Mnemonic operations ───────────────────────────────────────────────────

    def add(self, m: Mnemonic) -> str:
        """Write a mnemonic and stage it in the index. Returns SHA.

        The slug is normalized to index-safe characters: the index format is
        space-delimited, so a slug containing whitespace would be unparseable
        on read-back and the memory would silently vanish.
        """
        import re as _re
        safe = _re.sub(r'[^A-Za-z0-9_-]+', '-', m.slug).strip('-')
        if not safe:
            raise ValueError(f'invalid slug: {m.slug!r}')
        m.slug = safe
        if not (m.rule or '').strip():
            raise ValueError(f'empty rule for {m.slug!r} — a memory with no '
                             'fact is unrecallable')
        # Record the git repository the memory was saved in, so the same
        # project cloned at another path, on another machine or by a teammate
        # finds it (project.py, "Repository identity").
        from .project import stamp_repo
        stamp_repo(m)
        with self._lock():
            sha = self.store.write_mnemonic(m)
            index = self.get_index()
            base = self.get_index_base()
            index[m.slug] = sha
            self._write_index(index, base_sha=base)
        return sha

    def remove(self, slug: str) -> bool:
        """Remove a slug from the index (does not delete objects). Returns True if it existed."""
        with self._lock():
            index = self.get_index()
            if slug not in index:
                return False
            base = self.get_index_base()
            del index[slug]
            self._write_index(index, base_sha=base)
        return True

    def get(self, slug: str) -> Optional[Mnemonic]:
        index = self.get_index()
        sha = index.get(slug)
        return self._apply_local_trust(self.store.read_mnemonic(sha)) if sha else None

    # ── Local trust for instruction-shaped text ───────────────────────────────
    # A memory whose text reads like an instruction to the model is held as
    # unverified until a person confirms it on THIS machine (memgit verify).
    # The confirmation is a list of content SHAs kept beside the store and never
    # synced, so a teammate (or a hostile writer) cannot mark their own memory
    # trusted, and any edit to a confirmed memory needs confirming again.
    _TRUST_FILE = 'trusted.json'

    def _trusted_shas(self) -> set[str]:
        try:
            data = json.loads((self.path / self._TRUST_FILE).read_text(encoding='utf-8'))
            return set(data.get('shas') or [])
        except (OSError, ValueError, AttributeError):
            return set()

    def trust(self, sha: str) -> None:
        shas = self._trusted_shas()
        if sha in shas:
            return
        shas.add(sha)
        path = self.path / self._TRUST_FILE
        tmp = path.with_suffix('.json.tmp')
        tmp.write_text(json.dumps({'shas': sorted(shas)}, indent=1), encoding='utf-8')
        tmp.replace(path)

    def _apply_local_trust(self, m: Mnemonic, trusted: Optional[set[str]] = None) -> Mnemonic:
        if m.unverified:
            return m
        if not _looks_injected(m):
            return m
        if m.sha and m.sha in (self._trusted_shas() if trusted is None else trusted):
            return m
        m.unverified = True
        return m

    #: Filename of the pre-parsed corpus pool (see `_prime_from_snapshot`).
    _SNAPSHOT = 'corpus.json'

    def _snapshot_path(self) -> Path:
        return self.path / 'cache' / self._SNAPSHOT

    def _prime_from_snapshot(self, wanted: set[str]) -> None:
        """Bulk-fill the parsed-object cache from one file instead of N gzips.

        The pool is keyed by SHA, and a SHA identifies its content, so a row
        can never be stale: an entry for a memory that has since been edited
        simply belongs to a SHA nobody asks for any more. That is why this
        needs no invalidation logic and no fingerprint — the correctness comes
        from content addressing, exactly as it does for the in-process cache.
        A missing, truncated or unreadable pool is not an error: every SHA it
        fails to supply is read from the object store as before.
        """
        try:
            rows = json.loads(self._snapshot_path().read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return
        if not isinstance(rows, list):
            return
        for row in rows:
            try:
                sha = row.get('sha')
                if sha not in wanted or sha in _object_cache():
                    continue
                ts = row.get('timestamp')
                fields = {k: v for k, v in row.items() if k != 'timestamp'}
                _object_cache()[sha] = Mnemonic(
                    timestamp=datetime.fromisoformat(ts) if ts else None, **fields)
            except (AttributeError, TypeError, ValueError):
                continue

    def _write_snapshot(self, mnemonics: list[Mnemonic]) -> None:
        """Rewrite the pool. Atomic, best-effort, never fatal.

        Written by whichever process paid the cold load, so the next session on
        this machine does not pay it again. Concurrent writers are safe: for a
        given set of memories they produce the same bytes, and the rename is
        atomic, so a reader sees either the old complete file or the new one.
        """
        rows = []
        for m in mnemonics:
            if not m.sha:
                continue
            d = dict(m.__dict__)
            d['timestamp'] = m.timestamp.isoformat() if m.timestamp else None
            rows.append(d)
        path = self._snapshot_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix('.json.tmp')
            tmp.write_text(json.dumps(rows, separators=(',', ':')), encoding='utf-8')
            tmp.replace(path)
        except (OSError, TypeError, ValueError):
            try:
                tmp.unlink(missing_ok=True)
            except (OSError, UnboundLocalError):
                pass

    def list(self, shared: bool = False) -> list[Mnemonic]:
        """Every memory in the index, with local trust applied.

        Costs a pass over the whole store, so a caller that needs it twice in
        one operation should list once and pass the result along.

        shared=True hands out the cached instances without a per-memory copy, for
        read-only callers on the save path (issue 2). A memory that local trust marks
        unverified is still copied first, so the cache never changes.
        """
        index = self.get_index()
        shas = set(index.values())
        cache = _object_cache()
        cold = [s for s in shas if s not in cache]
        if cold:
            self._prime_from_snapshot(shas)
            missed = [s for s in cold if s not in cache]
        else:
            missed = []
        result = []
        read = self.store.read_mnemonic_shared if shared else self.store.read_mnemonic
        for slug, sha in index.items():
            try:
                result.append(read(sha))
            except Exception:
                pass
        # Rewrite the pool when it did not supply everything this load needed,
        # which covers both a missing file and one that has fallen behind.
        if missed or (cold and not self._snapshot_path().exists()):
            self._write_snapshot(result)
        # After the snapshot, so the pool keeps each memory as stored.
        trusted = self._trusted_shas()
        if shared:
            from .store import _clone
            result = [self._apply_local_trust(_clone(m), trusted)
                      if (not m.unverified and _looks_injected(m)
                          and not (m.sha and m.sha in trusted)) else m
                      for m in result]
        else:
            result = [self._apply_local_trust(m, trusted) for m in result]
        from .project import learn_repos
        learn_repos(result)
        return result

    # ── Commit ────────────────────────────────────────────────────────────────

    def uncommitted_slugs(self, thread: Optional[str] = None) -> list[str]:
        """Slugs staged in the index but not in the thread HEAD's MindState.

        `add` writes a mnemonic and stages it; only `commit` puts it in a
        checkpoint. Everything that leaves this machine — cloud push, git sync,
        backup — ships CHECKPOINTS, so a staged-but-uncommitted memory is
        invisible to all of them. Callers that are about to transmit state
        should say so rather than reporting a successful no-op: measured
        2026-09-06, `cloud push` answered "created (2 objects up)" while
        shipping none of the user's memory, and the receiving machine then
        reported a clean, empty, fsck-OK store.
        """
        index = self.get_index()
        committed = self._mindstate_map(self.head_sha(thread))
        return sorted(s for s, sha in index.items() if committed.get(s) != sha)

    def _mindstate_map(self, ck_sha: Optional[str]) -> dict[str, str]:
        """slug → mnem_sha map for a checkpoint's MindState ({} for None)."""
        if not ck_sha:
            return {}
        try:
            ck = self.store.read_checkpoint(ck_sha)
            ms = self.store.read_mindstate(ck.mindstate_sha)
            return {e.slug: e.mnem_sha for e in ms.entries}
        except Exception:
            return {}

    def _merge_maps(
        self,
        base: dict[str, str],
        theirs: dict[str, str],
        ours: dict[str, str],
    ) -> tuple[dict[str, str], list[str]]:
        """Three-way merge of slug→sha maps. Returns (merged, conflicted_slugs).

        Standard rules: a side that didn't touch a slug defers to the side
        that did; both touching it identically is trivial; both touching it
        differently is a conflict, resolved by newest mnemonic timestamp
        (delete loses to an edit).
        """
        merged: dict[str, str] = {}
        conflicts: list[str] = []
        for slug in set(base) | set(theirs) | set(ours):
            b, t, o = base.get(slug), theirs.get(slug), ours.get(slug)
            if t == o:
                winner = o
            elif t == b:      # only we changed it
                winner = o
            elif o == b:      # only they changed it
                winner = t
            else:             # both changed → newest mnemonic wins; edit beats delete
                conflicts.append(slug)
                if t is None:
                    winner = o
                elif o is None:
                    winner = t
                else:
                    try:
                        t_ts = self.store.read_mnemonic(t).timestamp
                        o_ts = self.store.read_mnemonic(o).timestamp
                        # Mnemonic timestamps are stored to the minute, so two
                        # machines editing the same memory often tie. "Ours on a
                        # tie" gave each machine a different winner and their
                        # stores never agreed again (measured 2026-11-11). The
                        # object id breaks the tie the same way everywhere.
                        winner = t if (t_ts, t) > (o_ts, o) else o
                    except Exception:
                        winner = max(t, o)
            if winner is not None:
                merged[slug] = winner
        return merged, sorted(conflicts)

    def commit(self, message: str = None, trigger: str = 'explicit',
               autosync: bool = True) -> Optional[str]:
        """Checkpoint the current index. Returns checkpoint SHA or None if no changes.

        Multi-agent safe: runs under the store lock, and if HEAD moved past the
        index's base checkpoint (another agent committed since this index was
        staged) the two states are three-way merged instead of clobbered.

        autosync=False skips starting a cloud sync after the checkpoint, for a
        caller (the remote MCP server) that pushes the store itself.
        """
        with self._lock():
            sha = self._commit_locked(message, trigger)
        if sha and autosync:
            # Outside the lock: the sync worker takes it again to read the store.
            from .cloud.auto import trigger as autosync
            autosync(self.path)
        return sha

    def _commit_locked(self, message: str = None, trigger: str = 'explicit') -> Optional[str]:
        now = datetime.now(timezone.utc)
        index = self.get_index()

        # CAS check: did another agent move HEAD since this index was staged?
        base = self.get_index_base()
        head_now = self.head_sha()
        merged_note = ''
        if head_now and base != head_now:
            base_map = self._mindstate_map(base)
            head_map = self._mindstate_map(head_now)
            index, conflicts = self._merge_maps(base_map, head_map, index)
            merged_note = f'(auto-merged over {head_now[:8]}'
            merged_note += f', {len(conflicts)} conflict{"s" if len(conflicts) != 1 else ""} resolved) ' \
                if conflicts else ') '
            if trigger == 'explicit':
                trigger = 'merge'

        entries = [MindStateEntry(slug=s, mnem_sha=h) for s, h in index.items()]
        new_ms = MindState(timestamp=now, entries=entries)
        new_ms_sha = self.store.mindstate_sha(new_ms)

        # Compare against HEAD
        if head_now:
            old_ck = self.store.read_checkpoint(head_now)
            if old_ck.mindstate_sha == new_ms_sha:
                # Same state as HEAD. Rewrite its object if a killed write left it empty
                # (code4161/memgit#1); a stat when it is healthy.
                self.store.write_mindstate(new_ms)
                if merged_note:
                    # Merge resolved to exactly HEAD's state — adopt it so the
                    # index base is fresh and status reads clean.
                    self._rebuild_index()
                return None  # nothing changed
            try:
                old_ms = self.store.read_mindstate(old_ck.mindstate_sha)
            except (OSError, EOFError, ValueError, UnicodeDecodeError, AssertionError):
                # HEAD's state object is unreadable (code4161/memgit#1). Commit anyway, so
                # the store moves on to a readable state; the diff counts everything as added.
                old_ms = MindState(timestamp=now, entries=[])
        else:
            old_ms = MindState(timestamp=now, entries=[])

        self.store.write_mindstate(new_ms)

        # Compute diff
        old_map = {e.slug: e.mnem_sha for e in old_ms.entries}
        new_map = {e.slug: e.mnem_sha for e in new_ms.entries}
        diff = DiffSummary(
            added=[s for s in new_map if s not in old_map],
            removed=[s for s in old_map if s not in new_map],
            modified=[s for s in old_map if s in new_map and old_map[s] != new_map[s]],
            unchanged=[s for s in old_map if s in new_map and old_map[s] == new_map[s]],
        )

        if message is None:
            parts = []
            if diff.added:
                sample = ', '.join(diff.added[:3])
                suffix = '...' if len(diff.added) > 3 else ''
                parts.append(f'Added {len(diff.added)}: {sample}{suffix}')
            if diff.modified:
                sample = ', '.join(diff.modified[:3])
                suffix = '...' if len(diff.modified) > 3 else ''
                parts.append(f'Updated {len(diff.modified)}: {sample}{suffix}')
            if diff.removed:
                sample = ', '.join(diff.removed[:3])
                suffix = '...' if len(diff.removed) > 3 else ''
                parts.append(f'Removed {len(diff.removed)}: {sample}{suffix}')
            message = '; '.join(parts) or 'No changes'

        if merged_note:
            message = merged_note + message

        ck = Checkpoint(
            mindstate_sha=new_ms_sha,
            timestamp=now,
            trigger=trigger,
            message=message,
            author=self._author(),
            session_id=str(uuid.uuid4()),
            parent_sha=head_now,
            diff_summary=diff,
        )
        ck_sha = self.store.write_checkpoint(ck)
        thread = self.current_thread()
        self._set_ref(thread, ck_sha)
        # The new HEAD's state is exactly these entries; writing them saves re-reading the
        # object just written (issue 2).
        self._write_index({e.slug: e.mnem_sha for e in entries})

        # Incremental chain-count update — O(1) instead of a history walk
        from .toon import format_ts
        cached = self._read_counts().get(thread)
        if head_now is None:
            self._update_count_cache(thread, ck_sha, 1, format_ts(now))
        elif cached and cached.get('head') == head_now:
            self._update_count_cache(
                thread, ck_sha, int(cached['count']) + 1,
                cached.get('first_ts', format_ts(now)),
            )

        # Rebuild the tag→count cache the context-recall hook reads. Done at
        # commit time so the per-tool-call hook never has to load the store.
        # Both caches read the same listing, so the store is walked once.
        try:
            listed = self.list(shared=True)
        except Exception:
            listed = None
        from .links import write_tagmap
        write_tagmap(self, listed)
        # Same for the action gate: it runs before every Bash/Write/Edit call
        # and reads only this cache.
        from .gate import write_trigger_cache
        write_trigger_cache(self, listed)
        return ck_sha

    # ── History ───────────────────────────────────────────────────────────────

    def log(self, limit: int = 10, thread: str = None, skip: int = 0) -> list[Checkpoint]:
        """Return checkpoint chain from HEAD, newest first.

        skip: number of newest checkpoints to page past (git log --skip).
        """
        result = []
        sha = self.head_sha(thread)
        skipped = 0
        while sha and len(result) < limit:
            try:
                ck = self.store.read_checkpoint(sha)
            except Exception:
                break
            if skipped < skip:
                skipped += 1
            else:
                result.append(ck)
            sha = ck.parent_sha
        return result

    # ── Chain-count cache (long-history scaling) ──────────────────────────────

    @property
    def _counts_path(self) -> Path:
        return self.path / 'cache' / 'counts.json'

    def _read_counts(self) -> dict:
        try:
            return json.loads(self._counts_path.read_text())
        except (OSError, json.JSONDecodeError):
            return {}

    def _write_counts(self, counts: dict):
        self._counts_path.parent.mkdir(parents=True, exist_ok=True)
        self._counts_path.write_text(json.dumps(counts))

    def _update_count_cache(self, thread: str, head: str, count: int, first_ts: str):
        counts = self._read_counts()
        counts[thread] = {'head': head, 'count': count, 'first_ts': first_ts}
        self._write_counts(counts)

    def chain_info(self, thread: str = None) -> tuple[int, Optional[datetime]]:
        """(checkpoint count, root timestamp) for a thread, O(1) when cached.

        The cache is keyed to the current head SHA — any mismatch (older
        version wrote history, squash, manual surgery) falls back to a full
        walk and repopulates it.
        """
        thread = thread or self.current_thread()
        head = self.head_sha(thread)
        if head is None:
            return 0, None

        cached = self._read_counts().get(thread)
        if cached and cached.get('head') == head:
            try:
                from .toon import _parse_ts
                return int(cached['count']), _parse_ts(cached['first_ts'])
            except (KeyError, ValueError):
                pass

        # Cache miss — full walk, then repopulate
        count = 0
        first_ts = None
        sha = head
        while sha:
            try:
                ck = self.store.read_checkpoint(sha)
            except Exception:
                break
            count += 1
            first_ts = ck.timestamp
            sha = ck.parent_sha
        if first_ts is not None:
            from .toon import format_ts
            self._update_count_cache(thread, head, count, format_ts(first_ts))
        return count, first_ts

    def diff(self, sha1: str = None, sha2: str = None) -> DiffSummary:
        """Diff two checkpoints. Defaults to HEAD^ → HEAD."""
        sha2 = sha2 or self.head_sha()
        if sha2 is None:
            return DiffSummary()

        if sha1 is None:
            ck2 = self.store.read_checkpoint(sha2)
            sha1 = ck2.parent_sha

        if sha1 is None:
            old_ms = MindState(timestamp=datetime.now(timezone.utc), entries=[])
        else:
            ck1 = self.store.read_checkpoint(sha1)
            old_ms = self.store.read_mindstate(ck1.mindstate_sha)

        ck2 = self.store.read_checkpoint(sha2)
        new_ms = self.store.read_mindstate(ck2.mindstate_sha)

        old_map = {e.slug: e.mnem_sha for e in old_ms.entries}
        new_map = {e.slug: e.mnem_sha for e in new_ms.entries}

        return DiffSummary(
            added=[s for s in new_map if s not in old_map],
            removed=[s for s in old_map if s not in new_map],
            modified=[s for s in old_map if s in new_map and old_map[s] != new_map[s]],
            unchanged=[s for s in old_map if s in new_map and old_map[s] == new_map[s]],
        )

    def diff_full(self, sha1: str = None, sha2: str = None) -> list[tuple[str, str, Optional[Mnemonic], Optional[Mnemonic]]]:
        """Return detailed diff: list of (slug, status, old_mnem, new_mnem).

        status: 'added' | 'removed' | 'modified' | 'unchanged'
        """
        sha2 = sha2 or self.head_sha()
        if sha2 is None:
            return []

        if sha1 is None:
            ck2 = self.store.read_checkpoint(sha2)
            sha1 = ck2.parent_sha

        if sha1 is None:
            old_ms = MindState(timestamp=datetime.now(timezone.utc), entries=[])
        else:
            ck1 = self.store.read_checkpoint(sha1)
            old_ms = self.store.read_mindstate(ck1.mindstate_sha)

        ck2 = self.store.read_checkpoint(sha2)
        new_ms = self.store.read_mindstate(ck2.mindstate_sha)

        old_map = {e.slug: e.mnem_sha for e in old_ms.entries}
        new_map = {e.slug: e.mnem_sha for e in new_ms.entries}
        all_slugs = sorted(set(old_map) | set(new_map))

        result = []
        for slug in all_slugs:
            old_sha = old_map.get(slug)
            new_sha = new_map.get(slug)
            old_m = self.store.read_mnemonic(old_sha) if old_sha else None
            new_m = self.store.read_mnemonic(new_sha) if new_sha else None

            if old_sha is None:
                status = 'added'
            elif new_sha is None:
                status = 'removed'
            elif old_sha != new_sha:
                status = 'modified'
            else:
                status = 'unchanged'
            result.append((slug, status, old_m, new_m))

        return result

    # ── Rollback ──────────────────────────────────────────────────────────────

    def resolve_ref(self, ref: str) -> Optional[str]:
        """Resolve 'HEAD', 'HEAD~n', or a checkpoint SHA prefix to a full SHA."""
        ref = ref.strip()
        upper = ref.upper()
        if upper == 'HEAD':
            return self.head_sha()
        if upper.startswith('HEAD~'):
            try:
                n = int(ref[5:])
            except ValueError:
                return None
            sha = self.head_sha()
            for _ in range(n):
                if not sha:
                    return None
                try:
                    sha = self.store.read_checkpoint(sha).parent_sha
                except Exception:
                    return None
            return sha
        # SHA prefix — resolve via the object store's fan-out directories
        # (O(1) in history length; the old chain walk was O(n) per lookup).
        if len(ref) >= 4 and all(c in '0123456789abcdef' for c in ref.lower()):
            full = self.store.resolve_sha(ref.lower())
            if full and self.store.exists(full):
                try:
                    self.store.read_checkpoint(full)  # must be a checkpoint
                    return full
                except Exception:
                    return None
        return None

    def rollback(self, ref: str, dry_run: bool = False) -> tuple[Optional[str], DiffSummary]:
        """Restore the memory state to checkpoint `ref` (git-revert style).

        Creates a NEW checkpoint whose MindState equals the target's —
        history is preserved, no objects are deleted.
        Returns (new_checkpoint_sha, diff current→target). The sha is None
        on dry_run or when the state already matches the target.
        """
        target_sha = self.resolve_ref(ref)
        if target_sha is None:
            raise ValueError(f'cannot resolve ref: {ref}')
        target_ck = self.store.read_checkpoint(target_sha)
        target_ms = self.store.read_mindstate(target_ck.mindstate_sha)
        target_index = {e.slug: e.mnem_sha for e in target_ms.entries}

        current = self.get_index()
        diff = DiffSummary(
            added=[s for s in target_index if s not in current],
            removed=[s for s in current if s not in target_index],
            modified=[s for s in current if s in target_index and current[s] != target_index[s]],
            unchanged=[s for s in current if s in target_index and current[s] == target_index[s]],
        )
        if dry_run:
            return None, diff

        with self._lock():
            self._write_index(target_index)
            new_sha = self.commit(
                message=f'rollback to {target_sha[:8]}', trigger='rollback',
            )
        if new_sha and self.memories_dir.exists():
            self.write_flat()
        return new_sha, diff

    # ── Thread management ─────────────────────────────────────────────────────

    def thread_create(self, name: str, description: str = '') -> Thread:
        head = self.head_sha()
        if head is None:
            raise ValueError('No HEAD checkpoint to branch from')
        self._set_ref(name, head)
        ck = self.store.read_checkpoint(head)
        return Thread(name=name, head_sha=head, created_at=ck.timestamp, description=description)

    def thread_list(self) -> list[Thread]:
        threads_dir = self.path / 'refs' / 'threads'
        result = []
        for p in threads_dir.rglob('*'):
            if p.is_file():
                name = str(p.relative_to(threads_dir))
                sha = p.read_text().strip()
                try:
                    ck = self.store.read_checkpoint(sha)
                    result.append(Thread(name=name, head_sha=sha, created_at=ck.timestamp))
                except Exception:
                    result.append(Thread(name=name, head_sha=sha, created_at=datetime.now(timezone.utc)))
        return result

    def thread_switch(self, name: str):
        ref = self.path / 'refs' / 'threads' / name
        if not ref.exists():
            raise ValueError(f'Thread {name!r} does not exist')
        with self._lock():
            (self.path / 'HEAD').write_text(f'threads/{name}\n')
            self._rebuild_index()

    # ── Merge (multi-agent: thread-per-agent workflows) ───────────────────────

    def merge_base(self, sha_a: str, sha_b: str) -> Optional[str]:
        """Nearest common ancestor of two checkpoints (None if unrelated)."""
        ancestors: set[str] = set()
        sha = sha_a
        while sha:
            ancestors.add(sha)
            try:
                sha = self.store.read_checkpoint(sha).parent_sha
            except Exception:
                break
        sha = sha_b
        while sha:
            if sha in ancestors:
                return sha
            try:
                sha = self.store.read_checkpoint(sha).parent_sha
            except Exception:
                break
        return None

    def merge_thread(self, other: str, message: str = None) -> tuple[Optional[str], list[str], DiffSummary]:
        """Merge another thread's memory state into the current thread.

        Three-way merge against the nearest common ancestor; conflicts resolve
        to the newest mnemonic (edit beats delete). Returns
        (new_checkpoint_sha_or_None, conflicted_slugs, diff_vs_before).
        History of both threads is preserved — this only advances the current
        thread with a merge checkpoint.
        """
        theirs_head = self.head_sha(other)
        if theirs_head is None:
            raise ValueError(f'Thread {other!r} does not exist')

        with self._lock():
            ours_head = self.head_sha()
            if ours_head is None:
                raise ValueError('Current thread has no checkpoint')

            base_sha = self.merge_base(ours_head, theirs_head)
            base_map = self._mindstate_map(base_sha)
            ours_map = self.get_index()          # includes staged changes
            theirs_map = self._mindstate_map(theirs_head)

            merged, conflicts = self._merge_maps(base_map, theirs_map, ours_map)

            before = dict(ours_map)
            diff = DiffSummary(
                added=[s for s in merged if s not in before],
                removed=[s for s in before if s not in merged],
                modified=[s for s in before if s in merged and before[s] != merged[s]],
                unchanged=[s for s in before if s in merged and before[s] == merged[s]],
            )

            self._write_index(merged)
            msg = message or (
                f'merge thread {other!r} ({theirs_head[:8]})'
                + (f' — {len(conflicts)} conflict{"s" if len(conflicts) != 1 else ""} resolved'
                   if conflicts else '')
            )
            new_sha = self.commit(message=msg, trigger='merge')
        if new_sha and self.memories_dir.exists():
            self.write_flat()
        return new_sha, conflicts, diff

    # ── Integrity ─────────────────────────────────────────────────────────────

    def fsck(self, rebuild_index: bool = False, full: bool = False,
             repair: bool = False) -> list[str]:
        """Verify repository integrity by READING objects, not only finding them: a 0-byte
        object exists and cannot be read (code4161/memgit#1). Checks every indexed memory,
        HEAD's checkpoint and its state, and with full=True every checkpoint on the thread
        and its state. repair=True rewrites an unreadable state object from the current
        index when the index hashes to that same state (content addressed, so the rewrite
        is byte-for-byte the lost object), and removes leftover temporary files.
        Returns the errors that remain."""
        errors = []
        index = self.get_index()
        for slug, sha in index.items():
            if not self.store.exists(sha):
                errors.append(f'MISSING mnemonic object: {slug} → {sha[:8]}')
            elif not self.store.readable(sha):
                errors.append(f'UNREADABLE mnemonic object: {slug} → {sha[:8]}')
        head = self.head_sha()
        rebuilt = None
        if repair:
            entries = [MindStateEntry(slug=s, mnem_sha=h) for s, h in index.items()]
            rebuilt = MindState(timestamp=datetime.now(timezone.utc), entries=entries)
            tmpdir = self.store.root / 'tmp'
            if tmpdir.exists():
                for t in tmpdir.glob('*.tmp'):
                    try:
                        t.unlink()
                    except OSError:
                        pass
        sha = head
        seen = 0
        while sha:
            label = 'HEAD checkpoint' if sha == head else 'checkpoint'
            if not self.store.exists(sha):
                errors.append(f'MISSING {label}: {sha[:8]}')
                break
            try:
                ck = self.store.read_checkpoint(sha)
            except (OSError, EOFError, ValueError, UnicodeDecodeError, AssertionError):
                errors.append(f'UNREADABLE {label}: {sha[:8]}')
                break
            ms_sha = ck.mindstate_sha
            if not self.store.readable(ms_sha):
                fixed = False
                if rebuilt is not None and self.store.mindstate_sha(rebuilt) == ms_sha:
                    self.store._obj_path(ms_sha).unlink(missing_ok=True)
                    self.store.write_mindstate(rebuilt)
                    fixed = self.store.readable(ms_sha)
                if not fixed:
                    what = 'MISSING' if not self.store.exists(ms_sha) else 'UNREADABLE'
                    errors.append(f'{what} state {ms_sha[:8]} of {label} {sha[:8]}'
                                  + ('' if repair else ' (memgit fsck --repair rebuilds it when '
                                     'the current index matches that state)'))
            seen += 1
            if not full:
                break
            sha = ck.parent_sha
        if rebuild_index:
            self._rebuild_index()
        return errors

    # ── Resume (session-start orientation) ────────────────────────────────────

    def resume_context(self, checkpoints: int = 5, recent: int = 10,
                       project: Optional[str] = None) -> dict:
        """A bounded digest of 'where we left off' for session start.

        Structured for an AI agent picking up work: last checkpoints (what
        happened), staged-but-uncommitted changes (work in flight), recently
        updated memories (what changed lately), and critical memories (rules
        that always apply). Deliberately compact — a resume primer, not a dump.

        project: when given and the store has memories for it, the recent
        list is drawn from that project first — a session in project A should
        not open with project B's latest work.
        """
        thread = self.current_thread()
        head = self.head_sha()

        from .project import memory_affinity, project_affinity
        from .links import filter_active, entity_index
        all_mnemonics = self.list()

        # Recent checkpoint history — scoped like everything else in this
        # digest: a session in project A must not open with project B's
        # commit log. A checkpoint stays iff any slug it touched (diff
        # summary, or its `save: <slug>` message) resolves via the CURRENT
        # index to a family-or-global memory; checkpoints whose resolvable
        # slugs are all foreign — and, with a project set, checkpoints where
        # nothing resolves at all (bulk syncs of removed slugs, empty roots)
        # — are dropped. With no project the list is unfiltered, as before.
        cks = self._scoped_checkpoints(checkpoints, project, all_mnemonics)
        ck_list = []
        for ck in cks:
            d = ck.diff_summary
            ck_list.append({
                'sha': (ck.sha or '')[:8],
                'timestamp': ck.timestamp,
                'trigger': ck.trigger,
                'author': ck.author,
                'message': ck.message,
                'added': len(d.added) if d else 0,
                'modified': len(d.modified) if d else 0,
                'removed': len(d.removed) if d else 0,
            })

        # Staged (uncommitted) work in flight
        index = self.get_index()
        committed = self._mindstate_map(head)
        staged = {
            'new': sorted(s for s in index if s not in committed),
            'updated': sorted(s for s in index if s in committed and index[s] != committed[s]),
            'removed': sorted(s for s in committed if s not in index),
        }

        # Recently updated memories (by mnemonic timestamp) + critical set.
        # Superseded memories are invisible here: resume is the trust surface,
        # and a digest that shows retired state teaches the model to distrust
        # the digest. The full (annotated) set stays on `list`.
        mnemonics = filter_active(all_mnemonics)
        by_recency = sorted(mnemonics, key=lambda m: m.timestamp, reverse=True)
        if project:
            # Exact workspace first, then the same project tree (a session in
            # BITS/bits_back still counts BITS memories as its own), then
            # global (unscoped) memories. Other projects' scoped memories are
            # NEVER pulled in as filler — a new client project's first
            # session must not open with another client's content.
            exact = [m for m in by_recency
                     if memory_affinity(m, project) == 2]
            # family includes memories a teammate shared with this organisation
            family = [m for m in by_recency
                      if memory_affinity(m, project) == 1]
            unscoped = [m for m in by_recency if not m.project]
            pool = exact + family + unscoped
            project_is_new = not (exact or family)
        else:
            pool = by_recency
            project_is_new = False
        # Status board (type 'tr') — live entity state, one tracker per entity,
        # updated by re-saving the same slug. Scoped like the recent pool
        # (project tree + unscoped): a global tracker is global state. Computed
        # BEFORE the recent list so the two surfaces don't show the same slug
        # twice — the board already carries that entity's current state.
        if project:
            tracker_pool = [m for m in mnemonics
                            if not m.project
                            or memory_affinity(m, project) >= 1]
        else:
            tracker_pool = [m for m in mnemonics if not m.project]
        trackers = [
            {'slug': m.slug, 'rule': clean_for_context(m.rule),
             'timestamp': m.timestamp, 'tags': m.tags}
            for m in sorted((m for m in tracker_pool
                             if m.type_code == 'tr' and not m.unverified),
                            key=lambda m: m.timestamp, reverse=True)
        ][:8]
        tracker_slugs = {t['slug'] for t in trackers}

        # Recent list keeps unverified memories (so the agent SEES a candidate
        # to confirm) but tags them, so they're never mistaken for trusted state.
        recent_mems = [
            {'slug': m.slug, 'type': m.type_code, 'priority': m.priority,
             'timestamp': m.timestamp, 'rule': clean_for_context(m.rule),
             'project': m.project,
             'unverified': m.unverified}
            for m in pool if m.slug not in tracker_slugs
        ][:recent]
        critical_pool = mnemonics
        if project:
            # Critical rules follow the same scoping: this project's tree
            # plus global rules — not every project's always-apply set.
            # A rule shared with the organisation (share="org") is a team rule:
            # it applies in every repository of that organisation.
            critical_pool = [
                m for m in mnemonics
                if not m.project or memory_affinity(m, project) >= 1
            ]
        # Ranked, not alphabetical: the digest shows the first few, and a
        # slug sort decided which by spelling (2026-10-23: 168 critical rules,
        # 20 shown, and the two that were then broken both sat past the cut).
        # Order: this exact workspace before its family before global; rules
        # about behaviour (fb/cn) before facts; most recently saved or
        # corrected first, because a rule saved as a correction is the one
        # most likely to be broken again; then how often it has surfaced.
        try:
            from .usage import read_usage
            usage = read_usage(self)
        except Exception:
            usage = {}

        def _crit_key(m):
            aff = project_affinity(m.project, project) if (project and m.project) else 0
            kind = 0 if m.type_code in ('fb', 'cn') else 1
            hits = int((usage.get(m.slug) or {}).get('hits', 0) or 0)
            return (-aff, kind, -m.timestamp.timestamp(), -hits, m.slug)

        critical = [
            {'slug': m.slug, 'rule': clean_for_context(m.rule),
             'triggered': bool(m.triggers)}
            for m in sorted(critical_pool, key=_crit_key)
            if m.priority == 3 and not m.unverified   # candidates never "always apply"
        ]

        # Core operating guide (type 'co') — a per-project navigation aid that
        # is ALWAYS injected in full (its body, not the clipped rule), so any
        # host instantly knows which tools/skills to reach for even when its
        # own CLAUDE.md/skills aren't configured. Per-project scoped (Q3): a
        # session only sees its own project tree's core, never another's; with
        # no project context, only unscoped core shows. It is a fallback aid,
        # NOT authority — the repo's own rules win on conflict.
        # A guide shared with the organisation is the team's guide: it reaches
        # every repository of that organisation, after the repository's own.
        if project:
            core_pool = [m for m in mnemonics
                         if memory_affinity(m, project) >= 1]
        else:
            core_pool = [m for m in mnemonics if not m.project]
        core = [
            {'slug': m.slug, 'rule': clean_for_context(m.rule),
             'body': clean_for_context(m.body) or None,
             'team': bool(project) and memory_affinity(m, project) == 1
                     and project_affinity(m.project, project) == 0}
            for m in sorted(core_pool, key=lambda m: (
                -(memory_affinity(m, project) if project else 0), m.slug))
            if m.type_code == 'co' and not m.unverified   # never inject unverified guidance
        ]

        # (Status board `trackers` computed above, before the recent list.)

        # Entity index — tag→count depth advertisement. Counts are what turn
        # a passive reader of this digest into an active search_memories
        # caller (measured conversion without them: 6.8%).
        topics = entity_index(mnemonics, project)

        # A project with real history but no core guide: the only surface the
        # model reliably reads is this digest, so the seed nudge lives here.
        core_missing = bool(
            project and not core and not project_is_new
            and sum(1 for m in mnemonics
                    if project_affinity(m.project, project) >= 1) >= 10
        )

        count, first_ts = self.chain_info(thread)
        return {
            'thread': thread,
            'project': project,
            'project_is_new': project_is_new,
            # When this label holds nothing, the labels that do: the same
            # repository checked out at another path shows up here, and the
            # digest must not tell an agent to rebuild what is already stored.
            'other_projects': (sorted(
                ((p, n) for p, n in __import__('collections').Counter(
                    m.project for m in mnemonics
                    if m.project and m.project != '_unknown').items()),
                key=lambda kv: -kv[1])[:5] if project_is_new else []),
            'head': (head or '')[:8],
            'checkpoint_count': count,
            'history_since': first_ts,
            'total_memories': len(mnemonics),
            'checkpoints': ck_list,
            'staged': staged,
            'recent_memories': recent_mems,
            'critical_memories': critical,
            'core_memories': core,
            'tracker_memories': trackers,
            'entity_index': topics,
            'core_missing': core_missing,
            'maintenance': self.maintenance_hint(count),
            'durability': self._durability_hint(),
            'cloud_sync': self._cloud_sync_problem(),
        }

    def _cloud_sync_problem(self) -> Optional[str]:
        """One line when this store is set to sync and its last sync failed.

        A failed background sync is recorded in autosync-last.json and was only
        visible to someone who ran `memgit cloud auto status`. The agent kept
        saving into a store whose memories no longer left the machine (a lapsed
        plan answers 402 on push), and nothing it reads said so.
        """
        import json as _json
        d = self.path / 'cloud'
        try:
            state = _json.loads((d / 'state.json').read_text())
            last = _json.loads((d / 'autosync-last.json').read_text())
        except (OSError, ValueError):
            return None
        if not state.get('autosync') or last.get('ok') is not False:
            return None
        err = ' '.join(str(last.get('error') or 'unknown error').split())[:300]
        return (f'the last cloud sync ({last.get("at", "?")}) failed: {err}. Memories saved '
                'here are not reaching other machines or the team until it succeeds; '
                '`memgit cloud sync` shows the error and retries.')

    def _durability_hint(self) -> Optional[str]:
        """Backup warning for the digest, or None while safe. Never raises."""
        try:
            from .backup import status_line
            return status_line(self)
        except Exception:
            return None

    def _scoped_checkpoints(self, checkpoints: int,
                            project: Optional[str],
                            all_mnemonics: list[Mnemonic]) -> list[Checkpoint]:
        """The checkpoint list for the resume digest, project-scoped.

        With no project: the newest `checkpoints`, unchanged behavior. With
        a project: scan a larger window (checkpoints*6) newest-first and keep
        a checkpoint iff any slug it touched — diff_summary added/modified/
        removed, or the `save: <slug>` message pattern — resolves via the
        current index to a memory that is family-of-project or explicitly
        global. Slugs that no longer resolve say nothing about the project,
        so a checkpoint with only foreign or only unresolvable slugs is
        dropped rather than leaked. Returns the first `checkpoints`
        survivors.
        """
        if not project:
            return self.log(limit=checkpoints)

        import re as _re
        from .project import same_project_family
        by_slug = {m.slug: m for m in all_mnemonics}
        kept: list[Checkpoint] = []
        for ck in self.log(limit=checkpoints * 6):
            slugs: set[str] = set()
            d = ck.diff_summary
            if d:
                slugs.update(d.added, d.modified, d.removed)
            m = _re.match(r'save:\s+(\S+)', ck.message or '')
            if m:
                slugs.add(m.group(1))
            resolvable = [by_slug[s] for s in slugs if s in by_slug]
            if any(mm.project is None
                   or same_project_family(mm.project, project)
                   for mm in resolvable):
                kept.append(ck)
                if len(kept) >= checkpoints:
                    break
        return kept

    #: Above this many checkpoints, surface a maintenance hint in resume/status.
    MAINTENANCE_CHECKPOINTS = 500
    #: Above this store size, surface a maintenance hint.
    MAINTENANCE_BYTES = 50 * 1024 * 1024

    def maintenance_hint(self, checkpoint_count: int = None) -> Optional[str]:
        """One-line self-maintenance signal, or None while healthy.

        The primary operator of memgit is an AI agent — it won't read docs to
        learn when to compact, so the store tells it at the moment of use.
        Cheap: cached count check first, then one stat per object file.
        """
        if checkpoint_count is None:
            checkpoint_count, _ = self.chain_info()
        if checkpoint_count > self.MAINTENANCE_CHECKPOINTS:
            return (f'history has {checkpoint_count} checkpoints — run '
                    f'`memgit gc --squash-keep {self.MAINTENANCE_CHECKPOINTS // 2}` '
                    f'to compact (archives what it collapses; current state untouched)')
        _, byts = self.disk_usage()
        if byts > self.MAINTENANCE_BYTES:
            return (f'store is {byts // (1024 * 1024)} MB — run `memgit gc` '
                    f'to sweep unreachable objects')
        return None

    # ── GC (space reclamation) ────────────────────────────────────────────────

    def disk_usage(self) -> tuple[int, int]:
        """(object_count, total_bytes) of the object store."""
        count = 0
        total = 0
        for p in self.store.objects_dir.rglob('*'):
            if p.is_file():
                count += 1
                total += p.stat().st_size
        return count, total

    def _reachable_shas(self) -> set[str]:
        """Every object SHA reachable from any thread ref, tag, or the staging index."""
        reachable: set[str] = set()

        ref_shas: list[str] = []
        for refs_dir in (self.path / 'refs' / 'threads', self.path / 'refs' / 'tags'):
            if refs_dir.is_dir():
                for p in refs_dir.rglob('*'):
                    if p.is_file():
                        ref_shas.append(p.read_text().strip())

        for start in ref_shas:
            sha = start
            while sha and sha not in reachable:
                reachable.add(sha)
                try:
                    ck = self.store.read_checkpoint(sha)
                except Exception:
                    break
                if ck.mindstate_sha and ck.mindstate_sha not in reachable:
                    reachable.add(ck.mindstate_sha)
                    try:
                        ms = self.store.read_mindstate(ck.mindstate_sha)
                        for e in ms.entries:
                            reachable.add(e.mnem_sha)
                    except Exception:
                        pass
                sha = ck.parent_sha

        # Staged-but-uncommitted mnemonics must survive
        for sha in self.get_index().values():
            reachable.add(sha)
        return reachable

    def gc(self, dry_run: bool = False, reflog_keep: int = 1000) -> dict:
        """Reclaim space: delete unreachable objects, trim reflogs.

        Conservative by design — only sweeps objects that are provably
        unreachable from every thread ref, tag, and the staging index.
        Reachable history is never touched. Run after `squash` to actually
        free the collapsed checkpoints' storage.
        """
        with self._lock():
            reachable = self._reachable_shas()

            objects_before, bytes_before = self.disk_usage()
            deleted = 0
            bytes_freed = 0
            for p in sorted(self.store.objects_dir.rglob('*')):
                if not p.is_file():
                    continue
                sha = p.parent.parent.name + p.parent.name + p.name
                if sha in reachable:
                    continue
                deleted += 1
                bytes_freed += p.stat().st_size
                if not dry_run:
                    p.unlink()

            if not dry_run:
                # Drop now-empty fan-out directories
                for p in sorted(self.store.objects_dir.rglob('*'), reverse=True):
                    if p.is_dir():
                        try:
                            p.rmdir()
                        except OSError:
                            pass

            # Trim reflogs: cap length and drop entries whose checkpoint is gone
            reflog_trimmed = 0
            logs_dir = self.path / 'logs' / 'threads'
            if logs_dir.is_dir():
                for lf in logs_dir.rglob('*'):
                    if not lf.is_file():
                        continue
                    lines = lf.read_text().splitlines()
                    kept = [
                        ln for ln in lines[-reflog_keep:]
                        if len(ln.split()) == 2 and ln.split()[1] in reachable
                    ]
                    if len(kept) < len(lines):
                        reflog_trimmed += len(lines) - len(kept)
                        if not dry_run:
                            lf.write_text('\n'.join(kept) + ('\n' if kept else ''))

        cache_deleted = self.gc_caches(dry_run=dry_run)

        return {
            'objects_before': objects_before,
            'objects_deleted': deleted,
            'objects_after': objects_before - (0 if dry_run else deleted),
            'bytes_before': bytes_before,
            'bytes_freed': bytes_freed,
            'reflog_entries_trimmed': reflog_trimmed,
            'cache_files_deleted': cache_deleted,
            'dry_run': dry_run,
        }

    #: Session-cache subdirectories swept by gc_caches (one file per session).
    SESSION_CACHE_KINDS = ('recall', 'recall-hints', 'ctx-recall', 'stop-guard',
                           'action-gate', 'gate-context')
    #: Session-cache files older than this are dead weight — sessions don't
    #: resume after a month.
    CACHE_MAX_AGE_DAYS = 30

    def gc_caches(self, max_age_days: int = None, dry_run: bool = False) -> int:
        """Delete per-session cache files older than `max_age_days`.

        The hooks write one small file per session under
        `.memgit/cache/{recall,recall-hints,ctx-recall,stop-guard}` and only
        ever prune when a single directory passes 512 entries — a store used
        daily accumulates hundreds of dead session files long before that.
        Best-effort and silent: also called opportunistically at the end of
        `sync`. Returns the number of files deleted (or that would be).
        """
        if max_age_days is None:
            max_age_days = self.CACHE_MAX_AGE_DAYS
        cutoff = time.time() - max_age_days * 86400
        deleted = 0
        for kind in self.SESSION_CACHE_KINDS:
            d = self.path / 'cache' / kind
            if not d.is_dir():
                continue
            try:
                entries = list(d.iterdir())
            except OSError:
                continue
            for p in entries:
                try:
                    if p.is_file() and p.stat().st_mtime < cutoff:
                        if not dry_run:
                            p.unlink()
                        deleted += 1
                except OSError:
                    pass
        return deleted

    # ── Flat memories/ directory (git-native sync) ────────────────────────────

    @property
    def memories_dir(self) -> Path:
        return self.path.parent / 'memories'

    def write_flat(self, previous: dict | None = None):
        """Write every indexed memory as a readable .toon file under memories/.

        This is the git sync surface — users can `git push` this directory to
        share memories across machines and teammates. Each file is human-readable
        and diffable with standard git tools.

        previous: the index the files were last written from. When given, only
        memories whose object changed are rewritten: a cloud pull of one memory
        into a 10,000-memory store spent 11 s rewriting all of them (2026-12-04).
        """
        from .toon import serialize_mnemonic
        mdir = self.memories_dir
        mdir.mkdir(exist_ok=True)

        index = self.get_index()
        current_slugs: set[str] = set()

        if previous is not None:
            for slug, sha in index.items():
                current_slugs.add(slug)
                if previous.get(slug) == sha and (mdir / f'{slug}.toon').exists():
                    continue
                try:
                    m = self.store.read_mnemonic(sha)
                    (mdir / f'{slug}.toon').write_text(serialize_mnemonic(m) + '\n', encoding='utf-8')
                except Exception:
                    pass
            for slug in set(previous) - current_slugs:
                (mdir / f'{slug}.toon').unlink(missing_ok=True)
            return

        for slug, sha in index.items():
            try:
                m = self.store.read_mnemonic(sha)
                toon_text = serialize_mnemonic(m)
                (mdir / f'{slug}.toon').write_text(toon_text + '\n', encoding='utf-8')
                current_slugs.add(slug)
            except Exception:
                pass

        # Remove stale files for deleted memories
        for f in mdir.glob('*.toon'):
            if f.stem not in current_slugs:
                f.unlink()

    def import_flat(self) -> int:
        """Import memories from memories/ flat files into the object store.

        Used after a `git pull` to absorb teammate memory updates.
        Returns the number of memories imported.
        """
        from .toon import parse_toon
        from .models import Mnemonic as MnemType
        mdir = self.memories_dir
        if not mdir.exists():
            return 0
        count = 0
        for f in sorted(mdir.glob('*.toon')):
            try:
                objs = parse_toon(f.read_text(encoding='utf-8', errors='replace'))
                for obj in objs:
                    if isinstance(obj, MnemType):
                        self.add(obj)
                        count += 1
            except Exception:
                pass
        return count

    # ── Git integration ───────────────────────────────────────────────────────

    def git_init(self) -> bool:
        """Run `git init` in the store root (parent of .memgit/).

        Creates a .gitignore that tracks memories/ but ignores the binary
        object blobs. Returns True if successful."""
        store_root = self.path.parent
        gitignore = store_root / '.gitignore'
        if not gitignore.exists():
            gitignore.write_text(
                '# memgit object blobs — large and redundant with memories/\n'
                '.memgit/objects/\n'
                '.memgit/logs/\n'
                '*.pyc\n'
            )
        try:
            if not (store_root / '.git').exists():
                subprocess.run(['git', 'init'], cwd=store_root, check=True,
                               capture_output=True)
            return True
        except Exception:
            return False

    def git_status(self) -> Optional[str]:
        """Return git status output for the store root, or None if not a git repo."""
        store_root = self.path.parent
        if not (store_root / '.git').exists():
            return None
        try:
            r = subprocess.run(['git', 'status', '--short'], cwd=store_root,
                               capture_output=True, text=True, check=True)
            return r.stdout.strip()
        except Exception:
            return None

    def _check_git_args(self, remote: str, branch: str) -> Optional[str]:
        """Error message if these git arguments are unsafe, else None."""
        return validate_git_remote(remote) or validate_git_branch(branch)

    def git_push(self, remote: str = 'origin', branch: str = 'main',
                 message: str = None) -> tuple[bool, str]:
        """Write flat files then `git add + commit + push`.

        Returns (success, output_message).
        """
        store_root = self.path.parent
        if not (store_root / '.git').exists():
            return False, 'Not a git repo — run `memgit git init` first'
        bad = self._check_git_args(remote, branch)
        if bad:
            return False, bad
        self.write_flat()
        head_sha = self.head_sha() or 'none'
        commit_msg = message or f'memgit: checkpoint {head_sha[:8]}'
        try:
            subprocess.run(['git', 'add', 'memories/', '.memgit/refs/'], cwd=store_root,
                           check=True, capture_output=True)
            r = subprocess.run(
                ['git', 'diff', '--cached', '--quiet'],
                cwd=store_root, capture_output=True,
            )
            if r.returncode == 0:
                return True, 'Nothing to push (no changes since last git commit)'
            subprocess.run(['git', 'commit', '-m', commit_msg], cwd=store_root,
                           check=True, capture_output=True)
            subprocess.run(['git', 'push', '-u', remote, branch], cwd=store_root,
                           check=True, capture_output=True)
            return True, f'Pushed to {remote}/{branch}'
        except subprocess.CalledProcessError as e:
            return False, e.stderr.decode() if e.stderr else str(e)

    def git_pull(self, remote: str = 'origin', branch: str = 'main') -> tuple[bool, str, int]:
        """Pull from git remote then import flat files.

        Returns (success, message, memories_imported).
        """
        store_root = self.path.parent
        if not (store_root / '.git').exists():
            return False, 'Not a git repo', 0
        bad = self._check_git_args(remote, branch)
        if bad:
            return False, bad, 0
        try:
            subprocess.run(['git', 'pull', remote, branch], cwd=store_root,
                           check=True, capture_output=True)
            count = self.import_flat()
            if count > 0:
                sha = self.commit(f'pull: imported {count} memories from {remote}/{branch}')
                return True, f'Pulled {count} memories', count
            return True, 'Already up to date', 0
        except subprocess.CalledProcessError as e:
            return False, e.stderr.decode() if e.stderr else str(e), 0

    # ── Squash (scale to 10k+ commits) ───────────────────────────────────────

    def squash(
        self,
        keep_last: int = None,
        older_than_days: int = None,
        dry_run: bool = False,
    ) -> dict:
        """Squash old checkpoints into a single baseline checkpoint.

        Like `git rebase -i --autosquash`, but for memory history. Keeps the
        full current memory state; collapses old checkpoint metadata.

        Args:
            keep_last: Keep this many recent checkpoints; squash the rest.
            older_than_days: Squash all checkpoints older than N days.
            dry_run: Preview only, no changes.

        Returns dict with squash summary.
        """
        with self._lock():
            return self._squash_locked(keep_last, older_than_days, dry_run)

    def _squash_locked(
        self,
        keep_last: int = None,
        older_than_days: int = None,
        dry_run: bool = False,
    ) -> dict:
        all_cks = self.log(limit=10_000)
        if len(all_cks) < 3:
            return {'squashed': 0, 'kept': len(all_cks), 'dry_run': dry_run}

        # Determine the cut point
        now = datetime.now(timezone.utc)
        cut_idx = None

        if keep_last is not None:
            cut_idx = keep_last
        elif older_than_days is not None:
            cutoff = now - timedelta(days=older_than_days)
            for i, ck in enumerate(all_cks):
                if ck.timestamp < cutoff:
                    cut_idx = i
                    break
        else:
            cut_idx = max(1, len(all_cks) // 2)  # default: halve history

        if cut_idx is None or cut_idx >= len(all_cks):
            return {'squashed': 0, 'kept': len(all_cks), 'dry_run': dry_run}

        kept_cks = all_cks[:cut_idx]          # newest N checkpoints, keep as-is
        squashed_cks = all_cks[cut_idx:]      # older ones, collapse to one baseline

        baseline_ck = squashed_cks[0]         # oldest of the squashed set = the baseline

        summary = {
            'kept': len(kept_cks),
            'squashed': len(squashed_cks),
            'baseline_sha': baseline_ck.sha[:8] if baseline_ck.sha else '?',
            'baseline_ts': baseline_ck.timestamp.strftime('%Y-%m-%d'),
            'dry_run': dry_run,
        }

        if dry_run:
            return summary

        # Step 0: Archive the collapsed checkpoints' metadata before rewriting.
        # Compaction must be lossless-in-substance: the objects go away (via gc)
        # but the one-line record of each checkpoint survives in an append-only,
        # greppable log that gc never touches.
        archive = self.path / 'logs' / 'archive' / self.current_thread()
        archive.parent.mkdir(parents=True, exist_ok=True)
        from .toon import format_ts
        with open(archive, 'a', encoding='utf-8') as f:
            for ck in reversed(squashed_cks):  # oldest first
                d = ck.diff_summary
                delta = (f'+{len(d.added)} ~{len(d.modified)} -{len(d.removed)}'
                         if d else '')
                msg = ck.message.replace('\t', ' ').replace('\n', ' ')
                f.write(f'{(ck.sha or "?")[:16]}\t{format_ts(ck.timestamp)}\t'
                        f'{ck.trigger}\t{ck.author}\t{delta}\t{msg}\n')

        # Step 1: Write a new "squash root" checkpoint that has no parent —
        # this is the baseline. It carries the MindState from the oldest squashed
        # checkpoint so the memory content at that point in time is preserved.
        squash_root = Checkpoint(
            mindstate_sha=baseline_ck.mindstate_sha,
            timestamp=baseline_ck.timestamp,
            trigger='squash',
            message=f'squash root: {len(squashed_cks)} older checkpoints collapsed',
            author=baseline_ck.author,
            session_id=baseline_ck.session_id,
            parent_sha=None,   # no parent — this is the new root
            diff_summary=DiffSummary(),
        )
        squash_root_sha = self.store.write_checkpoint(squash_root)

        # Step 2: Rewrite kept chain so oldest_kept.parent → squash_root
        oldest_kept = kept_cks[-1]
        remap: dict[str, str] = {}

        rewritten_oldest = Checkpoint(
            mindstate_sha=oldest_kept.mindstate_sha,
            timestamp=oldest_kept.timestamp,
            trigger=oldest_kept.trigger,
            message=f'(squashed {len(squashed_cks)} older checkpoints) {oldest_kept.message}',
            author=oldest_kept.author,
            session_id=oldest_kept.session_id,
            parent_sha=squash_root_sha,
            diff_summary=oldest_kept.diff_summary,
        )
        remap[oldest_kept.sha] = self.store.write_checkpoint(rewritten_oldest)

        # Step 3: Walk newer checkpoints, updating each parent pointer
        for ck in reversed(kept_cks[:-1]):
            parent = remap.get(ck.parent_sha, ck.parent_sha)
            updated = Checkpoint(
                mindstate_sha=ck.mindstate_sha,
                timestamp=ck.timestamp,
                trigger=ck.trigger,
                message=ck.message,
                author=ck.author,
                session_id=ck.session_id,
                parent_sha=parent,
                diff_summary=ck.diff_summary,
            )
            remap[ck.sha] = self.store.write_checkpoint(updated)

        # Step 4: Update HEAD. Keep the index CONTENT untouched — staged
        # (uncommitted) work must survive a squash; only the base checkpoint
        # pointer moves to the rewritten head (same state, new sha).
        newest_kept_sha = remap.get(kept_cks[0].sha, kept_cks[0].sha)
        thread = self.current_thread()
        staged_index = self.get_index()
        self._set_ref(thread, newest_kept_sha)
        self._write_index(staged_index, base_sha=newest_kept_sha)

        # History was rewritten — refresh the chain-count cache
        self._update_count_cache(
            thread, newest_kept_sha, len(kept_cks) + 1,
            format_ts(baseline_ck.timestamp),
        )

        summary['new_head'] = newest_kept_sha[:8]
        summary['archive'] = str(archive)
        return summary

    # ── Stats ─────────────────────────────────────────────────────────────────

    def stats(self, project=_UNSET) -> dict:
        """Store health + measured context-cost figures.

        `project` scopes the digest/floor render to a workspace; the default
        auto-detects it from the environment (what a real session pays here).
        Pass an explicit label (or None for global) to override.

        Honest by construction: every number is either MEASURED (a real
        render, a real count) or labeled an estimate. No simulated query
        mixes, no sessions-per-week extrapolations, no model pricing — the
        old "savings" block invented all three and taught operators to
        distrust the rest of the output.
        """
        from .tokens import all_memories_tokens, count_tokens, memory_tokens

        mnemonics = self.list()
        if not mnemonics:
            return {'total': 0}

        full_tokens = all_memories_tokens(mnemonics)
        avg_mem_tokens = full_tokens / len(mnemonics) if mnemonics else 0

        critical = [m for m in mnemonics if m.priority == 3]
        critical_tokens = sum(memory_tokens(m) for m in critical)

        # Measured: the resume digest is what a session actually pays at
        # start — render it for real and count it.
        rc = None
        try:
            from .cli import _format_resume_plain
            from .project import detect_project
            # Project-aware, like a real session: a project-scoped core guide
            # (and its always-on rules-file cost) only shows under its project.
            proj = detect_project() if project is _UNSET else project
            rc = self.resume_context(project=proj)
            resume_digest_tokens = count_tokens(_format_resume_plain(rc))
        except Exception:
            resume_digest_tokens = 0

        # The core operating guide is ALSO delivered as an always-on host rules
        # file (.claude/rules/memgit.md, .cursor/rules/memgit.mdc, …) that the
        # host loads EVERY session — a real per-session cost the digest alone
        # doesn't capture. Count it (rendered as delivered) so the session floor
        # isn't understated. On delivered hosts the digest now collapses its
        # own copy (see delivered_core_files), so this is charged once, here.
        core_guide_rulefile_tokens = 0
        if rc:
            from .delivery import _body_block
            for m in (rc.get('core_memories') or []):
                core_guide_rulefile_tokens += count_tokens(
                    _body_block(m.get('body') or m.get('rule') or ''))
        # Digest cost with the core body collapsed — the true injected size on a
        # host that loads the guide from its rules file (avoids double counting).
        resume_digest_deduped_tokens = resume_digest_tokens
        if rc and rc.get('core_memories'):
            try:
                deduped = dict(rc)
                deduped['core_delivered'] = '(host rules file)'
                resume_digest_deduped_tokens = count_tokens(
                    _format_resume_plain(deduped))
            except Exception:
                pass

        # Estimate: a prompt-recall block is the top-3 rules (chars/4).
        avg_rule_chars = (sum(len(m.rule or '') for m in mnemonics)
                          / len(mnemonics))
        recall_block_tokens_est = round(
            min(3, len(mnemonics)) * avg_rule_chars / 4)

        by_type: dict[str, int] = {}
        for m in mnemonics:
            by_type[m.type_code] = by_type.get(m.type_code, 0) + 1

        by_project: dict[str, int] = {}
        for m in mnemonics:
            key = m.project or '(global)'
            by_project[key] = by_project.get(key, 0) + 1

        ck_count, first_ts = self.chain_info()   # O(1) via cache, not a walk
        last = self.log(limit=1)
        obj_count, obj_bytes = self.disk_usage()

        return {
            'total': len(mnemonics),
            'by_type': by_type,
            'by_project': by_project,
            'priority_counts': {
                3: sum(1 for m in mnemonics if m.priority == 3),
                2: sum(1 for m in mnemonics if m.priority == 2),
                1: sum(1 for m in mnemonics if m.priority == 1),
            },
            'full_tokens': full_tokens,
            'avg_mem_tokens': round(avg_mem_tokens),
            'critical_tokens': critical_tokens,
            'resume_digest_tokens': resume_digest_tokens,
            'resume_digest_deduped_tokens': resume_digest_deduped_tokens,
            'core_guide_rulefile_tokens': core_guide_rulefile_tokens,
            'recall_block_tokens_est': recall_block_tokens_est,
            'injected_per_session_tokens_est': (
                resume_digest_tokens + recall_block_tokens_est),
            # Honest per-session floor: the deduped digest + the always-on core
            # rules file (counted once) + a recall block. This is what a
            # configured host actually pays before the user types anything.
            'injected_per_session_tokens_floor': (
                resume_digest_deduped_tokens + core_guide_rulefile_tokens
                + recall_block_tokens_est),
            'checkpoint_count': ck_count,
            'first_checkpoint_ts': first_ts,
            'last_checkpoint_ts': last[0].timestamp if last else None,
            'object_count': obj_count,
            'disk_bytes': obj_bytes,
        }

    # ── Internal ──────────────────────────────────────────────────────────────

    def _author(self) -> str:
        # Attribution precedence:
        #   MEMGIT_AUTHOR  — explicit per-agent name in a multi-agent job
        #                    (e.g. MEMGIT_AUTHOR=researcher-1); always wins.
        #   MEMGIT_CLIENT  — the host that launched this process, stamped into
        #                    each host's MCP config by `memgit setup`. This is
        #                    what makes a multi-writer store legible: a
        #                    checkpoint shows whether Claude, Cursor, or Codex
        #                    wrote it — without any manual config.
        #   config author  — the store owner, the single-writer default.
        for var in ('MEMGIT_AUTHOR', 'MEMGIT_CLIENT'):
            val = os.environ.get(var)
            if val:
                return val
        try:
            cfg = _read_config(self.path / 'config')
            return cfg.get('core', {}).get('author', _env_author())
        except Exception:
            return _env_author()


# ── Config helpers ────────────────────────────────────────────────────────────

def _env_author() -> str:
    return os.environ.get('USER', os.environ.get('USERNAME', 'unknown'))


def _write_config(path: Path, data: dict):
    lines = []
    for section, values in data.items():
        lines.append(f'[{section}]')
        for k, v in values.items():
            if isinstance(v, str):
                lines.append(f'{k} = "{v}"')
            elif isinstance(v, (int, float)):
                lines.append(f'{k} = {v}')
            elif isinstance(v, bool):
                lines.append(f'{k} = {"true" if v else "false"}')
        lines.append('')
    path.write_text('\n'.join(lines))


def _read_config(path: Path) -> dict:
    with open(path, 'rb') as f:
        return tomllib.load(f)

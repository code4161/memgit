"""Content-addressed object store.

Objects are stored at .memgit/objects/{sha[0:2]}/{sha[2:4]}/{sha[4:]}
Each file is gzip-compressed: first line is type, rest is TOON content.

SHA computation per spec:
  Mnemonic  → SHA-256(canonical TOON text)
  MindState → SHA-256(sorted "slug:sha\\n" pairs)
  Checkpoint → SHA-256("CKPT1\\n" + JSON of core fields)
"""

from __future__ import annotations
import copy
import gzip
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Union

from .models import Checkpoint, DiffSummary, MindState, MindStateEntry, Mnemonic
from .toon import (
    format_ts,
    parse_toon,
    serialize_checkpoint,
    serialize_mindstate,
    serialize_mnemonic,
)


#: Parsing is the dominant cost of loading the store (measured 2026-09-06 on a
#: 4,075-memory store: 429 ms to gunzip every object and 718 ms to parse them,
#: and `Repository.list()` paid all of it on EVERY call because nothing cached
#: it). This is the same trick `scorer._TOKEN_CACHE` already uses one layer up:
#: memories are content-addressed, so the SHA is a cache key that can never go
#: stale — an edited memory is a different SHA and simply misses. Safe across
#: stores for the same reason, so tests pointing at a temp dir cannot collide.
#: Bounded so a long-running server (`memgit serve`) cannot grow it without limit.
_OBJECT_CACHE: dict[str, Mnemonic] = {}
_OBJECT_CACHE_MAX = 20000


def _clone(m: Mnemonic) -> Mnemonic:
    """A caller-safe copy of a cached mnemonic.

    Callers DO mutate what they are handed (`verify`, `doctor --relabel` and the
    dedupe path all set fields then re-save), so the cache must never hand out
    the instance it keeps. Copying the three list fields as well makes an
    in-place `tags.append` on a result harmless. Measured at 8.2 ms for all
    4,075 memories, against the 1,040 ms it replaces.
    """
    c = copy.copy(m)
    c.tags = list(m.tags)
    c.supersedes = list(m.supersedes)
    c.related = list(m.related)
    return c


def object_cache() -> dict[str, Mnemonic]:
    """The live parsed-object cache, for bulk pre-filling (see Repository.list)."""
    return _OBJECT_CACHE


def clear_object_cache() -> None:
    """Drop the parsed-object cache (tests, and after a bulk rewrite)."""
    _OBJECT_CACHE.clear()
    _MS_CACHE.clear()


#: Parsed MindStates by SHA. A commit reads HEAD's state, which is the state the previous
#: commit just wrote; parsing it again cost a full pass over the store per save (issue 2).
#: Content-addressed, so an entry never goes stale. Small: only recent heads are reused.
_MS_CACHE: dict[str, MindState] = {}
_MS_CACHE_MAX = 8


def _remember_ms(sha: str, ms: MindState) -> None:
    if len(_MS_CACHE) >= _MS_CACHE_MAX:
        _MS_CACHE.pop(next(iter(_MS_CACHE)))
    _MS_CACHE[sha] = MindState(timestamp=ms.timestamp, entries=list(ms.entries), sha=sha)


def _one_line(text: str) -> str:
    return ' '.join((text or '').split())


class ObjectStore:
    def __init__(self, root: Path):
        self.root = root
        self.objects_dir = root / 'objects'

    def _obj_path(self, sha: str) -> Path:
        return self.objects_dir / sha[:2] / sha[2:4] / sha[4:]

    def resolve_sha(self, abbrev: str) -> str | None:
        """Resolve an abbreviated SHA (≥4 chars) to the full 64-char SHA.

        Returns the full SHA if exactly one match, None if not found or ambiguous.
        If abbrev is already 64 chars, returns it as-is.
        """
        if len(abbrev) >= 64:
            return abbrev
        if len(abbrev) < 4:
            return None
        prefix2 = abbrev[:2]
        prefix4 = abbrev[2:4]
        rest_prefix = abbrev[4:]
        search_dir = self.objects_dir / prefix2 / prefix4
        if not search_dir.exists():
            return None
        matches = [
            prefix2 + prefix4 + p.name
            for p in search_dir.iterdir()
            if p.is_file() and p.name.startswith(rest_prefix)
        ]
        return matches[0] if len(matches) == 1 else None

    def _write(self, sha: str, type_name: str, toon_content: str, compresslevel: int = 9):
        """Write an object atomically. A content-addressed object that already exists is kept
        only if it is non-empty: a write killed part-way used to leave a 0-byte file at the
        final path, and every later write of the same content skipped it, so a checkpoint
        could point at an object nobody can read (code4161/memgit#1). The bytes now go to a
        temporary file in the same store, are flushed to disk, and are renamed into place,
        so the final path is either absent or complete."""
        path = self._obj_path(sha)
        try:
            if path.stat().st_size > 0:
                return  # content-addressed: same SHA = same content
        except FileNotFoundError:
            pass
        path.parent.mkdir(parents=True, exist_ok=True)
        tmpdir = self.root / 'tmp'
        tmpdir.mkdir(parents=True, exist_ok=True)
        tmp = tmpdir / f'{sha}.{os.getpid()}.tmp'
        try:
            with open(tmp, 'wb') as raw:
                with gzip.GzipFile(fileobj=raw, mode='wb', compresslevel=compresslevel,
                                   filename='', mtime=0) as gz:
                    gz.write(f'{type_name}\n{toon_content}'.encode('utf-8'))
                raw.flush()
                os.fsync(raw.fileno())
            os.replace(tmp, path)
        finally:
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass

    def readable(self, sha: str) -> bool:
        """True when the object exists, decompresses and has a type line. fsck uses this;
        exists() alone reported a store with a 0-byte object as clean."""
        try:
            self._read(sha)
            return True
        except (OSError, EOFError, ValueError, UnicodeDecodeError):
            return False

    def read_exact(self, sha: str) -> tuple[str, str]:
        """(type, content) with every character as stored. _read opens in text mode, which
        turns a carriage return into a newline, so its text need not hash to the id."""
        with gzip.open(self._obj_path(sha), 'rb') as f:
            text = f.read().decode('utf-8')
        if text.partition('\n')[0].endswith('\r'):
            # Written on Windows by 0.22.0 or older, in text mode: each \n went out as \r\n.
            text = text.replace('\r\n', '\n')
        kind, sep, content = text.partition('\n')
        if not sep:
            raise ValueError(f'object {sha[:8]} is empty or damaged')
        return kind, content

    def _read(self, sha: str) -> tuple[str, str]:
        path = self._obj_path(sha)
        if not path.exists() and len(sha) < 64:
            full = self.resolve_sha(sha)
            if full:
                path = self._obj_path(full)
        with gzip.open(path, 'rt', encoding='utf-8') as f:
            data = f.read()
        idx = data.index('\n')
        return data[:idx], data[idx + 1:]

    def exists(self, sha: str) -> bool:
        if self._obj_path(sha).exists():
            return True
        if len(sha) < 64:
            return self.resolve_sha(sha) is not None
        return False

    # ── Mnemonic ──────────────────────────────────────────────────────────────

    def mnemonic_sha(self, m: Mnemonic) -> str:
        canonical = serialize_mnemonic(m, canonical=True)
        return hashlib.sha256(canonical.encode('utf-8')).hexdigest()

    def write_mnemonic(self, m: Mnemonic) -> str:
        sha = self.mnemonic_sha(m)
        m.sha = sha
        canonical = serialize_mnemonic(m, canonical=True)
        self._write(sha, 'mnem', canonical)
        # Write-through: cache the memory as a reader would parse it, so the listing right
        # after a save does not see it as cold and rewrite the corpus snapshot (issue 2).
        objs = parse_toon(canonical)
        if objs and isinstance(objs[0], Mnemonic):
            objs[0].sha = sha
            if len(_OBJECT_CACHE) >= _OBJECT_CACHE_MAX:
                _OBJECT_CACHE.clear()
            _OBJECT_CACHE[sha] = objs[0]
        return sha

    def read_mnemonic_shared(self, sha: str) -> Mnemonic:
        """The cached instance itself, for read-only callers that walk the whole store on
        every save (tag map, trigger cache, conflict checks). Never mutate the result."""
        hit = _OBJECT_CACHE.get(sha)
        if hit is not None:
            return hit
        self.read_mnemonic(sha)
        return _OBJECT_CACHE.get(sha) or self.read_mnemonic(sha)

    def read_mnemonic(self, sha: str) -> Mnemonic:
        hit = _OBJECT_CACHE.get(sha)
        if hit is not None:
            return _clone(hit)
        type_name, content = self._read(sha)
        assert type_name == 'mnem', f'Expected mnem, got {type_name}'
        objs = parse_toon(content)
        if not objs:
            raise ValueError(f'Failed to parse mnemonic {sha[:8]}')
        m = objs[0]
        assert isinstance(m, Mnemonic), f'Expected Mnemonic, got {type(m)}'
        m.sha = sha
        # Cache only fully-qualified SHAs: an abbreviation resolves to the same
        # object but is not a stable key, and caching it would serve the wrong
        # memory the moment a second object shares the prefix.
        if len(sha) == 64:
            if len(_OBJECT_CACHE) >= _OBJECT_CACHE_MAX:
                _OBJECT_CACHE.clear()
            _OBJECT_CACHE[sha] = m
            return _clone(m)
        return m

    # ── MindState ─────────────────────────────────────────────────────────────

    def mindstate_sha(self, ms: MindState) -> str:
        entries = sorted(ms.entries, key=lambda e: e.slug)
        lines = [f'{e.slug}:{e.mnem_sha}' for e in entries]
        content = '\n'.join(lines)
        return hashlib.sha256(content.encode('utf-8')).hexdigest()

    def write_mindstate(self, ms: MindState) -> str:
        sha = self.mindstate_sha(ms)
        ms.sha = sha
        toon = serialize_mindstate(ms)
        # Level 1, as pulled states are written: a state lists every memory and is rewritten
        # on every commit, and level 9 spent most of that write compressing (issue 2).
        self._write(sha, 'ms', toon, compresslevel=1)
        _remember_ms(sha, ms)
        return sha

    def read_mindstate(self, sha: str) -> MindState:
        hit = _MS_CACHE.get(sha)
        if hit is not None:
            return MindState(timestamp=hit.timestamp, entries=list(hit.entries), sha=sha)
        type_name, content = self._read(sha)
        assert type_name == 'ms', f'Expected ms, got {type_name}'
        objs = parse_toon(content)
        if not objs:
            return MindState(timestamp=datetime.now(timezone.utc), sha=sha)
        ms = objs[0]
        assert isinstance(ms, MindState), f'Expected MindState, got {type(ms)}'
        ms.sha = sha
        _remember_ms(sha, ms)
        return MindState(timestamp=ms.timestamp, entries=list(ms.entries), sha=sha)

    # ── Checkpoint ────────────────────────────────────────────────────────────

    def checkpoint_sha(self, ck: Checkpoint) -> str:
        data = {
            'parent_sha': ck.parent_sha,
            'mindstate_sha': ck.mindstate_sha,
            'timestamp': format_ts(ck.timestamp),
            'trigger': ck.trigger,
            'message': ck.message,
            'author': ck.author,
        }
        content = 'CKPT1\n' + json.dumps(data, sort_keys=True)
        return hashlib.sha256(content.encode('utf-8')).hexdigest()

    def write_checkpoint(self, ck: Checkpoint) -> str:
        # The format gives each field one line and strips it, so a message with a line break or
        # an outer space read back differently and no other machine could check the id.
        ck.message, ck.author = _one_line(ck.message), _one_line(ck.author)
        sha = self.checkpoint_sha(ck)
        ck.sha = sha
        toon = serialize_checkpoint(ck)
        self._write(sha, 'ck', toon)
        return sha

    def read_checkpoint(self, sha: str) -> Checkpoint:
        type_name, content = self._read(sha)
        assert type_name == 'ck', f'Expected ck, got {type_name}'
        objs = parse_toon(content)
        if not objs:
            raise ValueError(f'Failed to parse checkpoint {sha[:8]}')
        ck = objs[0]
        assert isinstance(ck, Checkpoint), f'Expected Checkpoint, got {type(ck)}'
        ck.sha = sha  # override with full sha from the store path
        return ck

    # ── Stats ─────────────────────────────────────────────────────────────────

    def object_count(self) -> int:
        count = 0
        for p in self.objects_dir.rglob('*'):
            if p.is_file():
                count += 1
        return count

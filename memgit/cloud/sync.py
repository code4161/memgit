"""Push/pull/sync between the local memgit store and an E2E-encrypted cloud repo.

Semantics mirror git with a remote-tracking record per thread (state.json):
  push: upload what the server lacks, then CAS the ref. Refused if the remote has
          checkpoints we haven't incorporated (synced_remote_head mismatch).
  pull: fetch what we lack, verify every object's memgit SHA after decrypting,
          then fast-forward, or three-way merge via a temporary thread when
          histories diverged (memgit checkpoints are single-parent, so
          "incorporated" is tracked in state.json, not by ancestry alone).
  sync: pull then push.

Both directions do work in proportion to what changed, not to the store's history.
Push walks checkpoints back only to the first one the remote head already holds;
pull walks back only to the first one this store holds. Two orderings make that
safe after an interruption:
  - the server is sent an object's dependencies before the object (memories, then
    the mindstate, then the checkpoint; parts before their manifest; the ref last),
    so an object on the server means everything under it is there too;
  - this store is written the same way (a checkpoint only once its mindstate and
    memories are on disk), so a checkpoint held locally means its history is held.
How objects are encoded on the wire (deltas, compression, parts) is in wire.py.
"""
from __future__ import annotations

from ..repo import Repository
from . import crypto, wire
from .client import ApiClient, CloudError, RefConflict
from .state import CloudState

TEMP_MERGE_THREAD = 'cloud-incoming'

WINDOW = 200                      # checkpoints per "what is missing?" round
BATCH_OBJECTS = 100               # memgit-cloud config.MAX_OBJECTS_PER_UPLOAD
BATCH_CHARS = 4 * 1024 * 1024     # bytes of ciphertext per upload request
GET_IDS = 100                     # memgit-cloud config.MAX_GET_IDS


class SyncResult:
    def __init__(self, **kw):
        self.pushed = kw.get('pushed', 0)
        self.fetched = kw.get('fetched', 0)
        self.action = kw.get('action', 'up-to-date')  # up-to-date|pushed|fast-forward|merged|created
        self.head = kw.get('head')
        self.conflicts = kw.get('conflicts', [])


class _Uploader:
    """Collects encrypted objects and sends them in requests bounded by count and size."""

    def __init__(self, engine: 'SyncEngine'):
        self.e = engine
        self.buf: list[dict] = []
        self.chars = 0
        self.sent = 0
        self.sent_chars = 0

    def add(self, name: str, sha_hex: str, plain: bytes) -> None:
        data = crypto.encrypt_object(self.e.team_key, sha_hex, plain)
        if len(data) > wire.MAX_OBJECT_CHARS:  # split() keeps this from happening
            raise CloudError(f'object {sha_hex[:8]} is over the server cap after splitting')
        if self.buf and (len(self.buf) >= BATCH_OBJECTS or self.chars + len(data) > BATCH_CHARS):
            self.flush()
        self.buf.append({'id': self.e._rid(name), 'data': data})
        self.chars += len(data)

    def flush(self) -> None:
        if not self.buf:
            return
        self.e.api.upload_objects(self.e.repo_id, self.buf)
        self.sent += len(self.buf)
        self.sent_chars += self.chars
        self.buf, self.chars = [], 0


class SyncEngine:
    def __init__(self, repo: Repository, api: ApiClient, cstate: CloudState,
                 team_key: bytes, repo_id: str, progress=None):
        self.repo = repo
        self.store = repo.store
        self.api = api
        self.cstate = cstate
        self.team_key = team_key
        self.repo_id = repo_id
        # progress(phase=..., done=..., total=..., objects=..., chars=...) after each step.
        self.progress = progress or (lambda **kw: None)
        self._text: dict[str, str] = {}  # the last few mindstates read, by id

    # ── local helpers ────────────────────────────────────────────────────────
    def _rid(self, name: str) -> str:
        return crypto.remote_id(self.team_key, name)

    def _content(self, sha: str) -> str:
        return self.store._read(sha)[1]

    def _ms_text(self, sha: str | None) -> str | None:
        if sha is None:
            return None
        hit = self._text.get(sha)
        if hit is None:
            hit = self._content(sha)
            if len(self._text) >= 4:
                self._text.pop(next(iter(self._text)))
            self._text[sha] = hit
        return hit

    def _chain(self, head: str | None, stop: set[str] | frozenset = frozenset()) -> list[str]:
        """Checkpoint ids from head back to (not including) the first one in stop, newest first."""
        out: list[str] = []
        seen: set[str] = set()
        sha = head
        while sha and sha not in stop and sha not in seen:
            seen.add(sha)
            out.append(sha)
            sha = self.store.read_checkpoint(sha).parent_sha
        return out

    def _is_ancestor(self, ancestor: str, descendant: str) -> bool:
        sha = descendant
        while sha:
            if sha == ancestor:
                return True
            try:
                sha = self.store.read_checkpoint(sha).parent_sha
            except Exception:
                return False
        return False

    # ── remote refs ──────────────────────────────────────────────────────────
    def _refs(self) -> dict[str, dict]:
        return {r['id' if 'id' in r else 'ref_id']: r for r in self.api.list_refs(self.repo_id)}

    def _decrypt_head(self, ref: dict) -> str:
        return crypto.decrypt_meta(self.team_key, ref['value_enc'])

    def _remote_ref(self, thread: str) -> tuple[str, dict | None]:
        ref_id = self._rid(thread)
        return ref_id, self._refs().get(ref_id)

    def remote_format(self, refs: dict | None = None) -> int:
        """2 when the repo says so, or holds nothing yet; else 1 (written by older clients)."""
        refs = self._refs() if refs is None else refs
        ref = refs.get(self._rid(wire.FORMAT_REF))
        if ref is not None:
            try:
                return int(self._decrypt_head(ref))
            except ValueError:
                return 1
        return 2 if not refs else 1

    def set_format(self, fmt: int) -> None:
        if fmt not in wire.FORMATS:
            raise ValueError(f'format must be one of {wire.FORMATS}')
        ref_id = self._rid(wire.FORMAT_REF)
        ref = self._refs().get(ref_id)
        self.api.put_ref(self.repo_id, ref_id,
                         name_enc=crypto.encrypt_meta(self.team_key, wire.FORMAT_REF),
                         value_enc=crypto.encrypt_meta(self.team_key, str(fmt)),
                         expected_version=ref['version'] if ref else 0)

    # ── push ─────────────────────────────────────────────────────────────────
    def push(self, thread: str) -> SyncResult:
        head = self.repo.head_sha(thread)
        if head is None:
            return SyncResult(action='up-to-date')

        refs = self._refs()
        ref_id = self._rid(thread)
        ref = refs.get(ref_id)
        version = ref['version'] if ref else 0
        remote_head = self._decrypt_head(ref) if ref else None
        if remote_head == head:
            self.cstate.set_thread_state(thread, head, version)
            return SyncResult(action='up-to-date', head=head)
        synced = self.cstate.thread_state(thread).get('synced_remote_head')
        if remote_head is not None and remote_head != synced:
            raise RefConflict({'current_version': version})

        fmt = self.remote_format(refs)
        new_format_ref = fmt == 2 and self._rid(wire.FORMAT_REF) not in refs
        new = self._chain(head, {remote_head} if remote_head else set())
        if remote_head and (not new or self.store.read_checkpoint(new[-1]).parent_sha != remote_head):
            # Our head does not descend from the remote head (a merge made here):
            # stop instead at anything in the remote head's history.
            new = self._chain(head, set(self._chain(remote_head)))
        new.reverse()   # oldest first

        up = _Uploader(self)
        self._upload_checkpoints(up, new, fmt)
        self._queue(up, wire.chain_name(head), head,
                    wire.encode_chain(head, remote_head, new), fmt, store_object=False)
        up.flush()

        if new_format_ref:
            try:
                self.set_format(2)
            except RefConflict:
                pass  # another machine wrote it first; it can only say 1 by a deliberate command
        new_version = self.api.put_ref(
            self.repo_id, ref_id,
            name_enc=crypto.encrypt_meta(self.team_key, thread),
            value_enc=crypto.encrypt_meta(self.team_key, head),
            expected_version=version,
        )['version']
        self.cstate.set_thread_state(thread, head, new_version)
        return SyncResult(action='pushed' if ref else 'created', pushed=up.sent, head=head)

    def _queue(self, up: _Uploader, name: str, sha_hex: str, plain: bytes, fmt: int,
               store_object: bool = True) -> None:
        parts = wire.split(plain)
        if parts is None:
            up.add(name, sha_hex, plain)
            return
        if fmt == 1 and store_object:
            raise CloudError(
                f'object {sha_hex[:8]} is {len(plain):,} bytes, over the 256 KB object cap. '
                f'This cloud repo is in format 1, which older memgit versions read. Once every '
                f'machine that syncs it runs memgit 0.20.0 or later: memgit cloud format 2')
        manifest, pieces = parts
        for i, piece in enumerate(pieces):
            up.add(wire.part_name(name, i), sha_hex, piece)
        up.add(name, sha_hex, manifest)

    def _upload_checkpoints(self, up: _Uploader, new: list[str], fmt: int) -> None:
        total = len(new)
        for w in range(0, total, WINDOW):
            window = new[w:w + WINDOW]
            plan = []
            for ck_sha in window:
                ck = self.store.read_checkpoint(ck_sha)
                base = self.store.read_checkpoint(ck.parent_sha).mindstate_sha if ck.parent_sha else None
                ms = ck.mindstate_sha
                ops = None
                if ms and base:
                    ops = wire.line_ops(self._ms_text(base), self._ms_text(ms))
                    mnems = wire.mnems_in_lines([l for op in ops for l in op[2]])
                elif ms:
                    mnems = wire.mnems_in_lines(self._ms_text(ms).split('\n'))
                else:
                    mnems = []
                plan.append((ck_sha, ms, base, list(dict.fromkeys(mnems)), ops))
            ids = []
            for ck_sha, ms, _base, mnems, _ops in plan:
                ids.extend(mnems)
                if ms:
                    ids.append(ms)
                ids.append(ck_sha)
            ids = list(dict.fromkeys(ids))
            by_rid = {self._rid(s): s for s in ids}
            missing = {by_rid[r] for r in self.api.missing_objects(self.repo_id, list(by_rid))}

            for ck_sha, ms, base, mnems, ops in plan:
                for m in mnems:
                    if m in missing:
                        missing.discard(m)
                        self._queue(up, m, m, wire.encode_full('mnem', self._content(m), fmt), fmt)
                if ms and ms in missing:
                    missing.discard(ms)
                    self._queue(up, ms, ms, self._encode_ms(ms, base, fmt, ops), fmt)
                if ck_sha in missing:
                    missing.discard(ck_sha)
                    self._queue(up, ck_sha, ck_sha,
                                wire.encode_full('ck', self._content(ck_sha), fmt), fmt)
            up.flush()
            self.progress(phase='push', done=min(w + WINDOW, total), total=total,
                          objects=up.sent, chars=up.sent_chars)

    def _encode_ms(self, ms: str, base: str | None, fmt: int, ops=None) -> bytes:
        text = self._ms_text(ms)
        if fmt == 1:
            return wire.encode_full('ms', text, 1)
        if base:
            delta = wire.encode_ms_delta(base, self._ms_text(base), text, ops)
            if len(delta) < 64 * 1024:
                return delta
            full = wire.encode_full('ms', text, 2)
            return delta if len(delta) < len(full) else full
        return wire.encode_full('ms', text, 2)

    # ── pull ─────────────────────────────────────────────────────────────────
    def pull(self, thread: str) -> SyncResult:
        ref_id, ref = self._remote_ref(thread)
        if ref is None:
            return SyncResult(action='up-to-date')
        remote_head = self._decrypt_head(ref)
        local_head = self.repo.head_sha(thread)

        fetched = 0 if self.store.exists(remote_head) else self._fetch(remote_head)

        if local_head == remote_head or (local_head and self._is_ancestor(remote_head, local_head)):
            # nothing new for us (equal, or we're strictly ahead)
            self.cstate.set_thread_state(thread, remote_head, ref['version'])
            return SyncResult(action='up-to-date', fetched=fetched, head=local_head)

        if local_head is None or self._is_ancestor(local_head, remote_head):
            self._fast_forward(thread, remote_head)
            self.cstate.set_thread_state(thread, remote_head, ref['version'])
            return SyncResult(action='fast-forward', fetched=fetched, head=remote_head)

        # diverged → merge via a temporary thread
        current = self.repo.current_thread()
        if current != thread:
            raise ValueError(
                f'thread {thread!r} diverged from remote but is not the current thread; '
                f'switch to it first (memgit thread switch {thread})'
            )
        # A checkpoint has one parent, so a merge made on another machine is
        # never a descendant of this machine's head and looks diverged forever.
        # When merging would leave exactly what the remote already holds, there
        # is nothing of ours to add: take the remote head. Without this, two
        # machines answered each other's merge with a new merge on every sync
        # and each push replaced the other's head (measured 2026-11-11).
        base_sha = self.repo.merge_base(local_head, remote_head)
        base_map = self.repo._mindstate_map(base_sha) if base_sha else {}
        theirs_map = self.repo._mindstate_map(remote_head)
        merged_map, tie_conflicts = self.repo._merge_maps(
            base_map, theirs_map, self.repo.get_index())
        if merged_map == theirs_map:
            self._fast_forward(thread, remote_head)
            self.cstate.set_thread_state(thread, remote_head, ref['version'])
            return SyncResult(action='fast-forward', fetched=fetched,
                              head=remote_head, conflicts=tie_conflicts)

        self.repo._set_ref(TEMP_MERGE_THREAD, remote_head)
        try:
            new_sha, conflicts, _diff = self.repo.merge_thread(
                TEMP_MERGE_THREAD, message=f'merge cloud ({remote_head[:8]})'
            )
        finally:
            (self.repo.path / 'refs' / 'threads' / TEMP_MERGE_THREAD).unlink(missing_ok=True)
            (self.repo.path / 'logs' / 'threads' / TEMP_MERGE_THREAD).unlink(missing_ok=True)
        self.cstate.set_thread_state(thread, remote_head, ref['version'])
        return SyncResult(action='merged', fetched=fetched,
                          head=new_sha or self.repo.head_sha(thread), conflicts=conflicts)

    def _get(self, wanted: list[tuple[str, str]], required: bool = True) -> dict[str, bytes]:
        """name -> decrypted plaintext for (name, object id) pairs, joining split objects."""
        out: dict[str, bytes] = {}
        names = dict(wanted)
        rids = {self._rid(n): n for n in names}
        rows = []
        ids = list(rids)
        for i in range(0, len(ids), GET_IDS):
            rows.extend(self.api.get_objects(self.repo_id, ids[i:i + GET_IDS]))
        got = {}
        for o in rows:
            name = rids.get(o['id'])
            if name is None:
                continue
            sha_hex, plain = crypto.decrypt_object(self.team_key, o['data'])
            if sha_hex != names[name]:
                raise ValueError(f'object id mismatch for {sha_hex[:8]}')
            got[name] = plain
        if required and len(got) < len(names):
            short = [names[n][:8] for n in names if n not in got]
            raise ValueError(f'remote is missing objects: {", ".join(short[:10])}; '
                             f'the pusher may not have finished; try again')
        split = {n: wire.manifest_of(p) for n, p in got.items()}
        split = {n: m for n, m in split.items() if m}
        if split:
            parts_wanted = [(wire.part_name(n, i), names[n]) for n, m in split.items()
                            for i in range(m['n'])]
            parts = self._get(parts_wanted)
            for n, m in split.items():
                got[n] = wire.join(m, [parts[wire.part_name(n, i)] for i in range(m['n'])])
        out.update(got)
        return out

    def _fetch(self, remote_head: str) -> int:
        """Bring every checkpoint up to remote_head into the store. Returns objects fetched."""
        fetched = 0
        ck_text: dict[str, str] = {}
        lists: list[list[str]] = []
        pending: list[str | None] = [remote_head]
        seen: set[str] = set()
        while pending:
            h = pending.pop()
            if not h or h in seen or self.store.exists(h):
                continue
            seen.add(h)
            rec = self._get([(wire.chain_name(h), h)], required=False).get(wire.chain_name(h))
            if rec is not None:
                fetched += 1
                doc = wire.decode_chain(rec)
                lists.append(list(doc['cks']))
                pending.append(doc.get('base'))
                continue
            # Pushed by a client that sends no chain record: walk checkpoint by checkpoint.
            walked = []
            sha = h
            while sha and not self.store.exists(sha) and sha not in ck_text:
                plain = self._get([(sha, sha)])[sha]
                fetched += 1
                t, content = wire.decode(plain)
                self._check(t, 'ck', sha, content)
                ck_text[sha] = content
                walked.append(sha)
                sha = self._parse_ck(content).parent_sha
            lists.append(list(reversed(walked)))

        order: list[str] = []
        placed: set[str] = set()
        for chunk in reversed(lists):           # oldest push first
            for s in chunk:
                if s not in placed and not self.store.exists(s):
                    placed.add(s)
                    order.append(s)

        need = [s for s in order if s not in ck_text]
        for i in range(0, len(need), GET_IDS):
            got = self._get([(s, s) for s in need[i:i + GET_IDS]])
            for s, plain in got.items():
                t, content = wire.decode(plain)
                self._check(t, 'ck', s, content)
                ck_text[s] = content
            fetched += len(got)

        cks = {s: self._parse_ck(ck_text[s]) for s in order}
        for i, s in enumerate(order):
            p = cks[s].parent_sha
            if p and p not in cks and not self.store.exists(p):
                raise ValueError(f'remote history is incomplete: {s[:8]} names a parent '
                                 f'{p[:8]} that is neither here nor on the server')

        total = len(order)
        for w in range(0, total, WINDOW // 2):
            window = order[w:w + WINDOW // 2]
            fetched += self._fetch_window(window, cks)
            for s in window:
                self.store._write(s, 'ck', ck_text[s])
            self.progress(phase='pull', done=min(w + WINDOW // 2, total), total=total,
                          objects=fetched)
        return fetched

    def _parent_ms(self, ck, cks: dict) -> str | None:
        p = ck.parent_sha
        if not p:
            return None
        if p in cks:
            return cks[p].mindstate_sha
        return self.store.read_checkpoint(p).mindstate_sha

    def _fetch_window(self, window: list[str], cks: dict) -> int:
        fetched = 0
        ms_need = [(cks[s].mindstate_sha, cks[s].mindstate_sha) for s in window
                   if cks[s].mindstate_sha and not self.store.exists(cks[s].mindstate_sha)]
        ms_need = list(dict.fromkeys(ms_need))
        plains = self._get(ms_need) if ms_need else {}
        fetched += len(plains)
        mnem_need: list[str] = []
        for s in window:
            ms = cks[s].mindstate_sha
            if not ms:
                continue
            base = self._parent_ms(cks[s], cks)
            candidates = None
            if ms in plains:
                plain = plains.pop(ms)
                want = wire.delta_base(plain)
                base_text = None
                if want is not None:
                    if not self.store.exists(want):
                        raise ValueError(f'mindstate {ms[:8]} is a delta on {want[:8]}, '
                                         f'which this store does not hold')
                    base_text = self._ms_text(want)
                    if want == base:
                        # The memories new here are the ones on the lines the delta adds.
                        candidates = wire.mnems_in_lines(
                            [l for op in wire.ops_of(plain) for l in op[2]])
                t, content = wire.decode(plain, base_text)
                self._check(t, 'ms', ms, content)
                # Level 1: a first pull writes thousands of these; level 9 was most of its time.
                self.store._write(ms, 'ms', content, compresslevel=1)
                self._text[ms] = content
                if len(self._text) > 4:
                    self._text.pop(next(iter(self._text)))
            if candidates is None:
                candidates = wire.new_mnems(self._ms_text(ms), self._ms_text(base))
            mnem_need.extend(m for m in dict.fromkeys(candidates) if not self.store.exists(m))
        mnem_need = list(dict.fromkeys(mnem_need))
        for i in range(0, len(mnem_need), GET_IDS):
            got = self._get([(m, m) for m in mnem_need[i:i + GET_IDS]])
            for m, plain in got.items():
                t, content = wire.decode(plain)
                self._check(t, 'mnem', m, content)
                self.store._write(m, 'mnem', content)
            fetched += len(got)
        return fetched

    @staticmethod
    def _parse_ck(content: str):
        from ..toon import parse_toon
        objs = parse_toon(content)
        if not objs:
            raise ValueError('cannot parse a pulled checkpoint')
        return objs[0]

    def _check(self, type_name: str, expected: str, sha_hex: str, content: str) -> None:
        """Recompute the object's memgit id from what arrived; refuse anything else."""
        from ..toon import parse_toon
        if type_name != expected:
            raise ValueError(f'expected a {expected} for {sha_hex[:8]}, got {type_name!r}')
        if type_name == 'ms':
            computed = wire.ms_sha_of(content, expected=sha_hex)
        elif type_name == 'mnem':
            # A memory's id is the SHA-256 of its stored text, byte for byte. Checking
            # the bytes, not a re-serialization of the parsed memory: 9 of 13,407
            # memories in the owner's store were written by an older serializer whose
            # continuation lines today's parser drops, so parse-then-serialize gave
            # another id and refused them (measured 2026-12-04).
            import hashlib
            computed = hashlib.sha256(content.encode('utf-8')).hexdigest()
        else:
            objs = parse_toon(content)
            if not objs:
                raise ValueError(f'cannot parse pulled object {sha_hex[:8]}')
            computed = self.store.checkpoint_sha(objs[0])
        if computed != sha_hex:
            raise ValueError(f'integrity check failed for pulled object {sha_hex[:8]}')

    def _fast_forward(self, thread: str, new_head: str) -> None:
        current = self.repo.current_thread() == thread
        previous = dict(self.repo.get_index()) if current and self.repo.memories_dir.exists() else None
        with self.repo._lock():
            self.repo._set_ref(thread, new_head)
            if self.repo.current_thread() == thread:
                self.repo._rebuild_index()
            counts = self.repo._read_counts()
            if counts.pop(thread, None) is not None:
                self.repo._write_counts(counts)
        if self.repo.memories_dir.exists() and self.repo.current_thread() == thread:
            self.repo.write_flat(previous)
        if self.repo.current_thread() == thread:
            # The caches a commit rebuilds must follow a pull too: the action
            # gate reads only cache/triggers.json, so a rule with triggers that
            # arrived from another machine did not gate here until this
            # machine's next local save (measured 2026-11-12).
            from ..gate import write_trigger_cache
            from ..links import write_tagmap
            write_tagmap(self.repo)
            write_trigger_cache(self.repo)

    # ── sync ─────────────────────────────────────────────────────────────────
    def sync(self, thread: str) -> tuple[SyncResult, SyncResult]:
        pulled = self.pull(thread)
        pushed = self.push(thread)
        return pulled, pushed

    # ── verify ───────────────────────────────────────────────────────────────
    def verify(self, thread: str) -> dict:
        """Does the server hold this thread's whole history? Reads only; changes nothing."""
        head = self.repo.head_sha(thread)
        ref = self._refs().get(self._rid(thread))
        remote_head = self._decrypt_head(ref) if ref else None
        ids: list[str] = []
        chain = list(reversed(self._chain(head))) if head else []
        for ck_sha in chain:
            ck = self.store.read_checkpoint(ck_sha)
            base = self.store.read_checkpoint(ck.parent_sha).mindstate_sha if ck.parent_sha else None
            if ck.mindstate_sha:
                if base:
                    ops = wire.line_ops(self._ms_text(base), self._ms_text(ck.mindstate_sha))
                    ids.extend(wire.mnems_in_lines([l for op in ops for l in op[2]]))
                else:
                    ids.extend(wire.mnems_in_lines(self._ms_text(ck.mindstate_sha).split('\n')))
                ids.append(ck.mindstate_sha)
            ids.append(ck_sha)
        ids = list(dict.fromkeys(ids))
        by_rid = {self._rid(s): s for s in ids}
        missing = [by_rid[r] for r in self.api.missing_objects(self.repo_id, list(by_rid))]
        return {'head': head, 'remote_head': remote_head, 'checkpoints': len(chain),
                'objects': len(ids), 'missing': missing,
                'ok': bool(head) and head == remote_head and not missing}

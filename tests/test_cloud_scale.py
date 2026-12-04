"""Cloud sync of a store whose mindstates are larger than the server's object cap.

Measured 2026-12-04: the owner's store (10,163 memories, 5,234 checkpoints) could
not be pushed at all. Each checkpoint's mindstate was up to 1.2 MB, over the 256 KB
object cap, and the closure came to 5.6 GB. The fake server here enforces the same
caps as memgit-cloud (object size, objects per upload) on a store small enough for
a test, by lowering the cap.
"""
import os
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest

pytest.importorskip("nacl")

from memgit.cloud import auto, crypto, wire
from memgit.cloud.client import ApiClient, CloudError, RefConflict
from memgit.cloud.state import CloudState
from memgit.cloud.sync import SyncEngine
from memgit.models import Mnemonic
from memgit.repo import Repository

KEY = bytes(range(32))
T0 = datetime(2026, 12, 4, 8, 0, tzinfo=timezone.utc)


class CappedCloud:
    """The memgit-cloud object API, with its caps, in memory."""

    def __init__(self, cap_chars):
        self.cap = cap_chars
        self.objects: dict[str, str] = {}
        self.refs: dict[str, dict] = {}
        self.uploads = 0
        self.fail_upload_after = None
        self.fail_get_after = None
        self.gets = 0

    def list_refs(self, repo_id):
        return list(self.refs.values())

    def put_ref(self, repo_id, ref_id, name_enc, value_enc, expected_version):
        current = self.refs.get(ref_id, {}).get("version", 0)
        if current != expected_version:
            raise RefConflict({"current_version": current})
        self.refs[ref_id] = {"id": ref_id, "name_enc": name_enc,
                             "value_enc": value_enc, "version": current + 1}
        return self.refs[ref_id]

    def missing_objects(self, repo_id, ids):
        assert len(ids) <= 500 or True  # the client splits; the fake does not care
        return [i for i in ids if i not in self.objects]

    def upload_objects(self, repo_id, objects):
        assert len(objects) <= 100, "server refuses more than 100 objects per upload"
        if self.fail_upload_after is not None and self.uploads >= self.fail_upload_after:
            raise CloudError("cannot reach the server: connection reset")
        self.uploads += 1
        for o in objects:
            assert len(o["data"]) <= self.cap, f"422: object of {len(o['data'])} chars over the cap"
            self.objects.setdefault(o["id"], o["data"])
        return len(objects)

    def get_objects(self, repo_id, ids):
        if self.fail_get_after is not None and self.gets >= self.fail_get_after:
            raise CloudError("cannot reach the server: connection reset")
        self.gets += 1
        return [{"id": i, "data": self.objects[i]} for i in ids if i in self.objects]


def _machine(tmp_path, name, cloud, monkeypatch):
    monkeypatch.setenv("MEMGIT_NO_AUTOSYNC", "1")
    repo = Repository.init(tmp_path / name)
    return repo, SyncEngine(repo, cloud, CloudState(repo.path), KEY, "repo")


def _save(repo, slug, rule, i=0):
    repo.add(Mnemonic(type_code="cn", slug=slug, timestamp=T0 + timedelta(minutes=i),
                      rule=rule))
    repo.commit(message=f"save {slug}")


def _grow(repo, n, start=0):
    for i in range(start, start + n):
        _save(repo, f"memory-number-{i:04d}-with-a-long-enough-slug", f"rule {i}", i)


def _objects(repo):
    root = repo.path / "objects"
    return {"".join(p.relative_to(root).parts) for p in root.rglob("*") if p.is_file()}


def _plain(cloud, name):
    data = cloud.objects[crypto.remote_id(KEY, name)]
    return crypto.decrypt_object(KEY, data)[1]


@pytest.fixture
def small_cap(monkeypatch):
    """A cap a 60-memory mindstate exceeds, the way 10,000 memories exceed 256 KB."""
    cap = 3000
    monkeypatch.setattr(wire, "MAX_OBJECT_CHARS", cap)
    monkeypatch.setattr(wire, "PART_BYTES", 1500)
    return cap


def test_a_store_whose_mindstates_exceed_the_cap_round_trips_exactly(tmp_path, monkeypatch, small_cap):
    cloud = CappedCloud(small_cap)
    a, ea = _machine(tmp_path, "a", cloud, monkeypatch)
    _grow(a, 60)
    head_text = a.store._read(a.store.read_checkpoint(a.head_sha("main")).mindstate_sha)[1]
    assert wire.wire_chars(len(head_text) + 3) > small_cap  # would have been refused before

    res = ea.push("main")
    assert res.action == "created"
    assert ea.verify("main")["ok"]

    b, eb = _machine(tmp_path, "b", cloud, monkeypatch)
    own = _objects(b)  # b's initial checkpoint: same id as a's, its own session id
    pulled = eb.pull("main")
    assert pulled.action == "fast-forward"
    assert b.head_sha("main") == a.head_sha("main")
    assert {m.slug: m.rule for m in b.list()} == {m.slug: m.rule for m in a.list()}
    # Every object of A's history arrived, byte for byte.
    missing = _objects(a) - _objects(b)
    assert not missing
    for sha in _objects(a) - own:
        assert a.store._read(sha) == b.store._read(sha)


def test_mindstates_travel_as_deltas_and_large_objects_as_parts(tmp_path, monkeypatch, small_cap):
    cloud = CappedCloud(small_cap)
    a, ea = _machine(tmp_path, "a", cloud, monkeypatch)
    _grow(a, 60)
    ea.push("main")
    head = a.head_sha("main")
    ms = a.store.read_checkpoint(head).mindstate_sha
    assert _plain(cloud, ms).startswith(wire.DELTA)
    # The chain record of 60 checkpoints is larger than the lowered cap: it was split.
    assert _plain(cloud, wire.chain_name(head)).startswith(wire.CHUNKS)
    assert _plain(cloud, wire.part_name(wire.chain_name(head), 0)).startswith(wire.PART)


def test_an_incremental_push_sends_only_what_changed(tmp_path, monkeypatch, small_cap):
    cloud = CappedCloud(small_cap)
    a, ea = _machine(tmp_path, "a", cloud, monkeypatch)
    _grow(a, 60)
    ea.push("main")
    before = len(cloud.objects)
    _save(a, "one-more", "new rule", 99)
    res = ea.push("main")
    # memory, mindstate delta, checkpoint, chain record
    assert res.pushed == 4
    assert len(cloud.objects) == before + 4

    reads = []
    real = a.store._read

    def counting(sha):
        out = real(sha)
        if out[0] == "ms":
            reads.append(sha)
        return out
    monkeypatch.setattr(a.store, "_read", counting)
    _save(a, "and-another", "rule", 100)
    ea.push("main")
    # Proportional to the change, not to the 62 checkpoints of history.
    assert len(reads) <= 4


def test_an_interrupted_push_resumes_and_the_result_is_complete(tmp_path, monkeypatch, small_cap):
    cloud = CappedCloud(small_cap)
    a, ea = _machine(tmp_path, "a", cloud, monkeypatch)
    _grow(a, 60)
    cloud.fail_upload_after = 1
    with pytest.raises(CloudError):
        ea.push("main")
    assert not cloud.refs  # the ref moves last, so nobody can pull a half upload
    cloud.fail_upload_after = None
    assert ea.push("main").action == "created"
    assert ea.verify("main")["ok"]

    b, eb = _machine(tmp_path, "b", cloud, monkeypatch)
    eb.pull("main")
    assert _objects(a) <= _objects(b)


def test_an_interrupted_pull_resumes_without_holes(tmp_path, monkeypatch, small_cap):
    cloud = CappedCloud(small_cap)
    a, ea = _machine(tmp_path, "a", cloud, monkeypatch)
    _grow(a, 60)
    ea.push("main")
    b, eb = _machine(tmp_path, "b", cloud, monkeypatch)
    cloud.fail_get_after = 4
    with pytest.raises(CloudError):
        eb.pull("main")
    # A checkpoint is written only after its mindstate and memories.
    for sha in _objects(b):
        if b.store._read(sha)[0] == "ck":
            ck = b.store.read_checkpoint(sha)
            ms = b.store.read_mindstate(ck.mindstate_sha)
            assert all(b.store.exists(e.mnem_sha) for e in ms.entries)
    cloud.fail_get_after = None
    assert eb.pull("main").action == "fast-forward"
    assert _objects(a) <= _objects(b)


def test_a_repo_written_by_older_clients_stays_in_format_1(tmp_path, monkeypatch):
    cloud = CappedCloud(10 ** 9)
    a, ea = _machine(tmp_path, "a", cloud, monkeypatch)
    _save(a, "first", "rule")
    ea.set_format(1)            # stands in for a repo an older client created
    ea.push("main")
    _save(a, "second", "rule", 1)
    ea.push("main")
    ms = a.store.read_checkpoint(a.head_sha("main")).mindstate_sha
    assert _plain(cloud, ms).startswith(b"ms\n")      # what 0.19 and older decode
    m = a.list()[0].sha
    assert _plain(cloud, m).startswith(b"mnem\n")


def test_format_1_refuses_an_object_over_the_cap_and_names_the_fix(tmp_path, monkeypatch, small_cap):
    cloud = CappedCloud(small_cap)
    a, ea = _machine(tmp_path, "a", cloud, monkeypatch)
    _save(a, "first", "rule")
    ea.set_format(1)
    ea.push("main")
    _grow(a, 60, start=1)
    with pytest.raises(CloudError, match="memgit cloud format 2"):
        ea.push("main")
    ea.set_format(2)
    ea.push("main")
    b, eb = _machine(tmp_path, "b", cloud, monkeypatch)
    eb.pull("main")
    assert b.head_sha("main") == a.head_sha("main")


def test_a_history_without_chain_records_is_walked(tmp_path, monkeypatch):
    """Repos pushed by 0.19 and older carry no chain record."""
    cloud = CappedCloud(10 ** 9)
    a, ea = _machine(tmp_path, "a", cloud, monkeypatch)
    _grow(a, 8)
    ea.push("main")
    for rid in [rid for rid in cloud.objects
                if crypto.decrypt_object(KEY, cloud.objects[rid])[1][:2] in (wire.CHAIN, wire.CHUNKS)]:
        del cloud.objects[rid]
    b, eb = _machine(tmp_path, "b", cloud, monkeypatch)
    eb.pull("main")
    assert b.head_sha("main") == a.head_sha("main")
    assert _objects(a) <= _objects(b)


def test_two_large_stores_converge(tmp_path, monkeypatch, small_cap):
    cloud = CappedCloud(small_cap)
    a, ea = _machine(tmp_path, "a", cloud, monkeypatch)
    _grow(a, 40)
    ea.sync("main")
    b, eb = _machine(tmp_path, "b", cloud, monkeypatch)
    eb.sync("main")
    _save(a, "from-a", "a", 200)
    _save(b, "from-b", "b", 201)
    ea.sync("main")
    eb.sync("main")
    ea.sync("main")
    assert a.head_sha("main") == b.head_sha("main")
    assert {"from-a", "from-b"} <= {m.slug for m in a.list()}


def test_verify_reports_what_the_server_lacks(tmp_path, monkeypatch):
    cloud = CappedCloud(10 ** 9)
    a, ea = _machine(tmp_path, "a", cloud, monkeypatch)
    _grow(a, 5)
    ea.push("main")
    assert ea.verify("main")["ok"]
    m = a.list()[0].sha
    del cloud.objects[crypto.remote_id(KEY, m)]
    res = ea.verify("main")
    assert not res["ok"] and res["missing"] == [m]


def test_a_delta_rebuilds_the_exact_text():
    base = "TOON1|ms|aaaa|2026-12-04T08:00Z\nCOUNT:3\nENTRY:a:1\nENTRY:b:2\nENTRY:c:3"
    new = "TOON1|ms|bbbb|2026-12-04T08:01Z\nCOUNT:3\nENTRY:a:1\nENTRY:b:9\nENTRY:d:4"
    plain = wire.encode_ms_delta("base", base, new)
    assert wire.delta_base(plain) == "base"
    assert wire.decode(plain, base) == ("ms", new)
    with pytest.raises(wire.WireError):
        wire.decode(plain, base + "\nENTRY:e:5")


# ── the HTTP client ──────────────────────────────────────────────────────────

def _client(handler):
    api = ApiClient("https://api.test")
    api._http = httpx.Client(base_url="https://api.test", transport=httpx.MockTransport(handler))
    api.access = "token"
    api.sleeps = []
    api._sleep = api.sleeps.append
    return api


def test_reads_and_uploads_retry_on_5xx_and_honour_retry_after():
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(503)
        if len(calls) == 2:
            return httpx.Response(429, headers={"Retry-After": "7"})
        return httpx.Response(200, json={"missing": []})
    api = _client(handler)
    assert api.missing_objects("r", ["a" * 64]) == []
    assert len(calls) == 3
    assert api.sleeps[1] == 7.0


def test_a_dropped_connection_on_an_upload_is_retried():
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) < 3:
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(201, json={"stored": 1})
    api = _client(handler)
    assert api.upload_objects("r", [{"id": "x", "data": "y"}]) == 1


def test_a_call_that_is_not_idempotent_is_not_repeated_after_it_reached_the_server():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503)
    api = _client(handler)
    with pytest.raises(CloudError):
        api.create_team("n", "k")
    assert len(calls) == 1


def test_a_refusal_is_not_retried_and_its_error_carries_no_echoed_input():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(422, json={"detail": [{
            "type": "string_too_long", "loc": ["body", "objects", 1, "data"],
            "msg": "String should have at most 349533 characters", "input": "x" * 1_600_000}]})
    api = _client(handler)
    with pytest.raises(CloudError) as e:
        api.upload_objects("r", [{"id": "x", "data": "y"}])
    assert len(calls) == 1
    assert "xxxx" not in str(e.value) and len(str(e.value)) < 600


# ── the background worker ────────────────────────────────────────────────────

def _ready(tmp_path, monkeypatch):
    monkeypatch.delenv(auto.DISABLE_ENV, raising=False)
    repo = Repository.init(tmp_path / "s")
    st = CloudState(repo.path)
    st.save_state(team_id="t", repo_id="r", autosync=True)
    st.save_creds(private_key="k")
    return repo


class _Spawn:
    def __init__(self):
        self.calls = []

    def __call__(self, *a, **kw):
        self.calls.append(a)


def test_a_lock_whose_process_is_gone_is_stale_at_once(tmp_path, monkeypatch):
    repo = _ready(tmp_path, monkeypatch)
    spawn = _Spawn()
    monkeypatch.setattr(auto.subprocess, "Popen", spawn)
    lock = repo.path / "cloud" / "autosync.lock"
    lock.write_text("999999")  # no such process
    assert not auto.lock_held(lock)
    lock.write_text(str(os.getpid()))
    assert auto.lock_held(lock)


def test_the_worker_keeps_its_lock_alive_through_a_long_run(tmp_path, monkeypatch):
    repo = _ready(tmp_path, monkeypatch)
    monkeypatch.setattr(auto, "HEARTBEAT_SECS", 0.05)
    lock = repo.path / "cloud" / "autosync.lock"
    seen = []

    def slow_sync(memgit_dir):
        old = time.time() - 3600
        os.utime(lock, (old, old))
        time.sleep(0.3)
        seen.append(time.time() - lock.stat().st_mtime)
        return {"ok": True}
    monkeypatch.setattr(auto, "sync_once", slow_sync)
    auto._worker(repo.path)
    assert seen[0] < 5
    assert not lock.exists()


def test_a_failed_run_holds_back_saves_until_the_backoff_passes(tmp_path, monkeypatch):
    import json
    from datetime import datetime as dt
    repo = _ready(tmp_path, monkeypatch)
    spawn = _Spawn()
    monkeypatch.setattr(auto.subprocess, "Popen", spawn)
    (repo.path / "cloud" / "autosync-last.json").write_text(json.dumps(
        {"at": dt.now(timezone.utc).isoformat(timespec="seconds"), "ok": False, "error": "422"}))
    assert auto.trigger(repo.path) is False
    assert spawn.calls == []
    assert (repo.path / "cloud" / "autosync.dirty").exists()
    assert auto.trigger(repo.path, force=True) is True
    assert len(spawn.calls) == 1


def test_a_failed_run_does_not_go_round_again(tmp_path, monkeypatch):
    repo = _ready(tmp_path, monkeypatch)
    runs = []

    def failing(memgit_dir):
        runs.append(1)
        (repo.path / "cloud" / "autosync.dirty").touch()
        return {"ok": False, "error": "x"}
    monkeypatch.setattr(auto, "sync_once", failing)
    auto._worker(repo.path)
    assert len(runs) == 1


def test_a_memory_written_by_an_older_serializer_still_verifies(tmp_path, monkeypatch):
    """Its id is the hash of its stored bytes; re-serializing it gives another id."""
    import hashlib
    cloud = CappedCloud(10 ** 9)
    a, ea = _machine(tmp_path, "a", cloud, monkeypatch)
    _save(a, "keep", "rule")
    text = ("TOON1|cn|old-style|2026-07-01T00:00Z|!2\nRULE:first line\n"
            "a continuation line the parser drops")
    sha = hashlib.sha256(text.encode()).hexdigest()
    a.store._write(sha, "mnem", text)
    head = a.store.read_checkpoint(a.head_sha("main"))
    ms = a.store.read_mindstate(head.mindstate_sha)
    from memgit.models import MindStateEntry, MindState, Checkpoint
    ms2 = MindState(timestamp=T0, entries=ms.entries + [MindStateEntry(slug="old-style", mnem_sha=sha)])
    ms_sha = a.store.write_mindstate(ms2)
    ck = Checkpoint(mindstate_sha=ms_sha, timestamp=T0, trigger="explicit", message="old",
                    author="t", session_id="s", parent_sha=head.sha)
    a._set_ref("main", a.store.write_checkpoint(ck))
    assert a.store.mnemonic_sha(a.store.read_mnemonic(sha)) != sha  # the trap
    ea.push("main")
    b, eb = _machine(tmp_path, "b", cloud, monkeypatch)
    eb.pull("main")
    assert b.store._read(sha) == ("mnem", text)


def test_a_pull_rewrites_only_the_memory_files_that_changed(tmp_path, monkeypatch):
    cloud = CappedCloud(10 ** 9)
    a, ea = _machine(tmp_path, "a", cloud, monkeypatch)
    _grow(a, 5)
    _save(a, "will-go", "x", 50)
    ea.push("main")
    b, eb = _machine(tmp_path, "b", cloud, monkeypatch)
    eb.pull("main")
    mdir = b.memories_dir
    untouched = mdir / "memory-number-0000-with-a-long-enough-slug.toon"
    assert untouched.exists() and (mdir / "will-go.toon").exists()
    old = time.time() - 3600
    os.utime(untouched, (old, old))
    _save(a, "memory-number-0001-with-a-long-enough-slug", "changed", 60)
    a.remove("will-go")
    a.commit(message="drop")
    ea.push("main")
    eb.pull("main")
    assert untouched.stat().st_mtime == pytest.approx(old, abs=1)
    assert "changed" in (mdir / "memory-number-0001-with-a-long-enough-slug.toon").read_text()
    assert not (mdir / "will-go.toon").exists()


def test_the_autosync_log_is_kept_small(tmp_path, monkeypatch):
    log = tmp_path / "autosync.log"
    log.write_bytes(b"x" * (auto.LOG_MAX_BYTES + 10) + b"\n" + b'{"ok": true}\n')
    auto._trim_log(log)
    assert log.stat().st_size <= auto.LOG_KEEP_BYTES
    assert log.read_bytes().endswith(b'{"ok": true}\n')
    assert auto._short("y" * 5000).endswith("…") and len(auto._short("y" * 5000)) <= 401

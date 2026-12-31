"""The encrypted search index a connected chat app reads: made here for a store too large for the
server, with the results of memgit's own search, and never at the cost of a sync."""
import random
import re
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest

pytest.importorskip("nacl")

from nacl.exceptions import CryptoError

from memgit import scorer
from memgit.cloud import auto, crypto, index as ix
from memgit.cloud.client import ApiClient, CloudError
from memgit.cloud.state import CloudState
from memgit.cloud.sync import SyncEngine
from memgit.links import filter_active
from memgit.models import Mnemonic
from memgit.repo import Repository

from .test_cloud_scale import KEY, CappedCloud

T0 = datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc)
WORDS = [f"word{i}" for i in range(300)] + ["deploying", "deployed", "deploys"]


class Cloud(CappedCloud):
    """The object API plus the three index routes, with the server's limits."""

    def __init__(self):
        super().__init__(349_533)
        self.index: dict[str, dict] = {}
        self.calls: list[str] = []
        self.down = None

    def _request(self, method, path, json=None, idempotent=False, **kw):
        self.calls.append(path.rsplit("/", 1)[-1])
        if self.down:
            raise self.down
        assert len(httpx.Request(method, "http://x", json=json).content) <= 2 << 20, "over the body limit"
        if path.endswith("/index/get"):
            assert len(json["ids"]) <= 100
            return httpx.Response(200, json={"docs": [self.index[i] for i in json["ids"] if i in self.index]})
        if path.endswith("/index"):
            assert all(d["id"] != "m" and len(d["data"]) <= self.cap for d in json["docs"])
            self.index.update({d["id"]: {**d, "version": 1} for d in json["docs"]})
            return httpx.Response(201, json={})
        now = self.index.get("m", {}).get("version", 0)
        if now != json["expected_version"]:
            return httpx.Response(409, json={})
        self.index["m"] = {"id": "m", "data": json["data"], "version": now + 1}
        return httpx.Response(200, json={"version": now + 1})

    _check = ApiClient._check


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setenv("MEMGIT_NO_AUTOSYNC", "1")
    monkeypatch.setattr(ix._Paced, "pause", 0)
    monkeypatch.setattr(ix, "MIN_MEMORIES", 40)
    monkeypatch.setattr(ix, "EVERY", 5)


def _machine(tmp_path, name, cloud):
    repo = Repository.init(tmp_path / name)
    return repo, SyncEngine(repo, cloud, CloudState(repo.path), KEY, "repo")


def _mem(rng, slug, i=0, **kw):
    return Mnemonic(type_code=rng.choice(["fb", "pj", "tr"]), slug=slug, priority=rng.randint(1, 3),
                    timestamp=T0 + timedelta(minutes=i), rule=" ".join(rng.choices(WORDS, k=8)),
                    project=rng.choice([None, "alpha"]), body=" ".join(rng.choices(WORDS, k=20)), **kw)


def _fill(repo, n, seed=1):
    rng = random.Random(seed)
    for i in range(n):
        repo.add(_mem(rng, f"m-{i}", i, supersedes=[f"m-{i - 1}"] if i % 9 == 5 else []))
    repo.commit(message="save: many")


def _save(repo, slug, i, rule="one more thing"):
    repo.add(Mnemonic(type_code="fb", slug=slug, rule=rule, timestamp=T0 + timedelta(hours=1, minutes=i)))
    repo.commit(message=f"save: {slug}")


def _same_as_search(cloud, repo):
    """A fresh reader, holding only the key, answers as memgit's search does here."""
    i = ix.StoreIndex(ix.ApiDocs("repo", cloud), KEY)
    assert i.load()
    mems = repo.list()
    assert i.entries == {m.slug: m.sha for m in mems}
    assert i.man["head"] == repo.head_sha("main") and i.man["count"] == repo.chain_info("main")[0]
    active, rng = filter_active(mems), random.Random(7)
    for n in range(30):
        q = " ".join(rng.choices(WORDS, k=rng.randint(1, 6)))
        kw, pool = ({}, active) if n % 3 else ({"type_filter": "fb"}, [m for m in active if m.type_code == "fb"])
        want = [(r.mnemonic.slug, r.score) for r in scorer.score(q, pool, top_k=10)]
        got = [(s, v) for s, v, _ in i.search(q, 10, **kw)]
        assert [v for _, v in got] == pytest.approx([v for _, v in want], abs=2e-4), q
    return i


def test_a_large_store_sends_an_index_that_answers_as_search_does(tmp_path):
    cloud = Cloud()
    repo, engine = _machine(tmp_path, "a", cloud)
    _fill(repo, 400)
    engine.sync("main")
    assert ix.refresh(engine, "main") == "sent (400 memories)"
    i = _same_as_search(cloud, repo)
    assert i.man["segs"] and i.man["recent"][-1] == repo.head_sha("main")
    # Never look for a short word in the ciphertext: base64url can spell "m-1" by chance.
    for d in cloud.index.values():
        assert set(d) == {"id", "data", "version"} and re.fullmatch(r"m|s\d+\.[a-z]\d+", d["id"])
        crypto.decrypt_object(KEY, d["data"])
        with pytest.raises(CryptoError):
            crypto.decrypt_object(bytes(32), d["data"])


def test_a_small_store_is_left_to_the_server(tmp_path):
    cloud = Cloud()
    repo, engine = _machine(tmp_path, "a", cloud)
    _fill(repo, 10)
    engine.sync("main")
    assert ix.refresh(engine, "main", force=True) is None and not cloud.calls


def test_a_long_history_counts_as_large(tmp_path, monkeypatch):
    monkeypatch.setattr(ix, "MIN_CHECKPOINTS", 6)
    cloud = Cloud()
    repo, engine = _machine(tmp_path, "a", cloud)
    for i in range(7):
        _save(repo, "same", i, f"version {i}")
    engine.sync("main")
    assert ix.refresh(engine, "main") == "sent (1 memories)"


def test_many_versions_of_few_memories_count_when_asked_by_hand(tmp_path, monkeypatch):
    monkeypatch.setattr(ix, "MIN_OBJECTS", 30)
    cloud = Cloud()
    repo, engine = _machine(tmp_path, "a", cloud)
    for i in range(12):
        _save(repo, "same", i, f"version {i}")
    engine.sync("main")
    assert ix.refresh(engine, "main") is None
    assert ix.refresh(engine, "main", force=True) == "sent (1 memories)"


def test_later_saves_send_only_what_changed_and_only_now_and_then(tmp_path):
    cloud = Cloud()
    repo, engine = _machine(tmp_path, "a", cloud)
    _fill(repo, 60)
    engine.sync("main")
    ix.refresh(engine, "main")
    cloud.calls.clear()
    for i in range(4):
        _save(repo, f"new-{i}", i)
        engine.sync("main")
        assert ix.refresh(engine, "main") is None
    assert not cloud.calls, "a save that needs no update asked the server"
    repo.remove("m-3")
    _save(repo, "m-7", 9, "changed words")
    engine.sync("main")
    out = ix.refresh(engine, "main")
    assert out == "sent (5 memories)", out
    _same_as_search(cloud, repo)


def test_a_failure_is_noted_waited_out_and_never_raised(tmp_path):
    cloud = Cloud()
    repo, engine = _machine(tmp_path, "a", cloud)
    _fill(repo, 60)
    engine.sync("main")
    cloud.down = CloudError("API error 404: Not Found")
    before = (repo.path / "cloud" / "state.json").read_text()
    assert "404" in ix.refresh(engine, "main")
    assert (repo.path / "cloud" / "state.json").read_text() == before, "sync state is not the index's to write"
    cloud.down, n = None, len(cloud.calls)
    assert ix.refresh(engine, "main") is None and len(cloud.calls) == n
    assert ix.refresh(engine, "main", force=True).startswith("sent")
    _same_as_search(cloud, repo)


def test_an_index_ahead_of_this_machine_is_left_alone(tmp_path):
    cloud = Cloud()
    a, ea = _machine(tmp_path, "a", cloud)
    _fill(a, 60)
    ea.sync("main")
    b, eb = _machine(tmp_path, "b", cloud)
    eb.sync("main")
    for i in range(6):
        _save(b, f"b-{i}", i)
    eb.sync("main")
    assert ix.refresh(eb, "main").startswith("sent")
    held = dict(cloud.index)
    assert ix.refresh(ea, "main") == "current" and cloud.index == held


@pytest.mark.parametrize("damage", ["gone", "other key", "swapped"])
def test_a_damaged_index_is_made_again(tmp_path, damage):
    cloud = Cloud()
    repo, engine = _machine(tmp_path, "a", cloud)
    _fill(repo, 400)
    engine.sync("main")
    ix.refresh(engine, "main")
    t = next(k for k in cloud.index if ".t" in k)
    if damage == "gone":
        cloud.index.pop(t)
    elif damage == "other key":
        ix.StoreIndex(ix.ApiDocs("repo", cloud), KEY)
        cloud.index["m"]["data"] = ix.crypto.encrypt_object(bytes(32), "0" * 64, b"x")
    else:
        cloud.index[t] = {**cloud.index[next(k for k in cloud.index if ".p" in k)], "id": t}
    assert ix.refresh(engine, "main") is None, "a background sync asks nothing until 5 more saves"
    assert ix.refresh(engine, "main", force=True) == "sent (400 memories)"
    assert ix.refresh(engine, "main", force=True) == "current"
    _same_as_search(cloud, repo)


def test_two_runs_at_once_send_it_once(tmp_path):
    from memgit.proc import run_lock
    cloud = Cloud()
    repo, engine = _machine(tmp_path, "a", cloud)
    _fill(repo, 60)
    engine.sync("main")
    with run_lock(repo.path / "cloud" / "index.lock") as mine:
        assert mine and ix.refresh(engine, "main") is None and not cloud.calls
    assert ix.refresh(engine, "main").startswith("sent")


def test_the_worker_sends_it_after_the_sync_lock_is_free(tmp_path, monkeypatch):
    repo = Repository.init(tmp_path / "a")
    d = repo.path / "cloud"
    d.mkdir(parents=True, exist_ok=True)
    seen = []
    monkeypatch.setattr(auto, "sync_once", lambda _: {"ok": True})
    monkeypatch.setattr(auto, "send_index", lambda _: seen.append((d / "autosync.lock").exists()))
    auto._worker(repo.path)
    assert seen == [False]
    monkeypatch.setattr(auto, "sync_once", lambda _: {"ok": False})
    auto._worker(repo.path)
    assert seen == [False], "a failed sync sends no index"


def test_sending_never_raises_without_a_sign_in(tmp_path):
    assert auto.send_index(Repository.init(tmp_path / "a").path) is None

"""The first read of a session pulls other machines' memories before it answers,
whatever tool it is (measured 2026-12-11: a session that opened with search_memories
missed a teammate's org fact pushed two minutes earlier)."""
from memgit import mcp_server as ms
from memgit.cloud import auto
from memgit.repo import Repository


def _setup(tmp_path, monkeypatch, enabled=True, due=False):
    repo = Repository.init(tmp_path / "store")
    calls = []
    monkeypatch.setattr(auto, "enabled", lambda d: enabled)
    monkeypatch.setattr(auto, "due", lambda d: due)
    monkeypatch.setattr(auto, "fetch_for_session", lambda d, wait=None: calls.append(d) or True)
    monkeypatch.setitem(ms._SESSION, "fetched", False)
    return repo, calls


def test_first_search_of_a_session_waits_for_a_fetch(tmp_path, monkeypatch):
    repo, calls = _setup(tmp_path, monkeypatch)
    ms.sync_before_read(repo, "search_memories")
    assert len(calls) == 1
    ms.sync_before_read(repo, "search_memories")      # not due: no second wait
    assert len(calls) == 1


def test_a_due_sync_waits_on_a_later_read(tmp_path, monkeypatch):
    repo, calls = _setup(tmp_path, monkeypatch, due=True)
    ms.sync_before_read(repo, "get_memory")
    ms.sync_before_read(repo, "list_memories")
    assert len(calls) == 2


def test_resume_always_fetches_and_save_never_waits(tmp_path, monkeypatch):
    repo, calls = _setup(tmp_path, monkeypatch)
    ms.sync_before_read(repo, "save_memory")
    assert calls == []
    ms.sync_before_read(repo, "resume_session")
    ms.sync_before_read(repo, "resume_session")
    assert len(calls) == 2


def test_no_cloud_no_wait(tmp_path, monkeypatch):
    repo, calls = _setup(tmp_path, monkeypatch, enabled=False)
    ms.sync_before_read(repo, "search_memories")
    assert calls == []


def test_cli_sync_pulls_again_when_the_remote_moved(monkeypatch):
    from memgit.cloud import commands
    from memgit.cloud.client import RefConflict
    monkeypatch.setattr(commands.time, "sleep", lambda s: None)

    class Engine:
        n = 0
        def sync(self, th):
            self.n += 1
            if self.n < 2:
                raise RefConflict({"current_version": 2})
            return ("pulled", "pushed")
    e = Engine()
    assert commands._sync_retrying(e, "main") == ("pulled", "pushed") and e.n == 2

"""Shared test isolation — NO test may ever touch the live memgit store.

`default_store_candidates()` consults MEMGIT_STORE first (and, when set,
exclusively), so pointing it at a per-test tmp path guarantees that every
fallback-discovery surface — `Repository.find`, the hooks' `_find_repo`, the
MCP/HTTP servers' `_default_store` — resolves inside the sandbox and can
never reach `~/.claude/memgit-store`. Detection envs from the invoking shell
(a developer running pytest inside an AI host exports CLAUDE_PROJECT_DIR)
are stripped so project-detection tests see a clean environment.
"""
import pytest


@pytest.fixture(autouse=True)
def _isolated_store(tmp_path, monkeypatch):
    monkeypatch.setenv('MEMGIT_STORE', str(tmp_path / 'isolated-store'))
    monkeypatch.delenv('MEMGIT_PROJECT', raising=False)
    monkeypatch.delenv('CLAUDE_PROJECT_DIR', raising=False)
    # The change watcher opens a held request to the cloud; tests that want it
    # turn it back on and fake the API.
    monkeypatch.setenv('MEMGIT_WATCH', '0')
    # The opt-in install count keeps its answer under MEMGIT_HOME and posts to the
    # cloud API; tests get their own home and an unroutable API so nothing leaves.
    monkeypatch.setenv('MEMGIT_HOME', str(tmp_path / 'memgit-home'))
    monkeypatch.setenv('MEMGIT_CLOUD_API', 'http://127.0.0.1:9')
    monkeypatch.delenv('MEMGIT_NO_COUNT', raising=False)
    monkeypatch.delenv('DO_NOT_TRACK', raising=False)
    # Repository identities are remembered per process (project.py); a label
    # learned by one test must never join labels in another.
    from memgit import project
    project._learned_repos.clear()
    project._detected_repos.clear()

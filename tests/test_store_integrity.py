"""code4161/memgit#1: a killed write left a 0-byte state object, later writes of the same
content skipped it, a checkpoint pointed at it, commits stopped and fsck said OK."""
from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from memgit.models import Mnemonic
from memgit.repo import Repository


def _repo(tmp_path: Path) -> Repository:
    return Repository.init(tmp_path / "store")


def _add(repo: Repository, slug: str, rule: str = "a rule") -> None:
    repo.add(Mnemonic(type_code="fb", slug=slug, rule=rule, priority=2,
                      timestamp=datetime(2026, 12, 16, tzinfo=timezone.utc)))


def _head_state(repo: Repository) -> str:
    return repo.store.read_checkpoint(repo.head_sha()).mindstate_sha


def test_a_zero_byte_object_is_rewritten_not_trusted(tmp_path):
    repo = _repo(tmp_path)
    _add(repo, "one")
    repo.commit("first")
    sha = _head_state(repo)
    path = repo.store._obj_path(sha)
    path.write_bytes(b"")                       # what a killed write left behind
    assert not repo.store.readable(sha)
    # The same state again: commit used to return "nothing changed" and keep the dead object.
    repo.commit("again")
    assert repo.store.readable(sha) and path.stat().st_size > 0


def test_a_write_killed_before_the_rename_leaves_no_object(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _add(repo, "one")

    def killed(src, dst):
        raise KeyboardInterrupt("killed before rename")
    monkeypatch.setattr(os, "replace", killed)
    with pytest.raises(KeyboardInterrupt):
        repo.commit("interrupted")
    monkeypatch.undo()
    objs = [p for p in repo.store.objects_dir.rglob("*") if p.is_file()]
    assert all(p.stat().st_size > 0 for p in objs)
    assert not list((repo.store.root / "tmp").glob("*.tmp"))


def test_fsck_reads_objects_and_repair_rebuilds_the_state(tmp_path):
    repo = _repo(tmp_path)
    _add(repo, "one")
    _add(repo, "two")
    repo.commit("first")
    sha = _head_state(repo)
    repo.store._obj_path(sha).write_bytes(b"")
    errors = repo.fsck()
    assert any("UNREADABLE state" in e for e in errors)
    assert repo.fsck(repair=True) == []
    assert repo.store.readable(sha)
    assert {e.slug for e in repo.store.read_mindstate(sha).entries} == {"one", "two"}


def test_a_commit_over_an_unreadable_head_state_still_lands(tmp_path):
    repo = _repo(tmp_path)
    _add(repo, "one")
    repo.commit("first")
    repo.store._obj_path(_head_state(repo)).write_bytes(b"")
    _add(repo, "two")
    assert repo.commit("second")                # used to raise ValueError reading HEAD's state
    assert repo.store.readable(_head_state(repo))


def test_fsck_full_walks_the_history_and_the_cli_exits_nonzero(tmp_path, monkeypatch):
    from memgit import cli
    repo = _repo(tmp_path)
    _add(repo, "one")
    repo.commit("first")
    old = _head_state(repo)
    _add(repo, "two")
    repo.commit("second")
    repo.store._obj_path(old).write_bytes(b"")
    assert repo.fsck() == []                    # HEAD is fine
    assert any(old[:8] in e for e in repo.fsck(full=True))
    monkeypatch.setattr(cli, "_require_repo", lambda: repo)
    res = CliRunner().invoke(cli.cli, ["fsck", "--full"])
    assert res.exit_code == 1 and "UNREADABLE state" in res.output

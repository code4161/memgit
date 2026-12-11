"""memgit import claude-mem: reads a claude-mem SQLite database read-only."""
import json
import sqlite3

from click.testing import CliRunner

from memgit.cli import cli
from memgit.importer import from_claude_mem


def _db(path, with_facts=True):
    con = sqlite3.connect(path)
    extra = ", facts TEXT, concepts TEXT, files_modified TEXT" if with_facts else ""
    con.execute(f"CREATE TABLE observations (id INTEGER PRIMARY KEY, project TEXT, type TEXT, title TEXT, "
                f"subtitle TEXT, narrative TEXT, created_at_epoch INTEGER{extra})")
    rows = [
        (1, "shop", "decision", "Use cents for money", "Orders API", "We store amounts as integer cents.",
         1765000000000, json.dumps(["amount is int cents"]), json.dumps(["money", "api"]), json.dumps(["api/orders.py"])),
        (2, "shop", "change", "Renamed a variable", "", "Cosmetic.", 1765000001000, "[]", "[]", "[]"),
        (3, "blog", "bugfix", "Fix flaky test", "CI", "Pin the clock.", 1765000002, "[]", "[]", "[]"),
    ]
    for r in rows:
        if with_facts:
            con.execute("INSERT INTO observations VALUES (?,?,?,?,?,?,?,?,?,?)", r)
        else:
            con.execute("INSERT INTO observations VALUES (?,?,?,?,?,?,?)", r[:7])
    con.commit()
    con.close()


def test_durable_types_only_by_default_and_unverified(tmp_path):
    p = tmp_path / "claude-mem.db"
    _db(p)
    ms = from_claude_mem(p)
    assert sorted(m.slug.split("-")[1] for m in ms) == ["1", "3"]
    d = next(m for m in ms if m.slug.startswith("cmem-1-"))
    assert d.rule == "Use cents for money: Orders API" and d.type_code == "pj" and d.unverified
    assert d.project == "shop" and "claude-mem" in d.tags and "money" in d.tags and d.source == "claude-mem"
    assert "amount is int cents" in d.body and "api/orders.py" in d.body
    assert d.timestamp.year == 2025
    assert len(from_claude_mem(p, types=None)) == 3
    assert [m.project for m in from_claude_mem(p, project="blog")] == ["blog"]


def test_older_schema_without_fact_columns(tmp_path):
    p = tmp_path / "old.db"
    _db(p, with_facts=False)
    assert len(from_claude_mem(p)) == 2


def test_missing_database_returns_nothing(tmp_path):
    assert from_claude_mem(tmp_path / "nope.db") == []


def test_cli_imports_and_leaves_the_database_unchanged(tmp_path, monkeypatch):
    p = tmp_path / "claude-mem.db"
    _db(p)
    before = p.read_bytes()
    store = tmp_path / "store"
    monkeypatch.setenv("MEMGIT_STORE", str(store))
    r = CliRunner()
    assert r.invoke(cli, ["init", str(store)], input="n\nn\nn\n").exit_code == 0
    res = r.invoke(cli, ["import", "claude-mem", str(p)])
    assert res.exit_code == 0, res.output
    assert "Imported 2 memories" in res.output
    assert p.read_bytes() == before

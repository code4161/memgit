"""Signed memory packs and the memory BOM."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from memgit import bom, gate, packs
from memgit.cli import cli
from memgit.models import Mnemonic
from memgit.repo import Repository

NOW = datetime(2026, 12, 16, 8, 0, tzinfo=timezone.utc)


def mem(slug, rule, **kw):
    return Mnemonic(type_code=kw.pop('type_code', 'cn'), slug=slug, timestamp=NOW, rule=rule, **kw)


@pytest.fixture
def repo(tmp_path):
    return Repository.init(tmp_path / 'store')


def make_pack(version='1.0.0'):
    ms = [mem('no-hand-migrations', 'generate migrations, never edit them', priority=3,
              triggers=[{'path': 'migrations/*.sql'}], tags=['backend']),
          mem('deploy-needs-green-ci', 'deploy only from a green CI run', priority=3)]
    return packs.create(ms, 'acme-backend-rules', version, 'backend rules', 'acme')


def test_create_signs_and_verify_checks_every_byte():
    p = make_pack()
    fp = packs.verify(p)
    assert len(fp) == 19 and fp == packs.fingerprint(p['public_key'])
    tampered = json.loads(json.dumps(p))
    tampered['memories'][0]['rule'] = 'edit migrations by hand freely'
    with pytest.raises(packs.PackError, match='signature'):
        packs.verify(tampered)


def test_installed_memories_are_unverified_prefixed_and_never_enforced(repo):
    row = packs.install(repo, make_pack(), project=None)
    assert row['count'] == 2 and row['key'] == packs.verify(make_pack())
    by = {m.slug: m for m in repo.list()}
    m = by['acme-backend-rules--no-hand-migrations']
    assert m.unverified and m.extra['PACK'] == 'acme-backend-rules@1.0.0' and 'pack:acme-backend-rules' in m.tags
    assert gate.read_trigger_cache(repo) == []             # unverified rules never gate
    crit = {c['slug'] for c in repo.resume_context()['critical_memories']}
    assert 'acme-backend-rules--deploy-needs-green-ci' not in crit


def test_a_new_key_for_an_installed_pack_is_refused(repo, monkeypatch, tmp_path):
    packs.install(repo, make_pack(), project=None)
    monkeypatch.setenv('MEMGIT_HOME', str(tmp_path / 'other-author'))
    impostor = make_pack('1.1.0')
    with pytest.raises(packs.PackError, match='replace-key'):
        packs.install(repo, impostor, project=None)
    assert packs.install(repo, impostor, project=None, replace_key=True)['version'] == '1.1.0'


def test_upgrade_drops_memories_the_new_version_removed(repo):
    packs.install(repo, make_pack(), project=None)
    smaller = packs.create([mem('no-hand-migrations', 'generate migrations')], 'acme-backend-rules', '2.0.0')
    packs.install(repo, smaller, project=None)
    slugs = {m.slug for m in repo.list()}
    assert 'acme-backend-rules--deploy-needs-green-ci' not in slugs
    assert packs.installed(repo)[0]['version'] == '2.0.0'


def test_http_is_refused():
    with pytest.raises(packs.PackError, match='https'):
        packs.load('http://example.com/p.json')


def test_bom_lists_what_was_shown_with_its_source_and_detects_later_edits(repo):
    own = mem('use-uv', 'use uv for python envs')
    repo.add(own)
    repo.commit(message='own')
    packs.install(repo, make_pack(), project=None)
    shown = [m for m in repo.list() if m.slug in ('use-uv', 'acme-backend-rules--deploy-needs-green-ci')]
    bom.record_served(repo, shown, 'search', now=NOW)
    bom.record_served(repo, shown[:1], 'resume', now=NOW + timedelta(minutes=5))
    repo.add(mem('use-uv', 'use uv for python envs, pinned to 0.9'))
    repo.commit(message='edit')
    data = bom.build(repo, NOW - timedelta(hours=1), NOW + timedelta(hours=1))
    by = {m['slug']: m for m in data['memories']}
    assert by['acme-backend-rules--deploy-needs-green-ci']['source'] == 'pack:acme-backend-rules@1.0.0'
    assert by['acme-backend-rules--deploy-needs-green-ci']['verified'] is False
    assert by['use-uv']['changed_since'] is True and by['use-uv']['source'] == 'global'
    assert data['packs'][0]['name'] == 'acme-backend-rules'
    assert bom.trailer(data).startswith('Memory-BOM: sha256:') and '2 memories' in bom.trailer(data)
    assert bom.build(repo, NOW + timedelta(hours=2), NOW + timedelta(hours=3))['memories'] == []


def test_cli_pack_round_trip_and_bom(tmp_path, monkeypatch):
    import os
    store = Repository.init(Path(os.environ['MEMGIT_STORE']))
    store.add(mem('team-review', 'every change gets one reviewer', tags=['share']))
    store.commit(message='x')
    monkeypatch.chdir(tmp_path)
    r = CliRunner()
    out = r.invoke(cli, ['pack', 'create', 'team-basics', '--version', '1.0.0', '--tag', 'share'])
    assert out.exit_code == 0, out.output
    f = tmp_path / 'team-basics-1.0.0.mgpack.json'
    assert 'valid' in r.invoke(cli, ['pack', 'verify', str(f)]).output
    res = r.invoke(cli, ['pack', 'install', str(f)])
    assert res.exit_code == 0 and 'all unverified' in ' '.join(res.output.split())
    assert 'team-basics' in r.invoke(cli, ['pack', 'list']).output
    assert 'unverified' in r.invoke(cli, ['pack', 'show', 'team-basics']).output
    assert r.invoke(cli, ['bom', '--format', 'trailer']).output.startswith('Memory-BOM:')
    assert 'removed' in r.invoke(cli, ['pack', 'remove', 'team-basics']).output


def test_an_agent_search_and_resume_land_in_the_bom(repo):
    import asyncio
    from memgit import mcp_server
    repo.add(mem('deploy-green-ci', 'deploy only from a green CI run', priority=3))
    repo.commit(message='x')
    asyncio.run(mcp_server.handle_tool(repo, 'search_memories', {'query': 'green CI deploy'}))
    asyncio.run(mcp_server.handle_tool(repo, 'resume_session', {}))
    rows = bom.read_served(repo, datetime.now(timezone.utc) - timedelta(minutes=5))
    assert {(r['slug'], r['via']) for r in rows} >= {('deploy-green-ci', 'search'), ('deploy-green-ci', 'resume')}

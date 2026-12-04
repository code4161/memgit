"""A frontend and a backend repository of one organisation exchange the facts each side
must know, and nothing else.

Measured 2026-12-04 on 0.18.1 with two developers on separate machines in one memgit cloud
team: sync carried every memory to both stores, but default recall never showed the other
repository's API-contract change, while the empty-result fallback showed the other side's
CSS rule and a personal project. A memory saved with share="org" is now seen by default from
every repository under the same host and owner; others stay in their repository."""
import asyncio
from datetime import datetime, timezone

from mcp import types

from memgit import mcp_server
from memgit.models import Mnemonic
from memgit.project import detect_project, memory_affinity, org_of, scope_filter
from memgit.repo import Repository
from memgit.scorer import score
from tests.test_repo_identity import checkout

NOW = datetime(2026, 12, 4, 6, 0, tzinfo=timezone.utc)


def save(repo, cwd, slug, rule, share=None, project='detect'):
    label = detect_project(cwd) if project == 'detect' else project
    m = Mnemonic(type_code='cn', slug=slug, timestamp=NOW, rule=rule, project=label)
    if share:
        m.extra = {'SHARE': share}
    repo.add(m)
    repo.commit(message=f'save {slug}')
    return label


def team(tmp_path):
    """One store as a teammate holds it after sync: frontend, backend, a personal project."""
    repo = Repository.init(tmp_path / 'store')
    web = checkout(tmp_path, 'a/code/web', remote='https://github.com/acme/web.git')
    api = checkout(tmp_path, 'b/work/api', remote='git@github.com:acme/api.git')
    other = checkout(tmp_path, 'a/code/blog', remote='git@github.com:hari/blog.git')
    save(repo, web, 'buttons-use-violet-token', 'buttons use the violet design token')
    save(repo, web, 'web-calls-v2-orders', 'the frontend calls POST /v2/orders and expects 201',
         share='org')
    save(repo, api, 'orders-partial-index', 'the orders table has a partial index on status')
    save(repo, api, 'v2-orders-needs-idempotency-key',
         'POST /v1/orders is deprecated; /v2/orders requires an Idempotency-Key header', share='org')
    save(repo, other, 'blog-on-netlify', 'the personal blog is hosted on netlify')
    return repo, detect_project(web), detect_project(api), detect_project(other)


def slugs(ms):
    return sorted(m.slug for m in ms)


def test_org_of_takes_host_and_owner():
    assert org_of('github.com/acme/api') == 'github.com/acme'
    assert org_of('github.com/acme/api/src') == 'github.com/acme'
    assert org_of('github.com/acme') is None and org_of(None) is None


def test_each_side_sees_its_own_and_the_other_sides_shared_facts_only(tmp_path):
    repo, web, api, blog = team(tmp_path)
    pool = repo.list()
    assert slugs(scope_filter(pool, web)) == [
        'buttons-use-violet-token', 'v2-orders-needs-idempotency-key', 'web-calls-v2-orders']
    assert slugs(scope_filter(pool, api)) == [
        'orders-partial-index', 'v2-orders-needs-idempotency-key', 'web-calls-v2-orders']
    assert slugs(scope_filter(pool, blog)) == ['blog-on-netlify']   # another owner sees nothing


def test_a_shared_fact_ranks_behind_the_repositorys_own(tmp_path):
    repo, web, api, _ = team(tmp_path)
    by = {m.slug: m for m in repo.list()}
    assert memory_affinity(by['orders-partial-index'], api) == 2
    assert memory_affinity(by['web-calls-v2-orders'], api) == 1
    assert memory_affinity(by['buttons-use-violet-token'], api) == 0


def test_default_search_on_the_frontend_finds_the_backend_contract_change(tmp_path):
    repo, web, _, _ = team(tmp_path)
    hits = score('orders endpoint idempotency', repo.list(), top_k=5,
                 scope_project=web, boost_project=web)
    assert 'v2-orders-needs-idempotency-key' in [r.mnemonic.slug for r in hits]
    assert 'orders-partial-index' not in [r.mnemonic.slug for r in hits]


def test_resume_on_the_backend_carries_the_frontend_shared_fact(tmp_path):
    repo, _, api, _ = team(tmp_path)
    recent = {r['slug'] for r in repo.resume_context(project=api)['recent_memories']}
    assert 'web-calls-v2-orders' in recent
    assert 'buttons-use-violet-token' not in recent and 'blog-on-netlify' not in recent


def test_share_survives_a_round_trip_through_the_store(tmp_path):
    repo, _, _, _ = team(tmp_path)
    again = Repository(repo.path)
    by = {m.slug: m for m in again.list()}
    assert by['web-calls-v2-orders'].extra.get('SHARE') == 'org'
    assert 'SHARE' not in (by['buttons-use-violet-token'].extra or {})


# ── through the MCP tools an agent calls ─────────────────────────────────────

def _mcp(store, monkeypatch, cwd):
    holder = {}

    class Capture(mcp_server.Server):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            holder['s'] = self

    monkeypatch.setattr(mcp_server, 'Server', Capture)
    monkeypatch.setattr(asyncio, 'run', lambda coro: coro.close())
    monkeypatch.delenv('MEMGIT_PROJECT', raising=False)
    monkeypatch.delenv('CLAUDE_PROJECT_DIR', raising=False)
    monkeypatch.setenv('MEMGIT_NO_AUTOSYNC', '1')
    monkeypatch.chdir(cwd)
    mcp_server.run_server(store)
    srv = holder['s']

    def call(name, arguments):
        req = types.CallToolRequest(method='tools/call', params=types.CallToolRequestParams(
            name=name, arguments=arguments))
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(
                srv.request_handlers[types.CallToolRequest](req)).root.content[0].text
        finally:
            loop.close()
    return call


def test_save_memory_share_org_reaches_the_other_repository(tmp_path, monkeypatch):
    store = tmp_path / 'store'
    Repository.init(store)
    api = checkout(tmp_path, 'b/work/api', remote='git@github.com:acme/api.git')
    web = checkout(tmp_path, 'a/code/web', remote='https://github.com/acme/web.git')
    on_api = _mcp(store, monkeypatch, api)
    out = on_api('save_memory', {'slug': 'v2-orders-needs-idempotency-key', 'share': 'org',
                                 'rule': '/v2/orders requires an Idempotency-Key header'})
    assert 'shared with every repository under github.com/acme' in out
    on_api('save_memory', {'slug': 'orders-partial-index',
                           'rule': 'the orders table has a partial index on status'})
    on_web = _mcp(store, monkeypatch, web)
    found = on_web('search_memories', {'query': 'orders idempotency key'})
    assert 'v2-orders-needs-idempotency-key' in found
    assert 'orders-partial-index' not in found


def test_the_empty_result_fallback_shows_no_other_repository(tmp_path, monkeypatch):
    store = tmp_path / 'store'
    repo = Repository.init(store)
    web = checkout(tmp_path, 'a/code/web', remote='https://github.com/acme/web.git')
    api = checkout(tmp_path, 'b/work/api', remote='git@github.com:acme/api.git')
    save(repo, web, 'buttons-use-violet-token', 'buttons use the violet design token')
    save(repo, tmp_path, 'blog-on-netlify', 'the blog design is hosted on netlify',
         project='side-blog')
    call = _mcp(store, monkeypatch, api)
    out = call('search_memories', {'query': 'button design token'})
    assert 'buttons-use-violet-token' not in out and 'blog-on-netlify' not in out


def test_an_update_without_share_keeps_it(tmp_path, monkeypatch):
    store = tmp_path / 'store'
    repo = Repository.init(store)
    api = checkout(tmp_path, 'b/work/api', remote='git@github.com:acme/api.git')
    call = _mcp(store, monkeypatch, api)
    call('save_memory', {'slug': 'contract', 'share': 'org', 'rule': 'v2 needs a key'})
    call('save_memory', {'slug': 'contract', 'rule': 'v2 needs an Idempotency-Key header'})
    m = {x.slug: x for x in Repository(repo.path).list()}['contract']
    assert m.extra.get('SHARE') == 'org'
    assert m.rule == 'v2 needs an Idempotency-Key header'

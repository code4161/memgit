"""tool_definitions() and handle_tool(): the MCP tools as a library, so the memgit
cloud API can serve them remotely (memgit-cloud docs/PROTOCOL.md section 8.6).

Remote mode must not read the process it runs in for scoping, must start no cloud
autosync and must print no sync offers; stdio behaviour must not change.
"""
import asyncio
import hashlib
import json

import pytest
from mcp import types

from memgit import mcp_server
from memgit.mcp_server import (READ_TOOLS, WRITE_TOOLS, handle_tool,
                               tool_definitions)
from memgit.repo import Repository


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / 'store'
    root.mkdir()
    return Repository.init(root)


def call(repo, name, arguments, **kw):
    out = _run(handle_tool(repo, name, arguments, **kw))
    assert len(out) == 1 and out[0].type == 'text'
    return out[0].text


@pytest.fixture
def no_local_state(monkeypatch):
    """Fail the test if remote mode touches autosync, sync hints or detection."""
    touched = []

    def trap(label):
        def _f(*a, **k):
            touched.append(label)
            raise AssertionError(f'remote mode called {label}')
        return _f

    from memgit.cloud import auto
    from memgit import cli, synchint, project
    for mod, attr in ((auto, 'trigger'), (auto, 'trigger_if_stale'),
                      (auto, 'fetch_for_session'), (cli, '_sync_hint_for'),
                      (cli, '_sync_hint_shown'), (synchint, 'pending'),
                      (synchint, 'mark_shown'), (project, 'detect_project'),
                      (mcp_server, '_detect_project')):
        monkeypatch.setattr(mod, attr, trap(f'{mod.__name__}.{attr}'))
    # Detection inputs that would change the answer if they were read.
    monkeypatch.setenv('MEMGIT_PROJECT', 'from-env')
    monkeypatch.setenv('CLAUDE_PROJECT_DIR', '/somewhere/else')
    return touched


# ---------- definitions ----------

EXPECTED_HINTS = {
    'resume_session': (True, False), 'search_memories': (True, False),
    'get_memory': (True, False), 'list_memories': (True, False),
    'get_checkpoint_log': (True, False), 'save_memory': (False, False),
    'verify_memory': (False, False), 'forget_memory': (False, True),
}


@pytest.mark.parametrize('remote', [False, True])
def test_every_tool_has_a_title_and_both_hints(remote):
    tools = tool_definitions(remote=remote)
    assert {t.name for t in tools} == set(EXPECTED_HINTS)
    for t in tools:
        assert t.title and t.title.strip()
        assert t.annotations is not None
        assert t.annotations.title == t.title
        assert (t.annotations.readOnlyHint,
                t.annotations.destructiveHint) == EXPECTED_HINTS[t.name], t.name


def test_write_and_read_sets_partition_the_tools():
    names = {t.name for t in tool_definitions()}
    assert WRITE_TOOLS == {'save_memory', 'verify_memory', 'forget_memory'}
    assert READ_TOOLS | WRITE_TOOLS == names
    assert not READ_TOOLS & WRITE_TOOLS
    for t in tool_definitions():
        assert t.annotations.readOnlyHint is (t.name in READ_TOOLS)


def _stdio_tools(store, monkeypatch):
    holder = {}

    class Capture(mcp_server.Server):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            holder['s'] = self

    monkeypatch.setattr(mcp_server, 'Server', Capture)
    real_run = asyncio.run
    monkeypatch.setattr(asyncio, 'run', lambda coro: coro.close())
    mcp_server.run_server(store)
    monkeypatch.setattr(asyncio, 'run', real_run)
    req = types.ListToolsRequest(method='tools/list')
    return _run(holder['s'].request_handlers[types.ListToolsRequest](req)).root.tools


#: sha256 of the stdio tools/list (names, descriptions, input schemas) as served
#: by 0.17.0, before titles and annotations were added. A change here changes
#: what every stdio host sees: update it on purpose, never to make a test pass.
#: Updated 2026-12-04 on purpose: save_memory gained the optional share argument
#: ("repo" | "org"), the only change to the list (tests/test_org_share.py).
STDIO_LIST_SHA256 = 'af6eac46144578b779246526a1b1d9a0dc6064601fcb66cd523efa14f72bcac3'


def _digest(tools):
    rows = [t.model_dump(exclude_none=True, exclude={'title', 'annotations'})
            for t in tools]
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()


def test_stdio_list_is_the_old_list_plus_titles_and_annotations(tmp_path, monkeypatch):
    served = _stdio_tools(tmp_path / 'store', monkeypatch)
    assert [t.model_dump() for t in served] == [t.model_dump() for t in tool_definitions()]
    assert _digest(served) == STDIO_LIST_SHA256


def test_remote_list_differs_only_in_scoping_wording():
    local = {t.name: t for t in tool_definitions(remote=False)}
    remote = {t.name: t for t in tool_definitions(remote=True)}
    changed = set()
    for name in local:
        a = local[name].model_dump()
        b = remote[name].model_dump()
        if a != b:
            changed.add(name)
            # names, required fields and property sets never differ
            assert a['inputSchema'].get('required') == b['inputSchema'].get('required')
            assert set(a['inputSchema']['properties']) == set(b['inputSchema']['properties'])
    assert changed == {'search_memories', 'save_memory'}
    desc = remote['search_memories'].description
    assert 'every project' in desc and 'current project' not in desc


# ---------- handle_tool, remote ----------

def test_remote_save_get_search_on_a_temp_store(repo, no_local_state):
    out = json.loads(call(repo, 'save_memory', {
        'slug': 'deploy-cmd', 'rule': 'deploy with make ship', 'type_code': 'cn',
        'project': 'alpha', 'body': 'full detail'}, remote=True))
    assert out['status'] == 'ok' and out['project'] == 'alpha'
    call(repo, 'save_memory', {'slug': 'beta-note', 'rule': 'beta ships with make ship',
                               'project': 'beta', 'type_code': 'pj'}, remote=True)

    got = json.loads(call(repo, 'get_memory', {'slug': 'deploy-cmd'}, remote=True))
    assert got['rule'] == 'deploy with make ship' and got['body'] == 'full detail'

    # project=None: every project in the store
    hits = json.loads(call(repo, 'search_memories', {'query': 'make ship'}, remote=True))
    assert {h['slug'] for h in hits} == {'deploy-cmd', 'beta-note'}
    # the connection's project scopes it (family + global), as local scoping does
    hits = json.loads(call(repo, 'search_memories', {'query': 'make ship'},
                           remote=True, project='alpha'))
    assert {h['slug'] for h in hits} == {'deploy-cmd'}
    assert no_local_state == []


def test_remote_writes_start_no_autosync_and_still_checkpoint(repo, no_local_state):
    before = len(repo.log(limit=100))
    call(repo, 'save_memory', {'slug': 'a', 'rule': 'rule a', 'project': 'p'}, remote=True)
    call(repo, 'verify_memory', {'slug': 'a', 'verified': False}, remote=True)
    call(repo, 'forget_memory', {'slug': 'a'}, remote=True)
    assert len(repo.log(limit=100)) == before + 3
    assert no_local_state == []


def test_remote_save_without_project_ignores_env_and_says_so(repo, no_local_state):
    out = json.loads(call(repo, 'save_memory', {'slug': 'x', 'rule': 'rule x'}, remote=True))
    assert out['project'] == '_unknown'          # not 'from-env'
    assert any('Pass project explicitly' in w for w in out['warnings'])
    assert not any('memgit doctor' in w for w in out['warnings'])
    out = json.loads(call(repo, 'save_memory', {'slug': 'y', 'rule': 'rule y'},
                          remote=True, project='alpha'))
    assert out['project'] == 'alpha'


def test_remote_resume_has_no_hint_backup_or_gc_advice(repo, no_local_state):
    for i in range(25):   # enough memories that the backup warning would fire
        call(repo, 'save_memory', {'slug': f'm{i}', 'rule': f'rule {i}',
                                   'project': 'p'}, remote=True)
    text = call(repo, 'resume_session', {}, remote=True)
    assert text.startswith('# memgit resume')
    assert 'memgit backup' not in text and 'memgit cloud' not in text
    assert no_local_state == []


def test_remote_empty_search_names_no_env_or_onboarding(repo, no_local_state):
    call(repo, 'save_memory', {'slug': 'z', 'rule': 'zebra stripes', 'project': 'other'},
         remote=True)
    text = call(repo, 'search_memories', {'query': 'zebra'}, remote=True, project='alpha')
    assert 'No results in project' in text and 'MEMGIT_PROJECT' not in text
    text = call(repo, 'search_memories', {'query': 'nothingmatches'}, remote=True,
                project='alpha')
    assert text == 'No results found.'


def test_remote_read_tools_answer(repo, no_local_state):
    call(repo, 'save_memory', {'slug': 'q', 'rule': 'rule q', 'project': 'p'}, remote=True)
    assert 'q\t' in call(repo, 'list_memories', {}, remote=True)
    assert 'save: q' in call(repo, 'get_checkpoint_log', {}, remote=True)


def test_unknown_tool_raises(repo):
    with pytest.raises(ValueError):
        _run(handle_tool(repo, 'nope', {}, remote=True))


# ---------- handle_tool, local (what run_server calls) ----------

def test_local_mode_still_detects_the_project(repo, monkeypatch):
    monkeypatch.setenv('MEMGIT_PROJECT', 'from-env')
    monkeypatch.setenv('MEMGIT_NO_AUTOSYNC', '1')
    out = json.loads(call(repo, 'save_memory', {'slug': 's', 'rule': 'rule s'}))
    assert out['project'] == 'from-env'


def test_local_mode_commit_starts_autosync(repo, monkeypatch):
    seen = []
    from memgit.cloud import auto
    monkeypatch.setattr(auto, 'trigger', lambda d: seen.append(d) or False)
    monkeypatch.setenv('MEMGIT_PROJECT', 'p')
    call(repo, 'save_memory', {'slug': 's', 'rule': 'rule s'})
    assert seen == [repo.path]

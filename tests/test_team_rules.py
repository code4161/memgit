"""Team rules and the team guide: a rule or core guide saved with share="org" governs every
repository of the organisation, not only the one it was saved in.

Found 2026-12-16: share="org" reached recall, but the action gate, the always-apply list and
the core guide were scoped by project alone, so a team lead's rule was shown to teammates'
agents in other repositories and never enforced there."""
from datetime import datetime, timezone
from pathlib import Path

from memgit import gate
from memgit.models import Mnemonic
from memgit.project import detect_project
from memgit.repo import Repository
from tests.test_repo_identity import checkout

NOW = datetime(2026, 12, 16, 6, 0, tzinfo=timezone.utc)
MIGRATION = {'path': 'migrations/*.sql'}


def add(repo, cwd, slug, rule, *, type_code='cn', priority=3, share=None, triggers=None, body=''):
    m = Mnemonic(type_code=type_code, slug=slug, timestamp=NOW, rule=rule, body=body,
                 priority=priority, project=detect_project(cwd))
    if share:
        m.extra = {'SHARE': share}
    if triggers:
        m.triggers = triggers
    repo.add(m)
    repo.commit(message=f'save {slug}')


def org(tmp_path):
    repo = Repository.init(tmp_path / 'store')
    api = checkout(tmp_path, 'b/work/api', remote='git@github.com:acme/api.git')
    web = checkout(tmp_path, 'a/code/web', remote='https://github.com/acme/web.git')
    blog = checkout(tmp_path, 'a/code/blog', remote='git@github.com:hari/blog.git')
    add(repo, api, 'team-migrations-by-tool-only', 'never edit a migration by hand; generate it',
        share='org', triggers=[MIGRATION])
    add(repo, api, 'api-seed-scripts-by-hand-only', 'api seed scripts are written by hand',
        triggers=[{'path': 'seeds/*.sql'}])
    add(repo, api, 'team-guide', 'acme team guide', type_code='co', share='org',
        body='Team guide: run make check before every push.')
    add(repo, api, 'api-guide', 'api guide', type_code='co', body='API guide: FastAPI app in app/.')
    return repo, detect_project(api), detect_project(web), detect_project(blog)


def call(path):
    return 'Write', {'file_path': f'/x/{path}', 'content': ''}


def test_a_team_rule_is_enforced_in_every_repository_of_the_organisation(tmp_path):
    repo, api, web, blog = org(tmp_path)
    rows = gate.read_trigger_cache(repo)
    for project in (api, web):
        hits = gate.matching_rules(rows, *call('migrations/0007_add.sql'), project=project)
        assert [h['slug'] for h in hits] == ['team-migrations-by-tool-only']
        assert gate.is_deny(hits[0])
    assert gate.matching_rules(rows, *call('migrations/0007_add.sql'), project=blog) == []


def test_a_repository_rule_stays_in_its_repository(tmp_path):
    repo, api, web, _ = org(tmp_path)
    rows = gate.read_trigger_cache(repo)
    assert [h['slug'] for h in gate.matching_rules(rows, *call('seeds/a.sql'), project=api)] == [
        'api-seed-scripts-by-hand-only']
    assert gate.matching_rules(rows, *call('seeds/a.sql'), project=web) == []


def test_the_team_rule_is_in_the_always_apply_list_of_other_repositories(tmp_path):
    repo, _, web, blog = org(tmp_path)
    crit = {c['slug'] for c in repo.resume_context(project=web)['critical_memories']}
    assert 'team-migrations-by-tool-only' in crit and 'api-seed-scripts-by-hand-only' not in crit
    assert 'team-migrations-by-tool-only' not in {
        c['slug'] for c in repo.resume_context(project=blog)['critical_memories']}


def test_the_team_guide_reaches_other_repositories_after_their_own(tmp_path):
    repo, api, web, blog = org(tmp_path)
    web_core = repo.resume_context(project=web)['core_memories']
    assert [(c['slug'], c['team']) for c in web_core] == [('team-guide', True)]
    api_core = repo.resume_context(project=api)['core_memories']
    assert [c['slug'] for c in api_core] == ['api-guide', 'team-guide']
    assert repo.resume_context(project=blog)['core_memories'] == []


def test_rules_add_team_and_list_from_another_repository(tmp_path, monkeypatch):
    import os
    from click.testing import CliRunner
    from memgit.cli import cli
    store = os.environ['MEMGIT_STORE']
    repo = Repository.init(Path(store))
    api = checkout(tmp_path, 'b/work/api', remote='git@github.com:acme/api.git')
    web = checkout(tmp_path, 'a/code/web', remote='https://github.com/acme/web.git')
    r = CliRunner()
    monkeypatch.chdir(api)
    out = r.invoke(cli, ['rules', 'add', 'team-no-hand-migrations', 'never edit a migration by hand',
                         '--path', 'migrations/*.sql', '--team']).output
    out = ' '.join(out.split())
    assert 'refused in every repository under github.com/acme' in out
    out = r.invoke(cli, ['core', 'set', '--team', '-b', 'Team guide: make check before push.']).output
    assert 'core-team-github-com-acme' in out
    monkeypatch.chdir(web)
    listed = ' '.join(r.invoke(cli, ['rules']).output.split())
    assert 'team-no-hand-migrations' in listed and 'team (shared)' in listed and 'refuses' in listed
    rows = gate.read_trigger_cache(repo)
    assert gate.matching_rules(rows, *call('migrations/1.sql'), project=detect_project(web))
    core = repo.resume_context(project=detect_project(web))['core_memories']
    assert [c['slug'] for c in core] == ['core-team-github-com-acme']


def test_team_needs_a_remote(tmp_path, monkeypatch):
    import os
    from click.testing import CliRunner
    from memgit.cli import cli
    Repository.init(Path(os.environ['MEMGIT_STORE']))
    bare = tmp_path / 'scratch'
    bare.mkdir()
    monkeypatch.chdir(bare)
    res = CliRunner().invoke(cli, ['rules', 'add', 'x-rule', 'a rule', '--path', '*.sql', '--team'])
    assert res.exit_code == 1 and 'needs a git repository with a remote' in ' '.join(res.output.split())

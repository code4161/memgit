"""memgit CLI — git for AI memory."""

from __future__ import annotations
import difflib
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import click
from rich.markup import escape
from rich.console import Console
from rich.table import Table
from rich.text import Text

from .models import Mnemonic
from .repo import Repository
from .toon import mnemonic_to_markdown, serialize_mnemonic

console = Console()
err = Console(stderr=True)


def _require_repo() -> Repository:
    repo = Repository.find()
    if repo is None:
        err.print('[red]Not in a memgit repository. Run `memgit init` first.[/red]')
        sys.exit(1)
    return repo


# ── Root group ────────────────────────────────────────────────────────────────

# Source of truth is the code, not dist metadata: editable installs keep
# whatever metadata version existed at `pip install -e` time (observed: a
# 0.3.1 checkout reporting 0.1.0 via importlib.metadata).
from . import __version__ as _version


class AliasedGroup(click.Group):
    """Root group with command aliases and a did-you-mean fallback.

    Two conveniences over a plain click.Group:
      * ALIASES maps common alternative verbs to the real command, so
        `memgit delete <slug>` works as `remove` (an AI reached for `delete`,
        hit "No such command", and only found `remove` via help — smooth that).
      * On an unknown command with no alias, suggest the closest real command
        instead of a bare error, so a typo self-corrects.
    """

    #: alternative verb -> canonical command name
    ALIASES = {
        'delete': 'remove',
        'rm': 'remove',
        'del': 'remove',
    }

    def get_command(self, ctx, cmd_name):
        # 1. exact match wins
        rv = super().get_command(ctx, cmd_name)
        if rv is not None:
            return rv
        # 2. known alias -> canonical command
        target = self.ALIASES.get(cmd_name)
        if target is not None:
            return super().get_command(ctx, target)
        # 3. did-you-mean: closest real command (aliases included as options)
        candidates = list(self.list_commands(ctx)) + list(self.ALIASES)
        matches = difflib.get_close_matches(cmd_name, candidates, n=1, cutoff=0.6)
        if matches:
            ctx.fail(f"No such command '{cmd_name}'. Did you mean '{matches[0]}'?")
        return None


@click.group(cls=AliasedGroup)
@click.version_option(_version, prog_name='memgit')
def cli():
    """memgit — git for AI memory.

    Version-controlled context persistence for Claude Code and other AI tools.
    """
    pass


# ── init ──────────────────────────────────────────────────────────────────────

def _default_store_path() -> Path:
    """Pick the best default store location based on what's installed."""
    from .repo import default_store_candidates
    for candidate in default_store_candidates():
        # candidates are <tool-dir>/memgit-store; pick the first whose tool dir exists
        if candidate.parent.exists() and candidate.parent != Path.home():
            return candidate
    return Path.home() / '.memgit-store'


@cli.command()
@click.argument('directory', default=None, required=False, type=click.Path())
@click.option('--yes', '-y', is_flag=True,
              help='Connect the AI tools found on this machine without asking.')
@click.option('--no-setup', is_flag=True,
              help='Only create the store; do not offer to connect AI tools.')
@click.pass_context
def init(ctx, directory, yes, no_setup):
    """Initialize a memgit store.

    One command gets from nothing to working memory: it creates the store,
    imports the memory Claude Code already keeps, and offers to connect the AI
    tools found on this machine (and Claude Code's hooks) so nothing else has
    to be run. Without a terminal it only creates the store and imports.

    If no path is given, picks the best location automatically:
      · ~/.claude/memgit-store   (if Claude Code is installed)
      · ~/.cursor/memgit-store   (if Cursor is installed)
      · ~/.windsurf/memgit-store (if Windsurf is installed)
      · ~/.memgit-store          (fallback)
    """
    if directory is None:
        path = _default_store_path()
        console.print(f'[dim]Using[/dim] [cyan]{path}[/cyan]  [dim](auto-detected)[/dim]')
    else:
        path = Path(directory).resolve()

    if (path / '.memgit').exists():
        console.print(f'[yellow]Already initialized:[/yellow] {path / ".memgit"}')
        return
    repo = Repository.init(path)
    console.print(f'[green]Initialized[/green] memgit store in [cyan]{repo.path}[/cyan]')

    # Step-by-step flow: find existing memories automatically and offer the
    # import, instead of making the user discover the right path themselves.
    # Narrow on purpose: an unreadable ~/.claude tree (OSError) or a memory file
    # that will not parse (ValueError, which UnicodeDecodeError subclasses) is a
    # reason to skip the offer, not to abort `init`. Anything else is a bug in
    # the importer and must reach the user rather than being swallowed here.
    try:
        from .importer import from_claude_code
        found = from_claude_code()
    except (OSError, ValueError) as exc:
        found = []
        console.print(f'[dim]Could not scan ~/.claude/projects for existing '
                      f'memories ({exc.__class__.__name__}: {exc}) — skipping '
                      f'the import offer.[/dim]')
    if found:
        projects = {m.project for m in found if m.project}
        console.print(f'\nFound [bold]{len(found)}[/bold] existing Claude Code memories '
                      f'across [bold]{len(projects)}[/bold] projects '
                      f'[dim](~/.claude/projects/*/memory)[/dim]')
        do_import = True
        if sys.stdin.isatty():
            do_import = click.confirm('Import them now?', default=True)
        if do_import:
            count, skipped, renamed = _stage_imported(repo, found)
            sha = repo.commit(message=f'onboard: imported {count} Claude Code memories',
                              trigger='import')
            console.print(f'[green]Imported {count} memories[/green]'
                          + (f'  [dim]checkpoint {sha[:8]}[/dim]' if sha else ''))
        else:
            console.print('[dim]Skipped — run [bold]memgit sync[/bold] anytime to import.[/dim]')

    # Measured 2026-11-11: init ended on three more commands to discover, and a
    # newcomer who stopped there had a store no AI tool ever read. The tools
    # are detected here and connected on one answer.
    found_tools = []
    if not no_setup:
        for label, config_path, _patch, detect_path in _all_targets():
            present = (detect_path.exists() if detect_path is not None
                       else config_path.exists() or config_path.parent.exists())
            if present:
                found_tools.append(label)
    connected = False
    if found_tools:
        names = ', '.join(found_tools)
        console.print(f'\nAI tools on this machine: [bold]{names}[/bold]')
        if yes or (sys.stdin.isatty() and click.confirm(
                'Connect memgit to them now?', default=True)):
            ctx.invoke(setup_all, dry_run=False)
            if 'Claude Code' in found_tools:
                try:
                    ctx.invoke(setup_hooks, remove=False, no_recall=False, no_guard=False,
                               no_ctx_recall=False, no_gate=False, dry_run=False)
                except Exception as exc:   # hooks are an improvement, never a blocker
                    console.print(f'[dim]Hooks not installed ({exc.__class__.__name__}: {exc}); '
                                  f'run memgit setup hooks later.[/dim]')
            connected = True

    # The tools init connected count towards the setup trigger, but init shows
    # its own line below, so the tools offer is not repeated in this run.
    _record_setup_tools()
    _SETUP_CONNECTED.clear()
    try:
        from . import count
        count.ask(console)
    except Exception:   # the question is never a reason for init to fail
        pass
    try:
        from .synchint import show_for_event
        offer = show_for_event(repo.path, len(repo.list()), 'init')
    except Exception:
        offer = None
    if connected:
        console.print('\n[green]Ready.[/green] Restart your AI tool; it now starts every '
                      'session with this memory and saves what it learns.')
        console.print('  [bold]memgit resume[/bold]        what your AI will see at session start')
        console.print('  [bold]memgit pack install safe-shipping[/bold]   rules that stop committed '
                      'secrets and force-pushes to main')
    else:
        console.print(f'\n[bold]Next steps[/bold]')
        console.print(f'  1. [bold]memgit setup[/bold]         connect your AI tools')
        console.print(f'  2. [bold]memgit onboard[/bold]       seed memories for a project that has none')
    if offer:
        console.print(f'\n{offer}', soft_wrap=True)
    # Said once, here, and nowhere else: the session digest never asks for anything.
    console.print('\n[dim]memgit is free and open source. If it helps, a star on GitHub helps other '
                  'developers find it: https://github.com/code4161/memgit[/dim]', soft_wrap=True)


# ── add ───────────────────────────────────────────────────────────────────────

@cli.command()
@click.argument('slug')
@click.argument('rule')
@click.option('--type', '-t', 'type_code', default='fb',
              type=click.Choice(['fb', 'us', 'pj', 'rf', 'cn', 'lx', 'co', 'tr']),
              help='fb=feedback us=user pj=project rf=reference cn=convention '
                   'lx=lesson co=core (prefer `memgit core set` for co) '
                   'tr=tracker (live status of one entity; slug <entity>-status)')
@click.option('--why', '-w', default=None, help='Reasoning / why this rule exists')
@click.option('--when', '-W', default=None, help='When / where to apply')
@click.option('--tags', default=None, help='Comma-separated tags')
@click.option('--priority', '-p', default=2, type=click.IntRange(1, 3),
              help='1=low  2=medium  3=critical (always loaded)')
@click.option('--body', '-b', default=None,
              help='Full long-form detail (multi-line ok, or "-" to read stdin)')
@click.option('--project', '-P', default=None,
              help='Project this memory belongs to (default: derived from the '
                   'current directory)')
@click.option('--global', '-g', 'is_global', is_flag=True,
              help='Explicitly global memory — applies in every project '
                   '(mutually exclusive with --project)')
@click.option('--supersedes', default=None,
              help='Comma-separated slugs this memory REPLACES (corrections, '
                   'updated decisions) — superseded memories stop surfacing in '
                   'search/recall/resume')
@click.option('--related', default=None,
              help='Comma-separated slugs of related memories')
def add(slug, rule, type_code, why, when, tags, priority, body, project,
        is_global, supersedes, related):
    """Add or update a mnemonic.

    SLUG  kebab-case identifier (e.g. ig-pipeline-no-fallback)\n
    RULE  the primary fact / rule (quoted if it contains spaces)
    """
    repo = _require_repo()
    tag_list = [t.strip() for t in tags.split(',')] if tags else []
    if body == '-':
        body = sys.stdin.read().strip() or None
    from .markup import check_save_arguments
    problems = check_save_arguments(
        {'slug': slug, 'rule': rule, 'why': why, 'when': when, 'body': body,
         'tags': tag_list})
    if problems:
        err.print('[red]refused: ' + '; '.join(problems) + '. Nothing was '
                  'saved. Wrap markup in backticks to quote it on '
                  'purpose.[/red]')
        sys.exit(1)
    from . import secret_guard
    leaked = secret_guard.find_secrets(
        {'slug': slug, 'rule': rule, 'why': why, 'when': when, 'body': body,
         'tags': tag_list})
    if leaked:
        err.print('[red]refused: the memory contains what looks like a '
                  'credential (' + ', '.join(leaked) + '). Nothing was saved. '
                  'Save where the secret is kept, never its value.[/red]')
        sys.exit(1)
    random_fields = secret_guard.find_random_strings(
        {'rule': rule, 'why': why, 'when': when, 'body': body})
    if random_fields:
        err.print('[yellow]long random-looking text in ' + ', '.join(random_fields)
                  + ': if it is a key or token, remove this memory and save where '
                  'the secret is kept instead.[/yellow]')
    # Same scoping semantics as MCP save_memory: absent → this workspace,
    # --global (or explicit empty string) → deliberately global. Detection
    # failing must never silently produce a global memory — quarantine it
    # under `_unknown` and say so.
    if is_global and project is not None:
        err.print('[red]--global and --project are mutually exclusive[/red]')
        sys.exit(1)
    from .project import UNKNOWN_PROJECT, detect_project
    if is_global:
        project = None
    elif project is None:
        project = detect_project()
        if project is None:
            project = UNKNOWN_PROJECT
            err.print(f'[yellow]project could not be determined — memory '
                      f'quarantined under {UNKNOWN_PROJECT!r} (it will not '
                      f'surface in any project). Pass --project/--global or '
                      f'run from the project directory; relabel later with '
                      f'`memgit doctor --relabel`.[/yellow]')
    elif not project.strip():
        project = None

    from .links import validate_relations
    sup_list, rel_list, warnings = validate_relations(
        slug, supersedes, related, repo.list())
    for w in warnings:
        err.print(f'[yellow]{w}[/yellow]')

    m = Mnemonic(
        type_code=type_code,
        slug=slug,
        timestamp=datetime.now(timezone.utc),
        rule=rule,
        why=why,
        when=when,
        tags=tag_list,
        priority=priority,
        body=body,
        project=project,
        supersedes=sup_list,
        related=rel_list,
    )
    # Same quarantine as MCP save_memory: instruction-shaped text is kept out
    # of high-authority injection until someone confirms it with memgit verify.
    from .sanitize import detect_injection
    hits = detect_injection(rule, body or '')
    if hits:
        m.unverified = True
        err.print('[yellow]saved as unverified: the text looks instruction-shaped ('
                  + ', '.join(hits) + '). Confirm it with memgit verify '
                  + slug + ' if it is a real rule.[/yellow]')
    sha = repo.add(m)
    from rich.markup import escape as _mesc
    sup_note = f'  supersedes {len(sup_list)}' if sup_list else ''
    console.print(f'[green]staged[/green]  {_mesc(m.slug)} {_mesc("[" + sha[:8] + "]")}{sup_note}')


# ── remove ────────────────────────────────────────────────────────────────────

@cli.command()
@click.argument('slug')
def remove(slug):
    """Remove a mnemonic from the index (does not delete history)."""
    repo = _require_repo()
    if repo.remove(slug):
        console.print(f'[yellow]removed[/yellow] {slug}')
    else:
        console.print(f'[dim]not found: {slug}[/dim]')


# ── core ──────────────────────────────────────────────────────────────────────

def _current_project() -> Optional[str]:
    from .project import detect_project
    return detect_project()


def _core_slug(project: Optional[str]) -> str:
    """Globally-unique slug for a project's core guide (the index is store-wide,
    so each project's core needs its own slug)."""
    return f'core-{project}' if project else 'core'


def _team_org_or_exit(project: Optional[str]) -> str:
    """The organisation (host/owner of the git remote) this project belongs to."""
    from .project import org_of, repos_of
    orgs = sorted({o for o in (org_of(r) for r in repos_of(project)) if o})
    if not orgs:
        err.print('[red]a team rule or guide needs a git repository with a remote here[/red] '
                  '(the organisation is the host and owner of that remote, for example '
                  'github.com/acme). Run this inside such a repository.')
        sys.exit(1)
    return orgs[0]


def _team_core_slug(org: str) -> str:
    return 'core-team-' + re.sub(r'[^a-z0-9]+', '-', org.lower()).strip('-')


def _get_core(repo, project: Optional[str]) -> Optional[Mnemonic]:
    m = repo.get(_core_slug(project))
    return m if (m is not None and m.type_code == 'co') else None


@cli.group(invoke_without_command=True)
@click.pass_context
def core(ctx):
    """The per-project core operating guide — an always-injected navigation aid
    (which tools/skills to reach for). Subordinate to the repo's own rules."""
    if ctx.invoked_subcommand is None:
        ctx.invoke(core_show)


@core.command('show')
def core_show():
    """Print the current project's core operating guide."""
    repo = _require_repo()
    project = _current_project()
    m = _get_core(repo, project)
    if m is None:
        console.print(f'[dim]no core guide for project {project or "(global)"} — '
                      'set one with `memgit core set` or `memgit core seed`[/dim]')
        return
    print((m.body or m.rule).rstrip())


@core.command('set')
@click.option('--body', '-b', default=None,
              help='Guide text; omit or pass "-" to read stdin')
@click.option('--rule', '-r', default='core operating guide',
              help='One-line label for the core memory')
@click.option('--team', is_flag=True,
              help="Save it as the team guide: shown in every repository of this "
                   "repository's organisation (host and owner of its git remote), after "
                   "each repository's own guide.")
def core_set(body, rule, team):
    """Create or replace the current project's core operating guide."""
    repo = _require_repo()
    project = _current_project()
    if body is None or body == '-':
        body = sys.stdin.read()
    body = (body or '').strip()
    if not body:
        err.print('[red]empty core guide — nothing saved[/red]')
        sys.exit(1)
    slug, extra = _core_slug(project), None
    if team:
        org = _team_org_or_exit(project)
        slug, extra = _team_core_slug(org), {'SHARE': 'org'}
        if rule == 'core operating guide':
            rule = f'team guide for {org}'
    m = Mnemonic(
        type_code='co', slug=slug,
        timestamp=datetime.now(timezone.utc),
        rule=rule, body=body, project=project, priority=2,
    )
    if extra:
        m.extra = extra
    repo.add(m)
    # Committed at once, like core heal and core edit. A staged guide was
    # refused by cloud sync ("not committed") and skipped by autosync, so the
    # guide never reached another machine (measured 2026-11-12).
    ck = repo.commit(message=f'core: set {m.slug}', trigger='explicit')
    console.print(f'[green]saved core[/green]  {m.slug} '
                  f'({len(body)} chars)' + (f'  [dim]checkpoint {ck[:8]}[/dim]' if ck else ''))


@core.command('seed')
@click.option('--force', is_flag=True, help='Overwrite an existing core guide')
def core_seed(force):
    """Draft a core guide from existing host skills + rules (then edit/curate)."""
    repo = _require_repo()
    project = _current_project()
    if _get_core(repo, project) is not None and not force:
        console.print('[yellow]a core guide already exists[/yellow] — '
                      'edit it (`memgit core edit`) or pass --force to redraft')
        return
    from .delivery import build_seed
    body = build_seed(Path.cwd(), repo=repo, project=project)
    m = Mnemonic(
        type_code='co', slug=_core_slug(project),
        timestamp=datetime.now(timezone.utc),
        rule='core operating guide', body=body, project=project, priority=2,
    )
    repo.add(m)
    ck = repo.commit(message=f'core: seed {m.slug}', trigger='explicit')
    console.print(f'[green]saved core[/green]  {m.slug} ({len(body)} chars)'
                  + (f'  [dim]checkpoint {ck[:8]}[/dim]' if ck else '')
                  + ' — review with `memgit core show`, refine with `memgit core edit`, '
                  'then `memgit core sync`')


@core.command('sync')
@click.option('--host', 'hosts', multiple=True,
              help='Deliver only to these hosts (repeatable); default = detected')
@click.option('--all', 'all_hosts', is_flag=True, help='Deliver to every supported host')
@click.option('--dry-run', is_flag=True, help='Show what would be written')
def core_sync(hosts, all_hosts, dry_run):
    """Write the core guide into each host's memgit-owned rule file (additive)."""
    repo = _require_repo()
    project = _current_project()
    m = _get_core(repo, project)
    if m is None:
        err.print('[red]no core guide for this project[/red] — '
                  'run `memgit core seed` or `memgit core set` first')
        sys.exit(1)
    from .delivery import deliver
    results = deliver(Path.cwd(), m.body or m.rule,
                      hosts=list(hosts) or None, all_hosts=all_hosts, dry_run=dry_run)
    if not results:
        console.print('[dim]no target hosts detected — pass --all or --host <name>[/dim]')
        return
    verb = 'would write' if dry_run else 'wrote'
    for r in results:
        color = {'created': 'green', 'updated': 'green', 'unchanged': 'dim',
                 'over-cap': 'red'}.get(r.action, 'white')
        note = ' (exceeds host size cap — trim the guide)' if r.action == 'over-cap' else ''
        console.print(f'  [{color}]{r.action:9}[/{color}] {r.label:14} '
                      f'{r.path} ({r.bytes}b){note}')
    if not dry_run:
        console.print(f'[green]{verb}[/green] core guide to '
                      f'{sum(1 for r in results if r.action in ("created", "updated"))} host file(s)')


def _project_is_store(repo, project: Optional[str]) -> bool:
    """True when `project` labels a path inside the store root itself.

    Guard for the auto-core path: a hook or sync running with the store as
    its cwd (any generation of the old `cd <store> && memgit sync` template
    still installed) must never create a core guide FOR the store, nor
    deliver rule files INTO it — the store is data, not a workspace.
    """
    if not project:
        return False
    from .project import project_label_from_path
    store_label = project_label_from_path(repo.path.parent)
    return bool(store_label) and (project == store_label
                                  or project.startswith(store_label + '-'))


def _refresh_core(repo, project, redeliver=True) -> bool:
    """Recompute the auto (usage-driven) section of the project's core guide.
    If it changed, checkpoint the new body and refresh already-delivered host
    files. The curated region is never touched. Returns True if it changed."""
    from .delivery import refresh_core_body, deliver
    if _project_is_store(repo, project):
        return False
    m = _get_core(repo, project)
    if m is None:
        return False
    now = datetime.now(timezone.utc)
    new_body = refresh_core_body(m.body or '', repo, project, now)
    if new_body is None:
        return False
    repo.add(Mnemonic(type_code='co', slug=m.slug, timestamp=now,
                      rule=m.rule, body=new_body, project=project, priority=2))
    repo.commit(message=f'core: auto-refresh {m.slug}', trigger='auto')
    if redeliver:
        try:
            deliver(Path.cwd(), new_body, only_existing=True)
        except OSError:
            pass
    return True


#: A project must hold at least this many memories before it is bootstrapped
#: automatically. Below it there is nothing worth navigating, and writing
#: files into a directory someone opened once would be presumptuous.
AUTO_SEED_MIN_MEMORIES = 5


def _auto_seed_core(repo, project) -> bool:
    """Create a project's first core guide, unprompted, once it has earned one.

    THE ADOPTION BUG THIS FIXES. `core seed` and `core sync` were manual, and
    nothing ever called them. So a project that never had a human run them had
    no core guide; `_refresh_core` returns early with no guide to refresh; and
    no rules file was ever delivered to any host. Measured on a live install:
    30 projects had memories, 6 had a core guide. In the other 24, memgit's
    entire presence in Cursor/Codex/Antigravity was an MCP tool description —
    which is exactly the surface the hook design already measured as too weak
    to rely on (6% voluntary engagement vs 100% for injected context).

    The self-improving loop could never start on its own. Now it starts here.

    Conservative by construction:
      * only for a real, detected project (never the store, never `_unknown`)
      * only past AUTO_SEED_MIN_MEMORIES, so scratch directories are skipped
      * host files are delivered project_only, so no `.cursor/` is conjured in
        a repo that has never seen Cursor — the guide still exists as a memory
        and still rides the resume digest regardless
    Returns True when a guide was created.
    """
    from .project import UNKNOWN_PROJECT, project_affinity
    if not project or project == UNKNOWN_PROJECT:
        return False
    if _project_is_store(repo, project):
        return False
    if _get_core(repo, project) is not None:
        return False

    mems = repo.list()
    owned = sum(1 for m in mems
                if m.project and project_affinity(m.project, project) >= 1)
    if owned < AUTO_SEED_MIN_MEMORIES:
        return False

    from .delivery import build_seed, refresh_core_body, deliver
    now = datetime.now(timezone.utc)
    curated = build_seed(Path.cwd(), repo=repo, project=project)
    body = refresh_core_body(curated, repo, project, now) or (curated.rstrip() + '\n')
    repo.add(Mnemonic(type_code='co', slug=_core_slug(project), timestamp=now,
                      rule='core operating guide', body=body,
                      project=project, priority=2))
    repo.commit(message=f'core: auto-seed {_core_slug(project)}', trigger='auto')
    try:
        deliver(Path.cwd(), body, project_only=True)
    except OSError:
        pass
    return True


def _maybe_auto_core(repo) -> None:
    """Best-effort end-of-sync housekeeping, called from `sync` (the Stop
    hook): bootstrap a first core guide if this project has earned one,
    auto-grow an existing one, and sweep month-old session-cache files.
    Silent and never raises — the AI is the operator, so this must just work
    in the background without a human running anything."""
    project = None
    try:
        project = _current_project()
    except Exception:
        pass
    try:
        if not _auto_seed_core(repo, project):
            _refresh_core(repo, project)
    except Exception:
        pass
    try:
        repo.gc_caches()
    except Exception:
        pass
    # Does nothing unless the user ran `memgit backup on FOLDER`.
    try:
        from .backup import maybe_auto_backup
        maybe_auto_backup(repo)
    except Exception:
        pass


@core.command('refresh')
def core_refresh():
    """Recompute the usage-driven section of the core guide now."""
    repo = _require_repo()
    changed = _refresh_core(repo, _current_project())
    console.print('[green]core refreshed[/green]' if changed
                  else '[dim]core already current[/dim]')


@core.command('heal')
@click.option('--reset-usage', is_flag=True,
              help='Also wipe the usage ledger (use if the signal looks corrupted)')
def core_heal(reset_usage):
    """Self-heal a core guide that feels off — rebuild the curated base from a
    fresh skill/rules seed, recompute the usage section, and re-deliver to hosts.
    The AI runs this when the guide looks stale, wrong, or bloated."""
    repo = _require_repo()
    project = _current_project()
    from .delivery import build_seed, refresh_core_body, deliver
    from .usage import reset_usage as _reset
    if reset_usage:
        _reset(repo)
    now = datetime.now(timezone.utc)
    curated = build_seed(Path.cwd(), repo=repo, project=project)
    body = refresh_core_body(curated, repo, project, now) or (curated.rstrip() + '\n')
    repo.add(Mnemonic(type_code='co', slug=_core_slug(project), timestamp=now,
                      rule='core operating guide', body=body,
                      project=project, priority=2))
    repo.commit(message=f'core: heal {_core_slug(project)}', trigger='explicit')
    results = deliver(Path.cwd(), body, only_existing=True)
    rewritten = sum(1 for r in results if r.action in ('created', 'updated'))
    console.print(f'[green]healed[/green] core guide (rebuilt {len(body)} chars, '
                  f'refreshed {rewritten} host file(s))')


@core.command('edit')
def core_edit():
    """Open the current project's core guide in $EDITOR."""
    repo = _require_repo()
    project = _current_project()
    existing = _get_core(repo, project)
    current = (existing.body if existing else '') or ''
    edited = click.edit(current)
    if edited is None:
        console.print('[dim]no changes[/dim]')
        return
    edited = edited.strip()
    if not edited:
        console.print('[dim]empty — not saved[/dim]')
        return
    m = Mnemonic(
        type_code='co', slug=_core_slug(project),
        timestamp=datetime.now(timezone.utc),
        rule=(existing.rule if existing else 'core operating guide'),
        body=edited, project=project, priority=2,
    )
    sha = repo.add(m)
    console.print(f'[green]staged core[/green]  {m.slug} [{sha[:8]}]')


# ── commit ────────────────────────────────────────────────────────────────────

@cli.command()
@click.option('--message', '-m', default=None, help='Checkpoint message')
def commit(message):
    """Create a checkpoint of the current memory state."""
    repo = _require_repo()
    sha = repo.commit(message=message)
    if sha is None:
        console.print('[dim]Nothing to commit — memory state unchanged.[/dim]')
    else:
        console.print(f'[green]checkpoint[/green] {sha[:8]}')
        ck = repo.store.read_checkpoint(sha)
        console.print(f'    {ck.message}')


# ── status ────────────────────────────────────────────────────────────────────

@cli.command()
def status():
    """Show current repository status."""
    repo = _require_repo()
    thread = repo.current_thread()
    head = repo.head_sha()

    console.print(f'Thread: [cyan]{thread}[/cyan]')
    if head:
        console.print(f'HEAD:   [yellow]{head[:8]}[/yellow]')
        ck = repo.store.read_checkpoint(head)
        console.print(f'        {ck.message}')
    else:
        console.print('HEAD:   [dim]none[/dim]')

    # Staged vs committed
    index = repo.get_index()
    if head:
        ms = repo.store.read_mindstate(
            repo.store.read_checkpoint(head).mindstate_sha
        )
        committed = {e.slug: e.mnem_sha for e in ms.entries}
    else:
        committed = {}

    new_slugs = [s for s in index if s not in committed]
    updated = [s for s in index if s in committed and index[s] != committed[s]]
    removed = [s for s in committed if s not in index]

    if new_slugs or updated or removed:
        console.print('\n[bold]Staged changes (not yet committed):[/bold]')
        for s in new_slugs:
            console.print(f'  [green]new[/green]      {s}')
        for s in updated:
            console.print(f'  [yellow]updated[/yellow]  {s}')
        for s in removed:
            console.print(f'  [red]removed[/red]  {s}')
        console.print('\n[dim]  (run "memgit commit" to checkpoint)[/dim]')
    else:
        total = len(index)
        console.print(f'\n[dim]Clean — {total} mnemonic{"s" if total != 1 else ""} committed[/dim]')

    hint = repo.maintenance_hint()
    if hint:
        console.print(f'[yellow]maintenance:[/yellow] {hint}')


# ── resume ────────────────────────────────────────────────────────────────────

@cli.command()
@click.option('--checkpoints', '-n', default=5, help='Recent checkpoints to include')
@click.option('--recent', '-r', default=10, help='Recently updated memories to include')
@click.option('--plain', is_flag=True, help='Plain text (for hooks / piping into an AI context)')
@click.option('--json', 'fmt_json', is_flag=True, help='JSON output')
@click.option('--project', '-P', default=None,
              help='Prefer this project\'s memories in the digest '
                   '(default: derived from the current directory)')
def resume(checkpoints, recent, plain, fmt_json, project):
    """Show where you left off — the session-start primer.

    Prints the last checkpoints, staged work in flight, recently updated
    memories, and critical rules. Designed to orient an AI agent (or you)
    at the start of a session. Wire it into Claude Code automatically with
    `memgit setup hooks`. Runs project-aware: the recent-memories section
    leads with the project you are standing in.
    """
    import json as _j
    from .project import detect_project
    repo = _require_repo()
    # Session start is when another machine's memories should arrive. The pull
    # runs detached and the digest waits a bounded moment for it (3 s unless
    # MEMGIT_AUTOSYNC_WAIT says otherwise), so a quick network puts them in
    # this digest and a slow one never holds it up.
    try:
        from .cloud.auto import fetch_for_session
        fetch_for_session(repo.path)
    except Exception:
        pass
    if project is None:
        project = detect_project()
    ctx = repo.resume_context(checkpoints=checkpoints, recent=recent, project=project)
    try:
        from .mcp_server import _record_resume_served
        _record_resume_served(repo, ctx)
    except Exception:
        pass

    # Core-guide dedup: if this host already loads the guide from an always-on
    # rules file it delivered (e.g. .claude/rules/memgit.md), don't re-inject
    # the same body into the digest — the session would pay for it twice.
    if ctx.get('core_memories'):
        try:
            from .delivery import delivered_core_files
            delivered = delivered_core_files(Path.cwd())
            if delivered:
                ctx['core_delivered'] = str(delivered[0])
        except Exception:
            pass  # detection is best-effort; never break the session-start digest

    if fmt_json:
        print(_j.dumps(ctx, indent=2, default=str))
        return

    hint = _sync_hint_for(repo, ctx)

    if plain:
        text = _format_resume_plain(ctx)
        print(text)
        _sync_hint_shown(repo, hint, text)
        # Metrics: the session-start digest is the biggest recurring spend —
        # record its measured token cost (this is the hook path).
        try:
            from .metrics import record_injection
            from .tokens import count_tokens
            record_injection(repo, 'digest', count_tokens(text))
        except Exception:
            pass
        return

    console.print(f'\n[bold cyan]memgit resume[/bold cyan] — thread [cyan]{ctx["thread"]}[/cyan] '
                  f'@ [yellow]{ctx["head"] or "none"}[/yellow]  '
                  f'[dim]({ctx["checkpoint_count"]} checkpoints, {ctx["total_memories"]} memories)[/dim]\n')

    st = ctx['staged']
    if st['new'] or st['updated'] or st['removed']:
        console.print('[bold]Work in flight (staged, not committed):[/bold]')
        for s in st['new']:
            console.print(f'  [green]new[/green]      {s}')
        for s in st['updated']:
            console.print(f'  [yellow]updated[/yellow]  {s}')
        for s in st['removed']:
            console.print(f'  [red]removed[/red]  {s}')
        console.print()

    if ctx.get('tracker_memories'):
        console.print('[bold]Status board (live entity state):[/bold]')
        for m in ctx['tracker_memories']:
            ts = m['timestamp'].strftime('%m-%d')
            age = _tracker_age_days(m['timestamp'])
            stale = f' [yellow]⚠ {age}d[/yellow]' if age >= STATUS_STALE_DAYS else ''
            rule = m['rule'][:80] + '..' if len(m['rule']) > 80 else m['rule']
            console.print(f'  [red]●[/red] [cyan]{m["slug"]}[/cyan] [dim](upd {ts}){stale}[/dim] {rule}')
        console.print()

    console.print('[bold]Last checkpoints:[/bold]')
    for ck in ctx['checkpoints']:
        ts = ck['timestamp'].strftime('%Y-%m-%d %H:%M')
        delta = f"+{ck['added']} ~{ck['modified']} -{ck['removed']}"
        console.print(f'  [yellow]{ck["sha"]}[/yellow]  {ts}  {ck["message"]}  [dim]{delta} · {ck["author"]}[/dim]')

    if ctx['recent_memories']:
        console.print('\n[bold]Recently updated memories:[/bold]')
        for m in ctx['recent_memories']:
            ts = m['timestamp'].strftime('%m-%d')
            rule = m['rule'][:80] + '..' if len(m['rule']) > 80 else m['rule']
            console.print(f'  [cyan]{m["slug"]}[/cyan] [dim][{m["type"]} {ts}][/dim] {rule}')

    if ctx['critical_memories']:
        console.print('\n[bold red]Critical rules (always apply):[/bold red]')
        for m in ctx['critical_memories']:
            console.print(f'  [red]![/red] [cyan]{m["slug"]}[/cyan]  {m["rule"]}')
    if ctx.get('entity_index'):
        idx = ' · '.join(f'{tag} ({n})' for tag, n in ctx['entity_index'])
        console.print(f'\n[bold]Memory index:[/bold] {idx}  '
                      f'[dim](memgit search "<topic>")[/dim]')
    if ctx.get('maintenance'):
        console.print(f'\n[yellow]maintenance:[/yellow] {ctx["maintenance"]}')
    if ctx.get('durability'):
        console.print(f'\n[red]durability:[/red] {ctx["durability"]}')
    if ctx.get('sync_hint'):
        console.print(f'\n[dim]{ctx["sync_hint"]}[/dim]', soft_wrap=True)
        _sync_hint_shown(repo, hint, ctx['sync_hint'])
    console.print()


def _sync_hint_for(repo, ctx: dict):
    """Put the memgit cloud offer, if one is due, into the digest context.

    Decided from local state only (see memgit/synchint.py). Returns the
    (key, line) pair so the caller can mark it shown once it is printed.
    """
    try:
        from .synchint import pending
        hint = pending(repo.path, int(ctx.get('total_memories') or 0))
    except Exception:
        hint = None
    if hint:
        ctx['sync_hint'] = hint[1]
    return hint


def _sync_hint_shown(repo, hint, text: str) -> None:
    """Mark the hint shown only when its line survived into what was printed:
    a digest cut at its budget must not use up the one showing."""
    if hint and hint[1] in text:
        try:
            from .synchint import mark_shown
            mark_shown(repo.path, hint[0])
        except Exception:
            pass


def _sync_hint_after(repo, event: str, to_stderr: bool = False) -> None:
    """After an export or a backup: the offer, once, in that command's output.
    Export writes the memory to stdout, so its hint goes to stderr and a pipe
    receives exactly what it did before."""
    try:
        from .synchint import show_for_event
        line = show_for_event(repo.path, len(repo.list()), event)
    except Exception:
        line = None
    if line:
        (err if to_stderr else console).print(f'[dim]{line}[/dim]', soft_wrap=True)


#: Size at which Claude Code stops inlining hook output: above it the digest
#: is saved to a file and the model sees a ~2 KB preview, so everything past
#: the preview (status board, critical rules, index) never reaches context.
#: Measured 2026-10-23: an 11,297-character digest was persisted, not inlined.
HOST_INLINE_LIMIT_CHARS = 10_000
#: Hard budget for the injected resume digest, with headroom under the host
#: limit. Measured in UTF-16 code units, the way a JavaScript host counts
#: string length (an emoji is two). Paid at the start of EVERY session.
RESUME_BUDGET_CHARS = 9_000

#: A status-board tracker not re-saved in this many days is flagged as possibly
#: stale — trackers are only as fresh as their last write, so an old one may
#: lag the files it describes.
STATUS_STALE_DAYS = 14


def _tracker_age_days(ts) -> int:
    """Whole days since a tracker was last updated (tz-safe)."""
    now = datetime.now(ts.tzinfo) if getattr(ts, 'tzinfo', None) else datetime.now()
    return max(0, (now - ts).days)


def _host_len(text: str) -> int:
    """Length as a JavaScript host counts it (UTF-16 code units)."""
    return len(text.encode('utf-16-le')) // 2


def _strip_auto_block(body: str) -> str:
    """A core-guide body without its usage-ranked pointer block."""
    from .delivery import AUTO_START, AUTO_END
    if AUTO_START not in body:
        return body
    head, _, rest = body.partition(AUTO_START)
    _, _, tail = rest.partition(AUTO_END)
    return (head.rstrip() + '\n(auto pointers cut to fit the session-start '
            'budget — memgit core show has them)\n' + tail.lstrip()).rstrip()


def _format_resume_plain(ctx: dict, budget: int = None) -> str:
    """Plain-text resume digest — injected into AI context by the SessionStart
    hook, never longer than RESUME_BUDGET_CHARS.

    The budget is a guarantee, not a target: a digest over the host's inline
    limit is saved to a file and almost none of it is read, which is worse
    than any trim. Sections trim in a fixed order, re-rendering after each
    cut: recent memories, checkpoints, index and rule text first; then the
    status board and critical list shrink; then the core guide loses its
    auto-pointer block; and only as a last resort is the core guide body cut,
    with a pointer to the full text.
    """
    budget = budget or RESUME_BUDGET_CHARS
    text = _render_resume_plain(ctx)
    if _host_len(text) <= budget:
        return text
    ctx = dict(ctx)  # never mutate the caller's context

    def _core_no_auto(c):
        c['core_memories'] = [dict(m, body=_strip_auto_block(m.get('body') or ''))
                              for m in c.get('core_memories') or []]

    trims = (
        lambda c: c.update(recent_memories=c.get('recent_memories', [])[:5]),
        lambda c: c.update(checkpoints=c.get('checkpoints', [])[:3]),
        lambda c: c.update(_crit_clip=160),
        lambda c: c.update(entity_index=c.get('entity_index', [])[:5]),
        lambda c: c.update(recent_memories=c.get('recent_memories', [])[:3]),
        lambda c: c.update(_tracker_clip=100, _crit_clip=130),
        lambda c: c.update(_crit_max=12),
        _core_no_auto,
        lambda c: c.update(tracker_memories=c.get('tracker_memories', [])[:5],
                           recent_memories=[], checkpoints=c.get('checkpoints', [])[:1]),
        lambda c: c.update(_crit_max=8, _crit_clip=110, entity_index=[]),
    )
    for trim in trims:
        trim(ctx)
        text = _render_resume_plain(ctx)
        if _host_len(text) <= budget:
            return text

    # Last resort: cut the core guide body to what is left, with a pointer.
    over = _host_len(text) - budget
    cores = ctx.get('core_memories') or []
    if cores and not ctx.get('core_delivered'):
        note = '\n…(core guide cut to fit; full text: memgit core show)'
        total = sum(len(m.get('body') or '') for m in cores)
        keep = max(0, total - over - len(note) * len(cores) - 50)
        cut = []
        for m in cores:
            body = m.get('body') or ''
            share = int(keep * len(body) / total) if total else 0
            cut.append(dict(m, body=(body[:share].rstrip() + note) if share < len(body) else body))
        ctx['core_memories'] = cut
        text = _render_resume_plain(ctx)
    if _host_len(text) > budget:
        tail = '\n…(digest cut at the session-start budget)'
        while _host_len(text) + _host_len(tail) > budget and text:
            text = text[:max(0, len(text) - (_host_len(text) + _host_len(tail) - budget) - 1)]
        text += tail
    return text


def _render_resume_plain(ctx: dict) -> str:
    """Render the resume digest from a (possibly trimmed) context dict.

    Deliberately bounded (~300-600 tokens on a typical store): rules are
    truncated and the critical list is capped, because this text is paid for
    at the start of EVERY session. Full text is one get_memory call away.
    """
    def clip(text: str, n: int = 200) -> str:
        return text if len(text) <= n else text[:n - 1] + '…'

    crit_clip = int(ctx.get('_crit_clip', 200))
    crit_max = int(ctx.get('_crit_max', 20))
    tracker_clip = int(ctx.get('_tracker_clip', 160))

    proj = f' · project {ctx["project"]}' if ctx.get('project') else ''
    lines = [
        f'# memgit resume — thread {ctx["thread"]} @ {ctx["head"] or "none"} '
        f'({ctx["checkpoint_count"]} checkpoints, {ctx["total_memories"]} memories{proj})',
    ]
    # Core operating guide first: a per-project navigation aid rendered in FULL
    # (body, not the clipped rule) so the host knows which tools/skills to use
    # up front. Explicitly subordinate — the repo's own rules win on conflict.
    if ctx.get('core_memories'):
        lines.append('')
        lines.append('## Core operating guide — always apply')
        if ctx.get('core_delivered'):
            # Host already loads the guide from its own always-on rules file —
            # point at it instead of paying for the whole body a second time.
            lines.append(
                "(Loaded in full from this host's rules file "
                f'{ctx["core_delivered"]} — not duplicated here. If it '
                "conflicts with the repo's own CLAUDE.md / AGENTS.md / rules, "
                'THOSE win — not policy.)')
        else:
            lines.append('(memgit-managed navigation aid. If this conflicts with the '
                         "repo's own CLAUDE.md / AGENTS.md / rules, THOSE win — not policy.)")
            for m in ctx['core_memories']:
                body = (m.get('body') or m['rule']).rstrip()
                lines.append('')
                if m.get('team'):
                    lines.append(f'(Team guide {m["slug"]}, shared by your organisation.)')
                lines.append(body)
    # Critical rules right after the guide, before the status board: a host
    # that previews only the head of the digest must still see the rules,
    # ranked (see Repository.resume_context) so the cut keeps the ones most
    # likely to be broken.
    if ctx.get('critical_memories'):
        lines.append('')
        lines.append('## Critical rules — always apply')
        crit = ctx['critical_memories']
        for m in crit[:crit_max]:
            lines.append(f'- {m["slug"]}: {clip(m["rule"], crit_clip)}')
        if len(crit) > crit_max:
            lines.append(f'- …and {len(crit) - crit_max} more — run list_memories '
                         'with min_priority=3')
    # Status board: live entity state. Rendered right after the rules because
    # orientation ("what is the CURRENT state of things") is worth more than
    # history. The freshness stamp is what tells the model to trust or
    # re-verify a line.
    if ctx.get('tracker_memories'):
        lines.append('')
        lines.append('## Status board — live entity state '
                     '(memgit-tracked; re-verify a line against the files if it '
                     'looks stale)')
        for m in ctx['tracker_memories']:
            stamp = m['timestamp'].strftime('%m-%d')
            age = _tracker_age_days(m['timestamp'])
            stale = f' ⚠ {age}d old' if age >= STATUS_STALE_DAYS else ''
            lines.append(f'- {m["slug"]} (upd {stamp}{stale}): {clip(m["rule"], tracker_clip)}')
        lines.append('(State changed? Update the tracker: save_memory with the '
                     'same slug. ⚠ = not updated recently, may lag the files.)')
    st = ctx['staged']
    if st['new'] or st['updated'] or st['removed']:
        lines.append('')
        lines.append('## Work in flight (staged, not committed)')
        for s in st['new']:
            lines.append(f'- new: {s}')
        for s in st['updated']:
            lines.append(f'- updated: {s}')
        for s in st['removed']:
            lines.append(f'- removed: {s}')
    if ctx['checkpoints']:
        lines.append('')
        lines.append('## Last checkpoints (newest first)')
        for ck in ctx['checkpoints']:
            ts = ck['timestamp'].strftime('%Y-%m-%d %H:%M')
            lines.append(f'- {ck["sha"]} {ts} [{ck["author"]}] {clip(ck["message"], 160)}')
    if ctx['recent_memories']:
        lines.append('')
        lines.append('## Recently updated memories')
        for m in ctx['recent_memories']:
            ts = m['timestamp'].strftime('%Y-%m-%d')
            # flag memories from OTHER projects so the agent doesn't conflate them
            other = (f' [{m["project"]}]'
                     if m.get('project') and m['project'] != ctx.get('project') else '')
            unv = ' ⚠unverified' if m.get('unverified') else ''
            lines.append(f'- {m["slug"]} ({m["type"]}, {ts}){other}{unv}: {clip(m["rule"], 160)}')
    if ctx.get('maintenance'):
        lines.append('')
        lines.append(f'## Maintenance needed\n- {ctx["maintenance"]}')
    # Durability is separate from maintenance and never trimmed: a store with
    # no copy anywhere is one disk failure from total loss, and the operator
    # who has to act on it is the agent reading this digest.
    if ctx.get('durability'):
        lines.append('')
        lines.append(f'## Durability\n- {ctx["durability"]}')
    if ctx.get('cloud_sync'):
        lines.append('')
        lines.append(f'## Cloud sync is failing\n- {ctx["cloud_sync"]}')
    if ctx.get('project_is_new'):
        lines.append('')
        others = ctx.get('other_projects') or []
        if others:
            listed = ', '.join(f'{p} ({n})' for p, n in others)
            lines.append(
                f'## No memories under this label yet ({ctx["project"]})\n'
                f'- This store holds memories under other labels: {listed}. If one of '
                'them is this project (the same repository checked out at another path, '
                'on another machine, or by a teammate), search it with '
                'search_memories(project="<label>") and set MEMGIT_PROJECT=<label> for '
                'this workspace; do not re-create those memories. If none is, bootstrap '
                'this project once with `memgit onboard`.'
            )
        else:
            lines.append(
                f'## This project has no memories yet ({ctx["project"]})\n'
                '- memgit was adopted mid-project: nothing above is specific to this '
                'workspace. Bootstrap it once — run `memgit onboard` for a repo '
                'digest + seeding brief, then save 10-20 durable facts '
                '(purpose, architecture, conventions, state, gotchas) via save_memory.'
            )
    if ctx.get('core_missing'):
        lines.append('')
        lines.append(
            '(No core operating guide for this project yet — seed it once: '
            '`memgit core seed`, review with `memgit core show`, then '
            '`memgit core sync` to deliver it to every AI tool.)'
        )
    # Entity index LAST: recency position is where a model decides its next
    # action, and this section exists purely to convert reading into querying.
    if ctx.get('entity_index'):
        lines.append('')
        lines.append('## Memory index — depth beyond this digest')
        lines.append('- ' + ' · '.join(f'{tag} ({n})'
                                       for tag, n in ctx['entity_index']))
        lines.append('(each is one call away: search_memories("<topic>", top_k=10))')
    lines.append('')
    lines.append('(This digest is a teaser, not the memory. The status board is the '
                 'tracked entity state — trust a fresh line, but re-verify any ⚠ '
                 'stale one against the files; check work-in-flight and the last '
                 'checkpoints before assuming state. Anything deeper: '
                 'search_memories("<topic from the index above>").)')
    # The memgit cloud offer, shown at most once per trigger and only while
    # the store is not connected to memgit cloud (memgit/synchint.py).
    if ctx.get('sync_hint'):
        lines.append('')
        lines.append(ctx['sync_hint'])
    return '\n'.join(lines)


# ── hook handlers (invoked by AI-tool hosts, not humans) ─────────────────────

@cli.group(name='hook')
def hook():
    """Hook handlers for AI-tool hosts (installed by `memgit setup hooks`)."""


@hook.command('prompt-recall')
def hook_prompt_recall():
    """UserPromptSubmit: inject memories relevant to the prompt (stdin JSON)."""
    from .hooks import prompt_recall
    sys.exit(prompt_recall())


@hook.command('stop-guard')
def hook_stop_guard():
    """Stop: nudge once if a substantive session saved nothing (stdin JSON)."""
    from .hooks import stop_guard
    sys.exit(stop_guard())


@hook.command('action-gate')
def hook_action_gate():
    """PreToolUse: refuse or annotate calls governed by a rule's triggers (stdin JSON)."""
    from .hooks import action_gate
    sys.exit(action_gate())


@cli.command('allow')
@click.argument('slug')
@click.option('--minutes', '-m', default=15, show_default=True,
              help='How long the override lasts (max 120)')
def allow_cmd(slug, minutes):
    """Let calls governed by SLUG's triggers through for a short window.

    For when the user has explicitly asked for an action a saved rule would
    refuse. The override is logged, and the session's Stop check counts it as
    a decision rather than a violation.
    """
    from .gate import allow
    repo = _require_repo()
    if repo.get(slug) is None:
        err.print(f'[red]no memory with slug {slug!r}[/red]')
        sys.exit(1)
    until = allow(repo, slug, minutes)
    console.print(f'[yellow]allowed[/yellow] calls governed by [cyan]{slug}[/cyan] '
                  f'until {until.strftime("%H:%M:%S")} UTC')


@hook.command('context-recall')
def hook_context_recall():
    """PostToolUse: hint when memories exist about the file being read (stdin JSON)."""
    from .hooks import context_recall
    sys.exit(context_recall())


# ── onboard ───────────────────────────────────────────────────────────────────

ONBOARD_BRIEF = """\
# memgit onboard — bootstrap memory for {project}

This project has {count} memories in memgit{count_note}. A memory store that
starts empty mid-project is useless until it is seeded — do that now, once,
and every future session (in any AI tool) starts oriented.
{digest_section}
## Instructions for the AI operator

Extract 10–20 DURABLE facts about this project and save each one as a memory
(via the memgit MCP `save_memory` tool, or `memgit add` in a shell).
{reading_plan}

## What to save (one memory each, not a dump)

- `pj` project: what this project IS, its goal, its current state / active work
- `cn` convention: code style, naming, architecture rules an AI must follow
- `rf` reference: key entry points, dashboards, external services, URLs
- `fb` feedback: known constraints ("never touch X", "Y is production")
- `lx` lesson: past incidents or gotchas documented in the repo
- `tr` tracker: LIVE status of each in-flight entity (a deploy, a migration,
  a draft) — slug `<entity>-status`; update it by re-saving the same slug.
  memgit is the authority for this status; files may lag.

Rules for good memories: one fact per memory; kebab-case slug; a one-line
`rule` stating the fact; details in `body`; set `project` to "{project}";
priority 3 ONLY for always-apply safety rules; tag with real topics.

## Finish

Checkpoint the seed set so it is versioned from day one:

    memgit commit -m "onboard: {project}"

Then verify: `memgit search "<something about this project>"` should hit.
"""

_READING_PLAN_WITH_DIGEST = """\
The repo digest above was extracted deterministically from git and the
filesystem — treat it as ground truth and do NOT re-derive it. On a large
repo, do NOT crawl the tree. Work only from:

1. The "Read these first" files listed in the digest — purpose, architecture, setup
2. The manifests listed — stack, entry points, scripts, dependencies
3. The recent commit subjects + hot areas — what is being worked on RIGHT NOW
   (turn these into the "current state / active work" memory)
4. Config/env samples and CI files if present — deploy targets, environments, gates"""

_READING_PLAN_GENERIC = """\
Read, in this order, whatever exists:

1. README / CLAUDE.md / CONTRIBUTING / docs/ — purpose, architecture, setup
2. Package manifests (package.json, pyproject.toml, go.mod, …) — stack, entry points, scripts
3. `git log --oneline -30` and recent PRs — what is being worked on RIGHT NOW
4. Config/env samples, CI files — deploy targets, environments, gates
5. The code layout itself — modules, boundaries, naming conventions"""


@cli.command()
@click.option('--project', '-P', default=None,
              help='Project label (default: derived from the current directory)')
@click.option('--path', 'proj_path', default='.', type=click.Path(exists=True),
              help='Project directory to onboard (default: cwd)')
@click.option('--json', 'fmt_json', is_flag=True, help='Emit the raw repo digest as JSON')
def onboard(project, proj_path, fmt_json):
    """Print the bootstrap brief for adopting memgit on an existing project.

    memgit only knows what has been saved — a project adopted midway starts
    with zero context. This mines the repo's git history and filesystem
    (bounded and read-only, fast even on huge repos) into a factual digest,
    then prints a step-by-step brief for an AI agent (or you) to seed the
    store from it. Paste it into your AI session, or run
    `memgit onboard | pbcopy`.
    """
    from .gitdigest import build_digest, format_digest
    from .importer import project_label_from_path

    repo = _require_repo()
    target = Path(proj_path)
    label = project or project_label_from_path(target) or target.resolve().name

    digest = build_digest(target)
    if fmt_json:
        import json as _j
        digest['project'] = label
        print(_j.dumps(digest, indent=2))
        return

    count = sum(1 for m in repo.list() if m.project == label)
    count_note = '' if count else ' — it is a blank slate for this project'

    rendered = format_digest(digest)
    if rendered:
        digest_section = ('\n## Repo digest (auto-extracted — trust it, don\'t re-derive)\n\n'
                          f'{rendered}\n')
        reading_plan = _READING_PLAN_WITH_DIGEST
    else:
        digest_section = ''
        reading_plan = _READING_PLAN_GENERIC

    print(ONBOARD_BRIEF.format(project=label, count=count, count_note=count_note,
                               digest_section=digest_section, reading_plan=reading_plan))


# ── log ───────────────────────────────────────────────────────────────────────

@cli.command()
@click.option('--limit', '-n', default=10, help='Max checkpoints to show')
@click.option('--skip', default=0, help='Skip the newest N checkpoints (pagination)')
@click.option('--oneline', is_flag=True, help='Compact one-line format')
def log(limit, skip, oneline):
    """Show checkpoint history."""
    repo = _require_repo()
    checkpoints = repo.log(limit=limit, skip=skip)
    if not checkpoints:
        console.print('[dim]No checkpoints yet.[/dim]')
        return

    for ck in checkpoints:
        sha_s = ck.sha[:8] if ck.sha else '????????'
        ts = ck.timestamp.strftime('%Y-%m-%d %H:%M')

        if oneline:
            console.print(f'[yellow]{sha_s}[/yellow]  {ts}  {ck.message}')
        else:
            console.print(f'\n[yellow]checkpoint {sha_s}[/yellow]')
            console.print(f'  Date:    {ts}')
            console.print(f'  Trigger: {ck.trigger}')
            console.print(f'  Author:  {ck.author}')
            console.print(f'  Message: {ck.message}')
            if ck.diff_summary:
                d = ck.diff_summary
                parts = []
                if d.added:
                    parts.append(f'[green]+{len(d.added)}[/green]')
                if d.modified:
                    parts.append(f'[yellow]~{len(d.modified)}[/yellow]')
                if d.removed:
                    parts.append(f'[red]-{len(d.removed)}[/red]')
                if parts:
                    console.print(f'  Changes: {" ".join(parts)}')


# ── diff ──────────────────────────────────────────────────────────────────────

@cli.command()
@click.argument('sha1', required=False)
@click.argument('sha2', required=False)
@click.option('--full', is_flag=True, help='Show rule text for changed mnemonics')
def diff(sha1, sha2, full):
    """Show diff between two checkpoints (default: HEAD^ vs HEAD)."""
    repo = _require_repo()

    if full:
        changes = repo.diff_full(sha1, sha2)
        for slug, status, old_m, new_m in changes:
            if status == 'unchanged':
                continue
            color = {'added': 'green', 'removed': 'red', 'modified': 'yellow'}[status]
            marker = {'added': '+', 'removed': '-', 'modified': '~'}[status]
            console.print(f'[{color}]{marker} {slug}[/{color}]')
            if status in ('added', 'modified') and new_m:
                console.print(f'  [dim]RULE:[/dim] {new_m.rule}')
            if status == 'modified' and old_m:
                console.print(f'  [dim]WAS:[/dim]  {old_m.rule}')
    else:
        d = repo.diff(sha1, sha2)
        for s in d.added:
            console.print(f'[green]+ {s}[/green]')
        for s in d.modified:
            console.print(f'[yellow]~ {s}[/yellow]')
        for s in d.removed:
            console.print(f'[red]- {s}[/red]')
        if not d.added and not d.modified and not d.removed:
            console.print('[dim]No changes[/dim]')


# ── rollback ──────────────────────────────────────────────────────────────────

@cli.command()
@click.argument('ref')
@click.option('--dry-run', is_flag=True, help='Preview changes without applying')
@click.option('--yes', '-y', is_flag=True, help='Skip confirmation prompt')
def rollback(ref, dry_run, yes):
    """Restore memory state to a checkpoint (HEAD~N or SHA).

    Creates a new checkpoint matching the target state — history is
    preserved, nothing is deleted. Examples:

    \b
      memgit rollback HEAD~2
      memgit rollback a1d9f3c
      memgit rollback HEAD~1 --dry-run
    """
    repo = _require_repo()

    try:
        _, d = repo.rollback(ref, dry_run=True)
    except ValueError:
        err.print(f'[red]Cannot resolve ref:[/red] {ref}')
        sys.exit(1)

    for s in d.added:
        console.print(f'[green]+ {s}[/green]  [dim](restored)[/dim]')
    for s in d.modified:
        console.print(f'[yellow]~ {s}[/yellow]  [dim](reverted to older version)[/dim]')
    for s in d.removed:
        console.print(f'[red]- {s}[/red]')

    if not d.added and not d.modified and not d.removed:
        console.print('[dim]Already at that state — nothing to roll back.[/dim]')
        return
    if dry_run:
        console.print('[dim]Dry run — no changes applied.[/dim]')
        return
    if not yes and not click.confirm('Confirm rollback?'):
        console.print('[dim]Aborted.[/dim]')
        return

    new_sha, _ = repo.rollback(ref)
    console.print(f'[green]Rolled back[/green] → new checkpoint [cyan]{(new_sha or "")[:8]}[/cyan]')


# ── show ──────────────────────────────────────────────────────────────────────

@cli.command()
@click.argument('slug')
@click.option('--toon', is_flag=True, help='Show raw TOON format')
@click.option('--markdown', 'fmt_markdown', is_flag=True, help='Show Claude Code markdown format')
def show(slug, toon, fmt_markdown):
    """Show a mnemonic."""
    repo = _require_repo()
    m = repo.get(slug)
    if m is None:
        err.print(f'[red]No mnemonic: {slug}[/red]')
        sys.exit(1)

    if fmt_markdown:
        print(mnemonic_to_markdown(m))
    elif toon:
        print(serialize_mnemonic(m))
    else:
        # User content and shas go through markup escaping — `[pj]`,
        # `[[wikilinks]]`, or a sha like [fadc1234] would otherwise be
        # eaten as rich tags and silently altered on screen.
        from rich.markup import escape as _mesc
        sha_s = m.sha[:8] if m.sha else '?'
        p_label = {1: 'low', 2: 'medium', 3: '[bold red]CRITICAL[/bold red]'}[m.priority]
        proj = f'  project={_mesc(m.project)}' if m.project else ''
        console.print(f'[bold cyan]{_mesc(m.slug)}[/bold cyan]  {_mesc("[" + m.type_code + "]")}  '
                      f'priority={p_label}{proj}  sha={_mesc(sha_s)}')
        console.print(f'')
        console.print(f'[bold]RULE[/bold] {_mesc(m.rule)}')
        if m.why:
            console.print(f'[bold]WHY[/bold]  {_mesc(m.why)}')
        if m.when:
            console.print(f'[bold]WHEN[/bold] {_mesc(m.when)}')
        if m.desc:
            console.print(f'[bold]DESC[/bold] {_mesc(m.desc)}')
        if m.body:
            console.print(f'\n[bold]BODY[/bold]')
            console.print(m.body, markup=False)
        if m.who:
            console.print(f'[bold]WHO[/bold]  {_mesc(m.who)}')
        if m.where:
            console.print(f'[bold]WHERE[/bold] {_mesc(m.where)}')
        if m.inc:
            console.print(f'[bold]INC[/bold]  {_mesc(m.inc)}')
        if m.cost:
            console.print(f'[bold]COST[/bold] {_mesc(m.cost)}')
        if m.tags:
            console.print(f'[dim]Tags: {_mesc(", ".join(m.tags))}[/dim]')
        if m.related:
            console.print(f'[dim]Related: {_mesc(", ".join(m.related))}[/dim]')
        if m.supersedes:
            console.print(f'[dim]Supersedes: {_mesc(", ".join(m.supersedes))}[/dim]')
        from .links import superseded_by, resolve_head
        all_mems = repo.list()
        heirs = superseded_by(m.slug, all_mems)
        if heirs:
            head = resolve_head(m.slug, all_mems)
            console.print(f'[yellow]⊘ SUPERSEDED by: {_mesc(", ".join(heirs))}'
                          f' — current head: {_mesc(head)}[/yellow]')


# ── list ──────────────────────────────────────────────────────────────────────

@cli.command(name='list')
@click.option('--type', '-t', 'type_filter', default=None,
              type=click.Choice(['fb', 'us', 'pj', 'rf', 'cn', 'lx', 'co', 'tr']),
              help='Filter by type')
@click.option('--priority', '-p', default=None, type=click.IntRange(1, 3), help='Filter by priority')
@click.option('--project', '-P', 'project_filter', default=None, help='Filter by project')
@click.option('--toon', is_flag=True, help='Show TOON format')
def list_cmd(type_filter, priority, project_filter, toon):
    """List all mnemonics in the current thread (the audit view — superseded
    memories are shown, marked ⊘)."""
    from .links import superseded_slugs
    repo = _require_repo()
    mnemonics = repo.list()
    hidden = superseded_slugs(mnemonics)
    if type_filter:
        mnemonics = [m for m in mnemonics if m.type_code == type_filter]
    if priority:
        mnemonics = [m for m in mnemonics if m.priority == priority]
    if project_filter:
        mnemonics = [m for m in mnemonics if m.project == project_filter]
    mnemonics.sort(key=lambda m: (m.type_code, m.slug))

    if not mnemonics:
        console.print('[dim]No mnemonics.[/dim]')
        return

    if toon:
        for m in mnemonics:
            print(serialize_mnemonic(m))
            print()
        return

    table = Table(show_header=True, header_style='bold', box=None, pad_edge=False)
    table.add_column('Slug', style='cyan', min_width=20)
    table.add_column('T', width=2)
    table.add_column('P', width=1)
    table.add_column('Project', style='dim', max_width=18)
    table.add_column('Rule', max_width=60)

    from .project import UNKNOWN_PROJECT
    for m in mnemonics:
        p_str = '!' if m.priority == 3 else str(m.priority)
        # `_unknown` = quarantined provenance — flag it, it surfaces nowhere
        proj = ('[?project]' if m.project == UNKNOWN_PROJECT
                else (m.project or ''))[:18]
        rule_preview = m.rule[:58] + '..' if len(m.rule) > 58 else m.rule
        if m.slug in hidden:
            rule_preview = '⊘ ' + rule_preview
        if m.unverified:
            rule_preview = '⚠ ' + rule_preview
        table.add_row(m.slug, m.type_code, p_str, Text(proj), rule_preview)

    console.print(table)
    shown_hidden = sum(1 for m in mnemonics if m.slug in hidden)
    hid_note = f' · {shown_hidden} superseded (⊘)' if shown_hidden else ''
    unv_n = sum(1 for m in mnemonics if m.unverified)
    hid_note += (f' · {unv_n} unverified (⚠ — confirm with `memgit verify`)'
                 if unv_n else '')
    unknown_n = sum(1 for m in mnemonics if m.project == UNKNOWN_PROJECT)
    unk_note = (f' · {unknown_n} unknown provenance ([?project] — '
                f'relabel with `memgit doctor`)') if unknown_n else ''
    console.print(f'\n[dim]{len(mnemonics)} mnemonic{"s" if len(mnemonics) != 1 else ""}'
                  f'{hid_note}[/dim]{unk_note}')


# ── import ────────────────────────────────────────────────────────────────────

@cli.group(name='import')
def import_group():
    """Import memories from other sources."""
    pass


@import_group.command(name='claude-code')
@click.argument('path', required=False, type=click.Path(exists=True, file_okay=False))
@click.option('--dry-run', is_flag=True, help='Preview without importing')
@click.option('--no-commit', is_flag=True, help='Stage but do not checkpoint')
def import_claude_code(path, dry_run, no_commit):
    """Import Claude Code memory markdown files.

    PATH  optional directory to read from (default: ~/.claude/projects/*/memory/)
    """
    from .importer import from_claude_code
    repo = _require_repo()

    mem_dir = Path(path) if path else None
    mnemonics = from_claude_code(mem_dir)

    if not mnemonics:
        console.print('[yellow]No memories found.[/yellow]')
        return

    console.print(f'Found [bold]{len(mnemonics)}[/bold] memories')

    if dry_run:
        for m in mnemonics:
            rule_preview = m.rule[:60] + '..' if len(m.rule) > 60 else m.rule
            console.print(f'  [cyan]{m.slug}[/cyan] [{m.type_code}]  {rule_preview}')
        return

    count, skipped, renamed = _stage_imported(repo, mnemonics)
    for slug in renamed:
        console.print(f'  [yellow]collision[/yellow] stored as [cyan]{slug}[/cyan]')
    if skipped:
        err.print(f'[yellow]{skipped} skipped (parse/stage errors)[/yellow]')

    console.print(f'[green]Staged {count} memories[/green]')

    if not no_commit:
        sha = repo.commit(
            message=f'Import {count} memories from Claude Code',
            trigger='import',
        )
        if sha:
            console.print(f'[green]Checkpoint[/green] {sha[:8]}')
        else:
            console.print('[dim]Nothing new to checkpoint[/dim]')


@import_group.command(name='claude-mem')
@click.argument('path', required=False, type=click.Path(exists=True, dir_okay=False))
@click.option('--all-types', is_flag=True,
              help='Import every observation type. Default: decision, bugfix and discovery only.')
@click.option('--project', 'only_project', default=None, help="Only this claude-mem project.")
@click.option('--dry-run', is_flag=True, help='Preview without importing')
def import_claude_mem(path, all_types, only_project, dry_run):
    """Import claude-mem observations (read-only; claude-mem is not changed).

    PATH  optional database (default: ~/.claude-mem/claude-mem.db)

    Memories arrive unverified: they are searchable but stay out of the
    critical rules and status board until you run memgit verify on them.
    """
    from .importer import from_claude_mem
    repo = _require_repo()
    mnemonics = from_claude_mem(Path(path) if path else None,
                                types=None if all_types else ('decision', 'bugfix', 'discovery'),
                                project=only_project)
    if not mnemonics:
        console.print('[yellow]No claude-mem observations found.[/yellow]')
        return
    console.print(f'Found [bold]{len(mnemonics)}[/bold] observations')
    if dry_run:
        for m in mnemonics[:50]:
            console.print(f'  [cyan]{m.slug}[/cyan] [{m.type_code}] {m.project or ""}  {m.rule[:60]}')
        if len(mnemonics) > 50:
            console.print(f'  [dim]... and {len(mnemonics) - 50} more[/dim]')
        return
    count, skipped, renamed = _stage_imported(repo, mnemonics)
    if skipped:
        err.print(f'[yellow]{skipped} skipped (parse/stage errors)[/yellow]')
    sha = repo.commit(message=f'Import {count} memories from claude-mem', trigger='import')
    console.print(f'[green]Imported {count} memories[/green]' + (f' → checkpoint {sha[:8]}' if sha else ''))
    console.print('[dim]They are unverified until you review them: memgit verify <slug>[/dim]')


@import_group.command(name='toon-file')
@click.argument('path', type=click.Path(exists=True, dir_okay=False))
@click.option('--dry-run', is_flag=True)
def import_toon_file(path, dry_run):
    """Import mnemonics from a .toon file."""
    from .importer import from_toon_file
    repo = _require_repo()

    mnemonics = from_toon_file(Path(path))
    if not mnemonics:
        console.print('[yellow]No mnemonics found.[/yellow]')
        return

    console.print(f'Found [bold]{len(mnemonics)}[/bold] mnemonics')
    if dry_run:
        for m in mnemonics:
            console.print(f'  [cyan]{m.slug}[/cyan] [{m.type_code}]')
        return

    for m in mnemonics:
        repo.add(m)
    sha = repo.commit(trigger='import')
    if sha:
        console.print(f'[green]Imported {len(mnemonics)} mnemonics → checkpoint {sha[:8]}[/green]')


# ── export ────────────────────────────────────────────────────────────────────

@cli.command()
@click.argument('slug')
@click.option('--toon', 'fmt', flag_value='toon', default=True, help='TOON format (default)')
@click.option('--markdown', 'fmt', flag_value='markdown', help='Claude Code markdown format')
def export(slug, fmt):
    """Export a mnemonic to stdout."""
    repo = _require_repo()
    m = repo.get(slug)
    if m is None:
        err.print(f'[red]No mnemonic: {slug}[/red]')
        sys.exit(1)
    if fmt == 'markdown':
        print(mnemonic_to_markdown(m))
    else:
        print(serialize_mnemonic(m))
    _sync_hint_after(repo, 'export', to_stderr=True)


# ── fsck ──────────────────────────────────────────────────────────────────────

@cli.command()
@click.option('--rebuild-index', is_flag=True, help='Rebuild TOON_INDEX from HEAD')
@click.option('--full', is_flag=True, help='Read every checkpoint on the thread and its state, not only HEAD')
@click.option('--repair', is_flag=True,
              help='Rewrite an unreadable state object from the current index when it matches')
def fsck(rebuild_index, full, repair):
    """Verify repository integrity: every memory, checkpoint and state is read, not only found."""
    repo = _require_repo()
    console.print('Checking…')
    errors = repo.fsck(rebuild_index=rebuild_index, full=full, repair=repair)
    index = repo.get_index()
    if errors:
        for e in errors:
            err.print(f'[red]{e}[/red]')
        sys.exit(1)
    else:
        console.print(f'[green]OK[/green] — {len(index)} objects verified'
                      + (', full history read' if full else '')
                      + (', index rebuilt' if rebuild_index else ''))


# ── thread ────────────────────────────────────────────────────────────────────

@cli.group()
def thread():
    """Manage memory threads (branches)."""
    pass


@thread.command(name='list')
def thread_list():
    """List all threads."""
    repo = _require_repo()
    current = repo.current_thread()
    threads = repo.thread_list()
    for t in sorted(threads, key=lambda t: t.name):
        marker = '*' if t.name == current else ' '
        sha_s = t.head_sha[:8] if t.head_sha else '?'
        console.print(f'  {marker} [cyan]{t.name}[/cyan]  [{sha_s}]')


@thread.command(name='create')
@click.argument('name')
@click.option('--description', '-d', default='')
def thread_create(name, description):
    """Create a new thread from HEAD."""
    repo = _require_repo()
    t = repo.thread_create(name, description)
    console.print(f'[green]Created thread[/green] {name} from {t.head_sha[:8]}')


@thread.command(name='switch')
@click.argument('name')
def thread_switch(name):
    """Switch to a different thread."""
    repo = _require_repo()
    try:
        repo.thread_switch(name)
        console.print(f'[green]Switched to[/green] {name}')
    except ValueError as e:
        err.print(f'[red]{e}[/red]')
        sys.exit(1)


# ── lint ──────────────────────────────────────────────────────────────────────

@cli.command()
def lint():
    """Lint all staged mnemonics."""
    from .project import UNKNOWN_PROJECT
    repo = _require_repo()
    mnemonics = repo.list()
    issues = 0
    for m in mnemonics:
        if not m.rule:
            console.print(f'[red]{m.slug}[/red]: missing RULE')
            issues += 1
        if len(m.rule) > 400:
            console.print(f'[yellow]{m.slug}[/yellow]: RULE too long ({len(m.rule)} chars, max 400)')
            issues += 1
        if not re.match(r'^[a-z0-9_-]+$', m.slug):
            console.print(f'[yellow]{m.slug}[/yellow]: slug should be kebab-case [a-z0-9_-]')
            issues += 1
    unknown = [m for m in mnemonics if m.project == UNKNOWN_PROJECT]
    if unknown:
        console.print(f'[yellow]{len(unknown)} memories have unknown provenance '
                      f'({UNKNOWN_PROJECT}) — they surface in no project; '
                      f'relabel with `memgit doctor --relabel`[/yellow]')
        issues += 1
    if issues == 0:
        console.print(f'[green]OK[/green] — {len(mnemonics)} mnemonics, no issues')
    else:
        console.print(f'[yellow]{issues} issue{"s" if issues != 1 else ""}[/yellow]')
        sys.exit(1)  # let scripts/CI gate on lint


import re  # noqa: E402 — needed for lint command


# ── search ────────────────────────────────────────────────────────────────────

@cli.command()
@click.argument('query')
@click.option('--top', '-k', default=10, help='Max results to return')
@click.option('--toon', is_flag=True, help='Output TOON format (token-efficient)')
@click.option('--json', 'fmt_json', is_flag=True, help='Output JSON')
@click.option('--type', '-t', 'type_filter', default=None,
              type=click.Choice(['fb', 'us', 'pj', 'rf', 'cn', 'lx', 'co', 'tr']),
              help='Filter by type before scoring')
@click.option('--project', '-P', 'project_filter', default=None,
              help='Hard-filter to exactly this project (as shown in `memgit list`)')
@click.option('--all-projects', is_flag=True,
              help='Search the entire store instead of the default scope '
                   '(current project family + global memories)')
@click.option('--include-superseded', is_flag=True,
              help='Also score memories that a newer memory supersedes '
                   '(hidden by default)')
def search(query, top, toon, fmt_json, type_filter, project_filter,
           all_projects, include_superseded):
    """Search memories by relevance.

    Returns the top-k mnemonics scored against QUERY using BM25. Scoped by
    default to the current project's family plus global memories — use
    --all-projects to search everything, or --project to hard-filter one.
    """
    import json
    from .project import detect_project
    from .scorer import score as bm25_score

    repo = _require_repo()
    current_project = detect_project()
    mnemonics = repo.list()
    if not include_superseded:
        from .links import filter_active
        mnemonics = filter_active(mnemonics)
    if type_filter:
        mnemonics = [m for m in mnemonics if m.type_code == type_filter]
    if project_filter:
        mnemonics = [m for m in mnemonics if m.project == project_filter]

    # Filter-by-default: scope to the current project family + global unless
    # a hard project filter or --all-projects widened the search.
    scope = None
    if not project_filter and not all_projects:
        scope = current_project
    from .usage import read_usage
    results = bm25_score(query, mnemonics, top_k=top,
                         boost_project=current_project, scope_project=scope,
                         usage=read_usage(repo))

    # Metrics: credit a depth hint if this search followed one (conversion).
    try:
        from .metrics import record_search
        record_search(repo, query)
    except Exception:
        pass

    if not results:
        console.print('[dim]No results.[/dim]')
        if scope:
            elsewhere = bm25_score(query, mnemonics, top_k=50, usage=read_usage(repo))
            if elsewhere:
                from collections import Counter
                counts = Counter(r.mnemonic.project or '(global)' for r in elsewhere)
                listed = ', '.join(f'{p} ({n})' for p, n in counts.most_common(5))
                console.print(f'[yellow]·[/yellow] {len(elsewhere)} match'
                              f'{"es" if len(elsewhere) != 1 else ""} under other labels: '
                              f'{listed}')
                console.print(f'  [dim]scoped to {scope}. Search them: --all-projects or '
                              f'--project <label>. If one is this project at another path, '
                              f'set MEMGIT_PROJECT=<label>.[/dim]')
            else:
                console.print(f'[dim](scoped to {scope} + global — '
                              'try --all-projects for the whole store)[/dim]')
        return

    if fmt_json:
        out = []
        for r in results:
            m = r.mnemonic
            out.append({
                'slug': m.slug,
                'score': r.score,
                'type': m.type_code,
                'priority': m.priority,
                'rule': m.rule,
                'why': m.why,
                'when': m.when,
                'tags': m.tags,
                'project': m.project,
                'matched': r.matched_fields,
            })
        print(json.dumps(out, indent=2))
        return

    if toon:
        for r in results:
            print(serialize_mnemonic(r.mnemonic))
            print()
        return

    table = Table(show_header=True, header_style='bold', box=None, pad_edge=False)
    table.add_column('Score', width=6, style='dim')
    table.add_column('Slug', style='cyan', min_width=20)
    table.add_column('T', width=2)
    table.add_column('Project', style='dim', max_width=18)
    table.add_column('Rule', max_width=65)

    for r in results:
        m = r.mnemonic
        rule_preview = m.rule[:63] + '..' if len(m.rule) > 63 else m.rule
        table.add_row(f'{r.score:.2f}', m.slug, m.type_code,
                      (m.project or '')[:18], rule_preview)

    console.print(table)
    scope_note = (f' · scope {scope}+global' if scope
                  else ' · all projects' if not project_filter else '')
    console.print(f'\n[dim]{len(results)} result{"s" if len(results) != 1 else ""} '
                  f'for "{query}"{scope_note}[/dim]')


# ── sync ──────────────────────────────────────────────────────────────────────

def _stage_imported(repo, mnemonics) -> tuple[int, int, list[str]]:
    """Stage imported mnemonics, re-slugging cross-project collisions.

    If an incoming slug already belongs to a DIFFERENT project, the incoming
    memory is stored as '<slug>--<project>' instead of silently overwriting.
    Returns (staged, skipped, renamed_slugs).
    """
    count = skipped = 0
    renamed: list[str] = []
    for m in mnemonics:
        try:
            existing = repo.get(m.slug)
            if (existing is not None and m.project and existing.project
                    and existing.project != m.project):
                suffix = re.sub(r'[^a-z0-9-]+', '-', m.project.lower()).strip('-')
                m.slug = f'{m.slug}--{suffix}'
                renamed.append(m.slug)
            repo.add(m)
            count += 1
        except Exception:
            skipped += 1
    return count, skipped, renamed


def _staged_diff_message(repo) -> Optional[str]:
    """Build a checkpoint message from what is actually staged vs HEAD."""
    index = repo.get_index()
    committed = repo._mindstate_map(repo.head_sha())
    new = sorted(s for s in index if s not in committed)
    upd = sorted(s for s in index if s in committed and index[s] != committed[s])
    rem = sorted(s for s in committed if s not in index)
    if not (new or upd or rem):
        return None
    changed = new + upd
    preview = ', '.join(changed[:4]) + (', …' if len(changed) > 4 else '')
    parts = [f'+{len(new)}'] if new else []
    if upd:
        parts.append(f'~{len(upd)}')
    if rem:
        parts.append(f'-{len(rem)}')
    return f'sync: {" ".join(parts)} ({preview})' if preview else f'sync: {" ".join(parts)}'


@cli.command()
@click.option('--message', '-m', default=None, help='Custom checkpoint message')
@click.option('--dry-run', is_flag=True, help='Show what would be imported, no writes')
def sync(message, dry_run):
    """Sync from Claude Code memory files and auto-checkpoint.

    Imports all Claude Code markdown memory files, stages changes,
    and creates a checkpoint if anything changed. Safe to run repeatedly.
    The checkpoint message names what actually changed.
    """
    from .importer import from_claude_code

    repo = _require_repo()
    mnemonics = from_claude_code()

    if not mnemonics:
        # No markdown sources on this machine — but anything already staged
        # (MCP saves, CLI adds) must still be checkpointed, or it lingers
        # uncommitted forever on stores fed purely through MCP.
        if not dry_run:
            msg = message or _staged_diff_message(repo)
            sha = repo.commit(message=msg, trigger='session_end') if msg else None
            if sha:
                console.print(f'[green]sync[/green]  {sha[:8]}  {msg}')
                _maybe_auto_core(repo)
                return
        _maybe_auto_core(repo)
        console.print('[dim]No Claude Code memories found.[/dim]')
        return

    if dry_run:
        console.print(f'Would import [bold]{len(mnemonics)}[/bold] memories:')
        for m in mnemonics[:10]:
            proj = f'  [dim]{m.project}[/dim]' if m.project else ''
            console.print(f'  [cyan]{m.slug}[/cyan] [{m.type_code}]{proj}')
        if len(mnemonics) > 10:
            console.print(f'  [dim]… and {len(mnemonics) - 10} more[/dim]')
        return

    count, skipped, renamed = _stage_imported(repo, mnemonics)
    for slug in renamed:
        console.print(f'  [yellow]collision[/yellow] stored as [cyan]{slug}[/cyan]')

    msg = message or _staged_diff_message(repo) or f'sync: {count} memories from Claude Code'
    sha = repo.commit(message=msg, trigger='session_end')

    if sha:
        console.print(f'[green]sync[/green]  {sha[:8]}  {msg}' +
                      (f'  [dim]({skipped} skipped)[/dim]' if skipped else ''))
    else:
        console.print(f'[dim]sync: no changes ({count} memories already current)[/dim]')
    _maybe_auto_core(repo)


# ── graph ─────────────────────────────────────────────────────────────────────

@cli.command()
@click.option('--output', '-o', default=None,
              help='Output HTML file path (default: memgit-graph.html in repo dir)')
@click.option('--open', 'auto_open', is_flag=True, default=True,
              help='Open in browser after generating (default: true)')
@click.option('--no-open', 'auto_open', flag_value=False,
              help='Skip opening browser')
def graph(output, auto_open):
    """Generate an interactive HTML graph of the memory store.

    Visualizes all mnemonics as a force-directed graph with:
      - Nodes colored by type (fb/us/pj/rf/cn/lx/co/tr)
      - Node size by priority
      - Edges from [[wikilink]] references and explicit related/supersedes links
      - Filter by type, search by keyword, click to highlight neighbours
      - Checkpoint timeline in the sidebar
    """
    import webbrowser
    from .graph import build_graph_data, render_html

    repo = _require_repo()
    data = build_graph_data(repo)
    html = render_html(data)

    out_path = Path(output) if output else (repo.path.parent / 'memgit-graph.html')
    out_path.write_text(html, encoding='utf-8')

    n = data['meta']['total']
    e = data['meta']['edge_count']
    console.print(f'[green]graph[/green]  {out_path}')
    console.print(f'       {n} nodes · {e} edges · {len(data["checkpoints"])} checkpoints')

    if auto_open:
        webbrowser.open(out_path.as_uri())
        console.print(f'[dim]opened in browser[/dim]')


# ── serve ─────────────────────────────────────────────────────────────────────

@cli.command()
@click.option('--store', default=None,
              help='Path to memgit store dir (default: ~/.claude/memgit-store)')
@click.option('--http', 'use_http', is_flag=True, default=False,
              help='Run as HTTP REST server instead of MCP stdio (for GPT Actions, Gemini, etc.)')
@click.option('--port', default=7474, show_default=True,
              help='HTTP server port (only used with --http)')
def serve(store, use_http, port):
    """Start the memgit server.

    Default (no flags): MCP stdio server — for Claude Code, Cursor, Windsurf, Cline, Continue.dev.
    With --http: REST server — for GPT Custom Actions, Gemini function calling, any OpenAPI client.
    """
    store_path = Path(store).resolve() if store else None
    if use_http:
        from .http_server import run_http_server
        run_http_server(port=port, store_path=store_path)
    else:
        from .mcp_server import run_server
        run_server(store_path)


# ── daemon ────────────────────────────────────────────────────────────────────

@cli.group()
def daemon():
    """Manage the memgit HTTP daemon (used by VS Code extension and IDE plugins)."""
    pass


@daemon.command('start')
@click.option('--port', default=7474, show_default=True, help='Port to listen on')
@click.option('--store', default=None, help='Path to memgit store dir')
def daemon_start(port, store):
    """Start the memgit HTTP daemon."""
    store_path = Path(store).resolve() if store else None
    from .http_server import run_http_server
    run_http_server(port=port, store_path=store_path)


@daemon.command('status')
@click.option('--port', default=7474, show_default=True, help='Daemon port to check')
def daemon_status(port):
    """Check whether the memgit daemon is running."""
    import urllib.request
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/status', timeout=2) as r:
            import json
            data = json.loads(r.read())
            console.print(f'[green]online[/green] — memgit {data.get("version","?")} · '
                          f'{data.get("memory_count", 0)} memories · port {port}')
    except Exception:
        console.print(f'[red]offline[/red] — daemon not reachable on port {port}')
        console.print('[dim]Run `memgit daemon start` to start it.[/dim]')


# ── stats ─────────────────────────────────────────────────────────────────────

@cli.command()
@click.option('--json', 'fmt_json', is_flag=True, help='Machine-readable output (token-cheap for AI callers)')
def stats(fmt_json):
    """Show store health metrics and measured context costs.

    All figures are measured (a real digest render, a real corpus count) or
    clearly labeled estimates — no simulated savings or extrapolations.
    """
    repo = _require_repo()
    s = repo.stats()

    if fmt_json:
        import json as _j
        s['maintenance'] = repo.maintenance_hint(s.get('checkpoint_count'))
        print(_j.dumps(s, default=str))
        return

    if s.get('total', 0) == 0:
        console.print('[yellow]No memories yet. Run `memgit sync` or `memgit add` first.[/yellow]')
        return

    type_labels = {'fb': 'feedback', 'us': 'user', 'pj': 'project',
                   'rf': 'reference', 'cn': 'convention', 'lx': 'lesson',
                   'co': 'core', 'tr': 'tracker'}

    type_str = ' · '.join(
        f"{s['by_type'].get(tc, 0)} {lbl}"
        for tc, lbl in type_labels.items()
        if s['by_type'].get(tc, 0) > 0
    )

    prio = s['priority_counts']
    prio_str = f"{prio.get(3, 0)} critical · {prio.get(2, 0)} medium · {prio.get(1, 0)} low"

    full_tok = s['full_tokens']
    injected_tok = s['injected_per_session_tokens_est']
    core_rulefile_tok = s.get('core_guide_rulefile_tokens', 0)
    floor_tok = s.get('injected_per_session_tokens_floor', injected_tok)
    # Show the digest as actually injected: when the core guide is delivered as
    # an always-on rules file it's collapsed out of the digest and counted once
    # on its own row, so the rows sum cleanly to the floor.
    resume_tok = (s.get('resume_digest_deduped_tokens', s['resume_digest_tokens'])
                  if core_rulefile_tok else s['resume_digest_tokens'])
    recall_tok = s['recall_block_tokens_est']

    ck_count = s['checkpoint_count']
    first_ts = s['first_checkpoint_ts'].strftime('%Y-%m-%d') if s['first_checkpoint_ts'] else '—'
    last_ts = s['last_checkpoint_ts'].strftime('%Y-%m-%d') if s['last_checkpoint_ts'] else '—'

    # ── render ────────────────────────────────────────────────────────────────
    from rich.rule import Rule
    from rich.panel import Panel
    from rich import box

    console.print()
    console.print(Rule('[bold cyan]memgit stats[/bold cyan]'))
    console.print()

    t = Table(show_header=False, box=None, padding=(0, 2))
    t.add_column(style='dim', width=30)
    t.add_column()

    t.add_row('Total memories', f'[bold]{s["total"]}[/bold]   {type_str}')
    t.add_row('Priority breakdown', prio_str)
    by_project = s.get('by_project') or {}
    if len(by_project) > 1:
        top = sorted(by_project.items(), key=lambda kv: -kv[1])
        proj_str = ' · '.join(f'{n} {name}' for name, n in top[:6])
        if len(top) > 6:
            proj_str += f' · … {len(top) - 6} more'
        t.add_row('Projects', f'{len(by_project)}   {proj_str}')
    t.add_row('Checkpoints', f'{ck_count}   {first_ts} → {last_ts}')
    console.print(t)
    console.print()

    console.print('[bold]Context footprint[/bold]  [dim](measured where possible; '
                  'estimates labeled)[/dim]')
    console.print()

    tok = Table(box=box.SIMPLE, header_style='bold')
    tok.add_column('Surface', min_width=34)
    tok.add_column('Tokens', justify='right')

    tok.add_row('Full store (every memory as context)', f'{full_tok:,}')
    tok.add_row('Resume digest  [dim](measured render)[/dim]', f'{resume_tok:,}')
    if core_rulefile_tok:
        tok.add_row('Core guide — always-on rules file  '
                    '[dim](measured; host loads it every session)[/dim]',
                    f'{core_rulefile_tok:,}')
    tok.add_row('Recall block  [dim](estimate: top-3 rules ≈ chars/4)[/dim]',
                f'~{recall_tok:,}')
    console.print(tok)

    console.print(f'  [dim]per-session floor ≈ [/dim]{floor_tok:,}'
                  f'[dim] tokens (deduped digest + always-on rules file + recall). '
                  f'Full store would be [/dim]{full_tok:,}[dim] tokens — but that is '
                  f'not a real alternative; nobody loads the whole store.[/dim]')

    console.print()
    has_flat = (repo.path.parent / 'memories').exists()
    has_git = (repo.path.parent / '.git').exists()
    git_status = '[green]✓[/green]' if has_git else '[red]✗[/red] (run `memgit git init` to enable team sync)'
    flat_status = '[green]✓[/green]' if has_flat else '[yellow]–[/yellow] (run `memgit git export`)'
    console.print(f'[dim]Git sync:[/dim]  {git_status}   [dim]Flat memories/:[/dim] {flat_status}')
    console.print()


@cli.command()
@click.option('--json', 'fmt_json', is_flag=True,
              help='Machine-readable output (token-cheap for AI callers)')
@click.option('--reset', is_flag=True, help='Wipe the metrics ledger and exit')
def metrics(fmt_json, reset):
    """Measured context cost + depth-advertising conversion — showable on demand.

    Every token figure is MEASURED (each surface tokenized as it was injected),
    not estimated. There is deliberately NO "tokens saved" number: a real
    counterfactual (a file-read avoided) is unmeasurable, so inventing one would
    be dishonest. Instead this reports whether depth hints get acted on
    (advertised → searched) — the honest signal that memory is helping, not just
    being paid for. Recording starts once the v0.8 hooks run, so a fresh ledger
    is expected right after upgrade.
    """
    repo = _require_repo()
    from .metrics import summary, reset_metrics
    if reset:
        reset_metrics(repo)
        console.print('[yellow]metrics ledger wiped.[/yellow]')
        return

    m = summary(repo)
    s = repo.stats()
    floor = s.get('injected_per_session_tokens_floor')

    if fmt_json:
        import json as _j
        m['per_session_floor_tokens'] = floor
        print(_j.dumps(m, indent=2))
        return

    from rich.rule import Rule
    from rich import box

    console.print()
    console.print(Rule('[bold cyan]memgit metrics[/bold cyan]  '
                       '[dim]measured, not estimated[/dim]'))
    console.print()

    if floor is not None:
        console.print(f'[bold]Per-session floor[/bold]  ~{floor:,} tokens '
                      '[dim](deduped digest + always-on rules file + recall; '
                      'see `memgit stats`)[/dim]')
        console.print()

    inj = m['injections']
    if m['total_injections'] == 0:
        console.print('[dim]No injections recorded yet — the metrics ledger '
                      'fills as the hooks fire this version. Check back after a '
                      'few sessions.[/dim]')
        console.print()
    else:
        t = Table(box=box.SIMPLE, header_style='bold')
        t.add_column('Injected surface', min_width=20)
        t.add_column('Fired', justify='right')
        t.add_column('Total tok', justify='right')
        t.add_column('Avg tok', justify='right')
        labels = {'digest': 'Session-start digest', 'prompt_recall': 'Prompt recall',
                  'ctx_recall': 'Context recall', 'stop_guard': 'Stop-guard'}
        for k in ('digest', 'prompt_recall', 'ctx_recall', 'stop_guard'):
            e = inj[k]
            t.add_row(labels[k], f'{e["count"]:,}', f'{e["tokens"]:,}',
                      f'{e["avg_tokens"]:,}')
        t.add_row('[bold]All surfaces[/bold]', f'[bold]{m["total_injections"]:,}[/bold]',
                  f'[bold]{m["total_injected_tokens"]:,}[/bold]', '')
        console.print(t)
        console.print()

    adv, acted = m['advertised_total'], m['acted_total']
    console.print('[bold]Depth-advertising conversion[/bold]  '
                  '[dim](the honest "is it helping" signal — no fabricated '
                  'savings %)[/dim]')
    if adv == 0:
        console.print('  [dim]No depth hints advertised yet.[/dim]')
    else:
        pct = m['conversion_pct']
        console.print(f'  {acted:,} of {adv:,} advertised hints were acted on '
                      f'(searched within {30} min) — [bold]{pct}%[/bold]')
    console.print()


@cli.command()
@click.option('--json', 'fmt_json', is_flag=True, help='Machine-readable output')
@click.option('--match', default=None, type=float,
              help='Share of a memory\'s terms a file must carry to count as '
                   'containing the fact (default 0.5)')
@click.option('--reads', default=None, type=int,
              help='How many files the counterfactual reader opens (default 3)')
@click.option('--all-projects', is_flag=True,
              help='Every project, not just the one you are standing in')
@click.option('--root', type=click.Path(exists=True, file_okay=False),
              help='Directory the counterfactual reader would search (default: cwd)')
def savings(fmt_json, match, reads, all_projects, root):
    """What memory cost, against what finding the same fact would have cost.

    The counterfactual is stated, not implied: without memgit an agent needing
    a fact would grep this project and read the best-matching files. That path
    is mechanical, so it can be measured. Memories no file contains are counted
    separately and NEVER priced — without memgit those facts are not found at
    any number of tokens, and turning that into a savings figure would be the
    fabrication `memgit metrics` was right to refuse.

    The estimate is conservative on purpose: it counts the files only, not the
    grep output, not the turns spent choosing what to open, and not the reads
    that miss.
    """
    from . import savings as sv
    from .project import detect_project
    repo = _require_repo()
    search_root = Path(root) if root else Path.cwd()
    label = None if all_projects else detect_project(search_root)
    r = sv.measure(repo, search_root, project=label,
                   match=match if match is not None else sv.DEFAULT_MATCH,
                   reads=reads if reads is not None else sv.DEFAULT_READS)

    if fmt_json:
        import json as _j
        print(_j.dumps(r, indent=2))
        return

    from rich.rule import Rule
    from rich import box

    console.print()
    console.print(Rule('[bold cyan]memgit savings[/bold cyan]  '
                       '[dim]measured against a stated counterfactual[/dim]'))
    console.print()
    console.print(f'[dim]Project:[/dim] {r["project"] or "all"}   '
                  f'[dim]Files a reader could open:[/dim] {r["files_indexed"]:,}   '
                  f'[dim]Reads assumed:[/dim] {r["parameters"]["reads"]}   '
                  f'[dim]Match:[/dim] {r["parameters"]["match"]:.0%}')
    console.print()

    if r['memories_considered'] == 0:
        console.print('[dim]No recalled memories for this project yet — nothing '
                      'to compare. The usage ledger fills as memories get '
                      'surfaced.[/dim]')
        console.print()
        return

    t = Table(box=box.SIMPLE, header_style='bold')
    t.add_column('', min_width=34)
    t.add_column('Tokens', justify='right')
    t.add_row('With memgit (what was injected)', f'{r["memgit_tokens"]:,}')
    t.add_row('Without memgit (files that would be read)',
              f'{r["without_memgit_tokens"]:,}')
    t.add_row('[bold]Saved[/bold]', f'[bold]{r["saved_tokens"]:,}[/bold]')
    console.print(t)
    if r['ratio']:
        console.print(f'  Reading costs [bold]{r["ratio"]:.0f}x[/bold] what recall '
                      f'costs, over {r["recalls_counted"]:,} recorded recalls of '
                      f'{r["recoverable_from_files"]:,} memories.')
    console.print()

    if r['unrecoverable_from_files']:
        console.print(
            f'[bold yellow]{r["unrecoverable_from_files"]:,} of '
            f'{r["memories_considered"]:,} recalled memories are in NO file in '
            f'this project.[/bold yellow]')
        console.print('  [dim]Not priced, deliberately. Without memgit these are '
                      'not found more expensively, they are not found. That is '
                      'the claim worth making, and it is a count, not a token '
                      'figure.[/dim]')
        console.print()

    if r['top_savers']:
        t2 = Table(box=box.SIMPLE, header_style='bold',
                   title='Where the saving comes from', title_justify='left')
        t2.add_column('Memory', min_width=30)
        t2.add_column('Recalls', justify='right')
        t2.add_column('Recall tok', justify='right')
        t2.add_column('Read tok', justify='right')
        for row in r['top_savers'][:8]:
            t2.add_row(row['slug'][:48], f'{row["hits"]:,}',
                       f'{row["memgit_tokens_per_recall"]:,}',
                       f'{row["without_tokens_per_recall"]:,}')
        console.print(t2)
        console.print()


@cli.group(invoke_without_command=True)
@click.pass_context
def backup(ctx):
    """A local backup in a folder you choose. Off until you turn it on.

    To have your memories on another machine, use memgit cloud instead. This is
    for a copy of your own: after `memgit backup on FOLDER` it runs at most once
    a day at session end, writes only what is new, and never changes or deletes
    an earlier backup. Memories are stored there unencrypted.
    """
    if ctx.invoked_subcommand is None:
        ctx.invoke(backup_status)


def _backup_progress(n):
    err.print(f'[dim]  {n:,} objects[/dim]')


@backup.command('status')
def backup_status():
    """Whether backup is on, where it goes, and how the last run went."""
    repo = _require_repo()
    from . import backup as bk
    cfg, last = bk.read_config(repo), bk.read_last(repo)
    archives = bk.old_archives(cfg)
    if cfg.notice:
        console.print('[yellow]Backup no longer runs by itself.[/yellow] An older version last did it '
                      f'{escape(str(cfg.old_last_ok)[:16])}, to {escape(str(cfg.old_target))}.',
                      highlight=False, soft_wrap=True)
        console.print('  Choose: memgit cloud, memgit backup on FOLDER, or memgit backup off to hide this.',
                      highlight=False, soft_wrap=True)
    if archives:
        console.print('[red]An older version left an unencrypted copy of this store. If you were signed in to '
                      'memgit cloud, it also holds your sign-in and keys.[/red] Delete it once you have '
                      'another copy:', highlight=False, soft_wrap=True)
        for p in archives:
            console.print(f'  {escape(str(p))}', highlight=False, soft_wrap=True)
    if not cfg.enabled:
        console.print('backup is [bold]off[/bold] (the default). Turn it on: memgit backup on FOLDER',
                      highlight=False)
        for label, path in bk.suggested_folders():
            console.print(f'  [dim]{label}: {escape(str(path))}[/dim]', highlight=False, soft_wrap=True)
        return
    console.print(f'backup is [green]on[/green], at most once every {bk.INTERVAL_HOURS} hours, to '
                  f'{escape(str(cfg.path))}', highlight=False, soft_wrap=True)
    if last.ok_at:
        console.print(f'  folder {escape(str(last.folder))}', highlight=False, soft_wrap=True)
        console.print(f'  last good backup {last.ok_at}: {len(last.chain)} file(s), '
                      f'{bk._mb(sum(e["size"] for e in last.chain))}', highlight=False)
    else:
        console.print('  [red]no backup has finished yet[/red]')
    if last.error:
        console.print(f'  [red]last run failed:[/red] {escape(last.error)}', highlight=False, soft_wrap=True)


@backup.command('on')
@click.argument('folder', required=False)
def backup_on(folder):
    """Turn backup on, into FOLDER, and make the first one now."""
    repo = _require_repo()
    from . import backup as bk
    folder = folder or bk.read_config(repo).path
    if not folder:
        err.print('Name a folder: memgit backup on FOLDER')
        for label, path in bk.suggested_folders():
            err.print(f'  {label}: {escape(str(path))}', highlight=False, soft_wrap=True)
        sys.exit(2)
    try:
        cfg = bk.turn_on(repo, folder)
        bk.forget_missing(repo)
    except bk.BackupError as e:
        err.print(f'[red]{escape(str(e))}[/red]')
        sys.exit(1)
    console.print(f'backup is [green]on[/green]: {escape(str(cfg.path))}', highlight=False, soft_wrap=True)
    console.print('Memories are stored there unencrypted. Your memgit cloud sign-in is never copied.')
    _backup_report(repo, *bk.run_backup(repo, progress=_backup_progress))


def _backup_report(repo, ok, msg):
    if not ok:
        err.print(f'[red]no backup made:[/red] {escape(msg)}', highlight=False, soft_wrap=True)
        sys.exit(1)
    console.print(f'[green]backup ok[/green]: {escape(msg)}', highlight=False, soft_wrap=True)
    _sync_hint_after(repo, 'backup')


@backup.command('now')
@click.option('--to', 'to_path', default=None,
              help='Write one complete copy to this folder instead, leaving the settings alone')
def backup_now(to_path):
    """Back up now."""
    repo = _require_repo()
    from . import backup as bk
    _backup_report(repo, *(bk.write_copy(repo, to_path, progress=_backup_progress) if to_path
                           else bk.run_backup(repo, progress=_backup_progress)))


@backup.command('set', hidden=True)
@click.argument('path')
@click.pass_context
def backup_set(ctx, path):
    """Older name for: memgit backup on PATH."""
    ctx.invoke(backup_on, folder=path)


@backup.command('off')
def backup_off():
    """Turn backup off. Backups already made are left where they are."""
    repo = _require_repo()
    from .backup import turn_off
    turn_off(repo)
    console.print('backup is [bold]off[/bold]; existing backups were not touched')


@backup.command('verify')
@click.argument('source', required=False)
def backup_verify(source):
    """Rebuild every object of a backup in memory and check it. Writes nothing."""
    from . import backup as bk
    expect = None
    if not source:
        last = bk.read_last(_require_repo())
        source, expect = last.folder, last.chain
    try:
        if not source:
            raise bk.BackupError('name the backup folder: memgit backup verify FOLDER')
        r = bk.verify(source, expect)
    except bk.BackupError as e:
        err.print(f'[red]{escape(str(e))}[/red]', highlight=False, soft_wrap=True)
        sys.exit(1)
    console.print(f'[green]backup is good[/green] up to {r["created"][:16]} UTC: {r["checkpoints"]:,} checkpoints and '
                  f'{r["memories"]:,} memory versions in {r["packs"]} file(s), {bk._mb(r["bytes"])}',
                  highlight=False, soft_wrap=True)


@backup.command('restore')
@click.argument('source')
@click.option('--to', 'to_path', required=True, help='A new or empty folder for the restored store')
def backup_restore(source, to_path):
    """Rebuild a store from a backup folder, or from one backup file, into a new folder."""
    from . import backup as bk
    try:
        r = bk.restore(source, to_path)
    except bk.BackupError as e:
        err.print(f'[red]{escape(str(e))}[/red]', highlight=False, soft_wrap=True)
        sys.exit(1)
    console.print(f'[green]restored[/green] {r["memories"]:,} memories, as of {r["created"][:16]} UTC. '
                  'To use it, set the environment variable MEMGIT_STORE to:', highlight=False, soft_wrap=True)
    console.print(f'  {escape(r["path"])}', highlight=False, soft_wrap=True)


@cli.group(invoke_without_command=True)
@click.pass_context
def eval(ctx):
    """Retrieval evaluation — prove a ranking change helped, don't assume it.

    The regression set is mined from the store's own recall history (real
    prompts, and the memories memgit actually surfaced for them), then frozen.
    Run `eval mine` once, then `eval run` before and after any ranking change.
    """
    if ctx.invoked_subcommand is None:
        ctx.invoke(eval_run)


@eval.command('mine')
@click.option('--limit', default=300, show_default=True,
              help='Maximum cases to mine')
@click.option('--from', 'source_dir', default=None,
              help='Transcript root (default: ~/.claude/projects)')
@click.option('--append', is_flag=True,
              help='Add to the existing set instead of replacing it')
@click.option('--synthetic', is_flag=True,
              help='Non-circular set: query a memory by its own `why`, expect '
                   'itself back (measures correctness, not agreement with the '
                   'ranking that produced the transcripts)')
def eval_mine(limit, source_dir, append, synthetic):
    """Build the regression set from real recall events in host transcripts."""
    repo = _require_repo()
    from .evaluate import (mine_from_transcripts, mine_synthetic,
                           load_evalset, save_evalset)
    if synthetic:
        mined = mine_synthetic(repo, limit=limit)
        if not mined:
            console.print('[yellow]no memories with a substantial `why`[/yellow] — '
                          'nothing to build a synthetic set from')
            return
    else:
        root = Path(source_dir) if source_dir else Path.home() / '.claude' / 'projects'
        if not root.is_dir():
            err.print(f'[red]no transcripts at[/red] {root}')
            sys.exit(1)
        mined = mine_from_transcripts(root, limit=limit)
        if not mined:
            console.print('[yellow]no recall events found[/yellow] — '
                          'the set builds up as prompt-recall fires in real sessions')
            return
    name = 'synthetic' if synthetic else 'recall'
    cases = mined
    if append:
        existing = load_evalset(repo, name)
        seen = {c.query for c in existing}
        cases = existing + [c for c in mined if c.query not in seen]
    n = save_evalset(repo, cases, name)
    from .evaluate import evalset_path
    console.print(f'[green]froze[/green] {n} {name} eval case(s) → '
                  f'{evalset_path(repo, name)}')


@eval.command('run')
@click.option('--set', 'set_name', default='recall', show_default=True,
              type=click.Choice(['recall', 'synthetic']),
              help='recall = stability vs the ranking that produced the '
                   'transcripts; synthetic = correctness, independent of it')
@click.option('--json', 'fmt_json', is_flag=True, help='Machine-readable output')
@click.option('--no-usage', is_flag=True,
              help='Score without the usage-ledger term (isolate its effect)')
@click.option('--baseline', is_flag=True,
              help='Also write this result as the baseline to compare against')
@click.option('--misses', default=0, show_default=True,
              help='Print N cases where no expected memory made the top 10')
def eval_run(set_name, fmt_json, no_usage, baseline, misses):
    """Score a frozen regression set against the current ranking."""
    import json
    repo = _require_repo()
    from .evaluate import load_evalset, run_eval, compare, EvalResult, baseline_path
    cases = load_evalset(repo, set_name)
    if not cases:
        err.print(f'[red]no {set_name} eval set[/red] — run '
                  f'`memgit eval mine{" --synthetic" if set_name == "synthetic" else ""}` first')
        sys.exit(1)
    res = run_eval(repo, cases, use_usage=not no_usage)

    base_path = baseline_path(repo, set_name)
    prev = None
    if base_path.exists():
        try:
            prev_d = json.loads(base_path.read_text(encoding='utf-8'))
            prev = EvalResult(**{k: v for k, v in prev_d.items()
                                 if k in EvalResult.__dataclass_fields__})
        except (OSError, json.JSONDecodeError, TypeError):
            prev = None

    if fmt_json:
        out = res.as_dict()
        if prev:
            out['delta_vs_baseline'] = compare(prev, res)
        print(json.dumps(out, indent=2))
    else:
        from rich.rule import Rule
        from rich import box
        console.print()
        stale_note = f' · {res.stale} stale (relabelled)' if res.stale else ''
        console.print(Rule(f'[bold cyan]memgit eval · {set_name}[/bold cyan]  '
                           f'[dim]{res.n} cases · {res.skipped} skipped'
                           f'{stale_note}[/dim]'))
        console.print()
        t = Table(box=box.SIMPLE, header_style='bold')
        t.add_column('Metric'); t.add_column('Value', justify='right')
        if prev:
            t.add_column('vs baseline', justify='right')
        deltas = compare(prev, res) if prev else {}
        labels = [('hit_at_1', 'hit@1'), ('recall_at_3', 'recall@3'),
                  ('recall_at_5', 'recall@5'), ('recall_at_10', 'recall@10'),
                  ('mrr', 'MRR')]
        for key, label in labels:
            row = [label, f'{getattr(res, key):.4f}']
            if prev:
                d = deltas[key]
                colour = 'green' if d > 0 else ('red' if d < 0 else 'dim')
                row.append(f'[{colour}]{d:+.4f}[/{colour}]')
            t.add_row(*row)
        console.print(t)
        if res.stale:
            console.print(f'\n[yellow]{res.stale} case(s) stale[/yellow] '
                          '[dim]— their expected memory was relabelled out of '
                          'the case\'s project scope. Not a ranking regression; '
                          're-run `memgit eval mine` to refresh.[/dim]')
        if misses:
            shown = [r for r in res.ranks if r['rank'] is None][:misses]
            if shown:
                console.print(f'\n[bold]Misses[/bold] [dim](no expected memory in '
                              'top 10)[/dim]')
                for r in shown:
                    console.print(f'  [dim]q:[/dim] {r["query"]}')
                    console.print(f'     [dim]expected:[/dim] {", ".join(r["expected"])}')
        console.print()

    if baseline:
        base_path.write_text(json.dumps(res.as_dict(), indent=1), encoding='utf-8')
        console.print(f'[green]baseline written[/green] → {base_path}')


@cli.command()
@click.argument('slug')
@click.option('--undo', is_flag=True, help='Demote back to candidate (mark unverified)')
def verify(slug, undo):
    """Promote an unverified (candidate) memory to trusted — or --undo to demote.

    Candidates (content imported, team-synced, or auto-flagged as
    instruction-shaped) are kept OUT of high-authority injection until
    confirmed. This is the CLI path; an agent promotes in-session with the
    verify_memory tool.
    """
    repo = _require_repo()
    m = repo.get(slug)
    if m is None:
        console.print(f'[red]No memory with slug {slug!r}.[/red]')
        raise SystemExit(1)
    target = bool(undo)   # --undo => unverified True
    if m.unverified == target:
        console.print(f'[dim]{slug} is already '
                      f'{"a candidate (unverified)" if target else "verified"}.[/dim]')
        return
    m.unverified = target
    m.timestamp = datetime.now(timezone.utc)
    m.sha = None
    sha = repo.add(m)
    if not target:
        repo.trust(sha)   # confirmed by a person on this machine
    repo.commit(message=f'{"unverify" if target else "verify"}: {slug}')
    console.print(f'[green]✓[/green] {slug} → '
                  f'{"candidate (unverified)" if target else "verified / trusted"}')


# ── squash ────────────────────────────────────────────────────────────────────

@cli.command()
@click.option('--keep-last', type=int, default=None,
              help='Keep this many recent checkpoints; squash the rest into one baseline')
@click.option('--older-than', 'older_than_days', type=int, default=None, metavar='DAYS',
              help='Squash all checkpoints older than N days')
@click.option('--dry-run', is_flag=True, help='Preview what would be squashed without changing anything')
@click.option('--json', 'fmt_json', is_flag=True, help='Machine-readable output (token-cheap for AI callers)')
def squash(keep_last, older_than_days, dry_run, fmt_json):
    """Squash old checkpoints to keep history manageable at scale.

    Like `git rebase --autosquash`, but for memory history. Collapses old
    checkpoints into a single baseline so the store stays fast even at
    10,000+ commits. The current memory state is always preserved — only
    the historical chain is compressed.

    Examples:

      memgit squash --keep-last 100      Keep only the last 100 checkpoints

      memgit squash --older-than 30      Squash everything older than 30 days

      memgit squash --dry-run            Preview without making changes
    """
    repo = _require_repo()
    result = repo.squash(
        keep_last=keep_last,
        older_than_days=older_than_days,
        dry_run=dry_run,
    )

    if fmt_json:
        import json as _j
        print(_j.dumps(result))
        return

    kept = result['kept']
    squashed = result['squashed']

    if squashed == 0:
        console.print('[yellow]Nothing to squash (too few checkpoints).[/yellow]')
        return

    if dry_run:
        console.print(f'[dim]dry-run:[/dim] would squash [yellow]{squashed}[/yellow] checkpoints '
                      f'(baseline: {result["baseline_ts"]}) '
                      f'→ keep [green]{kept}[/green] recent ones')
    else:
        console.print(f'[green]squash[/green]  {squashed} old checkpoints '
                      f'→ baseline at {result["baseline_ts"]}  '
                      f'[dim]({kept} kept, new HEAD: {result.get("new_head", "?")})[/dim]')


# ── gc ────────────────────────────────────────────────────────────────────────

def _human_bytes(n: int) -> str:
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024 or unit == 'GB':
            return f'{n:.1f} {unit}' if unit != 'B' else f'{n} B'
        n /= 1024
    return f'{n} B'


@cli.command()
@click.option('--dry-run', is_flag=True, help='Report what would be deleted without deleting')
@click.option('--squash-keep', type=int, default=None, metavar='N',
              help='First squash history to the last N checkpoints, then sweep')
@click.option('--reflog-keep', type=int, default=1000, show_default=True,
              help='Max reflog entries to keep per thread')
@click.option('--json', 'fmt_json', is_flag=True, help='Machine-readable output (token-cheap for AI callers)')
def gc(dry_run, squash_keep, reflog_keep, fmt_json):
    """Reclaim disk space — delete unreachable objects and trim reflogs.

    Only provably-unreachable objects are swept; reachable history and
    staged memories are never touched. Squashed-away checkpoints keep a
    one-line record in .memgit/logs/archive/ (never deleted).

    Typical maintenance:

      memgit gc --dry-run                Preview

      memgit gc                          Sweep orphans (safe anytime)

      memgit gc --squash-keep 200        Compact history, then sweep
    """
    repo = _require_repo()

    sq = None
    if squash_keep is not None:
        sq = repo.squash(keep_last=squash_keep, dry_run=dry_run)
        if sq['squashed'] and not fmt_json:
            verb = 'would squash' if dry_run else 'squashed'
            console.print(f'[green]squash[/green]  {verb} {sq["squashed"]} checkpoints '
                          f'→ {sq["kept"]} kept')

    r = repo.gc(dry_run=dry_run, reflog_keep=reflog_keep)

    if fmt_json:
        import json as _j
        if sq is not None:
            r['squash'] = sq
        print(_j.dumps(r))
        return

    verb = 'would delete' if dry_run else 'deleted'
    console.print(f'[green]gc[/green]  {verb} [bold]{r["objects_deleted"]}[/bold] unreachable objects '
                  f'({_human_bytes(r["bytes_freed"])} freed), '
                  f'trimmed {r["reflog_entries_trimmed"]} reflog entries, '
                  f'swept {r["cache_files_deleted"]} stale session-cache file(s)')
    console.print(f'    [dim]store: {r["objects_after"]} objects, '
                  f'{_human_bytes(r["bytes_before"] - (0 if dry_run else r["bytes_freed"]))}[/dim]')


# ── doctor ────────────────────────────────────────────────────────────────────

@cli.command()
@click.option('--relabel', 'relabel_path', default=None,
              type=click.Path(exists=True, dir_okay=False),
              help='Bulk re-project memories from a JSON mapping file: '
                   '{"slug": "New-Project-Label" | ""} ("" = explicit global)')
@click.option('--prune-usage', 'prune_slugs', multiple=True, metavar='SLUG',
              help='Remove these slugs from the usage ledger (repeatable)')
@click.option('--clean-caches', is_flag=True,
              help='Delete session-cache files older than 30 days now')
@click.option('--prune-session', 'prune_sessions', multiple=True, metavar='ID',
              help='Delete the named session-cache files across all cache '
                   'kinds (e.g. leftover test artifacts; repeatable)')
@click.option('--audit', 'full_audit', is_flag=True,
              help='Full scope audit: every split and stranded label, the '
                   'save landing rate, and throughput')
@click.option('--json', 'fmt_json', is_flag=True,
              help='Emit the audit as JSON')
@click.option('--repair-markup', is_flag=True,
              help='Split memories whose fields carry tool-call markup back '
                   'into their fields. Dry run unless --yes is given')
@click.option('--project', 'repair_project', default=None, metavar='LABEL',
              help='With --repair-markup: only this project')
@click.option('--yes', 'confirm', is_flag=True,
              help='With --repair-markup: write the repair as one checkpoint')
@click.option('--rules', 'check_rules', is_flag=True,
              help="Compare this project's critical rules with the rule files "
                   'its hosts load (CLAUDE.md, AGENTS.md, ...) and list '
                   'same-topic passages to check for contradictions')
def doctor(relabel_path, prune_slugs, clean_caches, prune_sessions,
           full_audit, fmt_json, repair_markup, repair_project, confirm,
           check_rules):
    """Diagnose and repair store hygiene: provenance, usage ledger, caches.

    With no options, prints a report: quarantined (`_unknown`) and
    explicitly-global memories grouped by tag, stale session-cache files,
    and usage-ledger entries whose memory no longer exists. The repair
    options below act on exactly what the report names.
    """
    import json as _j
    from collections import Counter
    from .project import UNKNOWN_PROJECT
    from .usage import read_usage
    repo = _require_repo()

    acted = False

    if relabel_path:
        acted = True
        try:
            mapping = _j.loads(Path(relabel_path).read_text(encoding='utf-8'))
        except (OSError, _j.JSONDecodeError) as e:
            err.print(f'[red]cannot read mapping: {e}[/red]')
            sys.exit(1)
        if not isinstance(mapping, dict):
            err.print('[red]mapping must be a JSON object '
                      '{"slug": "Label" | ""}[/red]')
            sys.exit(1)
        relabeled = 0
        for slug, label in mapping.items():
            m = repo.get(slug)
            if m is None:
                console.print(f'  [yellow]skip[/yellow]     {slug} (not found)')
                continue
            new_project = (label or '').strip() or None
            if new_project == m.project:
                console.print(f'  [dim]unchanged[/dim] {slug} '
                              f'({new_project or "(global)"})')
                continue
            old = m.project or '(global)'
            # Only `project` changes — timestamp and every other field are
            # written back byte-for-byte through the normal object store.
            m.project = new_project
            m.sha = None
            repo.add(m)
            relabeled += 1
            console.print(f'  [green]relabel[/green]  {slug}: {old} → '
                          f'{new_project or "(global)"}')
        if relabeled:
            sha = repo.commit(message=f'doctor: relabel {relabeled} memories',
                              trigger='explicit')
            console.print(f'[green]doctor[/green]  relabeled {relabeled} '
                          f'memor{"ies" if relabeled != 1 else "y"}'
                          + (f'  [dim]checkpoint {sha[:8]}[/dim]' if sha else ''))
        else:
            console.print('[dim]doctor: nothing to relabel[/dim]')

    if prune_slugs:
        acted = True
        from .usage import prune_usage
        removed = prune_usage(repo, prune_slugs)
        missing = [s for s in prune_slugs if s not in removed]
        console.print(f'[green]doctor[/green]  pruned {len(removed)} usage '
                      f'entr{"ies" if len(removed) != 1 else "y"}'
                      + (f'  [dim](not in ledger: {", ".join(missing)})[/dim]'
                         if missing else ''))

    if clean_caches or prune_sessions:
        acted = True
        deleted = repo.gc_caches() if clean_caches else 0
        pruned = 0
        for sid in prune_sessions:
            name = Path(str(sid)).name  # never allow path escapes
            for kind in repo.SESSION_CACHE_KINDS:
                p = repo.path / 'cache' / kind / name
                try:
                    if p.is_file():
                        p.unlink()
                        pruned += 1
                except OSError:
                    pass
        console.print(f'[green]doctor[/green]  removed {deleted} stale + '
                      f'{pruned} named session-cache file(s)')

    if repair_markup:
        acted = True
        _repair_markup(repo, repair_project, confirm)

    if check_rules:
        acted = True
        _doctor_rules(repo, fmt_json)

    if acted:
        return

    # ── report ────────────────────────────────────────────────────────────
    mnemonics = repo.list()

    def _by_tag(mems) -> str:
        counts = Counter(t.strip() for m in mems for t in (m.tags or ['(untagged)'])
                         if t.strip())
        top = counts.most_common(8)
        return ' · '.join(f'{tag} ({n})' for tag, n in top) if top else '—'

    unknown = [m for m in mnemonics if m.project == UNKNOWN_PROJECT]
    global_mems = [m for m in mnemonics if m.project is None]
    stale = repo.gc_caches(dry_run=True)
    index_slugs = set(repo.get_index())
    orphans = sorted(s for s in read_usage(repo) if s not in index_slugs)

    console.print('[bold]memgit doctor[/bold] — store hygiene report\n')
    if unknown:
        console.print(f'[yellow]{len(unknown)} quarantined ({UNKNOWN_PROJECT})'
                      f'[/yellow] — surface in NO project; relabel with '
                      f'`memgit doctor --relabel <mapping.json>`')
        console.print(f'  by tag: {_by_tag(unknown)}')
        for m in unknown[:20]:
            console.print(f'  [dim]{m.slug}[/dim]')
        if len(unknown) > 20:
            console.print(f'  [dim]… and {len(unknown) - 20} more[/dim]')
    else:
        console.print('[green]0 quarantined[/green] — every memory has known provenance')
    console.print(f'{len(global_mems)} explicitly global (apply everywhere)'
                  + (f' — by tag: {_by_tag(global_mems)}' if global_mems else ''))
    console.print(f'{stale} session-cache file(s) older than '
                  f'{repo.CACHE_MAX_AGE_DAYS} days'
                  + (' — sweep with `memgit doctor --clean-caches`' if stale else ''))
    if orphans:
        preview = ', '.join(orphans[:6]) + (', …' if len(orphans) > 6 else '')
        console.print(f'{len(orphans)} usage-ledger entr'
                      f'{"ies" if len(orphans) != 1 else "y"} for memories no '
                      f'longer in the index ({preview}) — prune with '
                      f'`memgit doctor --prune-usage <slug>`')
    else:
        console.print('usage ledger clean — every entry maps to a live memory')

    # Scope losses run in the DEFAULT report, not behind the flag. A split
    # raises no error and passes fsck, so the only way anyone learns of one is
    # a report that volunteers it. `--audit` adds the detail, never the finding.
    from .markup import TEXT_FIELDS, has_markup
    damaged = [m for m in mnemonics
               if any(has_markup(getattr(m, f)) for f in TEXT_FIELDS)]
    if damaged:
        by_proj = Counter(m.project or '(global)' for m in damaged)
        console.print(f'[yellow]{len(damaged)} memories carry tool-call markup '
                      f'in their fields[/yellow] — parameters swallowed on '
                      f'save; repair with `memgit doctor --repair-markup` '
                      f'(dry run), then add --yes')
        console.print('  by project: ' + ' · '.join(
            f'{p} ({n})' for p, n in by_proj.most_common(8)))
    else:
        console.print('no memory carries tool-call markup in its fields')

    # Critical behaviour rules with no trigger are enforced only by recall —
    # the backlog the action gate cannot cover until each gets one.
    from .gate import needs_trigger
    from .links import filter_active
    from .project import detect_project, project_affinity
    here = detect_project()
    untrig = [m for m in filter_active(mnemonics)
              if needs_trigger(m.type_code, m.priority) and not m.triggers
              and not m.unverified]
    trig = [m for m in filter_active(mnemonics) if m.triggers]
    if untrig:
        mine = [m for m in untrig
                if here and m.project and project_affinity(m.project, here) >= 1]
        console.print(f'[yellow]{len(untrig)} critical behaviour rules (p3 fb/cn) '
                      f'have no triggers[/yellow] — the action gate cannot '
                      f'enforce them; {len(trig)} memories carry triggers')
        for m in sorted(mine, key=lambda m: m.timestamp, reverse=True)[:10]:
            console.print(f'  [dim]{m.slug}[/dim]')
        if mine:
            console.print(f'  [dim]({len(mine)} in {here}; add triggers with '
                          f'save_memory triggers=[...])[/dim]')
    else:
        console.print(f'every critical behaviour rule carries triggers '
                      f'({len(trig)} memories with triggers)')

    from .audit import audit as _audit
    rep = _audit(repo)
    _render_scope_losses(rep, full_audit)
    if fmt_json:
        console.print_json(data=rep)


def _doctor_rules(repo, fmt_json: bool = False) -> None:
    """Report same-topic pairs between critical rules and host rule files."""
    import json as _j
    from .drift import find_drift, rule_files
    from .project import detect_project
    project = detect_project()
    files = rule_files(Path.cwd())
    pairs = find_drift(repo.list(), files, project) if project else []
    if fmt_json:
        print(_j.dumps({
            'project': project,
            'files': [str(f) for f in files],
            'pairs': [{'slug': d.slug, 'rule': d.rule, 'file': str(d.passage.path),
                       'line': d.passage.line, 'passage': d.passage.text,
                       'score': d.score} for d in pairs],
        }, indent=2))
        return
    console.print(f'[bold]memgit doctor --rules[/bold] — project {project or "(none)"}, '
                  f'{len(files)} rule file(s)')
    for f in files:
        console.print(f'  [dim]{f}[/dim]')
    if not project:
        console.print('[yellow]no project detected here — run from the project '
                      'directory[/yellow]')
        return
    if not pairs:
        console.print('no rule-file passage shares a topic with a critical rule')
        return
    console.print(f'{len(pairs)} same-topic pair(s). Each needs a reader: if the '
                  'file says the opposite of the rule, change the file or '
                  'supersede the rule, so the two stop disagreeing.\n')
    for d in pairs:
        rule = d.rule if len(d.rule) <= 200 else d.rule[:199] + '…'
        text = d.passage.text if len(d.passage.text) <= 240 else d.passage.text[:239] + '…'
        console.print(f'[cyan]{d.slug}[/cyan] [dim](score {d.score})[/dim]')
        console.print(f'  rule: {rule}')
        console.print(f'  {d.passage.path}:{d.passage.line}: {text}\n')


def _repair_markup(repo, project, confirm) -> None:
    """Split damaged memories back into their fields; dry run without confirm.

    Covers superseded memories too: a swallowed supersedes inside one of them
    is still a broken chain. One checkpoint for the whole repair, so a single
    `memgit rollback` undoes it while no other save has landed since.
    """
    from .markup import repair
    mems = repo.list()
    if project is not None:
        mems = [m for m in mems if (m.project or '') == project]
    reps = [r for r in (repair(m) for m in mems) if r is not None]
    fixed = [r for r in reps if r.fixed is not None]
    failed = [r for r in reps if r.fixed is None]
    retyped = [r for r in fixed if r.type_changed]
    conflicts = [r for r in fixed if r.conflicts]
    mode = 'repaired' if confirm else 'would repair'
    console.print(f'[bold]doctor --repair-markup[/bold]  {mode} {len(fixed)} '
                  f'memor{"ies" if len(fixed) != 1 else "y"}'
                  + (f' in {project}' if project is not None else ''))
    for r in retyped:
        console.print(f'  type  {r.slug}: {r.type_changed[0]} → '
                      f'{r.type_changed[1]}')
    for r in conflicts:
        console.print(f'  [yellow]merged[/yellow] {r.slug}: '
                      + ', '.join(f'{a}→{b}' for a, b in r.conflicts)
                      + ' held different text; both kept')
    for r in failed:
        console.print(f'  [red]skipped[/red] {r.slug}: '
                      + '; '.join(r.unparsed))
    if not fixed:
        return
    if not confirm:
        console.print('[dim]dry run — nothing written; add --yes to apply[/dim]')
        return
    for r in fixed:
        repo.add(r.fixed)
    sha = repo.commit(
        message=f'doctor: repair {len(fixed)} memories with tool-call markup '
                'in their fields', trigger='explicit')
    console.print(f'[green]doctor[/green]  checkpoint {(sha or "")[:8]}')


def _render_scope_losses(rep: dict, full: bool) -> None:
    """Print the split, strand and landing-rate findings from an audit."""
    splits, stranded = rep['splits'], rep['stranded']
    rate = rep['save_rate']
    homed = rep['home_labels']
    orphaned = [r for r in stranded if not r['successor']]

    if not (splits or stranded or homed):
        console.print('[green]no split or stranded labels[/green] — every '
                      'memory is reachable from its own workspace')
        return

    lost = rate['misfiled']
    console.print(f'\n[yellow]{lost} of {rep["total"]} memories do not surface '
                  f'in the workspace that owns them[/yellow] '
                  f'(landing rate {rate["landing_rate"]:.1%}) — '
                  f'{rate["recoverable"]} of them are one relabel away')

    if splits:
        console.print(f'[bold]{len(splits)} split label(s)[/bold] — one project, '
                      'two separate stores:')
        for s in splits if full else splits[:5]:
            live = '' if s['keep_is_live'] else '  [dim](neither is live)[/dim]'
            console.print(f'  [dim]{s["kind"]:12s}[/dim] {s["drop"]} '
                          f'({s["drop_count"]}) → {s["keep"]} '
                          f'({s["keep_count"]}){live}')
        if not full and len(splits) > 5:
            console.print(f'  [dim]… and {len(splits) - 5} more, see --audit[/dim]')

    # A moved directory trips both detectors, so the same label would print
    # twice under two headings. The split row already names where it heals to.
    already = {s['drop'] for s in splits} | {s['keep'] for s in splits}
    healable = [r for r in stranded if r['successor'] and r['label'] not in already]
    if healable:
        console.print(f'[bold]{len(healable)} stranded label(s)[/bold] with a '
                      'successor — the directory moved:')
        for r in healable if full else healable[:5]:
            console.print(f'  {r["label"]} ({r["count"]}) → {r["successor"]}')

    if homed:
        for r in homed:
            console.print(f'[yellow]{r["count"]} memories labelled '
                          f'{r["label"]}[/yellow] — that is the home directory, '
                          'not a project; they belong in global scope')

    if orphaned:
        console.print(f'{len(orphaned)} label(s) with no directory and no '
                      'successor, holding '
                      f'{sum(r["count"] for r in orphaned)} memories')
        if full:
            for r in orphaned:
                console.print(f'  [dim]{r["label"]} ({r["count"]})[/dim]')

    d = rep['dangling']
    n_d = len(d['supersedes']) + len(d['related'])
    if n_d:
        console.print(f'{n_d} dangling link(s) '
                      f'({len(d["supersedes"])} supersedes, '
                      f'{len(d["related"])} related) point at slugs that do '
                      'not exist')

    if full:
        console.print(f'\n[bold]throughput[/bold]  {rate["total"]} total · '
                      f'{rate["last_30d"]} in 30 days · '
                      f'{rate["per_day_30d"]}/day')
        top = list(rate['by_project_30d'].items())[:8]
        for label, n in top:
            console.print(f'  {n:6d}  {label}')


# ── merge ─────────────────────────────────────────────────────────────────────

@cli.command()
@click.argument('thread_name')
@click.option('--message', '-m', default=None, help='Merge checkpoint message')
def merge(thread_name, message):
    """Merge another thread's memories into the current thread.

    Three-way merge against the common ancestor — the multi-agent workflow:
    each agent works on its own thread (memgit thread create agent-1), then
    the results merge back:

      memgit merge agent-1

    Conflicts (same memory changed on both sides) resolve to the newest
    version; an edit always beats a delete. Both histories are preserved.
    """
    repo = _require_repo()
    try:
        sha, conflicts, d = repo.merge_thread(thread_name, message=message)
    except ValueError as e:
        err.print(f'[red]{e}[/red]')
        sys.exit(1)

    for s in d.added:
        console.print(f'[green]+ {s}[/green]')
    for s in d.modified:
        console.print(f'[yellow]~ {s}[/yellow]')
    for s in d.removed:
        console.print(f'[red]- {s}[/red]')
    for s in conflicts:
        console.print(f'[magenta]⚡ {s}[/magenta]  [dim](both sides changed — newest kept)[/dim]')

    if sha is None:
        console.print('[dim]Already up to date — nothing to merge.[/dim]')
    else:
        console.print(f'[green]merge[/green]  {thread_name} → {repo.current_thread()}  '
                      f'checkpoint [cyan]{sha[:8]}[/cyan]')


# ── git ───────────────────────────────────────────────────────────────────────

@cli.group()
def git():
    """Git-native sync — push/pull memories across machines and teammates.

    memgit stores are plain git repos under the hood. Every memory is a
    readable .toon file in memories/. Standard git commands work on them.

    Quick start:

      memgit git init                 Initialize git in your store

      memgit git push                 Push memories to remote

      memgit git pull                 Pull teammate memories from remote

      memgit git export               Write flat memories/ files (no push)

      memgit git status               Show what's changed since last push
    """
    pass


@git.command('init')
@click.option('--remote', default=None, help='Git remote URL to add as "origin" (optional)')
def git_init(remote):
    """Initialize git in the memory store for team sync.

    After this, your memory store is a regular git repo. You can:

      cd ~/.claude/memgit-store

      git remote add origin git@github.com:yourteam/ai-memory.git

      git push -u origin main

    Then teammates run `memgit git pull` to get your memories.
    """
    if remote:
        from .repo import validate_git_remote
        bad = validate_git_remote(remote)
        if bad:
            err.print(f'[red]{bad}[/red]')
            raise SystemExit(1)

    repo = _require_repo()
    ok = repo.git_init()
    if not ok:
        err.print('[red]git init failed — is git installed?[/red]')
        return

    store_root = repo.path.parent
    if remote:
        try:
            import subprocess
            subprocess.run(['git', 'remote', 'add', 'origin', remote],
                           cwd=store_root, check=True, capture_output=True)
            console.print(f'[green]git init[/green]  {store_root}  remote: {remote}')
        except Exception:
            console.print(f'[green]git init[/green]  {store_root}  [yellow](remote add failed — add manually)[/yellow]')
    else:
        console.print(f'[green]git init[/green]  {store_root}')
        console.print(f'[dim]Add a remote: cd {store_root} && git remote add origin <url>[/dim]')

    # Write initial flat files
    repo.write_flat()
    mem_count = len(list((store_root / 'memories').glob('*.toon')))
    console.print(f'[dim]memories/: {mem_count} .toon files ready to commit[/dim]')


@git.command('export')
def git_export():
    """Write all memories as flat .toon files in memories/ without pushing.

    Creates one file per memory: memories/{slug}.toon

    Files are human-readable, greppable, and diff-friendly. You can also
    search across all your memories with: grep -r "trading" memories/
    """
    repo = _require_repo()
    repo.write_flat()
    store_root = repo.path.parent
    count = len(list((store_root / 'memories').glob('*.toon')))
    console.print(f'[green]export[/green]  {count} memories → {store_root / "memories"}')
    console.print(f'[dim]Grep them: grep -rl "your query" {store_root / "memories"}[/dim]')
    _sync_hint_after(repo, 'export')


@git.command('push')
@click.argument('remote', default='origin')
@click.argument('branch', default='main')
@click.option('--message', '-m', default=None, help='Git commit message')
def git_push(remote, branch, message):
    """Write flat files, git commit, and push to remote.

    This is how you share memories with teammates:

      memgit git push                      Push to origin/main

      memgit git push upstream feature     Push to upstream/feature
    """
    repo = _require_repo()
    ok, msg = repo.git_push(remote=remote, branch=branch, message=message)
    color = 'green' if ok else 'red'
    console.print(f'[{color}]{"push" if ok else "error"}[/{color}]  {msg}')


@git.command('pull')
@click.argument('remote', default='origin')
@click.argument('branch', default='main')
def git_pull_cmd(remote, branch):
    """Pull memories from a git remote and import them.

    After a `git pull`, memgit imports any new or updated memories from
    the memories/ flat files and creates a new checkpoint.

    Teammate workflow:

      git clone git@github.com:yourteam/ai-memory.git ~/.claude/memgit-store

      memgit git pull          # then pull updates anytime
    """
    repo = _require_repo()
    ok, msg, count = repo.git_pull(remote=remote, branch=branch)
    color = 'green' if ok else 'red'
    console.print(f'[{color}]{"pull" if ok else "error"}[/{color}]  {msg}')


@git.command('status')
def git_status_cmd():
    """Show what's changed in the memory store since the last git commit."""
    repo = _require_repo()
    status = repo.git_status()
    if status is None:
        console.print('[yellow]Not a git repo. Run `memgit git init` first.[/yellow]')
        return
    if not status:
        console.print('[green]Nothing to push — memories are in sync.[/green]')
    else:
        console.print('[bold]Changes since last git commit:[/bold]')
        console.print(status)


# ── setup ─────────────────────────────────────────────────────────────────────

import shutil as _shutil
import json as _json


def _memgit_base_cmd() -> list[str]:
    """Return the best command prefix to invoke this memgit installation —
    for ANY install method (pipx, pip, uv tool, Homebrew, npm wrapper, …).

    Priority, first hit wins:
      1. the entry point actually running setup — sys.argv[0] resolved, but
         only when its basename is `memgit`/`memgit.exe` and the resolved
         file exists (a bare `pytest`/`python` argv0 must never be
         registered as the memgit binary);
      2. shutil.which('memgit') — whatever the user's PATH launches;
      3. `<sys.executable> -m memgit.cli` — always works wherever the
         package itself is importable.

    Callers write the result verbatim (quoted) into hook commands and MCP
    configs, so the paths returned are absolute.
    """
    import sys as _sys, os as _os
    argv0 = _sys.argv[0] or ''
    if _os.path.basename(argv0).lower() in ('memgit', 'memgit.exe'):
        resolved = _os.path.realpath(argv0)
        if _os.path.isfile(resolved):
            return [resolved]
    binary = _shutil.which('memgit')
    if binary:
        return [_os.path.realpath(binary)]
    return [_sys.executable, '-m', 'memgit.cli']


def _memgit_cmd() -> list[str]:
    """Return the best command to launch `memgit serve`."""
    return _memgit_base_cmd() + ['serve']


#: Human host label → stable client slug stamped into each host's MCP config as
#: MEMGIT_CLIENT, so a checkpoint written through that host is attributed to it
#: (multi-writer legibility: which agent wrote what). The user is the operator
#: everywhere — this is zero manual config, written by `memgit setup`.
def _client_slug(label: str) -> Optional[str]:
    l = (label or '').lower()
    for needle, slug in (
        ('claude code', 'claude-code'), ('claude desktop', 'claude-desktop'),
        ('cursor', 'cursor'), ('windsurf', 'windsurf'), ('cline', 'cline'),
        ('roo', 'roo'), ('continue', 'continue'), ('antigravity', 'antigravity'),
        ('gemini', 'gemini'), ('codex', 'codex'),
    ):
        if needle in l:
            return slug
    return None


def _mcp_server_entry(client: Optional[str] = None) -> dict:
    cmd = _memgit_cmd()
    entry: dict = {'command': cmd[0], 'args': cmd[1:]}
    if client:
        # env is honored by every MCP host; the server reads MEMGIT_CLIENT to
        # attribute checkpoints to the host that launched it.
        entry['env'] = {'MEMGIT_CLIENT': client}
    return entry


def _write_json_safe(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_json.dumps(data, indent=2) + '\n', encoding='utf-8')


def _patch_mcp_servers(config_path: Path, dry_run: bool = False,
                       client: Optional[str] = None) -> str:
    """Upsert mcpServers.memgit in a JSON config file. Returns status string."""
    if config_path.exists():
        try:
            data = _json.loads(config_path.read_text(encoding='utf-8'))
        except _json.JSONDecodeError:
            # Never clobber an existing config we can't parse — for Claude Code
            # this file (~/.claude.json) holds all user state, not just MCP.
            raise RuntimeError(
                f'{config_path} exists but is not valid JSON — fix it manually, then re-run setup'
            )
    else:
        data = {}

    servers = data.setdefault('mcpServers', {})
    existing = servers.get('memgit')
    entry = _mcp_server_entry(client)

    if existing == entry:
        return 'already registered'

    servers['memgit'] = entry
    if not dry_run:
        _write_json_safe(config_path, data)
    return 'updated' if existing else 'registered'


def _patch_continue(config_path: Path, dry_run: bool = False,
                    client: Optional[str] = None) -> str:
    """Patch Continue.dev config.json which uses a list, not a dict."""
    if config_path.exists():
        try:
            data = _json.loads(config_path.read_text(encoding='utf-8'))
        except _json.JSONDecodeError:
            data = {}
    else:
        data = {}

    entry = _mcp_server_entry(client)
    entry['name'] = 'memgit'

    servers: list = data.setdefault('mcpServers', [])
    for i, s in enumerate(servers):
        if s.get('name') == 'memgit':
            if s == entry:
                return 'already registered'
            servers[i] = entry
            if not dry_run:
                _write_json_safe(config_path, data)
            return 'updated'

    servers.append(entry)
    if not dry_run:
        _write_json_safe(config_path, data)
    return 'registered'


def _patch_codex_toml(config_path: Path, dry_run: bool = False,
                      client: Optional[str] = None) -> str:
    """Register memgit in Codex's TOML config — first-class, not import-dependent.

    Codex co-owns `~/.codex/config.toml` and uses TOML (not JSON). To avoid
    corrupting the user's config or clobbering host-written tool-approval
    subsections (`[mcp_servers.memgit.tools.*]`), memgit only APPENDS a
    `[mcp_servers.memgit]` block when none exists — it never rewrites an
    existing one. New Codex users get wired by memgit itself; an existing setup
    (e.g. mirrored from Claude Code) is left exactly as-is.
    """
    import re as _re
    text = config_path.read_text(encoding='utf-8') if config_path.exists() else ''
    if _re.search(r'(?m)^\s*\[mcp_servers\.memgit\]', text):
        return 'already present (left untouched)'
    cmd = _memgit_cmd()
    args_toml = ', '.join(f'"{a}"' for a in cmd[1:])
    block_lines = [
        '', '# memgit — added by `memgit setup`; safe to edit or remove',
        '[mcp_servers.memgit]',
        f'command = "{cmd[0]}"',
        f'args = [{args_toml}]',
    ]
    if client:
        block_lines.append(f'env = {{ MEMGIT_CLIENT = "{client}" }}')
    block = '\n'.join(block_lines) + '\n'
    new = (text.rstrip() + '\n' + block) if text.strip() else block.lstrip('\n')
    if not dry_run:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(new, encoding='utf-8')
    return 'registered'


# Targets: (label, config_path, patch_fn, detect_path)
# detect_path: existence marks the tool as installed; None falls back to
# "config file or its parent dir exists". Claude Code needs an explicit one
# because its real MCP config (~/.claude.json) sits directly in $HOME —
# Claude Code ignores mcpServers in ~/.claude/settings.json.
def _all_targets():
    home = Path.home()
    app_support = home / 'Library' / 'Application Support'
    linux_config = home / '.config'
    return [
        (
            'Claude Code',
            home / '.claude.json',
            _patch_mcp_servers,
            home / '.claude',
        ),
        (
            'Claude Desktop (macOS)',
            app_support / 'Claude' / 'claude_desktop_config.json',
            _patch_mcp_servers,
            None,
        ),
        (
            'Claude Desktop (Linux)',
            linux_config / 'Claude' / 'claude_desktop_config.json',
            _patch_mcp_servers,
            None,
        ),
        (
            'Cursor',
            home / '.cursor' / 'mcp.json',
            _patch_mcp_servers,
            None,
        ),
        (
            'Windsurf',
            home / '.windsurf' / 'mcp.json',
            _patch_mcp_servers,
            None,
        ),
        (
            'Cline (VS Code)',
            app_support / 'Code' / 'User' / 'globalStorage' / 'saoudrizwan.claude-dev' / 'settings' / 'cline_mcp_settings.json',
            _patch_mcp_servers,
            None,
        ),
        (
            'Roo-Code (VS Code)',
            app_support / 'Code' / 'User' / 'globalStorage' / 'rooveterinaryinc.roo-cline' / 'settings' / 'cline_mcp_settings.json',
            _patch_mcp_servers,
            None,
        ),
        (
            'Continue.dev',
            home / '.continue' / 'config.json',
            _patch_continue,
            None,
        ),
        (
            'Gemini CLI',
            home / '.gemini' / 'settings.json',
            _patch_mcp_servers,
            home / '.gemini',
        ),
        (
            # Codex (OpenAI) — TOML config, append-only patcher.
            'Codex',
            home / '.codex' / 'config.toml',
            _patch_codex_toml,
            home / '.codex',
        ),
        (
            # Antigravity (Google) — standard JSON mcpServers schema, but the
            # path moved. Antigravity 2.x shares ONE config across the IDE, the
            # `agy` CLI and the SDK: ~/.gemini/config/mcp_config.json. The
            # per-app `antigravity/` and `antigravity-ide/` dirs are NOT that
            # file (verified on a live install: the shared config was read and
            # the per-app ones ignored), so registering only there left
            # Antigravity with no memgit tools at all. Shared config first;
            # the 1.x per-app paths follow as fallbacks for older installs.
            # Distinct from Gemini CLI's own settings.json above.
            'Antigravity',
            home / '.gemini' / 'config' / 'mcp_config.json',
            _patch_mcp_servers,
            home / '.gemini' / 'config',
        ),
        (
            'Antigravity (legacy 1.x)',
            home / '.gemini' / 'antigravity' / 'mcp_config.json',
            _patch_mcp_servers,
            home / '.gemini' / 'antigravity',
        ),
        (
            'Antigravity IDE (legacy 1.x)',
            home / '.gemini' / 'antigravity-ide' / 'mcp_config.json',
            _patch_mcp_servers,
            home / '.gemini' / 'antigravity-ide',
        ),
    ]


def _setup_wizard() -> None:
    """Interactive step-by-step tool picker for `memgit setup` (bare)."""
    targets = _all_targets()

    detected, missing = [], []
    for label, config_path, patch_fn, detect_path in targets:
        installed = (
            detect_path.exists()
            if detect_path is not None
            else config_path.exists() or config_path.parent.exists()
        )
        (detected if installed else missing).append((label, config_path, patch_fn))

    console.print('[bold]memgit setup[/bold] — interactive tool registration\n')

    if not detected:
        console.print('[yellow]No AI tools detected on this machine.[/yellow]')
        console.print('Install Claude Code, Cursor, Windsurf, Cline, or Continue.dev first,')
        console.print('then run [bold]memgit setup all[/bold] or [bold]memgit setup <tool>[/bold].')
        return

    console.print('[green]Detected on this machine:[/green]')
    for i, (label, config_path, _) in enumerate(detected, 1):
        note = 'config exists' if config_path.exists() else 'dir exists'
        console.print(f'  [bold]{i}[/bold]. {label}  [dim]({note})[/dim]')

    if missing:
        console.print('\n[dim]Not detected (will be skipped):[/dim]')
        for label, _, _ in missing:
            console.print(f'  [dim]· {label}[/dim]')

    console.print()
    choice = click.prompt('Register which tools? (all / 1,2,3 / none)', default='all')
    choice = choice.strip().lower()

    if choice in ('none', 'n', 'q'):
        console.print('[dim]Cancelled.[/dim]')
        return

    if choice == 'all':
        selected = detected
    else:
        try:
            indices = [int(x.strip()) - 1 for x in choice.split(',')]
            selected = [detected[i] for i in indices if 0 <= i < len(detected)]
        except ValueError:
            console.print('[red]Invalid selection — enter "all", "none", or numbers like 1,2[/red]')
            return

    console.print()
    for label, config_path, patch_fn in selected:
        _run_target(label, config_path, patch_fn, dry_run=False)

    if selected:
        console.print('[dim]\nRestart each AI tool for changes to take effect.[/dim]')


@cli.group(invoke_without_command=True)
@click.pass_context
def setup(ctx):
    """Register memgit with AI coding tools (MCP).

    Run bare for an interactive picker, or use a subcommand:

      memgit setup              # step-by-step: pick which tools to register
      memgit setup all          # auto-register every detected tool
      memgit setup claude-code  # register one specific tool

    Safe to re-run — only updates what's missing.
    """
    if ctx.invoked_subcommand is None:
        _setup_wizard()
        _sync_hint_after_setup()


@setup.result_callback()
def _setup_done(*_args, **_kwargs):
    _sync_hint_after_setup()


#: Tools this process connected memgit to (labels), so the setup commands can
#: tell when memgit serves a second AI tool on the machine.
_SETUP_CONNECTED: list = []


def _record_setup_tools():
    """Merge the tools this run connected into the store's hint state.
    Returns the store, or None when there is no store to record into."""
    if not _SETUP_CONNECTED:
        return None
    try:
        repo = Repository.find()
        from .synchint import record_tools
        record_tools(repo.path, _SETUP_CONNECTED)
        return repo
    except Exception:
        return None


def _sync_hint_after_setup() -> None:
    """After memgit setup connects a tool: once memgit serves two or more AI
    tools from this store, offer cloud once. Never blocks, never raises."""
    repo = _record_setup_tools()
    _SETUP_CONNECTED.clear()
    if repo is not None:
        _sync_hint_after(repo, 'tools')


def _run_target(label: str, config_path: Path, patch_fn, dry_run: bool) -> None:
    exists = config_path.exists()
    if not exists and label.startswith('Claude Desktop (Linux)') and (Path.home() / 'Library').exists():
        # Skip Linux path on macOS
        return
    if not exists and 'Linux' in label and not (Path.home() / '.config').exists():
        return

    try:
        status = patch_fn(config_path, dry_run=dry_run, client=_client_slug(label))
        if not dry_run:
            _SETUP_CONNECTED.append(label)
        icon = '[green]✓[/green]' if 'registered' in status or 'already' in status else '[yellow]↻[/yellow]'
        note = ' [dim](dry run)[/dim]' if dry_run else ''
        console.print(f'{icon} {label}: {status}{note}')
        console.print(f'  [dim]{config_path}[/dim]')
    except Exception as e:
        console.print(f'[red]✗[/red] {label}: {e}')


def _cleanup_legacy_claude_code(dry_run: bool = False) -> None:
    """Drop the memgit entry from ~/.claude/settings.json if present.

    Releases before 0.1.5 registered there, but Claude Code only loads MCP
    servers from ~/.claude.json — the old entry is dead weight.
    """
    legacy = Path.home() / '.claude' / 'settings.json'
    if not legacy.exists():
        return
    try:
        data = _json.loads(legacy.read_text(encoding='utf-8'))
    except _json.JSONDecodeError:
        return
    servers = data.get('mcpServers')
    if not isinstance(servers, dict) or 'memgit' not in servers:
        return
    servers.pop('memgit')
    if not servers:
        data.pop('mcpServers', None)
    if not dry_run:
        _write_json_safe(legacy, data)
    console.print(
        f'[yellow]↻[/yellow] removed stale memgit entry from {legacy} '
        f'[dim](Claude Code ignores mcpServers there)[/dim]'
    )


@setup.command('all')
@click.option('--dry-run', is_flag=True, help='Show what would be changed without writing files.')
def setup_all(dry_run):
    """Detect all installed AI tools and register memgit with each.

    Safe to re-run. Skips tools that aren't installed (config dir missing).
    Only registers tools whose config file already exists OR whose parent dir exists.
    """
    cmd = _memgit_cmd()
    console.print(f'[bold]memgit setup all[/bold]  command=[cyan]{" ".join(cmd)}[/cyan]\n')

    registered = 0
    skipped = 0
    for label, config_path, patch_fn, detect_path in _all_targets():
        installed = (
            detect_path.exists()
            if detect_path is not None
            else config_path.exists() or config_path.parent.exists()
        )
        if not installed:
            skipped += 1
            continue
        _run_target(label, config_path, patch_fn, dry_run)
        registered += 1
    _cleanup_legacy_claude_code(dry_run)

    console.print(f'\n[dim]{registered} tool(s) processed, {skipped} not installed (skipped)[/dim]')
    if not dry_run and registered:
        console.print('[dim]Restart each AI tool for changes to take effect.[/dim]')


@setup.command('claude-code')
@click.option('--dry-run', is_flag=True)
def setup_claude_code(dry_run):
    """Register with Claude Code (~/.claude.json, user scope)."""
    path = Path.home() / '.claude.json'
    _run_target('Claude Code', path, _patch_mcp_servers, dry_run)
    _cleanup_legacy_claude_code(dry_run)


@setup.command('claude-desktop')
@click.option('--dry-run', is_flag=True)
def setup_claude_desktop(dry_run):
    """Register with Claude Desktop app."""
    mac = Path.home() / 'Library' / 'Application Support' / 'Claude' / 'claude_desktop_config.json'
    linux = Path.home() / '.config' / 'Claude' / 'claude_desktop_config.json'
    path = mac if mac.parent.exists() else linux
    _run_target('Claude Desktop', path, _patch_mcp_servers, dry_run)


@setup.command('cursor')
@click.option('--dry-run', is_flag=True)
def setup_cursor(dry_run):
    """Register with Cursor (~/.cursor/mcp.json)."""
    path = Path.home() / '.cursor' / 'mcp.json'
    _run_target('Cursor', path, _patch_mcp_servers, dry_run)


@setup.command('windsurf')
@click.option('--dry-run', is_flag=True)
def setup_windsurf(dry_run):
    """Register with Windsurf (~/.windsurf/mcp.json)."""
    path = Path.home() / '.windsurf' / 'mcp.json'
    _run_target('Windsurf', path, _patch_mcp_servers, dry_run)


@setup.command('cline')
@click.option('--dry-run', is_flag=True)
def setup_cline(dry_run):
    """Register with Cline/Roo-Code (VS Code extension)."""
    base = Path.home() / 'Library' / 'Application Support' / 'Code' / 'User' / 'globalStorage'
    for slug, label in [
        ('saoudrizwan.claude-dev', 'Cline'),
        ('rooveterinaryinc.roo-cline', 'Roo-Code'),
    ]:
        path = base / slug / 'settings' / 'cline_mcp_settings.json'
        if path.parent.exists() or path.exists():
            _run_target(label, path, _patch_mcp_servers, dry_run)
        else:
            console.print(f'[dim]skip {label} — not installed[/dim]')


@setup.command('continue')
@click.option('--dry-run', is_flag=True)
def setup_continue(dry_run):
    """Register with Continue.dev (~/.continue/config.json)."""
    path = Path.home() / '.continue' / 'config.json'
    _run_target('Continue.dev', path, _patch_continue, dry_run)


@setup.command('gemini-cli')
@click.option('--dry-run', is_flag=True)
def setup_gemini_cli(dry_run):
    """Register with Gemini CLI (~/.gemini/settings.json)."""
    path = Path.home() / '.gemini' / 'settings.json'
    _run_target('Gemini CLI', path, _patch_mcp_servers, dry_run)


@setup.command('codex')
@click.option('--dry-run', is_flag=True)
def setup_codex(dry_run):
    """Register with Codex (~/.codex/config.toml). Append-only; never rewrites
    an existing [mcp_servers.memgit] section. Core guide ships via AGENTS.md
    (`memgit core sync`)."""
    path = Path.home() / '.codex' / 'config.toml'
    _run_target('Codex', path, _patch_codex_toml, dry_run)


@setup.command('antigravity')
@click.option('--dry-run', is_flag=True)
def setup_antigravity(dry_run):
    """Register with Antigravity (~/.gemini/config/mcp_config.json).

    Antigravity 2.x shares one MCP config across the IDE, the `agy` CLI and the
    SDK at ~/.gemini/config/mcp_config.json — that is the file it actually
    reads. The per-app ~/.gemini/antigravity[-ide]/ paths belong to 1.x and are
    still written when present, so an older install keeps working.

    Antigravity uses the standard JSON mcpServers schema, distinct from Gemini
    CLI's settings.json.
    """
    home = Path.home()
    wrote = False
    for label, path in (
        ('Antigravity', home / '.gemini' / 'config' / 'mcp_config.json'),
        ('Antigravity (legacy 1.x)',
         home / '.gemini' / 'antigravity' / 'mcp_config.json'),
        ('Antigravity IDE (legacy 1.x)',
         home / '.gemini' / 'antigravity-ide' / 'mcp_config.json'),
    ):
        if path.exists() or path.parent.exists():
            _run_target(label, path, _patch_mcp_servers, dry_run)
            wrote = True
    if not wrote:
        console.print('[dim]Antigravity not detected (no ~/.gemini/config)[/dim]')


#: substrings identifying a hook command as one of ours (any generation)
_MEMGIT_HOOK_SIGNS = ('resume --plain', 'hook prompt-recall', 'hook stop-guard',
                      'hook context-recall', 'hook action-gate', ' sync')


def _is_memgit_hook_entry(h: dict) -> bool:
    return any(
        'memgit' in inner.get('command', '') and
        any(sign in inner.get('command', '') for sign in _MEMGIT_HOOK_SIGNS)
        for inner in h.get('hooks', []) if isinstance(inner, dict)
    )


@setup.command('hooks')
@click.option('--remove', is_flag=True, help='Uninstall all memgit hooks')
@click.option('--no-recall', is_flag=True,
              help='Skip the per-prompt auto-recall hook (UserPromptSubmit)')
@click.option('--no-guard', is_flag=True,
              help='Skip the end-of-session capture guard (Stop)')
@click.option('--no-ctx-recall', is_flag=True,
              help='Skip the context-recall hook (PostToolUse on Read/Grep/Glob)')
@click.option('--no-gate', is_flag=True,
              help='Skip the action gate (PreToolUse on Bash and file writes)')
@click.option('--dry-run', is_flag=True, help='Show the change without writing')
def setup_hooks(remove, no_recall, no_guard, no_ctx_recall, no_gate, dry_run):
    """Install the Claude Code hooks that make memory automatic.

    Six hooks, one principle: what a hook enforces happens, what a tool
    description suggests mostly doesn't (measured: 6% voluntary engagement
    vs 100% hook delivery).

    \b
      SessionStart      inject `memgit resume` — status board, last
                        checkpoints, work in flight, critical rules,
                        memory index
      UserPromptSubmit  inject memories relevant to each prompt (BM25,
                        silent when nothing clears the relevance bar)
      PreToolUse        action gate — a Bash or file-write call matching a
                        memory's triggers is refused (critical rules) or
                        annotated (the rest); trigger cache only
      PostToolUse       context recall — reading a file whose path matches
                        a memory tag surfaces a one-line depth hint
                        (tagmap cache only, capped 3/session)
      Stop              compliance replay + capture guard — a governed call
                        that went through, or a substantive session ending
                        with zero memory writes, gets ONE block; plus async
                        `memgit sync` to checkpoint markdown memories

    Hooks live in ~/.claude/settings.json (unlike MCP servers, which live
    in ~/.claude.json).
    """
    import shlex
    settings_path = Path.home() / '.claude' / 'settings.json'
    base = ' '.join(shlex.quote(p) for p in _memgit_base_cmd())

    if settings_path.exists():
        try:
            data = _json.loads(settings_path.read_text(encoding='utf-8'))
        except _json.JSONDecodeError:
            err.print(f'[red]{settings_path} is not valid JSON — fix it manually, then re-run.[/red]')
            sys.exit(1)
    else:
        data = {}

    hooks = data.setdefault('hooks', {})

    # `|| true` + stderr silenced everywhere: a broken store must never
    # block the user's session.
    plan: dict[str, list[dict]] = {
        'SessionStart': [
            {'type': 'command',
             'command': f'{base} resume --plain 2>/dev/null || true'},
        ],
        'UserPromptSubmit': [] if no_recall else [
            {'type': 'command',
             'command': f'{base} hook prompt-recall 2>/dev/null || true'},
        ],
        'PreToolUse': [] if no_gate else [
            {'type': 'command',
             'command': f'{base} hook action-gate 2>/dev/null || true'},
        ],
        'PostToolUse': [] if no_ctx_recall else [
            {'type': 'command',
             'command': f'{base} hook context-recall 2>/dev/null || true'},
        ],
        # NO `cd <store> &&` prefix on the sync command: `memgit sync`
        # resolves the default store from any cwd via Repository.find(),
        # and the cd poisoned every cwd-derived project label (the hook ran
        # AS the store's project), which silently broke core auto-promotion.
        'Stop': ([] if no_guard else [
            {'type': 'command',
             'command': f'{base} hook stop-guard 2>/dev/null || true'},
        ]) + [
            {'type': 'command',
             'command': f'{base} sync 2>/dev/null || true',
             'async': True},
        ],
    }
    #: PostToolUse fires per tool call — matcher limits it to the file-reading
    #: tools so the hook binary isn't spawned on every Bash/Edit.
    from .gate import GATE_MATCHER
    _MATCHERS = {'PreToolUse': GATE_MATCHER, 'PostToolUse': 'Read|Grep|Glob'}

    changed = []
    for event in ('SessionStart', 'UserPromptSubmit', 'PreToolUse', 'PostToolUse', 'Stop'):
        entries = hooks.setdefault(event, [])
        had = [h for h in entries if isinstance(h, dict) and _is_memgit_hook_entry(h)]
        entries[:] = [h for h in entries if h not in had]
        if not remove and plan[event]:
            entry: dict = {'hooks': plan[event]}
            if event in _MATCHERS:
                entry['matcher'] = _MATCHERS[event]
            entries.append(entry)
            changed.append(event)
        if not entries:
            hooks.pop(event, None)
    if not hooks:
        data.pop('hooks', None)

    if not dry_run:
        _write_json_safe(settings_path, data)

    suffix = ' [dim](dry run)[/dim]' if dry_run else ''
    if remove:
        console.print(f'[yellow]removed[/yellow] all memgit hooks from {settings_path}{suffix}')
        return
    console.print(f'[green]✓[/green] memgit hooks installed in {settings_path}{suffix}')
    for event in changed:
        for inner in plan[event]:
            tag = ' [dim](async)[/dim]' if inner.get('async') else ''
            console.print(f'  [cyan]{event}[/cyan]  [dim]{inner["command"]}[/dim]{tag}')
    console.print('[dim]Resume at session start, relevant memories per prompt, '
                  'rule triggers checked before Bash and file writes, '
                  'context hints on file reads, compliance + capture guard + '
                  'sync at stop.[/dim]')


@setup.command('print-config')
@click.argument('tool', default='generic',
                type=click.Choice(['claude-code', 'claude-desktop', 'cursor', 'windsurf', 'continue', 'gemini-cli', 'generic']))
def setup_print_config(tool):
    """Print the config snippet to copy-paste manually.

    Useful when you need to edit the config yourself or when auto-setup fails.
    """
    entry = _mcp_server_entry()

    if tool == 'continue':
        snippet = _json.dumps({'mcpServers': [{'name': 'memgit', **entry}]}, indent=2)
    else:
        snippet = _json.dumps({'mcpServers': {'memgit': entry}}, indent=2)

    console.print(f'\n[bold]Config snippet for {tool}:[/bold]\n')
    console.print(snippet)
    console.print('\n[dim]Merge this into your tool\'s config file.[/dim]')


if __name__ == '__main__':
    # Required for the `python -m memgit.cli` fallback used by _memgit_cmd();
    # without it the module imports and exits silently.
    cli()


# ── pro (licence-key entitlement via Polar; no extra, no telemetry) ──────────

@cli.group(invoke_without_command=True)
@click.pass_context
def pro(ctx):
    """memgit Pro — activate, inspect or remove a licence key.

    Pro unlocks the hosted sync layer (memgit cloud) and future paid features.
    The free CLI, store and MCP server are MIT and never gated. The only bytes
    that leave this machine are the key and memgit's public organisation id,
    sent to Polar's validation endpoint; no memory content is ever sent.
    """
    if ctx.invoked_subcommand is None:
        ctx.invoke(pro_status)


@pro.command('activate')
@click.argument('key')
@click.option('--no-cloud', is_flag=True, help='Do not also attach the key to a logged-in memgit cloud account')
def pro_activate(key, no_cloud):
    """Store KEY and validate it with Polar. Buy one at memgit.dev/#pricing."""
    from . import license as lic_mod
    from datetime import datetime, timezone
    key = key.strip()
    if len(key) < 8:
        console.print('[red]✗[/red] that does not look like a licence key')
        sys.exit(2)
    lic = lic_mod.License(key=key)
    now = datetime.now(timezone.utc)
    lic = lic_mod.refresh(lic, now=now, force=True)
    if lic.status == 'granted':
        lic_mod.write(lic)
        console.print(f'[green]✓[/green] memgit Pro activated for key {lic.masked}'
                      + (f' ({lic.customer_email})' if lic.customer_email else ''))
        if lic.expires_at:
            console.print(f'  [dim]expires {lic.expires_at}[/dim]')
    elif lic.status in ('revoked', 'disabled', 'invalid'):
        console.print(f'[red]✗[/red] key {lic.masked} was rejected: {lic.error or lic.status}')
        console.print('  [dim]Keys are issued by Polar on purchase and shown in your purchases page.[/dim]')
        sys.exit(1)
    else:  # unknown — offline or provider down: keep the key, verify on next run
        lic.status = 'none'
        lic_mod.write(lic)
        console.print(f'[yellow]![/yellow] could not reach the licence service ({lic.error}); '
                      f'key {lic.masked} saved and will be verified on the next run')
    if not no_cloud and lic.status == 'granted':
        _pro_attach_cloud(key)


def _pro_attach_cloud(key: str) -> None:
    """Best-effort: if this store is logged in to memgit cloud, tell the API about
    the key so the hosted side unlocks too. Silent when not logged in."""
    try:
        from .cloud.state import CloudState
        from .repo import Repository
        repo = Repository.find()
        if repo is None:
            return
        cstate = CloudState(repo.path)
        creds = cstate.creds
        if not creds.get('access'):
            return
        from .cloud.client import ApiClient, DEFAULT_API_URL
        import os as _os
        api_url = _os.environ.get('MEMGIT_CLOUD_API') or creds.get('api_url') or DEFAULT_API_URL
        api = ApiClient(api_url, cstate)
        api._check(api._request('POST', '/v1/billing/polar/activate', json={'license_key': key}))
        console.print('[green]✓[/green] memgit cloud account upgraded to Pro')
    except Exception as e:  # never let the hosted side break local activation
        console.print(f'[dim]cloud: not attached ({str(e)[:80]}) — run `memgit cloud login` then re-activate[/dim]')


@pro.command('status')
@click.option('--json', 'fmt_json', is_flag=True, help='JSON output')
@click.option('--offline', is_flag=True, help='Answer from the cache only; never touch the network')
def pro_status(fmt_json, offline):
    """Show whether this machine is entitled to memgit Pro."""
    from . import license as lic_mod
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    lic = lic_mod.read()
    if lic.key and not offline and lic.needs_recheck(now):
        lic = lic_mod.refresh(lic, now=now)
        if lic.source == 'file':
            try:
                lic_mod.write(lic)
            except OSError:
                pass
    ent = lic.is_entitled(now)
    if fmt_json:
        import json as _j
        print(_j.dumps({'entitled': ent, 'key': lic.masked, 'status': lic.status,
                        'validated_at': lic.validated_at, 'expires_at': lic.expires_at,
                        'source': lic.source, 'error': lic.error}))
        return
    if not lic.key:
        console.print('[bold]memgit Free[/bold] — no licence key. '
                      f'Pro (hosted E2E sync across machines and teams): {lic_mod.PRO_URL}')
        return
    tier = '[green]memgit Pro[/green]' if ent else '[yellow]memgit Free (key not entitled)[/yellow]'
    console.print(f'{tier}  key {lic.masked}  status {lic.status}'
                  f'{"  via $MEMGIT_LICENSE_KEY" if lic.source != "file" else ""}')
    if lic.validated_at:
        console.print(f'  [dim]last verified {lic.validated_at}[/dim]')
    if lic.expires_at:
        console.print(f'  [dim]expires {lic.expires_at}[/dim]')
    if lic.error:
        console.print(f'  [yellow]{lic.error}[/yellow]')


@pro.command('deactivate')
def pro_deactivate():
    """Remove the stored licence key from this machine."""
    from . import license as lic_mod
    if lic_mod.clear():
        console.print('[green]✓[/green] licence key removed; memgit is back on the Free tier')
    else:
        console.print('[dim]no licence key was stored[/dim]')


# ── setup tips by email ───────────────────────────────────────────────────────

TIPS_URL = 'https://memgit.dev/api/tips'


@cli.command('tips')
@click.argument('email')
def tips_cmd(email):
    """Get memgit setup tips by email: four short emails over ten days.

    Sends EMAIL to memgit.dev, which emails a confirmation link. Nothing more is
    sent until you click it, and every tip has a one-click unsubscribe link.
    """
    import httpx
    import os
    url = os.environ.get('MEMGIT_TIPS_URL', TIPS_URL)
    try:
        r = httpx.post(url, json={'email': email, 'source': 'cli'}, timeout=20.0,
                       headers={'User-Agent': f'memgit-cli/{_version}'})
        data = r.json()
    except Exception as e:  # noqa: BLE001
        console.print(f'[red]could not reach memgit.dev[/red] ({type(e).__name__}). '
                      f'You can sign up at https://memgit.dev/tips instead.')
        raise SystemExit(1)
    msg = data.get('message') or ('Check your inbox.' if data.get('ok') else 'Please try again.')
    if data.get('ok'):
        console.print(f'[green]✓[/green] {msg}')
    else:
        console.print(f'[yellow]{msg}[/yellow]')
        raise SystemExit(1)


# ── cloud offer switch ────────────────────────────────────────────────────────

@click.group('hint', invoke_without_command=True)
@click.pass_context
def _hint_group(ctx):
    """The one-line memgit cloud offer in the session digest: status, on, off.

    It is decided from this store alone and sends nothing anywhere. It never
    shows once this store is logged in or linked, or with MEMGIT_NO_SYNC_HINT=1.
    """
    if ctx.invoked_subcommand is None:
        ctx.invoke(_hint_status)


@_hint_group.command('status')
def _hint_status():
    """Whether the offer can show, and which ones already have."""
    repo = _require_repo()
    from .synchint import read_state, cloud_connected, _off_by_env
    data = read_state(repo.path)
    if _off_by_env():
        why = 'off (MEMGIT_NO_SYNC_HINT is set)'
    elif data.get('off'):
        why = 'off (memgit cloud hint on turns it back on)'
    elif cloud_connected(repo.path):
        why = 'not shown: this store is connected to memgit cloud'
    else:
        why = 'on'
    console.print(f'cloud hint: {why}')
    shown = ', '.join(data.get('shown') or []) or 'none'
    console.print(f'[dim]already shown: {shown}[/dim]')


@_hint_group.command('off')
def _hint_off():
    """Never show the memgit cloud offer for this store."""
    repo = _require_repo()
    from .synchint import set_off
    set_off(repo.path, True)
    console.print('[yellow]cloud hint off[/yellow] for this store')


@_hint_group.command('on')
def _hint_on():
    """Allow the offer again (each trigger still shows at most once)."""
    repo = _require_repo()
    from .synchint import set_off
    set_off(repo.path, False)
    console.print('[green]cloud hint on[/green] for this store')


# ── rules: what the agent may and may not do, per repository or per team ─────

@cli.group('rules', invoke_without_command=True)
@click.pass_context
def _rules_group(ctx):
    """Enforced rules: list them, or add one for this repository or the whole team.

    A rule with --path or --command is checked on every matching tool call by the
    PreToolUse gate (memgit setup hooks): a critical rule refuses the call and says why.
    --team shares it with every repository of this repository's organisation.
    """
    if ctx.invoked_subcommand is None:
        ctx.invoke(_rules_list)


@_rules_group.command('list')
@click.option('--all', 'show_all', is_flag=True, help='Include rules from every project.')
def _rules_list(show_all):
    """Rules that apply here: enforced ones first, then always-apply ones."""
    from .links import filter_active
    from .project import memory_affinity
    repo = _require_repo()
    project = _current_project()
    rows = []
    for m in filter_active(repo.list()):
        if m.unverified or not (m.triggers or (m.priority == 3 and m.type_code in ('fb', 'cn'))):
            continue
        aff = memory_affinity(m, project) if project else 0
        if not show_all and m.project and aff < 1:
            continue
        scope = ('team' if (m.extra or {}).get('SHARE') == 'org' else
                 'global' if not m.project else 'repo')
        if scope == 'team' and project and aff == 1:
            scope = 'team (shared)'
        how = 'refuses' if m.triggers and m.priority == 3 and m.type_code in ('fb', 'cn') else (
              'reminds' if m.triggers else 'always shown')
        rows.append((0 if m.triggers else 1, -m.priority, m.slug, scope, how, m))
    if not rows:
        console.print('[dim]no rules here yet. Add one: memgit rules add <slug> "<rule>" '
                      '--path "migrations/*.sql" [--team][/dim]')
        return
    for _, _, slug, scope, how, m in sorted(rows):
        trig = '; '.join(', '.join(f'{k} {v}' for k, v in tr.items() if k in ('path', 'command', 'cwd'))
                         for tr in (m.triggers or []))
        console.print(f'[bold]{slug}[/bold]  [dim]{scope} · {how}[/dim]')
        console.print(f'  {m.rule}')
        if trig:
            console.print(f'  [dim]on: {trig}[/dim]')


@_rules_group.command('add')
@click.argument('slug')
@click.argument('rule')
@click.option('--path', 'paths', multiple=True, help='Glob of files the rule governs (Write/Edit).')
@click.option('--command', 'commands', multiple=True, help='Regex of shell commands the rule governs.')
@click.option('--why', '-w', default=None, help='Why the rule exists; shown with the refusal.')
@click.option('--team', is_flag=True,
              help="Share it with every repository of this repository's organisation.")
@click.option('--remind', is_flag=True,
              help='Remind instead of refusing: the call goes through with the rule attached.')
def _rules_add(slug, rule, paths, commands, why, team, remind):
    """Add or replace a rule. Without --path or --command it is always shown, not enforced."""
    from .gate import validate_triggers
    repo = _require_repo()
    project = _current_project()
    triggers, problems = validate_triggers([{'path': p} for p in paths] +
                                           [{'command': c} for c in commands])
    if problems:
        err.print('[red]rule not saved:[/red] ' + '; '.join(problems))
        sys.exit(1)
    m = Mnemonic(type_code='cn', slug=slug, timestamp=datetime.now(timezone.utc), rule=rule,
                 why=why, project=project, priority=2 if remind else 3)
    if triggers:
        m.triggers = triggers
    org = None
    if team:
        org = _team_org_or_exit(project)
        m.extra = {'SHARE': 'org'}
    repo.add(m)
    ck = repo.commit(message=f'rules: {slug}', trigger='explicit')
    where = f'every repository under {org}' if org else (project or 'every project')
    kind = ('refused' if triggers and not remind else 'reminded' if triggers else 'always shown')
    console.print(f'[green]saved rule[/green] {slug}: {kind} in {where}'
                  + (f'  [dim]checkpoint {ck[:8]}[/dim]' if ck else ''))
    if triggers and not (Path.home() / '.claude' / 'settings.json').exists():
        console.print('[dim]Enforcement runs in the Claude Code hook: memgit setup hooks.[/dim]')


# ── memory packs ──────────────────────────────────────────────────────────────

@cli.group('pack')
def _pack_group():
    """Signed memory packs: share rules, conventions and know-how between teams.

    Installed memories arrive unverified: searchable, never in the core guide, the
    always-apply rules or the action gate until you run memgit verify <slug>.
    """


@_pack_group.command('keygen')
def _pack_keygen():
    """Make this machine's pack signing key (once). Prints its fingerprint."""
    from . import packs
    created = not packs._key_path().exists()
    key = packs.signing_key(create=True)
    console.print(('[green]created[/green] ' if created else 'signing key ')
                  + f'{packs.fingerprint(packs.public_key_b64(key))}  [dim]{packs._key_path()}[/dim]')


@_pack_group.command('create')
@click.argument('name')
@click.option('--version', 'version', required=True, help='MAJOR.MINOR.PATCH')
@click.option('--tag', 'tags', multiple=True, help='Pack memories carrying this tag.')
@click.option('--slug', 'slugs', multiple=True, help='Pack this memory (repeatable).')
@click.option('--description', '-d', default='', help='One line for the index.')
@click.option('--author', default='', help='Shown with the pack.')
@click.option('--output', '-o', default=None, help='File to write (default NAME-VERSION.mgpack.json).')
def _pack_create(name, version, tags, slugs, description, author, output):
    """Sign the chosen memories of this project into one pack file."""
    import json
    from . import packs
    from .links import filter_active
    repo = _require_repo()
    pool = [m for m in filter_active(repo.list()) if not m.unverified
            and not (m.extra or {}).get('PACK')]
    chosen = [m for m in pool if m.slug in slugs or set(tags) & set(m.tags or [])]
    try:
        pack = packs.create(chosen, name, version, description, author)
    except packs.PackError as exc:
        err.print(f'[red]{exc}[/red]')
        sys.exit(1)
    out = Path(output or f'{name}-{version}.mgpack.json')
    out.write_text(json.dumps(pack, indent=1, ensure_ascii=False) + '\n', encoding='utf-8')
    console.print(f'[green]signed[/green] {name} {version}: {len(pack["memories"])} memories, '
                  f'key {packs.fingerprint(pack["public_key"])}, sha256 {packs.sha256(pack)[:16]}  '
                  f'[dim]{out}[/dim]')


@_pack_group.command('verify')
@click.argument('source')
def _pack_verify(source):
    """Check a pack file or https URL without installing it."""
    from . import packs
    try:
        pack = packs.load(source)
        fp = packs.verify(pack)
    except (packs.PackError, OSError) as exc:
        err.print(f'[red]not valid:[/red] {exc}')
        sys.exit(1)
    console.print(f'[green]valid[/green] {pack["name"]} {pack["version"]}: '
                  f'{len(pack["memories"])} memories, signed by {fp}, sha256 {packs.sha256(pack)[:16]}')


@_pack_group.command('install')
@click.argument('source')
@click.option('--global', 'is_global', is_flag=True, help='Apply in every project, not only this one.')
@click.option('--replace-key', is_flag=True, help='Accept a new signing key for a pack installed before.')
def _pack_install(source, is_global, replace_key):
    """Install a pack by index name, file path or https URL. Memories arrive unverified."""
    from . import packs
    repo = _require_repo()
    project = None if is_global else _current_project()
    try:
        if '/' in source or source.endswith('.json'):
            pack, how = packs.load(source), source
        else:
            pack, entry = packs.from_index(source)
            how = entry.get('url', source)
        row = packs.install(repo, pack, project, replace_key=replace_key, source=how)
    except (packs.PackError, OSError) as exc:
        err.print(f'[red]not installed:[/red] {exc}')
        sys.exit(1)
    console.print(f'[green]installed[/green] {row["name"]} {row["version"]}: {row["count"]} memories, '
                  f'signed by {row["key"]}, all unverified')
    console.print(f'[dim]Read them with memgit pack show {row["name"]}, then promote the ones '
                  'you trust: memgit verify <slug>[/dim]')


@_pack_group.command('list')
def _pack_list():
    """Packs installed in this store."""
    from . import packs
    rows = packs.installed(_require_repo())
    if not rows:
        console.print('[dim]no packs installed. memgit pack search[/dim]')
    for r in rows:
        console.print(f'[bold]{r["name"]}[/bold] {r["version"]}  {r["count"]} memories  '
                      f'key {r["key"]}  [dim]{r.get("project") or "global"} · {r["installed_at"][:10]}[/dim]')


@_pack_group.command('show')
@click.argument('name')
def _pack_show(name):
    """The memories an installed pack brought, and whether each is promoted yet."""
    from . import packs
    repo = _require_repo()
    row = next((r for r in packs.installed(repo) if r['name'] == name), None)
    if row is None:
        err.print(f'[red]{name} is not installed[/red]')
        sys.exit(1)
    console.print(f'[bold]{name}[/bold] {row["version"]}  key {row["key"]}')
    for slug in row.get('slugs', []):
        m = repo.get(slug)
        if m is None:
            continue
        state = '[yellow]unverified[/yellow]' if m.unverified else '[green]promoted[/green]'
        enforce = '  [dim]enforced once promoted[/dim]' if m.triggers and m.unverified else ''
        console.print(f'  {slug}  {state}{enforce}')
        console.print(f'    {m.rule}')


@_pack_group.command('search')
@click.argument('term', required=False, default='')
def _pack_search(term):
    """Packs in the public index (memgit.dev/packs)."""
    from . import packs
    try:
        rows = packs.read_index()
    except Exception as exc:
        err.print(f'[red]index not read:[/red] {exc}')
        sys.exit(1)
    t = term.lower()
    hits = [r for r in rows if not t or t in (r.get('name', '') + ' ' + r.get('description', '')).lower()]
    for r in hits:
        console.print(f'[bold]{r.get("name")}[/bold] {r.get("version", "")}  {r.get("description", "")}  '
                      f'[dim]key {r.get("key", "?")}[/dim]')
    if not hits:
        console.print('[dim]no pack matches[/dim]')


@_pack_group.command('remove')
@click.argument('name')
def _pack_remove(name):
    """Take a pack's memories out of the index. Their history stays in the store."""
    from . import packs
    try:
        n = packs.uninstall(_require_repo(), name)
    except packs.PackError as exc:
        err.print(f'[red]{exc}[/red]')
        sys.exit(1)
    console.print(f'[yellow]removed[/yellow] {name}: {n} memories out of the index')


# ── memory BOM ────────────────────────────────────────────────────────────────

@cli.command('bom')
@click.option('--since', default=None, help="Window start: 24h, 7d or an ISO time (default 24h).")
@click.option('--format', 'fmt', type=click.Choice(['md', 'json', 'trailer']), default='md')
@click.option('--output', '-o', default=None, help='Write to a file instead of stdout.')
@click.option('--all-projects', is_flag=True, help='Every project, not only this one.')
def _bom(since, fmt, output, all_projects):
    """Memory bill of materials: what your agent was told while it worked.

    Lists each memory shown to the agent in the window (search, prompt recall, session
    start) at the content it had then, whether it came from this repository, the team or
    an installed pack, the rules that gated tool calls, and the installed packs. Add
    --format trailer to a commit message or pull request description.
    """
    import json
    from . import bom as _b
    repo = _require_repo()
    try:
        start = _b.parse_since(since)
    except ValueError:
        err.print('[red]--since takes 24h, 7d or an ISO time[/red]')
        sys.exit(1)
    data = _b.build(repo, start, project=None if all_projects else _current_project())
    text = (json.dumps(data, indent=1) + '\n' if fmt == 'json' else
            _b.trailer(data) + '\n' if fmt == 'trailer' else _b.markdown(data))
    if output:
        Path(output).write_text(text, encoding='utf-8')
        console.print(f'[green]wrote[/green] {output}  [dim]{data["digest"][:23]}[/dim]')
    else:
        click.echo(text, nl=False)


# ── opt-in install count ──────────────────────────────────────────────────────

@cli.group('count', invoke_without_command=True)
@click.pass_context
def _count_group(ctx):
    """Opt-in install count: status, on, off.

    With a yes, memgit sends a random id made on this machine, its version and how it was
    installed: once, then at most once a week. No memory, path, project or account.
    MEMGIT_NO_COUNT=1 or DO_NOT_TRACK=1 turns it off whatever was answered.
    """
    if ctx.invoked_subcommand is None:
        ctx.invoke(_count_status)


@_count_group.command('status')
def _count_status():
    """Whether this machine is counted."""
    from . import count
    if count.disabled_by_env():
        console.print('install count: off (MEMGIT_NO_COUNT or DO_NOT_TRACK is set)')
    elif count.enabled():
        console.print('install count: on (memgit count off stops it)')
    elif count.answered():
        console.print('install count: off (memgit count on turns it on)')
    else:
        console.print('install count: off, not asked yet (memgit count on turns it on)')


@_count_group.command('on')
def _count_on():
    """Count this install."""
    from . import count
    count.set_answer(True, wait=True)
    console.print('[green]install count on[/green]')


@_count_group.command('off')
def _count_off():
    """Stop counting this install. Nothing more is sent."""
    from . import count
    count.set_answer(False)
    console.print('[yellow]install count off[/yellow]')


# ── cloud (E2E-encrypted team sync — optional extra) ──────────────────────────

try:
    from .cloud.commands import cloud as _cloud_group
    cli.add_command(_cloud_group)
    _cloud_group.add_command(_hint_group)
except Exception:
    # extras missing or broken — plain memgit must keep working untouched
    @cli.group()
    def cloud():
        """E2E-encrypted team sync — its dependencies failed to import; reinstall memgit."""

    @cloud.command('setup', help="Show how to enable cloud sync.")
    def _cloud_setup_hint():
        console.print("Cloud sync could not load pynacl or httpx. Reinstall:  [bold]pip install --upgrade --force-reinstall memgit[/bold]")

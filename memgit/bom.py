"""Memory bill of materials: which memories and rules an agent worked from.

A software bill of materials lists the components a build used. A memory BOM lists the
memories an agent was shown while it did a piece of work, each at the exact content it had
then (its sha), where it came from (this repository, the team, or an installed pack, with the
pack's version and signing key), and the rules that gated its tool calls. A reviewer can then
see what the agent was told before trusting what it wrote, and a team can trace a bad change
back to a bad memory.

The journal is a sidecar like the usage ledger: .memgit/cache/served.jsonl, one line per
memory each time it is shown (search, prompt recall, session resume), capped in size. It never
leaves the machine; memgit bom reads it.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Optional

_JOURNAL = 'served.jsonl'
MAX_BYTES = 4 * 1024 * 1024
KEEP_BYTES = 2 * 1024 * 1024
FORMAT = 'memgit-bom/1'


def _journal(repo) -> Path:
    d = repo.path / 'cache'
    d.mkdir(parents=True, exist_ok=True)
    return d / _JOURNAL


def record_served(repo, mnemonics: Iterable, via: str, project: Optional[str] = None,
                  now: Optional[datetime] = None) -> None:
    """Append one line per memory shown to the agent. Best-effort, never raises."""
    try:
        ts = (now or datetime.now(timezone.utc)).isoformat()
        lines = []
        for m in mnemonics:
            slug = getattr(m, 'slug', None)
            if not slug:
                continue
            lines.append(json.dumps({'ts': ts, 'slug': slug, 'sha': getattr(m, 'sha', None) or '',
                                     'via': via, 'project': project or ''}))
        if not lines:
            return
        p = _journal(repo)
        with p.open('a', encoding='utf-8') as f:
            f.write('\n'.join(lines) + '\n')
        if p.stat().st_size > MAX_BYTES:
            data = p.read_bytes()[-KEEP_BYTES:]
            p.write_bytes(data[data.find(b'\n') + 1:])
    except Exception:
        pass


def read_served(repo, since: datetime, until: Optional[datetime] = None) -> list[dict]:
    until = until or datetime.now(timezone.utc)
    out = []
    try:
        text = _journal(repo).read_text(encoding='utf-8')
    except OSError:
        return out
    for line in text.splitlines():
        try:
            row = json.loads(line)
            ts = datetime.fromisoformat(row['ts'])
        except (ValueError, KeyError, TypeError):
            continue
        if since <= ts <= until:
            out.append(row)
    return out


def _source(m, project: Optional[str]) -> str:
    from .project import memory_affinity, project_affinity
    extra = getattr(m, 'extra', None) or {}
    if extra.get('PACK'):
        return f"pack:{extra['PACK']}"
    if not m.project:
        return 'global'
    if project and project_affinity(m.project, project) >= 1:
        return 'repository'
    if project and memory_affinity(m, project) == 1:
        return 'team'
    return 'other-project'


def build(repo, since: datetime, until: Optional[datetime] = None,
          project: Optional[str] = None) -> dict:
    """The BOM for a time window, as a plain dict ready for JSON."""
    until = until or datetime.now(timezone.utc)
    served = read_served(repo, since, until)
    if project:
        served = [r for r in served if not r.get('project') or r['project'] == project]
    by_slug: dict[str, dict] = {}
    for r in served:
        e = by_slug.setdefault(r['slug'], {'slug': r['slug'], 'shas': [], 'via': [],
                                           'times_shown': 0, 'first_shown': r['ts']})
        e['times_shown'] += 1
        if r.get('sha') and r['sha'] not in e['shas']:
            e['shas'].append(r['sha'])
        if r.get('via') and r['via'] not in e['via']:
            e['via'].append(r['via'])
    current = {m.slug: m for m in repo.list()}
    memories = []
    for slug, e in sorted(by_slug.items()):
        m = current.get(slug)
        row = {**e, 'type': m.type_code if m else None, 'priority': m.priority if m else None,
               'rule': (m.rule or '')[:200] if m else None,
               'verified': (not m.unverified) if m else None,
               'source': _source(m, project) if m else 'removed',
               'changed_since': bool(m and m.sha and e['shas'] and m.sha not in e['shas'])}
        memories.append(row)

    from .gate import read_log
    rules: dict[str, dict] = {}
    gate_dir = repo.path / 'cache' / 'action-gate'
    sessions = []
    try:
        sessions = [f.name for f in gate_dir.iterdir()
                    if since.timestamp() <= f.stat().st_mtime <= until.timestamp() + 60]
    except OSError:
        pass
    for sid in sessions:
        for entry in read_log(repo, sid):
            for slug in entry.get('slugs') or []:
                r = rules.setdefault(slug, {'slug': slug, 'decisions': {}})
                d = entry.get('decision') or 'unknown'
                r['decisions'][d] = r['decisions'].get(d, 0) + 1

    from .packs import installed
    packs = [{'name': p['name'], 'version': p['version'], 'key': p['key'], 'sha256': p['sha256'],
              'memories': p.get('count', 0)} for p in installed(repo)]

    bom = {
        'format': FORMAT,
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'window': {'from': since.isoformat(), 'to': until.isoformat()},
        'project': project or '',
        'store_head': (repo.head_sha() or '')[:16],
        'memories': memories,
        'rules_enforced': sorted(rules.values(), key=lambda r: r['slug']),
        'packs': packs,
    }
    bom['digest'] = 'sha256:' + hashlib.sha256(json.dumps(
        {k: bom[k] for k in ('memories', 'rules_enforced', 'packs')}, sort_keys=True).encode()).hexdigest()
    return bom


def trailer(bom: dict) -> str:
    """One line for a commit message or pull request: Memory-BOM: <digest> (<counts>)."""
    n = len(bom['memories'])
    team = sum(1 for m in bom['memories'] if m['source'] == 'team')
    packs = sum(1 for m in bom['memories'] if str(m['source']).startswith('pack:'))
    return (f"Memory-BOM: {bom['digest'][:23]} ({n} memories, {team} from the team, "
            f"{packs} from packs, {len(bom['rules_enforced'])} rules enforced)")


def markdown(bom: dict) -> str:
    lines = [f"# Memory BOM ({bom['window']['from'][:16]} to {bom['window']['to'][:16]})", '',
             f"Store head {bom['store_head'] or 'none'} · {bom['digest']}", '']
    if bom['packs']:
        lines += ['## Installed packs', '']
        lines += [f"- {p['name']} {p['version']} (key {p['key']}, {p['memories']} memories)" for p in bom['packs']]
        lines.append('')
    lines += ['## Memories shown to the agent', '']
    if not bom['memories']:
        lines.append('None in this window.')
    for m in bom['memories']:
        flag = ' (changed since)' if m['changed_since'] else ''
        unv = '' if m['verified'] in (True, None) else ' (unverified)'
        lines.append(f"- {m['slug']} [{m['source']}{unv}] shown {m['times_shown']}x via "
                     f"{', '.join(m['via'])}{flag}: {m['rule'] or ''}")
    if bom['rules_enforced']:
        lines += ['', '## Rules that gated tool calls', '']
        for r in bom['rules_enforced']:
            lines.append(f"- {r['slug']}: " + ', '.join(f'{k} {v}' for k, v in sorted(r['decisions'].items())))
    return '\n'.join(lines) + '\n'


def parse_since(value: Optional[str]) -> datetime:
    """'24h', '7d', an ISO time, or None for the last 24 hours."""
    now = datetime.now(timezone.utc)
    if not value:
        return now - timedelta(hours=24)
    v = value.strip().lower()
    if v[:-1].isdigit() and v[-1] in 'hd':
        n = int(v[:-1])
        return now - (timedelta(hours=n) if v[-1] == 'h' else timedelta(days=n))
    ts = datetime.fromisoformat(value)
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)

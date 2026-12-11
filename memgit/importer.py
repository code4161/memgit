"""Import memories from external sources into memgit."""

from __future__ import annotations
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .models import Mnemonic

TYPE_MAP = {
    'feedback': 'fb',
    'user': 'us',
    'project': 'pj',
    'reference': 'rf',
    'convention': 'cn',
    'lesson': 'lx',
    'core': 'co',
}

PRIORITY_MAP = {
    'low': 1, 'medium': 2, 'high': 3, 'critical': 3,
    '1': 1, '2': 2, '3': 3,
}

# Longest body we keep. Generous — the point is losslessness — but bounded
# so a pathological file can't bloat the store.
BODY_MAX_CHARS = 32_000


# Label derivation lives in memgit.project; re-exported here because callers
# historically import it from the importer.
from .project import project_label_from_path  # noqa: F401
from .project import project_label_from_munged as _project_label_from_munged


def from_claude_code(memory_dir: Path = None) -> list[Mnemonic]:
    """Import all Claude Code markdown memory files.

    Searches `~/.claude/projects/*/memory/*.md` by default,
    or a specific directory if provided. Each memory is tagged with the
    project it came from (derived from the projects/ dir name).
    """
    if memory_dir is not None:
        dirs = [memory_dir]
    else:
        base = Path.home() / '.claude' / 'projects'
        if not base.exists():
            return []
        dirs = [d / 'memory' for d in sorted(base.iterdir()) if (d / 'memory').is_dir()]

    mnemonics = []
    for d in dirs:
        project = _project_label_from_munged(d.parent.name)
        for md_file in sorted(d.glob('*.md')):
            if md_file.name.upper() == 'MEMORY.MD':
                continue  # skip index files
            m = _parse_md(md_file, project=project)
            if m:
                mnemonics.append(m)
    return mnemonics


def from_markdown_file(path: Path, project: Optional[str] = None) -> Optional[Mnemonic]:
    """Import a single Claude Code markdown memory file."""
    return _parse_md(path, project=project)


def from_toon_file(path: Path) -> list[Mnemonic]:
    """Import mnemonics from a .toon file."""
    from .toon import parse_toon
    text = path.read_text(encoding='utf-8')
    objs = parse_toon(text)
    return [o for o in objs if isinstance(o, Mnemonic)]


def _parse_md(path: Path, project: Optional[str] = None) -> Optional[Mnemonic]:
    try:
        text = path.read_text(encoding='utf-8')
    except Exception:
        return None

    if not text.startswith('---'):
        return None
    end = text.find('---', 3)
    if end == -1:
        return None

    frontmatter = text[3:end].strip()
    body = text[end + 3:].strip()

    # Parse frontmatter (simple line-by-line, handles nested metadata block)
    fm: dict[str, str] = {}
    for line in frontmatter.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith('#'):
            continue
        if ':' in stripped:
            k, v = stripped.split(':', 1)
            fm[k.strip()] = v.strip()

    # Frontmatter names sometimes contain spaces/odd chars — slugify, or the
    # entry is unparseable in the space-delimited index and silently vanishes.
    slug = re.sub(r'[^A-Za-z0-9_-]+', '-', fm.get('name', path.stem)).strip('-')
    if not slug:
        slug = re.sub(r'[^A-Za-z0-9_-]+', '-', path.stem).strip('-') or None
    if not slug:
        return None
    desc = fm.get('description', '')
    type_str = fm.get('type', 'feedback')
    type_code = TYPE_MAP.get(type_str, 'fb')
    priority = PRIORITY_MAP.get(fm.get('priority', '').lower(), 2)

    # Tags: explicit frontmatter tags, else derived from the project label
    tags_raw = fm.get('tags', '')
    tags = [t.strip().lower() for t in re.split(r'[,\s]+', tags_raw) if t.strip()]
    if not tags and project:
        tags = [w.lower() for w in project.split('-') if len(w) > 2][:4]

    # Extract WHY and WHEN from body (bold labels)
    why_m = re.search(r'\*\*Why:\*\*\s*(.+?)(?=\n\n|\*\*|$)', body, re.DOTALL)
    when_m = re.search(r'\*\*How to apply:\*\*\s*(.+?)(?=\n\n|\*\*|$)', body, re.DOTALL)
    why = why_m.group(1).strip() if why_m else None
    when = when_m.group(1).strip() if when_m else None

    # Rule = compact one-liner: first paragraph before any ** sections
    rule_text = re.split(r'\n\*\*|\n\n', body)[0].strip()
    rule = rule_text or desc or slug
    rule = ' '.join(rule.split('\n')).strip()

    # Body = the FULL original content, kept lossless. Only stored when it
    # carries more than the rule line already does.
    full_body = body.strip()
    if len(full_body) > BODY_MAX_CHARS:
        full_body = full_body[:BODY_MAX_CHARS] + '\n…[truncated at 32k chars]'
    if len(full_body) <= len(rule) + 20:
        full_body = None

    # Timestamp from file mtime
    try:
        mtime = path.stat().st_mtime
        timestamp = datetime.fromtimestamp(mtime, tz=timezone.utc)
    except Exception:
        timestamp = datetime.now(timezone.utc)

    if not slug:
        return None

    return Mnemonic(
        type_code=type_code,
        slug=slug,
        timestamp=timestamp,
        rule=rule[:400] if rule else desc,
        why=why[:300] if why else None,
        when=when[:300] if when else None,
        desc=desc[:200] if desc else None,
        body=full_body,
        project=project,
        priority=priority,
        tags=tags,
        source=str(path),
    )


# ── claude-mem ───────────────────────────────────────────────────────────────
# claude-mem keeps observations in SQLite at ~/.claude-mem/claude-mem.db
# (docs/public/architecture/database.mdx in thedotmack/claude-mem). Columns
# differ across its versions, so each one is read only if it exists, and the
# file is opened read-only so an import can never change claude-mem's data.
CLAUDE_MEM_DB = Path.home() / '.claude-mem' / 'claude-mem.db'
CLAUDE_MEM_DURABLE = ('decision', 'bugfix', 'discovery')
CLAUDE_MEM_TYPE = {'decision': 'pj', 'bugfix': 'lx', 'discovery': 'rf',
                   'feature': 'pj', 'refactor': 'pj', 'change': 'pj'}


def _json_list(v) -> list[str]:
    import json
    if not v:
        return []
    try:
        x = json.loads(v)
    except (ValueError, TypeError):
        return [s.strip() for s in str(v).split(',') if s.strip()]
    if isinstance(x, list):
        return [str(i).strip() for i in x if str(i).strip()]
    return [str(x)]


def from_claude_mem(db_path: Path = None, types: Optional[tuple] = CLAUDE_MEM_DURABLE,
                    project: Optional[str] = None) -> list[Mnemonic]:
    """Read claude-mem observations as unverified memories. types=None takes every type."""
    import sqlite3
    path = Path(db_path or CLAUDE_MEM_DB).expanduser()
    if not path.is_file():
        return []
    con = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
    try:
        cols = {r[1] for r in con.execute('PRAGMA table_info(observations)')}
        if not cols:
            return []
        want = ['id', 'project', 'type', 'title', 'subtitle', 'narrative', 'text', 'facts',
                'concepts', 'files_modified', 'created_at_epoch']
        have = [c for c in want if c in cols]
        rows = con.execute(f'SELECT {", ".join(have)} FROM observations ORDER BY '
                           + ('created_at_epoch' if 'created_at_epoch' in cols else 'rowid')).fetchall()
    finally:
        con.close()
    out: list[Mnemonic] = []
    for row in rows:
        r = dict(zip(have, row))
        kind = (r.get('type') or '').lower()
        if types is not None and kind not in types:
            continue
        if project and (r.get('project') or '') != project:
            continue
        title = (r.get('title') or '').strip()
        sub = (r.get('subtitle') or '').strip()
        narrative = (r.get('narrative') or r.get('text') or '').strip()
        rule = ' '.join((f'{title}: {sub}' if title and sub else title or sub or narrative[:200]).split())
        if not rule:
            continue
        facts = _json_list(r.get('facts'))
        body_parts = [narrative] if narrative else []
        if facts:
            body_parts.append('Facts:\n' + '\n'.join(f'- {f}' for f in facts))
        files = _json_list(r.get('files_modified'))
        if files:
            body_parts.append('Files modified: ' + ', '.join(files[:20]))
        body = '\n\n'.join(body_parts) or None
        if body and len(body) > BODY_MAX_CHARS:
            body = body[:BODY_MAX_CHARS] + '\n…[truncated at 32k chars]'
        words = re.sub(r'[^a-z0-9]+', '-', (title or rule).lower()).strip('-')[:48].strip('-')
        slug = f"cmem-{r.get('id', len(out))}-{words}".rstrip('-')
        tags = ['claude-mem'] + ([kind] if kind else []) + [
            re.sub(r'[^a-z0-9-]+', '-', c.lower()).strip('-') for c in _json_list(r.get('concepts'))][:6]
        ts = r.get('created_at_epoch')
        try:
            when_ts = datetime.fromtimestamp(int(ts) / (1000 if int(ts) > 10**11 else 1), tz=timezone.utc)
        except (TypeError, ValueError):
            when_ts = datetime.now(timezone.utc)
        out.append(Mnemonic(
            type_code=CLAUDE_MEM_TYPE.get(kind, 'pj'), slug=slug, timestamp=when_ts,
            rule=rule[:300], priority=2 if kind in ('decision', 'bugfix') else 1,
            tags=[t for t in dict.fromkeys(tags) if t], body=body,
            project=r.get('project') or None, source='claude-mem', unverified=True,
        ))
    return out

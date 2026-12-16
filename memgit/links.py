"""Memory-to-memory relations: supersession, the entity index, and the tagmap.

Supersession is DERIVED, never stored as a tombstone: a slug is superseded iff
some memory currently in the index lists it in `supersedes`. Removing the
superseder automatically resurrects the superseded memory. The edge direction
is new→old (the correction event is when the writer knows both slugs).

The entity index and tagmap exist for one measured reason: injected context is
read in ~59-100%% of sessions while active memory queries happen in ~7%%. A
count ("6 more memories on '8a8f4ec'") plus the exact query to run is what
converts a passive reader into an active one — so the passive surfaces must
advertise what the active layer knows.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Iterable, Optional

from .models import Mnemonic


# ── supersession ──────────────────────────────────────────────────────────────

def superseded_slugs(mnemonics: Iterable[Mnemonic]) -> set[str]:
    """Slugs hidden because a LIVE memory supersedes them.

    Self-references never count (a memory cannot retire itself), and edges
    pointing at slugs not currently in the index are inert — they may refer
    to memories that will be synced in later, or that were removed.
    """
    live = {m.slug for m in mnemonics}
    out: set[str] = set()
    for m in mnemonics:
        for target in m.supersedes:
            if target in live and target != m.slug:
                out.add(target)
    return out


def filter_active(mnemonics: list[Mnemonic]) -> list[Mnemonic]:
    """Drop superseded memories — the default view for search/recall/resume.

    Applied BEFORE BM25 scoring so stale chain links neither consume rank
    slots nor distort the IDF-based recall threshold.
    """
    hidden = superseded_slugs(mnemonics)
    if not hidden:
        return list(mnemonics)
    return [m for m in mnemonics if m.slug not in hidden]


def superseded_by(slug: str, mnemonics: Iterable[Mnemonic]) -> list[str]:
    """Direct superseders of `slug` (usually one; forks are possible)."""
    return sorted(
        m.slug for m in mnemonics
        if slug in m.supersedes and m.slug != slug
    )


def resolve_head(slug: str, mnemonics: list[Mnemonic]) -> str:
    """Walk supersession edges from `slug` to the live head of its chain.

    Forks resolve to the newest-timestamp superseder; cycles terminate via
    the visited set (returning the newest node seen). A slug nothing
    supersedes is its own head.
    """
    by_slug = {m.slug: m for m in mnemonics}
    current = slug
    visited = {current}
    while True:
        heirs = [by_slug[s] for s in superseded_by(current, mnemonics)
                 if s in by_slug and s not in visited]
        if not heirs:
            return current
        newest = max(heirs, key=lambda m: m.timestamp)
        current = newest.slug
        visited.add(current)


def would_cycle(new_slug: str, targets: Iterable[str],
                mnemonics: list[Mnemonic]) -> list[str]:
    """Targets that would create a supersession cycle if `new_slug` claimed them.

    A cycle exists when a target's own supersedes-chain (transitively)
    reaches back to `new_slug`.
    """
    edges: dict[str, list[str]] = {m.slug: list(m.supersedes) for m in mnemonics}
    bad: list[str] = []
    for target in targets:
        stack = [target]
        seen: set[str] = set()
        while stack:
            cur = stack.pop()
            if cur == new_slug:
                bad.append(target)
                break
            if cur in seen:
                continue
            seen.add(cur)
            stack.extend(edges.get(cur, []))
    return bad


def validate_relations(slug: str, supersedes, related,
                       mnemonics: list[Mnemonic]) -> tuple[list[str], list[str], list[str]]:
    """Shared write-path validation for relation fields (MCP/CLI/HTTP).

    Returns (supersedes, related, warnings): self-references stripped, cycle
    edges DROPPED (never stored), unknown targets KEPT with a warning — the
    old memory may be synced in later, and an inert edge is harmless.
    """
    sup_list = [s for s in normalize_slug_list(supersedes) if s != slug]
    rel_list = [s for s in normalize_slug_list(related) if s != slug]
    warnings: list[str] = []
    if sup_list:
        live = {m.slug for m in mnemonics}
        cycles = set(would_cycle(slug, sup_list, mnemonics))
        for target in sup_list:
            if target in cycles:
                warnings.append(f"cycle rejected: {target} (edge dropped)")
            elif target not in live:
                warnings.append(f"unknown slug: {target} (kept)")
        sup_list = [s for s in sup_list if s not in cycles]
    return sup_list, rel_list, warnings


#: Token sets per (memory SHA, kind). Every save compared the new memory with every
#: stored one and re-tokenized each of them (issue 2). Content-addressed, so a key never
#: goes stale; bounded like the scorer's cache.
_TOK_CACHE: dict[tuple[str, str], object] = {}
_TOK_CACHE_MAX = 40000


def _cached_tokens(m, kind: str, make):
    sha = getattr(m, 'sha', None)
    if not sha:
        return make()
    key = (sha, kind)
    hit = _TOK_CACHE.get(key)
    if hit is None:
        if len(_TOK_CACHE) >= _TOK_CACHE_MAX:
            _TOK_CACHE.clear()
        hit = _TOK_CACHE[key] = make()
    return hit


def find_conflicts(new_m, existing: list[Mnemonic], scope_project=None,
                   min_overlap: float = 0.45, top_k: int = 3) -> list[tuple[str, float]]:
    """Live memories that likely DUPLICATE or CONFLICT with `new_m`.

    memgit has no automatic conflict detection: supersession is explicit and a
    concurrent write silently wins by recency. In a multi-writer store (several
    agents/hosts sharing one memory) that hides genuine collisions. This is the
    lightweight, operator-appropriate guard: on save, flag an existing memory
    that RESTATES `new_m` — same topic (shares a tag) AND heavy rule-token
    overlap (Jaccard >= min_overlap) — so it either duplicates or contradicts.
    The save path surfaces these to the WRITING AGENT, which decides in-session
    (supersede / relate / keep both). No silent overwrite, no manual-triage step.

    Deliberately quiet (materiality): same-slug (an update), already-superseded,
    and memories the writer already linked (supersedes/related) are excluded;
    candidates are scoped to the same project family + global. A high token
    Jaccard is required, so topical neighbours that merely share vocabulary do
    NOT fire. Returns [(slug, overlap)] best-first.
    """
    from .scorer import _tokenize
    from .project import project_affinity

    new_tokens = set(_tokenize(new_m.rule or ''))
    if not new_tokens:
        return []
    already = set(getattr(new_m, 'supersedes', []) or []) | set(
        getattr(new_m, 'related', []) or [])
    new_tags = {t.strip().lower() for t in (new_m.tags or []) if t.strip()}

    out: list[tuple[str, float]] = []
    for m in filter_active(existing):
        if m.slug == new_m.slug or m.slug in already:
            continue
        if scope_project and m.project and project_affinity(m.project, scope_project) < 1:
            continue
        m_tags = _cached_tokens(m, 'tags', lambda: frozenset(
            t.strip().lower() for t in (m.tags or []) if t.strip()))
        # materiality: when both carry tags, require a shared topic
        if new_tags and m_tags and not (new_tags & m_tags):
            continue
        m_tokens = _cached_tokens(m, 'rule', lambda: frozenset(_tokenize(m.rule or '')))
        if not m_tokens:
            continue
        union = len(new_tokens | m_tokens)
        overlap = len(new_tokens & m_tokens) / union if union else 0.0
        if overlap >= min_overlap:
            out.append((m.slug, round(overlap, 2)))
    out.sort(key=lambda so: -so[1])
    return out[:top_k]


#: Memory types that state how to behave. A new one is compared with the
#: existing ones, because two live rules pointing opposite ways is the case
#: supersession exists for and nothing else catches.
RULE_TYPES = ('fb', 'cn')
#: TF-IDF cosine floor for naming the nearest existing rule. Measured
#: 2026-10-23: the rule a new one replaced ranked FIRST in a 72-rule client
#: pool (0.146) but sat mid-distribution, and the same pair scored 0.053 in a
#: five-rule pool, so the absolute value says little. Rank is the signal; the
#: floor only drops pairs with almost nothing in common. That makes this a
#: "read this one" prompt on rule saves, never a claimed conflict.
NEAREST_RULE_MIN = 0.05


def nearest_rule(new_m, existing: list[Mnemonic], scope_project=None,
                 exclude: Optional[set] = None,
                 floor: float = NEAREST_RULE_MIN) -> Optional[tuple[str, float]]:
    """The live rule (fb/cn) closest to `new_m` by TF-IDF cosine, or None.

    BM25 is the wrong ruler here: with a whole rule as the query, every long
    rule scores high and the one being replaced ranked third. Cosine over
    rule + when, with IDF from the scoped rule pool, put it first. Only one
    is ever named, and only for rule saves, so the prompt stays rare enough
    to be read. Excludes the slug itself, anything already linked, and
    `exclude` (e.g. slugs the save already flagged as duplicates).
    """
    import math
    from collections import Counter
    from .scorer import content_tokens as _tokenize
    from .project import project_affinity

    if new_m.type_code not in RULE_TYPES:
        return None
    skip = {new_m.slug} | set(new_m.supersedes or []) | set(new_m.related or []) \
        | set(exclude or ())
    pool = [m for m in filter_active(existing)
            if m.type_code in RULE_TYPES and not m.unverified
            and m.slug != new_m.slug
            and (not scope_project or not m.project
                 or project_affinity(m.project, scope_project) >= 1)]
    if not pool:
        return None

    def toks(m):
        return _tokenize((m.rule or '') + ' ' + (m.when or ''))

    docs = {m.slug: _cached_tokens(m, 'rule_when', lambda m=m: tuple(toks(m))) for m in pool}
    new_toks = toks(new_m)
    if not new_toks:
        return None
    df: Counter = Counter()
    for t in docs.values():
        df.update(set(t))
    df.update(set(new_toks))
    n = len(pool) + 1

    def vec(tokens):
        tf = Counter(tokens)
        v = {t: (1 + math.log(c)) * math.log((n + 1) / (df[t] + 1))
             for t, c in tf.items()}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        return {t: x / norm for t, x in v.items()}

    q = vec(new_toks)
    best = None
    for m in pool:
        if m.slug in skip:
            continue
        d = vec(docs[m.slug])
        c = sum(x * d.get(t, 0.0) for t, x in q.items())
        if best is None or c > best[1] or (c == best[1] and m.slug < best[0]):
            best = (m.slug, c)
    if best is None or best[1] < floor:
        return None
    return best[0], round(best[1], 3)


def normalize_slug_list(value) -> list[str]:
    """Coerce a user/LLM-supplied relation field into a clean slug list.

    Accepts a list or a comma-separated string; strips whitespace, drops
    empties and duplicates while preserving order.
    """
    if value is None:
        return []
    if isinstance(value, str):
        items = value.split(',')
    else:
        items = list(value)
    out: list[str] = []
    for item in items:
        s = str(item).strip()
        if s and s not in out:
            out.append(s)
    return out


# ── entity index ──────────────────────────────────────────────────────────────

def label_noise(project: Optional[str]) -> set[str]:
    """Lowercased tags that are noise for the current workspace: the project
    label and its '-'-components. Importer-derived label tags ('personal',
    'business') are not topics, and every path inside a workspace contains
    the label's words — so no depth surface may advertise them."""
    proj_lower = (project or '').lower()
    parts = {p for p in proj_lower.split('-') if p}
    if proj_lower:
        parts.add(proj_lower)
    return parts


#: Tag shapes that are identifiers, not topics. A depth hint pointing at
#: '89e1fd7' or '2026-07-21' tells the reader nothing and cannot be judged
#: worth fetching — and measured across 886 real sessions, only 20.5% of
#: advertised hints were ever acted on, with SHA- and date-shaped tags among
#: the most frequently advertised. Noisy hints do not merely waste a line;
#: they teach the model that hints in general are not worth following.
_SHA_TAG = re.compile(r'^[0-9a-f]{6,40}$')
_DATE_TAG = re.compile(r'^\d{4}([-_]\d{1,2}){0,2}$')


def is_noise_tag(tag: str, noise: set[str]) -> bool:
    """True when a tag must never be advertised as a topic.

    Covers the project-label components (`noise`) plus shape-based rejects:
    commit SHAs, bare numbers and dates, and single characters.

    The SHA test additionally requires a DIGIT. English has plenty of words
    spelled entirely from a-f — 'decade', 'faced', 'added', 'deface' — and a
    hex-shape test alone silently deletes them as topics. Real abbreviated
    commit SHAs essentially always carry a digit, so requiring one keeps the
    catch rate while making a false positive on a word impossible unless the
    word also contains a numeral, which no word does.
    """
    t = (tag or '').strip().lower()
    if not t or len(t) < 2 or len(t) > 40:
        return True
    if t in noise:
        return True
    if t.isdigit() or _DATE_TAG.match(t):
        return True
    if _SHA_TAG.match(t) and any(c.isdigit() for c in t):
        return True
    return False

def entity_index(mnemonics: list[Mnemonic], project: Optional[str],
                 min_count: int = 2, cap: int = 8) -> list[tuple[str, int]]:
    """Tag → memory-count pairs advertising the store's depth on each topic.

    Tags are the operator-curated taxonomy and score at field weight 1.8 in
    BM25, so every advertised topic is guaranteed to return results when
    searched — a count that leads nowhere would teach the model to ignore
    counts. Pool matches resume scoping (this project's tree + unscoped),
    superseded memories excluded, core guides excluded (not an entity).
    Tags with fewer than `min_count` memories are dropped: a count of 1 is
    not depth. The project's own label is dropped as noise.
    """
    from .project import project_affinity

    counts: Counter[str] = Counter()
    for m in filter_active(mnemonics):
        if m.type_code == 'co':
            continue
        if project and m.project and project_affinity(m.project, project) < 1:
            continue
        if not project and m.project:
            continue
        for tag in m.tags:
            tag = tag.strip()
            if tag:
                counts[tag] += 1
    noise = label_noise(project)
    items = [
        (tag, n) for tag, n in counts.items()
        if n >= min_count and not is_noise_tag(tag, noise)
    ]
    items.sort(key=lambda tn: (-tn[1], tn[0]))
    return items[:cap]


# ── tagmap cache (context-triggered recall) ───────────────────────────────────
# The PostToolUse hook fires on every Read/Grep/Glob — it must NEVER load the
# object store. The tagmap is rebuilt once per commit and read as one small
# JSON file: {tag: {project_label_or_"": count}}, superseded filtered.
# The "" bucket is EXPLICITLY-GLOBAL memories (project=None) — quarantined
# `_unknown` memories keep their own '_unknown' key and are never counted.

_TAGMAP = 'tagmap.json'


def _tagmap_path(repo) -> Path:
    d = repo.path / 'cache'
    d.mkdir(parents=True, exist_ok=True)
    return d / _TAGMAP


def write_tagmap(repo, mnemonics=None) -> None:
    """Rebuild the tagmap from the current index. Best-effort — called from
    the commit path, so it must never raise into a save. A caller that has
    just listed the store passes that list."""
    try:
        data: dict[str, dict[str, int]] = {}
        for m in filter_active(repo.list() if mnemonics is None else mnemonics):
            if m.type_code == 'co':
                continue
            proj = m.project or ''
            for tag in m.tags:
                tag = tag.strip()
                if not tag:
                    continue
                per = data.setdefault(tag, {})
                per[proj] = per.get(proj, 0) + 1
        _tagmap_path(repo).write_text(json.dumps(data), encoding='utf-8')
    except Exception:
        pass


def read_tagmap(repo) -> dict:
    try:
        return json.loads(_tagmap_path(repo).read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return {}


def tagmap_count(tagmap: dict, tag: str, project: Optional[str]) -> int:
    """Project-scoped count for one tag: this project's tree + explicit-global.

    `_unknown` (quarantined provenance) is never counted: it has zero
    affinity with everything, so it falls through both branches below.
    """
    from .project import UNKNOWN_PROJECT, project_affinity

    per = tagmap.get(tag)
    if not per:
        return 0
    total = 0
    for proj, n in per.items():
        if proj == UNKNOWN_PROJECT:
            continue
        if not proj:
            total += int(n)
        elif project and project_affinity(proj, project) >= 1:
            total += int(n)
        elif not project:
            continue
    return total

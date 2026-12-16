"""Signed memory packs: share rules, conventions and know-how between teams.

A pack is one JSON file holding a set of memories, signed with the author's Ed25519 key.
Installing one is an explicit act, and what arrives is treated as someone else's text:

- the signature must verify, and the key is pinned on first install, so a later version of
  the same pack signed by a different key is refused unless the user says --replace-key;
- every memory arrives unverified, so it can be searched and recalled (flagged) but never
  rides into the core guide, the always-apply rules or the action gate until the user
  promotes it with memgit verify <slug>;
- slugs are prefixed with the pack name, so a pack can never overwrite a memory of yours;
- each memory records the pack name, version and key, which the memory BOM reports.

Format memgit-pack/1. The signature covers the canonical JSON (sorted keys, no spaces) of
every field except "signature". The public index of packs is a JSON file served by
memgit.dev (MEMGIT_PACK_INDEX overrides it); a pack installed by name must match the
index's sha256 and key as well as its own signature.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

FORMAT = 'memgit-pack/1'
INDEX_URL = 'https://memgit.dev/packs/index.json'
FIELDS = ('type', 'priority', 'rule', 'why', 'when', 'body', 'tags', 'triggers')
_NAME = re.compile(r'^[a-z0-9][a-z0-9-]{1,48}[a-z0-9]$')
_VERSION = re.compile(r'^\d+\.\d+\.\d+$')
_SLUG = re.compile(r'^[a-z0-9][a-z0-9-]{0,80}$')
MAX_MEMORIES = 500
MAX_BYTES = 2 * 1024 * 1024


class PackError(ValueError):
    pass


# ── keys ─────────────────────────────────────────────────────────────────────

def _key_path() -> Path:
    base = os.environ.get('MEMGIT_HOME') or str(Path.home() / '.memgit')
    return Path(base) / 'pack-signing.key'


def fingerprint(public_key_b64: str) -> str:
    raw = base64.b64decode(public_key_b64)
    h = hashlib.blake2b(raw, digest_size=8).hexdigest().upper()
    return '-'.join(h[i:i + 4] for i in range(0, 16, 4))


def signing_key(create: bool = False):
    from nacl.signing import SigningKey
    p = _key_path()
    if p.exists():
        return SigningKey(base64.b64decode(p.read_text().strip()))
    if not create:
        raise PackError('no pack signing key on this machine: memgit pack keygen')
    key = SigningKey.generate()
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(base64.b64encode(bytes(key)).decode())
    return key


def public_key_b64(key) -> str:
    return base64.b64encode(bytes(key.verify_key)).decode()


# ── building and checking ────────────────────────────────────────────────────

def canonical(pack: dict) -> bytes:
    body = {k: v for k, v in pack.items() if k != 'signature'}
    return json.dumps(body, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()


def sha256(pack: dict) -> str:
    return hashlib.sha256(canonical(pack)).hexdigest()


def _memory_dict(m) -> dict:
    d = {'slug': m.slug, 'type': m.type_code, 'priority': m.priority, 'rule': m.rule}
    for f in ('why', 'when', 'body'):
        if getattr(m, f, None):
            d[f] = getattr(m, f)
    if m.tags:
        d['tags'] = list(m.tags)
    if m.triggers:
        d['triggers'] = m.triggers
    return d


def create(memories: list, name: str, version: str, description: str = '',
           author: str = '', license: str = 'MIT') -> dict:
    if not _NAME.match(name or ''):
        raise PackError('name: 3 to 50 lower-case letters, digits and hyphens')
    if not _VERSION.match(version or ''):
        raise PackError('version: MAJOR.MINOR.PATCH, for example 1.0.0')
    if not memories:
        raise PackError('nothing to pack: no memory matched')
    if len(memories) > MAX_MEMORIES:
        raise PackError(f'a pack holds at most {MAX_MEMORIES} memories')
    key = signing_key(create=True)
    pack = {
        'format': FORMAT, 'name': name, 'version': version, 'description': description,
        'author': author, 'license': license, 'public_key': public_key_b64(key),
        'created_at': datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        'memories': sorted((_memory_dict(m) for m in memories), key=lambda d: d['slug']),
    }
    pack['signature'] = base64.b64encode(key.sign(canonical(pack)).signature).decode()
    return pack


def verify(pack: dict) -> str:
    """Raise PackError unless the pack is well formed and its signature verifies.
    Returns the signing key's fingerprint."""
    from nacl.exceptions import BadSignatureError
    from nacl.signing import VerifyKey
    if not isinstance(pack, dict) or pack.get('format') != FORMAT:
        raise PackError(f'not a {FORMAT} file')
    if not _NAME.match(str(pack.get('name') or '')) or not _VERSION.match(str(pack.get('version') or '')):
        raise PackError('bad pack name or version')
    mems = pack.get('memories')
    if not isinstance(mems, list) or not mems or len(mems) > MAX_MEMORIES:
        raise PackError('a pack holds 1 to 500 memories')
    try:
        vk = VerifyKey(base64.b64decode(pack['public_key']))
        vk.verify(canonical(pack), base64.b64decode(pack['signature']))
    except (KeyError, ValueError, TypeError, BadSignatureError) as exc:
        raise PackError(f'signature does not verify ({exc.__class__.__name__})') from None
    for d in mems:
        if not isinstance(d, dict) or not _SLUG.match(str(d.get('slug') or '')) or not d.get('rule'):
            raise PackError('every memory needs a kebab-case slug and a rule')
    return fingerprint(pack['public_key'])


def load(source: str) -> dict:
    """Read a pack from a file path or an https URL."""
    if source.startswith('http://'):
        raise PackError('packs are fetched over https only')
    if source.startswith('https://'):
        import urllib.request
        req = urllib.request.Request(source, headers={'User-Agent': 'memgit-pack/1'})
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read(MAX_BYTES + 1)
    else:
        raw = Path(source).expanduser().read_bytes()
    if len(raw) > MAX_BYTES:
        raise PackError('pack is larger than 2 MB')
    try:
        return json.loads(raw)
    except ValueError:
        raise PackError('pack is not valid JSON') from None


# ── the index ────────────────────────────────────────────────────────────────

def read_index() -> list[dict]:
    import urllib.request
    url = os.environ.get('MEMGIT_PACK_INDEX') or INDEX_URL
    req = urllib.request.Request(url, headers={'User-Agent': 'memgit-pack/1'})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.loads(r.read(MAX_BYTES))
    return [p for p in (data.get('packs') if isinstance(data, dict) else data) or [] if isinstance(p, dict)]


def from_index(name: str) -> tuple[dict, dict]:
    entries = [e for e in read_index() if e.get('name') == name]
    if not entries:
        raise PackError(f'no pack named {name} in the index: memgit pack search')
    entry = entries[0]
    pack = load(entry['url'])
    if sha256(pack) != entry.get('sha256'):
        raise PackError('the downloaded pack does not match the sha256 the index lists')
    if fingerprint(pack.get('public_key', '')) != entry.get('key'):
        raise PackError('the downloaded pack is signed by a different key than the index lists')
    return pack, entry


# ── installing ───────────────────────────────────────────────────────────────

def _ledger(repo) -> Path:
    return repo.path / 'packs.json'


def installed(repo) -> list[dict]:
    try:
        data = json.loads(_ledger(repo).read_text(encoding='utf-8'))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _save_ledger(repo, rows: list[dict]) -> None:
    _ledger(repo).write_text(json.dumps(rows, indent=1), encoding='utf-8')


def pack_slug(name: str, slug: str) -> str:
    return f'{name}--{slug}'[:120]


def install(repo, pack: dict, project: Optional[str], replace_key: bool = False,
            source: str = '') -> dict:
    """Verify and import. Returns the ledger row. Every memory arrives unverified."""
    from .models import Mnemonic
    fp = verify(pack)
    name, version = pack['name'], pack['version']
    rows = installed(repo)
    prior = next((r for r in rows if r['name'] == name), None)
    if prior and prior['key'] != fp and not replace_key:
        raise PackError(f'{name} was installed signed by {prior["key"]}; this one is signed by {fp}. '
                        'Install it only if you trust the new key: --replace-key')
    now = datetime.now(timezone.utc)
    new_slugs = []
    for d in pack['memories']:
        m = Mnemonic(type_code=str(d.get('type') or 'cn'), slug=pack_slug(name, d['slug']),
                     timestamp=now, rule=str(d['rule'])[:2000],
                     priority=min(3, max(1, int(d.get('priority') or 2))),
                     tags=[str(t) for t in (d.get('tags') or [])][:20] + [f'pack:{name}'],
                     why=d.get('why'), when=d.get('when'), body=d.get('body'), project=project)
        if m.type_code not in ('fb', 'us', 'pj', 'rf', 'cn', 'lx', 'co', 'tr'):
            m.type_code = 'cn'
        if d.get('triggers'):
            from .gate import validate_triggers
            trig, problems = validate_triggers(d['triggers'])
            if not problems:
                m.triggers = trig
        m.unverified = True
        m.extra = {'PACK': f'{name}@{version}', 'PACK_KEY': fp}
        repo.add(m)
        new_slugs.append(m.slug)
    # A memory the new version dropped leaves the index; its history stays.
    for slug in (prior or {}).get('slugs', []):
        if slug not in new_slugs:
            repo.remove(slug)
    repo.commit(message=f'pack: install {name} {version} ({len(new_slugs)} memories, key {fp})',
                trigger='import')
    row = {'name': name, 'version': version, 'key': fp, 'sha256': sha256(pack),
           'count': len(new_slugs), 'slugs': new_slugs, 'project': project or '',
           'source': source, 'installed_at': now.replace(microsecond=0).isoformat()}
    _save_ledger(repo, [r for r in rows if r['name'] != name] + [row])
    return row


def uninstall(repo, name: str) -> int:
    rows = installed(repo)
    row = next((r for r in rows if r['name'] == name), None)
    if row is None:
        raise PackError(f'{name} is not installed')
    n = sum(1 for slug in row.get('slugs', []) if repo.remove(slug))
    repo.commit(message=f'pack: uninstall {name}', trigger='explicit')
    _save_ledger(repo, [r for r in rows if r['name'] != name])
    return n

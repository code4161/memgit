"""How objects travel to memgit cloud: compressed, as deltas, and never over the server's cap.

A store keeps one full mindstate per checkpoint: every memory's slug and object id.
That is right on disk, where each one is read whole, and wrong on the wire: a store
of 10,000 memories carries a 1.2 MB mindstate per checkpoint, over the API's 256 KB
object cap, and 5,000 checkpoints of them came to 5.6 GB for 35 MB of memories
(measured 2026-12-04). So on the wire, from format 2:

- every object is zlib-compressed before it is encrypted;
- a mindstate travels as the lines that differ from its parent checkpoint's mindstate;
- anything still over the cap is split into parts, sent before a manifest naming them;
- each push also sends a chain record listing the checkpoints it added, so a machine
  catching up asks for one record per push instead of one checkpoint at a time.

The receiver rebuilds the exact bytes and checks the object id, as for any object.
Objects written by format 1 clients (plain type, newline, content) still decode here.

Plaintext layouts (the envelope adds the 64-char object id in front, see crypto.py):
    b'mnem\\n...' | b'ms\\n...' | b'ck\\n...'    format 1, plain
    b'\\x00Z' + zlib(b'<type>\\n<content>')      a whole object
    b'\\x00D' + zlib(json delta)                a mindstate against a base mindstate
    b'\\x00C' + json manifest                   an object split into parts
    b'\\x00P' + bytes                           one part
    b'\\x00L' + zlib(json chain record)         checkpoints added by one push
"""
from __future__ import annotations

import hashlib
import json
import zlib

# The server refuses an object whose base64 ciphertext is longer than this
# (memgit-cloud api config.MAX_OBJECT_BYTES 256 KiB -> schemas.ObjectIn).
MAX_OBJECT_CHARS = (256 * 1024 * 4) // 3 + 8
# Envelope overhead: 64-char id + 24-byte nonce + 16-byte MAC; then base64.
_ENVELOPE = 64 + 24 + 16
# Leave room under the cap so a rounding change on either side cannot reach it.
PART_BYTES = (MAX_OBJECT_CHARS * 3) // 4 - _ENVELOPE - 4096

FORMAT_REF = 'memgit:format'
FORMATS = (1, 2)

ZIP, DELTA, CHUNKS, PART, CHAIN = b'\x00Z', b'\x00D', b'\x00C', b'\x00P', b'\x00L'


class WireError(ValueError):
    pass


def chain_name(head: str) -> str:
    return f'chain:{head}'


def part_name(sha: str, i: int) -> str:
    return f'{sha}#part{i}'


def wire_chars(plain_len: int) -> int:
    """Base64 length of the ciphertext for a plaintext of this many bytes."""
    n = plain_len + _ENVELOPE
    return ((n + 2) // 3) * 4


# ── mindstate lines ──────────────────────────────────────────────────────────

def ms_entries(content: str) -> dict[str, str]:
    """slug -> mnemonic id, read exactly as toon._parse_ms reads them."""
    out: dict[str, str] = {}
    for line in content.split('\n')[1:]:
        line = line.strip()
        if line.startswith('ENTRY:'):
            rest = line[6:]
            if ':' in rest:
                i = rest.index(':')
                out[rest[:i].strip()] = rest[i + 1:].strip()
    return out


def ms_sha_of(content: str, expected: str | None = None) -> str:
    """The mindstate id of serialized content, as ObjectStore.mindstate_sha computes it.

    With expected given, first tries the serializer's own layout (sorted
    ENTRY:slug:id lines, nothing to strip): if that hashes to expected, the lines are
    exactly the canonical entries and the parse below would read the same. A full
    parse of 10,000 entries per checkpoint was most of a first pull's time.
    """
    lines = content.split('\n')
    if not lines or not lines[0].startswith('TOON1|ms|'):
        raise WireError('not a mindstate')
    if any(l.startswith('TOON1|') for l in lines[1:]):
        raise WireError('mindstate holds a second object')
    if expected is not None:
        body = '\n'.join(l[6:] for l in lines[1:] if l.startswith('ENTRY:'))
        if hashlib.sha256(body.encode('utf-8')).hexdigest() == expected:
            return expected
    entries = ms_entries(content)
    body = '\n'.join(f'{s}:{entries[s]}' for s in sorted(entries))
    return hashlib.sha256(body.encode('utf-8')).hexdigest()


def ck_sha_of(content: str, expected: str) -> str | None:
    """The checkpoint id this text carries, or None when it cannot be read.

    Up to 0.22 a message or author was stored as typed, line breaks and outer spaces
    included, while parsing keeps one stripped line. For those the id is recomputed from
    the text itself, trying each place the message and author can end.
    """
    from ..models import Checkpoint
    from ..store import ObjectStore
    from ..toon import parse_toon
    try:
        ck = parse_toon(content)[0]
    except (IndexError, ValueError):
        return None
    if not isinstance(ck, Checkpoint):
        return None
    first = got = ObjectStore.checkpoint_sha(None, ck)
    start = content.find('\nMSG:')
    if got == expected or start < 0:
        return got
    start += len('\nMSG:')

    def ends(mark, after):
        out, i = [], content.find(mark, after)
        while i >= 0 and len(out) < 32:
            out.append(i)
            i = content.find(mark, i + 1)
        return out

    for stop in ends('\nSESSION:', start):
        for split in [*(i for i in ends('\nAUTHOR:', start) if i < stop), None]:
            ck.message = content[start:stop if split is None else split]
            ck.author = '' if split is None else content[split + len('\nAUTHOR:'):stop]
            if ObjectStore.checkpoint_sha(None, ck) == expected:
                return expected
    return first


def line_ops(base_content: str, content: str) -> list[list]:
    """[i1, i2, new lines] edits that turn base_content's lines into content's.

    One linear pass. Mindstate lines are unique (one per slug), so a line absent
    from the other side is an insert or a delete and a shared line is kept. The
    script is always correct for any text; it is also the shortest one when lines
    are unique and keep their order, as mindstate lines do. A general diff
    (difflib) took tens of milliseconds per checkpoint on 10,000 lines, because the
    header line differs every time and leaves nothing to trim.
    """
    a = base_content.split('\n')
    b = content.split('\n')
    in_a, in_b = set(a), set(b)
    ops: list[list] = []
    cur = None
    i = j = 0
    while i < len(a) or j < len(b):
        if i < len(a) and j < len(b) and a[i] == b[j]:
            if cur is not None:
                ops.append(cur)
                cur = None
            i += 1
            j += 1
            continue
        if cur is None:
            cur = [i, i, []]
        if i < len(a) and (j >= len(b) or a[i] not in in_b):
            i += 1                      # a line that is gone
            cur[1] = i
        elif j < len(b) and (i >= len(a) or b[j] not in in_a):
            cur[2].append(b[j])         # a line that is new
            j += 1
        else:                           # both lines exist elsewhere: replace one by the other
            i += 1
            cur[1] = i
            cur[2].append(b[j])
            j += 1
    if cur is not None:
        ops.append(cur)
    return ops


def mnems_in_lines(lines: list[str]) -> list[str]:
    """Mnemonic ids named by ENTRY lines, read as toon._parse_ms reads them."""
    out = []
    for line in lines:
        line = line.strip()
        if line.startswith('ENTRY:'):
            rest = line[6:]
            if ':' in rest:
                out.append(rest[rest.index(':') + 1:].strip())
    return out


def ops_of(plain: bytes) -> list[list] | None:
    """The edits a mindstate delta carries, or None for any other object."""
    if not plain.startswith(DELTA):
        return None
    return json.loads(zlib.decompress(plain[2:]))['ops']


def new_mnems(content: str, base_content: str | None) -> list[str]:
    """Mnemonic ids this mindstate holds that its base does not."""
    mine = ms_entries(content)
    if base_content is None:
        return sorted(set(mine.values()))
    theirs = set(ms_entries(base_content).values())
    return sorted({h for h in mine.values() if h not in theirs})


# ── encode ───────────────────────────────────────────────────────────────────

def encode_full(type_name: str, content: str, fmt: int) -> bytes:
    raw = f'{type_name}\n{content}'.encode('utf-8')
    if fmt == 1:
        return raw
    return ZIP + zlib.compress(raw, 6)


def encode_ms_delta(base_sha: str, base_content: str, content: str,
                    ops: list[list] | None = None) -> bytes:
    if ops is None:
        ops = line_ops(base_content, content)
    doc = {'base': base_sha, 'n': base_content.count('\n') + 1, 'ops': ops}
    return DELTA + zlib.compress(json.dumps(doc, separators=(',', ':')).encode('utf-8'), 6)


def encode_chain(head: str, base: str | None, cks: list[str]) -> bytes:
    doc = {'head': head, 'base': base, 'cks': cks}
    return CHAIN + zlib.compress(json.dumps(doc, separators=(',', ':')).encode('utf-8'), 6)


def split(plain: bytes) -> tuple[bytes, list[bytes]] | None:
    """(manifest, parts) when plain is over the cap, else None."""
    if wire_chars(len(plain)) <= MAX_OBJECT_CHARS:
        return None
    parts = [PART + plain[i:i + PART_BYTES] for i in range(0, len(plain), PART_BYTES)]
    manifest = CHUNKS + json.dumps({
        'n': len(parts), 'len': len(plain),
        'sha256': hashlib.sha256(plain).hexdigest()}).encode('utf-8')
    return manifest, parts


# ── decode ───────────────────────────────────────────────────────────────────

def manifest_of(plain: bytes) -> dict | None:
    if not plain.startswith(CHUNKS):
        return None
    doc = json.loads(plain[2:])
    if not (isinstance(doc.get('n'), int) and 0 < doc['n'] <= 10_000):
        raise WireError('bad part manifest')
    return doc


def join(manifest: dict, parts: list[bytes]) -> bytes:
    if len(parts) != manifest['n'] or not all(p.startswith(PART) for p in parts):
        raise WireError('parts missing or malformed')
    plain = b''.join(p[2:] for p in parts)
    if len(plain) != manifest['len'] or hashlib.sha256(plain).hexdigest() != manifest['sha256']:
        raise WireError('reassembled object does not match its manifest')
    return plain


def delta_base(plain: bytes) -> str | None:
    """The base mindstate id a delta needs, or None for a whole object."""
    if not plain.startswith(DELTA):
        return None
    return json.loads(zlib.decompress(plain[2:]))['base']


def decode(plain: bytes, base_content: str | None = None) -> tuple[str, str]:
    """(type, content) of a whole object or a mindstate delta (base_content given)."""
    if plain.startswith(ZIP):
        raw = zlib.decompress(plain[2:])
    elif plain.startswith(DELTA):
        doc = json.loads(zlib.decompress(plain[2:]))
        if base_content is None:
            raise WireError('delta without its base')
        a = base_content.split('\n')
        if len(a) != doc['n']:
            raise WireError('delta base has the wrong length')
        out, pos = [], 0
        for i1, i2, lines in doc['ops']:
            if i1 < pos or i2 < i1 or i2 > len(a):
                raise WireError('delta out of order')
            out.extend(a[pos:i1])
            out.extend(lines)
            pos = i2
        out.extend(a[pos:])
        return 'ms', '\n'.join(out)
    elif plain[:1] == b'\x00':
        raise WireError(f'not a whole object ({plain[:2]!r})')
    else:
        raw = plain
    text = raw.decode('utf-8')
    i = text.index('\n')
    return text[:i], text[i + 1:]


def decode_chain(plain: bytes) -> dict:
    if not plain.startswith(CHAIN):
        raise WireError('not a chain record')
    return json.loads(zlib.decompress(plain[2:]))

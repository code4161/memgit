"""The encrypted search index a connected chat app reads instead of a store's history.

A chat asks a question of a store it does not hold, so the hosted connector reads this index. The
connector makes it for a small store. A large one takes too long there, so the machine that holds
the store makes it and sends it after a sync (refresh, at the end of this file). Both sides run
this module, so what one writes the other reads. The index holds only the current state, split so that a question
reads the few pieces its words fall in.

Documents, each sealed with the team key like any object, so the server's database holds only
ciphertext:

  m               the manifest: which checkpoint is indexed, the segments, and the tail
  s<slot>.t<i>    a segment's table: one short row per memory
  s<slot>.c<i>    its cards: what a digest or a listing shows (no reason, no body)
  s<slot>.p<i>    its words: which memories hold them. The piece is picked by a keyed hash.

A save adds its memory to the tail, inside the manifest, so it writes one document. A full tail
becomes a segment, and small segments merge. A segment's slot is reused once no manifest names it,
so an index does not grow without end and nothing is ever deleted. Ranking is memgit's own BM25
(memgit.scorer): tests/test_cloud_index.py holds the two to the same results.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import secrets
import time
import zlib
from array import array
from collections import Counter, defaultdict
from datetime import datetime
from typing import Callable, Iterable

from .. import scorer
from ..models import Mnemonic
from ..proc import run_lock
from ..toon import format_ts, parse_toon
from . import crypto, wire

VERSION = 1
SLOTS = 8
MAX_PIECES = 1024
POSTINGS_PER_PIECE = 4096
PART_BYTES = 120_000           # compressed bytes in one table or card part
MAX_DATA_CHARS = 349_533       # one document's ciphertext, the server's cap for any object
RECENT = 50                    # newest checkpoint ids the manifest lists, for a log or a digest
TAIL_ROWS = 150
TAIL_BYTES = 120_000           # compressed manifest size that turns the tail into a segment
MERGE_DOCS = 1500              # segments merge up to this size, so a save never rewrites a large one
MERGE_DOCS_FULL = 6000         # or to this one when slots run short
MERGE_RATIO = 4
CLAIM_SECS = 120
PUT_DOCS, PUT_CHARS = 50, 1_500_000      # one upload request (edge.MAX_BODY is 2 MiB)
MAX_QUERY_WORDS = 48

FIELDS = ("slug", "rule", "why", "when", "tags", "desc", "body", scorer.STEM_FIELD)
STEMS = len(FIELDS) - 1
_LEFT_OUT = ("why", "body", "desc", "sha")   # of a card


class IndexConflict(Exception):
    """Another writer changed the manifest first."""


class IndexBusy(Exception):
    """Another writer is replacing a part this change needs. It is done within CLAIM_SECS."""


class IndexBroken(Exception):
    """A document is missing or belongs to another generation: read the manifest again."""


class Unindexable(Exception):
    """This store cannot be indexed (a word list over the document cap)."""


class Docs:
    """Where the sealed documents live. Implemented over the API and, in tests, in memory."""

    def get(self, ids: list[str]) -> dict[str, tuple[str, int]]:       # id -> (data, version)
        raise NotImplementedError

    def put(self, docs: dict[str, str]) -> None:
        raise NotImplementedError

    def cas(self, doc_id: str, data: str, expected_version: int) -> int:
        """Raises IndexConflict when the stored version differs."""
        raise NotImplementedError


class ApiDocs(Docs):
    """The documents over memgit cloud's API, for the connector and for refresh()."""

    def __init__(self, repo_id: str, api=None):
        self.repo_id = repo_id
        self.api = api                 # a memgit ApiClient; the connector sets one per call

    def get(self, ids):
        out = {}
        for i in range(0, len(ids), 100):
            r = self.api._request("POST", f"/v1/repos/{self.repo_id}/index/get",
                                  json={"ids": ids[i:i + 100]}, idempotent=True)
            out.update({d["id"]: (d["data"], d["version"]) for d in self.api._check(r, 200)["docs"]})
        return out

    def put(self, docs):
        r = self.api._request("POST", f"/v1/repos/{self.repo_id}/index", idempotent=True,
                              json={"docs": [{"id": k, "data": v} for k, v in docs.items()]})
        self.api._check(r, 201)

    def cas(self, doc_id, data, expected_version):
        r = self.api._request("PUT", f"/v1/repos/{self.repo_id}/index/manifest",
                              json={"data": data, "expected_version": expected_version})
        if r.status_code == 409:
            raise IndexConflict()
        return self.api._check(r, 200)["version"]


# ── the state it stands at ──────────────────────────────────────────────────
def ms_text(ms: str, ts: str, entries: dict[str, str]) -> str:
    """The mindstate as memgit's serializer writes it (memgit.toon.serialize_mindstate)."""
    return "\n".join([f"TOON1|ms|{ms[:16]}|{ts}", f"COUNT:{len(entries)}",
                      *(f"ENTRY:{s}:{entries[s]}" for s in sorted(entries))])


def ms_ts(ms: str, text: str, entries: dict[str, str]) -> str | None:
    """The time in the mindstate's first line, or None when the text cannot be rebuilt from it."""
    head = text.split("\n", 1)[0].split("|")
    ts = head[3] if len(head) == 4 else ""
    return ts if ts and ms_text(ms, ts, entries) == text else None


# ── one memory ───────────────────────────────────────────────────────────────
def index_doc(sha: str, text: str) -> dict:
    """What the index keeps of one memory: r its row, c its card, t its words."""
    from ..repo import _looks_injected
    m = parse_toon(text)[0]
    m.sha = None                                  # keeps memgit's process-wide token cache out of it
    fields = scorer._field_tokens(m)
    words: dict[str, list[int]] = defaultdict(list)
    for i, name in enumerate(FIELDS):
        for tok, n in Counter(fields[name]).items():
            words[tok].append(i << 8 | min(n, 255))
    held = bool(m.unverified or _looks_injected(m))
    ts = m.timestamp.isoformat() if m.timestamp else None
    row = [m.slug, sha, scorer._doc_len(fields), m.priority, m.type_code, m.project, ts,
           list(m.supersedes), int(held)]
    card = {k: v for k, v in m.__dict__.items()
            if v not in (None, "", [], {}) and k not in _LEFT_OUT}
    if m.type_code == "co" and m.body:
        card["body"] = m.body                     # the digest prints a core guide in full
    card["timestamp"] = ts
    card["unverified"] = held
    return {"r": row, "c": card, "t": dict(words)}


def _light(row: list) -> Mnemonic:
    slug, sha, _len, priority, type_code, project, ts, supersedes, held = row
    return Mnemonic(type_code=type_code, slug=slug, rule="", priority=priority, project=project,
                    timestamp=datetime.fromisoformat(ts) if ts else None,
                    supersedes=supersedes, unverified=bool(held), sha=sha)


def _from_card(card: dict, sha: str) -> Mnemonic:
    d = dict(card)
    d["timestamp"] = datetime.fromisoformat(d["timestamp"]) if d.get("timestamp") else None
    return Mnemonic(sha=sha, **d)


def _kept(held: dict, slug: str, sha: str, make: Callable[[], Mnemonic]) -> tuple[str, Mnemonic]:
    """A save changes one memory: the other thousands are the ones already built."""
    hit = held.get(slug)
    return hit if hit is not None and hit[0] == sha else (sha, make())


# ── segments ─────────────────────────────────────────────────────────────────
class _SegmentBuilder:
    """Collects memories as compact arrays: a store's words as Python lists would not fit the
    connector's half gigabyte."""

    def __init__(self) -> None:
        self.rows: list = []
        self.cards: list = []
        self.words: dict[str, array] = {}
        self.postings = 0

    def add(self, row, card, words: dict | None = None) -> int:
        n = len(self.rows)
        self.rows.append(row)
        self.cards.append(card)
        for tok, packed in (words or {}).items():
            for p in packed:
                self.word(tok, n, p)
        return n

    def word(self, tok: str, n: int, packed: int) -> None:
        a = self.words.get(tok)
        if a is None:
            a = self.words[tok] = array("I")
        a.append(n << 11 | packed)
        self.postings += 1

    def documents(self, piece_of: Callable[[str, int], int]) -> tuple[dict, dict[str, bytes]]:
        """(segment meta, suffix -> compressed plaintext)."""
        ns = 1
        while ns < MAX_PIECES and self.postings > ns * POSTINGS_PER_PIECE:
            ns *= 2
        out: dict[str, bytes] = {}
        meta = {"n": len(self.rows), "ns": ns}
        for kind, items in (("t", self.rows), ("c", self.cards)):
            parts = _parts(items)
            meta[kind] = len(parts)
            meta[kind + "s"] = [start for start, _ in parts]      # each part's first row number
            out.update({f"{kind}{i}": p for i, (_, p) in enumerate(parts)})
        shards: list[list[str]] = [[] for _ in range(ns)]
        for tok in self.words:
            shards[piece_of(tok, ns)].append(tok)
        for i, toks in enumerate(shards):
            toks.sort()
            heads, body = [], bytearray()
            for tok in toks:
                a = self.words[tok]
                heads.append([tok, len(a)])
                delta, last = array("I"), 0
                for v in a:
                    n = v >> 11
                    delta.append((n - last) << 11 | (v & 2047))
                    last = n
                body += delta.tobytes()
            head = json.dumps(heads, separators=(",", ":")).encode()
            out[f"p{i}"] = zlib.compress(len(head).to_bytes(4, "little") + head + bytes(body), 6)
        return meta, out


def _batches(sealed: dict[str, str]) -> Iterable[tuple[int, dict[str, str]]]:
    """(how many so far, documents) in requests under the API's body and count limits."""
    batch, chars, done = {}, 0, 0
    for k, data in sealed.items():
        if batch and (len(batch) >= PUT_DOCS or chars + len(data) > PUT_CHARS):
            yield done, batch
            batch, chars = {}, 0
        batch[k] = data
        chars, done = chars + len(data), done + 1
    if batch:
        yield done, batch


def _parts(items: list, start: int = 0) -> list[tuple[int, bytes]]:
    """The items as JSON lists, each compressed part near PART_BYTES."""
    def pack(chunk):
        return zlib.compress(json.dumps(chunk, separators=(",", ":")).encode(), 6)

    whole = pack(items)
    if len(whole) <= PART_BYTES or len(items) == 1:
        return [(start, whole)]
    half = len(items) // 2
    return _parts(items[:half], start) + _parts(items[half:], start + half)


def _open_piece(raw: bytes) -> dict[str, array]:
    data = zlib.decompress(raw)
    size = int.from_bytes(data[:4], "little")
    heads, at, out = json.loads(data[4:4 + size]), 4 + size, {}
    for tok, n in heads:
        a = array("I")
        a.frombytes(data[at:at + 4 * n])
        at += 4 * n
        out[tok] = a
    return out


def _postings(a: array) -> Iterable[tuple[int, int, int]]:
    n = 0
    for v in a:
        n += v >> 11
        yield n, (v >> 8) & 7, v & 255


# ── the index ────────────────────────────────────────────────────────────────
class StoreIndex:
    """One store's index, opened with its team key. Not thread safe: one caller at a time."""

    def __init__(self, docs: Docs, team_key: bytes):
        self.docs, self.key = docs, team_key
        self._me = secrets.token_hex(8)       # so a fold that failed here can be tried again at once
        self._word_key = crypto.derive(team_key, b"memgit-cloud/index-word/v1")
        self.forget()

    def forget(self) -> None:
        """Drop everything read. The next load reads the manifest again."""
        self.man: dict | None = None
        self.version = 0
        self._rows: dict[tuple, list] = {}      # (slot, gen) -> rows
        self._cards: dict[tuple, list] = {}
        self._built: dict[str, tuple[str, Mnemonic]] = {}       # slug -> (object id, light memory)
        self._built_cards: dict[str, tuple[str, Mnemonic]] = {}
        self._derived()

    # sealing: the name and generation travel inside, so a document cannot stand in for another
    def _name(self, doc_id: str, gen: str) -> str:
        return hashlib.sha256(f"index/{doc_id}@{gen}".encode()).hexdigest()

    def _seal(self, doc_id: str, gen: str, raw: bytes) -> str:
        data = crypto.encrypt_object(self.key, self._name(doc_id, gen), raw)
        if len(data) > MAX_DATA_CHARS:
            raise Unindexable(f"index document {doc_id} is {len(data):,} characters")
        return data

    def _open(self, doc_id: str, gen: str, data: str) -> bytes:
        try:
            name, raw = crypto.decrypt_object(self.key, data)
        except Exception as exc:                   # sealed with a key that has been replaced
            raise IndexBroken(f"{doc_id} does not open") from exc
        if name != self._name(doc_id, gen):
            raise IndexBroken(f"{doc_id} is of another generation")
        return raw

    def _piece_of(self, tok: str, ns: int) -> int:
        h = hmac.new(self._word_key, tok.encode(), hashlib.sha256).digest()
        return int.from_bytes(h[:4], "big") % ns

    def _read(self, wanted: list[tuple[dict, str]]) -> dict[tuple, bytes]:
        """(segment, suffix) pairs -> plaintext, keyed (slot, suffix)."""
        ids = {f"s{seg['slot']}.{suffix}": (seg, suffix) for seg, suffix in wanted}
        got = self.docs.get(list(ids)) if ids else {}
        out = {}
        for doc_id, (seg, suffix) in ids.items():
            if doc_id not in got:
                raise IndexBroken(f"{doc_id} is missing")
            out[(seg["slot"], suffix)] = self._open(doc_id, seg["gen"], got[doc_id][0])
        return out

    # ── loading ──────────────────────────────────────────────────────────────
    def load(self) -> bool:
        """Read the manifest and any table not held yet. False when there is no index."""
        got = self.docs.get(["m"]).get("m")
        if got is None:
            self.forget()
            return False
        data, version = got
        if self.man is None or version != self.version:
            self.man, self.version = None, version       # kept, so a rebuild can replace it
            man = json.loads(zlib.decompress(self._open("m", "", data)))
            if man.get("v") != VERSION:
                self.forget()
                self.version = version          # a rebuild replaces it
                return False
            self.man, self.version = man, version
            self._tables()
            self._derived()
        return self.man["head"] is not None

    def _tables(self) -> None:
        keys = {(s["slot"], s["gen"]) for s in self.man["segs"]}
        self._rows = {k: v for k, v in self._rows.items() if k in keys}
        self._cards = {k: v for k, v in self._cards.items() if k in keys}
        need = [s for s in self.man["segs"] if (s["slot"], s["gen"]) not in self._rows]
        got = self._read([(s, f"t{i}") for s in need for i in range(s["t"])])
        for s in need:
            self._rows[(s["slot"], s["gen"])] = [
                row for i in range(s["t"])
                for row in json.loads(zlib.decompress(got[(s["slot"], f"t{i}")]))]

    def _derived(self) -> None:
        """slug -> where its current version is: (segment number, row number); the tail is last."""
        self.where: dict[str, tuple[int, int]] = {}
        self.entries: dict[str, str] = {}
        self._mems: dict[str, Mnemonic] | None = None
        self._active: set[str] | None = None
        if self.man is None:
            return
        for si, rows in enumerate(self._segment_rows()):
            for n, row in enumerate(rows):
                self.where[row[0]] = (si, n)
                self.entries[row[0]] = row[1]
        for slug in self.man["dead"]:
            self.where.pop(slug, None)
            self.entries.pop(slug, None)

    def _segment_rows(self) -> list[list]:
        if self.man is None:
            return []
        return [self._rows[(s["slot"], s["gen"])] for s in self.man["segs"]] + \
               [[d["r"] for d in self.man["tail"]]]

    def light(self) -> dict[str, Mnemonic]:
        """Every current memory with the fields filters use; no text. Shared: do not change."""
        if self._mems is None:
            rows = self._segment_rows()
            self._built = {slug: _kept(self._built, slug, self.entries[slug], lambda: _light(rows[si][n]))
                           for slug, (si, n) in sorted(self.where.items())}
            self._mems = {slug: m for slug, (_, m) in self._built.items()}
        return self._mems

    def cards(self, slugs: list[str] | None = None) -> dict[str, Mnemonic]:
        """Every current memory (or these) without its reason and body, for digests and listings.
        Shared: do not change.
        Naming slugs reads only the parts that hold them."""
        if self.man is None:
            return {}
        if slugs is not None:
            return self._some_cards(slugs)
        need = [s for s in self.man["segs"] if (s["slot"], s["gen"]) not in self._cards]
        got = self._read([(s, f"c{i}") for s in need for i in range(s["c"])])
        for s in need:
            self._cards[(s["slot"], s["gen"])] = [
                c for i in range(s["c"])
                for c in json.loads(zlib.decompress(got[(s["slot"], f"c{i}")]))]
        cards = [self._cards[(s["slot"], s["gen"])] for s in self.man["segs"]] + \
                [[d["c"] for d in self.man["tail"]]]
        self._built_cards = {
            slug: _kept(self._built_cards, slug, self.entries[slug],
                        lambda: _from_card(cards[si][n], self.entries[slug]))
            for slug, (si, n) in sorted(self.where.items())}
        return {slug: m for slug, (_, m) in self._built_cards.items()}

    def _some_cards(self, slugs: list[str]) -> dict[str, Mnemonic]:
        segs, out, want = self.man["segs"], {}, defaultdict(list)
        for slug in slugs:
            si, n = self.where[slug]
            if si == len(segs):
                out[slug] = _from_card(self.man["tail"][n]["c"], self.entries[slug])
                continue
            starts = segs[si]["cs"]
            part = max(i for i, at in enumerate(starts) if at <= n)
            want[(si, part)].append((slug, n - starts[part]))
        got = self._read([(segs[si], f"c{part}") for si, part in want])
        for (si, part), items in want.items():
            cards = json.loads(zlib.decompress(got[(segs[si]["slot"], f"c{part}")]))
            out.update({slug: _from_card(cards[n], self.entries[slug]) for slug, n in items})
        return out

    # ── searching ────────────────────────────────────────────────────────────
    def search(self, query: str, top_k: int = 8, type_filter: str | None = None,
               project: str | None = None, include_superseded: bool = False,
               ) -> list[tuple[str, float, list[str]]]:
        """[(slug, score, matched fields)], as memgit.scorer.score ranks the same memories."""
        if self.man is None:
            return []
        words = sorted(set(scorer._tokenize(query)))[:MAX_QUERY_WORDS]
        stems = sorted({scorer._stem(t) for t in words} - set(words))
        mems = self.light()
        if not include_superseded and self._active is None:
            from ..links import filter_active
            self._active = {m.slug for m in filter_active(list(mems.values()))}
        rows = self._segment_rows()
        # (segment, row) -> row, for the memories this search may return
        pool: dict[tuple[int, int], list] = {}
        for slug, at in self.where.items():
            row = rows[at[0]][at[1]]
            if (include_superseded or slug in self._active) \
                    and (not type_filter or row[4] == type_filter) \
                    and (not project or row[5] == project):
                pool[at] = row
        if not words or not pool:
            return []
        total = len(pool)
        avg = sum(r[2] for r in pool.values()) / total or 1.0

        segs = self.man["segs"]
        need = {(si, self._piece_of(t, s["ns"])) for si, s in enumerate(segs) for t in words + stems}
        got = self._read([(segs[si], f"p{i}") for si, i in sorted(need)])
        pieces = {(si, i): _open_piece(got[(segs[si]["slot"], f"p{i}")]) for si, i in need}

        scores: dict[tuple[int, int], float] = defaultdict(float)
        matched: dict[tuple[int, int], set[int]] = defaultdict(set)
        for tok, stem in [(t, False) for t in words] + [(t, True) for t in stems]:
            hits = []
            for si, s in enumerate(segs):
                a = pieces[(si, self._piece_of(tok, s["ns"]))].get(tok)
                if a is not None:
                    hits += [((si, n), f, c) for n, f, c in _postings(a)
                             if (f == STEMS) == stem and (si, n) in pool]
            for n, d in enumerate(self.man["tail"]):
                if (len(segs), n) in pool:
                    hits += [((len(segs), n), p >> 8, p & 255) for p in d["t"].get(tok, ())
                             if (p >> 8 == STEMS) == stem]
            df = len({at for at, _, _ in hits})
            idf = math.log((total - df + 0.5) / (df + 0.5) + 1)
            for at, f, c in hits:
                den = scorer._K1 * (1 - scorer._B + scorer._B * pool[at][2] / avg)
                scores[at] += (scorer._FIELD_WEIGHT.get(FIELDS[f], 1.0) * idf
                               * c * (scorer._K1 + 1) / (c + den))
                matched[at].add(f)
        boost = scorer._PROJECT_BOOST_EXACT if project else 1.0
        ranked = sorted(((round(v * boost * scorer._PRIORITY_BOOST.get(pool[at][3], 1.0), 4), at)
                         for at, v in scores.items()), key=lambda x: (-x[0], pool[x[1]][0]))
        return [(pool[at][0], v, [FIELDS[f] for f in sorted(matched[at])])
                for v, at in ranked[:top_k] if v > 0]

    # ── writing ──────────────────────────────────────────────────────────────
    def _put_manifest(self, man: dict) -> None:
        raw = zlib.compress(json.dumps(man, separators=(",", ":")).encode(), 6)
        self.version = self.docs.cas("m", self._seal("m", "", raw), self.version)
        self.man = man

    def update(self, state: dict, changed: list[dict], removed: Iterable[str],
               rebuild: bool = False, progress: Callable[[int, int], None] | None = None) -> None:
        """Move the index to state (head, ms, ts, count, first_ts, thread).

        changed holds index_doc() results. rebuild drops what the index held. Raises
        IndexConflict when another writer moved it first; the caller reads it again.
        """
        old = self.man
        if "recent" in state:
            state = {**state, "recent": state["recent"][-RECENT:]}
        if old is None or rebuild:
            base = {"v": VERSION, "segs": [], "dead": [], "tail": [], "claim": None}
        else:
            base = {k: old[k] for k in ("v", "segs", "dead", "tail", "claim")}
        new = {d["r"][0] for d in changed}
        gone = set(removed)
        tail = [d for d in base["tail"] if d["r"][0] not in new and d["r"][0] not in gone]
        dead = (set(base["dead"]) | gone) - new
        man = {**base, **state, "tail": tail + changed, "dead": sorted(dead)}
        size = len(zlib.compress(json.dumps(man["tail"], separators=(",", ":")).encode(), 1))
        if len(man["tail"]) > TAIL_ROWS or size > TAIL_BYTES:
            man = self._fold(old, man, size, progress)
        self._put_manifest(man)
        self._tables()
        self._derived()

    def _fold(self, old: dict | None, man: dict, size: int, progress) -> dict:
        """The tail (and small segments before it) written as a new segment."""
        claim = (old or {}).get("claim")
        if claim and claim["until"] > time.time() and claim["by"] != self._me:
            # It folds the tail; until then a longer one is fine while it fits its document.
            if size > 2 * TAIL_BYTES:
                raise IndexBusy()
            return man
        named = {s["slot"] for s in man["segs"]} | {s["slot"] for s in (old or {}).get("segs", ())}
        slot = next((i for i in range(SLOTS) if i not in named), None)
        if slot is None:
            raise Unindexable("no free index slot")
        segs, take, docs = list(man["segs"]), [], len(man["tail"])
        while segs:
            short = len(segs) >= SLOTS - 2
            if docs + segs[-1]["n"] > (MERGE_DOCS_FULL if short else MERGE_DOCS) \
                    or not (short or segs[-1]["n"] < MERGE_RATIO * docs):
                break
            take.insert(0, segs.pop())
            docs += take[0]["n"]
        b = _SegmentBuilder()
        later = {d["r"][0] for d in man["tail"]} | set(man["dead"])
        self._copy_live(b, take, later)
        for d in man["tail"]:
            b.add(d["r"], d["c"], d["t"])
        gen = secrets.token_hex(8)
        meta, documents = b.documents(self._piece_of)
        sealed = {f"s{slot}.{k}": self._seal(f"s{slot}.{k}", gen, raw) for k, raw in documents.items()}
        ids = list(sealed)
        # Claim the slot before writing: two writers filling one slot would mix their documents.
        stub = {"v": VERSION, "segs": [], "dead": [], "tail": [], "head": None}
        until = int(time.time()) + CLAIM_SECS + len(ids)
        self._put_manifest({**(old or stub), "claim": {"slot": slot, "by": self._me, "until": until}})
        for i, batch in _batches(sealed):
            self.docs.put(batch)
            if progress:
                progress(i, len(ids))
        self._rows[(slot, gen)] = b.rows
        left = {r[0] for s in segs for r in self._rows[(s["slot"], s["gen"])]}
        return {**man, "segs": segs + [{"slot": slot, "gen": gen, **meta}], "tail": [],
                "dead": sorted(set(man["dead"]) & left), "claim": None}

    def _copy_live(self, b: _SegmentBuilder, segs: list[dict], later: set[str]) -> None:
        """Rows of these segments that nothing newer replaces, with their cards and words."""
        for i in reversed(range(len(segs))):       # what a later segment holds, an earlier loses
            segs[i] = (segs[i], frozenset(later))
            later |= {r[0] for r in self._rows[(segs[i][0]["slot"], segs[i][0]["gen"])]}
        for s, hidden in segs:
            got = self._read([(s, f"c{i}") for i in range(s["c"])])
            cards = [c for i in range(s["c"]) for c in json.loads(zlib.decompress(got[(s["slot"], f"c{i}")]))]
            number = {n: b.add(row, cards[n]) for n, row in
                      enumerate(self._rows[(s["slot"], s["gen"])]) if row[0] not in hidden}
            names = [f"p{i}" for i in range(s["ns"])]
            for j in range(0, len(names), 100):
                for raw in self._read([(s, n) for n in names[j:j + 100]]).values():
                    for tok, a in _open_piece(raw).items():
                        for n, f, c in _postings(a):
                            if n in number:
                                b.word(tok, number[n], f << 8 | c)


# ── sent by the machine that holds the store ─────────────────────────────────
MIN_MEMORIES = 1000        # a smaller store with a shorter history than this
MIN_CHECKPOINTS = 1000     # is indexed by the connector itself in a few seconds
MIN_OBJECTS = 4000         # many versions of few memories; counted only when asked (force)
EVERY = 50                 # checkpoints between updates; the connector reads the few since
RETRY_SECS = 3600          # after a failure
PAUSE = 3.0                # seconds between uploads: the server's database is shared
THREAD = "main"            # the thread the connector serves


class _Paced(ApiDocs):
    pause = PAUSE

    def put(self, docs):
        super().put(docs)
        time.sleep(self.pause)


def state_at(repo, head: str, thread: str) -> tuple[dict, dict[str, str]]:
    """(the index's state, slug -> memory id) of a checkpoint this machine holds."""
    store = repo.store
    ck = store.read_checkpoint(head)
    text = store.read_exact(ck.mindstate_sha)[1]
    entries = wire.ms_entries(text)
    known = repo.chain_info(thread) if repo.head_sha(thread) == head else None
    count, sha, first, recent = 0, head, ck, []
    while sha and (known is None or count < RECENT):
        if count < RECENT:
            recent.insert(0, sha)
        first, count = store.read_checkpoint(sha), count + 1
        sha = first.parent_sha
    count, began = known or (count, first.timestamp)
    return {"head": head, "ms": ck.mindstate_sha, "thread": thread,
            "ts": ms_ts(ck.mindstate_sha, text, entries), "count": count,
            "first_ts": format_ts(began), "recent": recent}, entries


def refresh(engine, thread: str, force: bool = False,
            progress: Callable[[int, int], None] | None = None) -> str | None:
    """Bring the store's index in the cloud to what was just synced, when it is worth it.

    Called after a sync, and never while its lock is held: the first one takes a minute. Returns
    what it did, or None when there was nothing to do. Never raises: a store whose index was not
    sent is still synced, and is tried again later. force (memgit cloud sync, run by hand) asks
    the server what it holds whatever this machine noted, so it also replaces a damaged index.
    """
    repo, cstate = engine.repo, engine.cstate
    notes = cstate.dir / "index.json"        # not state.json, which a sync may be writing
    try:
        head = cstate.thread_state(thread).get("synced_remote_head")
        if thread != THREAD or not head or not repo.store.exists(head):
            return None
        count, _ = repo.chain_info(thread)
        if count < MIN_CHECKPOINTS and len(repo.get_index()) < MIN_MEMORIES \
                and not (force and repo.store.object_count() >= MIN_OBJECTS):
            return None
        note = cstate._read(notes)
        if note.get("repo_id") == engine.repo_id and not force:
            if note.get("failed_at"):
                if 0 <= time.time() - note["failed_at"] < RETRY_SECS:
                    return None
            elif 0 <= count - note.get("count", 0) < EVERY:
                return None
        with run_lock(cstate.dir / "index.lock") as mine:
            if not mine:
                return None
            try:
                out, at = _refresh(engine, thread, head, progress)
                cstate._write(notes, {"repo_id": engine.repo_id, "count": at})
                return out
            except Exception as exc:  # noqa: BLE001
                why = f"{type(exc).__name__}: {exc}"[:200]
                cstate._write(notes, {"repo_id": engine.repo_id, "failed_at": int(time.time()), "error": why})
                return f"not sent ({why})"
    except Exception:  # noqa: BLE001
        return None


def _refresh(engine, thread: str, head: str, progress) -> tuple[str, int]:
    """(what was done, the checkpoint count the index stands at)."""
    index = StoreIndex(_Paced(engine.repo_id, engine.api), engine.team_key)
    try:
        have = index.load() and index.man["thread"] == thread
    except IndexBroken:
        have = False
    state, entries = state_at(engine.repo, head, thread)
    if have and state["count"] - index.man["count"] < EVERY:    # or it is ahead of this machine
        return "current", min(index.man["count"], state["count"])
    old = index.entries if have else {}
    read = engine.repo.store.read_exact
    changed = [index_doc(sha, read(sha)[1]) for slug, sha in sorted(entries.items()) if old.get(slug) != sha]
    index.update(state, changed, [s for s in old if s not in entries], rebuild=not have, progress=progress)
    return f"sent ({len(changed):,} memories)", state["count"]

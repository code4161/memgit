"""Credentials in a memory's text.

A memory is stored, synced to every machine and teammate linked to the store,
and injected into agent context. A live API key saved into one is copied to all
of those places, so the save path refuses it and asks for a pointer instead
(where the secret lives, never its value). Detection only: nothing is rewritten.
"""
from __future__ import annotations

import math
import re

#: name -> pattern. Shapes that a real credential has and ordinary notes do not.
_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ('aws-access-key', re.compile(r'\bAKIA[0-9A-Z]{16}\b')),
    ('private-key', re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----')),
    ('anthropic-key', re.compile(r'\bsk-ant-[A-Za-z0-9_-]{20,}')),
    ('openai-style-key', re.compile(r'\bsk-(?:proj-|live_|test_)?[A-Za-z0-9]{24,}')),
    ('github-token', re.compile(r'\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})')),
    ('gitlab-token', re.compile(r'\bglpat-[A-Za-z0-9_-]{20,}')),
    ('slack-token', re.compile(r'\bxox[abprs]-[A-Za-z0-9-]{20,}')),
    ('google-api-key', re.compile(r'\bAIza[0-9A-Za-z_-]{35}')),
    ('stripe-key', re.compile(r'\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{20,}')),
    ('webhook-secret', re.compile(r'\bwhsec_[A-Za-z0-9]{20,}')),
    ('jwt', re.compile(r'\beyJ[A-Za-z0-9_-]{15,}\.eyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{10,}')),
    ('credentials-in-url', re.compile(r'\b[a-z][a-z0-9+.-]*://[^:/@\s]+:[^@\s/]{6,}@')),
    ('assigned-secret', re.compile(
        r'(?i)(?<![A-Za-z0-9_])(?:password|passwd|secret|api[_-]?key|access[_-]?token'
        r'|auth[_-]?token|private[_-]?key|client[_-]?secret|refresh[_-]?token)'
        r'[A-Za-z0-9_]*[ \t]*[:=][ \t]*["\']?(?P<value>[A-Za-z0-9+/=_.:@-]{16,})')),
]

# An assigned value that names where a secret lives, rather than holding it.
_REFERENCE = re.compile(
    r'^(?:pb-|\$|/|~|\.{0,2}/)'            # a Secret Manager name, a variable, a path
    r'|^[A-Z][A-Z0-9_]+$'                    # an environment variable name
    r'|^[a-z][a-z0-9]*(?:-[a-z0-9]+)+$'      # a kebab-case name
    r'|^[a-z0-9]+(?:/[a-z0-9._-]+)+$'        # a lowercase path-style name (bits/db-reader)
    r'|^(?:TOKEN|YOUR|XXX|REDACTED|CHANGEME|PLACEHOLDER)'  # a placeholder
)


def find_secrets(arguments: dict) -> list[str]:
    """'field: kind' for every string field (or list item) holding a credential."""
    found: list[str] = []
    for key, value in arguments.items():
        values = value if isinstance(value, list) else [value]
        for v in values:
            if not isinstance(v, str):
                continue
            for kind, rx in _PATTERNS:
                for match in rx.finditer(v):
                    if kind == 'assigned-secret' and (
                            not _looks_like_a_value(match.group('value'))
                            or _inside_arn(v, match.start())):
                        continue
                    entry = f'{key}: {kind}'
                    if entry not in found:
                        found.append(entry)
                    break
    return found


def _inside_arn(text: str, start: int) -> bool:
    """True when the match sits in an AWS resource name (arn:aws:secretsmanager:...:secret:name)."""
    line_start = text.rfind('\n', 0, start) + 1
    return re.search(r'arn:[^\s]*$', text[line_start:start + 1]) is not None


def _looks_like_a_value(value: str) -> bool:
    if _REFERENCE.search(value):
        return False
    has_digit = any(c.isdigit() for c in value)
    has_alpha = any(c.isalpha() for c in value)
    return has_digit and has_alpha and _entropy(value) >= 3.5


_TOKEN = re.compile(r'(?<![A-Za-z0-9])[A-Za-z0-9]{28,}')
_HEX = re.compile(r'^[0-9a-fA-F]+$')


def _entropy(s: str) -> float:
    counts = {c: s.count(c) for c in set(s)}
    return -sum(n / len(s) * math.log2(n / len(s)) for n in counts.values())


def find_random_strings(arguments: dict) -> list[str]:
    """Fields holding a long random-looking string of an unknown format.

    A warning, not a refusal: long hashes and ids look the same. Pure hex
    (commit and content digests) is skipped, and so is anything find_secrets
    already names.
    """
    found: list[str] = []
    for key, value in arguments.items():
        values = value if isinstance(value, list) else [value]
        for v in values:
            if not isinstance(v, str):
                continue
            for m in _TOKEN.finditer(v):
                tok = m.group(0)
                before = v[max(0, m.start() - 4):m.start()]
                if _HEX.match(tok) or (tok.startswith('0x') and _HEX.match(tok[2:])):
                    continue
                if before.endswith(('/d/', 'id=', '/folders/')):   # Google Drive and doc ids
                    continue
                kinds = sum(bool(re.search(p, tok)) for p in ('[a-z]', '[A-Z]', '[0-9]'))
                if kinds == 3 and _entropy(tok) >= 4.2:
                    if key not in found:
                        found.append(key)
                    break
    return found


def refusal_message(found: list[str]) -> str:
    return (
        'save_memory refused: the memory contains what looks like a credential ('
        + ', '.join(found) + '). Memories sync to every linked machine and teammate, '
        'so nothing was saved. Save where the secret is kept instead (for example '
        '"the deploy key is in the team password manager under X"), never its value.'
    )

"""Credentials in a memory's text.

A memory is stored, synced to every machine and teammate linked to the store,
and injected into agent context. A live API key saved into one is copied to all
of those places, so the save path refuses it and asks for a pointer instead
(where the secret lives, never its value). Detection only: nothing is rewritten.
"""
from __future__ import annotations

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
        r'[A-Za-z0-9_]*\s*[:=]\s*["\']?[A-Za-z0-9+/=_.:@-]{16,}')),
]


def find_secrets(arguments: dict) -> list[str]:
    """'field: kind' for every string field (or list item) holding a credential."""
    found: list[str] = []
    for key, value in arguments.items():
        values = value if isinstance(value, list) else [value]
        for v in values:
            if not isinstance(v, str):
                continue
            for kind, rx in _PATTERNS:
                if rx.search(v):
                    entry = f'{key}: {kind}'
                    if entry not in found:
                        found.append(entry)
    return found


def refusal_message(found: list[str]) -> str:
    return (
        'save_memory refused: the memory contains what looks like a credential ('
        + ', '.join(found) + '). Memories sync to every linked machine and teammate, '
        'so nothing was saved. Save where the secret is kept instead (for example '
        '"the deploy key is in the team password manager under X"), never its value.'
    )

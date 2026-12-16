"""Every environment variable memgit reads, in one place.

A memory tool runs inside someone else's agent, so "what does this process read
from my environment?" deserves an answer that is checkable rather than a claim
in a README. This module is that answer, and `tests/test_env_inventory.py`
walks the package's AST on every test run and fails if the code reads a name
that is not listed here, or if a name listed here is read nowhere — so the
inventory cannot drift away from the code the way documentation does.

memgit reads these and nothing else. It writes none of them, and it never reads
an environment variable to decide whether to send data anywhere: the cloud
endpoints below are overrides for a sync the user has already opted into by
running `memgit cloud login`.
"""

from __future__ import annotations

#: name -> what memgit does with it. Keep the description to one line.
KNOWN_ENV_VARS: dict[str, str] = {
    # ── where the store and memgit's own state live ──────────────────────────
    'MEMGIT_STORE': (
        'Absolute path to the memory store. When set it is the ONLY candidate '
        '— an explicit store never silently falls back to another one.'
    ),
    'MEMGIT_HOME': (
        "Base directory for memgit's per-person state: the licence file and the "
        'install-count answer (default ~/.memgit).'
    ),
    'MEMGIT_PROJECT': (
        'Forces the project label instead of detecting it from the working '
        'directory.'
    ),

    # ── attribution ──────────────────────────────────────────────────────────
    'MEMGIT_AUTHOR': (
        'Explicit author stamped on checkpoints, for multi-agent jobs where '
        'several writers share one machine account. Wins over MEMGIT_CLIENT.'
    ),
    'MEMGIT_CLIENT': (
        'The host that launched this process (claude-code, cursor, ...), '
        'stamped into checkpoints so a memory says where it came from.'
    ),
    'USER': 'Fallback author name when neither MEMGIT_AUTHOR nor MEMGIT_CLIENT is set.',
    'USERNAME': 'Windows fallback for USER.',

    # ── licensing (memgit Pro) ───────────────────────────────────────────────
    'MEMGIT_LICENSE_KEY': (
        'memgit Pro licence key. Never printed in full — `memgit pro status` '
        'shows the last four characters.'
    ),
    'MEMGIT_POLAR_API': 'Overrides the licence-validation API base URL (testing).',
    'MEMGIT_POLAR_ORG_ID': 'Overrides the Polar organisation the licence is checked against.',

    # ── cloud sync (only used after `memgit cloud login`) ────────────────────
    'MEMGIT_CLOUD_API': 'Overrides the memgit cloud API base URL.',
    'MEMGIT_CLOUD_APP': 'Overrides the memgit cloud web app base URL used in printed links.',
    'MEMGIT_CLOUD_NO_CACHE': (
        'Set to 1/true/yes to keep decrypted keys out of credentials.json; the '
        'passphrase is then re-prompted per command.'
    ),
    'SSH_CONNECTION': (
        'Read by memgit cloud login: inside an ssh session it prints the sign-in link and '
        'the ssh -L line instead of opening a browser.'
    ),
    'SSH_TTY': 'As SSH_CONNECTION: marks an ssh session for memgit cloud login.',
    'DISPLAY': (
        'Read by memgit cloud login on Linux: with neither DISPLAY nor WAYLAND_DISPLAY there '
        'is no browser to open, so the sign-in link is printed.'
    ),
    'WAYLAND_DISPLAY': 'As DISPLAY, for Wayland sessions.',
    'MEMGIT_NO_AUTOSYNC': (
        'Set to 1/true/yes to stop saves and session starts from syncing to '
        'memgit cloud in the background, for this process only.'
    ),
    'MEMGIT_WATCH': (
        "While an MCP session is active, memgit holds one change notification per store with memgit cloud, so a teammate's save is pulled within seconds instead of at the next five-minute fetch. It stops after 15 minutes without a tool call. Set to 0/false/no/off to turn it off; reads then fetch every MEMGIT_AUTOSYNC_MAX_AGE seconds as before."
    ),
    'MEMGIT_AUTOSYNC_MAX_AGE': (
        'Seconds after which a read (search, recall, an MCP lookup) starts a '
        'background fetch from memgit cloud (default 300). 0 turns '
        'read-triggered fetching off; saves and session starts still sync.'
    ),
    'MEMGIT_TIPS_URL': (
        'Where memgit tips posts the address (default https://memgit.dev/api/tips). '
        'For tests and self-hosted copies of the site.'
    ),
    'MEMGIT_REF': (
        'A short tag sent once with memgit cloud signup so we know which guide or link brought '
        'you (for example guide-teams). Optional; nothing else is sent.'
    ),
    'MEMGIT_NO_COUNT': (
        'Set to 1/true/yes to never ask about, and never send, the opt-in install '
        'count, whatever was answered before. DO_NOT_TRACK=1 does the same.'
    ),
    'MEMGIT_PACK_INDEX': (
        'Overrides the URL of the public memory pack index read by memgit pack search '
        'and memgit pack install <name> (default https://memgit.dev/packs/index.json).'
    ),
    'MEMGIT_NO_SYNC_HINT': (
        'Set to 1/true/yes to never show the one-line memgit cloud offer in the '
        'session digest, after memgit init, after memgit setup connects a second '
        'AI tool, and after export or backup. The offer is decided from '
        'the store alone and sends nothing.'
    ),
    'MEMGIT_AUTOSYNC_WAIT': (
        'Seconds a session start waits for the fetch from memgit cloud before '
        'rendering the digest (default 3). 0 never waits.'
    ),

    # ── tuning ───────────────────────────────────────────────────────────────
    'MEMGIT_LOCK_TIMEOUT': 'Seconds a writer waits for the store lock before giving up (default 10).',
    'MEMGIT_IDLE_EVICT_SECONDS': (
        'Idle seconds before the MCP server drops its in-memory caches while '
        'staying connected (default 900).'
    ),
    'MEMGIT_HOUSEKEEPING_INTERVAL': 'Seconds between the MCP server\'s housekeeping passes.',

    # ── set by other software, read but never written by memgit ─────────────
    'CLAUDE_PROJECT_DIR': (
        'Set by Claude Code for hook processes; used as one input to project '
        'detection when the working directory is not the project root.'
    ),
    'PYTEST_CURRENT_TEST': (
        'Set by pytest. Its presence suppresses automatic backups, so a test '
        'run never writes into a real backup location.'
    ),
}


def render_table() -> str:
    """The inventory as plain aligned text, for `--help` output or a README."""
    width = max(len(name) for name in KNOWN_ENV_VARS)
    return '\n'.join(
        f'{name.ljust(width)}  {purpose}'
        for name, purpose in sorted(KNOWN_ENV_VARS.items())
    )

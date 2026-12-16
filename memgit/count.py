"""Opt-in install count (owner decision 2026-12-16; API PROTOCOL section 10).

Package downloads overstate users, because build servers, mirrors and scanners fetch every
release. With the user's yes, memgit sends one first_run event and at most one active event a
week, each carrying a random id made once on this machine, the memgit version and how memgit
was installed. Nothing else: no memory, no path, no account, no project name.

No is the default. The question is asked once, only on a terminal, and never when
MEMGIT_NO_COUNT or DO_NOT_TRACK is set. A send runs in a daemon thread with a short timeout,
so it can never slow or break a command, and a failure is not retried.
"""
from __future__ import annotations

import json
import os
import secrets
import threading
import time
from pathlib import Path

WEEK = 7 * 86400
QUESTION = ('Help count real memgit users? memgit would send a random id, its version and how '
            'it was installed, once now and at most once a week. No memory, path or account. '
            'Count this install?')


def _state_path() -> Path:
    base = os.environ.get('MEMGIT_HOME') or str(Path.home() / '.memgit')
    return Path(base) / 'count.json'


def _read() -> dict:
    try:
        return json.loads(_state_path().read_text())
    except (OSError, ValueError):
        return {}


def _write(state: dict) -> None:
    p = _state_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix('.tmp')
        tmp.write_text(json.dumps(state))
        os.replace(tmp, p)
    except OSError:
        pass


def disabled_by_env() -> bool:
    return any((os.environ.get(k) or '').strip() not in ('', '0', 'false', 'no')
               for k in ('MEMGIT_NO_COUNT', 'DO_NOT_TRACK'))


def answered() -> bool:
    return _read().get('answer') in ('yes', 'no')


def enabled() -> bool:
    return not disabled_by_env() and _read().get('answer') == 'yes'


def _url() -> str:
    from .cloud.client import DEFAULT_API_URL
    base = (os.environ.get('MEMGIT_CLOUD_API') or DEFAULT_API_URL).rstrip('/')
    return base + '/v1/installs'


def _post(body: dict, timeout: float = 3.0) -> None:
    import urllib.request
    req = urllib.request.Request(_url(), data=json.dumps(body).encode(), method='POST',
                                 headers={'Content-Type': 'application/json',
                                          'User-Agent': 'memgit-count/1'})
    try:
        urllib.request.urlopen(req, timeout=timeout).close()
    except Exception:
        pass


def _event(state: dict, event: str) -> dict:
    from . import __version__
    from .cloud.attribution import install_channel
    return {'install_id': state['id'], 'event': event, 'version': __version__,
            'channel': install_channel()}


def _send(body: dict, wait: bool) -> None:
    t = threading.Thread(target=_post, args=(body,), daemon=True)
    t.start()
    if wait:
        t.join(3.5)


def set_answer(yes: bool, *, wait: bool = False) -> None:
    """Record the user's answer. A yes makes the id and sends first_run once."""
    state = _read()
    state['answer'] = 'yes' if yes else 'no'
    state['answered_at'] = int(time.time())
    if yes and not disabled_by_env():
        state.setdefault('id', secrets.token_hex(16))
        if not state.get('first_sent'):
            state['first_sent'] = int(time.time())
            state['last_active'] = state['first_sent']
            _write(state)
            _send(_event(state, 'first_run'), wait)
            return
    _write(state)


def ask(console=None) -> None:
    """Ask once, on a terminal only. Anything but an explicit yes is a no."""
    import sys
    if answered() or disabled_by_env() or not sys.stdin.isatty():
        return
    import click
    try:
        yes = click.confirm(QUESTION, default=False)
    except (click.Abort, EOFError):
        yes = False
    set_answer(yes, wait=True)
    if console is not None:
        console.print('[dim]' + ('Counted. Turn it off any time: memgit count off.' if yes else
                                 'Not counted. Change it any time: memgit count on.') + '[/dim]')


def maybe_active(now: int | None = None) -> bool:
    """At most one active event a week, only after a yes. Returns True when one was sent."""
    if not enabled():
        return False
    state = _read()
    if not state.get('id'):
        return False
    now = int(now or time.time())
    if now - int(state.get('last_active') or 0) < WEEK:
        return False
    state['last_active'] = now
    _write(state)
    _send(_event(state, 'active'), wait=False)
    return True

"""Sign the CLI in through the browser (memgit-cloud PROTOCOL.md section 9).

The terminal never sees the passphrase. This module makes a one-time X25519 key pair, a
PKCE verifier and a state value, listens on 127.0.0.1 only, creates a sign-in request and
opens app.memgit.dev. After the user approves there, the browser seals the account private
key to the one-time public key and sends a one-time code to http://127.0.0.1:<port>/callback.
The code plus the verifier buy the tokens and the sealed key, which only this process can open.

On a machine without a browser (a server over ssh) the same flow runs through a forwarded
port: the URL is printed with the ssh -L line that carries the callback home.
"""
from __future__ import annotations

import hashlib
import http.server
import os
import re
import secrets
import socket
import sys
import threading
import time
import webbrowser
from urllib.parse import parse_qs, urlparse

from . import crypto

CALLBACK_PATH = '/callback'

_DONE_PAGE = (b'<!doctype html><meta charset="utf-8"><title>memgit</title>'
              b'<body style="font-family:system-ui;margin:4em;text-align:center">'
              b'<h2>%s</h2><p>You can close this tab and go back to your terminal.</p>')


def fingerprint(public_key: bytes) -> str:
    """Same value the approval page computes: blake2b, 6 bytes, upper-case hex in groups."""
    h = hashlib.blake2b(public_key, digest_size=6).hexdigest().upper()
    return f'{h[0:4]}-{h[4:8]}-{h[8:12]}'


def device_name() -> str:
    name = re.sub(r'[^\w .@()+-]', '', socket.gethostname())[:64].strip()
    return name or 'a computer'


def headless() -> bool:
    """No local browser to open: an ssh session, or Linux without a display."""
    if os.environ.get('SSH_CONNECTION') or os.environ.get('SSH_TTY'):
        return True
    return sys.platform.startswith('linux') and not (
        os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY'))


class _Callback:
    """One-shot listener on 127.0.0.1 that accepts exactly one matching callback."""

    def __init__(self, state: str):
        self.state = state
        self.result: dict | None = None
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                url = urlparse(self.path)
                if url.path != CALLBACK_PATH:
                    self.send_error(404)
                    return
                q = {k: v[0] for k, v in parse_qs(url.query).items()}
                if not secrets.compare_digest(q.get('state', ''), outer.state):
                    self.send_error(400, 'state does not match this sign-in')
                    return
                outer.result = q
                ok = 'error' not in q
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                self.wfile.write(_DONE_PAGE % (b'Signed in.' if ok else b'Sign-in refused.'))

            def log_message(self, *a):  # keep the terminal quiet
                pass

        # 127.0.0.1 only (RFC 8252 section 8.3): never 0.0.0.0, never "localhost".
        self.server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        self.server.timeout = 1.0
        self.port = self.server.server_address[1]

    def wait(self, deadline: float) -> dict | None:
        while self.result is None and time.time() < deadline:
            self.server.handle_request()
        return self.result

    def close(self) -> None:
        self.server.server_close()


def login(api, *, no_browser: bool = False, out=print) -> tuple[dict, bytes]:
    """Run the browser sign-in. Returns (token response body, account private key)."""
    from nacl.public import PrivateKey, SealedBox
    eph = PrivateKey.generate()
    verifier = crypto.b64u(secrets.token_bytes(32))
    challenge = crypto.b64u(hashlib.sha256(verifier.encode()).digest())
    state = crypto.b64u(secrets.token_bytes(16))
    cb = _Callback(state)
    try:
        req = api.cli_login_start({
            'device_pub': crypto.b64u(bytes(eph.public_key)), 'code_challenge': challenge,
            'code_challenge_method': 'S256', 'state': state, 'port': cb.port,
            'device_name': device_name(),
        })
        fp = fingerprint(bytes(eph.public_key))
        if req.get('fingerprint') != fp:
            raise RuntimeError('the server answered with a different key fingerprint; stopped')
        url = req['approve_url']
        out(f'Your sign-in code: {fp}  (the browser page must show the same code)')
        if no_browser or headless():
            out(f'Open this link in a browser where you use memgit:\n  {url}')
            out('If that browser is on another computer, first forward this sign-in to it '
                'by running there:\n'
                f'  ssh -N -L {cb.port}:127.0.0.1:{cb.port} <this machine>')
        else:
            out(f'Opening your browser. If it does not open, visit:\n  {url}')
            threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
        out('Waiting for you to approve in the browser (ten minutes)...')
        result = cb.wait(float(req.get('expires_at') or time.time() + 600))
    finally:
        cb.close()
    if result is None:
        raise RuntimeError('the sign-in request expired before it was approved')
    if 'error' in result:
        raise RuntimeError('sign-in was refused in the browser')
    body = api.cli_login_token(req['request_id'], result.get('code', ''), verifier)
    priv = SealedBox(eph).decrypt(crypto.b64u_decode(body['sealed_key']))
    if bytes(PrivateKey(priv).public_key) != crypto.b64u_decode(body['public_key']):
        raise RuntimeError('the key from the browser does not match this account; not saved')
    return body, priv

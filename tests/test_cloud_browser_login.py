"""Browser sign-in for `memgit cloud login` (memgit-cloud PROTOCOL section 9).

A fake API stands in for the server and the browser: when the CLI creates its request, the
fake approves it by sealing an account key to the CLI's one-time public key and calling the
CLI's 127.0.0.1 callback, as the approval page does. No network leaves the machine."""
from __future__ import annotations

import threading
import urllib.error
import urllib.request

import pytest

pytest.importorskip('nacl')
from nacl.public import PrivateKey, PublicKey, SealedBox  # noqa: E402

from memgit.cloud import browser_login, crypto  # noqa: E402


class FakeApi:
    def __init__(self, *, state_override=None, deny=False, wrong_account=False, fp_override=None):
        self.account = PrivateKey.generate()
        self.state_override = state_override
        self.deny = deny
        self.wrong_account = wrong_account
        self.fp_override = fp_override
        self.started = None
        self.exchanged = None

    def cli_login_start(self, body):
        self.started = body
        pub = crypto.b64u_decode(body['device_pub'])
        fp = self.fp_override or browser_login.fingerprint(pub)
        port, state = body['port'], self.state_override or body['state']
        q = f'error=access_denied&state={state}' if self.deny else f'code=the-code&state={state}'

        def browser():
            try:
                urllib.request.urlopen(f'http://127.0.0.1:{port}/callback?{q}', timeout=5).read()
            except (urllib.error.HTTPError, urllib.error.URLError):
                pass  # the CLI may have stopped listening already
        threading.Timer(0.2, browser).start()
        import time
        return {'request_id': 'rid123', 'fingerprint': fp, 'expires_at': time.time() + 5,
                'approve_url': 'https://app.memgit.dev/cli?request=rid123'}

    def cli_login_token(self, rid, code, verifier):
        self.exchanged = (rid, code, verifier)
        pub = crypto.b64u_decode(self.started['device_pub'])
        sealed = SealedBox(PublicKey(pub)).encrypt(bytes(self.account))
        shown = PrivateKey.generate() if self.wrong_account else self.account
        return {'sealed_key': crypto.b64u(sealed), 'public_key': crypto.b64u(bytes(shown.public_key)),
                'user': {'id': 'u1', 'email': 'a@example.org'}, 'access': 'a', 'refresh': 'r'}


def run(api, **kw):
    lines = []
    return browser_login.login(api, no_browser=True, out=lines.append, **kw), lines


def test_round_trip_returns_the_account_key_and_never_asks_for_a_passphrase():
    api = FakeApi()
    (body, priv), lines = run(api)
    assert priv == bytes(api.account)
    assert body['user']['email'] == 'a@example.org'
    assert api.exchanged[1] == 'the-code'
    assert api.started['code_challenge_method'] == 'S256' and len(api.started['code_challenge']) == 43
    fp = browser_login.fingerprint(crypto.b64u_decode(api.started['device_pub']))
    assert any(fp in line for line in lines)                    # the code the page must match
    assert any('ssh -N -L' in line for line in lines)           # no-browser prints the tunnel


def test_a_callback_with_another_state_is_ignored_and_the_request_expires():
    api = FakeApi(state_override='forged-state-value-000')
    with pytest.raises(RuntimeError, match='expired'):
        run(api)
    assert api.exchanged is None


def test_deny_in_the_browser_stops_without_exchanging():
    api = FakeApi(deny=True)
    with pytest.raises(RuntimeError, match='refused'):
        run(api)
    assert api.exchanged is None


def test_a_key_that_is_not_this_accounts_is_not_saved():
    with pytest.raises(RuntimeError, match='does not match'):
        run(FakeApi(wrong_account=True))


def test_a_server_naming_another_fingerprint_is_stopped_before_the_browser_opens():
    with pytest.raises(RuntimeError, match='fingerprint'):
        run(FakeApi(fp_override='0000-0000-0000'))


def test_the_listener_binds_loopback_only():
    cb = browser_login._Callback('s' * 22)
    try:
        assert cb.server.server_address[0] == '127.0.0.1'
    finally:
        cb.close()


def test_fingerprint_matches_the_server_and_page_formula():
    import hashlib
    pub = bytes(range(32))
    h = hashlib.blake2b(pub, digest_size=6).hexdigest().upper()
    assert browser_login.fingerprint(pub) == f'{h[:4]}-{h[4:8]}-{h[8:]}'

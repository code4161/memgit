"""HTTP client for the memgit cloud API — auth, token refresh, and typed helpers.

Raises CloudError with a human-readable message on any API failure; callers
(commands.py) surface it and exit non-zero. Never touches the local object store.
"""
from __future__ import annotations

import random
import time

import httpx

DEFAULT_API_URL = 'https://api.memgit.dev'
DEVICE_HEADER = 'X-Memgit-Device'

# Retries for calls that are safe to repeat (reads, content-addressed uploads, a
# compare-and-set ref write). Exponential backoff with full jitter, Retry-After
# honoured, as cloud SDKs do (AWS "exponential backoff and jitter", Google
# "truncated exponential backoff"). Before 0.20 one dropped connection or a 503
# ended the whole sync.
RETRY_ATTEMPTS = 6
RETRY_BASE_SECS = 0.5
RETRY_MAX_SECS = 30.0
RETRY_STATUS = {408, 429, 500, 502, 503, 504}
TIMEOUT = httpx.Timeout(connect=10.0, read=120.0, write=120.0, pool=10.0)
# Error text shown to the user and written to autosync logs is kept short: a 422
# used to echo the whole rejected object, 1.6 MB of ciphertext in one log line.
MAX_ERROR_CHARS = 400


def _short(text) -> str:
    text = str(text)
    return text if len(text) <= MAX_ERROR_CHARS else text[:MAX_ERROR_CHARS] + '…'


def _strip_inputs(detail):
    """FastAPI validation errors carry the offending input; drop it."""
    if isinstance(detail, list):
        return [{k: v for k, v in d.items() if k not in ('input', 'ctx')} if isinstance(d, dict) else d
                for d in detail]
    return detail


class CloudError(Exception):
    pass


class ApiClient:
    def __init__(self, api_url: str, cloud_state=None):
        self.api_url = api_url.rstrip('/')
        self._state = cloud_state  # CloudState, for token persistence on refresh
        self._http = httpx.Client(base_url=self.api_url, timeout=TIMEOUT)
        self._sleep = time.sleep  # tests replace it
        self.access: str | None = None
        self.refresh: str | None = None
        if cloud_state:
            creds = cloud_state.creds
            self.access = creds.get('access')
            self.refresh = creds.get('refresh')

    def close(self) -> None:
        self._http.close()

    # ── low-level ────────────────────────────────────────────────────────────
    def _device_headers(self) -> dict:
        # Sent on signup, login and refresh so the server can start the trial when a
        # second machine connects. Without a store there is no device to name.
        return {DEVICE_HEADER: self._state.device_id()} if self._state else {}

    def _backoff(self, attempt: int, retry_after: str | None = None) -> None:
        wait = None
        if retry_after:
            try:
                wait = min(float(retry_after), RETRY_MAX_SECS * 2)
            except ValueError:
                wait = None
        if wait is None:
            wait = random.uniform(0, min(RETRY_MAX_SECS, RETRY_BASE_SECS * (2 ** attempt)))
        self._sleep(wait)

    def _request(self, method: str, path: str, *, json=None, params=None, auth=True,
                 _retry=True, device=False, idempotent=False) -> httpx.Response:
        """One API call. idempotent=True retries transport failures, 408/429 and 5xx.

        A call that is not idempotent (signup, create a team) retries only when the
        connection was never made, since then the server cannot have acted on it.
        """
        headers = self._device_headers() if device else {}
        if auth:
            if not self.access:
                raise CloudError('not logged in — run: memgit cloud login')
            headers['Authorization'] = f'Bearer {self.access}'
        attempt = 0
        while True:
            try:
                r = self._http.request(method, path, json=json, params=params, headers=headers)
            except httpx.HTTPError as e:
                safe = idempotent or isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout))
                if safe and attempt + 1 < RETRY_ATTEMPTS:
                    self._backoff(attempt)
                    attempt += 1
                    continue
                raise CloudError(f'cannot reach {self.api_url}: {_short(e)}') from e
            if idempotent and r.status_code in RETRY_STATUS and attempt + 1 < RETRY_ATTEMPTS:
                self._backoff(attempt, r.headers.get('Retry-After'))
                attempt += 1
                continue
            break
        if r.status_code == 401 and auth and _retry and self.refresh:
            self._do_refresh()
            return self._request(method, path, json=json, params=params, auth=auth, _retry=False,
                                 device=device, idempotent=idempotent)
        return r

    def _check(self, r: httpx.Response, *allowed: int) -> dict:
        if r.status_code in (allowed or (200, 201)):
            return r.json() if r.content else {}
        try:
            detail = _strip_inputs(r.json().get('detail', r.text))
        except (ValueError, AttributeError):
            detail = r.text
        if r.status_code == 402 and isinstance(detail, dict):
            raise CloudError(
                f"{detail.get('message', 'subscription required')}\n"
                f"  upgrade: {detail.get('upgrade_url', 'https://app.memgit.dev/billing')}"
            )
        if r.status_code == 429:
            retry = r.headers.get('Retry-After', '60')
            raise CloudError(f'rate limited — retry in {retry}s')
        raise CloudError(f'API error {r.status_code}: {_short(detail)}')

    def _adopt_saved_tokens(self) -> bool:
        """Take the tokens another process of this store has just saved.

        A refresh token is single use. The background sync worker and a
        foreground command can both find the access token expired and both
        present the same refresh token; the server rotates it for the first
        and answers 401 to the second, which used to report "session expired"
        on a session that was fine (measured 2026-11-11).
        """
        if not self._state:
            return False
        saved = self._state.creds
        if saved.get('refresh') and saved.get('refresh') != self.refresh:
            self.access, self.refresh = saved.get('access'), saved['refresh']
            return True
        return False

    def _do_refresh(self) -> None:
        # Someone may have refreshed between our reading the file and now.
        if self._adopt_saved_tokens():
            return
        r = self._http.post('/v1/auth/refresh', json={'refresh': self.refresh},
                            headers=self._device_headers())
        if r.status_code != 200:
            # Lost a race for the same refresh token: the winner writes its
            # tokens within moments. Wait briefly for them before giving up.
            for _ in range(20):
                if self._adopt_saved_tokens():
                    return
                time.sleep(0.25)
            raise CloudError('session expired — run: memgit cloud login')
        body = r.json()
        self.access, self.refresh = body['access'], body['refresh']
        if self._state:
            self._state.save_creds(access=self.access, refresh=self.refresh)

    def _set_tokens(self, body: dict) -> None:
        self.access, self.refresh = body['access'], body['refresh']

    # ── auth ─────────────────────────────────────────────────────────────────
    def signup(self, email: str, auth_key: str, kdf_salt: str,
               public_key: str, enc_private_key: str, attribution: dict | None = None) -> dict:
        body = {
            'email': email, 'auth_key': auth_key, 'kdf_salt': kdf_salt,
            'public_key': public_key, 'enc_private_key': enc_private_key,
        }
        if attribution:
            body['attribution'] = attribution   # PROTOCOL 4c; older servers ignore it
        r = self._request('POST', '/v1/auth/signup', auth=False, device=True, json=body)
        body = self._check(r, 201)
        self._set_tokens(body)
        return body

    def get_salt(self, email: str) -> str:
        r = self._request('GET', '/v1/auth/salt', auth=False, params={'email': email})
        return self._check(r, 200)['kdf_salt']

    def login(self, email: str, auth_key: str) -> dict:
        r = self._request('POST', '/v1/auth/login', auth=False, device=True,
                          json={'email': email, 'auth_key': auth_key})
        if r.status_code == 401:
            raise CloudError('invalid email or passphrase')
        body = self._check(r, 200)
        self._set_tokens(body)
        return body

    # ── browser sign-in (PROTOCOL section 9) ─────────────────────────────────
    def cli_login_start(self, body: dict) -> dict:
        r = self._request('POST', '/v1/cli/login', auth=False, json=body)
        return self._check(r, 201)

    def cli_login_token(self, request_id: str, code: str, verifier: str) -> dict:
        r = self._request('POST', f'/v1/cli/login/{request_id}/token', auth=False, device=True,
                          json={'code': code, 'code_verifier': verifier})
        body = self._check(r, 200)
        self._set_tokens(body)
        return body

    def me(self) -> dict:
        return self._check(self._request('GET', '/v1/me', idempotent=True), 200)

    # ── teams / invites / repos ──────────────────────────────────────────────
    def create_team(self, name_enc: str, wrapped_team_key: str) -> dict:
        return self._check(self._request('POST', '/v1/teams', json={
            'name_enc': name_enc, 'wrapped_team_key': wrapped_team_key}), 201)

    def my_teams(self) -> list[dict]:
        return self._check(self._request('GET', '/v1/teams', idempotent=True), 200)

    def team_detail(self, team_id: str) -> dict:
        return self._check(self._request('GET', f'/v1/teams/{team_id}', idempotent=True), 200)

    def create_invite(self, team_id: str, box: str, verifier: str,
                      uses: int = 10, expires_in_days: int = 14) -> dict:
        return self._check(self._request('POST', f'/v1/teams/{team_id}/invites', json={
            'box': box, 'verifier': verifier, 'uses': uses,
            'expires_in_days': expires_in_days}), 201)

    def preview_invite(self, invite_id: str, verifier: str) -> dict:
        return self._check(self._request('POST', f'/v1/invites/{invite_id}/preview',
                                         json={'verifier': verifier}), 200)

    def accept_invite(self, invite_id: str, verifier: str, wrapped_team_key: str) -> dict:
        return self._check(self._request('POST', f'/v1/invites/{invite_id}/accept', json={
            'verifier': verifier, 'wrapped_team_key': wrapped_team_key}), 201)

    def create_repo(self, team_id: str, name_enc: str) -> dict:
        return self._check(self._request('POST', f'/v1/teams/{team_id}/repos',
                                         json={'name_enc': name_enc}), 201)

    # ── refs / objects ───────────────────────────────────────────────────────
    def list_refs(self, repo_id: str) -> list[dict]:
        return self._check(self._request('GET', f'/v1/repos/{repo_id}/refs', idempotent=True), 200)

    def watch_ref(self, repo_id: str, ref_id: str, version: int, wait: float) -> httpx.Response:
        """Held by the server until the ref's version differs from `version` or `wait` passes.

        Returns the raw response: the watcher decides what a 404 (an older server),
        a 429 or a 5xx means, and it paces its own retries, so nothing retries here.
        """
        return self._request('GET', f'/v1/repos/{repo_id}/refs/{ref_id}/watch',
                             params={'version': int(version), 'wait': wait})

    def put_ref(self, repo_id: str, ref_id: str, name_enc: str, value_enc: str,
                expected_version: int) -> dict:
        r = self._request('PUT', f'/v1/repos/{repo_id}/refs/{ref_id}', json={
            'name_enc': name_enc, 'value_enc': value_enc,
            'expected_version': expected_version}, idempotent=True)
        if r.status_code == 409:
            raise RefConflict(r.json().get('detail', {}))
        return self._check(r, 200)

    def missing_objects(self, repo_id: str, ids: list[str]) -> list[str]:
        out: list[str] = []
        for i in range(0, len(ids), 500):
            r = self._request('POST', f'/v1/repos/{repo_id}/objects/missing',
                              json={'ids': ids[i:i + 500]}, idempotent=True)
            out.extend(self._check(r, 200)['missing'])
        return out

    def upload_objects(self, repo_id: str, objects: list[dict]) -> int:
        stored = 0
        for i in range(0, len(objects), 100):
            r = self._request('POST', f'/v1/repos/{repo_id}/objects',
                              json={'objects': objects[i:i + 100]}, idempotent=True)
            stored += self._check(r, 201)['stored']
        return stored

    def get_objects(self, repo_id: str, ids: list[str]) -> list[dict]:
        out: list[dict] = []
        for i in range(0, len(ids), 100):
            r = self._request('POST', f'/v1/repos/{repo_id}/objects/get',
                              json={'ids': ids[i:i + 100]}, idempotent=True)
            out.extend(self._check(r, 200)['objects'])
        return out


class RefConflict(CloudError):
    def __init__(self, detail: dict):
        self.current_version = detail.get('current_version', 0)
        self.value_enc = detail.get('value_enc')
        super().__init__('remote ref changed — pull first (memgit cloud sync)')

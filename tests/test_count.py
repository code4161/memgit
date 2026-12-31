"""Opt-in install count: no is the default, a yes sends first_run once, active at most weekly."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from click.testing import CliRunner

from memgit import count
from memgit.cli import cli


@pytest.fixture
def api(monkeypatch):
    got = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            got.append((self.path, json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = HTTPServer(('127.0.0.1', 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv('MEMGIT_CLOUD_API', f'http://127.0.0.1:{srv.server_port}')
    yield got
    srv.shutdown()
    srv.server_close()


def test_nothing_is_sent_without_a_yes(api):
    assert not count.enabled() and not count.answered()
    assert count.maybe_active() is False
    count.set_answer(False, wait=True)
    assert count.answered() and not count.enabled()
    assert count.maybe_active(10 ** 10) is False
    assert api == []


def test_yes_sends_first_run_once_with_only_id_version_and_channel(api):
    count.set_answer(True, wait=True)
    count.set_answer(True, wait=True)
    assert len(api) == 1
    path, body = api[0]
    assert path == '/v1/installs' and body['event'] == 'first_run'
    assert set(body) == {'install_id', 'event', 'version', 'channel'}
    assert len(body['install_id']) == 32


def test_active_at_most_once_a_week(api, monkeypatch):
    count.set_answer(True, wait=True)
    first = count._read()['last_active']
    assert count.maybe_active(first + 3600) is False
    assert count.maybe_active(first + count.WEEK) is True
    assert count.maybe_active(first + count.WEEK + 60) is False


def test_env_turns_it_off_whatever_was_answered(api, monkeypatch):
    count.set_answer(True, wait=True)
    api.clear()
    monkeypatch.setenv('DO_NOT_TRACK', '1')
    assert not count.enabled() and count.maybe_active(10 ** 10) is False
    assert api == []


def test_count_command_on_off_status(api):
    r = CliRunner()
    assert 'not asked yet' in r.invoke(cli, ['count']).output
    assert 'on' in r.invoke(cli, ['count', 'on']).output and count.enabled()
    assert 'install count off' in r.invoke(cli, ['count', 'off']).output and not count.enabled()


def test_ask_never_prompts_without_a_terminal(api, monkeypatch):
    count.ask()
    assert not count.answered() and api == []

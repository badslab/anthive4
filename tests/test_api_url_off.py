"""``api_url: off`` (lib/config.py, doc/DEPLOY_CONTAINERS.md "Keyless containers"): a host with no api makes no
call to ant-serve and never sends the internal secret; the default path (no api_url) is unchanged, and ant-sync
tells an api that is not reachable from one that refused the secret.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import os
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import config

REPO = Path(__file__).resolve().parent.parent
ANT_SYNC = REPO / 'bin' / 'ops' / 'ant-sync'


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Clean ANTHIVE_* env, a fresh warn-once set, a config file of our own (``write(text)``), a known secret."""
    for key in list(os.environ):
        if key.startswith('ANTHIVE_'):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(config, '_WARNED_ONCE', set())
    monkeypatch.setenv('ANTHIVE_INTERNAL_SECRET', 'site-secret')
    cfg_file = tmp_path / 'anthive.yaml'

    def write(text: str) -> None:
        cfg_file.write_text(f'state_dir: {tmp_path / "state"}\n{text}')
        monkeypatch.setenv('ANTHIVE_CONFIG', str(cfg_file))

    write('')
    monkeypatch.write = write
    return monkeypatch


@pytest.fixture
def no_http(monkeypatch):
    """Any urlopen fails the test: with the api off no request may be made."""
    calls = []

    def refuse(*args, **kwargs):
        calls.append(args)
        raise AssertionError(f'an HTTP request was made: {args}')

    monkeypatch.setattr(urllib.request, 'urlopen', refuse)
    return calls


def _load_ant_sync():
    loader = importlib.machinery.SourceFileLoader('ant_sync_api_off_test', str(ANT_SYNC))
    spec = importlib.util.spec_from_loader('ant_sync_api_off_test', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


@pytest.mark.parametrize('text', ['api_url: off', 'api_url: OFF', "api_url: 'off'", 'api_url: none',
                                  "api_url: 'None '", 'api_url: false'])
def test_off_words_in_the_config(env, text):
    env.write(text + '\n')
    cfg = config.load_config()
    assert config.api_url_off(cfg)
    assert config.get_api_url(cfg) == config.API_OFF_URL
    assert config.internal_auth_headers() == {}


def test_env_off_wins_and_env_url_overrides_a_config_off(env):
    env.setenv('ANTHIVE_API_URL', 'off')
    assert config.api_url_off(config.load_config())
    env.write('api_url: off\n')
    env.setenv('ANTHIVE_API_URL', 'http://127.0.0.1:7/')
    assert not config.api_url_off(config.load_config())
    assert config.get_api_url(config.load_config()) == 'http://127.0.0.1:7'


def test_default_path_unchanged(env, capsys):
    cfg = config.load_config()
    assert not config.api_url_off(cfg)
    assert config.api_url_is_default(cfg)
    assert config.get_api_url(cfg) == 'http://localhost:8080'
    assert config.internal_auth_headers() == {'X-Anthive-Internal': 'site-secret'}
    assert config.api_call_allowed('http://localhost:8080/api/')
    assert config.api_call_allowed('http://localhost:8080/api/')
    err = capsys.readouterr().err
    assert err.count('api_url is not set') == 1          # warned once that the default was used
    env.write('api_url: http://127.0.0.1:9123\n')
    assert config.api_call_allowed('http://127.0.0.1:9123')
    assert 'api_url is not set' not in capsys.readouterr().err


def test_api_call_allowed_says_it_once(env, capsys):
    env.write('api_url: off\n')
    assert not config.api_call_allowed(config.get_api_url())
    assert not config.api_call_allowed(f'{config.get_api_url()}/api/', 'rescan')
    assert not config.api_call_allowed(None)
    assert capsys.readouterr().err.splitlines() == ['ant-serve: api_url is off, no rescan/release asked']


def test_ant_sync_makes_no_request_and_still_wants_the_marker(env, no_http, capsys):
    env.write('api_url: off\n')
    ant_sync = _load_ant_sync()
    url = ant_sync._ant_serve_url(config.load_config())
    assert ant_sync._admin_post(url, '/admin/release/G/x') == ant_sync.API_OFF
    ant_sync._rescan(url)
    assert no_http == []
    assert ant_sync._RESCAN['unconfirmed']               # --placed-marker still gets written
    out = capsys.readouterr()
    assert 'ant-serve catalog refresh: skipped (api_url is off)' in out.out
    assert out.err.count('api_url is off') == 1


def test_anthive_db_and_ingest_client_make_no_request(env, no_http):
    import anthive_db
    import ingest_pipeline
    env.write('api_url: off\n')
    base = f'{config.get_api_url()}/api/'
    assert anthive_db._post_ant_serve(base, '/admin/release/G/x', on_failure='raise') is None
    with pytest.raises(ingest_pipeline.ApiOff):
        ingest_pipeline.ApiClient(config.get_api_url(), config.internal_auth_headers()).rescan()
    assert no_http == []


class _Answer:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_ant_sync_default_path_sends_the_secret(env, monkeypatch):
    seen = []

    def answer(request, timeout=None):
        seen.append((request.full_url, request.get_header('X-anthive-internal')))
        return _Answer(200)

    monkeypatch.setattr(urllib.request, 'urlopen', answer)
    ant_sync = _load_ant_sync()
    assert ant_sync._admin_post('http://localhost:8080', '/admin/rescan') == 200
    assert seen == [('http://localhost:8080/admin/rescan', 'site-secret')]


def test_ant_sync_tells_refused_from_unreachable(env, monkeypatch, capsys):
    ant_sync = _load_ant_sync()

    def refused(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 401, 'Unauthorized', {}, io.BytesIO(b''))

    monkeypatch.setattr(urllib.request, 'urlopen', refused)
    ant_sync._rescan('http://127.0.0.1:9123')
    out = capsys.readouterr()
    assert ('ant-serve catalog refresh: WARNING: the api at http://127.0.0.1:9123 refused the internal secret '
            '(HTTP 401)') in out.out
    assert 'WARNING: the api at http://127.0.0.1:9123 refused the internal secret (HTTP 401)' in out.err

    def unreachable(request, timeout=None):
        raise urllib.error.URLError(ConnectionRefusedError(111, 'refused'))

    monkeypatch.setattr(urllib.request, 'urlopen', unreachable)
    ant_sync._rescan('http://127.0.0.1:9123')
    assert ('ant-serve catalog refresh: skipped (ant-serve not reachable at http://127.0.0.1:9123)'
            in capsys.readouterr().out)

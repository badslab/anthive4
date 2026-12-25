"""site.yaml ``mcp.oauth`` in bin/ops/ant-stack (2.56.0, doc/MCP_OAUTH.md).

Validation (authelia only, port range, token_auth), the secrets (HMAC, RSA signing key, the claude.ai client's
PBKDF2 digest; 0600, never in a rendered file), Authelia's ``identity_providers.oidc`` (clients, PKCE, audience,
the template line that reads the key file), the serve config's ``mcp.oauth`` block, the compose override (Authelia
env, Caddy's ungated /mcp), the /.well-known snippet, ``mcp-oauth-secret`` and the check advice. The Caddy test
runs the real Caddyfile (skipped without a ``caddy`` binary): with OAuth on, /mcp skips the cookie gate and the
discovery URLs reach ant-mcp and Authelia; with OAuth off nothing changes.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import json
import subprocess
import threading
import time
import urllib.error
import urllib.request

import pytest
import yaml

from tests.test_ant_stack_hardening import (REPO, _caddy, _caddy_env, _free_port, _host_snippets,  # noqa: F401
                                            _site, _write_site, ant_stack)

OAUTH_ON = {'oauth': {'enabled': True}}


def _oauth_site(ant_stack, tmp_path, **overrides):
    overrides.setdefault('mcp', OAUTH_ON)
    return _site(ant_stack, tmp_path, **overrides)


def _secret_args(tmp_path, rotate=False):
    return argparse.Namespace(site=str(tmp_path / 'site.yaml'), rotate=rotate)


def _make_client_secret(ant_stack, tmp_path, capsys, rotate=False) -> str:
    capsys.readouterr()
    assert ant_stack.cmd_mcp_oauth_secret(_secret_args(tmp_path, rotate)) == 0
    out = capsys.readouterr().out
    return next(line.split(':', 1)[1].strip() for line in out.splitlines() if line.startswith('client secret:'))


def _ab64_decode(text: str) -> bytes:
    text = text.replace('.', '+')
    return base64.b64decode(text + '=' * (-len(text) % 4))


def _digest_matches(digest: str, secret: str) -> bool:
    """Authelia's check of a `$pbkdf2-sha512$rounds$salt$hash` digest."""
    _empty, scheme, rounds, salt, derived = digest.split('$')
    assert scheme == 'pbkdf2-sha512'
    expected = _ab64_decode(derived)
    return hashlib.pbkdf2_hmac('sha512', secret.encode(), _ab64_decode(salt), int(rounds), len(expected)) == expected


# ── validation ───────────────────────────────────────────────────────────────

def test_off_by_default_renders_nothing_of_oauth(tmp_path, ant_stack):
    site = _site(ant_stack, tmp_path)
    assert not ant_stack.mcp_oauth_enabled(site)
    ant_stack.ensure_secrets(site)
    stack = ant_stack.render(site, quiet=True)
    served = yaml.safe_load((stack / 'anthive.yaml').read_text())
    assert served['mcp']['oauth'] == {'enabled': False}
    authelia = ant_stack.parse_authelia_config((tmp_path / 'state' / 'authelia' / 'configuration.yml').read_text())
    assert 'identity_providers' not in authelia
    compose = yaml.safe_load((stack / 'compose.site.yaml').read_text())
    assert 'ANTHIVE_MCP_UNGATED' not in compose['services']['caddy']['environment']
    assert 'X_AUTHELIA_CONFIG_FILTERS' not in (compose['services']['authelia'].get('environment') or {})
    wellknown = (stack / 'caddy' / 'wellknown.caddy').read_text()
    assert 'not_supported' in wellknown and 'reverse_proxy' not in wellknown
    assert not (tmp_path / 'state' / ant_stack.OIDC_JWKS_KEY_FILE).exists()


@pytest.mark.parametrize('overrides,message', [
    ({'auth': {'mode': 'basic', 'users': [{'name': 'boss', 'groups': ['admins']}]}, 'mcp': OAUTH_ON},
     'needs auth.mode authelia'),
    ({'mcp': {'oauth': {'enabled': 'yes'}}}, 'must be true or false'),
    ({'mcp': {'oauth': {'enabled': True, 'claude_code_port': 80}}}, 'port number from 1024'),
    ({'mcp': {'oauth': {'enabled': True, 'claude_code_port': True}}}, 'port number from 1024'),
    ({'mcp': {'oauth': {'enabled': True, 'token_auth': 'none'}}}, 'token_auth must be one of'),
    ({'mcp': {'oauth': True}}, 'must be a mapping'),
])
def test_validation(tmp_path, ant_stack, overrides, message):
    with pytest.raises(ant_stack.SiteError, match=message):
        _site(ant_stack, tmp_path, **overrides)


def test_site_example_documents_the_block(tmp_path, ant_stack):
    example = yaml.safe_load((REPO / 'site.example.yaml').read_text())
    assert example['mcp']['oauth'] == {'enabled': False, 'claude_code_port': 33418,
                                       'token_auth': 'client_secret_basic'}
    site = _oauth_site(ant_stack, tmp_path)
    assert not any('mcp.oauth' in str(problem) for problem in site['_key_problems'])


# ── secrets and the Authelia config ─────────────────────────────────────────

def test_secrets_are_made_once_and_stay_out_of_rendered_files(tmp_path, ant_stack):
    site = _oauth_site(ant_stack, tmp_path)
    created = ant_stack.ensure_secrets(site)
    state = tmp_path / 'state'
    key_file, hmac_file = state / ant_stack.OIDC_JWKS_KEY_FILE, state / ant_stack.OIDC_HMAC_FILE
    assert ant_stack.OIDC_JWKS_KEY_FILE in created and ant_stack.OIDC_HMAC_FILE in created
    for path in (key_file, hmac_file):
        assert oct(path.stat().st_mode & 0o777) == '0o600'
    key_pem = key_file.read_text()
    assert key_pem.startswith('-----BEGIN RSA PRIVATE KEY-----')
    hmac_value = hmac_file.read_text().strip()
    assert len(hmac_value) == 128
    assert ant_stack.ensure_secrets(site) == []                # kept, never rotated by a second run
    assert key_file.read_text() == key_pem
    stack = ant_stack.render(site, quiet=True)
    rendered = [p for p in stack.rglob('*') if p.is_file()] + [state / 'authelia' / 'configuration.yml']
    body = key_pem.splitlines()[1]
    for path in rendered:
        text = path.read_text()
        assert body not in text, path
        assert hmac_value not in text, path


def test_authelia_oidc_block(tmp_path, ant_stack, capsys):
    site = _oauth_site(ant_stack, tmp_path, mcp={'oauth': {'enabled': True, 'claude_code_port': 40123,
                                                           'token_auth': 'client_secret_post'}})
    ant_stack.ensure_secrets(site)
    ant_stack.render(site, quiet=True)
    config_path = tmp_path / 'state' / 'authelia' / 'configuration.yml'
    text = config_path.read_text()
    assert ('key: {{ secret "/config/secrets/oidc_jwks_rsa.pem" | mindent 8 "|" | msquote }}' in text)
    assert ant_stack.OIDC_KEY_PLACEHOLDER not in text
    oidc = ant_stack.parse_authelia_config(text)['identity_providers']['oidc']
    assert oidc['enforce_pkce'] == 'always'
    assert oidc['lifespans']['access_token'] == '1h'
    assert oidc['claims_policies'] == {'anthive_mcp': {'access_token': ['preferred_username', 'groups']}}
    assert oidc['jwks'][0]['key_id'] == 'anthive-oidc-1' and oidc['jwks'][0]['algorithm'] == 'RS256'
    # no secret yet: only the public Claude Code client
    assert [client['client_id'] for client in oidc['clients']] == ['anthive-claude-code']
    code = oidc['clients'][0]
    assert code['public'] is True and code['token_endpoint_auth_method'] == 'none'
    assert code['redirect_uris'] == ['http://localhost:40123/callback', 'http://127.0.0.1:40123/callback']
    assert code['consent_mode'] == 'explicit'
    secret = _make_client_secret(ant_stack, tmp_path, capsys)
    ant_stack.render(site, quiet=True)
    oidc = ant_stack.parse_authelia_config(config_path.read_text())['identity_providers']['oidc']
    clients = {client['client_id']: client for client in oidc['clients']}
    claude = clients['anthive-claude']
    assert claude['public'] is False
    assert claude['redirect_uris'] == ['https://claude.ai/api/mcp/auth_callback']
    assert claude['token_endpoint_auth_method'] == 'client_secret_post'
    assert _digest_matches(claude['client_secret'], secret)
    assert secret not in config_path.read_text()
    for client in clients.values():
        assert client['audience'] == ['https://anthive.example.org/mcp']
        assert client['require_pkce'] is True and client['pkce_challenge_method'] == 'S256'
        assert client['access_token_signed_response_alg'] == 'RS256'
        assert client['grant_types'] == ['authorization_code', 'refresh_token']
        assert client['claims_policy'] == 'anthive_mcp'


def test_template_code_from_site_yaml_is_refused(tmp_path, ant_stack):
    """With the template filter on, Authelia evaluates the whole configuration.yml: no '{{' may come from site.yaml."""
    site = _oauth_site(ant_stack, tmp_path, auth={'mode': 'authelia', 'smtp': {
        'address': 'submission://mail.example.org:587', 'sender': 'a@example.org',
        'subject': '[x {{ env "HOME" }}] {title}'}})
    ant_stack.ensure_secrets(site)
    with pytest.raises(ant_stack.SiteError, match='template'):
        ant_stack.render_authelia(site)


def test_user_admin_check_reads_the_templated_config(tmp_path, ant_stack):
    """The two-factor rule check parses configuration.yml; the template line must not break it."""
    site = _oauth_site(ant_stack, tmp_path)
    ant_stack.ensure_secrets(site)
    ant_stack.render(site, quiet=True)
    text = (tmp_path / 'state' / 'authelia' / 'configuration.yml').read_text()
    assert ant_stack.user_admin_rule_findings(site, text) == []


def test_digest_format_matches_authelia_example(ant_stack):
    """Authelia's documented digest of 'insecure_secret' verifies with the same check our digests pass."""
    documented = ('$pbkdf2-sha512$310000$c8p78n7pUMln0jzvd4aK4Q$JNRBzwAo0ek5qKn50cFzzvE9RXV88h1wJn5KGiHrD0YKtZaR/'
                  'nCb2CJPOsKaPK0hjf.9yHxzQGZziziccp6Yng')
    assert _digest_matches(documented, 'insecure_secret')
    ours = ant_stack._pbkdf2_digest('another secret')
    assert ours.startswith('$pbkdf2-sha512$310000$') and '+' not in ours and '=' not in ours
    assert _digest_matches(ours, 'another secret') and not _digest_matches(ours, 'another secreT')


# ── serve config, compose, Caddy snippet ────────────────────────────────────

def test_serve_config_and_compose(tmp_path, ant_stack):
    site = _oauth_site(ant_stack, tmp_path)
    ant_stack.ensure_secrets(site)
    stack = ant_stack.render(site, quiet=True)
    for name in ('anthive.yaml', 'anthive-api.yaml'):
        oauth = yaml.safe_load((stack / name).read_text())['mcp']['oauth']
        assert oauth == {'enabled': True, 'issuer': 'https://anthive.example.org/authelia',
                         'resource': 'https://anthive.example.org/mcp',
                         'jwks_url': 'http://authelia:9091/authelia/jwks.json',
                         'client_ids': ['anthive-claude', 'anthive-claude-code'],
                         'scopes': ['openid', 'profile', 'groups', 'offline_access'],
                         'claude_code_port': 33418, 'claude_ai_client': False}
    compose = yaml.safe_load((stack / 'compose.site.yaml').read_text())
    assert compose['services']['caddy']['environment']['ANTHIVE_MCP_UNGATED'] == '/mcp /mcp/*'
    assert compose['services']['authelia']['environment'] == {
        'AUTHELIA_IDENTITY_PROVIDERS_OIDC_HMAC_SECRET_FILE': '/config/secrets/oidc_hmac',
        'X_AUTHELIA_CONFIG_FILTERS': 'template'}
    # only Authelia gets the signing key: no other service mounts authelia/secrets
    for name, service in compose['services'].items():
        if name == 'authelia':
            continue
        for mount in service.get('volumes') or []:
            source = mount['source'] if isinstance(mount, dict) else str(mount).split(':')[0]
            assert 'authelia' not in str(source) or 'users' in str(source), (name, source)
    wellknown = (stack / 'caddy' / 'wellknown.caddy').read_text()
    assert '/.well-known/oauth-protected-resource' in wellknown
    assert 'rewrite * /authelia/.well-known/oauth-authorization-server' in wellknown


def test_mcp_off_renders_no_oauth_and_check_says_so(tmp_path, ant_stack):
    site = _oauth_site(ant_stack, tmp_path, ui={'mcp': False})
    assert not ant_stack.mcp_oauth_enabled(site)
    ids = [problem.id for problem in ant_stack._check_mcp_oauth(site)]
    assert ids == ['mcp_oauth_mcp_off']


def test_check_advice(tmp_path, ant_stack, capsys):
    site = _oauth_site(ant_stack, tmp_path)
    found = ant_stack._check_mcp_oauth(site)
    assert {problem.id for problem in found} == {'mcp_oauth_key_missing', 'mcp_oauth_client_secret_missing'}
    assert all(problem.scope == ant_stack.ADVICE_SCOPE for problem in found)
    ant_stack.ensure_secrets(site)
    assert [problem.id for problem in ant_stack._check_mcp_oauth(site)] == ['mcp_oauth_client_secret_missing']
    _make_client_secret(ant_stack, tmp_path, capsys)
    assert ant_stack._check_mcp_oauth(site) == []
    assert 'anthive-claude (claude.ai, secret set)' in capsys.readouterr().out
    for problem in found:
        assert ant_stack.PROBLEM_ID_RE.fullmatch(problem.id)


# ── mcp-oauth-secret ────────────────────────────────────────────────────────

def test_mcp_oauth_secret_prints_once_and_refuses_a_second_time(tmp_path, ant_stack, capsys):
    site = _oauth_site(ant_stack, tmp_path)
    ant_stack.ensure_secrets(site)
    first = _make_client_secret(ant_stack, tmp_path, capsys)
    digest_file = tmp_path / 'state' / ant_stack.OIDC_CLAUDE_DIGEST_FILE
    assert oct(digest_file.stat().st_mode & 0o777) == '0o600'
    assert first not in digest_file.read_text()
    with pytest.raises(ant_stack.SiteError, match='--rotate'):
        ant_stack.cmd_mcp_oauth_secret(_secret_args(tmp_path))
    second = _make_client_secret(ant_stack, tmp_path, capsys, rotate=True)
    assert second != first and _digest_matches(digest_file.read_text().strip(), second)


def test_mcp_oauth_secret_needs_oauth_on(tmp_path, ant_stack):
    _write_site(tmp_path)
    with pytest.raises(ant_stack.SiteError, match='mcp.oauth.enabled is not on'):
        ant_stack.cmd_mcp_oauth_secret(_secret_args(tmp_path))


# ── the real Caddyfile ──────────────────────────────────────────────────────

class _Backends(http.server.BaseHTTPRequestHandler):
    """Authelia and ant-mcp on one port: forward-auth says 'not signed in' (401), the rest echoes the path."""

    def _answer(self):
        if self.path.startswith('/authelia/api/authz/'):
            self.send_response(401)
            self.end_headers()
            return
        body = json.dumps({'path': self.path}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _answer
    do_POST = _answer

    def log_message(self, *args):
        pass


def _fetch(port: int, path: str, proc) -> tuple[int, bytes]:
    deadline = time.monotonic() + 15
    while True:
        try:
            request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers={'Host': 'anthive.example.org'})
            with urllib.request.urlopen(request, timeout=3) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()
        except OSError:
            if proc.poll() is not None:
                pytest.fail(proc.stderr.read().decode()[-2000:])
            if time.monotonic() > deadline:
                raise
            time.sleep(0.3)


@pytest.mark.parametrize('oauth_on', [True, False])
def test_caddy_routes_discovery_and_ungates_mcp_only_with_oauth(tmp_path, ant_stack, oauth_on):
    caddy = _caddy()
    if caddy is None:
        pytest.skip('caddy not installed')
    site = _site(ant_stack, tmp_path, tls={'mode': 'off'}, ports={'bind': '127.0.0.1'},
                 mcp={'oauth': {'enabled': oauth_on}})
    ant_stack.ensure_secrets(site)
    stack = ant_stack.render(site, quiet=True)
    _host_snippets(ant_stack, stack)
    server = http.server.HTTPServer(('127.0.0.1', 0), _Backends)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = _free_port()
    env = _caddy_env(ant_stack, site, stack, port, server.server_port, server.server_port)
    environment = yaml.safe_load((stack / 'compose.site.yaml').read_text())['services']['caddy']['environment']
    for name in ('ANTHIVE_MCP_SNIPPET', 'ANTHIVE_JUPYTER_SNIPPET', 'ANTHIVE_WELLKNOWN_SNIPPET'):
        env[name] = environment[name].replace(ant_stack.C_CADDY_SNIPPETS, str(stack / 'caddy'))
    env.pop('ANTHIVE_MCP_UNGATED', None)
    if 'ANTHIVE_MCP_UNGATED' in environment:
        env['ANTHIVE_MCP_UNGATED'] = environment['ANTHIVE_MCP_UNGATED']
    proc = subprocess.Popen([caddy, 'run', '--config', str(REPO / 'config' / 'Caddyfile'), '--adapter', 'caddyfile'],
                            env=env, cwd=tmp_path, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        mcp_status, mcp_body = _fetch(port, '/mcp', proc)
        prm = _fetch(port, '/.well-known/oauth-protected-resource/mcp', proc)
        prm_root = _fetch(port, '/.well-known/oauth-protected-resource', proc)
        as_meta = _fetch(port, '/.well-known/oauth-authorization-server/authelia', proc)
        oidc_meta = _fetch(port, '/.well-known/openid-configuration/authelia', proc)
        other = _fetch(port, '/.well-known/oauth-authorization-server', proc)
        link = _fetch(port, '/mcp/u/amcp_test', proc)
        page = _fetch(port, '/datasets', proc)
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        server.shutdown()
    assert link[0] == 200 and json.loads(link[1])['path'] == '/mcp/u/amcp_test'     # links: unchanged
    assert page[0] == 401                                                           # web pages stay gated
    assert other[0] == 404 and json.loads(other[1])['error'] in ('not_found', 'not_supported')
    if oauth_on:
        assert mcp_status == 200 and json.loads(mcp_body)['path'] == '/mcp'
        assert json.loads(prm[1])['path'] == '/.well-known/oauth-protected-resource/mcp'
        assert json.loads(prm_root[1])['path'] == '/.well-known/oauth-protected-resource'
        assert json.loads(as_meta[1])['path'] == '/authelia/.well-known/oauth-authorization-server'
        assert json.loads(oidc_meta[1])['path'] == '/authelia/.well-known/openid-configuration'
    else:
        assert mcp_status == 401                                                    # cookie gate as before
        for status, body in (prm, prm_root, as_meta, oidc_meta):
            assert status == 404 and json.loads(body)['error'] == 'not_supported'

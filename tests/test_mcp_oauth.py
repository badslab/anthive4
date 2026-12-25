"""OAuth access tokens for ant-mcp next to the personal links (2.56.0, lib/mcp_oauth.py, doc/MCP_OAUTH.md).

The token shape follows what Authelia 4.39.28 issues (checked against a scratch Authelia on 2026-12-25): an
RS256 JWT with header ``typ: at+jwt`` and a ``kid``, ``aud`` = the MCP URL, ``iss`` = ``https://<host>/authelia``,
``client_id``, ``preferred_username`` and ``groups`` (claims policy), ``scp``, ``exp``/``iat``/``nbf``/``jti``.

Unit tests cover the checks of ``verify_access_token``; the HTTP tests run the app ant-mcp serves
(``build_http_app``) with ``mcp.oauth`` on, a mock ant-serve verify and a mock JWKS endpoint.
"""
from __future__ import annotations

import asyncio
import importlib.machinery
import importlib.util
import json
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

jwt = pytest.importorskip('jwt')
pytest.importorskip('cryptography')
httpx = pytest.importorskip('httpx')
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / 'lib'))
import mcp_oauth  # noqa: E402

HOST = 'anthive.example.org'
ISSUER = f'https://{HOST}/authelia'
RESOURCE = f'https://{HOST}/mcp'
JWKS_URL = 'http://authelia:9091/authelia/jwks.json'
SETTINGS = mcp_oauth.OAuthSettings(issuer=ISSUER, resource=RESOURCE, jwks_url=JWKS_URL)
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
KID = 'anthive-oidc-1'


def _jwk(private_key, kid: str = KID) -> dict:
    public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    return {**public, 'kid': kid, 'use': 'sig', 'alg': 'RS256'}


def _claims(**overrides) -> dict:
    now = int(time.time())
    claims = {'aud': [RESOURCE], 'client_id': 'anthive-claude', 'exp': now + 3600, 'groups': ['users', 'admins'],
              'iat': now, 'iss': ISSUER, 'jti': 'j-1', 'nbf': now, 'preferred_username': 'alice',
              'scp': ['openid', 'profile', 'groups', 'offline_access'], 'sub': '6b359790-508b-408f-b6d1-51ca44421764'}
    claims.update(overrides)
    return {key: value for key, value in claims.items() if value is not None}


def _token(claims: dict | None = None, key=KEY, kid: str = KID, typ: str = 'at+jwt', alg: str = 'RS256') -> str:
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    return jwt.encode(claims or _claims(), pem, algorithm=alg, headers={'kid': kid, 'typ': typ})


def _jwks_cache(document: dict | None = None, calls: list | None = None) -> mcp_oauth.JwksCache:
    async def fetch():
        if calls is not None:
            calls.append(1)
        return document if document is not None else {'keys': [_jwk(KEY)]}
    return mcp_oauth.JwksCache(fetch=fetch)


def _admin_rule(user, groups):
    return 'admins' in groups


def _verify(token: str, jwks=None) -> dict:
    return asyncio.run(mcp_oauth.verify_access_token(token, SETTINGS, jwks or _jwks_cache(), is_admin=_admin_rule))


def _refused(token: str, jwks=None) -> str:
    with pytest.raises(mcp_oauth.OAuthTokenError) as caught:
        _verify(token, jwks)
    return caught.value.reason


# ── verify_access_token ─────────────────────────────────────────────────────────

def test_a_good_token_gives_the_link_identity_shape():
    assert _verify(_token()) == {'user': 'alice', 'groups': ['admins', 'users'], 'groups_stale': False,
                                 'is_admin': True}


def test_the_claude_code_client_counts_too():
    assert _verify(_token(_claims(client_id='anthive-claude-code')))['user'] == 'alice'


@pytest.mark.parametrize('claims, reason', [
    (_claims(exp=int(time.time()) - 120), 'expired'),
    (_claims(aud=['https://other.example.org/mcp']), 'audience'),
    (_claims(aud=None), 'invalid'),
    (_claims(iss='https://evil.example.org/authelia'), 'issuer'),
    (_claims(nbf=int(time.time()) + 600), 'not_yet_valid'),
    (_claims(client_id='someone-else'), 'client'),
    (_claims(preferred_username=None), 'username'),
    (_claims(preferred_username='alice\r\nRemote-Groups: admins'), 'username'),
    (_claims(sub=None), 'invalid'),
])
def test_claim_checks(claims, reason):
    assert _refused(_token(claims)) == reason


def test_a_token_signed_by_another_key_under_our_kid_is_refused():
    assert _refused(_token(key=OTHER_KEY)) == 'signature'


def test_an_unsigned_token_is_refused():
    unsigned = jwt.encode(_claims(), None, algorithm='none', headers={'kid': KID, 'typ': 'at+jwt'})
    assert _refused(unsigned) in ('algorithm', 'malformed')


def test_hs256_signed_with_the_public_key_is_refused():
    public_pem = KEY.public_key().public_bytes(serialization.Encoding.PEM,
                                               serialization.PublicFormat.SubjectPublicKeyInfo)
    header = {'alg': 'HS256', 'kid': KID, 'typ': 'at+jwt'}
    import base64
    import hashlib
    import hmac

    def b64(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).decode().rstrip('=')
    signing_input = f"{b64(json.dumps(header).encode())}.{b64(json.dumps(_claims()).encode())}"
    signature = hmac.new(public_pem, signing_input.encode(), hashlib.sha256).digest()
    assert _refused(f'{signing_input}.{b64(signature)}') == 'algorithm'


def test_an_id_token_is_not_an_access_token():
    assert _refused(_token(typ='JWT')) == 'type'


def test_application_at_jwt_type_is_accepted():
    assert _verify(_token(typ='application/at+jwt'))['user'] == 'alice'


def test_missing_groups_claim_means_public_rights():
    identity = _verify(_token(_claims(groups=None)))
    assert identity['groups'] == [] and identity['is_admin'] is False


def test_group_names_that_could_break_a_header_are_dropped():
    identity = _verify(_token(_claims(groups=['users', 'admins,root', 'bad\nname', 7])))
    assert identity['groups'] == ['users'] and identity['is_admin'] is False


def test_not_a_jwt_and_garbage_are_refused():
    assert _refused('amcp_abc_def') == 'malformed'
    assert _refused('a.b.c') == 'malformed'


def test_unknown_kid_refetches_once_then_refuses():
    calls: list = []
    jwks = _jwks_cache(calls=calls)
    assert _refused(_token(kid='rotated-away'), jwks) == 'kid'
    assert _refused(_token(kid='rotated-away'), jwks) == 'kid'
    assert len(calls) == 1          # first use fetched; the unknown kid inside the interval did not refetch


def test_key_rotation_is_picked_up():
    documents = [{'keys': [_jwk(KEY)]}, {'keys': [_jwk(KEY), _jwk(OTHER_KEY, 'anthive-oidc-2')]}]
    clock = [0.0]

    async def fetch():
        return documents.pop(0) if len(documents) > 1 else documents[0]
    jwks = mcp_oauth.JwksCache(fetch=fetch, clock=lambda: clock[0])
    assert _verify(_token(), jwks)['user'] == 'alice'
    clock[0] = mcp_oauth.JWKS_UNKNOWN_KID_INTERVAL + 1
    assert _verify(_token(key=OTHER_KEY, kid='anthive-oidc-2'), jwks)['user'] == 'alice'


def test_an_unreachable_jwks_fails_closed():
    async def fetch():
        raise httpx.ConnectError('down')
    assert _refused(_token(), mcp_oauth.JwksCache(fetch=fetch)) == 'jwks_unavailable'


def test_settings_from_config():
    assert mcp_oauth.settings_from_config({'mcp': {'oauth': {'enabled': False}}}) is None
    assert mcp_oauth.settings_from_config({}) is None
    settings = mcp_oauth.settings_from_config({'mcp': {'oauth': {
        'enabled': True, 'issuer': ISSUER + '/', 'resource': RESOURCE, 'jwks_url': JWKS_URL}}})
    assert settings.issuer == ISSUER and settings.resource_metadata_url == \
        f'https://{HOST}/.well-known/oauth-protected-resource/mcp'
    with pytest.raises(mcp_oauth.OAuthConfigError):
        mcp_oauth.settings_from_config({'mcp': {'oauth': {'enabled': True, 'issuer': 'http://plain/authelia',
                                                          'resource': RESOURCE, 'jwks_url': JWKS_URL}}})


def test_metadata_and_challenge():
    metadata = mcp_oauth.protected_resource_metadata(SETTINGS)
    assert metadata['resource'] == RESOURCE and metadata['authorization_servers'] == [ISSUER]
    assert 'offline_access' in metadata['scopes_supported']
    challenge = mcp_oauth.www_authenticate(SETTINGS, error='invalid_token')
    assert challenge.startswith('Bearer error="invalid_token", resource_metadata="https://')


# ── over HTTP, through build_http_app ───────────────────────────────────────────

pytest.importorskip('mcp.server.mcpserver')
uvicorn = pytest.importorskip('uvicorn')
MCP_PATH = REPO_ROOT / 'bin' / 'api' / 'ant-mcp'
SECRET = 'internal-test-secret'
LINKS = {'amcp_alice_link': {'user': 'alice', 'groups': ['admins', 'users'], 'groups_stale': False,
                             'is_admin': True}}


def _load_module():
    loader = importlib.machinery.SourceFileLoader('ant_mcp_oauth_under_test', str(MCP_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = module
    loader.exec_module(module)
    return module


def _transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == JWKS_URL:
            # Authelia (4.39.28, checked live) answers 400 without both forwarded headers of the public host
            if (request.headers.get('X-Forwarded-Proto') != 'https'
                    or request.headers.get('X-Forwarded-Host') != 'anthive.example.org'):
                return httpx.Response(400, text='400 Bad Request')
            return httpx.Response(200, json={'keys': [_jwk(KEY)]})
        assert request.headers.get('X-Anthive-Internal') == SECRET
        identity = LINKS.get(json.loads(request.content)['token'])
        return httpx.Response(200, json=identity) if identity else httpx.Response(401, json={'detail': 'no'})
    return httpx.MockTransport(handler)


def _serve(app):
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning', lifespan='on'))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 30
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError('test server did not start')
        time.sleep(0.05)
    return server, thread, f'http://127.0.0.1:{port}'


def _app(module, oauth_on: bool):
    server = module.AnthiveMCP('anthive', version='9.9.9', middleware=[module._RequestScopeMiddleware()])
    server.require_identity = True

    @server.tool()
    async def whoami() -> str:
        identity = module._current_identity.get() or {}
        return json.dumps(identity, sort_keys=True)

    @server.tool()
    async def rescan_databases() -> str:
        return 'ok'

    settings = {'verify_cache_seconds': 0, 'verify_negative_cache_seconds': 0}
    if oauth_on:
        settings['oauth'] = {'enabled': True, 'issuer': ISSUER, 'resource': RESOURCE, 'jwks_url': JWKS_URL}
    return module.build_http_app(server, host='127.0.0.1', require_token=True, api_base_url='http://api.invalid',
                                 internal_secret=SECRET, settings=settings,
                                 http_client=httpx.AsyncClient(transport=_transport()))


@pytest.fixture(scope='module')
def module():
    return _load_module()


@pytest.fixture(scope='module')
def oauth_url(module):
    server, thread, url = _serve(_app(module, oauth_on=True))
    yield url
    server.should_exit = True
    thread.join(timeout=10)


@pytest.fixture(scope='module')
def links_only_url(module):
    server, thread, url = _serve(_app(module, oauth_on=False))
    yield url
    server.should_exit = True
    thread.join(timeout=10)


def _call(url: str, name: str, headers: dict) -> httpx.Response:
    body = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {
        'name': name, 'arguments': {}, '_meta': {
            'io.modelcontextprotocol/protocolVersion': '2026-07-28',
            'io.modelcontextprotocol/clientInfo': {'name': 'test', 'version': '0'},
            'io.modelcontextprotocol/clientCapabilities': {}}}}
    return httpx.post(url, json=body, timeout=30, headers={
        'Accept': 'application/json, text/event-stream', 'Mcp-Protocol-Version': '2026-07-28',
        'Mcp-Method': 'tools/call', 'Mcp-Name': name, **headers})


def _result(response: httpx.Response) -> dict:
    if response.headers.get('content-type', '').startswith('application/json'):
        return response.json()['result']
    return [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith('data:')][0]['result']


def test_no_credential_gives_the_oauth_challenge(oauth_url):
    response = _call(f'{oauth_url}/mcp', 'whoami', {})
    assert response.status_code == 401
    challenge = response.headers['www-authenticate']
    assert challenge.startswith('Bearer resource_metadata="https://anthive.example.org/.well-known/'
                                'oauth-protected-resource/mcp"')
    assert 'error=' not in challenge


@pytest.mark.parametrize('path', ['/.well-known/oauth-protected-resource/mcp', '/.well-known/oauth-protected-resource'])
def test_protected_resource_metadata(oauth_url, path):
    response = httpx.get(oauth_url + path, timeout=10)
    assert response.status_code == 200
    assert response.json()['authorization_servers'] == [ISSUER] and response.json()['resource'] == RESOURCE
    assert httpx.post(oauth_url + path, json={}, timeout=10).status_code == 405


def test_an_oauth_token_and_a_link_give_the_same_identity(oauth_url):
    via_oauth = _result(_call(f'{oauth_url}/mcp', 'whoami', {'Authorization': f'Bearer {_token()}'}))
    via_link = _result(_call(f'{oauth_url}/mcp/u/amcp_alice_link', 'whoami', {}))
    via_bearer_link = _result(_call(f'{oauth_url}/mcp', 'whoami', {'Authorization': 'Bearer amcp_alice_link'}))
    assert json.loads(via_oauth['content'][0]['text']) == json.loads(via_link['content'][0]['text']) == \
        json.loads(via_bearer_link['content'][0]['text'])


def test_admin_only_tools_follow_the_token_groups(oauth_url):
    user_token = _token(_claims(preferred_username='bob', groups=['users']))
    refused = _result(_call(f'{oauth_url}/mcp', 'rescan_databases', {'Authorization': f'Bearer {user_token}'}))
    assert refused['isError']
    allowed = _result(_call(f'{oauth_url}/mcp', 'rescan_databases', {'Authorization': f'Bearer {_token()}'}))
    assert not allowed.get('isError')


@pytest.mark.parametrize('token', [
    _token(_claims(exp=int(time.time()) - 120)),
    _token(_claims(aud=['https://other.example.org/mcp'])),
    _token(key=OTHER_KEY),
])
def test_a_refused_token_asks_for_a_new_one(oauth_url, token):
    response = _call(f'{oauth_url}/mcp', 'whoami', {'Authorization': f'Bearer {token}'})
    assert response.status_code == 401
    assert response.headers['www-authenticate'].startswith('Bearer error="invalid_token"')
    assert token not in response.text


def test_a_bad_link_is_still_a_link_refusal(oauth_url):
    response = _call(f'{oauth_url}/mcp/u/amcp_nobody', 'whoami', {})
    assert response.status_code == 401 and response.headers['www-authenticate'] == 'Bearer realm="anthive-mcp"'


def test_with_oauth_off_nothing_changes(links_only_url):
    assert _call(f'{links_only_url}/mcp', 'whoami', {}).headers['www-authenticate'] == 'Bearer realm="anthive-mcp"'
    jwt_bearer = _call(f'{links_only_url}/mcp', 'whoami', {'Authorization': f'Bearer {_token()}'})
    assert jwt_bearer.status_code == 401          # went to ant-serve's link check, which does not know it
    assert httpx.get(links_only_url + '/.well-known/oauth-protected-resource/mcp', timeout=10).status_code == 404
    assert _result(_call(f'{links_only_url}/mcp/u/amcp_alice_link', 'whoami', {}))['content']

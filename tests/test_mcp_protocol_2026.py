"""ant-mcp over streamable HTTP with the mcp SDK 2.x: protocol 2026-07-28 and the older initialize handshake.

Newer Claude clients open with ``server/discover`` at ``Mcp-Protocol-Version: 2026-07-28``; SDK 1.x answered that
with 400, and clients that do not fall back to ``initialize`` never connected. Older clients still use the
initialize handshake (2025-06-18, 2025-11-25). Both must work on the same endpoint, through the personal-link
check (``/mcp/u/<token>`` and ``Authorization: Bearer``), with the link owner's identity reaching the tools and
the admin-only tools hidden from other users.

The app is the one ant-mcp serves (``build_http_app``) around a small ``AnthiveMCP`` with stand-in tools, run by
uvicorn on a free port; ant-serve's ``/internal/mcp/verify`` is a mock transport.
"""
from __future__ import annotations

import asyncio
import base64
import importlib.machinery
import importlib.util
import json
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip('mcp.server.mcpserver')
httpx = pytest.importorskip('httpx')
uvicorn = pytest.importorskip('uvicorn')

REPO_ROOT = Path(__file__).resolve().parent.parent
MCP_PATH = REPO_ROOT / 'bin' / 'api' / 'ant-mcp'
SECRET = 'internal-test-secret'
IDENTITIES = {
    'tok-alice': {'user': 'alice', 'groups': ['users']},
    'tok-bob': {'user': 'bob', 'groups': ['users', 'admins'], 'is_admin': True},
}
PNG = b'\x89PNG\r\n\x1a\nfake-image-bytes'


def _load_module():
    loader = importlib.machinery.SourceFileLoader('ant_mcp_protocol_2026_under_test', str(MCP_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = module
    loader.exec_module(module)
    return module


def _verify_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get('X-Anthive-Internal') == SECRET
        identity = IDENTITIES.get(json.loads(request.content)['token'])
        return httpx.Response(200, json=identity) if identity else httpx.Response(401, json={'detail': 'no'})
    return httpx.MockTransport(handler)


def _build_server(module):
    server = module.AnthiveMCP('anthive', version='9.9.9', middleware=[module._RequestScopeMiddleware()],
                               instructions='test instructions')
    server.require_identity = True

    @server.tool()
    async def whoami() -> str:
        identity = module._current_identity.get() or {}
        return f"user={identity.get('user')}"

    @server.tool()
    async def figure():
        return module._plot_content(PNG, 'png', 'https://example.org/plots/p.html', 'A caption',
                                    module._client_displays_images.get())

    @server.tool()
    async def rescan_databases() -> str:
        return 'Rescan complete'

    @server.tool()
    async def failing() -> str:
        return 'Error 404: {"detail": "unknown dataset"}'

    return server


@pytest.fixture(scope='module')
def base_url():
    module = _load_module()
    server = _build_server(module)
    app = module.build_http_app(
        server, host='127.0.0.1', require_token=True, api_base_url='http://api.invalid',
        internal_secret=SECRET, settings={'verify_cache_seconds': 0, 'verify_negative_cache_seconds': 0},
        http_client=httpx.AsyncClient(transport=_verify_transport()))
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    uvicorn_server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning',
                                                   lifespan='on'))
    thread = threading.Thread(target=uvicorn_server.run, daemon=True)
    thread.start()
    deadline = time.time() + 30
    while not uvicorn_server.started:
        if time.time() > deadline:
            raise RuntimeError('ant-mcp test server did not start')
        time.sleep(0.05)
    yield f'http://127.0.0.1:{port}'
    uvicorn_server.should_exit = True
    thread.join(timeout=10)


def _messages(response: httpx.Response) -> list:
    """The JSON-RPC messages of a response, a JSON body or a server-sent event stream."""
    if response.headers.get('content-type', '').startswith('application/json'):
        return [response.json()]
    return [json.loads(line[5:].strip()) for line in response.text.splitlines() if line.startswith('data:')]


def _modern_meta() -> dict:
    return {'io.modelcontextprotocol/protocolVersion': '2026-07-28',
            'io.modelcontextprotocol/clientInfo': {'name': 'test', 'version': '0'},
            'io.modelcontextprotocol/clientCapabilities': {}}


def _post_modern(url: str, method: str, params: dict | None = None, headers: dict | None = None,
                 name: str | None = None) -> httpx.Response:
    body = {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': {**(params or {}), '_meta': _modern_meta()}}
    sent = {'Accept': 'application/json, text/event-stream', 'Mcp-Protocol-Version': '2026-07-28',
            'Mcp-Method': method, **(headers or {})}
    if name:
        sent['Mcp-Name'] = name
    return httpx.post(url, json=body, headers=sent, timeout=30)


def _post_legacy(url: str, method: str, params: dict | None = None, headers: dict | None = None,
                 version: str = '2025-06-18', request_id: int | None = 1) -> httpx.Response:
    body = {'jsonrpc': '2.0', 'method': method}
    if request_id is not None:
        body['id'] = request_id
    if params is not None:
        body['params'] = params
    sent = {'Accept': 'application/json, text/event-stream', **(headers or {})}
    if method != 'initialize':
        sent['Mcp-Protocol-Version'] = version
    return httpx.post(url, json=body, headers=sent, timeout=30)


# ── protocol 2026-07-28 ────────────────────────────────────────────────────────

def test_server_discover_at_2026_07_28_answers_200_with_tools(base_url):
    response = _post_modern(f'{base_url}/mcp/u/tok-alice', 'server/discover')
    assert response.status_code == 200, response.text
    [message] = _messages(response)
    result = message['result']
    assert '2026-07-28' in result['supportedVersions']
    assert 'tools' in result['capabilities']
    assert result['instructions'] == 'test instructions'


def test_modern_tools_list_and_call_run_as_the_link_owner(base_url):
    alice = f'{base_url}/mcp/u/tok-alice'
    listed = _messages(_post_modern(alice, 'tools/list'))[0]['result']['tools']
    names = {tool['name'] for tool in listed}
    assert {'whoami', 'figure'} <= names and 'rescan_databases' not in names
    called = _messages(_post_modern(alice, 'tools/call', {'name': 'whoami', 'arguments': {}}, name='whoami'))
    assert called[0]['result']['content'][0]['text'] == 'user=alice'
    bob_names = {tool['name'] for tool in _messages(_post_modern(
        f'{base_url}/mcp/u/tok-bob', 'tools/list'))[0]['result']['tools']}
    assert 'rescan_databases' in bob_names


def test_modern_bearer_header_and_refusals(base_url):
    response = _post_modern(f'{base_url}/mcp', 'server/discover', headers={'Authorization': 'Bearer tok-alice'})
    assert response.status_code == 200
    assert _post_modern(f'{base_url}/mcp/u/tok-nobody', 'server/discover').status_code == 401
    assert _post_modern(f'{base_url}/mcp', 'server/discover').status_code == 401
    refused = _messages(_post_modern(f'{base_url}/mcp/u/tok-alice', 'tools/call',
                                     {'name': 'rescan_databases', 'arguments': {}}, name='rescan_databases'))
    result = refused[0]['result']
    assert result['isError'] and 'admins' in result['content'][0]['text']


def test_modern_error_text_is_a_failed_call(base_url):
    answer = _messages(_post_modern(f'{base_url}/mcp/u/tok-alice', 'tools/call',
                                    {'name': 'failing', 'arguments': {}}, name='failing'))[0]['result']
    assert answer['isError'] and answer['content'][0]['text'].startswith('Error 404:')


def test_modern_image_is_embedded_unless_the_client_asks_for_links(base_url):
    alice = f'{base_url}/mcp/u/tok-alice'
    content = _messages(_post_modern(alice, 'tools/call', {'name': 'figure', 'arguments': {}},
                                     name='figure'))[0]['result']['content']
    assert [block['type'] for block in content] == ['text', 'image']
    assert content[1]['mimeType'] == 'image/png' and base64.b64decode(content[1]['data']) == PNG
    link_only = _messages(_post_modern(alice, 'tools/call', {'name': 'figure', 'arguments': {}},
                                       headers={'X-Image-Output': 'url'}, name='figure'))[0]['result']['content']
    assert [block['type'] for block in link_only] == ['text']


# ── the initialize handshake (2025-06-18, 2025-11-25) ──────────────────────────

@pytest.mark.parametrize('version', ['2025-06-18', '2025-11-25'])
def test_initialize_handshake_still_works(base_url, version):
    alice = f'{base_url}/mcp/u/tok-alice'
    init = _post_legacy(alice, 'initialize', {'protocolVersion': version, 'capabilities': {},
                                              'clientInfo': {'name': 'test', 'version': '0'}})
    assert init.status_code == 200, init.text
    result = _messages(init)[0]['result']
    assert result['protocolVersion'] == version
    assert result['serverInfo']['name'] == 'anthive' and result['serverInfo']['version'] == '9.9.9'
    assert 'mcp-session-id' not in {key.lower() for key in init.headers}
    assert _post_legacy(alice, 'notifications/initialized', version=version, request_id=None).status_code == 202
    names = {tool['name'] for tool in _messages(_post_legacy(alice, 'tools/list', version=version))[0]['result']
             ['tools']}
    assert 'whoami' in names and 'rescan_databases' not in names
    called = _messages(_post_legacy(alice, 'tools/call', {'name': 'whoami', 'arguments': {}}, version=version))
    assert called[0]['result']['content'][0]['text'] == 'user=alice'


def test_initialize_with_a_bad_token_is_401(base_url):
    params = {'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': {'name': 't', 'version': '0'}}
    assert _post_legacy(f'{base_url}/mcp/u/tok-nobody', 'initialize', params).status_code == 401
    assert _post_legacy(f'{base_url}/mcp/u/garbage', 'initialize', params).status_code == 401
    assert _post_legacy(f'{base_url}/mcp', 'initialize', params).status_code == 401
    bearer = _post_legacy(f'{base_url}/mcp', 'initialize', params, headers={'Authorization': 'Bearer tok-bob'})
    assert bearer.status_code == 200


# ── the SDK's own client, both eras ────────────────────────────────────────────

@pytest.mark.parametrize('mode', ['auto', 'legacy'])
def test_sdk_client_connects_in_both_eras(base_url, mode):
    from mcp.client import Client
    from mcp.types import ImageContent

    async def session(token):
        async with Client(f'{base_url}/mcp/u/{token}', mode=mode) as client:
            names = {tool.name for tool in (await client.list_tools()).tools}
            who = await client.call_tool('whoami', {})
            figure = await client.call_tool('figure', {})
            return client.protocol_version, names, who, figure

    version, names, who, figure = asyncio.run(session('tok-alice'))
    assert version == ('2026-07-28' if mode == 'auto' else '2025-11-25')
    assert 'rescan_databases' not in names and who.content[0].text == 'user=alice'
    image = [block for block in figure.content if isinstance(block, ImageContent)]
    assert image and image[0].mime_type == 'image/png'
    _, bob_names, bob_who, _ = asyncio.run(session('tok-bob'))
    assert 'rescan_databases' in bob_names and bob_who.content[0].text == 'user=bob'

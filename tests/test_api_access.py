"""Who may reach what on the REST API (API 2.45.0 security fixes).

* access=internal datasets are hidden from callers without an authenticated
  identity (``lib/dataset_access.py``, site setting ``internal_requires_auth``):
  listings leave them out, their routes answer 404.
* ``X-Remote-User`` / ``X-Remote-Groups`` are never an identity: a forged
  ``X-Remote-Groups: admins`` gets 403.
* Server-control routes (caches, indexes, rescans, api-config) need an admin,
  a local tool or the internal secret.
* An unknown dataset is a 404 with one wording, also on the DE routes.
* ant-browse forwards the visitor (``Remote-User`` or ``X-Anthive-Anonymous``)
  on every server-side API call.

ant-serve is a single-file uv script with heavy imports, so the definitions
under test are lifted out of its AST (same approach as test_mcp_links.py).
"""
from __future__ import annotations

import ast
import hmac
import importlib.util
import logging
import re
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from typing import Any, Dict, List, Optional, Tuple

import pytest
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

import config
import dataset_access
import dataset_status
import help_content
from metadata import parse_md_file

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVE_PATH = REPO_ROOT / 'bin' / 'api' / 'ant-serve'
INTERNAL = 'internal-test-secret'
PROXY = 'proxy-test-secret'

PUBLIC_ID, INTERNAL_ID, NO_ACCESS_ID = 'G1/pub', 'G1/int', 'G2/none'

GUARDED_ROUTES = (
    '/admin/api-config/{db_id:path}', '/admin/plot-cache/stats', '/admin/plot-cache/clear',
    '/admin/gene-stats-cache/stats', '/admin/gene-stats-cache/clear', '/admin/gene-stats-index/stats',
    '/admin/gene-stats-index/reload', '/admin/gene-stats-index/rebuild', '/admin/gene-variance-index/stats',
    '/admin/gene-variance-index/reload', '/admin/gene-variance-index/rebuild', '/admin/gene-stats-cache/gc',
    '/admin/gene-variance-cache/stats', '/genesets/rescan', '/module-variability/rescan', '/catalogs/rescan',
    '/admin/rescan', '/admin/release/{db_id:path}', '/admin/restore/{db_id:path}', '/admin/refresh-views/{db_id:path}',
)

_SERVE_WANTED = {
    'UnknownDatabaseError', 'unknown_database_detail', '_HIDDEN_DB_IDS', '_hidden_db_ids', '_visible_db_ids',
    'DatabaseRegistry', '_unknown_database_handler',
    '_internal_secret_value', '_internal_secret', '_has_valid_internal_secret', '_InternalSecretGuard',
    '_is_local_tool_request', '_require_admin', '_require_admin_or_local', '_user_from_request',
    '_ACCESS_SETTINGS', '_access_settings', '_caller_sees_internal', '_request_path', '_DatasetAccessGuard',
    'list_databases', 'get_database_info', '_qc_companions_of', 'get_group_info', '_MD_PARSE_CACHE', '_MD_PARSE_LOCK', '_MD_PARSE_MAX', '_parse_md_cached', '_pooled_db', 'list_de_studies',
    'get_de_study_summary', 'get_de_by_gene', 'get_de_study',
    'gene_stats_index_stats', 'gene_stats_cache_clear', 'plot_cache_clear', 'rescan_genesets',
    'rescan_module_variability', 'rescan_catalogs', 'gene_variance_index_stats',
    # get_group_info / get_database_info count artefacts (REST 2.47, tests/test_artefacts_api.py)
    '_caller_is_admin', '_with_data_location', '_artefact_service_instance', '_artefact_service_lock', '_artefact_service',
    '_artefact_s3_client', '_artefact_viewer', '_artefact_policy', '_artefact_count',
    # GET /search (API 2.48): the catalogue search lists only what /databases lists
    'search_catalog', '_catalog_gene_index', '_CATALOG_GENE_INDEX', '_CATALOG_GENE_INDEX_LOCK',
    '_search_facets', '_ui_settings', '_UI_SETTINGS',
    'catalog_stats', '_CATALOG_STATS_CACHE', '_CATALOG_STATS_TTL', '_SEARCH_FULLTEXT_PASSAGES',
    # GitLab #97: identity headers need a voucher on a shared host
    '_IDENTITY_GUARD', '_identity_guard_settings', '_IdentityVoucherGuard',
    # dataset status (doc/DESIGN_dataset_status.md): list filters, collection mix, admin counts
    '_STATUS_FILTER_DESC', '_status_filters', '_collection_status_mix', '_dataset_status_counts',
    '_DATASET_STATUS_CONFIG_WARNED', '_dataset_status_lists', '_dataset_internal_agreements',
}


class _FakeIndex:
    @staticmethod
    def stats() -> Dict[str, Any]:
        return {'loaded': True}


class _FakeDb:
    def __init__(self, **kwargs: Any) -> None:
        self.conn = object()


class _FakePool:
    def get_connection(self, db_url: str) -> object:
        return object()

    def return_connection(self, db_url: str, conn: object) -> None:
        pass


class _FakeDe:
    @staticmethod
    def list_studies(conn: object) -> List[Dict[str, Any]]:
        return []

    @staticmethod
    def study_summary(conn: object, study_id: str, padj_max: float = 0.05) -> None:
        return None


def _registry(namespace: Dict[str, Any], tmp_path: Path):
    registry = namespace['DatabaseRegistry'].__new__(namespace['DatabaseRegistry'])
    registry.data_folder = tmp_path
    registry.databases = {db_id: str(tmp_path / f'{db_id}.duckdb') for db_id in (PUBLIC_ID, INTERNAL_ID, NO_ACCESS_ID)}
    registry.metadata_cache = {PUBLIC_ID: {'title': 'Public', 'access': 'public'},
                               INTERNAL_ID: {'title': 'Internal', 'access': 'internal'},
                               NO_ACCESS_ID: {'title': 'No access value'}}
    registry._databases_list_cache = None
    registry.gene_stats_index = _FakeIndex()
    registry.gene_variance_index = _FakeIndex()
    registry.gene_stats_cache = type('Cache', (), {'clear': staticmethod(lambda: 0)})()
    md_bases = {}
    for db_id in (PUBLIC_ID, INTERNAL_ID, NO_ACCESS_ID):
        group, stem = db_id.split('/')
        path = tmp_path / group / f'{stem}.md'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'---\ngroup_id: {group}\ntitle: {stem}\n---\n')
        md_bases[db_id] = path
    registry._db_md_bases = md_bases
    return registry


def _serve(tmp_path: Path, auth_mode: str = 'authelia', requires_auth: bool = True,
           client_host: str = 'testclient', shared_host: bool = False) -> TestClient:
    tree = ast.parse(SERVE_PATH.read_text())
    body = []
    for node in tree.body:
        name = getattr(node, 'name', None)
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            name = next((t.id for t in targets if isinstance(t, ast.Name)), None)
        if name in _SERVE_WANTED:
            body.append(node)
    app = FastAPI()
    cfg = {'internal_secret': INTERNAL}
    if shared_host:
        cfg.update(local_tools_trusted=False, proxy_secret=PROXY)
    namespace: Dict[str, Any] = {
        'app': app, 'get_config': lambda: cfg, 'Request': Request, 'HTTPException': HTTPException,
        'JSONResponse': JSONResponse, 'Depends': Depends, 'Query': Query, 'hmac': hmac, 'Lock': Lock,
        'Optional': Optional, 'Dict': Dict, 'List': List, 'Any': Any, 'Tuple': Tuple, 'Path': Path,
        'contextmanager': contextmanager, 'log': logging.getLogger('test-api-access'),
        'get_auth_settings': lambda cfg_arg=None: {'mode': auth_mode, 'admins': set()},
        'get_internal_requires_auth': lambda cfg_arg=None: requires_auth,
        'dataset_access': dataset_access, 'dataset_status_lib': dataset_status, 'parse_md_file': parse_md_file,
        '_anthive_config_module': config,
        'connection_pool': _FakePool(), 'AnthiveDB': _FakeDb, 'EvictedDatabaseError': RuntimeError,
        'UnavailableDatabaseError': type('UnavailableDatabaseError', (Exception,), {}),
        'lib_de_storage': _FakeDe, 'time': __import__('time'), 'copy': __import__('copy'), 'ConnectionPool': _FakePool,
        'help_content': help_content, 'get_ui_settings': lambda cfg_arg=None: {},
        'facet_hidden_by_config': lambda facet, visible: bool(visible) and facet not in visible,
        '_facets_visible': lambda: [],
        'Headers': __import__('starlette.datastructures', fromlist=['Headers']).Headers,
    }
    exec(compile(ast.Module(body=body, type_ignores=[]), str(SERVE_PATH), 'exec', dont_inherit=True), namespace)
    namespace['registry'] = _registry(namespace, tmp_path)
    app.add_middleware(namespace['_InternalSecretGuard'])
    app.add_middleware(namespace['_DatasetAccessGuard'])
    app.add_middleware(namespace['_IdentityVoucherGuard'])

    @app.get('/whoami')
    def whoami(request: Request):
        return {'user': namespace['_user_from_request'](request)}

    client = TestClient(app, client=(client_host, 50000))
    client.namespace = namespace
    return client


USER = {'Remote-User': 'alice', 'Remote-Groups': 'users'}
ADMIN = {'Remote-User': 'root', 'Remote-Groups': 'admins'}


# ── lib/dataset_access.py ─────────────────────────────────────────────────────

@pytest.mark.parametrize('metadata, expected', [
    ({'access': 'public'}, True), ({'access': 'Public '}, True), ({'access': 'internal'}, False),
    ({}, False), (None, False), ({'access': ['public']}, True), ({'access': ['public', 'internal']}, False),
])
def test_only_an_explicit_public_is_public(metadata, expected):
    assert dataset_access.is_public(metadata) is expected


@pytest.mark.parametrize('headers, peer, mode, secret, expected', [
    ({'remote-user': 'alice'}, '10.0.0.5', 'authelia', False, True),
    ({'remote-user': 'alice'}, '10.0.0.5', 'none', False, False),          # no login: Remote-User means nothing
    ({}, '10.0.0.5', 'authelia', False, False),                            # anonymous through the proxy
    ({}, '127.0.0.1', 'authelia', False, True),                            # local maintenance tool
    ({'x-forwarded-for': '1.2.3.4'}, '127.0.0.1', 'authelia', False, False),
    ({'x-anthive-anonymous': '1'}, '127.0.0.1', 'authelia', False, False),  # ant-browse for a visitor
    ({'x-anthive-anonymous': '1', 'remote-user': 'x'}, '10.0.0.5', 'authelia', False, False),
    ({}, '10.0.0.5', 'authelia', True, True),                              # tool in another container
    ({'x-remote-user': 'alice', 'x-remote-groups': 'admins'}, '10.0.0.5', 'authelia', False, False),
])
def test_caller_classification(headers, peer, mode, secret, expected):
    assert dataset_access.caller_sees_internal(headers, peer, requires_auth=True, auth_mode=mode,
                                               has_internal_secret=secret) is expected


def test_setting_off_serves_everything():
    assert dataset_access.caller_sees_internal({}, '10.0.0.5', requires_auth=False, auth_mode='none',
                                               has_internal_secret=False)


def test_paths_and_queries_naming_a_hidden_dataset():
    hidden = frozenset({'G1/int'})
    assert dataset_access.path_names_hidden('/databases/G1/int/info', hidden) == 'G1/int'
    assert dataset_access.path_names_hidden('/databases/G1/int', hidden) == 'G1/int'
    assert dataset_access.path_names_hidden('/databases/G1/intx/info', hidden) is None
    assert dataset_access.path_names_hidden('/facets/ant_sex/tests', hidden) is None
    assert dataset_access.query_names_hidden({'db_id': ['G1/int']}, hidden) == 'G1/int'
    assert dataset_access.query_names_hidden({'dataset': ['G1/pub,G1/int']}, hidden) == 'G1/int'
    assert dataset_access.query_names_hidden({'db_id': ['G1/pub']}, hidden) is None


def test_internal_requires_auth_setting(monkeypatch):
    monkeypatch.delenv('ANTHIVE_INTERNAL_REQUIRES_AUTH', raising=False)
    assert config.get_internal_requires_auth({}) is True
    assert config.get_internal_requires_auth({'internal_requires_auth': False}) is False
    monkeypatch.setenv('ANTHIVE_INTERNAL_REQUIRES_AUTH', 'false')
    assert config.get_internal_requires_auth({'internal_requires_auth': True}) is False
    monkeypatch.setenv('ANTHIVE_INTERNAL_REQUIRES_AUTH', 'yes')
    assert config.get_internal_requires_auth({'internal_requires_auth': False}) is True
    assert 'internal_requires_auth: true' in (REPO_ROOT / 'anthive.default.yaml').read_text()


# ── internal datasets: anonymous versus authenticated ─────────────────────────

def test_anonymous_listing_has_public_datasets_only(tmp_path):
    client = _serve(tmp_path)
    ids = [db['id'] for db in client.get('/databases').json()['databases']]
    assert ids == [PUBLIC_ID]
    ids = [db['id'] for db in client.get('/databases', headers=USER).json()['databases']]
    assert ids == sorted([PUBLIC_ID, INTERNAL_ID, NO_ACCESS_ID])


def test_search_finds_only_datasets_the_caller_may_see(tmp_path):
    client = _serve(tmp_path)
    anonymous = client.get('/search', params={'q': 'G1'}).json()
    assert [row['db_id'] for row in anonymous['datasets']] == [PUBLIC_ID]
    assert anonymous['genes'] is None and anonymous['genesets'] is None and anonymous['papers'] is None
    signed_in = client.get('/search', params={'q': 'G1'}, headers=USER).json()
    assert sorted(row['db_id'] for row in signed_in['datasets']) == sorted([PUBLIC_ID, INTERNAL_ID])
    assert client.get('/search', params={'q': 'internal'}).json()['n_datasets'] == 0


class _FakeLibrary:
    """The two searches GET /search uses: the record search (list) and the full text (fulltext)."""

    def __init__(self):
        self.calls = []

    def list(self, q=None):
        self.calls.append(('list', q))
        return [{'citekey': 'rec2024', 'title': 'Microglia record', 'authors': ['Smith, Anna']}]

    def fulltext(self, word_groups, k=50):
        self.calls.append(('fulltext', k))
        return [{'citekey': 'txt2020', 'paper': 'txt2020', 'score': 2.0, 'n_passages': 4,
                 'passages': [{'page_start': 2, 'page_end': 2, 'section': 'results', 'snippet': 'x'}]},
                {'citekey': 'rec2024', 'paper': 'rec2024', 'score': 1.0, 'n_passages': 1, 'passages': []}]

    def summary(self, paper):
        return {'citekey': paper, 'title': f'Title {paper}'}


def test_search_papers_union_of_record_and_full_text(tmp_path):
    client = _serve(tmp_path)
    library = _FakeLibrary()
    client.namespace['_library_service'] = library
    result = client.get('/search', params={'q': 'microglia'}).json()
    assert [row['citekey'] for row in result['papers']] == ['rec2024', 'txt2020'] and result['n_papers'] == 2
    assert result['papers'][0]['matched_in'] == ['title', 'fulltext']
    assert result['papers'][1]['matched_in'] == ['fulltext'] and result['papers'][1]['n_passages'] == 4
    assert ('fulltext', 50) in library.calls


def test_search_kind_limits_the_groups_and_refuses_unknown_names(tmp_path):
    client = _serve(tmp_path)
    library = _FakeLibrary()
    client.namespace['_library_service'] = library
    genes_only = client.get('/search', params={'q': 'G1', 'kind': 'datasets'}).json()
    assert genes_only['kinds'] == ['datasets'] and genes_only['papers'] is None and genes_only['help'] is None
    assert genes_only['collections'] is None and [row['db_id'] for row in genes_only['datasets']] == [PUBLIC_ID]
    assert library.calls == []                       # no paper search, no full text, when papers is not asked
    both = client.get('/search', params={'q': 'microglia', 'kind': 'papers, help'}).json()
    assert both['kinds'] == ['papers', 'help'] and both['n_papers'] == 2 and both['datasets'] is None
    bad = client.get('/search', params={'q': 'G1', 'kind': 'genes,planets'})
    assert bad.status_code == 422 and 'planets' in bad.json()['detail']


def test_search_follows_the_ui_switches(tmp_path):
    client = _serve(tmp_path)
    on = client.get('/search', params={'q': 'facet'}).json()
    assert on['facets'] is not None and on['n_help'] > 0
    client.namespace['_UI_SETTINGS'].update({'facets': False, 'caveats': True, 'api': True, 'mcp': False})
    off = client.get('/search', params={'q': 'facet'}).json()
    assert off['facets'] is None
    import help_content as hc
    hidden_topics = {topic.id for topic in hc.topics() if topic.ui in ('facets', 'mcp')}
    assert hidden_topics and not hidden_topics & {row['anchor'] for row in off['help']}
    assert not any(row['anchor'] == f'glossary-{term.slug}' for row in off['help'] for term in hc.glossary()
                   if term.ui in ('facets', 'mcp'))


def test_anonymous_gets_404_on_internal_routes(tmp_path):
    client = _serve(tmp_path)
    for path in (f'/databases/{INTERNAL_ID}/info', f'/databases/{NO_ACCESS_ID}/info',
                 f'/databases/{INTERNAL_ID}/de', f'/databases/{INTERNAL_ID}/de/x/summary',
                 f'/databases/{INTERNAL_ID}/anything/else'):
        response = client.get(path)
        assert response.status_code == 404, path
        assert response.json()['detail'].startswith("Database 'G")
    assert client.get('/donor-variability/top', params={'db_id': INTERNAL_ID}).status_code == 404
    assert client.get(f'/databases/{PUBLIC_ID}/info').json()['title'] == 'Public'


def test_authenticated_and_local_callers_see_internal(tmp_path):
    client = _serve(tmp_path)
    assert client.get(f'/databases/{INTERNAL_ID}/info', headers=USER).json()['title'] == 'Internal'
    assert client.get(f'/databases/{INTERNAL_ID}/de', headers=USER).json() == {'studies': []}
    assert client.get(f'/databases/{INTERNAL_ID}/info', headers={'X-Anthive-Internal': INTERNAL}).status_code == 200
    local = _serve(tmp_path, client_host='127.0.0.1')
    assert local.get(f'/databases/{INTERNAL_ID}/info').status_code == 200
    assert local.get(f'/databases/{INTERNAL_ID}/info', headers={'X-Anthive-Anonymous': '1'}).status_code == 404


def test_hidden_and_unknown_datasets_look_the_same(tmp_path):
    client = _serve(tmp_path)
    hidden = client.get(f'/databases/{INTERNAL_ID}/info').json()
    unknown = client.get('/databases/G9/nope/info').json()
    assert hidden['detail'] == f"Database '{INTERNAL_ID}' not found"
    assert unknown['detail'] == "Database 'G9/nope' not found"


def test_collection_of_internal_datasets_is_hidden(tmp_path):
    client = _serve(tmp_path)
    assert client.get('/groups/G2').status_code == 404
    assert [d['db_id'] for d in client.get('/groups/G1').json()['datasets']] == [PUBLIC_ID]
    assert client.get('/groups/G2', headers=USER).status_code == 200


def test_auth_mode_none_ignores_remote_user(tmp_path):
    client = _serve(tmp_path, auth_mode='none')
    assert [db['id'] for db in client.get('/databases', headers=USER).json()['databases']] == [PUBLIC_ID]


def test_setting_off_serves_internal_to_anonymous(tmp_path):
    client = _serve(tmp_path, requires_auth=False)
    assert len(client.get('/databases').json()['databases']) == 3


def test_registry_views_filter_inside_a_request_only(tmp_path):
    client = _serve(tmp_path)
    registry = client.namespace['registry']
    assert set(registry.databases) == {PUBLIC_ID, INTERNAL_ID, NO_ACCESS_ID}     # no request: everything
    token = dataset_access.HIDDEN_DB_IDS.set(registry.internal_db_ids())
    try:
        assert set(registry.databases) == {PUBLIC_ID}
        assert set(registry.metadata_cache) == {PUBLIC_ID}
        with pytest.raises(KeyError):
            registry.get_database_path(INTERNAL_ID)
        assert dataset_access.visible([INTERNAL_ID, PUBLIC_ID]) == [PUBLIC_ID]
    finally:
        dataset_access.HIDDEN_DB_IDS.reset(token)


# ── unknown datasets: one 404 everywhere, DE included ─────────────────────────

@pytest.mark.parametrize('path', ['/databases/NOPE/X/de', '/databases/NOPE/X/de/foo/summary',
                                  '/databases/NOPE/X/de/by-gene/TREM2', '/databases/NOPE/X/de/foo',
                                  '/databases/NOPE/X/info'])
def test_unknown_dataset_is_404_not_500(tmp_path, path):
    response = _serve(tmp_path).get(path, headers=USER)
    assert response.status_code == 404
    assert response.json() == {'detail': "Database 'NOPE/X' not found"}


def test_every_unknown_dataset_404_uses_the_one_wording():
    source = SERVE_PATH.read_text()
    assert 'Database not found:' not in source
    assert not re.search(r"""detail=f["']Dataset '""", source)
    assert not re.search(r"""detail=f["']db_id \{db_id!r\} not found""", source)


# ── X-Remote-* is never an identity ──────────────────────────────────────────

def test_forged_x_remote_groups_is_not_admin(tmp_path):
    client = _serve(tmp_path)
    forged = {'Remote-User': 'bob', 'X-Remote-Groups': 'admins', 'X-Remote-User': 'root'}
    for path in ('/admin/gene-stats-index/stats', '/admin/gene-variance-index/stats'):
        assert client.get(path, headers=forged).status_code == 403
    assert client.post('/genesets/rescan', headers=forged).status_code == 403
    assert client.get('/whoami', headers={'X-Remote-User': 'root'}).status_code == 401


def test_x_remote_fallback_is_gone_from_every_server():
    for path in (SERVE_PATH, REPO_ROOT / 'bin' / 'api' / 'ant-mcp', REPO_ROOT / 'web' / 'browser.py'):
        text = path.read_text()
        assert "get('X-Remote" not in text and 'get("X-Remote' not in text, path


def test_proxy_snippets_drop_x_remote_headers():
    for name in ('caddy-auth.dev', 'caddy-auth.prod', 'caddy-auth.none'):
        text = (REPO_ROOT / 'config' / name).read_text()
        assert 'request_header -X-Remote-User' in text and 'request_header -X-Remote-Groups' in text, name
    public = (REPO_ROOT / 'config' / 'examples' / 'nginx-vhost.public.conf.example').read_text()
    for header in ('Remote-User', 'Remote-Groups', 'X-Remote-User', 'X-Remote-Groups'):
        assert re.search(rf'proxy_set_header {header}\s+"";', public), header
    authelia = (REPO_ROOT / 'config' / 'examples' / 'nginx-vhost.authelia.conf.example').read_text()
    # /api/, / and the ungated /mcp location (personal MCP links)
    assert authelia.count('proxy_set_header X-Remote-Groups   "";') == 3
    assert authelia.count('proxy_set_header Remote-Groups     $auth_groups;') == 2
    mcp_block = authelia.split('location /mcp {', 1)[1].split('}', 1)[0]
    for header in ('Remote-User', 'Remote-Groups', 'Remote-Email', 'Remote-Name'):
        assert re.search(rf'proxy_set_header {header}\s+"";', mcp_block), header


# ── server-control routes need an admin, a local tool or the internal secret ──

def test_guarded_routes_carry_the_guard_in_the_source():
    source = SERVE_PATH.read_text()
    for route in GUARDED_ROUTES:
        match = re.search(r'@app\.(?:get|post)\("' + re.escape(route) + r'"[^\n]*', source)
        assert match, route
        assert 'Depends(_require_admin_or_local)' in match.group(0), route


def test_server_control_routes_refuse_users_and_anonymous(tmp_path):
    client = _serve(tmp_path)
    for method, path in (('get', '/admin/gene-stats-index/stats'), ('post', '/admin/gene-stats-cache/clear'),
                         ('post', '/admin/plot-cache/clear'), ('post', '/genesets/rescan'),
                         ('post', '/module-variability/rescan'), ('post', '/catalogs/rescan')):
        assert getattr(client, method)(path).status_code == 403, path
        assert getattr(client, method)(path, headers=USER).status_code == 403, path


def test_server_control_routes_admit_admins_local_tools_and_the_secret(tmp_path):
    client = _serve(tmp_path)
    assert client.get('/admin/gene-stats-index/stats', headers=ADMIN).json() == {'loaded': True}
    assert client.get('/admin/gene-stats-index/stats', headers={'X-Anthive-Internal': INTERNAL}).status_code == 200
    local = _serve(tmp_path, client_host='127.0.0.1')
    assert local.get('/admin/gene-stats-index/stats').status_code == 200
    assert local.get('/admin/gene-stats-index/stats', headers={'X-Anthive-Anonymous': '1'}).status_code == 403


# ── ant-browse forwards the visitor ──────────────────────────────────────────

def _browser_module():
    spec = importlib.util.spec_from_file_location('anthive_web_browser_access', REPO_ROOT / 'web' / 'browser.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_browser_forwards_the_visitor_on_every_api_call(monkeypatch):
    from fastapi import APIRouter
    browser = _browser_module()
    assert any(dep.dependency is browser._bind_request_identity for dep in browser.router.dependencies)
    seen: List[Optional[Dict[str, str]]] = []

    class _Response:
        def raise_for_status(self) -> None:
            pass

        def json(self) -> Dict[str, Any]:
            return {}

    def fake_get(url, timeout=None, headers=None):
        seen.append(headers)
        return _Response()

    monkeypatch.setattr(browser.requests, 'get', fake_get)
    router = APIRouter(dependencies=[Depends(browser._bind_request_identity)])

    @router.get('/page')
    def page():
        browser._api_get('http://api', '/databases')
        return {}

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    client.get('/page', headers={'Remote-User': 'alice'})
    client.get('/page')
    assert seen == [{'Remote-User': 'alice'}, {'X-Anthive-Anonymous': '1'}]


def test_mcp_marks_calls_without_a_link_owner_as_anonymous():
    text = (REPO_ROOT / 'bin' / 'api' / 'ant-mcp').read_text()
    assert "return {'X-Anthive-Anonymous': '1'}" in text


# ── deployment: ant-stack renders and checks the setting ─────────────────────

@pytest.fixture(scope='module')
def ant_stack():
    pytest.importorskip('bcrypt')
    import importlib.machinery
    loader = importlib.machinery.SourceFileLoader('ant_stack_access', str(REPO_ROOT / 'bin' / 'ops' / 'ant-stack'))
    spec = importlib.util.spec_from_loader('ant_stack_access', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _stack_site(tmp_path, ant_stack, auth: Dict[str, Any]):
    import yaml
    store = tmp_path / 'store'
    for stem, access in (('pub', 'public'), ('int', 'internal'), ('bare', None)):
        (store / 'G1').mkdir(parents=True, exist_ok=True)
        (store / 'G1' / f'{stem}.md').write_text('---\nid: x\n---\n')
        if access:
            (store / 'G1' / f'{stem}.h5ad.mus').write_text(f'access={access}\n')
    doc = {'site': {'name': 'unit', 'public_url': 'https://anthive.example.org:8443'},
           'data': {'h5adstore': str(store)}, 'state_dir': str(tmp_path / 'state'), 'auth': auth}
    path = tmp_path / 'site.yaml'
    path.write_text(yaml.safe_dump(doc))
    return ant_stack.load_site(path)


def test_stack_renders_internal_requires_auth(tmp_path, ant_stack):
    site = _stack_site(tmp_path, ant_stack, {'mode': 'none'})
    assert ant_stack.render_anthive_yaml(site)['internal_requires_auth'] is True
    site['auth']['internal_requires_auth'] = False
    assert ant_stack.render_anthive_yaml(site)['internal_requires_auth'] is False


def test_stack_refuses_a_non_boolean_setting(tmp_path, ant_stack):
    with pytest.raises(ant_stack.SiteError):
        _stack_site(tmp_path, ant_stack, {'mode': 'none', 'internal_requires_auth': 'maybe'})


def test_stack_counts_internal_datasets_and_warns(tmp_path, ant_stack, capsys):
    site = _stack_site(tmp_path, ant_stack, {'mode': 'none', 'internal_requires_auth': False})
    assert ant_stack._internal_dataset_count(site['_h5adstore']) == (2, 3)     # no access value counts as internal
    ant_stack._check_internal_access(site)
    assert 'WITHOUT login' in capsys.readouterr().err
    site['auth']['internal_requires_auth'] = True
    ant_stack._check_internal_access(site)
    assert 'hidden on this site' in capsys.readouterr().out


def test_stats_count_only_what_the_caller_may_see(tmp_path):
    client = _serve(tmp_path)
    anonymous = client.get('/stats').json()
    assert anonymous['n_datasets'] == 1 and anonymous['n_collections'] == 1
    assert [row['db_id'] for row in anonymous['recently_updated']] == []
    signed_in = client.get('/stats', headers=USER).json()
    assert signed_in['n_datasets'] == 3 and signed_in['n_collections'] == 2
    assert client.get('/stats').json()['n_datasets'] == 1          # the cache keeps access levels apart


def test_stats_cache_answers_repeat_calls_without_recounting(tmp_path, monkeypatch):
    """GET /stats was 40 ms per call on the dev API although cached: the cache key read the config through
    get_auth_settings (a YAML parse per call, fixed in lib/config.py). The cache itself must also hold."""
    import catalog_search
    client = _serve(tmp_path)
    counted = []
    real = catalog_search.catalogue_stats
    monkeypatch.setattr(catalog_search, 'catalogue_stats', lambda *a, **k: counted.append(1) or real(*a, **k))
    first = client.get('/stats').json()
    for _ in range(3):
        assert client.get('/stats').json() == first
    assert len(counted) == 1
    client.get('/stats', headers=USER)
    assert len(counted) == 2                        # another access level, its own entry
    client.namespace['_CATALOG_STATS_CACHE'].clear()
    client.get('/stats')
    assert len(counted) == 3


# ── GitLab #97: a shared host can switch the loopback exemption off ──────────

def test_local_tools_trusted_switch(monkeypatch):
    import dataset_access
    monkeypatch.delenv('ANTHIVE_LOCAL_TOOLS_TRUSTED', raising=False)
    assert dataset_access.local_tools_trusted({}) is True
    assert dataset_access.local_tools_trusted({'local_tools_trusted': False}) is False
    monkeypatch.setenv('ANTHIVE_LOCAL_TOOLS_TRUSTED', 'false')
    assert dataset_access.local_tools_trusted({'local_tools_trusted': True}) is False
    headers = {}
    assert dataset_access.caller_sees_internal(headers, '127.0.0.1', requires_auth=True, auth_mode='authelia',
                                               has_internal_secret=False, local_trusted=False) is False
    assert dataset_access.caller_sees_internal(headers, '127.0.0.1', requires_auth=True, auth_mode='authelia',
                                               has_internal_secret=False) is True


# ── GitLab #97: on a shared host identity headers need the proxy's voucher ───

def test_single_user_host_still_takes_identity_headers_as_they_come(tmp_path, monkeypatch):
    """local_tools_trusted true (the default, and the container stack): no voucher is asked for."""
    monkeypatch.delenv('ANTHIVE_LOCAL_TOOLS_TRUSTED', raising=False)
    local = _serve(tmp_path, client_host='127.0.0.1')
    assert local.get('/admin/gene-stats-index/stats', headers=ADMIN).status_code == 200
    assert local.get('/whoami', headers=USER).json() == {'user': 'alice'}


def test_shared_host_refuses_forged_identity_headers(tmp_path, monkeypatch):
    """The reported hole: a local user sends Remote-Groups: admins straight to the loopback port."""
    monkeypatch.delenv('ANTHIVE_LOCAL_TOOLS_TRUSTED', raising=False)
    local = _serve(tmp_path, client_host='127.0.0.1', shared_host=True)
    for headers in (ADMIN, USER, {'Remote-Groups': 'admins'}, {'Remote-User': ''},
                    {**ADMIN, 'X-Anthive-Proxy': 'wrong'}, {**ADMIN, 'X-Anthive-Proxy': ''}):
        response = local.get('/admin/gene-stats-index/stats', headers=headers)
        assert response.status_code == 401, headers
        assert response.json() == {'detail': 'identity headers without proxy credentials'}
        assert local.get('/databases', headers=headers).status_code == 401, headers


def test_shared_host_takes_identity_vouched_by_the_proxy_or_ant_mcp(tmp_path, monkeypatch):
    monkeypatch.delenv('ANTHIVE_LOCAL_TOOLS_TRUSTED', raising=False)
    local = _serve(tmp_path, client_host='127.0.0.1', shared_host=True)
    assert local.get('/admin/gene-stats-index/stats', headers={**ADMIN, 'X-Anthive-Proxy': PROXY}).status_code == 200
    assert local.get('/whoami', headers={**USER, 'X-Anthive-Proxy': PROXY}).json() == {'user': 'alice'}
    # ant-mcp acts for a link owner with the internal secret
    assert local.get('/whoami', headers={**USER, 'X-Anthive-Internal': INTERNAL}).json() == {'user': 'alice'}
    # the proxy secret is no tool credential: without a user it is just an anonymous caller
    assert local.get('/admin/gene-stats-index/stats', headers={'X-Anthive-Proxy': PROXY}).status_code == 403


def test_shared_host_loopback_without_identity_is_anonymous(tmp_path, monkeypatch):
    """No identity headers: not refused, but no longer a trusted tool, so internal datasets are hidden."""
    monkeypatch.delenv('ANTHIVE_LOCAL_TOOLS_TRUSTED', raising=False)
    local = _serve(tmp_path, client_host='127.0.0.1', shared_host=True)
    assert local.get('/admin/gene-stats-index/stats').status_code == 403
    assert local.get(f'/databases/{INTERNAL_ID}/info').status_code == 404
    assert local.get('/admin/gene-stats-index/stats', headers={'X-Anthive-Internal': INTERNAL}).status_code == 200


def test_identity_voucher_helpers():
    from starlette.datastructures import Headers
    assert dataset_access.carries_identity(Headers({'Remote-Groups': ''})) is True
    assert dataset_access.carries_identity(Headers({'X-Anthive-Anonymous': '1'})) is False
    vouched = Headers({'Remote-User': 'a', 'X-Anthive-Proxy': 'p'})
    assert dataset_access.identity_is_vouched(vouched, proxy_secret='p') is True
    assert dataset_access.identity_is_vouched(vouched, proxy_secret=None) is False
    assert dataset_access.identity_is_vouched(Headers({'X-Anthive-Proxy': 'pé'}), proxy_secret='p') is False
    assert dataset_access.identity_requires_proxy({'local_tools_trusted': False}) is True


def test_caddy_vouches_on_every_proxy_to_ant_serve_and_ant_browse():
    caddyfile = (REPO_ROOT / 'config' / 'Caddyfile').read_text()
    # ant-serve gets ANTHIVE_PROXY_SECRET, ant-browse ANTHIVE_BROWSE_PROXY_SECRET (set to the same value only on
    # a shared host; tests/test_ant_stack_user_admin.py checks the split)
    api = re.findall(r'reverse_proxy \{\$ANTHIVE_API_HOST[^\n]*\{\n\t*import anthive_api_upstream\n', caddyfile)
    browse = re.findall(r'reverse_proxy \{\$ANTHIVE_BROWSE_HOST[^\n]*\{\n\t*import anthive_browse_upstream\n',
                        caddyfile)
    assert len(api) == caddyfile.count('reverse_proxy {$ANTHIVE_API_HOST') == 1
    assert len(browse) == caddyfile.count('reverse_proxy {$ANTHIVE_BROWSE_HOST') == 3
    assert 'request_header -X-Anthive-Proxy' in caddyfile
    assert caddyfile.count('request>headers>X-Anthive-Proxy delete') == 2


# ── /admin/users: local Authelia accounts (doc/DESIGN_user_admin.md) ─────────

USER_ADMIN_NAMES = (
    '_USER_ADMIN_TAG', '_USER_ADMIN_TIMEOUT', '_USER_ADMIN_STATE', '_user_admin_settings', '_accounts_secret',
    '_user_admin_actor', '_accounts_call', '_login_path', '_user_admin_answer', '_mcp_side_effects',
    'UserAdminCreate', 'UserAdminChange', 'admin_users_list', 'admin_users_groups', 'admin_users_create',
    'admin_users_change', 'admin_users_password', 'USER_ADMIN_ROUTES', '_register_user_admin_routes',
    '_UserAdminRefused', '_user_admin_refused', '_USER_ADMIN_PROXY_SECRET', '_user_admin_proxy_secret',
)
#: An admin as Caddy forwards one: the identity headers plus Caddy's voucher.
VOUCHED_ADMIN = {**ADMIN, 'X-Anthive-Proxy': PROXY}
USER_ADMIN_ROUTES = (('get', '/admin/users', None), ('get', '/admin/users/groups', None),
                     ('post', '/admin/users', {'email': 'kim@example.org'}),
                     ('patch', '/admin/users/jd', {'disabled': True}), ('post', '/admin/users/jd/password', None))
ACCOUNTS_SECRET = 'accounts-test-secret'


class _FakeLinks:
    def __init__(self):
        self.calls = []

    def revoke(self, user):
        self.calls.append(('revoke', user))
        return True

    def update_groups(self, user, groups):
        self.calls.append(('groups', user, list(groups)))


def _serve_user_admin(tmp_path, auth_mode='authelia', enabled=True, accounts=None, client_host='testclient',
                      mode='two_factor', shared_host=False):
    """The access harness plus the user admin routes. ``accounts`` answers the forwarded calls: None records
    them and answers 200, 'real' keeps ant-serve's own forwarder."""
    from pydantic import BaseModel, Field
    client = _serve(tmp_path, auth_mode=auth_mode, client_host=client_host, shared_host=shared_host)
    namespace = client.namespace
    namespace.update(BaseModel=BaseModel, Field=Field)
    namespace['get_config']().setdefault('proxy_secret', PROXY)       # what Caddy sends (never a real file)
    tree = ast.parse(SERVE_PATH.read_text())
    body = []
    for node in tree.body:
        name = getattr(node, 'name', None)
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            name = next((t.id for t in targets if isinstance(t, ast.Name)), None)
        if name in USER_ADMIN_NAMES:
            body.append(node)
    exec(compile(ast.Module(body=body, type_ignores=[]), str(SERVE_PATH), 'exec', dont_inherit=True), namespace)
    assert set(USER_ADMIN_NAMES) <= set(namespace)
    namespace['_USER_ADMIN_STATE'].update(
        enabled=enabled and auth_mode == 'authelia', accounts_url='http://accounts:8095' if enabled else '',
        mode=mode, reset_by_mail=False)
    namespace['_accounts_secret'] = lambda: ACCOUNTS_SECRET
    links = _FakeLinks()
    namespace['_get_mcp_link_store'] = lambda: links
    calls = []
    if accounts is None:
        def accounts(method, path, actor, body=None):
            calls.append((method, path, actor, body))
            if method == 'PATCH':
                return 200, {'user': {'login': 'jd', 'groups': ['users'], 'disabled': True},
                             'changes': {'disabled': [False, True]}, 'verified': True}
            return 200, {'users': [], 'groups': ['admins', 'users']}
    if accounts != 'real':
        namespace['_accounts_call'] = accounts
    client.registered = namespace['_register_user_admin_routes'](client.app)
    client.calls, client.links = calls, links
    return client


def _schema_paths(client) -> str:
    return ' '.join(client.get('/openapi.json').json().get('paths', {}))


def test_user_admin_routes_admit_only_a_named_admin(tmp_path):
    client = _serve_user_admin(tmp_path)
    assert client.registered
    refused = [{}, USER, {'X-Remote-User': 'root', 'X-Remote-Groups': 'admins'},
               {'X-Remote-Groups': 'admins', 'Remote-User': 'alice'},
               {'X-Anthive-Internal': INTERNAL}, {'X-Anthive-Internal': INTERNAL, 'Remote-Groups': 'admins'},
               {'Remote-Groups': 'admins'}]
    for method, path, body in USER_ADMIN_ROUTES:
        for headers in refused:
            response = client.request(method.upper(), path, headers=headers, json=body)
            assert response.status_code in (401, 403), (method, path, headers, response.status_code)
        response = client.request(method.upper(), path, headers=VOUCHED_ADMIN, json=body)
        assert response.status_code == 200, (method, path, response.text)
        assert response.headers['cache-control'] == 'no-store'
    assert {call[2] for call in client.calls} == {'root'}           # the actor is the signed-in admin
    local = _serve_user_admin(tmp_path, client_host='127.0.0.1')
    for method, path, body in USER_ADMIN_ROUTES:                    # loopback tools are no admins here
        assert local.request(method.upper(), path, json=body).status_code == 403, path
    # ant-mcp or a tool with the internal secret that also claims a named admin: account changes come from
    # the browser through Caddy (which strips X-Anthive-Internal), never from a tool.
    forged_tool = {**ADMIN, 'X-Anthive-Internal': INTERNAL}
    for method, path, body in USER_ADMIN_ROUTES:
        response = client.request(method.upper(), path, headers=forged_tool, json=body)
        assert response.status_code == 403, (method, path, response.status_code)
    # On a shared host (voucher guard on) the same identity without the proxy's voucher is refused, and with
    # the voucher plus the internal secret too; only the proxy's voucher admits the admin.
    shared = _serve_user_admin(tmp_path, shared_host=True)
    for method, path, body in USER_ADMIN_ROUTES:
        for headers in (ADMIN, forged_tool):
            response = shared.request(method.upper(), path, headers=headers, json=body)
            assert response.status_code in (401, 403), (method, path, headers, response.status_code)
        vouched = {**ADMIN, 'X-Anthive-Proxy': PROXY}
        assert shared.request(method.upper(), path, headers={**vouched, 'X-Anthive-Internal': INTERNAL},
                              json=body).status_code == 403, path
        assert shared.request(method.upper(), path, headers=vouched, json=body).status_code == 200, path


def test_user_admin_routes_need_the_proxy_voucher_even_where_local_tools_are_trusted(tmp_path):
    """Mark's decision: /admin/users needs Caddy's voucher on every site with the page, not only on a shared
    host. local_tools_trusted is true here (the default), so the identity guard lets bare headers through."""
    client = _serve_user_admin(tmp_path)
    assert dataset_access.local_tools_trusted(client.namespace['get_config']()) is True
    cases = [
        (ADMIN, 403, 'not_vouched'),                                                  # no voucher
        ({**ADMIN, 'X-Anthive-Proxy': 'wrong'}, 403, 'not_vouched'),                 # wrong voucher
        ({**ADMIN, 'X-Anthive-Proxy': PROXY + 'x'}, 403, 'not_vouched'),
        ({**ADMIN, 'X-Anthive-Proxy': ''}, 403, 'not_vouched'),
        ({**ADMIN, 'X-Anthive-Proxy': 'pé'.encode('latin-1')}, 403, 'not_vouched'),     # not ASCII
        ({**VOUCHED_ADMIN, 'X-Anthive-Internal': INTERNAL}, 403, None),               # voucher plus internal
        ({'X-Anthive-Proxy': PROXY}, 403, None),                                      # voucher, no admin
        ({**USER, 'X-Anthive-Proxy': PROXY}, 403, None),
    ]
    for method, path, body in USER_ADMIN_ROUTES:
        for headers, status, word in cases:
            response = client.request(method.upper(), path, headers=headers, json=body)
            assert response.status_code == status, (method, path, headers, response.status_code)
            if word:
                assert response.json()['error'] == word and PROXY not in response.text
                assert response.headers['cache-control'] == 'no-store'
        assert client.request(method.upper(), path, headers=VOUCHED_ADMIN, json=body).status_code == 200, path
    assert {call[2] for call in client.calls} == {'root'}


def test_user_admin_without_a_proxy_secret_is_a_site_fault(tmp_path, caplog):
    client = _serve_user_admin(tmp_path)
    client.namespace['_user_admin_proxy_secret'] = lambda: None
    for method, path, body in USER_ADMIN_ROUTES:
        for headers in (VOUCHED_ADMIN, {**ADMIN, 'X-Anthive-Proxy': 'unset'}, ADMIN):
            response = client.request(method.upper(), path, headers=headers, json=body)
            assert response.status_code == 503, (method, path, response.status_code)
            assert response.json()['error'] == 'accounts_unavailable'
    assert client.calls == [] and 'no proxy secret' in caplog.text


def test_read_proxy_secret_never_creates_one(tmp_path, monkeypatch):
    import config
    monkeypatch.delenv('ANTHIVE_PROXY_SECRET', raising=False)
    cfg = {'state_dir': str(tmp_path / 'state')}
    assert config.read_proxy_secret(cfg) is None
    assert not (tmp_path / 'state').exists()                        # nothing made up behind Caddy's back
    (tmp_path / 'state' / 'secrets').mkdir(parents=True)
    (tmp_path / 'state' / 'secrets' / 'proxy_secret').write_text('  \n')
    assert config.read_proxy_secret(cfg) is None                     # empty is missing
    (tmp_path / 'state' / 'secrets' / 'proxy_secret').write_text('from-the-file\n')
    assert config.read_proxy_secret(cfg) == 'from-the-file'
    assert config.get_proxy_secret(cfg) == 'from-the-file'           # the same value Caddy is given
    monkeypatch.setenv('ANTHIVE_PROXY_SECRET', 'from-env')
    assert config.read_proxy_secret(cfg) == 'from-env'
    assert config.read_proxy_secret({**cfg, 'proxy_secret': 'from-config'}) == 'from-config'


def test_user_admin_routes_use_the_named_admin_guard_in_the_source():
    source = SERVE_PATH.read_text()
    for name in ('admin_users_list', 'admin_users_groups', 'admin_users_create', 'admin_users_change',
                 'admin_users_password'):
        match = re.search(r'\ndef ' + name + r'\(.*?(?=\n\S)', source, re.S)
        assert match, name
        assert '_user_admin_actor(request)' in match.group(0), name
        assert '_require_admin_or_local' not in match.group(0), name
    actor = re.search(r'\ndef _user_admin_actor\(.*?(?=\n\S)', source, re.S).group(0)
    assert '_require_admin(request)' in actor and "Remote-User" in actor
    register = re.search(r'\ndef _register_user_admin_routes\(.*?(?=\n\S)', source, re.S).group(0)
    assert 'include_in_schema=False' in register
    assert '_register_user_admin_routes()' in source.split('\ndef main():', 1)[1]


@pytest.mark.parametrize('auth_mode', ['none', 'basic', 'trusted-proxy'])
def test_user_admin_absent_in_other_modes(tmp_path, auth_mode):
    client = _serve_user_admin(tmp_path, auth_mode=auth_mode)
    assert client.registered is False
    assert not [route for route in client.app.routes if getattr(route, 'path', '').startswith('/admin/users')]
    for method, path, body in USER_ADMIN_ROUTES:
        assert client.request(method.upper(), path, headers=VOUCHED_ADMIN, json=body).status_code in (404, 405), path
    assert '/admin/users' not in _schema_paths(client)


def test_user_admin_absent_without_accounts_url(tmp_path):
    client = _serve_user_admin(tmp_path, enabled=False)
    assert client.registered is False
    assert client.get('/admin/users', headers=VOUCHED_ADMIN).status_code == 404


def test_user_admin_routes_stay_out_of_the_schema(tmp_path):
    client = _serve_user_admin(tmp_path)
    assert client.registered and '/admin/users' not in _schema_paths(client)
    tags = {tag for route in client.app.routes if getattr(route, 'path', '').startswith('/admin/users')
            for tag in route.tags}
    assert tags == {'admin-users'}
    assert client.namespace['_register_user_admin_routes'](client.app)          # idempotent
    assert len([r for r in client.app.routes if getattr(r, 'path', '') == '/admin/users']) == 2   # GET + POST


@pytest.mark.parametrize('auth, url, expected', [
    ({'mode': 'authelia'}, 'http://accounts:8095/', 'http://accounts:8095'),
    ({'mode': 'authelia', 'user_admin': 'one_factor'}, 'http://accounts:8095', 'http://accounts:8095'),
    ({'mode': 'authelia', 'user_admin': 'off'}, 'http://accounts:8095', ''),
    ({'mode': 'authelia', 'user_admin': False}, 'http://accounts:8095', ''),
    ({'mode': 'authelia'}, None, ''),
    ({'mode': None}, 'http://localhost:8095', 'http://localhost:8095'),
    ({'mode': 'basic'}, 'http://accounts:8095', ''),
    ({'mode': 'trusted-proxy'}, 'http://accounts:8095', ''),
    ({'mode': 'none'}, 'http://accounts:8095', ''),
])
def test_user_admin_settings(auth, url, expected, monkeypatch):
    monkeypatch.delenv('ANTHIVE_ACCOUNTS_URL', raising=False)
    monkeypatch.delenv('ANTHIVE_AUTH_MODE', raising=False)
    settings = config.get_user_admin_settings({'auth': auth, 'accounts_url': url})
    assert settings['enabled'] is bool(expected)
    assert settings['accounts_url'] == expected


def test_user_admin_setting_refuses_unknown_values():
    with pytest.raises(config.ConfigError):
        config.get_user_admin_settings({'auth': {'mode': 'authelia', 'user_admin': 'sometimes'},
                                        'accounts_url': 'http://accounts:8095'})
    defaults = config.load_default_config()
    assert defaults['auth']['user_admin'] == 'two_factor' and defaults['accounts_url'] is None


def test_disabling_revokes_mcp_links_and_group_changes_reach_them(tmp_path):
    client = _serve_user_admin(tmp_path)
    assert client.patch('/admin/users/jd', headers=VOUCHED_ADMIN, json={'disabled': True}).json()['mcp_links_revoked']
    assert client.links.calls == [('revoke', 'jd')]

    def groups_changed(method, path, actor, body=None):
        return 200, {'user': {'login': 'jd', 'groups': ['users', 'curators'], 'disabled': False},
                     'changes': {'groups': [['users'], ['users', 'curators']]}, 'verified': True}
    client.namespace['_accounts_call'] = groups_changed
    client.links.calls.clear()
    answer = client.patch('/admin/users/jd', headers=VOUCHED_ADMIN, json={'groups': ['users', 'curators']}).json()
    assert answer['mcp_link_groups_updated'] and client.links.calls == [('groups', 'jd', ['users', 'curators'])]

    def enabled(method, path, actor, body=None):
        return 200, {'user': {'login': 'jd', 'groups': ['users'], 'disabled': False},
                     'changes': {'disabled': [True, False]}, 'verified': True}
    client.namespace['_accounts_call'] = enabled
    client.links.calls.clear()
    client.patch('/admin/users/jd', headers=VOUCHED_ADMIN, json={'disabled': False})
    assert client.links.calls == []                                   # enabling restores no link


def test_service_refusals_pass_through_and_leave_mcp_links_alone(tmp_path):
    def refused(method, path, actor, body=None):
        return 409, {'error': 'last_admin', 'detail': 'this would leave the site without an enabled admin'}
    client = _serve_user_admin(tmp_path, accounts=refused)
    response = client.patch('/admin/users/boss', headers=VOUCHED_ADMIN, json={'disabled': True})
    assert response.status_code == 409 and response.json()['error'] == 'last_admin'
    assert client.links.calls == []


def _accounts_module():
    import importlib.machinery
    loader = importlib.machinery.SourceFileLoader('ant_accounts_for_access',
                                                  str(REPO_ROOT / 'bin' / 'api' / 'ant-accounts'))
    spec = importlib.util.spec_from_loader('ant_accounts_for_access', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_forwarding_to_the_real_accounts_service(tmp_path, monkeypatch, caplog):
    """End to end: ant-serve's handlers and forwarder, the accounts service, a synthetic users file."""
    pytest.importorskip('bcrypt')
    import httpx

    import authelia_users as au
    real_hash = au.hash_password
    monkeypatch.setattr(au, 'hash_password', lambda plaintext, rounds=4: real_hash(plaintext, rounds=4))
    users_path = tmp_path / 'users_database.yml'
    users_path.write_text('users:\n  root:\n    displayname: Root\n    password: "$2b$04$x"\n'
                          '    email: root@example.org\n    groups: [admins]\n')
    service = _accounts_module().create_app(au.UsersFile(users_path, audit_log=tmp_path / 'audit.log'),
                                            ACCOUNTS_SECRET, ['admins', 'curators', 'users'], verify_delay=0)
    monkeypatch.setattr(httpx, 'Client', lambda timeout=None: TestClient(service))
    client = _serve_user_admin(tmp_path, accounts='real')
    namespace = client.namespace
    caplog.set_level(logging.DEBUG)
    listing = client.get('/admin/users', headers=VOUCHED_ADMIN)
    assert listing.status_code == 200, listing.text
    body = listing.json()
    assert body['actor'] == 'root' and body['two_factor'] is True and body['users'][0]['login'] == 'root'
    assert '$2b$' not in listing.text
    created = client.post('/admin/users', headers=VOUCHED_ADMIN, json={'email': 'kim.lee@example.org'})
    assert created.status_code == 201 and created.headers['cache-control'] == 'no-store'
    password = created.json()['password']
    assert len(password) == 20 and password not in caplog.text
    refused = client.patch('/admin/users/root', headers=VOUCHED_ADMIN, json={'groups': ['users']})
    assert refused.status_code == 409 and refused.json()['error'] == 'self_lockout'
    assert client.post('/admin/users/nobody/password', headers=VOUCHED_ADMIN).status_code == 404
    namespace['_accounts_secret'] = lambda: 'wrong-secret'
    wrong = client.get('/admin/users', headers=VOUCHED_ADMIN)
    assert wrong.status_code == 503 and 'secret' in wrong.json()['detail']

    def unreachable(timeout=None):
        raise httpx.ConnectError('down')
    monkeypatch.setattr(httpx, 'Client', unreachable)
    namespace['_accounts_secret'] = lambda: ACCOUNTS_SECRET
    down = client.get('/admin/users', headers=VOUCHED_ADMIN)
    assert down.status_code == 503 and down.json()['error'] == 'accounts_unavailable'

"""Cross-dataset routes and jobs with unavailable datasets (doc/DESIGN_multi_bucket.md, "A copied dataset that cannot
be read"): one dataset that is listed but cannot be read now (an own dataset whose endpoint is down, a copy whose
object is missing) must neither fail nor hang a route that iterates datasets, and must never be counted as if its
data were there. The route skips it and reports it in ``skipped_unavailable``; a dataset hidden from the caller never
shows up in that list.

ant-serve is imported whole (its heavy dependencies are in the image lock), with a hand-built registry: an available
own dataset, an available copy, an own dataset whose endpoint is down, a copy whose object is missing and an internal
(hidden from anonymous callers) unavailable one. ant-mcp pieces are lifted from its AST.
"""
from __future__ import annotations

import ast
import asyncio
import importlib.machinery
import importlib.util
import sys
import types
from pathlib import Path
from typing import Any, Dict, List

import duckdb
import pandas as pd
import pytest
from fastapi.testclient import TestClient

REPO = Path(__file__).resolve().parent.parent
SERVE_PATH = REPO / 'bin' / 'api' / 'ant-serve'
MCP_PATH = REPO / 'bin' / 'api' / 'ant-mcp'

AVAILABLE, COPY_OK, DOWN, COPY_MISSING, HIDDEN_DOWN = 'AVL/avl', 'COP/ok', 'DWN/down', 'COP/gone', 'INT/secret'
UNAVAILABLE_VISIBLE = sorted([DOWN, COPY_MISSING])
READABLE = sorted([AVAILABLE, COPY_OK])


@pytest.fixture(scope='module')
def serve():
    loader = importlib.machinery.SourceFileLoader('ant_serve_unavailable_routes', str(SERVE_PATH))
    spec = importlib.util.spec_from_loader('ant_serve_unavailable_routes', loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    loader.exec_module(module)
    return module


def _meta(title: str, **extra: Any) -> Dict[str, Any]:
    base = {
        'title': title, 'n_cells': 1000, 'default_layer': 'X', 'access': 'public', 'organism': 'human',
        'facet_scope': 'human_postmortem', 'cell_type': 'microglial cell', 'designation': 'primary',
        'donor_group': 'cohort-one', 'has_donor_uid': True,
        'obs': {'categorical': ['ant_disease'], 'numerical': []},
    }
    base.update(extra)
    return base


class _StatsIndex:
    """Gene statistics index with one row per readable dataset."""

    def __init__(self) -> None:
        self.rows = {(db_id, 'APOE'): {'gene': 'APOE', 'mean': 1.0, 'n_cells': 1000, 'pct_nonzero': 40.0}
                     for db_id in (AVAILABLE, COPY_OK, DOWN, COPY_MISSING)}

    def lookup(self, db_id: str, gene: str, case_sensitive: bool = False) -> Any:
        return self.rows.get((db_id, gene.upper()))

    def frame(self) -> pd.DataFrame:
        return pd.DataFrame([{'dataset': db_id, 'gene': gene, 'n_cells': 1000, 'pct_nonzero': 40.0}
                             for db_id, gene in self.rows])

    n_rows = 4

    def is_loaded(self) -> bool:
        return True

    def is_fresh(self, *args: Any, **kwargs: Any) -> bool:
        return True


class _NoCache:
    def get(self, *args: Any) -> Any:
        return None

    def get_distribution(self, *args: Any) -> Any:
        return None

    def put(self, *args: Any) -> None:
        pass

    def put_distribution(self, *args: Any) -> None:
        pass


class _Pool:
    """Connection pool that records which datasets were opened; an unavailable one must never be."""

    def __init__(self, unavailable_urls: Any) -> None:
        self.unavailable_urls = set(unavailable_urls)
        self.opened: List[str] = []
        self.unavailable: Dict[str, str] = {}

    def get_connection(self, url: str) -> Any:
        assert url not in self.unavailable_urls, f'opened an unavailable dataset: {url}'
        self.opened.append(url)
        connection = duckdb.connect(':memory:')
        connection.execute('CREATE TABLE obsnum (cell_name VARCHAR)')
        return connection

    def return_connection(self, url: str, connection: Any) -> None:
        connection.close()


@pytest.fixture
def world(serve, tmp_path, monkeypatch):
    """A registry with two readable and three unavailable datasets, installed as the module's ``registry``."""
    registry = serve.DatabaseRegistry.__new__(serve.DatabaseRegistry)
    registry.data_folder = tmp_path
    metadata = {
        AVAILABLE: _meta('Readable own'),
        COPY_OK: _meta('Readable copy', served_from={'site': 'intern'}, donor_group='cohort-two'),
        DOWN: _meta('Own, endpoint down'),
        COPY_MISSING: _meta('Copy, object missing', served_from={'site': 'intern'}),
        HIDDEN_DOWN: _meta('Internal, endpoint down', access='internal'),
    }
    unavailable = {DOWN: 'unreachable', COPY_MISSING: 'missing', HIDDEN_DOWN: 'unreachable'}
    for db_id, reason in unavailable.items():
        metadata[db_id]['available'] = False
        metadata[db_id]['unavailable_reason'] = reason
    for db_id in (AVAILABLE, COPY_OK):
        metadata[db_id]['available'] = True
    registry._metadata_all = metadata
    registry._databases_all = {db_id: f'/nonexistent/{db_id}.duckdb' for db_id in metadata}
    registry._unavailable_all = dict(unavailable)
    registry._db_md_bases = {db_id: tmp_path / f'{db_id}.md' for db_id in metadata}
    registry._db_extra = {db_id: {'group_id': db_id.split('/')[0]} for db_id in metadata}
    registry._source_info = {COPY_OK: {'site': 'intern'}, COPY_MISSING: {'site': 'intern'}}
    registry._databases_list_cache = None
    registry.gene_stats_index = _StatsIndex()
    registry.gene_stats_cache = _NoCache()
    registry.collection_registry = lambda: {}
    registry.artefact_index = lambda: None
    pool = _Pool(registry._databases_all[db_id] for db_id in unavailable)
    registry.connection_pool = pool
    monkeypatch.setattr(serve, 'registry', registry)
    monkeypatch.setattr(serve, 'connection_pool', pool)
    registry.pool = pool
    return registry


@pytest.fixture
def client(serve, world):
    return TestClient(serve.app, raise_server_exceptions=True)


# ── registry helpers ────────────────────────────────────────────────────────────

def test_unavailable_visible_leaves_out_what_the_caller_cannot_see(serve, world):
    assert world.unavailable_visible() == sorted([DOWN, COPY_MISSING, HIDDEN_DOWN])
    token = serve._HIDDEN_DB_IDS.set(frozenset({HIDDEN_DOWN}))
    try:
        assert world.unavailable_visible() == UNAVAILABLE_VISIBLE
    finally:
        serve._HIDDEN_DB_IDS.reset(token)


def test_available_metadata_drops_every_unavailable_dataset(world):
    assert sorted(world.available_metadata()) == READABLE


# ── gene statistics across datasets ─────────────────────────────────────────────

def test_gene_stats_all_skips_unavailable_datasets_and_reports_them(client, world):
    answer = client.get('/gene_stats_all', params={'genes': 'APOE', 'exclude_secondary': 'false'})
    assert answer.status_code == 200
    body = answer.json()
    assert sorted(entry['db_id'] for entry in body['results']) == READABLE
    assert body['skipped_unavailable'] == UNAVAILABLE_VISIBLE
    assert body['n_skipped'] == 0                                  # not counted as an error or a missing layer
    assert body['n_databases'] == 2


def test_an_internal_unavailable_dataset_is_not_listed_for_an_anonymous_caller(client, world):
    body = client.get('/gene_stats_all', params={'genes': 'APOE'}).json()
    assert HIDDEN_DOWN not in body['skipped_unavailable']
    assert HIDDEN_DOWN not in client.get('/facets/cohorts').text


def test_gene_stats_all_survives_a_dataset_that_raises(client, world, monkeypatch, serve):
    original = world.gene_stats_index.lookup

    def explode(db_id, gene, case_sensitive=False):
        if db_id == COPY_OK:
            raise RuntimeError('boom')
        return original(db_id, gene, case_sensitive)
    monkeypatch.setattr(world.gene_stats_index, 'lookup', explode)
    body = client.get('/gene_stats_all', params={'genes': 'APOE', 'exclude_secondary': 'false'}).json()
    assert [entry['db_id'] for entry in body['results']] == [AVAILABLE]
    assert body['n_skipped'] == 1


# ── donor groups ────────────────────────────────────────────────────────────────

def test_donor_keys_of_an_unavailable_dataset_are_not_counted_and_do_not_raise(serve, world):
    assert serve._dataset_donor_keys(DOWN) is None


def test_donor_groups_report_unavailable_datasets_apart_from_those_without_donors(client, world, monkeypatch, serve):
    asked: List[str] = []

    def keys(db_id: str) -> Dict[str, str]:
        asked.append(db_id)
        return {f'{db_id}:donor1': 'uid'}
    monkeypatch.setattr(serve, '_dataset_donor_keys', keys)
    answer = client.get('/donor-groups')
    assert answer.status_code == 200
    group = next(item for item in answer.json()['groups'] if item['donor_group'] == 'cohort-one')
    assert asked.count(DOWN) == 0 and COPY_MISSING not in asked
    donors = group['donors']
    assert donors['skipped_unavailable'] == UNAVAILABLE_VISIBLE
    assert donors['n_datasets_counted'] == 1
    assert donors['n_datasets_without_donor'] == 0


# ── precomputed tables ──────────────────────────────────────────────────────────

def test_module_variability_leaves_out_stored_rows_of_unavailable_datasets(client, world, monkeypatch, serve):
    frame = pd.DataFrame([{'dataset': db_id, 'source': 'geneset', 'catalog': 'S/E', 'module': 'm', 'tag': 'age',
                           'tag_column': 'ant_age', 'statistic': 'eta2', 'value': 0.2}
                          for db_id in (AVAILABLE, DOWN, COPY_MISSING, HIDDEN_DOWN)])
    monkeypatch.setattr(serve, '_load_module_variability', lambda force=False: frame)
    monkeypatch.setattr(serve, '_cell_level_skips', lambda path: {})
    answer = client.get('/module-variability', params={'exclude_secondary': 'false'})
    assert answer.status_code == 200
    body = answer.json()
    assert [row['dataset'] for row in body['rows']] == [AVAILABLE]
    assert body['skipped_unavailable'] == UNAVAILABLE_VISIBLE


def test_gene_detection_skips_unavailable_datasets(client, world):
    answer = client.get('/genes/APOE/detection')
    assert answer.status_code == 200
    body = answer.json()
    assert sorted(row['db_id'] for row in body['datasets']) == READABLE
    assert body['skipped_unavailable'] == UNAVAILABLE_VISIBLE


def test_facet_inventory_and_facet_page_count_only_readable_datasets(client, world, monkeypatch, serve):
    monkeypatch.setattr(serve, '_facet_signal_strength_by_name', lambda: {})
    monkeypatch.setattr(serve, '_load_module_variability', lambda force=False: None)
    monkeypatch.setattr(serve, '_facet_value_distribution', lambda *args, **kwargs: {'kind': 'categorical',
                                                                                    'values': [], 'total_cells': 0})
    inventory = client.get('/facets')
    assert inventory.status_code == 200
    row = next(item for item in inventory.json()['facets'] if item['facet'] == 'ant_disease')
    assert row['n_datasets'] == 2
    assert inventory.json()['skipped_unavailable'] == UNAVAILABLE_VISIBLE
    page = client.get('/facets/ant_disease', params={'mapping': 'false'})
    assert page.status_code == 200
    body = page.json()
    assert sorted(item['db_id'] for item in body['datasets']) == READABLE
    assert body['skipped_unavailable'] == UNAVAILABLE_VISIBLE


def test_facet_cohorts_list_only_readable_datasets(client, world, monkeypatch, serve):
    cohorts = {db_id: {'cohort': 'c', 'role': 'anchor'} for db_id in (AVAILABLE, DOWN, COPY_MISSING)}
    monkeypatch.setattr(serve, '_facet_results', lambda: types.SimpleNamespace(cohorts=lambda: cohorts))
    body = client.get('/facets/cohorts').json()
    assert [item['db_id'] for item in body['datasets']] == [AVAILABLE]
    assert body['skipped_unavailable'] == UNAVAILABLE_VISIBLE


def test_facet_test_datasets_leave_out_unavailable_ones(serve, world, monkeypatch):
    monkeypatch.setattr(serve, '_facet_results_location', lambda db_id: (db_id.split('/')[0], db_id.split('/')[1]))
    assert [item['db_id'] for item in serve._facet_test_datasets()] == READABLE


def test_facet_routes_add_the_skipped_list_to_the_answer(serve, world):
    answer = serve._with_help_skipping({'x': 1}, 'topic')
    assert answer['help_topics'] == ['topic']
    assert answer['skipped_unavailable'] == sorted([DOWN, COPY_MISSING, HIDDEN_DOWN])


# ── jobs ────────────────────────────────────────────────────────────────────────

def test_score_index_build_never_opens_an_unavailable_dataset(serve, world):
    serve._build_score_index()
    assert sorted(world.pool.opened) == sorted(world._databases_all[db_id] for db_id in READABLE)


def test_module_rank_warm_up_leaves_out_unavailable_datasets(serve, world):
    assert serve._module_rank_warm_ids('all', [DOWN, AVAILABLE]) == [AVAILABLE, COPY_OK]
    assert serve._module_rank_warm_ids('priority', [DOWN, AVAILABLE]) == [AVAILABLE]


def test_module_rank_lists_an_unavailable_scored_dataset_as_not_available(client, world, monkeypatch, serve):
    geneset_id = 'S/E/mod'
    monkeypatch.setattr(serve, 'geneset_registry', types.SimpleNamespace(get=lambda gid: object() if gid == geneset_id else None))
    monkeypatch.setattr(serve, '_score_index_by_geneset', {geneset_id: [AVAILABLE, DOWN]})
    real = serve._module_rank_means
    monkeypatch.setattr(serve, '_module_rank_means',
                        lambda db_id, status=None: ((None, 'no per-cell scores for this dataset')
                                                    if db_id == AVAILABLE else real(db_id, status)))
    answer = client.get('/genesets/S/E/mod/rank')
    assert answer.status_code == 200
    reasons = {item['db_id']: item['reason'] for item in answer.json()['not_available']}
    assert reasons[AVAILABLE] == 'no per-cell scores for this dataset'
    assert reasons[DOWN] == 'the data of this dataset cannot be read right now (unreachable)'


# ── catalogue, search and stats ─────────────────────────────────────────────────

def test_databases_rows_carry_availability_and_served_from(client, world):
    rows = {row['id']: row for row in client.get('/databases').json()['databases']}
    assert rows[DOWN]['available'] is False and rows[DOWN]['unavailable_reason'] == 'unreachable'
    assert rows[COPY_OK]['served_from'] == {'site': 'intern'} and rows[COPY_OK]['available'] is True
    assert 'served_from' not in rows[AVAILABLE]


def test_search_rows_carry_the_same_badge_fields_and_no_admin_field(client, world):
    body = client.get('/search', params={'q': 'human', 'kind': 'datasets'}).json()
    rows = {row['db_id']: row for row in (body['datasets'] or [])}
    assert {AVAILABLE, COPY_OK, DOWN, COPY_MISSING} <= set(rows)
    assert rows[DOWN]['available'] is False and rows[DOWN]['unavailable_reason'] == 'unreachable'
    assert rows[COPY_MISSING]['served_from'] == {'site': 'intern'} and rows[COPY_MISSING]['unavailable_reason'] == 'missing'
    assert rows[COPY_OK]['available'] is True and 'unavailable_reason' not in rows[COPY_OK]
    assert 'served_from' not in rows[AVAILABLE]
    assert all('data_location' not in row for row in rows.values())


def test_search_gene_counts_cover_readable_datasets_only(client, world):
    body = client.get('/search', params={'q': 'APOE', 'kind': 'genes'}).json()
    assert [gene['n_datasets'] for gene in body['genes']] == [2]


def test_stats_say_how_many_datasets_are_unavailable_and_count_genes_in_readable_ones(serve, client, world):
    serve._CATALOG_STATS_CACHE.clear()
    body = client.get('/stats').json()
    assert body['n_unavailable'] == 2                            # the internal one is hidden from this caller
    assert body['n_datasets'] == 4
    assert body['n_genes'] == 1
    serve._CATALOG_STATS_CACHE.clear()


# ── metadata cache and rescans ──────────────────────────────────────────────────

def test_an_entry_cached_while_unavailable_is_not_reused_once_the_dataset_is_readable(serve, world, tmp_path):
    (tmp_path / f'{DOWN}.md').parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / f'{DOWN}.md').write_text('---\nid: x\n---\n')
    world.data_folder = tmp_path
    world._db_extra[DOWN] = {'group_id': 'DWN'}
    fingerprint_down = world._get_entry_fingerprint(DOWN)
    cached = {**fingerprint_down, 'metadata': {'n_cells': 0}, 'cached_at': 10 ** 12}
    assert fingerprint_down['unavailable'] == 'unreachable'
    assert world._is_cache_entry_valid(DOWN, cached, fingerprint_down)
    world._unavailable_all = {key: value for key, value in world._unavailable_all.items() if key != DOWN}
    fingerprint_up = world._get_entry_fingerprint(DOWN)
    assert fingerprint_up['unavailable'] == ''
    assert not world._is_cache_entry_valid(DOWN, cached, fingerprint_up)


def test_availability_is_reapplied_to_every_entry_so_it_is_not_a_property_of_the_cache(serve, world):
    entries = {DOWN: {'title': 'x', 'available': False, 'unavailable_reason': 'unreachable'}}
    world._unavailable_all = {}
    world._apply_availability(entries)
    assert entries[DOWN]['available'] is True and 'unavailable_reason' not in entries[DOWN]


# ── ant-mcp ─────────────────────────────────────────────────────────────────────

@pytest.fixture(scope='module')
def mcp_helpers() -> Dict[str, Any]:
    from mcp.types import CallToolResult, TextContent
    import contextvars
    names = {'ServerWarmingUp', 'DatasetUnavailable', 'dataset_unavailable_message', 'WARMING_UP_MESSAGE',
             'WARMING_UP_RETRY_MAX_SECONDS', 'api_request', 'MAX_SKIPPED_LISTED', 'note_skipped_unavailable',
             'skipped_unavailable_sentence', '_skipped_unavailable_seen', '_with_skipped_note'}
    nodes = []
    for node in ast.parse(MCP_PATH.read_text()).body:
        name = getattr(node, 'name', None)
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            name = next((target.id for target in targets if isinstance(target, ast.Name)), None)
        if name in names:
            nodes.append(node)
    namespace: Dict[str, Any] = {'contextvars': contextvars, 'Optional': __import__('typing').Optional,
                                 'Any': Any, 'TextContent': TextContent, 'CallToolResult': CallToolResult,
                                 'asyncio': asyncio}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(MCP_PATH), 'exec'), namespace)
    assert names <= set(namespace)
    return namespace


class _Response:
    def __init__(self, status: int, body: Any) -> None:
        self.status_code, self._body, self.headers = status, body, {}

    def json(self) -> Any:
        return self._body

    def raise_for_status(self) -> None:
        raise RuntimeError(f'HTTP {self.status_code}')


class _Client:
    def __init__(self, response: _Response) -> None:
        self.response = response

    async def request(self, method: str, url: str, **kwargs: Any) -> _Response:
        return self.response


def test_mcp_says_plainly_that_a_dataset_cannot_be_read(mcp_helpers):
    body = {'detail': {'status': 'unavailable', 'unavailable_reason': 'forbidden', 'message': 'dataset x is unavailable'}}
    client = _Client(_Response(503, body))
    with pytest.raises(mcp_helpers['DatasetUnavailable']) as raised:
        asyncio.run(mcp_helpers['api_request'](client, 'GET', 'http://api/databases/A/b/genes'))
    assert str(raised.value).startswith('The data of this dataset cannot be read right now (forbidden)')
    assert 'HTTP' not in str(raised.value)


def test_mcp_other_503_answers_stay_http_errors(mcp_helpers):
    client = _Client(_Response(503, {'detail': 'Geneset store is not configured'}))
    with pytest.raises(RuntimeError):
        asyncio.run(mcp_helpers['api_request'](client, 'GET', 'http://api/genesets'))


def test_mcp_names_skipped_datasets_in_one_sentence(mcp_helpers):
    sentence = mcp_helpers['skipped_unavailable_sentence']
    assert sentence([]) == ''
    one = sentence({'A/b'})
    assert one.startswith('Note: 1 dataset was left out') and 'A/b' in one
    many = sentence({f'G/{index:02d}' for index in range(14)})
    assert '14 datasets were left out' in many and 'and 4 more' in many and 'G/00' in many and 'G/13' not in many


def test_mcp_collects_skipped_ids_from_an_answer_and_a_nested_donor_block(mcp_helpers):
    token = mcp_helpers['_skipped_unavailable_seen'].set(set())
    try:
        mcp_helpers['note_skipped_unavailable']({'skipped_unavailable': ['A/b']})
        mcp_helpers['note_skipped_unavailable']({'donors': {'skipped_unavailable': ['C/d']}})
        mcp_helpers['note_skipped_unavailable']({'skipped_unavailable': []})
        mcp_helpers['note_skipped_unavailable']([1, 2])
        assert mcp_helpers['_skipped_unavailable_seen'].get() == {'A/b', 'C/d'}
    finally:
        mcp_helpers['_skipped_unavailable_seen'].reset(token)
    mcp_helpers['note_skipped_unavailable']({'skipped_unavailable': ['E/f']})      # no call in flight: ignored


def test_mcp_appends_the_note_to_every_result_shape(mcp_helpers):
    from mcp.types import CallToolResult, TextContent
    add = mcp_helpers['_with_skipped_note']
    text = TextContent(type='text', text='answer')
    assert add([text], set()) == [text]
    assert add([text], {'A/b'})[-1].text.startswith('Note: 1 dataset was left out')
    unstructured, structured = add(([text], {'k': 1}), {'A/b'})
    assert len(unstructured) == 2 and structured == {'k': 1}
    result = add(CallToolResult(content=[text]), {'A/b'})
    assert len(result.content) == 2
    assert add('plain', {'A/b'}) == 'plain'


def test_unavailable_and_copied_bodies_name_the_dataset_and_site():
    """Clients (pyvark, vark) read ``db_id`` from the 503 and ``db_id`` / ``site`` from the 409 without parsing
    the message."""
    import re
    from pathlib import Path

    source = (Path(__file__).resolve().parent.parent / 'bin' / 'api' / 'ant-serve').read_text()
    unavailable = source[source.index('def _unavailable_http_exception'):][:600]
    assert "'db_id': exc.db_key" in unavailable
    refusals = [match.start() for match in re.finditer(r"'code': 'copied_dataset'", source)]
    assert refusals
    for start in refusals:
        window = source[start:start + 300]
        assert "'db_id': db_id" in window and "'site':" in window, window

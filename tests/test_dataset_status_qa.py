"""Dataset status, release QA of 2.53.0 (doc/DESIGN_dataset_status.md).

Every new branch of the 2.53.0 code that tests/test_dataset_status.py does not reach: the config forms (env,
site.yaml, the loaded config), list and empty values, the finding messages, the visibility boundary of every
listing that carries status (anonymous callers, forged admin headers on a shared host), a malformed status config
(the catalogue must not empty), the deposit holds and refusals end to end, `GET /gene_stats_all` and
`GET /collections` filters and mix, the MCP tools, ant-stack check and the store backfill tool. Nothing here
reads the real store.
"""
from __future__ import annotations

import ast
import asyncio
import importlib.machinery
import importlib.util
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

import config
import dataset_deposit as dd
import dataset_status as ds
from tests.test_dataset_status import STATUS, _ids, _store_site, ant_stack, serve  # noqa: F401 (fixtures)

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _no_env_lists(monkeypatch):
    monkeypatch.delenv('ANTHIVE_DATASET_AGREEMENTS', raising=False)
    monkeypatch.delenv('ANTHIVE_DATASET_OWNERS', raising=False)


def _codes(annotation: Dict[str, Any]) -> List[str]:
    return [item['code'] for item in ds.findings(annotation, cfg={})]


# ── config: env, site.yaml, the loaded config ────────────────────────────────

def test_env_lists_parse_every_form(monkeypatch):
    monkeypatch.setenv('ANTHIVE_DATASET_AGREEMENTS', ' open=open , ukdri , =x, mta:  ,cellxgene:open')
    assert config.get_dataset_agreements({}) == {'open': 'open', 'ukdri': 'restricted', 'mta': 'restricted',
                                                 'cellxgene': 'open'}
    monkeypatch.setenv('ANTHIVE_DATASET_AGREEMENTS', '   ')          # blank: the config is read
    assert config.get_dataset_agreements({'dataset_agreements': {'x': 'open'}}) == {'x': 'open'}
    monkeypatch.setenv('ANTHIVE_DATASET_OWNERS', ' , ')               # nothing usable after the strip
    assert config.get_dataset_owners({}) == []


def test_env_wins_over_a_bad_site_value(monkeypatch):
    monkeypatch.setenv('ANTHIVE_DATASET_AGREEMENTS', 'vib=restricted')
    monkeypatch.setenv('ANTHIVE_DATASET_OWNERS', 'voet')
    assert config.get_dataset_agreements({'dataset_agreements': ['bad']}) == {'vib': 'restricted'}
    assert config.get_dataset_owners({'dataset_owners': {'bad': 1}}) == ['voet']


def test_site_lists_in_every_accepted_shape():
    assert config.get_dataset_owners({'dataset_owners': 'de_strooper, holstege,'}) == ['de_strooper', 'holstege']
    assert config.get_dataset_owners({'dataset_owners': ('a', ' ', 'b')}) == ['a', 'b']
    assert config.get_dataset_agreements({'dataset_agreements': {'x': None, 'y': 'open'}}) == {'x': 'restricted',
                                                                                               'y': 'open'}
    assert config.get_dataset_agreements({'dataset_agreements': {}}) == {}
    with pytest.raises(config.ConfigError, match='must be a mapping'):
        config.get_dataset_agreements({'dataset_agreements': 'open=open'})
    with pytest.raises(config.ConfigError, match='must be a list'):
        config.get_dataset_owners({'dataset_owners': 7})


def test_lists_read_the_loaded_config_without_an_argument(monkeypatch):
    monkeypatch.setattr(config, 'load_config', lambda: {'dataset_agreements': {'only': 'open'},
                                                        'dataset_owners': ['solo']})
    assert config.get_dataset_agreements() == {'only': 'open'} and config.get_dataset_owners() == ['solo']
    assert ds.known_agreements() == {'only': 'open'} and ds.known_owners() == ['solo']
    assert ds.status_summary({'agreement': 'only'})['agreement_class'] == 'open'
    assert [item['code'] for item in ds.findings({'agreement': 'only', 'owner': 'solo', 'license': 'MIT'})] == []


# ── lib/dataset_status.py ────────────────────────────────────────────────────

def test_normalise_and_plain_lists():
    assert ds.normalise(['', None, '  ']) is None and ds.normalise(('A b',)) == 'a_b'
    assert ds.normalise({'x'}) == 'x' and ds.normalise(3) == '3' and ds.normalise('--') is None
    summary = ds.status_summary({'agreement_ref': [' syn1 ', '', 'MTA 7'], 'owner': ['Voet']}, cfg={})
    assert summary['agreement_ref'] == 'syn1, MTA 7' and summary['owner'] == 'voet'
    assert ds.status_summary({'agreement_ref': ['  ']}, cfg={})['agreement_ref'] is None
    assert ds.status_summary({'agreement_ref': '   '}, cfg={})['agreement_ref'] is None
    assert ds.status_summary(None, cfg={})['visibility'] == 'private'
    assert ds.agreement_class(None, {}) is None and ds.agreement_class(' ', {}) is None
    assert ds.agreement_class('Open', {'open': 'open'}) == 'open'
    # a site entry whose name normalises to nothing is dropped, never a match for a missing agreement
    known = ds.known_agreements({'dataset_agreements': {'--': 'open', ' ': 'open', 'MTA': 'Open'}})
    assert known == {'mta': 'open'}


def test_findings_messages_and_edge_rules():
    clean = {'access': 'internal', 'agreement': 'vib', 'owner': 'de_strooper'}
    public_unlisted = ds.findings({**clean, 'access': 'public', 'agreement': 'ukdri'}, cfg={})[0]
    assert public_unlisted['code'] == 'public_restricted' and 'does not list' in public_unlisted['message']
    public_listed = ds.findings({**clean, 'access': 'public'}, cfg={})[0]
    assert 'a restricted agreement' in public_listed['message'] and 'access=internal' in public_listed['message']
    # the British spelling of the licence key counts as a licence
    assert _codes({**clean, 'agreement': 'open', 'licence': 'CC0-1.0'}) == []
    assert _codes({**clean, 'agreement': 'open', 'license': ['CC-BY-4.0']}) == []
    assert _codes({**clean, 'agreement': 'open', 'license': '  '}) == ['open_without_license']
    controlled_open = ds.findings({**clean, 'agreement': 'cellxgene', 'license': 'CC-BY-4.0',
                                   'data_use': 'Controlled'}, cfg={})
    assert [item['code'] for item in controlled_open] == ['data_use_mismatch']
    assert 'data_use is controlled but agreement cellxgene is open' == controlled_open[0]['message']
    assert _codes({**clean, 'data_use': 'unknown'}) == []
    empty = ds.findings({'access': 'internal'}, agreements={}, owners=[])
    assert 'no agreements listed' in empty[0]['message'] and 'no owners listed' in empty[1]['message']
    unlisted = ds.findings({'agreement': 'x', 'owner': 'y'}, agreements={}, owners=[])
    assert 'none listed' in unlisted[0]['message'] and 'none listed' in unlisted[1]['message']
    assert ds.findings(None, cfg={})[0]['code'] == 'agreement_missing'
    for finding in ds.findings({'access': 'public', 'agreement': 'synapse', 'owner': 'x', 'data_use': 'open'},
                               cfg={}):
        assert finding['level'] == ds.FINDING_LEVELS[finding['code']]


def test_exposure_texts_and_empty_statuses():
    statuses = {'A/1': {'agreement_class': 'restricted', 'visibility': 'private'}, 'A/2': None}
    both = ds.exposure(statuses, 'none', False)['site_warning']
    assert 'internal_requires_auth is false' in both and 'no login at all' in both
    only_flag = ds.exposure(statuses, 'authelia', False)['site_warning']
    assert 'no login at all' not in only_flag and only_flag.startswith('1 dataset(s)')
    assert ds.exposure(statuses, 'basic', True)['site_warning'] is None          # shared logins: ant-stack advises
    assert ds.exposure(statuses, None, True) == {'restricted': ['A/1'], 'public_restricted': [], 'site_warning': None}
    assert ds.exposure({}, 'none', False) == {'restricted': [], 'public_restricted': [], 'site_warning': None}


def test_filters_none_and_visibility_values():
    assert ds.parse_filter('') is None and ds.parse_filter('None') == frozenset({'none'})
    assert ds.parse_filter(' PUBLIC , private ') == frozenset({'public', 'private'})
    assert ds.filter_problem(frozenset({'none'})) == 'visibility is private or public, not none'
    assert ds.filter_problem(frozenset({'zz', 'internal', 'public'})) == ('visibility is private or public, not '
                                                                          'internal, zz')
    assert ds.filter_problem(None) is None and ds.filter_problem(frozenset()) is None
    assert ds.matches(None) and ds.matches(None, agreement=frozenset({'none'}))
    assert not ds.matches(None, agreement=frozenset({'vib'}))
    assert ds.matches({'agreement': 'Synapse'}, agreement=frozenset({'synapse'}))    # stored values normalised too
    assert ds.matches({'owner': 'x'}, owner=frozenset())                             # an empty filter is no filter
    assert ds.counts([None, {}]) == {'visibility': {'none': 2}, 'access_tier': {'none': 2}, 'agreement': {'none': 2},
                                     'agreement_class': {'none': 2}, 'owner': {'none': 2}}
    assert ds.deposit_holds({'agreement': ' ', 'owner': ['']}) == [
        ('agreement_unknown', 'no agreement= in the sidecar'), ('owner_unknown', 'no owner= in the sidecar')]


# ── ant-serve: /databases, /groups, /stats, the scan ─────────────────────────

def test_databases_filter_edges(serve):  # noqa: F811
    from tests.test_api_access import USER
    client = serve()

    def ids(**params):
        response = client.get('/databases', params=params, headers=USER)
        assert response.status_code == 200, response.text
        return sorted(row['id'] for row in response.json()['databases'])

    assert ids(visibility='PUBLIC') == ['G1/pub']
    assert ids(agreement='none') == ['G2/none'] and ids(owner='none,holstege') == ['G1/pub', 'G2/none']
    assert ids(owner='') == ['G1/int', 'G1/pub', 'G2/none']             # an empty filter is no filter
    assert ids(agreement='Cell-xGene') == []                            # normalised, then compared exactly
    assert ids(agreement='SYNAPSE', owner='De-Strooper', visibility='private') == ['G1/int']
    for bad in ('none', 'internal', 'public,secret'):
        response = client.get('/databases', params={'visibility': bad}, headers=USER)
        assert response.status_code == 422 and 'private or public' in response.json()['detail'], bad
    assert client.get('/databases', params={'visibility': 'none'}).status_code == 422   # anonymous: the same


def test_anonymous_callers_learn_nothing_about_private_datasets(serve):  # noqa: F811
    client = serve()
    for params in ({'owner': 'de_strooper'}, {'agreement': 'synapse'}, {'visibility': 'private'},
                   {'agreement': 'none'}, {'owner': 'none'}):
        assert client.get('/databases', params=params).json() == {'databases': [], 'total': 0}, params
    text = client.get('/databases').text
    assert [row['id'] for row in json.loads(text)['databases']] == ['G1/pub']
    assert 'syn3388564' not in text and 'de_strooper' not in text and 'synapse' not in text
    assert client.get('/databases/G1/int/info').status_code == 404
    group = client.get('/groups/G1').json()
    assert 'synapse' not in group['agreements'] and 'private' not in group['visibilities']
    assert 'dataset_status' not in client.get('/stats').json()


def test_stats_name_the_public_restricted_datasets_for_admins(serve):  # noqa: F811
    from tests.test_api_access import ADMIN
    client = serve()
    registry = client.namespace['registry']
    registry.metadata_cache['G1/pub'].update(agreement='synapse', agreement_class='restricted')
    registry._databases_list_cache = None
    status = client.get('/stats', headers=ADMIN).json()['dataset_status']
    assert status['public_restricted'] == ['G1/pub'] and status['findings']['public_restricted'] == 1
    assert status['visibility'] == {'private': 2, 'public': 1}
    assert status['owner'] == {'de_strooper': 1, 'holstege': 1, 'none': 1}
    assert list(status['findings']) == sorted(status['findings'])


def test_forged_admin_headers_get_no_status_on_a_shared_host(serve):  # noqa: F811
    """GitLab #97 and the 2.53.0 admin-only output: with local_tools_trusted false (a shared host) a caller who
    sends Remote-Groups: admins straight to the api port without the proxy's voucher is refused."""
    from tests.test_api_access import ADMIN, PROXY
    client = serve(shared_host=True)
    assert client.get('/stats', headers=ADMIN).status_code == 401
    assert client.get('/databases', headers=ADMIN, params={'agreement': 'synapse'}).status_code == 401
    vouched = client.get('/stats', headers={**ADMIN, 'X-Anthive-Proxy': PROXY})
    assert vouched.status_code == 200 and 'dataset_status' in vouched.json()
    assert client.get('/stats', headers={**ADMIN, 'X-Anthive-Proxy': 'wrong'}).status_code == 401
    assert 'dataset_status' not in client.get('/stats').json()


def test_a_bad_status_config_never_empties_the_catalogue(serve, caplog):  # noqa: F811
    """Regression: a dataset_agreements that is not a mapping raised ConfigError inside every metadata load, so a
    (re)start dropped every dataset it had no previous entry for. Now the lists read as empty (fail closed)."""
    from tests.test_api_access import ADMIN
    client = serve()
    namespace = client.namespace
    namespace['get_config']().update(dataset_agreements=['synapse'], dataset_owners={'a': 1})
    with caplog.at_level(logging.ERROR):
        assert namespace['_dataset_status_lists']() == ({}, [])
        assert namespace['_dataset_status_lists']() == ({}, [])
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 2 and all('treating the list as empty' in message for message in errors)   # once per key
    cache = {db_id: dict(meta) for db_id, meta in STATUS.items()}
    namespace['registry']._apply_dataset_status(cache)
    assert cache['G1/pub']['agreement_class'] == 'restricted' and cache['G2/none']['agreement_class'] is None
    status = client.get('/stats', headers=ADMIN).json()['dataset_status']
    assert status['findings']['agreement_not_listed'] == 2 and status['findings']['owner_not_listed'] == 2


def test_a_bad_internal_agreements_config_reads_private(serve, caplog):  # noqa: F811
    """2.54.0 merge: a malformed dataset_internal_agreements is logged once and read as empty, so private datasets
    read private (the careful tier) and the scan still applies the status."""
    client = serve()
    namespace = client.namespace
    namespace['get_config']().update(dataset_internal_agreements={'vib': 1})
    with caplog.at_level(logging.ERROR):
        assert namespace['_dataset_internal_agreements']() == frozenset()
        assert namespace['_dataset_internal_agreements']() == frozenset()
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and 'in-house agreements as empty' in errors[0]
    cache = {db_id: dict(meta) for db_id, meta in STATUS.items()}
    namespace['registry']._apply_dataset_status(cache)
    assert all(meta['access_tier'] in ('public', 'private') for meta in cache.values())


def test_metadata_load_uses_the_safe_lists():
    source = (REPO_ROOT / 'bin' / 'api' / 'ant-serve').read_text()
    start = source.index('    def _load_database_metadata(')
    body = source[start:source.index('\n    def ', start + 10)]
    assert 'known_agreements' not in body and '_dataset_status_lists()' in body
    # the lists are read only inside _dataset_status_lists, never straight from get_config()
    assert source.count('dataset_status_lib.known_agreements') == 1
    assert source.count('dataset_status_lib.known_owners') == 1
    assert source.count('dataset_status_lib.known_internal_agreements') == 1


def test_status_apply_never_fails_a_scan(serve, caplog, monkeypatch):  # noqa: F811
    client = serve()
    namespace = client.namespace

    def broken():
        raise RuntimeError('auth block unreadable')
    monkeypatch.setitem(namespace, '_access_settings', broken)
    cache = {'G1/pub': dict(STATUS['G1/pub']), 'G9/odd': 'not a dict'}
    with caplog.at_level(logging.WARNING):
        namespace['registry']._apply_dataset_status(cache)
    assert any('could not be applied' in r.getMessage() for r in caplog.records)
    assert cache['G9/odd'] == 'not a dict'


def test_scan_logs_nothing_for_a_clean_store(serve, caplog):  # noqa: F811
    client = serve(auth_mode='none', requires_auth=True)
    cache = {'G1/pub': dict(STATUS['G1/pub'], visibility=None)}
    with caplog.at_level(logging.WARNING):
        client.namespace['registry']._apply_dataset_status(cache)
    assert [r for r in caplog.records if 'dataset status' in r.getMessage()] == []
    assert cache['G1/pub']['visibility'] == 'public'                          # derived again from access


def _lift(path: Path, names: List[str], namespace: Dict[str, Any]) -> Dict[str, Any]:
    tree = ast.parse(path.read_text())
    nodes = [n for n in tree.body if getattr(n, 'name', None) in names]
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), 'exec'), namespace)
    return namespace


def test_collection_mix_skips_missing_values():
    namespace = _lift(REPO_ROOT / 'bin' / 'api' / 'ant-serve', ['_collection_status_mix'],
                      {'Dict': Dict, 'List': List, 'Any': Any})
    mix = namespace['_collection_status_mix']([{'owner': 'b', 'agreement': None, 'visibility': 'private'}, None, {},
                                               {'owner': 'a', 'agreement': 'vib', 'visibility': 'private'}])
    assert mix == {'owners': ['a', 'b'], 'agreements': ['vib'], 'visibilities': ['private'], 'access_tiers': []}
    assert namespace['_collection_status_mix']([]) == {'owners': [], 'agreements': [], 'visibilities': [],
                                                       'access_tiers': []}


# ── /collections (the artefact harness has the route) ────────────────────────

def test_collections_rows_carry_only_the_visible_mix(tmp_path):
    from tests.test_artefacts_api import ADMIN, ANON, _build_store, _serve
    _build_store(tmp_path)
    client = _serve(tmp_path)
    cache = client.namespace['registry'].metadata_cache
    cache['MX0/pub'].update(owner='holstege', agreement='cellxgene', visibility='public')
    cache['MX0/int'].update(owner='de_strooper', agreement='synapse', visibility='private')

    def row(headers, group_id='MX0'):
        rows = client.get('/collections', headers=headers).json()['collections']
        return next(item for item in rows if item['group_id'] == group_id)

    anonymous, admin = row(ANON), row(ADMIN)
    assert (anonymous['owners'], anonymous['agreements'], anonymous['visibilities']) == (
        ['holstege'], ['cellxgene'], ['public'])
    assert admin['owners'] == ['de_strooper', 'holstege'] and admin['agreements'] == ['cellxgene', 'synapse']
    assert admin['visibilities'] == ['private', 'public']
    analysis = row(ANON, 'AT6')                                     # no datasets: empty lists, never missing
    assert (analysis['owners'], analysis['agreements'], analysis['visibilities']) == ([], [], [])


# /gene_stats_all: tests/test_facet_core.py::test_gene_stats_all_status_filters (its harness has the route).


# ── deposits: holds, refusals, updates ───────────────────────────────────────

@pytest.fixture()
def clock():
    import time
    return [time.time()]


def _complete(tmp_path, clock, **sidecar_extra):
    from tests.deposit_helpers import ALICE, make_service, simple_deposit, upload
    service = make_service(tmp_path, clock)
    body, payloads = simple_deposit(sidecar_extra=sidecar_extra)
    response = service.create(ALICE, body)
    upload(service.s3, response, payloads)
    return service, response, service.complete(ALICE, response['deposit_id'])


def test_a_deposit_without_agreement_or_owner_says_it_will_be_held(tmp_path, clock):
    _service, _response, result = _complete(tmp_path, clock, agreement=None, owner=None)
    warnings = ' '.join(result['warnings'])
    assert result['state'] == 'uploaded'
    assert 'no agreement= in the sidecar: the deposit will be held (agreement_unknown)' in warnings
    assert 'no owner= in the sidecar: the deposit will be held (owner_unknown)' in warnings


@pytest.mark.parametrize('agreement', ['synapse', 'Synapse DUA', 'mta'])
def test_public_access_with_a_restricted_or_unlisted_agreement_is_refused(tmp_path, clock, agreement):
    from tests.deposit_helpers import ALICE, make_service, simple_deposit, upload
    from tests.ingest_watch_helpers import PREFIX
    service = make_service(tmp_path, clock)
    body, payloads = simple_deposit(sidecar_extra={'access': 'public', 'agreement': agreement})
    response = service.create(ALICE, body)
    upload(service.s3, response, payloads)
    with pytest.raises(dd.DepositError) as exc:
        service.complete(ALICE, response['deposit_id'])
    assert exc.value.status == 422 and exc.value.body['status'] == 'sidecar_mismatch'
    assert 'access is public but agreement' in exc.value.body['message']
    assert f'{PREFIX}New2026/cells.h5ad.mus' not in service.s3.objects          # nothing reached the watched prefix
    assert service.store.get(response['deposit_id'])['state'] == 'uploading'


def test_public_access_with_an_open_agreement_completes_and_is_held(tmp_path, clock):
    _service, _response, result = _complete(tmp_path, clock, access='public', agreement='cellxgene')
    assert result['state'] == 'uploaded' and 'public_access' in ' '.join(result['warnings'])


def test_unlisted_values_warn_at_complete(tmp_path, clock):
    _service, _response, result = _complete(tmp_path, clock, agreement='ukdri', owner='de_jager')
    warnings = ' '.join(result['warnings'])
    assert 'agreement ukdri is not one of' in warnings and 'owner de_jager is not one of' in warnings


def test_an_update_without_status_keys_is_not_said_to_be_held(tmp_path, clock):
    from tests.deposit_helpers import ADMIN, STORE_DB_ID, make_service, simple_deposit, upload
    service = make_service(tmp_path, clock)
    body, payloads = simple_deposit(group='Old2020', basename='micro', update_of=STORE_DB_ID,
                                    sidecar_extra={'agreement': None, 'owner': None, 'license': None})
    response = service.create(ADMIN, body)
    upload(service.s3, response, payloads)
    result = service.complete(ADMIN, response['deposit_id'])
    assert result['state'] == 'uploaded'
    assert 'agreement_unknown' not in ' '.join(result['warnings']) and 'owner_unknown' not in ' '.join(
        result['warnings'])


def test_an_update_making_restricted_data_public_is_refused(tmp_path, clock):
    from tests.deposit_helpers import ADMIN, STORE_DB_ID, make_service, simple_deposit, upload
    service = make_service(tmp_path, clock)
    body, payloads = simple_deposit(group='Old2020', basename='micro', update_of=STORE_DB_ID,
                                    sidecar_extra={'access': 'public', 'agreement': 'vib'})
    response = service.create(ADMIN, body)
    upload(service.s3, response, payloads)
    with pytest.raises(dd.DepositError) as exc:
        service.complete(ADMIN, response['deposit_id'])
    assert exc.value.body['status'] == 'sidecar_mismatch'


def test_an_update_changing_status_keys_waits_for_a_person():
    import ingest_md_fill as md_fill
    added = md_fill.merge_sidecar_store_wins('access=internal\n', 'access=internal\nowner=voet\nagreement_ref=x\n')
    assert sorted(item[0] for item in added.guarded) == ['agreement_ref', 'owner']
    same = md_fill.merge_sidecar_store_wins('agreement=vib\nowner=voet\n', 'agreement=vib\nowner=voet\n')
    assert same.guarded == []


def test_vocab_status_block_reads_the_site_lists(monkeypatch):
    monkeypatch.setenv('ANTHIVE_DATASET_AGREEMENTS', 'ukdri=restricted,open=open')
    monkeypatch.setenv('ANTHIVE_DATASET_OWNERS', 'smith_lab')
    block = dd.dataset_status_for_vocab()
    assert block['agreements'] == {'ukdri': 'restricted', 'open': 'open'} and block['owners'] == ['smith_lab']
    assert set(block['classes']) == {'open', 'restricted'} and 'private' in block['visibility']


# ── MCP ──────────────────────────────────────────────────────────────────────

MCP_PATH = REPO_ROOT / 'bin' / 'api' / 'ant-mcp'


def _mcp_tool(name: str, fake_get) -> Dict[str, Any]:
    import httpx
    tree = ast.parse(MCP_PATH.read_text())
    helpers = [n for n in tree.body if (isinstance(n, ast.FunctionDef)
               and n.name in ('_count_text', '_reanalysis_mark', '_lineage_line', '_availability_line', '_status_line', '_dataset_path'))
               or (isinstance(n, ast.Assign) and any(getattr(t, 'id', None) == '_TIER_MEANINGS' for t in n.targets))]
    main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'main')
    tool = next(n for n in ast.walk(main) if isinstance(n, ast.AsyncFunctionDef) and n.name == name)
    tool.decorator_list = []
    namespace: Dict[str, Any] = {'Optional': Optional, 'List': List, 'Dict': Dict, 'Any': Any, 'json': json,
                                 'httpx': httpx, '_get': fake_get, 'quote': __import__('urllib.parse').parse.quote}
    exec(compile(ast.fix_missing_locations(ast.Module(body=helpers + [tool], type_ignores=[])), str(MCP_PATH),
                 'exec'), namespace)
    return namespace


def test_mcp_search_turns_a_422_into_text():
    import httpx

    async def fake_get(path: str, **params):
        request = httpx.Request('GET', 'http://api/databases')
        response = httpx.Response(422, request=request, text='{"detail":"visibility is private or public, not x"}')
        raise httpx.HTTPStatusError('bad', request=request, response=response)
    namespace = _mcp_tool('search_datasets', fake_get)
    reply = asyncio.run(namespace['search_datasets'](visibility='x'))
    assert reply.startswith('Error 422:') and 'private or public' in reply


def test_mcp_dataset_info_prints_the_status_line():
    async def fake_get(path: str, **params):
        return {'title': 'T', 'n_cells': 10, 'n_genes': 5, 'obs': {}, 'access': 'internal', 'agreement': 'mta',
                'agreement_ref': 'MTA-17', 'owner': 'voet'}
    namespace = _mcp_tool('get_dataset_info', fake_get)
    if '_dataset_path' not in namespace:
        namespace['_dataset_path'] = lambda db_id: f'/databases/{db_id}'
    reply = asyncio.run(namespace['get_dataset_info']('V25/abc'))
    assert ('private (third-party data under an agreement or of unknown terms; check the agreement before sharing '
            'results outside this site); PI voet; agreement mta (restricted, MTA-17)') in reply


def test_mcp_status_line_prefers_the_served_fields():
    namespace = _mcp_tool('search_datasets', None)
    line = namespace['_status_line']
    assert line({'visibility': 'public', 'access': 'internal', 'agreement': 'open', 'agreement_class': 'open',
                 'owner': 'holstege'}) == 'public (open to anyone); PI holstege; agreement open (open)'
    assert line({'access': ' PUBLIC ', 'agreement': 'x'}) == ('public (open to anyone); PI not stated; '
                                                              'agreement x (restricted)')


def test_mcp_list_collections_shows_the_status_mix():
    from tests.test_mcp_artefacts import _load, _run
    rows = [{'group_id': 'MX0', 'group': 'Mixed2020', 'collection_kind': 'datasets', 'access': 'internal',
             'n_datasets': 2, 'artefacts_count': 0, 'title': 'Mixed', 'owners': ['de_strooper', 'holstege'],
             'agreements': ['cellxgene', 'synapse'], 'visibilities': ['private', 'public']},
            {'group_id': 'NO6', 'group': 'Notes2026', 'collection_kind': 'datasets', 'access': 'internal',
             'n_datasets': 1, 'artefacts_count': 0, 'title': 'Bare', 'owners': [], 'agreements': [],
             'visibilities': ['private']},
            {'group_id': 'AT6', 'group': 'Atlas2026', 'collection_kind': 'analysis', 'access': 'public',
             'n_datasets': 0, 'artefacts_count': 1, 'title': 'Atlas', 'owners': [], 'agreements': [],
             'visibilities': []}]
    namespace, _calls = _load({'/collections': {'collections': rows}})
    text = _run(namespace['list_collections']())
    assert ('MX0 (Mixed2020): datasets, internal, 2 dataset(s), 0 artefact(s), status private, public; agreements '
            'cellxgene, synapse; owners de_strooper, holstege, title') in text
    assert 'status private; agreements not stated; owners not stated, title' in text
    assert 'AT6 (Atlas2026): analysis, public, 0 dataset(s), 1 artefact(s), title' in text   # no datasets: no status


def test_mcp_get_collection_shows_the_status_mix():
    from tests.test_mcp_catalogue_tools import _load, _run
    group = {'group': 'Mixed2020', 'group_id': 'MX0', 'collection_kind': 'datasets', 'artefacts_count': 0,
             'owners': ['holstege'], 'agreements': ['cellxgene'], 'visibilities': ['public'],
             'datasets': [{'db_id': 'MX0/pub', 'title': 'Public part'}]}
    namespace, _calls = _load({'/groups/MX0': group, '/databases/MX0/pub/papers': {'papers': []}})
    text = _run(namespace['get_collection']('MX0'))
    assert 'status public; agreements cellxgene; owners holstege (over the datasets you see)' in text
    group.update(owners=None, agreements=None, visibilities=None)
    assert 'status ' not in _run(namespace['get_collection']('MX0'))       # an older server: no line


def test_mcp_catalog_stats_shows_the_admin_status_block():
    from tests.test_mcp_search import STATS, _load, _run
    status = {'visibility': {'private': 2, 'public': 1}, 'agreement': {'synapse': 2, 'none': 1},
              'agreement_class': {'restricted': 2, 'none': 1}, 'owner': {'de_strooper': 3},
              'findings': {'public_restricted': 1}, 'public_restricted': ['G1/pub']}
    namespace, _calls = _load({'/stats': {**STATS, 'dataset_status': status}})
    text = _run(namespace['catalog_stats']())
    assert 'Dataset status (admins): visibility private 2, public 1; agreement class restricted 2, none 1' in text
    assert 'Curation findings: public_restricted 1' in text and 'correct the agreement): G1/pub' in text
    plain, _calls = _load({'/stats': STATS})
    assert 'Dataset status' not in _run(plain['catalog_stats']())          # not an admin: nothing
    clean, _calls = _load({'/stats': {**STATS, 'dataset_status': {'visibility': {'public': 1}, 'findings': {}}}})
    text = _run(clean['catalog_stats']())
    assert 'agreements none; owners none' in text and 'Curation findings: none' in text
    assert 'Public under a restricted agreement' not in text


# ── ant-stack check ──────────────────────────────────────────────────────────

def test_stack_check_refuses_a_malformed_status_config(tmp_path, ant_stack):  # noqa: F811
    """Regression: a list for dataset_agreements was swallowed as 'could not read the store' and passed check."""
    site = _store_site(tmp_path, ant_stack, {'mode': 'authelia'},
                       anthive={'dataset_agreements': ['synapse'], 'dataset_owners': 'a,b'})
    problems = ant_stack._check_dataset_status(site)
    assert _ids(problems) == {'dataset_status_config': 'site'}
    assert 'dataset_agreements must be a mapping' in problems[0] and 'site.yaml' in problems[0]
    site['anthive'] = {'dataset_owners': {'x': 1}}
    assert 'dataset_owners must be a list' in ant_stack._check_dataset_status(site)[0]
    site['anthive'] = {'dataset_internal_agreements': {'vib': 1}}
    problems = ant_stack._check_dataset_status(site)
    assert _ids(problems) == {'dataset_status_config': 'site'} and 'dataset_internal_agreements' in problems[0]
    site['anthive'] = {'dataset_internal_agreements': 'vib, kuleuven'}             # a comma separated string is fine
    assert ant_stack.dataset_status_config_problems(site) == []
    site['anthive'] = {}
    assert ant_stack.dataset_status_config_problems(site) == []


def test_stack_check_falls_back_to_advice_when_the_store_cannot_be_walked(tmp_path, ant_stack, monkeypatch):  # noqa: F811
    site = _store_site(tmp_path, ant_stack, {'mode': 'basic'})

    def broken(store, site_arg):
        raise OSError('permission denied')
    monkeypatch.setattr(ant_stack, '_restricted_datasets', broken)
    assert _ids(ant_stack._check_dataset_status(site)) == {'restricted_data_unchecked': 'advice'}
    site['_h5adstore'] = None
    assert _ids(ant_stack._check_dataset_status(site)) == {'restricted_data_unchecked': 'advice'}
    site['auth']['mode'] = 'authelia'
    site['auth']['internal_requires_auth'] = False
    text = ant_stack._check_dataset_status(site)[0]
    assert 'auth.internal_requires_auth false' in text


def test_stack_problems_name_at_most_five_datasets(tmp_path, ant_stack):  # noqa: F811
    site = _store_site(tmp_path, ant_stack, {'mode': 'basic'})
    names = [f'G/{index}' for index in range(7)]
    problems = ant_stack.restricted_data_problems(site, names, names)
    assert _ids(problems) == {'restricted_data_public': 'site', 'restricted_data_shared_logins': 'advice'}
    assert 'G/4 and 2 more' in problems[0] and 'G/5' not in problems[0]
    site['auth'] = {'mode': 'none', 'internal_requires_auth': False}
    anonymous = ant_stack.restricted_data_problems(site, names, [])
    assert _ids(anonymous) == {'restricted_data_anonymous': 'site'} and 'nobody logs in' in anonymous[0]


def test_stack_skips_hidden_folders_and_unreadable_sidecars(tmp_path, ant_stack, monkeypatch):  # noqa: F811
    site = _store_site(tmp_path, ant_stack, {'mode': 'authelia'})
    import mus
    real = mus.resolve_annotation

    def flaky(path, root=None):
        if path.stem == 'syn':
            raise ValueError('broken sidecar')
        return real(path, root=root)
    monkeypatch.setattr(mus, 'resolve_annotation', flaky)
    assert ant_stack._restricted_datasets(site['_h5adstore'], site) == (['G1/pubsyn'], ['G1/pubsyn'])


def test_only_caddy_publishes_a_port(tmp_path):
    """The api, web and mcp containers trust Remote-User / Remote-Groups from their compose network; no host port
    may reach them directly. Caddy, which strips client-sent identity headers, is the only published service."""
    import yaml
    base = yaml.safe_load((REPO_ROOT / 'docker' / 'compose.yaml').read_text())
    assert [name for name, service in base['services'].items() if 'ports' in service] == []
    from tests.test_ant_stack_hardening import _deposit_site
    from tests.test_ant_stack_hardening import ant_stack as hardening_stack  # noqa: F401
    loader = importlib.machinery.SourceFileLoader('ant_stack_ports', str(REPO_ROOT / 'bin' / 'ops' / 'ant-stack'))
    spec = importlib.util.spec_from_loader('ant_stack_ports', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    site = _deposit_site(module, tmp_path)
    stack = module.render(site, quiet=True)
    rendered = yaml.safe_load((stack / 'compose.site.yaml').read_text())['services']
    published = {name: service['ports'] for name, service in rendered.items() if service.get('ports')}
    assert set(published) == {'caddy'}
    assert all(port.startswith(('127.0.0.1:', f"{site['ports']['bind']}:")) for port in published['caddy'])
    tools = (stack / 'caddy' / 'tools.caddy').read_text()
    for header in ('Remote-User', 'Remote-Groups', 'X-Anthive-Anonymous'):
        assert f'request_header -{header}' in tools


# ── bin/meta/ant-status-backfill ─────────────────────────────────────────────

@pytest.fixture(scope='module')
def backfill():
    loader = importlib.machinery.SourceFileLoader('ant_status_backfill',
                                                  str(REPO_ROOT / 'bin' / 'meta' / 'ant-status-backfill'))
    spec = importlib.util.spec_from_loader('ant_status_backfill', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _backfill_store(root: Path) -> Path:
    datasets = {
        ('Inhouse2024', 'IH4', 'priv'): 'source=internal\naccess=internal\ncontributor=Mark Fiers\n',
        ('Inhouse2024', 'IH4', 'pub'): 'source=internal\naccess=public\ncontributor=Somebody Else\n',
        ('Mathys2023', 'MA3', 'cells'): 'source=external\naccess=internal\n',
        ('Cxg2022', 'CX2', 'cells'): 'source=CellxGene\naccess=public\naccession=cellxgene:abc\n',
        ('Geo2021', 'GE1', 'cells'): 'source=external\naccess=public\naccession=GSE12345\n',
        ('Odd2020', 'OD0', 'cells'): 'source=public\n',
        ('Voet2025', 'VO5', 'cells'): 'source=internal\naccess=internal\n',
        ('Gazestani2023', 'GA3', 'cells'): 'source=external\naccess=public\n',
    }
    for (folder, group_id, stem), sidecar in datasets.items():
        group = root / folder
        group.mkdir(parents=True, exist_ok=True)
        (group / 'index.md').write_text(f'---\ngroup: {folder}\ngroup_id: {group_id}\nlast_author: Smith\n---\n')
        (group / f'{stem}.md').write_text(f'---\ntitle: {stem}\nversion: 1.0.0\n---\n\nBody.\n')
        (group / f'{stem}.h5ad.mus').write_text(sidecar)
    return root


def test_backfill_draft_rules(tmp_path, backfill):
    import h5adstore
    store = _backfill_store(tmp_path / 'store')
    entries = {entry.db_id.split('/')[0]: entry for entry in h5adstore.iter_catalog_entries(store, include_inactive=True)
               if entry.stem != 'pub'}
    rows = {group: backfill.draft_row(entry, store) for group, entry in entries.items()}
    assert (rows['IH4']['agreement'], rows['IH4']['owner']) == ('vib', 'de_strooper')
    assert (rows['MA3']['agreement'], rows['MA3']['owner']) == ('synapse', 'de_strooper')
    assert rows['CX2']['agreement'] == 'cellxgene' and rows['CX2']['set_source'] == 'external'
    assert rows['GE1']['agreement'] == 'open' and 'GSE12345' in rows['GE1']['evidence']
    assert rows['OD0']['set_access'] == 'internal' and rows['OD0']['agreement'] == '?'
    assert (rows['VO5']['agreement'], rows['VO5']['owner']) == ('kuleuven', 'voet')
    assert rows['GA3']['agreement'] == '?'
    public = next(entry for entry in h5adstore.iter_catalog_entries(store) if entry.stem == 'pub')
    row = backfill.draft_row(public, store)
    assert (row['agreement'], row['owner']) == ('open', '?')                 # unknown contributor: never guessed


def test_backfill_apply_writes_sidecar_caveat_and_version(tmp_path, backfill):
    import h5adstore
    import mus
    store = _backfill_store(tmp_path / 'store')
    entry = next(e for e in h5adstore.iter_catalog_entries(store) if e.db_id.startswith('MA3/'))
    row = {'set_access': '', 'set_source': '', 'agreement': 'synapse', 'owner': '?', 'evidence': 'ROSMAP'}
    changes = backfill.apply_row(row, entry, store, '2026-12-19', write=False)
    assert changes == ['agreement (unset) -> synapse'] and 'agreement' not in entry.md_path.with_suffix(
        '.h5ad.mus').read_text()                                              # dry run: nothing written
    assert backfill.apply_row(row, entry, store, '2026-12-19', write=True) == changes
    assert mus.resolve_annotation(entry.h5ad_path, root=store)['agreement'] == 'synapse'
    md = entry.md_path.read_text()
    assert 'Dataset status set 2026-12-18 (agreement synapse)' in md and 'version: 1.0.1' in md
    assert backfill.apply_row(row, entry, store, '2026-12-19', write=True) == []   # applied once only
    with pytest.raises(ValueError, match='appears 2 times'):
        backfill.set_sidecar_keys('owner=a\nowner=b\n', {'owner': 'c'})
    assert backfill.set_sidecar_keys('owner=a\n', {'owner': 'c', 'agreement': 'vib'}) == 'owner=c\nagreement=vib\n'
    assert backfill._text(['a', 'b']) == 'a, b' and backfill._text(None) == ''
    assert backfill._front(tmp_path / 'missing.md') == {}
    nested = tmp_path / 'nested.md'
    nested.write_text('---\ntitle: T\nauthors:\n  - A\n---\n')
    assert backfill._front(nested) == {'title': 'T', 'authors': ''}       # list items are not top-level keys


def test_backfill_refuses_a_write_the_cascade_does_not_show(tmp_path, backfill, monkeypatch):
    """After writing, the resolved annotation must carry the new values (a group .env could override them)."""
    import h5adstore
    store = _backfill_store(tmp_path / 'store')
    entry = next(e for e in h5adstore.iter_catalog_entries(store) if e.db_id.startswith('MA3/'))
    row = {'set_access': '', 'set_source': '', 'agreement': 'synapse', 'owner': '?', 'evidence': ''}
    monkeypatch.setattr(backfill.mus, 'resolve_annotation', lambda *args, **kwargs: {'agreement': 'vib'})
    with pytest.raises(SystemExit, match="verification failed, resolved {'agreement': 'vib'}"):
        backfill.apply_row(row, entry, store, '2026-12-19', write=True)


def test_backfill_main_draft_then_dry_run(tmp_path, backfill, monkeypatch, capsys):
    store = _backfill_store(tmp_path / 'store')
    table = tmp_path / 'draft.tsv'
    monkeypatch.setattr('sys.argv', ['ant-status-backfill', 'draft', str(table), '--store', str(store)])
    assert backfill.main() == 0
    lines = table.read_text().splitlines()
    assert lines[0].split('\t') == backfill.FIELDS and len(lines) == 9
    table.write_text(table.read_text() + 'ZZ9/gone\tx\t\t\t\t\tvib\tvoet\tnone\n'
                     + 'VO5/CEL\tx\t\t\t\t\t?\t?\tnothing decided\n')     # no usable value: no line, no count
    monkeypatch.setattr('sys.argv', ['ant-status-backfill', 'apply', str(table), '--store', str(store)])
    assert backfill.main() == 0
    out = capsys.readouterr().out
    assert 'ZZ9/gone: not in the store, skipped' in out and 'would change (dry run' in out
    assert 'VO5/CEL: not in the store' not in out and out.count('VO5/CEL: ') == 1, out
    assert 'agreement' not in (store / 'Mathys2023' / 'cells.h5ad.mus').read_text()

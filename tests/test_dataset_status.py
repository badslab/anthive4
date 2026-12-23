"""Dataset status: visibility, agreement, owner (doc/DESIGN_dataset_status.md).

Covers lib/dataset_status.py and the config helpers, the ant-serve fields, filters, collection mix, admin counts
and startup log (lifted out of the script by tests/test_api_access.py's harness), the MCP status line and filters,
ant-stack check, the deposit vocabulary and sidecar check, the ingest check ``access.agreement`` and the guarded
sidecar keys. Nothing here reads the real store.
"""
from __future__ import annotations

import ast
import asyncio
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

import config
import dataset_status as ds
import ingest_md_fill as md_fill
import mus

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _no_env_lists(monkeypatch):
    monkeypatch.delenv('ANTHIVE_DATASET_AGREEMENTS', raising=False)
    monkeypatch.delenv('ANTHIVE_DATASET_OWNERS', raising=False)
    monkeypatch.delenv('ANTHIVE_DATASET_INTERNAL_AGREEMENTS', raising=False)


# ── config ───────────────────────────────────────────────────────────────────

def test_defaults_match_anthive_default_yaml():
    defaults = yaml.safe_load((REPO_ROOT / 'anthive.default.yaml').read_text())
    assert defaults['dataset_agreements'] == config.DEFAULT_DATASET_AGREEMENTS
    assert defaults['dataset_owners'] == list(config.DEFAULT_DATASET_OWNERS)
    assert config.DEFAULT_DATASET_AGREEMENTS == {
        'open': 'open', 'cellxgene': 'open', 'synapse': 'restricted', 'vib': 'restricted',
        'kuleuven': 'restricted', 'mta': 'restricted'}
    assert list(config.DEFAULT_DATASET_OWNERS) == ['de_strooper', 'holstege', 'switch', 'verstreken', 'de_wit', 'voet']


def test_a_site_list_replaces_the_default_and_env_wins(monkeypatch):
    assert config.get_dataset_agreements({}) == config.DEFAULT_DATASET_AGREEMENTS
    assert config.get_dataset_agreements({'dataset_agreements': {'ukdri': 'restricted'}}) == {'ukdri': 'restricted'}
    assert config.get_dataset_owners({'dataset_owners': ['smith_lab']}) == ['smith_lab']
    monkeypatch.setenv('ANTHIVE_DATASET_AGREEMENTS', 'open=open, synapse:restricted')
    monkeypatch.setenv('ANTHIVE_DATASET_OWNERS', 'a, b')
    assert config.get_dataset_agreements({'dataset_agreements': {'x': 'open'}}) == {'open': 'open',
                                                                                     'synapse': 'restricted'}
    assert config.get_dataset_owners({}) == ['a', 'b']


def test_bad_config_types_are_errors():
    with pytest.raises(config.ConfigError):
        config.get_dataset_agreements({'dataset_agreements': ['open']})
    with pytest.raises(config.ConfigError):
        config.get_dataset_owners({'dataset_owners': {'a': 1}})


def test_known_lists_are_normalised_and_fail_closed():
    agreements = ds.known_agreements({'dataset_agreements': {'Open Data': 'OPEN', 'UK-DRI': 'shared', 'x': None}})
    assert agreements == {'open_data': 'open', 'uk_dri': 'restricted', 'x': 'restricted'}
    assert ds.known_owners({'dataset_owners': ['De Strooper', 'de-strooper', 'Holstege']}) == ['de_strooper', 'holstege']


# ── status and findings ──────────────────────────────────────────────────────

@pytest.mark.parametrize('raw, expected', [
    ('Synapse', 'synapse'), ('  De Jager ', 'de_jager'), ('de-wit', 'de_wit'), ('a - b', 'a_b'), ('', None),
    (None, None), (['VIB'], 'vib'), (['vib', 'mta'], 'vib,mta'),
])
def test_normalise(raw, expected):
    assert ds.normalise(raw) == expected


def test_status_summary():
    status = ds.status_summary({'access': 'internal', 'agreement': 'Synapse', 'agreement_ref': ' syn123 ',
                                'owner': 'De Strooper'}, cfg={})
    assert status == {'visibility': 'private', 'access_tier': 'private', 'agreement': 'synapse',
                      'agreement_class': 'restricted', 'agreement_ref': 'syn123', 'owner': 'de_strooper'}
    assert ds.status_summary({'access': 'public', 'agreement': 'cellxgene'}, cfg={})['agreement_class'] == 'open'
    assert ds.status_summary({'agreement': 'kuleuven'}, cfg={})['agreement_class'] == 'restricted'
    assert ds.status_summary({'agreement': 'something_else'}, cfg={})['agreement_class'] == 'restricted'
    none = ds.status_summary({}, cfg={})
    assert none == {'visibility': 'private', 'access_tier': 'private', 'agreement': None, 'agreement_class': None,
                    'agreement_ref': None, 'owner': None}


# ── access tier ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize('annotation, tier', [
    # access public is Public whatever the agreement (public_restricted is a finding, not a tier)
    ({'access': 'public', 'agreement': 'cellxgene'}, 'public'),
    ({'access': 'public', 'agreement': 'open'}, 'public'),
    ({'access': 'public', 'agreement': 'synapse'}, 'public'),
    ({'access': 'public'}, 'public'),
    # private + in-house agreement: Internal
    ({'access': 'internal', 'agreement': 'vib'}, 'internal'),
    ({'access': 'internal', 'agreement': 'KU Leuven'}, 'private'),       # normalises to ku_leuven: not listed
    ({'access': 'internal', 'agreement': 'kuleuven'}, 'internal'),
    ({'access': 'internal', 'agreement': 'VIB'}, 'internal'),
    # private + open class: Internal
    ({'access': 'internal', 'agreement': 'open'}, 'internal'),
    ({'access': 'internal', 'agreement': 'cellxgene'}, 'internal'),
    # private + restricted third-party, unlisted or missing: Private
    ({'access': 'internal', 'agreement': 'synapse'}, 'private'),
    ({'access': 'internal', 'agreement': 'mta'}, 'private'),
    ({'access': 'internal', 'agreement': 'ukdri'}, 'private'),
    ({'access': 'internal'}, 'private'),
    ({}, 'private'),
    ({'agreement': ['vib', 'mta']}, 'private'),                           # several agreements: not in-house
])
def test_access_tier_rule(annotation, tier):
    agreements = ds.known_agreements({})
    internal = ds.known_internal_agreements({})
    assert ds.access_tier(annotation, agreements, internal) == tier
    assert ds.status_summary(annotation, cfg={})['access_tier'] == tier


def test_access_tier_follows_the_site_lists(monkeypatch):
    cfg = {'dataset_agreements': {'ukdri': 'restricted', 'synapse': 'restricted', 'vib': 'restricted'},
           'dataset_internal_agreements': ['UK-DRI']}
    assert ds.known_internal_agreements(cfg) == frozenset({'uk_dri'})
    assert ds.status_summary({'agreement': 'uk dri'}, cfg=cfg)['access_tier'] == 'internal'
    assert ds.status_summary({'agreement': 'vib'}, cfg=cfg)['access_tier'] == 'private'   # list replaces default
    assert ds.status_summary({'agreement': 'vib'}, cfg={'dataset_internal_agreements': []})['access_tier'] == 'private'
    monkeypatch.setenv('ANTHIVE_DATASET_INTERNAL_AGREEMENTS', 'synapse')
    assert ds.status_summary({'agreement': 'synapse'}, cfg=cfg)['access_tier'] == 'internal'
    assert ds.ACCESS_TIERS == ('public', 'internal', 'private')


def test_internal_agreements_config():
    defaults = yaml.safe_load((REPO_ROOT / 'anthive.default.yaml').read_text())
    assert defaults['dataset_internal_agreements'] == list(config.DEFAULT_DATASET_INTERNAL_AGREEMENTS)
    assert list(config.DEFAULT_DATASET_INTERNAL_AGREEMENTS) == ['vib', 'kuleuven']
    assert config.get_dataset_internal_agreements({}) == ['vib', 'kuleuven']
    assert config.get_dataset_internal_agreements({'dataset_internal_agreements': 'a, b'}) == ['a', 'b']
    with pytest.raises(config.ConfigError):
        config.get_dataset_internal_agreements({'dataset_internal_agreements': {'vib': True}})
    assert 'dataset_internal_agreements' in (REPO_ROOT / 'site.example.yaml').read_text()
    assert 'dataset_internal_agreements' in (REPO_ROOT / 'doc' / 'DEPLOY_CONTAINERS.md').read_text()
    assert 'dataset_internal_agreements' in (REPO_ROOT / 'doc' / 'DESIGN_dataset_status.md').read_text()


def _codes(annotation: Dict[str, Any]) -> List[str]:
    return [item['code'] for item in ds.findings(annotation, cfg={})]


def test_findings_rule_table():
    clean = {'access': 'internal', 'agreement': 'vib', 'owner': 'de_strooper', 'data_use': 'controlled'}
    assert _codes(clean) == []
    assert _codes({**clean, 'access': 'public'}) == ['public_restricted']
    assert _codes({**clean, 'access': 'public', 'agreement': 'ukdri'}) == ['public_restricted', 'agreement_not_listed']
    assert _codes({'access': 'public', 'owner': 'holstege'}) == ['agreement_missing']   # no stated agreement: no error
    assert _codes({**clean, 'owner': None}) == ['owner_missing']
    assert _codes({**clean, 'owner': 'de_jager'}) == ['owner_not_listed']
    assert _codes({**clean, 'agreement': 'open', 'data_use': 'open'}) == ['open_without_license']
    assert _codes({**clean, 'agreement': 'open', 'license': 'CC-BY-4.0', 'data_use': 'open'}) == []
    assert _codes({**clean, 'data_use': 'open'}) == ['data_use_mismatch']
    assert _codes({**clean, 'agreement': 'cellxgene', 'license': 'CC-BY-4.0'}) == ['data_use_mismatch']
    found = ds.findings({**clean, 'access': 'public', 'owner': None}, cfg={})
    assert [item['level'] for item in found] == ['error', 'warning']
    assert set(ds.FINDING_LEVELS) == {'public_restricted', 'agreement_missing', 'agreement_not_listed',
                                      'owner_missing', 'owner_not_listed', 'open_without_license',
                                      'data_use_mismatch'}


def test_exposure():
    statuses = {'A/1': {'agreement_class': 'restricted', 'visibility': 'private'},
                'A/2': {'agreement_class': 'restricted', 'visibility': 'public'},
                'A/3': {'agreement_class': 'open', 'visibility': 'public'}, 'A/4': {}}
    signed_in = ds.exposure(statuses, 'authelia', True)
    assert signed_in == {'restricted': ['A/1', 'A/2'], 'public_restricted': ['A/2'], 'site_warning': None}
    assert 'public website' in ds.exposure(statuses, 'none', True)['site_warning']
    assert 'without a login' in ds.exposure(statuses, 'authelia', False)['site_warning']
    assert ds.exposure({'A/3': statuses['A/3']}, 'none', False)['site_warning'] is None


def test_filters_and_counts():
    assert ds.parse_filter(None) is None and ds.parse_filter(' , ') is None
    assert ds.parse_filter('De Strooper,holstege') == frozenset({'de_strooper', 'holstege'})
    row = {'owner': 'de_strooper', 'agreement': 'vib', 'visibility': 'private'}
    assert ds.matches(row, owner=frozenset({'de_strooper'}), agreement=frozenset({'vib', 'mta'}))
    assert not ds.matches(row, visibility_filter=frozenset({'public'}))
    assert ds.matches({}, owner=frozenset({'none'}))
    assert ds.filter_problem(frozenset({'internal'})) and ds.filter_problem(frozenset({'public'})) is None
    assert ds.tier_filter_problem(frozenset({'internal', 'private', 'public'})) is None
    assert 'restricted' in ds.tier_filter_problem(frozenset({'restricted', 'public'}))
    row_with_tier = {**row, 'access_tier': 'internal'}
    assert ds.matches(row_with_tier, tier=frozenset({'internal', 'public'}))
    assert not ds.matches(row_with_tier, tier=frozenset({'private'}))
    counts = ds.counts([row_with_tier, {'visibility': 'public', 'access_tier': 'public'}])
    assert counts['owner'] == {'de_strooper': 1, 'none': 1} and counts['visibility'] == {'private': 1, 'public': 1}
    assert counts['access_tier'] == {'internal': 1, 'public': 1}


def test_deposit_holds_and_mus_forms():
    assert ds.deposit_holds({}) == [('agreement_unknown', 'no agreement= in the sidecar'),
                                    ('owner_unknown', 'no owner= in the sidecar')]
    assert ds.deposit_holds({'agreement': 'vib', 'owner': 'switch'}) == []
    from ingest_check import HELD_AGREEMENT, HELD_OWNER, HELD_REASONS
    assert (HELD_AGREEMENT, HELD_OWNER) == ('agreement_unknown', 'owner_unknown')
    assert {HELD_AGREEMENT, HELD_OWNER} <= set(HELD_REASONS)
    for key in ds.STATUS_KEYS:
        assert mus.FIELD_FORMS[key]['form']
    snapshot = yaml.safe_load((REPO_ROOT / 'lib' / '_mus_vocab.yaml').read_text())
    for key in ds.STATUS_KEYS:      # anthive checks these itself (deposit holds); never a mus soft warning
        assert key not in snapshot['soft'] and key not in snapshot['vocabulary']


# ── ant-serve ────────────────────────────────────────────────────────────────

STATUS = {
    'G1/pub': {'access': 'public', 'agreement': 'cellxgene', 'agreement_class': 'open', 'owner': 'holstege',
               'visibility': 'public', 'license': 'CC-BY-4.0', 'access_tier': 'public'},
    'G1/int': {'access': 'internal', 'agreement': 'synapse', 'agreement_class': 'restricted',
               'owner': 'de_strooper', 'visibility': 'private', 'agreement_ref': 'syn3388564',
               'access_tier': 'private'},
    'G2/none': {'visibility': 'private', 'agreement': None, 'agreement_class': None, 'owner': None,
                'access_tier': 'private'},
}


@pytest.fixture
def serve(tmp_path):
    from tests.test_api_access import _serve

    def make(**kwargs):
        client = _serve(tmp_path, **kwargs)
        registry = client.namespace['registry']
        for db_id, fields in STATUS.items():
            registry.metadata_cache[db_id].update(fields)
        return client
    return make


def test_databases_carry_the_fields_and_filter(serve):
    from tests.test_api_access import USER
    client = serve()
    rows = {row['id']: row for row in client.get('/databases', headers=USER).json()['databases']}
    assert rows['G1/int']['agreement_ref'] == 'syn3388564' and rows['G1/int']['agreement_class'] == 'restricted'
    assert rows['G2/none']['owner'] is None

    def ids(**params):
        return sorted(row['id'] for row in client.get('/databases', params=params, headers=USER).json()['databases'])

    assert ids(owner='De Strooper') == ['G1/int']
    assert ids(agreement='synapse,cellxgene') == ['G1/int', 'G1/pub']
    assert ids(visibility='private') == ['G1/int', 'G2/none']
    assert ids(visibility='public', owner='de_strooper') == []
    assert ids(owner='none') == ['G2/none']
    assert client.get('/databases', params={'visibility': 'internal'}, headers=USER).status_code == 422
    info = client.get('/databases/G1/int/info', headers=USER).json()
    assert (info['visibility'], info['agreement'], info['owner']) == ('private', 'synapse', 'de_strooper')


def test_databases_carry_the_access_tier_and_filter_by_it(serve):
    from tests.test_api_access import USER
    client = serve()
    registry = client.namespace['registry']
    registry.metadata_cache['G2/none'].update(agreement='vib', agreement_class='restricted', owner='switch',
                                              access_tier='internal')
    rows = {row['id']: row for row in client.get('/databases', headers=USER).json()['databases']}
    assert {db_id: row['access_tier'] for db_id, row in rows.items()} == {
        'G1/pub': 'public', 'G1/int': 'private', 'G2/none': 'internal'}

    def ids(**params):
        return sorted(row['id'] for row in client.get('/databases', params=params, headers=USER).json()['databases'])

    assert ids(access_tier='internal') == ['G2/none']
    assert ids(access_tier='Private, public') == ['G1/int', 'G1/pub']
    assert ids(access_tier='internal,private', owner='de_strooper') == ['G1/int']
    for bad in ('restricted', 'internal,secret', 'none'):
        response = client.get('/databases', params={'access_tier': bad}, headers=USER)
        assert response.status_code == 422 and 'access_tier' in response.text
    info = client.get('/databases/G2/none/info', headers=USER).json()
    assert info['access_tier'] == 'internal'
    groups = client.get('/groups/G1', headers=USER).json()
    assert groups['access_tiers'] == ['private', 'public']
    assert client.get('/groups/G1').json()['access_tiers'] == ['public']        # anonymous: only what it sees
    assert client.get('/databases', params={'access_tier': 'private'}).json()['databases'] == []


def test_gene_stats_all_takes_the_access_tier_filter():
    source = (REPO_ROOT / 'bin' / 'api' / 'ant-serve').read_text()
    start = source.index('async def get_gene_stats_all(')
    body = source[start:source.index('\n@app.', start)]
    assert "access_tier: Optional[str] = Query(None, description=_STATUS_FILTER_DESC['access_tier'])" in body
    assert '_status_filters(owner, agreement, visibility, access_tier)' in body
    assert "'access_tier': sorted(tier_f) if tier_f else None" in body


def test_status_filters_reject_an_unknown_tier(serve):
    client = serve()
    status_filters = client.namespace['_status_filters']
    assert status_filters(None, None, None, 'Internal') == (None, None, None, frozenset({'internal'}))
    with pytest.raises(client.namespace['HTTPException']) as raised:
        status_filters(None, None, None, 'open')
    assert raised.value.status_code == 422


def test_anonymous_filters_never_reveal_hidden_datasets(serve):
    client = serve()
    rows = client.get('/databases', params={'agreement': 'synapse'}).json()['databases']
    assert rows == []                                            # G1/int is internal: hidden, also when filtered


def test_collections_carry_the_status_mix(serve):
    from tests.test_api_access import USER
    client = serve()
    groups = client.get('/groups/G1', headers=USER).json()
    assert groups['owners'] == ['de_strooper', 'holstege'] and groups['agreements'] == ['cellxgene', 'synapse']
    assert groups['visibilities'] == ['private', 'public']
    anonymous = client.get('/groups/G1').json()
    assert anonymous['owners'] == ['holstege'] and anonymous['visibilities'] == ['public']


def test_stats_show_the_status_counts_to_admins_only(serve):
    from tests.test_api_access import ADMIN, USER
    client = serve()
    assert 'dataset_status' not in client.get('/stats', headers=USER).json()
    counts = client.get('/stats', headers=ADMIN).json()['dataset_status']
    assert counts['agreement_class'] == {'none': 1, 'open': 1, 'restricted': 1}
    assert counts['access_tier'] == {'private': 2, 'public': 1}
    assert counts['findings']['agreement_missing'] == 1 and counts['public_restricted'] == []


@pytest.mark.parametrize('auth_mode, requires_auth, warns', [('authelia', True, False), ('none', True, True),
                                                            ('authelia', False, True)])
def test_scan_logs_restricted_data_visible_without_login(serve, caplog, auth_mode, requires_auth, warns):
    client = serve(auth_mode=auth_mode, requires_auth=requires_auth)
    registry = client.namespace['registry']
    cache = {db_id: dict(meta) for db_id, meta in STATUS.items()}
    cache['G1/pub']['agreement'] = 'mta'                     # public and restricted: an error on every site
    cache['G1/pub']['agreement_class'] = 'open'              # a stale class from the cache is recomputed
    with caplog.at_level(logging.WARNING):
        registry._apply_dataset_status(cache)
    assert cache['G1/pub']['agreement_class'] == 'restricted'
    assert cache['G1/pub']['access_tier'] == 'public'                    # access public: Public, and an error
    assert cache['G1/int']['access_tier'] == 'private'
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and 'G1/pub' in errors[0]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert bool(warnings) is warns
    cache['G1/int'].update(agreement='vib', access_tier='private')       # a stale tier is recomputed too
    registry._apply_dataset_status(cache)
    assert cache['G1/int']['access_tier'] == 'internal' and cache['G2/none']['access_tier'] == 'private'


def test_cache_version_bumped_and_metadata_keys_present():
    source = (REPO_ROOT / 'bin' / 'api' / 'ant-serve').read_text()
    assert '_METADATA_CACHE_VERSION = 13' in source
    assert "**dataset_status_lib.status_summary(ann, agreements=_dataset_status_lists()[0]," in source
    assert "internal_agreements=_dataset_internal_agreements())" in source


# ── MCP ──────────────────────────────────────────────────────────────────────

MCP_PATH = REPO_ROOT / 'bin' / 'api' / 'ant-mcp'


def _mcp_search(calls: List[Dict[str, Any]], databases: List[Dict[str, Any]]):
    tree = ast.parse(MCP_PATH.read_text())
    helpers = [n for n in tree.body if (isinstance(n, ast.FunctionDef)
                                        and n.name in ('_count_text', '_reanalysis_mark', '_lineage_line', '_availability_line',
                                                       '_status_line'))
               or (isinstance(n, ast.Assign) and any(getattr(t, 'id', None) == '_TIER_MEANINGS' for t in n.targets))]
    main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'main')
    tool = next(n for n in ast.walk(main) if isinstance(n, ast.AsyncFunctionDef) and n.name == 'search_datasets')
    tool.decorator_list = []

    async def fake_get(path: str, **params):
        calls.append({'path': path, **params})
        return {'databases': databases}

    namespace: Dict[str, Any] = {'Optional': Optional, 'List': List, 'Dict': Dict, 'Any': Any, 'json': json,
                                 '_get': fake_get}
    exec(compile(ast.fix_missing_locations(ast.Module(body=helpers + [tool], type_ignores=[])), str(MCP_PATH), 'exec'),
         namespace)
    return namespace


def test_mcp_status_line_and_filters_pass_through():
    calls: List[Dict[str, Any]] = []
    namespace = _mcp_search(calls, [{'id': 'G1/int', 'title': 'x', **STATUS['G1/int']}])
    reply = asyncio.run(namespace['search_datasets'](owner='de_strooper', visibility='private',
                                                     access_tier='private'))
    assert calls == [{'path': '/databases', 'owner': 'de_strooper', 'agreement': None, 'visibility': 'private',
                      'access_tier': 'private'}]
    assert ('status:     private (third-party data under an agreement or of unknown terms; check the agreement '
            'before sharing results outside this site); PI de_strooper; agreement synapse (restricted, syn3388564)'
            in reply)
    line = namespace['_status_line']
    # tier and PI come first; an API without access_tier falls back to public / private (never internal)
    assert line({'access': 'public'}) == 'public (open to anyone); PI not stated; agreement not stated'
    assert line({'visibility': 'private', 'agreement': 'vib'}).startswith('private (')
    assert line({'access_tier': 'internal', 'owner': 'switch', 'agreement': 'vib',
                 'agreement_class': 'restricted'}) == (
        "internal (the lab's own or openly licensed data, kept to this site's users); PI switch; "
        "agreement vib (restricted)")
    assert 'Status:        {_status_line(data)}' in MCP_PATH.read_text()


# ── ant-stack check ──────────────────────────────────────────────────────────

@pytest.fixture(scope='module')
def ant_stack():
    pytest.importorskip('bcrypt')
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader('ant_stack_status', str(REPO_ROOT / 'bin' / 'ops' / 'ant-stack'))
    spec = importlib.util.spec_from_loader('ant_stack_status', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _store_site(tmp_path, ant_stack, auth, anthive=None):
    store = tmp_path / 'store'
    for stem, sidecar in (('syn', 'access=internal\nagreement=synapse\n'),
                          ('pubsyn', 'access=public\nagreement=Synapse\n'),
                          ('cxg', 'access=public\nagreement=cellxgene\n'), ('bare', None)):
        (store / 'G1').mkdir(parents=True, exist_ok=True)
        (store / 'G1' / f'{stem}.md').write_text('---\nid: x\n---\n')
        if sidecar:
            (store / 'G1' / f'{stem}.h5ad.mus').write_text(sidecar)
    doc = {'site': {'name': 'unit', 'public_url': 'https://anthive.example.org:8443'},
           'data': {'h5adstore': str(store)}, 'state_dir': str(tmp_path / 'state'), 'auth': auth,
           'anthive': anthive or {}}
    path = tmp_path / 'site.yaml'
    path.write_text(yaml.safe_dump(doc))
    return ant_stack.load_site(path)


def _ids(problems) -> Dict[str, str]:
    return {problem.id: problem.scope for problem in problems}


def test_stack_reads_the_store_with_the_sites_agreements(tmp_path, ant_stack):
    site = _store_site(tmp_path, ant_stack, {'mode': 'authelia'})
    assert ant_stack._restricted_datasets(site['_h5adstore'], site) == (['G1/pubsyn', 'G1/syn'], ['G1/pubsyn'])
    site['anthive'] = {'dataset_agreements': {'synapse': 'open', 'cellxgene': 'open'}}
    assert ant_stack._restricted_datasets(site['_h5adstore'], site) == ([], [])


@pytest.mark.parametrize('auth, expected', [
    ({'mode': 'authelia'}, {'restricted_data_public': 'site'}),
    # auth.mode none keeps internal datasets hidden: advice, never a block on `up`.
    ({'mode': 'none'}, {'restricted_data_public': 'site', 'restricted_data_anonymous': 'advice'}),
    ({'mode': 'none', 'internal_requires_auth': False},
     {'restricted_data_public': 'site', 'restricted_data_anonymous': 'site'}),
    ({'mode': 'authelia', 'internal_requires_auth': False},
     {'restricted_data_public': 'site', 'restricted_data_anonymous': 'site'}),
    ({'mode': 'basic'}, {'restricted_data_public': 'site', 'restricted_data_shared_logins': 'advice'}),
])
def test_stack_check_problems(tmp_path, ant_stack, auth, expected):
    site = _store_site(tmp_path, ant_stack, auth)
    assert _ids(ant_stack._check_dataset_status(site)) == expected


def test_stack_check_without_restricted_data_or_store(tmp_path, ant_stack):
    site = _store_site(tmp_path, ant_stack, {'mode': 'none'})
    assert ant_stack.restricted_data_problems(site, [], []) == []
    assert _ids(ant_stack.restricted_data_problems(site, None, None)) == {'restricted_data_unchecked': 'advice'}
    site['auth']['mode'] = 'authelia'
    assert ant_stack.restricted_data_problems(site, None, None) == []
    assert 'dataset_agreements' in (REPO_ROOT / 'site.example.yaml').read_text()
    assert 'dataset_owners' in (REPO_ROOT / 'doc' / 'DEPLOY_CONTAINERS.md').read_text()


# ── deposits ─────────────────────────────────────────────────────────────────

def test_deposit_vocab_lists_the_status_values():
    import dataset_deposit
    status = dataset_deposit.dataset_status_for_vocab()
    assert status['agreements']['kuleuven'] == 'restricted' and status['agreements']['cellxgene'] == 'open'
    assert status['owners'] == ['de_strooper', 'holstege', 'switch', 'verstreken', 'de_wit', 'voet']
    assert set(status['forms']) == {'agreement', 'agreement_ref', 'owner'}


def test_deposit_sidecar_status_findings():
    import dataset_deposit
    check = dataset_deposit._sidecar_status_findings
    errors, warnings = check({'access': 'public', 'agreement': 'synapse', 'owner': 'holstege'})
    assert len(errors) == 1 and 'synapse' in errors[0] and warnings == []
    errors, warnings = check({'access': 'internal', 'agreement': 'ukdri', 'owner': 'de_jager'})
    assert errors == [] and len(warnings) == 2
    assert check({}) == ([], [])                                  # missing values are holds, said elsewhere
    assert check({'agreement': 'synapse'}) == ([], [])            # an update without access keeps the store's


def test_guarded_sidecar_keys_stop_an_update():
    assert {'agreement', 'agreement_ref', 'owner'} <= set(md_fill.GUARDED_SIDECAR_KEYS)
    merge = md_fill.merge_sidecar_store_wins('agreement=vib\nowner=switch\n',
                                             'agreement=synapse\nowner=switch\noverride_agreement=true\n')
    assert merge.guarded == [('agreement', 'vib', 'synapse')] and 'agreement=vib' in merge.text


# ── ant ingest-check ─────────────────────────────────────────────────────────

@pytest.fixture
def submission(tmp_path):
    from tests.ingest_helpers import Submission
    return Submission(tmp_path)


def _agreement_check(submission, mus_text):
    from ingest_check import checks_access
    submission.build(mus=mus_text)
    with submission.context() as ctx:
        return checks_access.access_agreement(ctx)


def test_ingest_check_agreement(submission):
    from tests.ingest_helpers import GOOD_MUS
    clean = _agreement_check(submission, GOOD_MUS)
    assert clean.status == 'pass' and clean.held == []
    missing = _agreement_check(submission, GOOD_MUS.replace('agreement=open\n', '').replace('owner=de_strooper\n', ''))
    assert missing.status == 'warn' and missing.held == ['agreement_unknown', 'owner_unknown']
    public = _agreement_check(submission, GOOD_MUS.replace('access=internal', 'access=public')
                              .replace('agreement=open', 'agreement=synapse').replace('data_use=open', 'data_use=controlled'))
    assert public.held == ['public_access'] and public.details['findings'] == ['public_restricted']
    unlisted = _agreement_check(submission, GOOD_MUS.replace('owner=de_strooper', 'owner=de_jager'))
    assert unlisted.status == 'warn' and unlisted.held == []

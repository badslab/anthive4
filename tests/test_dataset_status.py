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
    assert status == {'visibility': 'private', 'agreement': 'synapse', 'agreement_class': 'restricted',
                      'agreement_ref': 'syn123', 'owner': 'de_strooper'}
    assert ds.status_summary({'access': 'public', 'agreement': 'cellxgene'}, cfg={})['agreement_class'] == 'open'
    assert ds.status_summary({'agreement': 'kuleuven'}, cfg={})['agreement_class'] == 'restricted'
    assert ds.status_summary({'agreement': 'something_else'}, cfg={})['agreement_class'] == 'restricted'
    none = ds.status_summary({}, cfg={})
    assert none == {'visibility': 'private', 'agreement': None, 'agreement_class': None, 'agreement_ref': None,
                    'owner': None}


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
    counts = ds.counts([row, {'visibility': 'public'}])
    assert counts['owner'] == {'de_strooper': 1, 'none': 1} and counts['visibility'] == {'private': 1, 'public': 1}


def test_deposit_holds_and_mus_forms():
    assert ds.deposit_holds({}) == [('agreement_unknown', 'no agreement= in the sidecar'),
                                    ('owner_unknown', 'no owner= in the sidecar')]
    assert ds.deposit_holds({'agreement': 'vib', 'owner': 'switch'}) == []
    from ingest_check import HELD_AGREEMENT, HELD_OWNER, HELD_REASONS
    assert (HELD_AGREEMENT, HELD_OWNER) == ('agreement_unknown', 'owner_unknown')
    assert {HELD_AGREEMENT, HELD_OWNER} <= set(HELD_REASONS)
    for key in ds.STATUS_KEYS:
        assert mus.FIELD_FORMS[key]['form']
    assert 'agreement' not in (REPO_ROOT / 'lib' / '_mus_vocab.yaml').read_text()


# ── ant-serve ────────────────────────────────────────────────────────────────

STATUS = {
    'G1/pub': {'access': 'public', 'agreement': 'cellxgene', 'agreement_class': 'open', 'owner': 'holstege',
               'visibility': 'public', 'license': 'CC-BY-4.0'},
    'G1/int': {'access': 'internal', 'agreement': 'synapse', 'agreement_class': 'restricted',
               'owner': 'de_strooper', 'visibility': 'private', 'agreement_ref': 'syn3388564'},
    'G2/none': {'visibility': 'private', 'agreement': None, 'agreement_class': None, 'owner': None},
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
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and 'G1/pub' in errors[0]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert bool(warnings) is warns


def test_cache_version_bumped_and_metadata_keys_present():
    source = (REPO_ROOT / 'bin' / 'api' / 'ant-serve').read_text()
    assert '_METADATA_CACHE_VERSION = 10' in source
    assert "**dataset_status_lib.status_summary(ann, get_config())" in source


# ── MCP ──────────────────────────────────────────────────────────────────────

MCP_PATH = REPO_ROOT / 'bin' / 'api' / 'ant-mcp'


def _mcp_search(calls: List[Dict[str, Any]], databases: List[Dict[str, Any]]):
    tree = ast.parse(MCP_PATH.read_text())
    helpers = [n for n in tree.body if isinstance(n, ast.FunctionDef)
               and n.name in ('_count_text', '_reanalysis_mark', '_lineage_line', '_status_line')]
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
    reply = asyncio.run(namespace['search_datasets'](owner='de_strooper', visibility='private'))
    assert calls == [{'path': '/databases', 'owner': 'de_strooper', 'agreement': None, 'visibility': 'private'}]
    assert 'status:     private; agreement synapse (restricted, syn3388564); owner de_strooper' in reply
    line = namespace['_status_line']
    assert line({'access': 'public'}) == 'public; agreement not stated; owner not stated'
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
    errors, warnings = check({'access': 'public', 'agreement': 'synapse', 'owner': 'holstege'}, update=False)
    assert len(errors) == 1 and 'synapse' in errors[0] and warnings == []
    errors, warnings = check({'access': 'internal', 'agreement': 'ukdri', 'owner': 'de_jager'}, update=False)
    assert errors == [] and len(warnings) == 2
    assert check({}, update=False) == ([], [])                    # missing values are holds, said elsewhere
    assert check({'agreement': 'synapse'}, update=True) == ([], [])   # an update without access keeps the store's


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

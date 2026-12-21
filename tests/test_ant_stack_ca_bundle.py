"""ant-stack and the CA certificates of S3 servers with their own CA (``s3.ca_bundle``,
``storage.buckets.<name>.ca_bundle``, ``datasets.central_watcher.ca_bundle`` in site.yaml; host paths).

Each distinct file is bound read-only at ``/run/anthive/ca/<block>.crt`` into exactly the services whose rendered
config names that block, the rendered configs carry that container path (the host-side watcher keeps the host
path), and ``check`` reports a missing or unreadable file (problem) and a file without a PEM certificate (warning).
No network.
"""
from __future__ import annotations

import json
import os

import pytest
import yaml

from test_ant_stack_artefacts import _configs, _keys, _write_site
from test_ant_stack_artefacts import ant_stack  # noqa: F401  (fixture)

S3_ON = {'enabled': True, 'endpoint': 'foam.example.org:3900', 'bucket': 'lab', 'region': 'eu'}


@pytest.fixture
def pem(tmp_path):
    pytest.importorskip('cryptography')
    from tls_helpers import make_ca
    return make_ca(tmp_path / 'ca').ca_cert


def _site(ant_stack, tmp_path, **overrides):
    tmp_path.mkdir(parents=True, exist_ok=True)
    site = ant_stack.load_site(_write_site(tmp_path, **overrides))
    ant_stack.ensure_secrets(site)
    _keys(site['_state'], s3_access_key_id='RW', s3_secret_access_key='RW-SECRET',
          s3_read_access_key_id='RO', s3_read_secret_access_key='RO-SECRET',
          s3_hetzner_access_key_id='H', s3_hetzner_secret_access_key='H-SECRET',
          s3_hetzner_read_access_key_id='HR', s3_hetzner_read_secret_access_key='HR-SECRET',
          s3_foam_read_access_key_id='FR', s3_foam_read_secret_access_key='FR-SECRET')
    return site


def _compose(stack):
    return yaml.safe_load((stack / 'compose.site.yaml').read_text())['services']


def _ca_binds(service: dict) -> dict:
    return {volume['target']: volume for volume in service['volumes']
            if str(volume.get('target', '')).startswith('/run/anthive/ca/')}


def test_s3_ca_reaches_the_configs_and_mounts_of_the_roles_that_use_s3(ant_stack, tmp_path, pem):
    site = _site(ant_stack, tmp_path, s3=dict(S3_ON, ca_bundle=str(pem), api_access='read'),
                 services={'dataset_deposit': True})
    stack, configs = _configs(ant_stack, site)
    target = '/run/anthive/ca/s3.crt'
    assert configs['api']['s3']['ca_bundle'] == target
    assert configs['ingest']['s3']['ca_bundle'] == target
    assert configs['api']['datasets_deposit_s3']['ca_bundle'] == target
    assert configs['watcher']['s3']['ca_bundle'] == str(pem)          # the watcher runs on the host
    assert 's3' not in configs['serve']
    services = _compose(stack)
    for name in ('api', 'ingest'):
        bind = _ca_binds(services[name])[target]
        assert bind['source'] == str(pem) and bind['read_only'] is True and bind['type'] == 'bind'
    for name in ('web', 'mcp'):
        assert _ca_binds(services[name]) == {}


def test_the_api_without_s3_access_gets_no_ca(ant_stack, tmp_path, pem):
    site = _site(ant_stack, tmp_path, s3=dict(S3_ON, ca_bundle=str(pem)))      # api_access none
    stack, configs = _configs(ant_stack, site)
    assert 's3' not in configs['api']
    services = _compose(stack)
    assert _ca_binds(services['api']) == {}
    assert list(_ca_binds(services['ingest'])) == ['/run/anthive/ca/s3.crt']


def test_without_a_ca_nothing_changes(ant_stack, tmp_path):
    site = _site(ant_stack, tmp_path, s3=dict(S3_ON, api_access='read'))
    stack, configs = _configs(ant_stack, site)
    assert 'ca_bundle' not in configs['api']['s3'] and 'ca_bundle' not in configs['ingest']['s3']
    assert all(_ca_binds(service) == {} for service in _compose(stack).values() if 'volumes' in service)
    assert ant_stack._check_ca_bundles(site) == []


STORAGE = {'default_bucket': 'hetzner', 'buckets': {
    'hetzner': {'endpoint': 'fsn1.example.com', 'bucket': 'anthive-public', 'region': 'fsn1'},
    'foam': {'endpoint': 'https://foam.example.org:3900', 'bucket': 'lab', 'mode': 'ro', 'use_path_style': True},
}}


def _storage(pem, **foam):
    block = json.loads(json.dumps(STORAGE))
    block['buckets']['foam'].update({'ca_bundle': str(pem), **foam})
    return block


def test_a_bucket_ca_reaches_only_that_bucket(ant_stack, tmp_path, pem):
    site = _site(ant_stack, tmp_path, storage=_storage(pem), s3={'api_access': 'read'})
    stack, configs = _configs(ant_stack, site)
    for role in ('api', 'ingest'):
        buckets = configs[role]['storage']['buckets']
        assert buckets['foam']['ca_bundle'] == '/run/anthive/ca/bucket-foam.crt'
        assert 'ca_bundle' not in buckets['hetzner']
        assert 'ca_bundle' not in configs[role]['s3']                # the default bucket names none
    services = _compose(stack)
    assert list(_ca_binds(services['api'])) == ['/run/anthive/ca/bucket-foam.crt']
    assert list(_ca_binds(services['ingest'])) == ['/run/anthive/ca/bucket-foam.crt']
    assert _ca_binds(services['web']) == {} and _ca_binds(services['mcp']) == {}


def test_one_file_for_two_blocks_is_bound_once(ant_stack, tmp_path, pem):
    block = _storage(pem)
    block['buckets']['hetzner']['ca_bundle'] = str(pem)
    site = _site(ant_stack, tmp_path, storage=block)
    stack, configs = _configs(ant_stack, site)
    buckets = configs['ingest']['storage']['buckets']
    assert buckets['foam']['ca_bundle'] == buckets['hetzner']['ca_bundle'] == '/run/anthive/ca/bucket-foam.crt'
    assert configs['ingest']['s3']['ca_bundle'] == '/run/anthive/ca/bucket-foam.crt'
    assert len(_ca_binds(_compose(stack)['ingest'])) == 1


def test_a_new_certificate_changes_the_config_digest_of_the_services_that_read_it(ant_stack, tmp_path, pem):
    site = _site(ant_stack, tmp_path, s3=dict(S3_ON, ca_bundle=str(pem), api_access='read'))
    stack, _configs_before = _configs(ant_stack, site)
    before = _compose(stack)
    pem.write_bytes(pem.read_bytes() + b'\n')
    stack, _configs_after = _configs(ant_stack, site)
    after = _compose(stack)
    assert before['api']['environment']['ANTHIVE_CONFIG_SHA'] != after['api']['environment']['ANTHIVE_CONFIG_SHA']
    assert before['web']['environment']['ANTHIVE_CONFIG_SHA'] == after['web']['environment']['ANTHIVE_CONFIG_SHA']


def test_the_central_watcher_block_inherits_the_s3_ca_only_without_its_own_endpoint(ant_stack, tmp_path, pem):
    central = {'ingestion_bucket': 'anthive-ingest', 'watcher_public_keys': ['ed25519:AAAA']}
    site = _site(ant_stack, tmp_path, s3=dict(S3_ON, ca_bundle=str(pem)), services={'dataset_deposit': True},
                 datasets={'central_watcher': central})
    _keys(site['_state'], s3_ingest_access_key_id='IK', s3_ingest_secret_access_key='IS')
    _stack, configs = _configs(ant_stack, site)
    assert configs['api']['datasets_deposit_s3']['ca_bundle'] == '/run/anthive/ca/s3.crt'
    own = _site(ant_stack, tmp_path / 'own', s3=dict(S3_ON, ca_bundle=str(pem)), services={'dataset_deposit': True},
                datasets={'central_watcher': dict(central, endpoint='fsn1.example.com')})
    _keys(own['_state'], s3_ingest_access_key_id='IK', s3_ingest_secret_access_key='IS')
    _stack, configs = _configs(ant_stack, own)
    assert 'ca_bundle' not in configs['api']['datasets_deposit_s3']


# ── site.yaml rules ──────────────────────────────────────────────────────────────


def test_a_relative_ca_path_is_refused(ant_stack, tmp_path):
    with pytest.raises(ant_stack.SiteError, match='s3.ca_bundle must be an absolute host path'):
        ant_stack.load_site(_write_site(tmp_path, s3=dict(S3_ON, ca_bundle='ca.crt')))
    with pytest.raises(ant_stack.SiteError, match=r'storage\.buckets\.foam\.ca_bundle'):
        ant_stack.load_site(_write_site(tmp_path, storage=_storage('ca.crt')))


def test_an_s3_ca_that_disagrees_with_the_default_bucket_is_refused(ant_stack, tmp_path, pem):
    with pytest.raises(ant_stack.SiteError, match='storage_conflicts_s3'):
        ant_stack.load_site(_write_site(tmp_path, storage=_storage(pem), s3={'ca_bundle': str(pem)}))


def test_verify_is_not_a_site_yaml_key(ant_stack, tmp_path):
    site = ant_stack.load_site(_write_site(tmp_path, s3=dict(S3_ON, verify=False)))
    assert [problem.id for problem in site['_key_problems']] == ['site_key_unknown']
    with pytest.raises(ant_stack.SiteError, match='unknown key'):
        ant_stack.load_site(_write_site(tmp_path, storage=_storage('/etc/x.crt', verify=False)))


# ── check ────────────────────────────────────────────────────────────────────────


def test_check_names_a_missing_ca_file(ant_stack, tmp_path):
    site = _site(ant_stack, tmp_path, storage=_storage(tmp_path / 'gone.crt'))
    problems = ant_stack._check_ca_bundles(site)
    assert [problem.id for problem in problems] == ['s3_ca_bundle_missing']
    assert 'storage.buckets.foam.ca_bundle' in problems[0] and 'gone.crt' in problems[0]
    assert ant_stack.blocking_for_up(problems) == problems
    assert any(getattr(problem, 'id', '') == 's3_ca_bundle_missing' for problem in ant_stack.check(site))


@pytest.mark.skipif(os.geteuid() == 0, reason='root reads every file')
def test_check_names_an_unreadable_ca_file(ant_stack, tmp_path, pem):
    site = _site(ant_stack, tmp_path, s3=dict(S3_ON, ca_bundle=str(pem)))
    os.chmod(pem, 0)
    try:
        assert [problem.id for problem in ant_stack._check_ca_bundles(site)] == ['s3_ca_bundle_unreadable']
    finally:
        os.chmod(pem, 0o644)
    folder = tmp_path / 'a-folder.crt'
    folder.mkdir()
    site = _site(ant_stack, tmp_path / 'f', s3=dict(S3_ON, ca_bundle=str(folder)))
    assert [problem.id for problem in ant_stack._check_ca_bundles(site)] == ['s3_ca_bundle_unreadable']


def test_check_warns_about_a_file_without_a_pem_certificate(ant_stack, tmp_path, pem):
    junk = tmp_path / 'junk.crt'
    junk.write_text('this is not a certificate\n')
    site = _site(ant_stack, tmp_path, s3=dict(S3_ON, ca_bundle=str(junk)))
    problems = ant_stack._check_ca_bundles(site)
    assert [problem.id for problem in problems] == ['s3_ca_bundle_not_pem']
    assert problems[0].scope == ant_stack.ADVICE_SCOPE
    assert ant_stack.problem_line(problems[0]).startswith('  WARNING  [s3_ca_bundle_not_pem]')
    good = _site(ant_stack, tmp_path / 'good', s3=dict(S3_ON, ca_bundle=str(pem)))
    assert ant_stack._check_ca_bundles(good) == []


def test_ids_match_the_problem_id_rule(ant_stack):
    for problem_id in ('s3_ca_bundle_missing', 's3_ca_bundle_unreadable', 's3_ca_bundle_not_pem'):
        assert ant_stack.PROBLEM_ID_RE.fullmatch(problem_id)


def test_the_marker_probe_uses_the_host_path(ant_stack, tmp_path, pem, monkeypatch):
    site = _site(ant_stack, tmp_path, storage=_storage(pem))
    seen = {}

    class Client:
        def get_object(self, Bucket, Key):  # noqa: N803
            raise RuntimeError('offline')

    def factory(_site, entry):
        seen[entry['bucket']] = entry.get('ca_bundle')
        return Client()
    monkeypatch.setattr(ant_stack, 'MARKER_PROBE_CLIENT', factory)
    ant_stack.bucket_marker_check(site)
    assert seen == {'anthive-public': None, 'lab': str(pem)}


def test_the_real_probe_client_gets_verify(ant_stack, tmp_path, pem, monkeypatch):
    boto3 = pytest.importorskip('boto3')
    calls = []
    monkeypatch.setattr(boto3, 'client', lambda service, **kwargs: calls.append(kwargs) or object())
    ant_stack._probe_client({}, {'endpoint': 'foam.example.org', 'ca_bundle': str(pem)}, 'storage.buckets.foam')
    ant_stack._probe_client({}, {'endpoint': 'fsn1.example.com'}, 'storage.buckets.hetzner')
    assert calls[0]['verify'] == str(pem) and 'verify' not in calls[1]
    import config
    with pytest.raises(config.ConfigError, match='storage.buckets.foam'):
        ant_stack._probe_client({}, {'ca_bundle': str(tmp_path / 'gone.crt')}, 'storage.buckets.foam')

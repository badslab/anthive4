"""The per-block ``ca_bundle`` of S3 blocks (a server whose certificate is signed by its own CA).

Each S3 block (``s3``, ``storage.buckets.<name>``, ``datasets_deposit_s3``, ``artefacts_s3``,
``ingest_watch.incoming_s3``) may name the CA certificate of its server; only the clients of that block verify
against it (boto3 ``verify=<path>``, DuckDB ``ca_cert_file`` for a dataset of that bucket), every other block keeps
the system trust store. A configured file that is missing is an error when the client is made, naming the block and
the path. There is no setting that turns verification off. No network: boto3.client is replaced by a recorder.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

import analytics
import config
import storage

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def ca_file(tmp_path) -> Path:
    path = tmp_path / 'lab-ca.crt'
    path.write_text('-----BEGIN CERTIFICATE-----\nnot parsed here\n-----END CERTIFICATE-----\n')
    return path


@pytest.fixture
def recorded_clients(monkeypatch):
    """Every boto3.client(...) call as its keyword arguments, instead of a client."""
    boto3 = pytest.importorskip('boto3')
    calls = []

    def fake_client(service, **kwargs):
        calls.append(dict(kwargs, service=service))
        return {'client': len(calls) - 1, **kwargs}
    monkeypatch.setattr(boto3, 'client', fake_client)
    return calls


# ── config: the form of the key ──────────────────────────────────────────────────


def test_ca_bundle_value_accepts_an_absolute_path_and_reads_empty_as_unset(ca_file):
    assert config.ca_bundle_value(None, 's3') is None
    assert config.ca_bundle_value('', 's3') is None
    assert config.ca_bundle_value(str(ca_file), 's3') == str(ca_file)
    assert config.ca_bundle_value('~/x.crt', 's3') == str(Path('~/x.crt').expanduser())


@pytest.mark.parametrize('raw', ['relative/ca.crt', True, ['a'], 3])
def test_ca_bundle_value_refuses_what_is_not_an_absolute_path(raw):
    with pytest.raises(config.ConfigError, match=r'storage\.buckets\.lab\.ca_bundle'):
        config.ca_bundle_value(raw, 'storage.buckets.lab')


def test_tls_options_are_empty_without_a_ca_and_name_the_file_with_one(ca_file):
    assert config.s3_tls_options({}, 's3') == {}
    assert config.s3_tls_options(None, 's3') == {}
    assert config.s3_tls_options({'ca_bundle': None, 'endpoint': 'x'}, 's3') == {}
    assert config.s3_tls_options({'ca_bundle': str(ca_file)}, 's3') == {'verify': str(ca_file)}


def test_a_missing_ca_file_is_an_error_naming_the_block_and_the_path(tmp_path):
    missing = tmp_path / 'nope' / 'ca.crt'
    with pytest.raises(config.ConfigError) as caught:
        config.s3_tls_options({'ca_bundle': str(missing)}, 'storage.buckets.foam')
    assert 'storage.buckets.foam' in str(caught.value) and str(missing) in str(caught.value)
    assert 'does not exist' in str(caught.value)
    with pytest.raises(config.ConfigError, match='is not a file'):
        config.s3_tls_options({'ca_bundle': str(tmp_path)}, 's3')


@pytest.mark.parametrize('value', [False, True, '/etc/ssl/certs/ca-certificates.crt'])
def test_a_verify_key_is_refused_whatever_it_says(value):
    with pytest.raises(config.ConfigError, match='verify is not a setting'):
        config.s3_tls_options({'verify': value}, 's3')


# ── config: blocks ───────────────────────────────────────────────────────────────


def _storage_cfg(ca_file, **lab):
    return {'storage': {'default_bucket': 'hetzner', 'buckets': {
        'hetzner': {'endpoint': 'fsn1.example.com', 'bucket': 'anthive-public'},
        'foam': {'endpoint': 'https://foam.example.org:3900', 'bucket': 'lab', 'mode': 'ro',
                 'ca_bundle': str(ca_file), **lab}}}}


def test_storage_buckets_carry_their_own_ca(ca_file):
    parsed = config.get_storage(_storage_cfg(ca_file))
    assert parsed['buckets']['foam']['ca_bundle'] == str(ca_file)
    assert parsed['buckets']['hetzner']['ca_bundle'] is None


def test_a_legacy_site_takes_the_ca_of_its_s3_block(ca_file):
    parsed = config.get_storage({'s3': {'bucket': 'b', 'endpoint': 'foam.example.org', 'ca_bundle': str(ca_file)}})
    assert parsed['legacy'] and parsed['buckets']['home']['ca_bundle'] == str(ca_file)


def test_a_relative_bucket_ca_is_refused_at_load(ca_file):
    with pytest.raises(config.ConfigError, match=r'storage\.buckets\.foam\.ca_bundle'):
        config.get_storage(_storage_cfg(ca_file, ca_bundle='lab-ca.crt'))


def test_the_s3_view_of_a_storage_site_is_the_default_buckets_ca(ca_file):
    cfg = _storage_cfg(ca_file)
    cfg['storage']['default_bucket'] = 'foam'
    cfg['storage']['buckets']['foam']['mode'] = 'rw'
    config.apply_storage(cfg)
    assert cfg['s3']['ca_bundle'] == str(ca_file) and cfg['s3']['bucket'] == 'lab'
    other = _storage_cfg(ca_file)
    config.apply_storage(other)
    assert other['s3']['ca_bundle'] is None                     # the default bucket (hetzner) names none


def test_an_s3_ca_that_disagrees_with_the_default_bucket_is_refused(ca_file):
    cfg = dict(_storage_cfg(ca_file), s3={'ca_bundle': str(ca_file)})
    with pytest.raises(config.ConfigError, match=r'storage\.buckets\.hetzner\.ca_bundle'):
        config.apply_storage(cfg)


def test_derived_blocks_inherit_the_ca_only_with_the_endpoint(ca_file, tmp_path):
    base = {'endpoint': 'foam.example.org', 'bucket': 'lab', 'ca_bundle': str(ca_file)}
    pair = {'access_key_id': 'AK', 'secret_access_key': 'SK'}
    cfg = {'s3': dict(base), 'datasets_deposit_s3': dict(pair, bucket='ingest'), 'state_dir': str(tmp_path)}
    assert config.get_dataset_deposit_settings(cfg)['s3']['ca_bundle'] == str(ca_file)       # same server
    cfg['datasets_deposit_s3']['endpoint'] = 'fsn1.example.com'
    assert config.get_dataset_deposit_settings(cfg)['s3']['ca_bundle'] is None               # another server
    cfg['datasets_deposit_s3']['ca_bundle'] = '/etc/other-ca.crt'
    assert config.get_dataset_deposit_settings(cfg)['s3']['ca_bundle'] == '/etc/other-ca.crt'
    assert config.get_dataset_deposit_settings({'s3': dict(base)})['s3']['ca_bundle'] == str(ca_file)
    artefacts = {'s3': dict(base), 'artefacts_s3': dict(pair)}
    assert config.get_artefact_settings(artefacts)['s3']['ca_bundle'] == str(ca_file)
    artefacts['artefacts_s3']['endpoint'] = 'fsn1.example.com'
    assert config.get_artefact_settings(artefacts)['s3']['ca_bundle'] is None


@pytest.fixture
def clean_ingestion_env(monkeypatch):
    for field in config.INCOMING_S3_FIELDS:
        monkeypatch.delenv(f'ANTHIVE_INGEST_WATCH_INCOMING_S3_{field.upper()}', raising=False)


def test_the_ingestion_bucket_takes_the_ca_of_the_level_that_names_its_endpoint(tmp_path, clean_ingestion_env,
                                                                                 monkeypatch, ca_file):
    state = str(tmp_path / 'ingest')
    base = {'ingest_state_dir': state, 's3': {'endpoint': 'foam.example.org', 'bucket': 'data',
                                              'ca_bundle': str(ca_file)}}
    assert config.get_ingestion_s3(base)['ca_bundle'] == str(ca_file)
    deposit = dict(base, datasets_deposit_s3={'bucket': 'ingest', 'endpoint': 'fsn1.example.com',
                                              'access_key_id': 'AK', 'secret_access_key': 'SK'})
    assert config.get_ingestion_s3(deposit)['ca_bundle'] == ''           # another server, no CA of its own
    assert 'ca_bundle' not in config.get_incoming_s3(deposit)            # an empty one is left out
    deposit['datasets_deposit_s3']['ca_bundle'] = '/etc/hetzner-ca.crt'
    assert config.get_incoming_s3(deposit)['ca_bundle'] == '/etc/hetzner-ca.crt'
    monkeypatch.setenv('ANTHIVE_INGEST_WATCH_INCOMING_S3_CA_BUNDLE', '/etc/env-ca.crt')
    assert config.get_ingestion_s3(deposit)['ca_bundle'] == '/etc/env-ca.crt'


# ── clients ──────────────────────────────────────────────────────────────────────


def test_only_the_bucket_with_a_ca_gets_verify(ca_file, recorded_clients):
    site = storage.from_config(_storage_cfg(ca_file), store=Path('/nonexistent-store'))
    router = storage.router(site)
    assert router is not None
    by_endpoint = {call['endpoint_url']: call for call in recorded_clients}
    assert by_endpoint['https://foam.example.org:3900']['verify'] == str(ca_file)
    assert 'verify' not in by_endpoint['https://fsn1.example.com']
    storage.probe_client(site.buckets['foam'])
    assert recorded_clients[-1]['verify'] == str(ca_file)              # probes too, with their own config
    storage.probe_client(site.buckets['hetzner'])
    assert 'verify' not in recorded_clients[-1]


def test_two_buckets_on_one_server_share_a_client_only_with_the_same_ca(ca_file, recorded_clients, tmp_path):
    other = tmp_path / 'other.crt'
    other.write_text('x')
    one = storage.Bucket(name='a', bucket='a', endpoint='s3.example.org', ca_bundle=str(ca_file))
    same = storage.Bucket(name='b', bucket='b', endpoint='s3.example.org', ca_bundle=str(ca_file))
    differs = storage.Bucket(name='c', bucket='c', endpoint='s3.example.org', ca_bundle=str(other))
    assert storage._same_account(one, same) and not storage._same_account(one, differs)
    site = storage.Storage(buckets={'a': one, 'b': same, 'c': differs}, default_name='a', legacy=False, site='s')
    storage.router(site)
    assert sorted(call['verify'] for call in recorded_clients) == sorted([str(ca_file), str(other)])


def test_a_missing_bucket_ca_fails_when_the_client_is_made(tmp_path, recorded_clients):
    cfg = _storage_cfg(tmp_path / 'gone.crt')
    site = storage.from_config(cfg, store=tmp_path)
    with pytest.raises(config.ConfigError) as caught:
        storage.router(site)
    assert 'storage.buckets.foam' in str(caught.value) and 'gone.crt' in str(caught.value)
    legacy = storage.from_s3_block({'bucket': 'b', 'ca_bundle': str(tmp_path / 'gone.crt')})
    with pytest.raises(config.ConfigError, match=r'^ERROR: \[Config\] s3: ca_bundle'):
        storage.make_client(legacy.buckets['home'])


def test_bucket_blocks_and_public_rows_carry_the_ca(ca_file):
    bucket = storage.Bucket(name='foam', bucket='lab', ca_bundle=str(ca_file))
    assert bucket.s3_block()['ca_bundle'] == str(ca_file)
    assert bucket.public()['ca_bundle'] == str(ca_file)
    assert bucket.where == 'storage.buckets.foam'
    assert storage.from_s3_block({'bucket': 'b'}).buckets['home'].where == 's3'


# ── DuckDB (httpfs) ──────────────────────────────────────────────────────────────


def test_duckdb_gets_the_ca_of_the_datasets_bucket_only(ca_file):
    site = storage.from_config(_storage_cfg(ca_file), store=Path('/nonexistent-store'))
    blocks = [dict(bucket.s3_block(), scope=bucket.scope) for bucket in site.buckets.values()]
    assert analytics.s3_ca_cert_file(blocks, 's3://lab/G/x.duckdb') == str(ca_file)
    assert analytics.s3_ca_cert_file(blocks, 's3://anthive-public/G/x.duckdb') is None
    assert analytics.s3_ca_cert_file({'bucket': 'b', 'ca_bundle': str(ca_file)}, 's3://b/x.duckdb') == str(ca_file)
    assert analytics.s3_ca_cert_file({'bucket': 'b'}, 's3://b/x.duckdb') is None
    assert analytics.s3_ca_cert_file({}, 's3://b/x.duckdb') is None


def test_the_api_pool_sets_the_ca_of_the_datasets_bucket(ca_file):
    """ConnectionPool._configure_s3 (ant-serve) sets ca_cert_file on the instance of a dataset in a bucket with a
    CA, and nothing for a dataset in another bucket."""
    from test_connection_pool import serve

    class Recorder:
        def __init__(self):
            self.statements = []

        def execute(self, sql):
            self.statements.append(sql)

    site = storage.from_config(_storage_cfg(ca_file), store=Path('/nonexistent-store'))
    blocks = [dict(bucket.s3_block(), scope=bucket.scope) for bucket in site.buckets.values()]
    pool = serve.ConnectionPool(s3_config=blocks, threads=1, memory_limit='256MB')
    pool._httpfs_installed = True
    lab, public = Recorder(), Recorder()
    pool._configure_s3(lab, 's3://lab/G/x.duckdb')
    pool._configure_s3(public, 's3://anthive-public/G/x.duckdb')
    assert lab.statements[-1] == f"SET ca_cert_file = '{ca_file}'"
    assert not any('ca_cert_file' in sql for sql in public.statements)


def test_duckdb_with_a_missing_ca_fails_naming_the_bucket(tmp_path):
    with pytest.raises(config.ConfigError, match='bucket lab'):
        analytics.s3_ca_cert_file([{'bucket': 'lab', 'scope': 's3://lab/', 'ca_bundle': str(tmp_path / 'x')}],
                                  's3://lab/G/x.duckdb')


# ── every S3 client honours it ───────────────────────────────────────────────────

#: files that construct boto3 clients; each call must pass the block's TLS options
CLIENT_FILES = ['lib/storage.py', 'bin/meta/ant-s3-check', 'bin/ops/ant_s3', 'bin/ops/ant-sync',
                'bin/ingest/ant-ingest-watch', 'bin/ingest/ant-artefacts-migrate-de', 'bin/ingest/ant-ingest',
                'bin/ops/ant-stack', 'bin/api/ant-serve']


def _boto3_calls(text: str):
    """The argument text of every ``boto3.client(...)`` call (balanced parentheses)."""
    for match in re.finditer(r'boto3\.client\(', text):
        depth, index = 1, match.end()
        while depth:
            depth += {'(': 1, ')': -1}.get(text[index], 0)
            index += 1
        yield text[match.end():index - 1]


def test_every_boto3_client_passes_tls_options():
    """A new client that forgets the CA would verify a lab-CA server against the system store and fail (or, with
    a process-wide AWS_CA_BUNDLE, break every public-CA bucket of the same process)."""
    found = set()
    for path in sorted({*CLIENT_FILES, *(str(p.relative_to(REPO)) for p in REPO.glob('lib/*.py')),
                        *(str(p.relative_to(REPO)) for p in REPO.glob('bin/*/*') if p.is_file()),
                        *(str(p.relative_to(REPO)) for p in REPO.glob('web/*.py'))}):
        try:
            text = (REPO / path).read_text(encoding='utf-8')
        except (UnicodeDecodeError, OSError):
            continue
        for call in _boto3_calls(text):
            found.add(path)
            assert 'tls_options' in call or '**kwargs' in call or '**options' in call, (path, call[:200])
    assert found >= set(CLIENT_FILES) - {'bin/ops/ant_s3', 'bin/meta/ant-s3-check'}
    # the two that build a kwargs dict first: the TLS options go into that dict
    for path in ('bin/ops/ant_s3', 'bin/meta/ant-s3-check', 'lib/storage.py'):
        assert 'tls_options' in (REPO / path).read_text(encoding='utf-8'), path

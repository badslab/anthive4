"""lib/storage.py and the deprecated storage: block of lib/config.py after 2.55.0 (one site, one bucket).

Covers the migration of a 2.54 ``storage:`` block (one rw bucket is read as the site's bucket with one
deprecation warning; several buckets, a read-only bucket or holds are refused, each entry named), the legacy
bucket ``home`` (key for key what ``config.get_s3_prefix`` built), collections whose ``index.md`` names another
bucket (refused), a ``.md`` with a ``source:`` block (refused for writes), the writer marker (verdicts,
init_bucket, marker_report), ``ant storage unstamp`` (minimal edits) and analytics' one DuckDB secret. Fakes only,
no network.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
from pathlib import Path, PurePosixPath

import pytest

import analytics
import config
import storage
from ingest_watch_helpers import FakeS3

REPO = Path(__file__).resolve().parent.parent

LAB = {'endpoint': 's3.example.org', 'bucket': 'phys', 'prefix': 'lab', 'access_key_id': 'L',
       'secret_access_key': 'LS'}
PART = {'endpoint': 's3.example.org', 'bucket': 'other', 'mode': 'ro', 'access_key_id': 'P',
        'secret_access_key': 'PS'}


def _cfg(**buckets):
    return {'datasets_deposit_site_id': 'lab-site',
            'storage': {'default_bucket': 'lab', 'buckets': buckets or {'lab': LAB}}}


def _collection(store: Path, name: str, bucket: str = '', extra: str = '') -> Path:
    folder = store / name
    folder.mkdir(parents=True, exist_ok=True)
    line = f'bucket: {bucket}\n' if bucket else ''
    (folder / 'index.md').write_text(f'---\ngroup: {name}\n{line}{extra}---\nBody text.\n', encoding='utf-8')
    return folder


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    storage.forget_cached_markers()
    monkeypatch.setattr(config, '_STORAGE_WARNED', False)
    yield
    storage.forget_cached_markers()


# ── the deprecated storage: block ────────────────────────────────────────────────


@pytest.mark.parametrize('entry', [LAB, {**LAB, 'mode': 'rw'}, {**LAB, 'mode': 'rw', 'holds': 'any'}])
def test_one_rw_bucket_is_read_as_the_sites_bucket(entry):
    parsed = config.get_storage(_cfg(lab=entry))
    assert parsed['default_bucket'] == 'lab' and parsed['legacy'] is False
    bucket = parsed['buckets']['lab']
    assert (bucket['bucket'], bucket['prefix'], bucket['region']) == ('phys', 'lab/', 'us-east-1')
    assert 'mode' not in bucket and 'holds' not in bucket
    assert config.storage_block_findings(_cfg(lab=entry)['storage']) == []


def test_apply_storage_warns_once_and_makes_the_s3_block_the_buckets_view(capsys):
    cfg = _cfg()
    config.apply_storage(cfg)
    assert (cfg['s3']['bucket'], cfg['s3']['prefix'], cfg['s3']['access_key_id']) == ('phys', 'lab/', 'L')
    assert config.get_s3_prefix(cfg) == 'lab/'
    config.apply_storage(_cfg())
    err = capsys.readouterr().err
    assert err.count('storage: block is deprecated since 2.55.0') == 1
    assert 'rewrite it as an s3: block' in err and 'Upgrading to 2.55.0' in err


def test_no_storage_block_no_warning(capsys):
    cfg = {'s3': {'bucket': 'b'}}
    config.apply_storage(cfg)
    assert capsys.readouterr().err == '' and cfg == {'s3': {'bucket': 'b'}}


@pytest.mark.parametrize('block, words', [
    ({'default_bucket': 'lab', 'buckets': {'lab': LAB, 'part': PART}},
     ['storage.buckets.part: a site has one bucket since 2.55.0', "storage.buckets.part.mode is 'ro'"]),
    ({'default_bucket': 'lab', 'buckets': {'lab': LAB, 'ext': {**LAB, 'bucket': 'ext'}}},
     ['storage.buckets.ext: a site has one bucket since 2.55.0']),
    ({'buckets': {'lab': {**LAB, 'mode': 'ro'}}}, ["storage.buckets.lab.mode is 'ro'"]),
    ({'buckets': {'lab': {**LAB, 'holds': 'restricted'}}}, ["storage.buckets.lab.holds is 'restricted'"]),
    ({'buckets': {'lab': {**LAB, 'bucket': ''}}}, ['storage.buckets.lab.bucket is required']),
    ({'buckets': {'lab': {**LAB, 'colour': 'red'}}}, ['unknown key(s) in storage.buckets.lab: colour']),
    ({'buckets': {}}, ['names no bucket']),
    ({'default_bucket': 'lab', 'buckets': {'lab': LAB}, 'extra': 1}, ['unknown key(s) in storage: extra']),
])
def test_anything_more_than_one_rw_bucket_is_refused_naming_each_entry(block, words):
    findings = config.storage_block_findings(block)
    text = ' | '.join(findings)
    for word in words:
        assert word in text, text
    with pytest.raises(config.ConfigError) as refused:
        config.parse_storage_block(block)
    for word in words:
        assert word in str(refused.value)
    with pytest.raises(config.ConfigError):
        config.apply_storage({'storage': block})


@pytest.mark.parametrize('s3', [{'bucket': 'other'}, {'prefix': 'elsewhere'}, {'endpoint': 'third.org'}])
def test_apply_storage_refuses_an_s3_block_that_disagrees(s3):
    cfg = {**_cfg(), 's3': s3}
    with pytest.raises(config.ConfigError):
        config.apply_storage(cfg)


def test_apply_storage_refuses_a_catalog_prefix_outside_the_bucket():
    cfg = {**_cfg(), 'ingest_watch': {'catalog_prefix': 'part/'}}
    with pytest.raises(config.ConfigError, match='catalog_prefix'):
        config.apply_storage(cfg)


def test_a_storage_site_and_its_s3_rewrite_build_the_same_keys(tmp_path):
    """The rewrite the deprecation advice asks for changes no key: the same bucket and prefix."""
    store = tmp_path / 'store'
    _collection(store, 'G')
    before = storage.from_config(_cfg(), store)
    after = storage.from_config({'s3': {**LAB, 'prefix': 'lab'}}, store)
    assert not before.legacy and after.legacy
    for rel in ('G/ds.h5ad', '_catalog/manifest.json', 'root.tsv'):
        assert before.locate(rel).url == after.locate(rel).url == f's3://phys/lab/{rel}'


# ── the legacy bucket ───────────────────────────────────────────────────────────


LEGACY_CONFIGS = [
    {'s3': {'bucket': 'b'}},
    {'s3': {'bucket': 'b', 'prefix': 'intern'}},
    {'s3': {'bucket': 'b', 'prefix': '/deep/er/'}},
    {'s3': {'bucket': 'b', 'prefix': '', 'endpoint': 'https://s3.example.org', 'region': 'eu'}},
]
STORE_PATHS = ['G/ds.h5ad', 'G/ds.duckdb', 'G/sub/x.parquet', 'G/static/artefacts/a/v1/f.png',
               '_catalog/manifest.json', '_library/p.pdf', '_facet_tests/r.parquet', 'root.tsv',
               'G/_versions/ds/1.0.0/ds.h5ad']


@pytest.mark.parametrize('cfg', LEGACY_CONFIGS)
def test_legacy_keys_are_key_for_key_what_get_s3_prefix_built(cfg, tmp_path):
    store = tmp_path / 'store'
    _collection(store, 'G')
    site_storage = storage.from_config(cfg, store)
    assert site_storage.legacy and list(site_storage.buckets) == ['home']
    for rel in STORE_PATHS:
        location = site_storage.locate(rel)
        assert location.key == config.get_s3_prefix(cfg) + rel
        assert location.bucket == 'b' and location.name == 'home'


def _ant_sync(name: str):
    loader = importlib.machinery.SourceFileLoader(name, str(REPO / 'bin/ops/ant-sync'))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_ant_sync_keys_are_the_storage_keys(tmp_path):
    ant_sync = _ant_sync('ant_sync_storage_test')
    store = tmp_path / 'store'
    _collection(store, 'G')
    for cfg in LEGACY_CONFIGS:
        keys = [ant_sync._s3_key(rel, cfg['s3'].get('prefix', '')) for rel in STORE_PATHS]
        assert keys == [storage.from_config(cfg, store).locate(rel).key for rel in STORE_PATHS]
        assert ant_sync._bucket_for('G/ds.h5ad', 'b') == 'b'


class ListingS3:
    """A listing-only fake that keeps buckets apart."""

    def __init__(self, objects):
        self.objects = objects          # {(bucket, key): size}
        self.listed = []

    def get_paginator(self, name):
        fake = self

        class Paginator:
            def paginate(self, Bucket, Prefix=''):  # noqa: N803
                fake.listed.append((Bucket, Prefix))
                yield {'Contents': [{'Key': key, 'Size': size} for (bucket, key), size in sorted(fake.objects.items())
                                    if bucket == Bucket and key.startswith(Prefix)]}
        return Paginator()


def test_ant_sync_lists_the_one_bucket_once():
    ant_sync = _ant_sync('ant_sync_listed_test')
    client = ListingS3({('phys', 'lab/G/a.h5ad'): 1, ('phys', 'lab/root.tsv'): 2, ('phys', 'part/G/p.h5ad'): 3,
                        ('other', 'G/x.h5ad'): 4})
    listed = {rel: entry['Size'] for rel, entry in ant_sync._listed(client, 'phys', 'lab')}
    assert listed == {'G/a.h5ad': 1, 'root.tsv': 2}
    assert client.listed == [('phys', 'lab/')]


def test_include_copies_and_the_old_multi_bucket_names_are_gone():
    ant_sync = _ant_sync('ant_sync_names_test')
    for name in ('_STORAGE', '_multi', '_writable', '_LISTING', '_push_shared_mus', '_pull_copies',
                 '_maybe_pull_copies', 'COPY_PULLS_FILE', '_failure_line'):
        assert not hasattr(ant_sync, name), name
    assert 'removed in 2.55.0' in ant_sync.INCLUDE_COPIES_REMOVED


def test_a_site_without_s3_has_no_bucket(tmp_path):
    site_storage = storage.from_config({}, tmp_path)
    assert not site_storage.enabled and site_storage.locate('G/x.h5ad') is None


def test_from_s3_block_is_the_legacy_bucket():
    site_storage = storage.from_s3_block({'bucket': 'b', 'prefix': 'p'})
    assert site_storage.legacy and site_storage.default.key('G/x') == 'p/G/x'
    assert not storage.from_s3_block(None).enabled


# ── collections ─────────────────────────────────────────────────────────────────


def test_a_collection_that_names_another_bucket_is_refused(tmp_path):
    store = tmp_path / 'store'
    _collection(store, 'G')
    _collection(store, 'Own', bucket='lab')
    _collection(store, 'Part', bucket='part')
    site_storage = storage.from_config(_cfg(), store)
    assert site_storage.locate('G/ds.h5ad').url == 's3://phys/lab/G/ds.h5ad'
    assert site_storage.locate('Own/ds.h5ad').url == 's3://phys/lab/Own/ds.h5ad'
    for rel in ('_catalog/manifest.json', 'root.tsv', '_library/x.pdf'):
        assert site_storage.locate(rel).key == 'lab/' + rel
    with pytest.raises(storage.BucketNotConfigured) as refused:
        site_storage.locate('Part/ds.h5ad')
    assert refused.value.code == storage.COLLECTION_BUCKET_ID == 'collection_bucket_not_supported'
    assert refused.value.name == 'part' and 'remove the bucket: line' in str(refused.value)
    with pytest.raises(storage.StorageError):
        site_storage.locate('../etc/passwd')
    assert storage.collection_bucket_findings(site_storage) == [('Part', 'part')]


def test_bucket_of_sees_an_edited_index_md(tmp_path):
    folder = _collection(tmp_path, 'G')
    assert storage.bucket_of(folder, 'lab') == 'lab'
    (folder / 'index.md').write_text('---\ngroup: G\nbucket: ext\nextra: longer than before\n---\n')
    assert storage.bucket_of(folder, 'lab') == 'ext'


def test_a_source_block_is_a_copy_and_refuses_writes(tmp_path):
    store = tmp_path / 'store'
    _collection(store, 'G')
    _collection(store, 'Part', bucket='part')
    site_storage = storage.from_config(_cfg(), store)
    own = store / 'G' / 'ds.md'
    own.write_text('---\nid: ds\n---\n')
    copied = store / 'G' / 'copied.md'
    copied.write_text('---\nid: copied\nsource:\n  site: partner\n  bucket: part\n---\n')
    assert not storage.is_copy(own) and storage.is_copy(copied)
    assert storage.may_write(own, storage=site_storage)
    refusal = storage.write_refusal(copied, storage=site_storage)
    assert 'source:' in refusal and storage.COPY_ADVICE in refusal
    (store / 'Part' / 'ds.md').write_text('---\nid: ds\n---\n')
    assert 'remove the bucket: line' in storage.write_refusal(store / 'Part' / 'ds.md', storage=site_storage)
    assert storage.is_copy(tmp_path / 'missing.md') is False
    with pytest.raises(storage.CopiedDatasetError):
        storage.refuse_copied(copied)


# ── ant storage unstamp ─────────────────────────────────────────────────────────


def test_unstamp_removes_only_the_line_that_names_the_bucket(tmp_path):
    store = tmp_path / 'store'
    folder = store / 'G'
    folder.mkdir(parents=True)
    original = ('---\n# a comment the YAML round trip would drop\ngroup: G\ngroup_id: g\n'
                'authors: [A, "B"]\n---\nBody with: colons.\n')
    (folder / 'index.md').write_text(original.replace('group_id: g\n', 'group_id: g\nbucket: lab\n'))
    _collection(store, 'Other', bucket='part')
    _collection(store, 'Plain')
    (store / '_staging').mkdir()
    _collection(store / '_staging', 'X', bucket='lab')
    assert storage.unstamp_plan(store, 'lab') == ['G']
    changed = storage.unstamp_apply(store, ['G'])
    assert changed == [folder / 'index.md']
    assert (folder / 'index.md').read_text() == original
    assert storage.declared_bucket(folder) == ''
    assert storage.declared_bucket(store / 'Other') == 'part'
    assert storage.unstamp_plan(store, 'lab') == []


# ── markers ─────────────────────────────────────────────────────────────────────


def _bucket(**overrides):
    return storage.Bucket(**{'name': 'lab', 'bucket': 'phys', 'prefix': 'lab/', **overrides})


def test_marker_verdicts_compare_the_writer_only():
    bucket = _bucket()
    ok = storage.parse_marker(storage.marker_body('lab', 'lab-site'))
    assert storage.marker_verdict(ok, bucket, 'lab-site').code == 'ok'
    assert storage.marker_verdict(ok, bucket, 'other').code == 'other_writer'
    assert storage.marker_verdict(ok, bucket, '').code == 'other_writer'
    # a storage: site rewritten as s3: (bucket name 'home') keeps writing under its old marker
    assert storage.marker_verdict(ok, _bucket(name='home'), 'lab-site').code == 'ok'
    assert storage.parse_marker(b'{not json').status == 'invalid'
    assert storage.parse_marker(json.dumps({'format': 'x'}).encode()).status == 'invalid'
    missing = storage.marker_verdict(storage.MarkerState('missing'), bucket, 'lab-site')
    assert missing.code == 'missing' and missing.allows_write and not missing.problem
    unreadable = storage.marker_verdict(storage.MarkerState('unreadable', error='boom'), bucket, 'lab-site')
    assert not unreadable.allows_write and not unreadable.problem


class BrokenS3:
    def get_object(self, **kwargs):
        error = RuntimeError('AccessDenied')
        error.response = {'Error': {'Code': 'AccessDenied'}}
        raise error


def test_read_marker_tells_missing_from_unreadable():
    assert storage.read_marker(FakeS3(), _bucket()).status == 'missing'
    state = storage.read_marker(BrokenS3(), _bucket())
    assert state.status == 'unreadable' and 'AccessDenied' in state.error


def test_init_bucket_writes_once_and_never_overwrites():
    s3 = FakeS3()
    bucket = _bucket()
    assert storage.init_bucket(s3, bucket, 'lab-site', dry_run=True)['action'] == 'would_write'
    assert s3.objects == {}
    assert storage.init_bucket(s3, bucket, 'lab-site')['action'] == 'written'
    body = json.loads(s3.objects['lab/_anthive_bucket.json']['body'])
    assert (body['format'], body['name'], body['writer']) == (storage.MARKER_FORMAT, 'lab', 'lab-site')
    assert storage.init_bucket(s3, bucket, 'lab-site')['action'] == 'exists'
    before = dict(s3.objects)
    with pytest.raises(storage.StorageError, match='never overwritten') as caught:
        storage.init_bucket(s3, bucket, 'rogue')
    assert caught.value.code == 'other_writer' and s3.objects == before
    with pytest.raises(storage.StorageError, match='no name'):
        storage.init_bucket(s3, _bucket(prefix='y/'), '')
    with pytest.raises(storage.StorageError):
        storage.init_bucket(BrokenS3(), _bucket(prefix='z/'), 'lab-site')


def test_marker_report_levels(tmp_path):
    s3 = FakeS3()
    s3.put('lab/_anthive_bucket.json', storage.marker_body('lab', 'lab-site'))
    rows = [(level, name, verdict.code) for level, name, verdict in
            storage.marker_report(storage.from_config(_cfg(), tmp_path), s3)]
    assert rows == [('info', 'lab', 'ok')]
    storage.forget_cached_markers()
    s3.put('lab/_anthive_bucket.json', storage.marker_body('lab', 'another-site'))
    rows = [(level, verdict.code) for level, _name, verdict in
            storage.marker_report(storage.from_config(_cfg(), tmp_path), s3)]
    assert rows == [('error', 'other_writer')]
    storage.forget_cached_markers()
    s3.objects.pop('lab/_anthive_bucket.json')
    rows = [(level, verdict.code) for level, _name, verdict in
            storage.marker_report(storage.from_config(_cfg(), tmp_path), s3)]
    assert rows == [('warning', 'missing')]


def test_cached_marker_is_reused_until_forgotten():
    s3 = FakeS3()
    bucket = _bucket()
    assert storage.cached_marker(s3, bucket).status == 'missing'
    s3.put('lab/_anthive_bucket.json', storage.marker_body('lab', 'lab-site'))
    assert storage.cached_marker(s3, bucket).status == 'missing'
    storage.forget_cached_markers(s3)
    assert storage.cached_marker(s3, bucket).status == 'ok'
    assert storage.cached_marker(s3, bucket, max_age=0).status == 'ok'


# ── the router ──────────────────────────────────────────────────────────────────


def test_the_router_has_one_client_for_the_sites_bucket(tmp_path):
    made = []
    router = storage.router(storage.from_config(_cfg(), tmp_path),
                            client_factory=lambda bucket: made.append(bucket.access_key_id) or FakeS3())
    assert made == ['L']
    assert router.client_for('phys') is router.default


# ── analytics and artefacts ─────────────────────────────────────────────────────


def test_duckdb_gets_one_unscoped_secret():
    single = analytics.s3_secret_statements({'bucket': 'b', 'access_key_id': 'K', 'secret_access_key': 'S'})
    assert [name for name, _fields in single] == ['_s3']
    assert 'SCOPE' not in ' '.join(str(field) for field in single[0][1])


def test_the_artefact_service_presigns_in_the_sites_bucket(tmp_path):
    import artefacts
    rel = PurePosixPath('G/static/artefacts/int/figure/v/v1/files/v.png')
    service = artefacts.ArtefactService(tmp_path, {'bucket': 'phys', 'catalog_prefix': 'lab/', 's3_readable': True})
    assert service.object_place(rel) == ('phys', 'lab/' + str(rel)) and service.object_key(rel) == 'lab/' + str(rel)

"""lib/storage.py and the storage: block of lib/config.py (doc/DESIGN_multi_bucket.md): parsing and validation,
the legacy bucket ``home`` (key for key the same as before named buckets), locate / bucket_of / is_copy /
may_write, the bucket marker (verdicts, init_bucket, marker_report), the router's refusal on a read-only bucket,
``ant storage stamp`` (minimal edits) and analytics' DuckDB secrets per bucket. Fakes only, no network.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
from pathlib import Path

import pytest

import analytics
import config
import s3_router
import storage
from ingest_watch_helpers import FakeS3

REPO = Path(__file__).resolve().parent.parent

LAB = {'endpoint': 's3.example.org', 'bucket': 'phys', 'prefix': 'lab', 'access_key_id': 'L',
       'secret_access_key': 'LS'}
PART = {'endpoint': 's3.example.org', 'bucket': 'phys', 'prefix': 'part', 'mode': 'ro', 'access_key_id': 'P',
        'secret_access_key': 'PS'}
EXT = {'endpoint': 'other.example.org', 'bucket': 'ext', 'prefix': '', 'access_key_id': 'E',
       'secret_access_key': 'ES'}


def _cfg(**buckets):
    return {'datasets_deposit_site_id': 'lab-site',
            'storage': {'default_bucket': 'lab', 'buckets': buckets or {'lab': LAB, 'part': PART, 'ext': EXT}}}


def _collection(store: Path, name: str, bucket: str = '', extra: str = '') -> Path:
    folder = store / name
    folder.mkdir(parents=True, exist_ok=True)
    line = f'bucket: {bucket}\n' if bucket else ''
    (folder / 'index.md').write_text(f'---\ngroup: {name}\n{line}{extra}---\nBody text.\n', encoding='utf-8')
    return folder


@pytest.fixture(autouse=True)
def _fresh_cache():
    storage.forget_cached_markers()
    yield
    storage.forget_cached_markers()


# ── config ───────────────────────────────────────────────────────────────────────


def test_a_storage_block_is_parsed_with_defaults():
    parsed = config.get_storage(_cfg())
    assert parsed['default_bucket'] == 'lab' and parsed['legacy'] is False
    assert parsed['buckets']['lab']['prefix'] == 'lab/' and parsed['buckets']['lab']['mode'] == 'rw'
    assert parsed['buckets']['part']['mode'] == 'ro' and parsed['buckets']['ext']['prefix'] == ''
    assert parsed['buckets']['lab']['region'] == 'us-east-1' and parsed['buckets']['lab']['holds'] == 'any'


@pytest.mark.parametrize('block, message', [
    ({'buckets': {'a': LAB, 'b': EXT}}, 'default_bucket is required'),
    ({'default_bucket': 'x', 'buckets': {'a': LAB}}, 'is not one of'),
    ({'default_bucket': 'part', 'buckets': {'part': PART}}, 'must have mode rw'),
    ({'buckets': {'Bad Name': LAB}}, 'bucket name'),
    ({'buckets': {'a': {**LAB, 'mode': 'rx'}}}, 'mode is rw or ro'),
    ({'buckets': {'a': {**LAB, 'holds': 'everything'}}}, 'holds is one of'),
    ({'buckets': {'a': {**LAB, 'bucket': ''}}}, 'bucket is required'),
    ({'buckets': {'a': {**LAB, 'colour': 'red'}}}, 'unknown key'),
    ({'buckets': {'a': {**LAB, 'prefix': 'x/../y'}}}, 'segment'),
    ({'default_bucket': 'a', 'buckets': {'a': LAB, 'b': {**LAB}}}, 'same place'),
    ({'default_bucket': 'a', 'buckets': {'a': LAB, 'b': {**LAB, 'prefix': 'z', 'endpoint': 'x.org'}}},
     'two endpoints'),
    ({'default_bucket': 'a', 'buckets': {'a': LAB}, 'extra': 1}, 'unknown key'),
    ({'buckets': {}}, 'at least one bucket'),
])
def test_a_bad_storage_block_is_refused(block, message):
    with pytest.raises(config.ConfigError, match=message):
        config.parse_storage_block(block)


def test_apply_storage_makes_the_s3_block_the_default_buckets_view():
    cfg = _cfg()
    config.apply_storage(cfg)
    assert (cfg['s3']['bucket'], cfg['s3']['prefix'], cfg['s3']['access_key_id']) == ('phys', 'lab/', 'L')
    assert config.get_s3_prefix(cfg) == 'lab/'


@pytest.mark.parametrize('s3', [{'bucket': 'other'}, {'prefix': 'elsewhere'}, {'endpoint': 'third.org'}])
def test_apply_storage_refuses_an_s3_block_that_disagrees(s3):
    cfg = {**_cfg(), 's3': s3}
    with pytest.raises(config.ConfigError):
        config.apply_storage(cfg)


def test_apply_storage_refuses_a_catalog_prefix_outside_the_default_bucket():
    cfg = {**_cfg(), 'ingest_watch': {'catalog_prefix': 'part/'}}
    with pytest.raises(config.ConfigError, match='catalog_prefix'):
        config.apply_storage(cfg)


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
    """The old key builder was ``config.get_s3_prefix(cfg) + rel`` everywhere (ant-sync's ``_s3_key``, the
    pipeline, the manifest); the legacy bucket ``home`` must give the same key for every store path, and a
    collection's ``bucket:`` line is ignored only in the sense that a legacy site has one bucket."""
    store = tmp_path / 'store'
    _collection(store, 'G')
    site_storage = storage.from_config(cfg, store)
    assert site_storage.legacy and list(site_storage.buckets) == ['home']
    for rel in STORE_PATHS:
        location = site_storage.locate(rel)
        assert location.key == config.get_s3_prefix(cfg) + rel
        assert location.bucket == 'b' and location.name == 'home' and location.writable


def test_ant_sync_keys_are_the_same_on_a_legacy_site(tmp_path):
    loader = importlib.machinery.SourceFileLoader('ant_sync_storage_test', str(REPO / 'bin/ops/ant-sync'))
    spec = importlib.util.spec_from_loader('ant_sync_storage_test', loader)
    ant_sync = importlib.util.module_from_spec(spec)
    loader.exec_module(ant_sync)
    store = tmp_path / 'store'
    _collection(store, 'G')
    for cfg in LEGACY_CONFIGS:
        ant_sync._STORAGE = None
        old = [ant_sync._s3_key(rel, cfg['s3'].get('prefix', '')) for rel in STORE_PATHS]
        ant_sync._STORAGE = storage.from_config(cfg, store)
        assert not ant_sync._multi()
        assert [ant_sync._s3_key(rel, cfg['s3'].get('prefix', '')) for rel in STORE_PATHS] == old
        assert old == [site_storage_key(cfg, store, rel) for rel in STORE_PATHS]
    # with named buckets ant-sync takes the collection's bucket
    _collection(store, 'X', bucket='ext')
    ant_sync._STORAGE = storage.from_config(_cfg(), store)
    assert ant_sync._multi()
    assert ant_sync._s3_key('G/ds.h5ad', 'ignored') == 'lab/G/ds.h5ad'
    assert (ant_sync._s3_key('X/ds.h5ad', ''), ant_sync._bucket_for('X/ds.h5ad', 'phys')) == ('X/ds.h5ad', 'ext')
    assert ant_sync._writable('X/ds.h5ad') == (True, '')
    _collection(store, 'P', bucket='part')
    assert ant_sync._writable('P/ds.h5ad') == (False, "bucket 'part' is read-only on this site")
    _collection(store, 'Q', bucket='nowhere')
    assert ant_sync._writable('Q/ds.h5ad')[0] is False
    ant_sync._STORAGE = None


class BucketsS3:
    """A listing-only fake that keeps physical buckets apart (FakeS3 has one key space)."""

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


def test_ant_sync_lists_each_named_bucket_and_keeps_only_its_own_collections(tmp_path):
    loader = importlib.machinery.SourceFileLoader('ant_sync_listed_test', str(REPO / 'bin/ops/ant-sync'))
    spec = importlib.util.spec_from_loader('ant_sync_listed_test', loader)
    ant_sync = importlib.util.module_from_spec(spec)
    loader.exec_module(ant_sync)
    store = tmp_path / 'store'
    _collection(store, 'LabG')
    _collection(store, 'ExtG', bucket='ext')
    _collection(store, 'PartG', bucket='part')
    nested = {**LAB, 'prefix': 'lab/inner'}
    ant_sync._STORAGE = storage.from_config(_cfg(lab=LAB, part=PART, ext=EXT, inner=nested), store)
    client = BucketsS3({
        ('phys', 'lab/LabG/a.h5ad'): 1, ('phys', 'lab/_catalog/manifest.json'): 2, ('phys', 'lab/root.tsv'): 3,
        ('phys', 'lab/ExtG/stale.h5ad'): 4,        # ExtG lives in ext: a copy below lab/ is not this store's
        ('phys', 'lab/inner/X/x.h5ad'): 5,          # the nested bucket's key, listed there, not under lab
        ('phys', 'lab/Unknown/u.h5ad'): 6,          # no such collection here: the default bucket, kept
        ('phys', 'part/PartG/p.h5ad'): 7, ('phys', 'part/LabG/wrong.h5ad'): 8,
        ('ext', 'ExtG/e.h5ad'): 9, ('ext', 'LabG/wrong.h5ad'): 10,
        ('phys', 'other-site/G/z.h5ad'): 11,
    })
    foreign = {}
    listed = dict(ant_sync._listed(client, 'ignored', 'ignored', foreign))
    assert {rel: entry['Size'] for rel, entry in listed.items()} == {
        'LabG/a.h5ad': 1, '_catalog/manifest.json': 2, 'root.tsv': 3, 'Unknown/u.h5ad': 6, 'PartG/p.h5ad': 7,
        'ExtG/e.h5ad': 9}
    assert sorted(client.listed) == [('ext', ''), ('phys', 'lab/'), ('phys', 'lab/inner/'), ('phys', 'part/')]
    assert sum(foreign.values()) >= 1
    ant_sync._STORAGE = None


def site_storage_key(cfg, store, rel):
    return storage.from_config(cfg, store).locate(rel).key


def test_a_site_without_s3_has_no_bucket(tmp_path):
    site_storage = storage.from_config({}, tmp_path)
    assert not site_storage.enabled and site_storage.locate('G/x.h5ad') is None


def test_from_s3_block_is_the_legacy_bucket():
    site_storage = storage.from_s3_block({'bucket': 'b', 'prefix': 'p'})
    assert site_storage.legacy and site_storage.default.key('G/x') == 'p/G/x'
    assert not storage.from_s3_block(None).enabled


# ── collections ─────────────────────────────────────────────────────────────────


def test_locate_follows_the_collections_bucket_and_site_paths_stay_in_the_default(tmp_path):
    store = tmp_path / 'store'
    _collection(store, 'LabG')
    _collection(store, 'ExtG', bucket='ext')
    _collection(store, 'PartG', bucket='part')
    _collection(store, 'LostG', bucket='gone')
    site_storage = storage.from_config(_cfg(), store)
    assert site_storage.locate('LabG/ds.h5ad').url == 's3://phys/lab/LabG/ds.h5ad'
    assert site_storage.locate('ExtG/ds.h5ad').url == 's3://ext/ExtG/ds.h5ad'
    part = site_storage.locate('PartG/ds.h5ad')
    assert (part.key, part.name, part.writable) == ('part/PartG/ds.h5ad', 'part', False)
    for rel in ('_catalog/manifest.json', 'root.tsv', '_library/x.pdf'):
        assert site_storage.locate(rel).bucket == 'phys' and site_storage.locate(rel).key == 'lab/' + rel
    with pytest.raises(storage.BucketNotConfigured) as caught:
        site_storage.locate('LostG/ds.h5ad')
    assert caught.value.code == 'bucket_not_configured' and caught.value.name == 'gone'
    with pytest.raises(storage.StorageError):
        site_storage.locate('../etc/passwd')
    assert site_storage.collections_by_bucket() == {'ext': ['ExtG'], 'gone': ['LostG'], 'lab': ['LabG'],
                                                    'part': ['PartG']}
    assert site_storage.bucket_of('ExtG') == 'ext' and site_storage.bucket_of('') == 'lab'


def test_bucket_of_sees_an_edited_index_md(tmp_path):
    folder = _collection(tmp_path, 'G')
    assert storage.bucket_of(folder, 'lab') == 'lab'
    (folder / 'index.md').write_text('---\ngroup: G\nbucket: ext\nextra: longer than before\n---\n')
    assert storage.bucket_of(folder, 'lab') == 'ext'


def test_resolve_key_takes_the_longest_prefix():
    site_storage = storage.from_config(_cfg(lab=LAB, nested={**LAB, 'prefix': 'lab/inner'}))
    assert site_storage.resolve_key('phys', 'lab/inner/x').name == 'nested'
    assert site_storage.resolve_key('phys', 'lab/x').name == 'lab'
    assert site_storage.resolve_key('phys', 'other/x') is None
    assert site_storage.resolve_key('ext', 'x') is None


def test_is_copy_and_may_write(tmp_path):
    store = tmp_path / 'store'
    _collection(store, 'LabG')
    _collection(store, 'PartG', bucket='part')
    _collection(store, 'LostG', bucket='gone')
    site_storage = storage.from_config(_cfg(), store)
    own = store / 'LabG' / 'ds.md'
    own.write_text('---\nid: ds\n---\n')
    copied = store / 'LabG' / 'copied.md'
    copied.write_text('---\nid: copied\nsource:\n  site: partner\n  bucket: part\n---\n')
    assert not storage.is_copy(own) and storage.is_copy(copied)
    assert storage.may_write(own, storage=site_storage)
    assert 'copied from site partner' in storage.write_refusal(copied, storage=site_storage)
    (store / 'PartG' / 'ds.md').write_text('---\nid: ds\n---\n')
    assert 'mode ro' in storage.write_refusal(store / 'PartG' / 'ds.md', storage=site_storage)
    (store / 'LostG' / 'ds.md').write_text('---\nid: ds\n---\n')
    assert 'does not name' in storage.write_refusal(store / 'LostG' / 'ds.md', storage=site_storage)
    assert storage.is_copy(tmp_path / 'missing.md') is False


# ── markers ─────────────────────────────────────────────────────────────────────


def _bucket(**overrides):
    return storage.Bucket(**{'name': 'lab', 'bucket': 'phys', 'prefix': 'lab/', **overrides})


def test_marker_verdicts():
    bucket = _bucket()
    ok = storage.parse_marker(storage.marker_body('lab', 'lab-site'))
    assert storage.marker_verdict(ok, bucket, 'lab-site').code == 'ok'
    assert storage.marker_verdict(ok, bucket, 'other').code == 'other_writer'
    assert storage.marker_verdict(ok, bucket, '').code == 'other_writer'
    assert storage.marker_verdict(ok, _bucket(name='lab2'), 'lab-site').code == 'wrong_name'
    assert storage.parse_marker(b'{not json').status == 'invalid'
    assert storage.parse_marker(json.dumps({'format': 'x'}).encode()).status == 'invalid'
    assert storage.parse_marker(json.dumps({'format': storage.MARKER_FORMAT, 'name': 'lab'}).encode()).status \
        == 'invalid'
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
    with pytest.raises(storage.StorageError, match='mode ro'):
        storage.init_bucket(s3, _bucket(mode='ro', prefix='x/'), 'lab-site')
    with pytest.raises(storage.StorageError, match='no name'):
        storage.init_bucket(s3, _bucket(prefix='y/'), '')
    with pytest.raises(storage.StorageError):
        storage.init_bucket(BrokenS3(), _bucket(prefix='z/'), 'lab-site')


def test_marker_report_levels(tmp_path):
    s3 = FakeS3()
    s3.put('lab/_anthive_bucket.json', storage.marker_body('lab', 'lab-site'))
    s3.put('part/_anthive_bucket.json', storage.marker_body('part', 'partner'))
    s3.put('_anthive_bucket.json', storage.marker_body('ext', 'someone'))     # ext: rw here, other writer
    rows = {name: (level, verdict.code) for level, name, verdict in
            storage.marker_report(storage.from_config(_cfg(), tmp_path), s3)}
    assert rows == {'lab': ('info', 'ok'), 'part': ('info', 'other_writer'), 'ext': ('error', 'other_writer')}
    storage.forget_cached_markers()
    s3.objects.pop('lab/_anthive_bucket.json')
    s3.objects.pop('part/_anthive_bucket.json')
    rows = {name: (level, verdict.code) for level, name, verdict in
            storage.marker_report(storage.from_config(_cfg(), tmp_path), s3)}
    assert rows['lab'] == ('warning', 'missing') and rows['part'] == ('info', 'missing')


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


class Recorder(FakeS3):
    def __init__(self, label):
        super().__init__()
        self.label = label

    def create_multipart_upload(self, **kwargs):
        self.calls.append(('create_multipart_upload', kwargs.get('Key')))
        return {'UploadId': 'u'}


def test_the_router_sends_each_bucket_to_its_key_pair_and_refuses_ro_writes(tmp_path):
    made = []

    def factory(bucket):
        client = Recorder(bucket.access_key_id)
        made.append(client)
        return client

    router = storage.router(storage.from_config(_cfg(), tmp_path), client_factory=factory)
    assert sorted(client.label for client in made) == ['E', 'L', 'P']
    assert router.client_for('phys', 'lab/G/x').label == 'L'
    assert router.client_for('phys', 'part/G/x').label == 'P'
    assert router.client_for('ext', 'G/x').label == 'E'
    assert router.default.label == 'L'
    router.put_object(Bucket='phys', Key='lab/G/x', Body=b'1')
    attempts = [
        lambda: router.put_object(Bucket='phys', Key='part/G/x', Body=b'1'),
        lambda: router.delete_object(Bucket='phys', Key='part/G/x'),
        lambda: router.delete_objects(Bucket='phys', Delete={'Objects': [{'Key': 'part/G/x'}]}),
        lambda: router.copy_object(Bucket='phys', Key='part/G/y', CopySource={'Bucket': 'phys', 'Key': 'lab/G/x'}),
        lambda: router.upload_file(str(tmp_path), 'phys', 'part/G/z'),
        lambda: router.create_multipart_upload(Bucket='phys', Key='part/G/m'),
        lambda: router.generate_presigned_url('put_object', Params={'Bucket': 'phys', 'Key': 'part/G/p'}),
    ]
    for attempt in attempts:
        with pytest.raises(s3_router.ReadOnlyBucket):
            attempt()
    part_client = next(client for client in made if client.label == 'P')
    assert part_client.calls == []


def test_one_key_pair_gives_one_client(tmp_path):
    made = []
    shared = {**PART, 'access_key_id': 'L', 'secret_access_key': 'LS'}
    storage.router(storage.from_config(_cfg(lab=LAB, part=shared), tmp_path),
                   client_factory=lambda bucket: made.append(bucket.name) or Recorder(bucket.name))
    assert made == ['lab']


# ── ant storage stamp ───────────────────────────────────────────────────────────


def test_stamp_adds_one_line_and_leaves_the_rest(tmp_path):
    store = tmp_path / 'store'
    folder = store / 'G'
    folder.mkdir(parents=True)
    original = ('---\n# a comment the YAML round trip would drop\ngroup: G\ngroup_id: g\n'
                'authors: [A, "B"]\n---\nBody with: colons.\n')
    (folder / 'index.md').write_text(original)
    _collection(store, 'Has', bucket='ext')
    (store / 'NoIndex').mkdir()
    (store / '_staging').mkdir()
    (store / 'Broken').mkdir()
    (store / 'Broken' / 'index.md').write_text('---\n: [unclosed\n---\n')
    plan = storage.stamp_plan(store, 'lab')
    actions = {item.collection: item.action for item in plan}
    assert actions == {'Broken': 'skip', 'G': 'stamp', 'Has': 'has', 'NoIndex': 'skip'}
    changed = storage.stamp_apply(store, plan)
    assert changed == [folder / 'index.md']
    after = (folder / 'index.md').read_text()
    added = [line for line in after.splitlines() if line not in original.splitlines()]
    assert added == ['bucket: lab']
    assert after.replace('bucket: lab\n', '') == original
    assert storage.declared_bucket(folder) == 'lab'
    assert storage.stamp_plan(store, 'lab')[2].action == 'has'


# ── analytics ───────────────────────────────────────────────────────────────────


def test_duckdb_secrets_one_unscoped_or_one_per_bucket():
    single = analytics.s3_secret_statements({'bucket': 'b', 'access_key_id': 'K', 'secret_access_key': 'S'})
    assert [name for name, _fields in single] == ['_s3']
    assert 'SCOPE' not in ' '.join(str(field) for field in single[0][1])
    site_storage = storage.from_config(_cfg(lab=LAB, ext=EXT))
    blocks = [dict(bucket.s3_block(), scope=bucket.scope) for bucket in site_storage.buckets.values()]
    scoped = analytics.s3_secret_statements(blocks)
    assert [name for name, _fields in scoped] == ['_s3_0', '_s3_1']
    rendered = ' '.join(str(fields) for _name, fields in scoped)
    assert 's3://phys/lab/' in rendered and 's3://ext/' in rendered


def test_the_artefact_service_presigns_in_the_collections_bucket(tmp_path):
    """Artefact downloads (lib/artefacts.py) HEAD and presign the key of the artefact's collection bucket."""
    from pathlib import PurePosixPath

    import artefacts
    store = tmp_path / 'store'
    _collection(store, 'ExtG', bucket='ext')
    site_storage = storage.from_config(_cfg(), store)
    rel = PurePosixPath('ExtG/static/artefacts/int/figure/v/v1/files/v.png')
    settings = {'bucket': 'phys', 'catalog_prefix': 'lab/', 's3_readable': True}
    plain = artefacts.ArtefactService(store, settings)
    assert plain.object_place(rel) == ('phys', 'lab/' + str(rel)) and plain.object_key(rel) == 'lab/' + str(rel)

    def locate(path):
        location = site_storage.locate(path)
        return location.bucket, location.key
    named = artefacts.ArtefactService(store, settings, locate=locate)
    assert named.object_place(rel) == ('ext', str(rel))


def test_share_with_dataset_wins_over_collection(tmp_path):
    import storage as storage_module

    group = tmp_path / 'Group'
    group.mkdir()
    (group / 'index.md').write_text('---\ngroup: Group\nshare_with: [anthive, other]\n---\n')
    (group / 'a.md').write_text('---\ntitle: a\n---\n')
    (group / 'b.md').write_text('---\ntitle: b\nshare_with: []\n---\n')
    (group / 'c.md').write_text('---\ntitle: c\nshare_with: anthive\n---\n')
    assert storage_module.share_with_of(group / 'a.md') == ['anthive', 'other']
    assert storage_module.share_with_of(group / 'b.md') == []
    assert storage_module.share_with_of(group / 'c.md') == ['anthive']
    (group / 'index.md').write_text('---\ngroup: Group\n---\n')
    assert storage_module.share_with_of(group / 'a.md') == []

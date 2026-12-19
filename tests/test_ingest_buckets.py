"""The ingest pipeline on a site with named buckets (doc/DESIGN_multi_bucket.md): a new collection is published
into the default bucket and its index.md names it, an existing collection in another writable bucket is
published there, and a collection in a read-only or unconfigured bucket is never written (needs_decision, no
S3 write). The watcher, pipeline and fakes of tests/test_ingest_watch.py; the gate reads a temporary config.
"""
from __future__ import annotations

import dataclasses
import json

import pytest
import yaml

import storage
from tests.ingest_watch_helpers import BUCKET, CATALOG, PREFIX
from tests.test_ingest_watch import Env


@pytest.fixture
def env(tmp_path, monkeypatch):
    environment = Env(tmp_path)
    cfg = {
        'h5adstore': str(environment.store), 'state_dir': str(tmp_path / 'state'),
        'datasets_deposit_site_id': 'lab-site',
        'ingest_watch': {'prefix': PREFIX, 'catalog_prefix': CATALOG},
        'storage': {'default_bucket': 'lab', 'buckets': {
            'lab': {'bucket': BUCKET, 'prefix': CATALOG},
            'part': {'bucket': BUCKET, 'prefix': 'part', 'mode': 'ro'},
            'ext': {'bucket': 'ext', 'prefix': ''}}},
    }
    path = tmp_path / 'anthive.yaml'
    path.write_text(yaml.safe_dump(cfg))
    monkeypatch.setenv('ANTHIVE_CONFIG', str(path))
    import config
    site_storage = storage.from_config(config.load_config(), environment.store)
    environment.pipeline.config = dataclasses.replace(environment.pipeline.config, storage=site_storage)
    storage.forget_cached_markers()
    return environment


def _collection(env, name: str, bucket: str) -> None:
    folder = env.store / name
    folder.mkdir()
    (folder / 'index.md').write_text(f'---\ngroup: {name}\ngroup_id: {name.lower()}\nbucket: {bucket}\n---\n')


def _writes(env):
    return [key for call, key in env.s3.calls if call in ('upload', 'put', 'copy')]


def test_a_new_collection_goes_to_the_default_bucket_and_names_it(env):
    env.deposit()
    assert env.poll_twice() == {'live': 1}
    assert storage.declared_bucket(env.store / 'WatchTest2026') == 'lab'
    assert f'{CATALOG}WatchTest2026/micro.h5ad' in env.s3.objects
    assert not [key for key in _writes(env) if key.startswith('part/')]


def test_a_collection_in_a_read_only_bucket_is_never_written(env):
    _collection(env, 'WatchTest2026', 'part')
    env.deposit()
    assert env.poll_twice() == {'needs_decision': 1}
    row = env.row(f'{PREFIX}WatchTest2026/micro.h5ad')
    assert 'reads only' in json.dumps(row, default=str)
    assert not [key for key in _writes(env) if not key.startswith(PREFIX)]
    assert not (env.store / 'WatchTest2026' / 'micro.h5ad').exists()


def test_a_collection_in_an_unconfigured_bucket_is_never_written(env):
    _collection(env, 'WatchTest2026', 'gone')
    env.deposit()
    assert env.poll_twice() == {'needs_decision': 1}
    assert not [key for key in _writes(env) if not key.startswith(PREFIX)]


def test_an_existing_collection_in_another_writable_bucket_is_published_there(env):
    _collection(env, 'WatchTest2026', 'ext')
    env.deposit(with_seeds=False)
    assert env.poll_twice() == {'live': 1}
    assert 'WatchTest2026/micro.h5ad' in env.s3.objects                  # bucket ext, prefix ''
    assert f'{CATALOG}WatchTest2026/micro.h5ad' not in env.s3.objects
    assert storage.declared_bucket(env.store / 'WatchTest2026') == 'ext'

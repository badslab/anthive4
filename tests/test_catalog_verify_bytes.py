"""GitLab #53: the catalog copy is verified by its bytes (the ETag S3 computed), not by our own metadata.

``_upload`` writes ``x-amz-meta-sha256`` itself, so a matching value proves nothing about what S3
stored. These tests keep the metadata and change the stored bytes: the copy must not verify and the
incoming objects must not be deleted.
"""
from __future__ import annotations

import hashlib

import ingest_pipeline
from s3_etag import adjusted_part_size, multipart_etag, sha256_and_etags
from tests.ingest_watch_helpers import CATALOG, sha_of
from tests.test_ingest_watch import Env, _live_v1


def _catalog_env(tmp_path):
    env = Env(tmp_path)
    _live_v1(env)
    store_h5ad = env.store / 'WatchTest2026' / 'micro.h5ad'
    key = f'{CATALOG}WatchTest2026/micro.h5ad'
    item = type('I', (), {'rel_dir': 'WatchTest2026'})()
    return env, store_h5ad, key, item


def test_matching_sha256_metadata_with_other_bytes_is_not_verified(tmp_path):
    env, store_h5ad, key, item = _catalog_env(tmp_path)
    sha = sha_of(store_h5ad)
    env.s3.put(key, store_h5ad.read_bytes()[::-1], metadata={'sha256': sha})   # same size, our metadata, other bytes
    outcome = ingest_pipeline.Outcome()
    assert env.pipeline._verify_catalog(item, store_h5ad, sha, outcome) is False
    assert any('not verified' in warning for warning in outcome.warnings)


def test_matching_sha256_metadata_with_the_same_bytes_is_verified(tmp_path):
    env, store_h5ad, key, item = _catalog_env(tmp_path)
    sha = sha_of(store_h5ad)
    env.s3.put(key, store_h5ad.read_bytes(), metadata={'sha256': sha})
    assert env.pipeline._verify_catalog(item, store_h5ad, sha, ingest_pipeline.Outcome()) is True


def test_multipart_etag_for_the_pipeline_part_size_is_verified(tmp_path):
    env, store_h5ad, key, item = _catalog_env(tmp_path)
    sha = sha_of(store_h5ad)
    env.s3.put(key, store_h5ad.read_bytes(), metadata={'sha256': sha})
    part = adjusted_part_size(store_h5ad.stat().st_size, ingest_pipeline.MULTIPART_THRESHOLD)
    env.s3.objects[key]['etag'] = multipart_etag(store_h5ad, part)
    assert env.pipeline._verify_catalog(item, store_h5ad, sha, ingest_pipeline.Outcome()) is True


def test_other_sha256_metadata_still_refuses(tmp_path):
    env, store_h5ad, key, item = _catalog_env(tmp_path)
    env.s3.put(key, store_h5ad.read_bytes(), metadata={'sha256': '0' * 64})
    assert env.pipeline._verify_catalog(item, store_h5ad, sha_of(store_h5ad), ingest_pipeline.Outcome()) is False


def test_corrupt_upload_with_our_metadata_deletes_nothing(tmp_path):
    env = Env(tmp_path)
    env.s3.corrupt_upload = True            # metadata kept (sha256 as _upload set it), bytes reversed
    keys = env.deposit()
    assert env.poll_twice() == {'live': 1}
    assert env.row(keys['h5ad'])['catalog_verified'] == 0
    assert not env.s3.deleted


def test_one_read_gives_sha256_and_both_etags(tmp_path):
    for size in (0, 1, 5 * 1024 * 1024, 5 * 1024 * 1024 + 7, 11 * 1024 * 1024):
        path = tmp_path / f'blob{size}'
        data = hashlib.sha256(str(size).encode()).digest() * (size // 32 + 1)
        path.write_bytes(data[:size])
        sha, single, multi = sha256_and_etags(path, 5 * 1024 * 1024)
        assert sha == hashlib.sha256(data[:size]).hexdigest()
        assert single == hashlib.md5(data[:size]).hexdigest()  # noqa: S324
        assert multi == multipart_etag(path, 5 * 1024 * 1024)


def test_adjusted_part_size_follows_boto3():
    mib = 1024 * 1024
    assert adjusted_part_size(10 * mib, 1 * mib) == 5 * mib                 # raised to the 5 MiB minimum
    assert adjusted_part_size(10 * mib, 256 * mib) == 256 * mib
    assert adjusted_part_size(10001 * 256 * mib, 256 * mib) == 512 * mib     # doubled to fit 10,000 parts

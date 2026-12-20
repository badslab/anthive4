"""``ant storage move``, ``drop-old`` and ``drop-collection`` against a real S3 server, a local MinIO
(doc/DESIGN_multi_bucket.md, phase 2). Fixtures and server come from ``tests/test_multi_bucket_minio.py``; the
tests skip without a MinIO binary (``ANTHIVE_MINIO_BIN``).

One site with the named buckets ``ba`` (default) and ``bb`` side by side in one physical bucket, ``bx`` at the
root of a second physical bucket and ``frozen`` (mode ro) below ``frozen/``. The scenarios run the real command
line tool and compare every other object by ETag, size and modification time.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from test_multi_bucket_minio import (MINIO_BIN, _fresh_marker_cache, _site, minio, world)  # noqa: F401

pytestmark = pytest.mark.skipif(not MINIO_BIN or not Path(MINIO_BIN).is_file(),
                                reason='no MinIO server binary (set ANTHIVE_MINIO_BIN or put minio on PATH)')

STORAGE = 'bin/ops/ant-storage'


def _mover(world):
    block = world.storage_block('ba', {'ba': (world.phys, 'a', 'rw'), 'bb': (world.phys, 'b', 'rw'),
                                       'bx': (world.ext, '', 'rw'), 'frozen': (world.phys, 'frozen', 'ro')})
    site = _site(world.base, 'mover', block, groups=(('G1', 'ba'), ('G2', 'ba'), ('G3', 'bb')))
    for name in ('ba', 'bb', 'bx'):
        site.run(STORAGE, 'init-bucket', name)
    site.push()
    world.s3.put_object(Bucket=world.phys, Key='a/G1x/ds.h5ad', Body=b'a collection with a common name prefix')
    world.s3.put_object(Bucket=world.phys, Key='other/keep.txt', Body=b'another prefix')
    return site


def _body(world, physical: str, key: str) -> bytes:
    return world.s3.get_object(Bucket=physical, Key=key)['Body'].read()


def _bucket_line(site, group: str) -> str:
    return next(line for line in (site.store / group / 'index.md').read_text().splitlines()
                if line.startswith('bucket:'))


def _unchanged(before: dict, after: dict, except_prefixes=()) -> None:
    kept = {key: value for key, value in before.items() if not key.startswith(tuple(except_prefixes))}
    assert {key: after.get(key) for key in kept} == kept


def test_move_between_named_buckets_of_one_physical_bucket_and_to_another_physical_bucket(world):
    site = _mover(world)
    before_phys, before_ext = world.snapshot(world.phys), world.snapshot(world.ext)
    old_keys = sorted(key for key in before_phys if key.startswith('a/G1/'))
    assert old_keys

    assert site.run(STORAGE, 'move', 'G1', '--to', 'bb').returncode == 0           # dry run
    assert world.snapshot(world.phys) == before_phys and _bucket_line(site, 'G1') == 'bucket: ba'

    out = site.run(STORAGE, 'move', 'G1', '--to', 'bb', '--apply', '--no-commit').stdout
    assert f'copied {len(old_keys)} object(s)' in out and _bucket_line(site, 'G1') == 'bucket: bb'
    after = world.snapshot(world.phys)
    for key in old_keys:
        new_key = 'b/' + key[2:]
        assert _body(world, world.phys, new_key) == _body(world, world.phys, key)
        assert after[key] == before_phys[key]                                          # the old copy is untouched
    _unchanged(before_phys, after)
    assert world.snapshot(world.ext) == before_ext
    moves = json.loads((site.root / 'state' / 'storage_moves.json').read_text())
    assert moves['G1']['from'] == 'ba' and moves['G1']['to'] == 'bb'

    # a rerun is a no-op: nothing is written, every ETag and time stays
    again = world.snapshot(world.phys)
    assert 'already' in site.run(STORAGE, 'move', 'G1', '--to', 'bb', '--apply', '--no-commit').stdout
    assert world.snapshot(world.phys) == again

    # to a separate physical bucket: the keys lose the prefix
    site.run(STORAGE, 'move', 'G2', '--to', 'bx', '--apply', '--no-commit')
    ext_keys = sorted(world.snapshot(world.ext))
    assert 'G2/ds.h5ad' in ext_keys and 'G2/ds.layer.counts.by_gene.parquet' in ext_keys
    assert _body(world, world.ext, 'G2/ds.h5ad') == _body(world, world.phys, 'a/G2/ds.h5ad')
    assert _bucket_line(site, 'G2') == 'bucket: bx'
    # markers and collections agree; the only errors are this layout's prefixes (ba, bb and frozen in one
    # physical bucket), which `ant storage check` reports since 2.54.1 and the move itself still handles
    checked = site.run(STORAGE, 'check', check=False)
    errors = [line for line in checked.stdout.splitlines() if line.startswith(('ERROR', 'WARNING'))]
    assert checked.returncode == 1 and errors
    assert all(line.endswith(('[bucket_prefix_not_allowed]', '[bucket_shared_physical]')) for line in errors), errors


def test_an_interrupted_move_resumes_without_recopying(world):
    site = _mover(world)
    victim = 'a/G1/ds.layer.counts.by_gene.parquet'
    world.s3.copy_object(Bucket=world.phys, Key='b/G1/ds.h5ad', CopySource={'Bucket': world.phys,
                                                                           'Key': 'a/G1/ds.h5ad'})
    partial = world.snapshot(world.phys, 'b/G1/')
    site.run(STORAGE, 'move', 'G1', '--to', 'bb', '--apply', '--no-commit')
    final = world.snapshot(world.phys, 'b/G1/')
    assert victim.replace('a/', 'b/', 1) in final and len(final) >= 2
    assert final['b/G1/ds.h5ad'][0] == partial['b/G1/ds.h5ad'][0]                 # the early copy was not redone
    assert world.snapshot(world.phys, 'b/G1/ds.h5ad')['b/G1/ds.h5ad'][2] == partial['b/G1/ds.h5ad'][2]


def test_a_move_refuses_a_read_only_target_and_changes_nothing(world):
    site = _mover(world)
    before = world.snapshot(world.phys)
    refused = site.run(STORAGE, 'move', 'G1', '--to', 'frozen', '--apply', check=False)
    assert refused.returncode == 1 and 'mode ro' in refused.stderr
    assert world.snapshot(world.phys) == before and _bucket_line(site, 'G1') == 'bucket: ba'


def test_drop_old_removes_only_the_old_collections_keys(world):
    site = _mover(world)
    site.run(STORAGE, 'move', 'G1', '--to', 'bb', '--apply', '--no-commit')
    before = world.snapshot(world.phys)
    old_keys = {key for key in before if key.startswith('a/G1/')}
    assert site.run(STORAGE, 'drop-old', 'G1', '--approved-by', 'Tester').returncode == 0
    assert world.snapshot(world.phys) == before                                    # dry run
    out = site.run(STORAGE, 'drop-old', 'G1', '--approved-by', 'Tester', '--apply').stdout
    assert f'deleted {len(old_keys)} object(s)' in out
    after = world.snapshot(world.phys)
    assert set(before) - set(after) == old_keys
    _unchanged(before, after, except_prefixes=('a/G1/',))                          # a/G1x, a/G2, b/, other/ intact
    assert 'a/G1x/ds.h5ad' in after and 'other/keep.txt' in after and 'a/G2/ds.h5ad' in after
    assert json.loads((site.root / 'state' / 'storage_moves.json').read_text()) == {}
    audit = [json.loads(line) for line in (site.root / 'state' / 'storage_audit.jsonl').read_text().splitlines()]
    assert [line['action'] for line in audit] == ['move', 'drop-old'] and audit[1]['approved_by'] == 'Tester'
    assert site.run(STORAGE, 'drop-old', 'G1', '--approved-by', 'Tester', check=False).returncode == 1


def test_drop_old_refuses_when_the_new_copy_differs(world):
    site = _mover(world)
    site.run(STORAGE, 'move', 'G1', '--to', 'bb', '--apply', '--no-commit')
    world.s3.put_object(Bucket=world.phys, Key='b/G1/ds.h5ad', Body=b'someone changed it')
    before = world.snapshot(world.phys)
    refused = site.run(STORAGE, 'drop-old', 'G1', '--approved-by', 'Tester', '--apply', check=False)
    assert refused.returncode == 1 and 'nothing deleted' in refused.stderr
    assert world.snapshot(world.phys) == before


def test_drop_collection_refuses_a_live_collection_and_a_read_only_bucket(world):
    site = _mover(world)
    before = world.snapshot(world.phys)
    live = site.run(STORAGE, 'drop-collection', 'G1', '--bucket', 'ba', '--approved-by', 'Tester', '--apply',
                    check=False)
    assert live.returncode == 1 and 'still in the store' in live.stderr
    frozen = site.run(STORAGE, 'drop-collection', 'G1', '--bucket', 'frozen', '--approved-by', 'Tester',
                      '--apply', check=False)
    assert frozen.returncode == 1 and 'mode ro' in frozen.stderr
    assert world.snapshot(world.phys) == before


def test_drop_collection_deletes_exactly_the_collections_keys(world):
    site = _mover(world)
    shutil.rmtree(site.store / 'G3')
    before = world.snapshot(world.phys)
    doomed = {key for key in before if key.startswith('b/G3/')}
    assert doomed
    dry = site.run(STORAGE, 'drop-collection', 'G3', '--bucket', 'bb', '--approved-by', 'Tester').stdout
    assert f'{len(doomed)} object(s)' in dry and world.snapshot(world.phys) == before
    out = site.run(STORAGE, 'drop-collection', 'G3', '--bucket', 'bb', '--approved-by', 'Tester', '--apply').stdout
    assert f'deleted {len(doomed)} object(s)' in out
    after = world.snapshot(world.phys)
    assert set(before) - set(after) == doomed
    _unchanged(before, after, except_prefixes=('b/G3/',))
    assert 'b/_anthive_bucket.json' in after
    line = json.loads((site.root / 'state' / 'storage_audit.jsonl').read_text().splitlines()[-1])
    assert (line['action'], line['collection'], line['approved_by'], line['deleted']) == \
        ('drop-collection', 'G3', 'Tester', len(doomed))


def test_drop_collection_of_a_leftover_copy_after_a_move(world):
    site = _mover(world)
    site.run(STORAGE, 'move', 'G2', '--to', 'bx', '--apply', '--no-commit')
    before = world.snapshot(world.phys)
    old_keys = {key for key in before if key.startswith('a/G2/')}
    site.run(STORAGE, 'drop-collection', 'G2', '--bucket', 'ba', '--approved-by', 'Tester', '--apply')
    after = world.snapshot(world.phys)
    assert set(before) - set(after) == old_keys
    assert 'G2/ds.h5ad' in world.snapshot(world.ext)
    assert json.loads((site.root / 'state' / 'storage_moves.json').read_text()) == {}

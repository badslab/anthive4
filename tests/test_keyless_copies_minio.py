"""Keyless containers with copied datasets, end to end against a local MinIO (doc/DEPLOY_CONTAINERS.md,
"Keyless containers (host-side sync)"; doc/DESIGN_multi_bucket.md).

Layout, one physical bucket per named bucket, each used from its root: ``part-*`` is the owner site's bucket
``part`` (written by part-site), ``mine-*`` is the reader's own bucket ``mine``. The reader's HOST config names
both (``part`` with mode ro); the reader's container config names none (S3 off). The scenarios run the real
command line tools (``ant-share``, ``ant-sync``) with the host config and ant-serve's registry scan with the
container config:

- ``ant sync pull --include-copies`` brings the copy's duckdb, h5ad and layer parquet from the owner's bucket,
  checked against the ``source:`` block; without the flag the copy is skipped as before;
- an owner change since the copy is refused (nothing placed, exit 1) until ``ant share copy --update``, after
  which the new file replaces the old one by rename (a hard link of the old file keeps its bytes);
- ``ant share status --write-status`` writes the statuses the keyless api shows admins in ``data_location``.

Nothing is ever written to the owner's bucket by the reader: every scenario compares the owner's objects
(keys, ETags, sizes, LastModified) before and after. Skips without a MinIO binary (``ANTHIVE_MINIO_BIN``).
"""
from __future__ import annotations

import json
import os

from pathlib import Path

import pytest

from test_multi_bucket_minio import (MINIO_BIN, ROOT_PASSWORD, ROOT_USER, Site, World, _bucket_block,  # noqa: F401
                                     _fresh_marker_cache, _site, _write_dataset, minio)

pytestmark = pytest.mark.skipif(not MINIO_BIN or not Path(MINIO_BIN).is_file(),
                                reason='no MinIO server binary (set ANTHIVE_MINIO_BIN or put minio on PATH)')

import uuid  # noqa: E402

import storage  # noqa: E402


@pytest.fixture()
def buckets(minio, tmp_path):
    tag = uuid.uuid4().hex[:10]
    s3 = minio.client()
    part, mine = f'part-{tag}', f'mine-{tag}'
    for name in (part, mine):
        s3.create_bucket(Bucket=name)
    world = World(minio, s3, part, mine, '', base=tmp_path)
    return world


def _block(world: World, buckets: dict, default: str) -> str:
    lines = f"storage:\n  default_bucket: {default}\n  buckets:\n"
    for name, (physical, mode) in buckets.items():
        lines += f"    {name}:\n" + _bucket_block(world.server.endpoint, physical, '', mode)
    return lines


def _owner(world: World) -> Site:
    """part-site holds PartG/ds (h5ad, duckdb, a layer parquet, its .h5ad.mus) in bucket part, shared with
    read-site."""
    part = _site(world.base, 'part-site', _block(world, {'part': (world.phys, 'rw')}, 'part'))
    md = _write_dataset(part.store / 'PartG', 'ds', b'h5ad-v1:' + os.urandom(4096), 'part')
    md.write_text(md.read_text().replace('version: 1.0.0\n', 'version: 1.0.0\nshare_with: [read-site]\n'))
    (part.store / 'PartG' / 'ds.duckdb').write_bytes(b'duckdb-v1:' + os.urandom(4096))
    (part.store / 'PartG' / 'ds.h5ad.mus').write_text('access=internal\nagreement=vib\n')
    part.run('bin/ops/ant-storage', 'init-bucket', 'part')
    part.push()
    return part


def _reader(world: World, part: Site) -> Site:
    """The reader's host config (its own bucket mine and the owner's part, ro) with a copy of PartG/ds."""
    reader = _site(world.base, 'read-site', _block(world, {'mine': (world.ext, 'rw'), 'part': (world.phys, 'ro')},
                                                   'mine'))
    reader.run('bin/ops/ant-share', 'copy', 'partg/ds', '--from', str(part.store), '--site', 'part-site',
               '--no-commit')
    assert 'source:' in (reader.store / 'PartG' / 'ds.md').read_text()
    return reader


def _pull(reader: Site, *flags: str, check: bool = True):
    return reader.run('bin/ops/ant-sync', 'pull', '--no-library', '--no-artefacts', '--include-duckdb', *flags,
                      check=check)


def _owner_objects(world: World, part: Site) -> dict:
    body = world.s3.get_object(Bucket=world.phys, Key='PartG/ds.duckdb')['Body'].read()
    assert body == (part.store / 'PartG' / 'ds.duckdb').read_bytes()
    return world.snapshot(world.phys)


def test_without_the_flag_a_copy_is_skipped_and_with_it_pulled_and_checked(buckets):
    world = buckets
    part = _owner(world)
    reader = _reader(world, part)
    before = _owner_objects(world, part)
    mus_before = (reader.store / 'PartG' / 'ds.h5ad.mus').read_text()
    md_before = (reader.store / 'PartG' / 'ds.md').read_text()

    skipped = _pull(reader)
    assert "SKIP PartG/ds: copied from another site" in skipped.stdout
    assert not (reader.store / 'PartG' / 'ds.duckdb').exists() and not (reader.store / 'PartG' / 'ds.h5ad').exists()

    dry = _pull(reader, '--include-copies', '--dry-run')
    assert '[would DOWNLOAD] PartG/ds.duckdb' in dry.stdout and not (reader.store / 'PartG' / 'ds.duckdb').exists()

    pulled = _pull(reader, '--include-copies')
    assert 'SKIP PartG/ds' not in pulled.stdout
    assert '[DOWNLOAD] PartG/ds.duckdb (from site part-site, bucket part)' in pulled.stdout
    for name in ('ds.duckdb', 'ds.h5ad', 'ds.layer.counts.by_gene.parquet'):
        assert (reader.store / 'PartG' / name).read_bytes() == (part.store / 'PartG' / name).read_bytes(), name
    assert (reader.store / 'PartG' / 'ds.h5ad.mus').read_text() == mus_before
    assert (reader.store / 'PartG' / 'ds.md').read_text() == md_before
    assert not list((reader.store / 'PartG').glob('.*partial'))
    records = json.loads((reader.root / 'state' / 'copy_pulls.json').read_text())
    assert set(records['PartG/ds']) == {'duckdb', 'h5ad'}

    again = _pull(reader, '--include-copies')
    assert 'DOWNLOAD' not in again.stdout and 'up to date=2' in again.stdout
    assert world.snapshot(world.phys) == before


def test_an_owner_change_is_refused_until_the_copy_is_updated(buckets):
    world = buckets
    part = _owner(world)
    reader = _reader(world, part)
    first = _pull(reader, '--include-copies')
    assert first.returncode == 0
    old_duckdb = (reader.store / 'PartG' / 'ds.duckdb').read_bytes()
    archived = reader.root / 'archive-link.duckdb'
    os.link(reader.store / 'PartG' / 'ds.duckdb', archived)            # a version archive's hard link

    (part.store / 'PartG' / 'ds.duckdb').write_bytes(b'duckdb-v2:' + os.urandom(4096))
    part.push()
    before = _owner_objects(world, part)

    # the local files are still the ones the source block records: kept, and the pull says the owner changed
    # the duckdb (advice, exit 0; ant share status warns too)
    kept = _pull(reader, '--include-copies')
    assert 'up to date=2' in kept.stdout and 'DOWNLOAD' not in kept.stdout and 'UPDATE' not in kept.stdout
    assert '[CHANGED] PartG/ds.duckdb: the owner changed it since the copy' in kept.stdout
    assert '[CHANGED] PartG/ds.h5ad' not in kept.stdout and 'changed at the owner=1' in kept.stdout
    assert (reader.store / 'PartG' / 'ds.duckdb').read_bytes() == old_duckdb

    # the reader takes the owner's new metadata; the pull then replaces the file by rename
    reader.run('bin/ops/ant-share', 'copy', '--update', 'partg/ds', '--from', str(part.store), '--no-commit')
    updated = _pull(reader, '--include-copies')
    assert '[UPDATE] PartG/ds.duckdb' in updated.stdout and 'local file differs from the source block' in updated.stdout
    assert (reader.store / 'PartG' / 'ds.duckdb').read_bytes() == (part.store / 'PartG' / 'ds.duckdb').read_bytes()
    assert archived.read_bytes() == old_duckdb                             # the old inode was not written
    assert world.snapshot(world.phys) == before


def test_a_first_pull_of_a_changed_owner_places_nothing(buckets):
    world = buckets
    part = _owner(world)
    reader = _reader(world, part)
    (part.store / 'PartG' / 'ds.h5ad').write_bytes(b'h5ad-v2:' + os.urandom(4096))
    (part.store / 'PartG' / 'ds.duckdb').write_bytes(b'duckdb-v2:' + os.urandom(4096))
    part.push()
    refused = _pull(reader, '--include-copies', check=False)
    assert refused.returncode == 1 and '[REFUSED] PartG/ds.duckdb' in refused.stdout
    assert not (reader.store / 'PartG' / 'ds.duckdb').exists() and not (reader.store / 'PartG' / 'ds.h5ad').exists()
    assert not (reader.store / 'PartG' / 'ds.layer.counts.by_gene.parquet').exists()


def test_an_h5ad_that_is_not_the_recorded_one_is_refused_alone(buckets):
    world = buckets
    part = _owner(world)
    reader = _reader(world, part)
    # the owner replaces only the h5ad (push stamps its sha256): the duckdb still matches and is placed
    (part.store / 'PartG' / 'ds.h5ad').write_bytes(b'h5ad-v2:' + os.urandom(4096))
    part.push()
    refused = _pull(reader, '--include-copies', check=False)
    assert refused.returncode == 1
    assert '[REFUSED] PartG/ds.h5ad' in refused.stdout and 'sha256' in refused.stdout
    assert (reader.store / 'PartG' / 'ds.duckdb').exists()
    assert not (reader.store / 'PartG' / 'ds.h5ad').exists()


def test_keyless_api_shows_the_host_status_to_admins(buckets, monkeypatch):
    from test_multi_bucket_minio import _scan_registry
    world = buckets
    part = _owner(world)
    reader = _reader(world, part)
    _pull(reader, '--include-copies')
    status_file = reader.root / 'state' / 'share_status.json'
    written = reader.run('bin/ops/ant-share', 'status', '--write-status')
    assert str(status_file) in written.stdout
    document = json.loads(status_file.read_text())
    assert [entry['probe'] for entry in document['copies']] == ['ok']
    text = status_file.read_text()
    for secret in (world.phys, world.server.endpoint, '127.0.0.1', ROOT_USER, ROOT_PASSWORD):
        assert secret not in text

    # the container config: same store and state, no S3 at all
    container = reader.root / 'container.yaml'
    host_text = reader.config_path.read_text()
    container.write_text(host_text[:host_text.index('storage:')])
    keyless = Site('read-site', reader.root, reader.store, container)
    registry = _scan_registry(keyless, monkeypatch)
    (db_id,) = registry._databases_all
    assert registry._databases_all[db_id] == str(reader.store / 'PartG' / 'ds.duckdb')
    location = registry.data_location(db_id)
    assert location['source_deviations'] == [] and location['source_check']['from'] == 'host'
    assert location['source_check']['probe'] == 'ok'

    # the owner changes its data: the host check says so, and the api shows it without a rescan
    (part.store / 'PartG' / 'ds.duckdb').write_bytes(b'duckdb-v3:' + os.urandom(4096))
    part.push()
    reader.run('bin/ops/ant-share', 'status', '--write-status')
    registry.HOST_STATUS_RECHECK_SECONDS = 0
    codes = [item['code'] for item in registry.data_location(db_id)['source_deviations']]
    assert codes == ['source_data_changed']


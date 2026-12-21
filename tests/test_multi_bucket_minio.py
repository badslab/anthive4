"""Named buckets against a real S3 server (a local MinIO), end to end (doc/DESIGN_multi_bucket.md).

Layout: physical bucket ``phys-*`` holds two named buckets side by side, ``lab`` (below ``lab/``, written by
lab-site) and ``part`` (below ``part/``, written by part-site); physical bucket ``ext-*`` holds the named bucket
``ext`` at its root (written by lab-site). lab-site names ``part`` with ``mode: ro``. A third, legacy site uses
an ``s3`` block only. The scenarios run the real command line tools (``ant-storage``, ``ant-sync``,
``ant-write-manifest``) and the watcher pipeline with its fakes for convert and the api, then list the buckets
and compare every object of the other side: same keys, ETags, sizes and LastModified times.

The tests skip unless a MinIO server binary is found: ``ANTHIVE_MINIO_BIN=/path/to/minio`` or ``minio`` on
``PATH``. They start their own server on a free localhost port with a throw-away data folder and never read
anthive.yaml or any credentials. Run them alone with::

    ANTHIVE_MINIO_BIN=/path/to/minio PYTHONPATH=lib:tests uv run -q --with-requirements \\
        docker/requirements-app.lock --with pytest --no-project python -m pytest -q tests/test_multi_bucket_minio.py
"""
from __future__ import annotations

import hashlib
import os
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, Optional, Tuple

import pytest

REPO = Path(__file__).resolve().parent.parent
MINIO_BIN = os.environ.get('ANTHIVE_MINIO_BIN') or shutil.which('minio')

pytestmark = pytest.mark.skipif(not MINIO_BIN or not Path(MINIO_BIN).is_file(),
                                reason='no MinIO server binary (set ANTHIVE_MINIO_BIN or put minio on PATH)')

boto3 = pytest.importorskip('boto3')
from botocore.config import Config as BotoConfig  # noqa: E402

import s3_router  # noqa: E402
import storage  # noqa: E402

ROOT_USER = 'anthive-test'
ROOT_PASSWORD = 'anthive-test-secret'   # a throw-away server on localhost, started and stopped by this module


# ── the server ──────────────────────────────────────────────────────────────────


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return int(sock.getsockname()[1])


@dataclass
class Server:
    endpoint: str
    process: subprocess.Popen

    def client(self):
        return boto3.client('s3', endpoint_url=self.endpoint, region_name='us-east-1',
                            aws_access_key_id=ROOT_USER, aws_secret_access_key=ROOT_PASSWORD,
                            config=BotoConfig(retries={'max_attempts': 1}))


def _start_minio(data: Path, certs_dir: Optional[Path] = None, ca_cert: Optional[Path] = None) -> Iterator[Server]:
    """A MinIO server on a free localhost port, https with ``certs_dir`` (signed by ``ca_cert``); skips the test
    when it does not come up."""
    port, console = _free_port(), _free_port()
    env = {**os.environ, 'MINIO_ROOT_USER': ROOT_USER, 'MINIO_ROOT_PASSWORD': ROOT_PASSWORD,
           'MINIO_BROWSER': 'off', 'MINIO_UPDATE': 'off'}
    log = (data.parent / f'{data.name}.log').open('wb')
    command = [MINIO_BIN, 'server', str(data), '--address', f'127.0.0.1:{port}',
               '--console-address', f'127.0.0.1:{console}']
    if certs_dir is not None:
        command += ['--certs-dir', str(certs_dir)]
    process = subprocess.Popen(command, env=env, stdout=log, stderr=log)
    endpoint = f'{"https" if certs_dir is not None else "http"}://127.0.0.1:{port}'
    context = ssl.create_default_context(cafile=str(ca_cert)) if ca_cert is not None else None
    deadline = time.time() + 60
    while True:
        try:
            with urllib.request.urlopen(f'{endpoint}/minio/health/live', timeout=2, context=context):
                break
        except Exception:  # noqa: BLE001
            if process.poll() is not None or time.time() > deadline:
                process.kill()
                log.close()
                pytest.skip('MinIO did not start')
            time.sleep(0.2)
    try:
        yield Server(endpoint, process)
    finally:
        process.terminate()
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()
        log.close()


@pytest.fixture(scope='module')
def minio(tmp_path_factory) -> Iterator[Server]:
    yield from _start_minio(tmp_path_factory.mktemp('minio-data'))


@pytest.fixture(autouse=True)
def _fresh_marker_cache():
    storage.forget_cached_markers()
    yield
    storage.forget_cached_markers()


# ── sites ───────────────────────────────────────────────────────────────────────


@dataclass
class Site:
    name: str
    root: Path
    store: Path
    config_path: Path

    def run(self, script: str, *args: str, check: bool = True, timeout: float = 300) -> subprocess.CompletedProcess:
        """Run a bin/ tool with this site's config (the test interpreter, which has the lock's packages)."""
        env = {**os.environ, 'ANTHIVE_CONFIG': str(self.config_path), 'PYTHONUNBUFFERED': '1'}
        env.pop('PYTHONPATH', None)
        proc = subprocess.run([sys.executable, str(REPO / script), *args], env=env, cwd=str(self.root),
                              capture_output=True, text=True, timeout=timeout)
        if check and proc.returncode != 0:
            raise AssertionError(f'{script} {" ".join(args)} exited {proc.returncode}\n'
                                 f'--- stdout\n{proc.stdout[-4000:]}\n--- stderr\n{proc.stderr[-4000:]}')
        return proc

    def push(self) -> subprocess.CompletedProcess:
        return self.run('bin/ops/ant-sync', 'push', '--no-library', '--no-rebuild-variability')


def _write_dataset(group_dir: Path, name: str, h5ad: bytes, bucket: Optional[str] = None) -> Path:
    group_dir.mkdir(parents=True, exist_ok=True)
    if not (group_dir / 'index.md').exists():
        line = f'bucket: {bucket}\n' if bucket else ''
        (group_dir / 'index.md').write_text(f'---\ngroup: {group_dir.name}\ngroup_id: {group_dir.name.lower()}\n'
                                            f'{line}---\n', encoding='utf-8')
    (group_dir / f'{name}.h5ad').write_bytes(h5ad)
    (group_dir / f'{name}.layer.counts.by_gene.parquet').write_bytes(b'layer:' + h5ad[:64])
    sha = hashlib.sha256(h5ad).hexdigest()
    md = group_dir / f'{name}.md'
    md.write_text(f'---\nid: {name}\ntitle: {name} of {group_dir.name}\nsha256: {sha}\nversion: 1.0.0\n---\n'
                  f'Body.\n', encoding='utf-8')
    return md


def _site(base: Path, name: str, s3_block: str, groups: Iterable[Tuple[str, Optional[str]]] = (),
          folder: str = '') -> Site:
    root = base / (folder or name)
    store = root / 'store'
    store.mkdir(parents=True)
    for group, bucket in groups:
        _write_dataset(store / group, 'ds', f'{name}:{group}:'.encode() + os.urandom(2048), bucket)
    path = root / 'anthive.yaml'
    path.write_text(f"""h5adstore: {store}
state_dir: {root}/state
tmp_dir: {root}/tmp
ingest_state_dir: {root}/state/ingest
library: {root}/library
library_index: {root}/library_index
webapp_dir: {root}/webapp
datasets_deposit_site_id: {name}
{s3_block}""", encoding='utf-8')
    return Site(name, root, store, path)


def _bucket_block(endpoint: str, physical: str, prefix: str, mode: str = 'rw') -> str:
    return (f"      endpoint: {endpoint}\n      region: us-east-1\n      bucket: {physical}\n"
            f"      prefix: '{prefix}'\n      mode: {mode}\n      use_path_style: true\n"
            f"      access_key_id: {ROOT_USER}\n      secret_access_key: {ROOT_PASSWORD}\n")


@dataclass
class World:
    server: Server
    s3: Any
    phys: str
    ext: str
    legacy: str
    base: Path

    def snapshot(self, physical: str, prefix: str = '') -> Dict[str, Tuple[str, int, str]]:
        found: Dict[str, Tuple[str, int, str]] = {}
        for page in self.s3.get_paginator('list_objects_v2').paginate(Bucket=physical, Prefix=prefix):
            for obj in page.get('Contents') or []:
                found[obj['Key']] = (str(obj['ETag']).strip('"'), int(obj['Size']), obj['LastModified'].isoformat())
        return found

    def storage_block(self, default: str, buckets: Dict[str, Tuple[str, str, str]]) -> str:
        lines = f"storage:\n  default_bucket: {default}\n  buckets:\n"
        for name, (physical, prefix, mode) in buckets.items():
            lines += f"    {name}:\n" + _bucket_block(self.server.endpoint, physical, prefix, mode)
        return lines

    def lab_site(self, name: str = 'lab-site', lab_name: str = 'lab', folder: str = '') -> Site:
        block = self.storage_block(lab_name, {lab_name: (self.phys, 'lab', 'rw'), 'part': (self.phys, 'part', 'ro'),
                                              'ext': (self.ext, '', 'rw')})
        return _site(self.base, name, block, groups=(('LabG', None), ('ExtG', 'ext'), ('PartG', 'part')),
                     folder=folder)

    def part_site(self) -> Site:
        block = self.storage_block('part', {'part': (self.phys, 'part', 'rw')})
        return _site(self.base, 'part-site', block, groups=(('PartG', None),))


@pytest.fixture()
def world(minio, tmp_path) -> World:
    tag = uuid.uuid4().hex[:10]
    s3 = minio.client()
    names = [f'phys-{tag}', f'ext-{tag}', f'legacy-{tag}']
    for name in names:
        s3.create_bucket(Bucket=name)
    return World(minio, s3, *names, base=tmp_path)


def _part_published(world: World) -> Site:
    """part-site marks its bucket and pushes PartG; lab-site gets a copy of PartG's metadata (bucket: part)."""
    part = world.part_site()
    part.run('bin/ops/ant-storage', 'init-bucket', 'part')
    part.push()
    return part


# ── scenarios ───────────────────────────────────────────────────────────────────


def test_each_collection_goes_to_its_bucket_and_the_read_only_one_is_left_alone(world):
    _part_published(world)
    lab = world.lab_site()
    # PartG's data is part-site's: lab-site's local copy is the same metadata with other bytes; it must
    # never reach part/
    lab.run('bin/ops/ant-storage', 'init-bucket', 'lab')
    lab.run('bin/ops/ant-storage', 'init-bucket', 'ext')
    refused = lab.run('bin/ops/ant-storage', 'init-bucket', 'part', check=False)
    assert refused.returncode == 1 and 'mode ro' in refused.stderr
    # the markers agree with the config; the only errors are the prefixes of this layout (lab/ and part/ in one
    # physical bucket), which the 2026-12-20 rule refuses on a site and lib/config still reads
    checked = lab.run('bin/ops/ant-storage', 'check', check=False)
    errors = [line for line in checked.stdout.splitlines() if line.startswith('ERROR')]
    assert checked.returncode == 1 and errors
    assert all(line.endswith(('[bucket_prefix_not_allowed]', '[bucket_shared_physical]')) for line in errors), errors
    part_before = world.snapshot(world.phys, 'part/')
    assert {'part/_anthive_bucket.json', 'part/PartG/ds.h5ad'} <= set(part_before)

    out = lab.push().stdout
    assert 'PartG/ds.h5ad: bucket \'part\' is read-only on this site' in out
    lab.run('bin/ops/ant-write-manifest')
    lab_keys = set(world.snapshot(world.phys, 'lab/'))
    assert {'lab/LabG/ds.h5ad', 'lab/LabG/ds.layer.counts.by_gene.parquet', 'lab/_catalog/manifest.json',
            'lab/_anthive_bucket.json'} <= lab_keys
    assert not any(key.startswith(('lab/ExtG/', 'lab/PartG/')) for key in lab_keys)
    assert {'ExtG/ds.h5ad', '_anthive_bucket.json'} <= set(world.snapshot(world.ext))
    assert world.snapshot(world.phys, 'part/') == part_before

    # pull reads the read-only bucket: PartG's h5ad comes from part/, byte for byte
    local = lab.store / 'PartG' / 'ds.h5ad'
    local.unlink()
    lab.run('bin/ops/ant-sync', 'pull', '--no-library', '--no-artefacts')
    body = world.s3.get_object(Bucket=world.phys, Key='part/PartG/ds.h5ad')['Body'].read()
    assert local.read_bytes() == body
    assert world.snapshot(world.phys, 'part/') == part_before


def test_a_read_only_bucket_refuses_every_write_before_a_request(world, monkeypatch):
    _part_published(world)
    lab = world.lab_site()
    before = world.snapshot(world.phys)
    monkeypatch.setenv('ANTHIVE_CONFIG', str(lab.config_path))
    import config
    site_storage = storage.from_config(config.load_config(), lab.store)
    client = storage.router(site_storage)
    sent = []
    for route in client.routes:            # any request that reaches a client is recorded
        route.client.meta.events.register('before-send.s3', lambda request, **kwargs: sent.append(request.url))
    probe = lab.root / 'probe.bin'
    probe.write_bytes(b'probe')
    attempts = [
        lambda: client.put_object(Bucket=world.phys, Key='part/PartG/x.bin', Body=b'x'),
        lambda: client.upload_file(str(probe), world.phys, 'part/PartG/y.bin'),
        lambda: client.copy_object(Bucket=world.phys, Key='part/PartG/z.bin',
                                   CopySource={'Bucket': world.phys, 'Key': 'part/PartG/ds.h5ad'}),
        lambda: client.generate_presigned_url('put_object', Params={'Bucket': world.phys, 'Key': 'part/x'}),
    ]
    for attempt in attempts:
        with pytest.raises(s3_router.ReadOnlyBucket):
            attempt()
    assert sent == []
    assert world.snapshot(world.phys) == before


def test_a_marker_of_another_writer_or_name_stops_the_writes(world):
    lab = world.lab_site()
    lab.run('bin/ops/ant-storage', 'init-bucket', 'lab')
    lab.push()
    lab_before = world.snapshot(world.phys, 'lab/')
    # a second site that also claims lab with mode rw: every write refused by the marker
    rogue = world.lab_site(name='rogue-site')
    out = rogue.push().stdout
    assert '[REFUSED] LabG/ds.h5ad' in out and 'written by site' in out
    check = rogue.run('bin/ops/ant-storage', 'check', check=False)
    assert check.returncode == 1 and 'other_writer' in check.stdout
    again = rogue.run('bin/ops/ant-storage', 'init-bucket', 'lab', check=False)
    assert again.returncode == 1 and 'never overwritten' in again.stderr
    # a site that calls the same place by another name
    renamed = world.lab_site(name='lab-site', lab_name='lab2', folder='lab-site-renamed')
    check = renamed.run('bin/ops/ant-storage', 'check', check=False)
    assert check.returncode == 1 and 'wrong_name' in check.stdout
    assert world.snapshot(world.phys, 'lab/') == lab_before


def test_ingest_publishes_into_the_default_bucket(world, monkeypatch):
    from ingest_pipeline import Pipeline, PipelineConfig
    import ingest_watch
    import config
    from ingest_watch_helpers import FakeApi, FakeRunner, make_h5ad, sha_of, sidecar_text
    _part_published(world)
    lab = world.lab_site()
    lab.run('bin/ops/ant-storage', 'init-bucket', 'lab')
    lab.run('bin/ops/ant-storage', 'init-bucket', 'ext')
    part_before, ext_before = world.snapshot(world.phys, 'part/'), world.snapshot(world.ext)
    monkeypatch.setenv('ANTHIVE_CONFIG', str(lab.config_path))
    cfg = config.load_config()
    site_storage = storage.from_config(cfg, lab.store)
    client = storage.router(site_storage)
    local = make_h5ad(lab.root / 'upload' / 'micro.h5ad')
    client.upload_file(str(local), world.phys, 'lab/__incoming/NewG2026/micro.h5ad')
    client.put_object(Bucket=world.phys, Key='lab/__incoming/NewG2026/micro.h5ad.mus',
                      Body=sidecar_text(sha_of(local)).encode())
    state = lab.root / 'state'
    pipeline = Pipeline(PipelineConfig(store_root=lab.store, work_root=lab.root / 'work',
                                       reports_root=state / 'reports', bucket=world.phys, catalog_prefix='lab/',
                                       post_steps=[], state_dir=state, min_free_gb=0, storage=site_storage),
                        client, FakeRunner(), FakeApi(lab.store), log=lambda message: None)
    settings = {'prefix': 'lab/__incoming/', 'catalog_prefix': 'lab/', 'settle_seconds': 0,
                'interval_seconds': 300, 'delete_incoming_after_ingest': True, 'notify': {'on': []}}
    watcher = ingest_watch.Watcher(settings, ingest_watch.StateDB(state / 'w.sqlite'), client, world.phys, pipeline,
                                   state, log=lambda message: None, clock=lambda: time.time() + 3600)
    watcher.poll()
    assert watcher.poll() == {'live': 1}
    keys = set(world.snapshot(world.phys, 'lab/'))
    assert {'lab/NewG2026/micro.h5ad', 'lab/NewG2026/micro.duckdb'} <= keys
    assert not any(key.startswith('lab/__incoming/NewG2026/') for key in keys)
    assert 'bucket: lab' in (lab.store / 'NewG2026' / 'index.md').read_text()
    assert world.snapshot(world.phys, 'part/') == part_before
    assert world.snapshot(world.ext) == ext_before


def test_a_legacy_site_keeps_its_keys(world):
    """No storage: block: the one bucket home from the s3 block, keys exactly as before named buckets, and no
    marker needed (writes go on with a warning)."""
    block = (f"s3:\n  endpoint: {world.server.endpoint}\n  region: us-east-1\n  bucket: {world.legacy}\n"
             f"  prefix: 'old'\n  access_key_id: {ROOT_USER}\n  secret_access_key: {ROOT_PASSWORD}\n")
    site = _site(world.base, 'legacy-site', block, groups=(('OldG', None),))
    site.push()
    site.run('bin/ops/ant-write-manifest')
    assert set(world.snapshot(world.legacy)) == {'old/OldG/ds.h5ad', 'old/OldG/ds.layer.counts.by_gene.parquet',
                                                 'old/_catalog/manifest.json'}
    status = site.run('bin/ops/ant-storage', 'status').stdout
    assert 'home' in status and 'no storage: block' in status


# ── sharing a dataset between sites (phase 1) ──────────────────────────────────────


def _reader_site(world: World, secret: str = ROOT_PASSWORD, name: str = 'read-site') -> Site:
    """A site with its own bucket ``mine`` and the owner's bucket ``part`` read-only (with ``secret``)."""
    block = (f"storage:\n  default_bucket: mine\n  buckets:\n    mine:\n"
             + _bucket_block(world.server.endpoint, world.phys, 'mine')
             + "    part:\n" + _bucket_block(world.server.endpoint, world.phys, 'part', 'ro').replace(
                 f"secret_access_key: {ROOT_PASSWORD}", f"secret_access_key: {secret}"))
    return _site(world.base, name, block, folder=f'{name}-{secret[:4]}')


def _owner_shares(world: World) -> Site:
    """part-site publishes PartG/ds with a duckdb and a .h5ad.mus and lets read-site copy it."""
    part = world.part_site()
    index = part.store / 'PartG' / 'index.md'
    index.write_text(index.read_text().replace('---\n', '---\nbucket: part\n', 1))
    md = part.store / 'PartG' / 'ds.md'
    md.write_text(md.read_text().replace('version: 1.0.0\n', 'version: 1.0.0\nshare_with: [read-site]\n'))
    (part.store / 'PartG' / 'ds.duckdb').write_bytes(b'duckdb-v1')
    (part.store / 'PartG' / 'ds.h5ad.mus').write_text('access=internal\nagreement=vib\n')
    part.run('bin/ops/ant-storage', 'init-bucket', 'part')
    part.push()
    return part


def _scan_registry(site: Site, monkeypatch):
    """ant-serve's registry scan of ``site`` against the real server (the harness of tests/test_ant_serve_copies)."""
    from test_ant_serve_copies import _serve
    import config
    monkeypatch.setenv('ANTHIVE_CONFIG', str(site.config_path))
    namespace = _serve()
    registry = namespace.DatabaseRegistry.__new__(namespace.DatabaseRegistry)
    registry.data_folder = site.store
    registry._storage = storage.from_config(config.load_config(), site.store)
    registry.connection_pool = type('Pool', (), {'unavailable': {}})()
    registry._scan_artefacts = lambda: {}
    registry._databases_all, registry._db_md_bases, registry._db_extra, registry._metadata_all = {}, {}, {}, {}
    registry._scan_databases()
    return registry


def test_a_copied_dataset_is_served_from_the_owners_bucket_and_never_written(world, monkeypatch):
    part = _owner_shares(world)
    reader = _reader_site(world)
    shared = reader.run('bin/ops/ant-share', 'copy', 'partg/ds', '--from', str(part.store), '--site', 'part-site',
                        '--no-commit')
    assert 'copied' in shared.stdout.lower() or shared.returncode == 0
    copied_md = (reader.store / 'PartG' / 'ds.md').read_text()
    assert 'source:' in copied_md and 'site: part-site' in copied_md and 'share_with' not in copied_md
    assert not (reader.store / 'PartG' / 'ds.h5ad').exists()
    assert 'bucket: part' in (reader.store / 'PartG' / 'index.md').read_text()
    status = reader.run('bin/ops/ant-share', 'status')
    assert 'available' in status.stdout and 'WARNING' not in status.stdout

    registry = _scan_registry(reader, monkeypatch)
    assert len(registry._databases_all) == 1, (registry._databases_all, registry._unavailable_all)
    (db_id,) = registry._databases_all
    assert registry._databases_all[db_id] == f's3://{world.phys}/part/PartG/ds.duckdb'
    assert registry._unavailable_all == {} and registry._source_info[db_id]['site'] == 'part-site'
    assert registry._source_info[db_id].get('deviations') in (None, [])

    # every write path of the reader is refused and no object moves
    everything = {'phys': world.snapshot(world.phys), 'ext': world.snapshot(world.ext)}
    md_file = str(reader.store / 'PartG' / 'ds.md')
    (reader.store / 'PartG' / 'ds.h5ad').write_bytes(b'a local file that must never be pushed')
    pushed = reader.push().stdout
    assert '[REFUSED] PartG/ds.h5ad: copied from site part-site' in pushed and 'Uploaded: 0' in pushed
    refused = reader.run('bin/meta/ant-md', 'set', 'agreement=other', md_file, check=False)
    assert refused.returncode != 0 and 'part-site' in (refused.stdout + refused.stderr)
    merged = reader.run('bin/ingest/ant-merge-h5ad', md_file, check=False)
    assert merged.returncode == 4 and 'copied from site part-site' in merged.stderr
    from anthive_db import AnnotationWriter, AnnotationWriterError
    with pytest.raises(AnnotationWriterError, match='copied from site part-site'):
        AnnotationWriter(reader.store / 'PartG' / 'ds.duckdb', annotator='t', run_id='r')
    assert {'phys': world.snapshot(world.phys), 'ext': world.snapshot(world.ext)} == everything
    assert 'share_with' not in (reader.store / 'PartG' / 'ds.md').read_text()


def test_the_reader_warns_when_the_owner_changes_data_or_terms(world, monkeypatch):
    part = _owner_shares(world)
    reader = _reader_site(world)
    reader.run('bin/ops/ant-share', 'copy', 'partg/ds', '--from', str(part.store), '--site', 'part-site',
               '--no-commit')

    (part.store / 'PartG' / 'ds.duckdb').write_bytes(b'duckdb-v2-changed')
    part.push()
    deviations = lambda: [item['code'] for item in next(iter(  # noqa: E731
        _scan_registry(reader, monkeypatch)._source_info.values())).get('deviations') or []]
    assert deviations() == ['source_data_changed']

    (part.store / 'PartG' / 'ds.h5ad.mus').write_text('access=internal\nagreement=other\n')
    part.push()
    assert set(deviations()) == {'source_data_changed', 'source_terms_changed'}
    status = reader.run('bin/ops/ant-share', 'status')
    assert 'source_data_changed' in status.stdout and 'source_terms_changed' in status.stdout
    # the copy's own files did not change
    assert 'agreement=vib' in (reader.store / 'PartG' / 'ds.h5ad.mus').read_text()


def test_a_refused_read_key_lists_the_copy_as_unavailable(world, monkeypatch):
    part = _owner_shares(world)
    reader = _reader_site(world)
    reader.run('bin/ops/ant-share', 'copy', 'partg/ds', '--from', str(part.store), '--site', 'part-site',
               '--no-commit')
    broken = _reader_site(world, secret='revoked-secret-value', name='read-site')
    shutil.copytree(reader.store / 'PartG', broken.store / 'PartG')
    registry = _scan_registry(broken, monkeypatch)
    assert len(registry._databases_all) == 1, (registry._databases_all, registry._unavailable_all)
    (db_id,) = registry._databases_all
    assert registry._unavailable_all == {db_id: 'forbidden'}
    assert registry.connection_pool.unavailable == {registry._databases_all[db_id]: 'forbidden'}
    status = broken.run('bin/ops/ant-share', 'status')
    assert 'UNAVAILABLE (forbidden)' in status.stdout
    # the next scan with a working key finds it again
    assert _scan_registry(reader, monkeypatch)._unavailable_all == {}


# ── servers with their own CA (per-block ca_bundle) ──────────────────────────────


@dataclass
class TlsServer:
    server: Server
    ca_cert: Path


@pytest.fixture(scope='module')
def tls_servers(tmp_path_factory) -> Iterator[Tuple[TlsServer, TlsServer]]:
    """Two https MinIO servers, each with a certificate from its own throw-away CA."""
    pytest.importorskip('cryptography')
    from tls_helpers import make_ca
    servers = []
    starters = []
    for name in ('foam', 'other'):
        authority = make_ca(tmp_path_factory.mktemp(f'ca-{name}'), common_name=f'{name} test ca')
        starter = _start_minio(tmp_path_factory.mktemp(f'minio-tls-{name}'), authority.certs_dir,
                               authority.ca_cert)
        starters.append(starter)
        servers.append(TlsServer(next(starter), authority.ca_cert))
    try:
        yield servers[0], servers[1]
    finally:
        for starter in starters:
            starter.close()


def _tls_storage(foam: TlsServer, other: TlsServer, foam_ca, other_ca) -> 'storage.Storage':
    cfg = {'storage': {'default_bucket': 'foam', 'buckets': {
        'foam': {'endpoint': foam.server.endpoint, 'bucket': 'foam-lab', 'use_path_style': True,
                 'access_key_id': ROOT_USER, 'secret_access_key': ROOT_PASSWORD, 'ca_bundle': foam_ca},
        'other': {'endpoint': other.server.endpoint, 'bucket': 'other-lab', 'use_path_style': True,
                  'access_key_id': ROOT_USER, 'secret_access_key': ROOT_PASSWORD, 'ca_bundle': other_ca}}}}
    return storage.from_config(cfg, store=Path('/nonexistent-store'))


def _path_style(bucket) -> Any:
    return storage.make_client(bucket, config=BotoConfig(s3={'addressing_style': 'path'},
                                                         retries={'max_attempts': 1}))


def test_each_bucket_verifies_its_server_with_its_own_ca(tls_servers):
    """One process, two servers with different CAs: each named bucket's client trusts only its own CA, so both
    work side by side (a process-wide AWS_CA_BUNDLE could trust only one of them). Without the CA, or with the
    other bucket's CA, the TLS handshake fails."""
    from botocore.exceptions import SSLError
    foam, other = tls_servers
    site = _tls_storage(foam, other, str(foam.ca_cert), str(other.ca_cert))
    router = storage.router(site, client_factory=_path_style)
    for physical in ('foam-lab', 'other-lab'):
        router.create_bucket(Bucket=physical)
        router.put_object(Bucket=physical, Key='probe.csv', Body=b'a,b\n1,2\n')
        assert router.list_objects_v2(Bucket=physical)['KeyCount'] == 1
    for foam_ca, other_ca in ((None, None), (str(other.ca_cert), str(foam.ca_cert))):
        wrong = _tls_storage(foam, other, foam_ca, other_ca)
        for name in ('foam', 'other'):
            with pytest.raises(SSLError):
                _path_style(wrong.buckets[name]).list_objects_v2(Bucket=wrong.buckets[name].bucket)


def test_duckdb_reads_a_lab_ca_bucket_with_its_ca_only(tls_servers):
    """The api reads datasets without a local duckdb through DuckDB httpfs: the instance of a dataset in a
    lab-CA bucket sets ca_cert_file to that bucket's CA (analytics.s3_ca_cert_file). Needs the httpfs extension
    of the installed duckdb already on disk (the test never downloads it)."""
    duckdb = pytest.importorskip('duckdb')
    import analytics
    foam, other = tls_servers
    site = _tls_storage(foam, other, str(foam.ca_cert), str(other.ca_cert))
    client = _path_style(site.buckets['foam'])
    try:
        client.create_bucket(Bucket='foam-lab')
    except client.exceptions.BucketAlreadyOwnedByYou:
        pass
    client.put_object(Bucket='foam-lab', Key='duck.csv', Body=b'a,b\n1,2\n')
    blocks = [dict(bucket.s3_block(), scope=bucket.scope) for bucket in site.buckets.values()]
    url = 's3://foam-lab/duck.csv'
    assert analytics.s3_ca_cert_file(blocks, url) == str(foam.ca_cert)
    assert analytics.s3_ca_cert_file(blocks, 's3://other-lab/duck.csv') == str(other.ca_cert)

    def read(ca_cert: Optional[str]):
        conn = duckdb.connect(':memory:')
        try:
            try:
                conn.execute('LOAD httpfs')
            except Exception as exc:  # noqa: BLE001 - not installed for this duckdb: no download in tests
                pytest.skip(f'duckdb httpfs extension not installed ({str(exc)[:80]})')
            for secret_name, fields in analytics.s3_secret_statements(blocks):
                conn.execute(f"CREATE OR REPLACE SECRET {secret_name} ({', '.join(fields)})")
            if ca_cert:
                conn.execute(f"SET ca_cert_file = '{ca_cert}'")
            return conn.execute(f"SELECT * FROM read_csv('{url}')").fetchall()
        finally:
            conn.close()

    assert read(str(foam.ca_cert)) == [(1, 2)]
    with pytest.raises(duckdb.Error):
        read(None)
    with pytest.raises(duckdb.Error):
        read(str(other.ca_cert))

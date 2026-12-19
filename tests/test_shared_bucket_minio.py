"""Several sites on one bucket against a real S3 server (a local MinIO), end to end (doc/DESIGN_shared_bucket.md).

Every scenario sets up scratch sites in a fresh bucket (site A below ``a/``, site B below ``b/``, sometimes a
root site with an empty prefix), runs the real command line tools (``ant-shared``, ``ant-sync``,
``ant-write-manifest``, ``ant-ingest prune``) and the library calls behind them, and after each step lists the
bucket and checks that no object of another site changed: same keys, ETags, sizes and LastModified times.

The tests skip unless a MinIO server binary is found: ``ANTHIVE_MINIO_BIN=/path/to/minio`` or ``minio`` on
``PATH``. They start their own server on a free localhost port with a throw-away data folder and never read
anthive.yaml or any credentials. Run them alone with::

    ANTHIVE_MINIO_BIN=/path/to/minio PYTHONPATH=lib:tests uv run -q --with-requirements \\
        docker/requirements-app.lock --with pytest --no-project python -m pytest -q tests/test_shared_bucket_minio.py

(about a minute; the command line tools run as subprocesses of the test interpreter).
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

import pytest

REPO = Path(__file__).resolve().parent.parent
MINIO_BIN = os.environ.get('ANTHIVE_MINIO_BIN') or shutil.which('minio')

pytestmark = pytest.mark.skipif(not MINIO_BIN or not Path(MINIO_BIN).is_file(),
                                reason='no MinIO server binary (set ANTHIVE_MINIO_BIN or put minio on PATH)')

boto3 = pytest.importorskip('boto3')
from botocore.config import Config as BotoConfig  # noqa: E402

import config as config_module  # noqa: E402
import durable_io  # noqa: E402
import s3_gate  # noqa: E402
import shared_data  # noqa: E402
import shared_gc  # noqa: E402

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


@pytest.fixture(scope='module')
def minio(tmp_path_factory) -> Iterator[Server]:
    data = tmp_path_factory.mktemp('minio-data')
    port, console = _free_port(), _free_port()
    env = {**os.environ, 'MINIO_ROOT_USER': ROOT_USER, 'MINIO_ROOT_PASSWORD': ROOT_PASSWORD,
           'MINIO_BROWSER': 'off', 'MINIO_UPDATE': 'off'}
    log = (data.parent / 'minio.log').open('wb')
    process = subprocess.Popen([MINIO_BIN, 'server', str(data), '--address', f'127.0.0.1:{port}',
                                '--console-address', f'127.0.0.1:{console}'], env=env, stdout=log, stderr=log)
    endpoint = f'http://127.0.0.1:{port}'
    deadline = time.time() + 60
    while True:
        try:
            with urllib.request.urlopen(f'{endpoint}/minio/health/live', timeout=2):
                break
        except Exception:  # noqa: BLE001
            if process.poll() is not None or time.time() > deadline:
                process.kill()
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


@pytest.fixture(autouse=True)
def _fresh_registry_cache():
    s3_gate.forget_cached_registry()
    yield
    s3_gate.forget_cached_registry()


# ── sites ───────────────────────────────────────────────────────────────────────


@dataclass
class Site:
    name: str
    prefix: str                 # '' or 'x/'
    root: Path
    store: Path
    config_path: Path
    bucket: str

    def cfg(self) -> Dict[str, Any]:
        with using_config(self):
            return config_module.load_config()

    def run(self, script: str, *args: str, check: bool = True, env: Optional[Dict[str, str]] = None,
            timeout: float = 300) -> subprocess.CompletedProcess:
        """Run a bin/ tool with this site's config (the test interpreter, which has the lock's packages)."""
        full_env = {**os.environ, 'ANTHIVE_CONFIG': str(self.config_path), 'PYTHONUNBUFFERED': '1',
                    'ANTHIVE_SHARED_BUCKET_REGISTRY_CACHE_SECONDS': '0', **(env or {})}
        full_env.pop('PYTHONPATH', None)
        proc = subprocess.run([sys.executable, str(REPO / script), *args], env=full_env, cwd=str(self.root),
                              capture_output=True, text=True, timeout=timeout)
        if check and proc.returncode != 0:
            raise AssertionError(f'{script} {" ".join(args)} exited {proc.returncode}\n'
                                 f'--- stdout\n{proc.stdout[-4000:]}\n--- stderr\n{proc.stderr[-4000:]}')
        return proc


@contextlib.contextmanager
def using_config(site: Site):
    old = os.environ.get('ANTHIVE_CONFIG')
    os.environ['ANTHIVE_CONFIG'] = str(site.config_path)
    try:
        yield
    finally:
        if old is None:
            os.environ.pop('ANTHIVE_CONFIG', None)
        else:
            os.environ['ANTHIVE_CONFIG'] = old


def _write_config(site_root: Path, store: Path, endpoint: str, bucket: str, prefix: str, site_id: str,
                  extra: str = '') -> Path:
    path = site_root / 'anthive.yaml'
    path.write_text(f"""h5adstore: {store}
state_dir: {site_root}/state
tmp_dir: {site_root}/tmp
ingest_state_dir: {site_root}/state/ingest
library: {site_root}/library
library_index: {site_root}/library_index
webapp_dir: {site_root}/webapp
datasets_deposit_site_id: {site_id}
s3:
  endpoint: {endpoint}
  region: us-east-1
  bucket: {bucket}
  prefix: '{prefix.rstrip('/')}'
  access_key_id: {ROOT_USER}
  secret_access_key: {ROOT_PASSWORD}
shared_bucket:
  enabled: true
{extra}""", encoding='utf-8')
    return path


def _write_dataset(group_dir: Path, name: str, h5ad: bytes, with_duckdb: bool = True) -> Path:
    group_dir.mkdir(parents=True, exist_ok=True)
    if not (group_dir / 'index.md').exists():
        (group_dir / 'index.md').write_text(f'---\ngroup: {group_dir.name}\ngroup_id: {group_dir.name.lower()}\n'
                                            f'---\n', encoding='utf-8')
    (group_dir / f'{name}.h5ad').write_bytes(h5ad)
    if with_duckdb:
        from test_annotation_writer import build_synthetic_duckdb
        build_synthetic_duckdb(group_dir / f'{name}.duckdb')
    (group_dir / f'{name}.layer.counts.by_gene.parquet').write_bytes(b'layer:' + h5ad[:64])
    sha = hashlib.sha256(h5ad).hexdigest()
    md = group_dir / f'{name}.md'
    md.write_text(f'---\nid: {name}\ntitle: {name} of {group_dir.name}\nsha256: {sha}\nversion: 1.0.0\n---\n'
                  f'Body.\n', encoding='utf-8')
    (group_dir / f'{name}.h5ad.mus').write_text(f'sha256: {sha}\n', encoding='utf-8')
    return md


@dataclass
class Bucket:
    name: str
    server: Server
    s3: Any
    base: Path

    def site(self, name: str, prefix: str, groups: Iterable[str] = ()) -> Site:
        root = self.base / name
        store = root / 'store'
        store.mkdir(parents=True)
        for group in groups:
            _write_dataset(store / group, 'ds', f'{name}:{group}:'.encode() + os.urandom(2048))
        config_path = _write_config(root, store, self.server.endpoint, self.name, prefix, name)
        return Site(name, s3_gate.normalise_prefix(prefix), root, store, config_path, self.name)

    def snapshot(self) -> Dict[str, Tuple[str, int, str]]:
        found: Dict[str, Tuple[str, int, str]] = {}
        for page in self.s3.get_paginator('list_objects_v2').paginate(Bucket=self.name):
            for obj in page.get('Contents') or []:
                found[obj['Key']] = (str(obj['ETag']).strip('"'), int(obj['Size']), obj['LastModified'].isoformat())
        return found


@pytest.fixture()
def bucket(minio, tmp_path) -> Bucket:
    name = f'shared-{uuid.uuid4().hex[:12]}'
    s3 = minio.client()
    s3.create_bucket(Bucket=name)
    return Bucket(name, minio, s3, tmp_path)


def assert_untouched(before: Dict[str, Tuple[str, int, str]], after: Dict[str, Tuple[str, int, str]],
                     prefixes: Iterable[str], allow: Iterable[str] = ()) -> None:
    """Every object below ``prefixes`` is still there, byte-identical and not rewritten (ETag, size,
    LastModified), and no new object appeared below them; keys below ``allow`` (a site's own catalog
    records) may change."""
    prefixes = tuple(prefixes)
    allow = tuple(allow)

    def watched(key: str) -> bool:
        return key.startswith(prefixes) and not (allow and key.startswith(allow))

    changed = [key for key, value in before.items() if watched(key) and after.get(key) != value]
    added = [key for key in after if key not in before and watched(key)]
    assert changed == [] and added == [], f'changed or removed: {changed}; new: {added}'


def _push(site: Site, *extra: str) -> subprocess.CompletedProcess:
    return site.run('bin/ops/ant-sync', 'push', '--no-library', '--no-rebuild-variability',
                    *extra)


def _write_manifest(site: Site, check: bool = True) -> subprocess.CompletedProcess:
    return site.run('bin/ops/ant-write-manifest', check=check)


def _meta(md: Path) -> Dict[str, Any]:
    from metadata import parse_md_file
    meta, _ = parse_md_file(md)
    return meta or {}


def _shared_data_keys(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    return {key: value for key, value in snapshot.items()
            if key.startswith(s3_gate.SHARED_ROOT) and not key.startswith((s3_gate.SITES_DIR, s3_gate.GC_DIR))}


def _two_sites(bucket: Bucket) -> Tuple[Site, Site]:
    site_a = bucket.site('site-a', 'a/', groups=('Sun2026', 'OnlyA'))
    site_b = bucket.site('site-b', 'b/', groups=('OnlyB',))
    _push(site_a)
    _push(site_b)
    _write_manifest(site_a)
    _write_manifest(site_b)
    return site_a, site_b


def _publish_and_adopt(bucket: Bucket) -> Tuple[Site, Site, str]:
    site_a, site_b = _two_sites(bucket)
    out = site_a.run('bin/ops/ant-shared', 'publish', 'Sun2026/ds').stdout
    folder = _meta(site_a.store / 'Sun2026' / 'ds.md')['shared_folder']
    assert folder in out
    site_b.run('bin/ops/ant-shared', 'adopt', 'Sun2026/ds', '--from', str(site_a.store))
    return site_a, site_b, folder


# ── scenarios ───────────────────────────────────────────────────────────────────


def test_publish_adopt_drop_annotate_detach_never_touch_the_other_site(bucket):
    """The life of one shared dataset: publish on A, adopt on B (hard links), drop A's own copy, an annotation
    on B's adopted duckdb, B's push that detaches, A's pull and push; after every step the other site's
    objects and the shared folder are unchanged."""
    site_a, site_b = _two_sites(bucket)
    start = bucket.snapshot()
    assert {'a/Sun2026/ds.h5ad', 'a/OnlyA/ds.h5ad', 'b/OnlyB/ds.h5ad', 'a/_catalog/manifest.json',
            'b/_catalog/manifest.json', '_shared/_sites/site-a.json', '_shared/_sites/site-b.json'} <= set(start)

    # publish on A: only _shared/ and A's own catalog records change
    site_a.run('bin/ops/ant-shared', 'publish', 'Sun2026/ds')
    md_a = site_a.store / 'Sun2026' / 'ds.md'
    folder = _meta(md_a)['shared_folder']
    after_publish = bucket.snapshot()
    assert_untouched(start, after_publish, ['b/'])
    assert_untouched(start, after_publish, ['a/'], allow=['a/_catalog/'])
    assert all(after_publish[key] == start[key] for key in start if key.startswith('a/Sun2026/'))  # own copies kept
    shared_data.verify_folder(bucket.s3, bucket.name, folder)

    # adopt on B (hard links from A's store)
    site_b.run('bin/ops/ant-shared', 'adopt', 'Sun2026/ds', '--from', str(site_a.store))
    duck_a, duck_b = site_a.store / 'Sun2026' / 'ds.duckdb', site_b.store / 'Sun2026' / 'ds.duckdb'
    assert duck_a.stat().st_ino == duck_b.stat().st_ino
    after_adopt = bucket.snapshot()
    assert_untouched(after_publish, after_adopt, ['a/', '_shared/Sun2026/'])
    assert_untouched(after_publish, after_adopt, ['b/'], allow=['b/_catalog/'])

    # drop A's own copy: only A's Sun2026 keys go
    dry = site_a.run('bin/ops/ant-shared', 'drop-own-copy', 'Sun2026/ds').stdout
    assert 'would delete' in dry and bucket.snapshot() == after_adopt
    site_a.run('bin/ops/ant-shared', 'drop-own-copy', 'Sun2026/ds', '--apply')
    after_drop = bucket.snapshot()
    assert not any(key.startswith('a/Sun2026/') for key in after_drop)
    assert_untouched(after_adopt, after_drop, ['b/', '_shared/', 'a/OnlyA/', 'a/_catalog/'])

    # B pushes with nothing changed: nothing written anywhere
    _push(site_b)
    assert bucket.snapshot() == after_drop

    # an annotation on B's adopted duckdb: the hard link is broken first, A's file stays as it was
    import pandas as pd
    from anthive_db import AnnotationWriter
    from test_annotation_writer import CELL_NAMES
    sha_a_before = hashlib.sha256(duck_a.read_bytes()).hexdigest()
    values = pd.Series({name: float(index) for index, name in enumerate(CELL_NAMES)})
    with AnnotationWriter(duck_b, annotator='test', run_id='r1', catalog='c') as writer:
        writer.add_numerical('score_b', values, source_hash='h')
        writer.commit()
    assert duck_a.stat().st_ino != duck_b.stat().st_ino
    assert hashlib.sha256(duck_a.read_bytes()).hexdigest() == sha_a_before

    # B's push detaches: the rest of the folder copied below b/, its duckdb uploaded, pointer removed
    out = _push(site_b).stdout
    assert '[DETACH]' in out
    after_detach = bucket.snapshot()
    md_b = site_b.store / 'Sun2026' / 'ds.md'
    assert 'shared_folder' not in _meta(md_b)
    assert _meta(md_a)['shared_folder'] == folder
    assert_untouched(after_drop, after_detach, ['a/', '_shared/'])
    assert {'b/Sun2026/ds.h5ad', 'b/Sun2026/ds.duckdb', 'b/Sun2026/ds.layer.counts.by_gene.parquet'} <= set(after_detach)
    shared_data.verify_folder(bucket.s3, bucket.name, folder)
    assert hashlib.sha256(bucket.s3.get_object(Bucket=bucket.name, Key='b/Sun2026/ds.duckdb')['Body'].read()) \
        .hexdigest() == hashlib.sha256(duck_b.read_bytes()).hexdigest()

    # A pulls (from the shared folder) and pushes: nothing below b/ or _shared/ moves
    (site_a.store / 'Sun2026' / 'ds.h5ad').unlink()
    site_a.run('bin/ops/ant-sync', 'pull', '--no-library', '--no-artefacts')
    assert hashlib.sha256((site_a.store / 'Sun2026' / 'ds.h5ad').read_bytes()).hexdigest() == _meta(md_a)['sha256']
    _push(site_a)
    _write_manifest(site_a)
    _write_manifest(site_b)
    final = bucket.snapshot()
    assert_untouched(after_detach, final, ['b/Sun2026/', 'b/OnlyB/', '_shared/Sun2026/'])
    assert not any(key.startswith('a/Sun2026/') for key in final)       # A still reads the folder


def test_root_site_refuses_deletes_while_the_registry_is_unreadable(bucket, minio):
    """A root site (empty prefix) deletes nothing while it cannot list the registry; a prefixed site still
    deletes below its own prefix; neither ever deletes the other's keys or _shared/."""
    site_a, _site_b = _two_sites(bucket)
    root = bucket.site('site-root', '', groups=('RootGroup',))
    _push(root)
    _write_manifest(root)
    s3 = bucket.s3
    cfg_root, cfg_a = root.cfg(), site_a.cfg()

    for key in ('a/OnlyA/ds.h5ad', 'b/OnlyB/ds.h5ad', '_shared/_sites/site-a.json'):
        with pytest.raises(s3_gate.GateRefused):
            s3_gate.delete_object(s3, bucket.name, key, cfg=cfg_root)
    with pytest.raises(s3_gate.GateRefused):
        s3_gate.delete_object(s3, bucket.name, 'b/OnlyB/ds.h5ad', cfg=cfg_a)
    with pytest.raises(s3_gate.GateRefused):
        s3_gate.delete_object(s3, bucket.name, 'RootGroup/ds.h5ad', cfg=cfg_a)   # outside A's roots

    # a key pair that can read objects but not list: the registry is unreadable
    no_list = NoListClient(s3)
    s3_gate.forget_cached_registry()
    before = bucket.snapshot()
    with pytest.raises(s3_gate.GateRefused, match='cannot tell'):
        s3_gate.delete_object(no_list, bucket.name, 'RootGroup/ds.h5ad', cfg=cfg_root)
    with pytest.raises(s3_gate.GateRefused):
        s3_gate.delete_object(no_list, bucket.name, 'b/OnlyB/ds.h5ad', cfg=cfg_a)
    assert bucket.snapshot() == before
    s3_gate.delete_object(no_list, bucket.name, 'a/OnlyA/ds.layer.counts.by_gene.parquet', cfg=cfg_a)
    after = bucket.snapshot()
    assert set(before) - set(after) == {'a/OnlyA/ds.layer.counts.by_gene.parquet'}

    # a registry object without a usable prefix also stops the root site
    s3.put_object(Bucket=bucket.name, Key='_shared/_sites/broken.json', Body=b'{"format": "x"}')
    s3_gate.forget_cached_registry()
    with pytest.raises(s3_gate.GateRefused, match='no usable prefix'):
        s3_gate.delete_object(s3, bucket.name, 'RootGroup/ds.h5ad', cfg=cfg_root)


class NoListClient:
    """The site's client, except that every listing fails with AccessDenied (a key pair without
    s3:ListBucket, or a listing the store refuses): reads, writes and deletes still go through."""

    def __init__(self, client: Any):
        self._client = client

    def get_paginator(self, name: str):
        if name == 'list_objects_v2':
            from botocore.exceptions import ClientError
            raise ClientError({'Error': {'Code': 'AccessDenied', 'Message': 'listing denied (test)'}},
                              'ListObjectsV2')
        return self._client.get_paginator(name)

    def list_objects_v2(self, **kwargs: Any):
        return self.get_paginator('list_objects_v2')

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


def _change_duckdb(site: Site, rel: str = 'Sun2026/ds.duckdb', column: str = 'score_x') -> None:
    """An annotation through AnnotationWriter (it breaks a hard link first)."""
    import pandas as pd
    from anthive_db import AnnotationWriter
    from test_annotation_writer import CELL_NAMES
    values = pd.Series({name: float(index) for index, name in enumerate(CELL_NAMES)})
    with AnnotationWriter(site.store / rel, annotator='test', run_id=column, catalog='c') as writer:
        writer.add_numerical(column, values, source_hash='h')
        writer.commit()


def _quiet(_message: str) -> None:
    return None


def test_gc_marks_waits_for_the_grace_period_rechecks_and_sweeps_only_the_unused_folder(bucket):
    site_a, site_b, folder = _publish_and_adopt(bucket)
    s3, name = bucket.s3, bucket.name
    cfg_a = site_a.cfg()
    now = datetime.now(timezone.utc)

    # in use by both sites: nothing marked, nothing deleted
    report = shared_gc.run(s3, name, cfg_a, apply=True, now=now, log=_quiet)
    assert report.blockers == [] and report.referenced == [folder] and report.marked == []

    # a stray key and a second, never referenced folder (a publish that died before its manifest)
    orphan = '_shared/Sun2026/ds@' + 'f' * 12 + '-' + '0' * 8
    s3.put_object(Bucket=name, Key=orphan + '/ds.h5ad', Body=b'partial')
    s3.put_object(Bucket=name, Key='_shared/stray.txt', Body=b'stray')

    # B and A both detach: the folder is released by both lists
    _change_duckdb(site_b)
    _push(site_b)
    _change_duckdb(site_a)
    _push(site_a)
    assert 'shared_folder' not in _meta(site_a.store / 'Sun2026' / 'ds.md')
    _write_manifest(site_a)
    _write_manifest(site_b)
    refs_a = shared_data.read_refs(s3, name, 'a/')
    assert folder in refs_a['released'] and folder not in refs_a['folders']

    before = bucket.snapshot()
    report = shared_gc.run(s3, name, cfg_a, apply=True, now=now, log=_quiet)
    assert sorted(report.marked) == sorted([folder, orphan]) and report.swept == []
    assert report.stray == ['_shared/stray.txt']
    assert_untouched(before, bucket.snapshot(), ['a/', 'b/', '_shared/Sun2026/', '_shared/stray.txt'])

    # within the grace period: waiting; reference lists older than refs_max_age_days: blocked
    report = shared_gc.run(s3, name, cfg_a, apply=True, now=now + timedelta(days=29), refs_max_age_days=60,
                           log=_quiet)
    assert report.swept == [] and set(report.waiting) == {folder, orphan}
    report = shared_gc.run(s3, name, cfg_a, apply=True, now=now + timedelta(days=31), log=_quiet)
    assert report.blockers and report.swept == []

    # B adopts the folder again between the gc's mark and its sweep: the re-read keeps it
    real_read = shared_gc.read_all_refs
    calls = []

    def read_then_race(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:          # the re-check right before the deletes
            for path in (site_b.store / 'Sun2026').glob('ds.*'):
                path.unlink()
            site_b.run('bin/ops/ant-shared', 'adopt', folder, '--download')
        return real_read(*args, **kwargs)

    shared_gc.read_all_refs = read_then_race
    try:
        before = bucket.snapshot()
        report = shared_gc.run(s3, name, cfg_a, apply=True, now=now + timedelta(days=31), refs_max_age_days=60,
                               log=_quiet)
    finally:
        shared_gc.read_all_refs = real_read
    assert report.swept == [orphan] and folder in report.unmarked
    after = bucket.snapshot()
    assert not any(key.startswith(orphan + '/') for key in after)
    assert_untouched(before, after, ['a/', '_shared/stray.txt', folder + '/'])
    shared_data.verify_folder(s3, name, folder)

    # B lets it go again: swept only a full grace period after that release
    for path in (site_b.store / 'Sun2026').glob('ds.*'):
        path.unlink()
    _write_manifest(site_b)
    report = shared_gc.run(s3, name, cfg_a, apply=True, now=now + timedelta(days=40), refs_max_age_days=60,
                           log=_quiet)
    assert report.swept == [] and folder in report.marked
    report = shared_gc.run(s3, name, cfg_a, apply=True, now=now + timedelta(days=69), refs_max_age_days=100,
                           log=_quiet)
    assert report.swept == [] and folder in report.waiting
    before = bucket.snapshot()
    report = shared_gc.run(s3, name, cfg_a, apply=True, now=now + timedelta(days=71), refs_max_age_days=100,
                           log=_quiet)
    assert report.swept == [folder]
    after = bucket.snapshot()
    assert not any(key.startswith(folder + '/') for key in after)
    assert_untouched(before, after, ['a/', 'b/', '_shared/stray.txt', '_shared/_sites/'])


def test_gc_is_blocked_by_a_missing_list_and_forget_site_never_touches_the_prefix(bucket):
    site_a, _site_b, folder = _publish_and_adopt(bucket)
    s3, name = bucket.s3, bucket.name
    site_c = bucket.site('site-c', 'c/', groups=('OnlyC',))
    _push(site_c)
    _write_manifest(site_c)
    s3.delete_object(Bucket=name, Key='c/_catalog/shared_refs.json')   # the test removes it by hand
    proc = site_a.run('bin/ops/ant-shared', 'gc', '--apply', check=False)
    assert proc.returncode == 3 and 'gc blocked' in proc.stdout and 'site-c' in proc.stdout
    before = bucket.snapshot()
    site_a.run('bin/ops/ant-shared', 'forget-site', 'site-c', '--apply')
    after = bucket.snapshot()
    assert set(before) - set(after) == {'_shared/_sites/site-c.json'}
    assert_untouched(before, after, ['c/', 'a/', 'b/', '_shared/Sun2026/'])
    out = site_a.run('bin/ops/ant-shared', 'gc', '--apply').stdout
    assert 'gc blocked' not in out
    shared_data.verify_folder(s3, name, folder)


def test_a_taken_site_id_fails_the_manifest_and_leaves_the_record(bucket):
    _two_sites(bucket)
    before = bucket.snapshot()
    impostor = bucket.site('site-c', 'c/', groups=('OnlyC',))
    impostor.config_path.write_text(impostor.config_path.read_text().replace(
        'datasets_deposit_site_id: site-c', 'datasets_deposit_site_id: site-a'))
    proc = impostor.run('bin/ops/ant-write-manifest', check=False)
    assert proc.returncode == 1 and 'registered with prefix' in proc.stdout + proc.stderr
    after = bucket.snapshot()
    assert after['_shared/_sites/site-a.json'] == before['_shared/_sites/site-a.json']
    assert_untouched(before, after, ['a/', 'b/', '_shared/'])


def test_deletes_of_ingest_prune_and_the_watcher_stay_inside_the_own_roots(bucket):
    """ant-ingest prune --include-catalog-orphans on a prefixed site and on a root site whose store has a
    folder named like another site's prefix, and delete_consumed with another site's incoming prefix."""
    import ingest_pipeline
    site_a, _site_b = _two_sites(bucket)
    root = bucket.site('site-root', '', groups=('RootGroup', 'b'))   # a group folder 'b' = B's prefix
    before_root = bucket.snapshot()
    out = _push(root).stdout
    _write_manifest(root)
    # the root site's push never writes into B's prefix, though its store has a folder named like it
    assert '[REFUSED] b/ds.h5ad' in out
    assert_untouched(before_root, bucket.snapshot(), ['b/', 'a/', '_shared/Sun2026/'])
    s3, name = bucket.s3, bucket.name
    for key in ('a/OnlyA/stale.h5ad', 'b/OnlyB/stale.h5ad', 'RootGroup/stale.h5ad', 'a/__incoming/p/x.h5ad',
                'b/__incoming/p/x.h5ad', 'a/OnlyA/static/artefacts/fig/v1/files/big.h5'):
        s3.put_object(Bucket=name, Key=key, Body=b'stale')
    # an artefact file (S3 only) and the duckdb of a catalogued dataset evicted here are not orphans
    (site_a.store / 'OnlyA' / 'ds.duckdb').unlink()

    before = bucket.snapshot()
    site_a.run('bin/ingest/ant-ingest', 'prune', '--include-catalog-orphans')
    after = bucket.snapshot()
    assert set(before) - set(after) == {'a/OnlyA/stale.h5ad'}
    assert_untouched(before, after, ['b/', '_shared/', 'RootGroup/'])

    before = after
    root.run('bin/ingest/ant-ingest', 'prune', '--include-catalog-orphans')
    after = bucket.snapshot()
    assert set(before) - set(after) == {'RootGroup/stale.h5ad'}
    assert_untouched(before, after, ['a/', 'b/', '_shared/'])

    # the watcher's delete of consumed keys: A may delete its own incoming key, never B's
    with using_config(site_a):
        deleted, skipped = ingest_pipeline.delete_consumed(
            s3, name, 'b/__incoming/', {'b/__incoming/p/x.h5ad': before['b/__incoming/p/x.h5ad'][0]})
        assert deleted == [] and skipped == ['b/__incoming/p/x.h5ad']
        deleted, _ = ingest_pipeline.delete_consumed(
            s3, name, 'a/__incoming/', {'a/__incoming/p/x.h5ad': before['a/__incoming/p/x.h5ad'][0]})
        assert deleted == ['a/__incoming/p/x.h5ad']
    final = bucket.snapshot()
    assert set(after) - set(final) == {'a/__incoming/p/x.h5ad'}


class IgnoresConditions:
    """A client like Hetzner Object Storage: accepts IfNoneMatch on PutObject and CopyObject and ignores it."""

    def __init__(self, client: Any):
        self._client = client

    def put_object(self, **kwargs: Any):
        kwargs.pop('IfNoneMatch', None)
        return self._client.put_object(**kwargs)

    def copy_object(self, **kwargs: Any):
        kwargs.pop('IfNoneMatch', None)
        return self._client.copy_object(**kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


def test_a_store_that_ignores_if_none_match_never_lets_a_shared_object_change(bucket):
    site_a, site_b = _two_sites(bucket)
    # site B holds the same dataset (same bytes), so both publish into the same folder at once
    shutil.copytree(site_a.store / 'Sun2026', site_b.store / 'Sun2026')
    s3 = IgnoresConditions(bucket.s3)
    cfg_a, cfg_b = site_a.cfg(), site_b.cfg()
    errors: List[BaseException] = []

    def publish(site: Site, cfg: Dict[str, Any]) -> None:
        try:
            shared_data.publish(site.store / 'Sun2026' / 'ds.md', site.store, s3, bucket.name, cfg, log=_quiet)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    before = bucket.snapshot()
    threads = [threading.Thread(target=publish, args=(site_a, cfg_a)),
               threading.Thread(target=publish, args=(site_b, cfg_b))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    folder = _meta(site_a.store / 'Sun2026' / 'ds.md')['shared_folder']
    assert _meta(site_b.store / 'Sun2026' / 'ds.md')['shared_folder'] == folder
    shared_data.verify_folder(bucket.s3, bucket.name, folder)
    assert_untouched(before, bucket.snapshot(), ['a/Sun2026/', 'a/OnlyA/', 'b/OnlyB/'])

    # a later write of other bytes to an existing shared key is refused by the HEAD, not by the store
    gate = s3_gate.S3Gate.for_config(s3, bucket.name, cfg_a)
    snapshot = bucket.snapshot()
    with pytest.raises(s3_gate.GateRefused, match='immutable'):
        gate.put_shared(folder + '/ds.h5ad', b'other bytes', hashlib.sha256(b'other bytes').hexdigest())
    assert bucket.snapshot() == snapshot


class FailingPut:
    """The site's client, with the writes ``fail_when(operation, key)`` names failing (a PUT the store rejects)."""

    def __init__(self, client: Any, fail_when):
        self._client = client
        self._fail_when = fail_when

    def _check(self, operation: str, key: str) -> None:
        if self._fail_when(operation, key):
            from botocore.exceptions import ClientError
            raise ClientError({'Error': {'Code': 'InternalError', 'Message': 'injected'}}, operation)

    def put_object(self, **kwargs: Any):
        self._check('put_object', kwargs['Key'])
        return self._client.put_object(**kwargs)

    def upload_file(self, filename, bucket, key, **kwargs: Any):
        self._check('upload_file', key)
        return self._client.upload_file(filename, bucket, key, **kwargs)

    def copy_object(self, **kwargs: Any):
        self._check('copy_object', kwargs['Key'])
        return self._client.copy_object(**kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


def test_publish_that_fails_before_the_manifest_or_the_md_leaves_the_site_as_it_was(bucket):
    site_a, _site_b = _two_sites(bucket)
    md = site_a.store / 'Sun2026' / 'ds.md'
    md_text = md.read_text()
    cfg_a = site_a.cfg()

    # the manifest PUT fails: data files are in the folder, no manifest, no reference, .md unchanged
    failing = FailingPut(bucket.s3, lambda op, key: key.endswith('/_manifest.json'))
    with pytest.raises(Exception, match='injected'):
        shared_data.publish(md, site_a.store, failing, bucket.name, cfg_a, log=_quiet)
    assert md.read_text() == md_text
    folder_keys = list(_shared_data_keys(bucket.snapshot()))
    assert folder_keys and not any(key.endswith('_manifest.json') for key in folder_keys)
    assert shared_data.read_refs(bucket.s3, bucket.name, 'a/')['folders'] == {}

    # the reference list write fails (after the manifest): the .md still does not point there
    failing = FailingPut(bucket.s3, lambda op, key: key.endswith('shared_refs.json'))
    with pytest.raises(Exception, match='injected'):
        shared_data.publish(md, site_a.store, failing, bucket.name, cfg_a, log=_quiet)
    assert md.read_text() == md_text

    # the retry completes and reuses what is there
    result = shared_data.publish(md, site_a.store, bucket.s3, bucket.name, cfg_a, log=_quiet)
    assert _meta(md)['shared_folder'] == result.folder
    assert result.written == []
    shared_data.verify_folder(bucket.s3, bucket.name, result.folder)


def test_a_push_killed_or_failing_mid_detach_keeps_the_pointer_and_retries(bucket):
    _site_a, site_b, folder = _publish_and_adopt(bucket)
    md_b = site_b.store / 'Sun2026' / 'ds.md'
    duck_b = site_b.store / 'Sun2026' / 'ds.duckdb'
    _change_duckdb(site_b)
    # make the changed duckdb big enough that a throttled upload can be killed in the middle
    import duckdb
    with duckdb.connect(str(duck_b)) as conn:
        conn.execute("CREATE TABLE padding AS SELECT range AS i, md5(range::VARCHAR) AS h FROM range(200000)")
    before = bucket.snapshot()

    full_env = {**os.environ, 'ANTHIVE_CONFIG': str(site_b.config_path)}
    full_env.pop('PYTHONPATH', None)
    proc = subprocess.Popen([sys.executable, str(REPO / 'bin/ops/ant-sync'), 'push', '--no-library',
                             '--no-rebuild-variability', '--max-bandwidth', '200K', '--max-concurrency', '1'],
                            env=full_env, cwd=str(site_b.root), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True)
    lines = []
    for line in proc.stdout:
        lines.append(line)
        if 'ds.duckdb' in line and line.startswith(('[UPLOAD]', '[UPDATE]')):
            time.sleep(1.0)
            proc.kill()
            break
    proc.wait(timeout=60)
    assert any('[DETACH]' in line for line in lines), ''.join(lines)
    assert _meta(md_b)['shared_folder'] == folder                 # killed: the pointer stays
    assert_untouched(before, bucket.snapshot(), ['a/', '_shared/'])
    shared_data.verify_folder(bucket.s3, bucket.name, folder)

    # a PUT that fails after the copy phase: the pointer stays as well
    failing = FailingPut(bucket.s3, lambda op, key: key == 'b/Sun2026/ds.duckdb')
    detachment = shared_data.detach_for_push(md_b, site_b.store, failing, bucket.name, 'b/', [duck_b], log=_quiet)
    assert detachment is not None and detachment.folder == folder
    with pytest.raises(Exception, match='injected'):
        failing.upload_file(str(duck_b), bucket.name, 'b/Sun2026/ds.duckdb')
    assert _meta(md_b)['shared_folder'] == folder

    # the next push finishes the detach
    _push(site_b)
    assert 'shared_folder' not in _meta(md_b)
    final = bucket.snapshot()
    assert_untouched(before, final, ['a/', '_shared/'])
    assert final['b/Sun2026/ds.duckdb'][1] == duck_b.stat().st_size
    shared_data.verify_folder(bucket.s3, bucket.name, folder)


def _run_together(*jobs: Tuple[str, Site, Tuple[str, ...]]) -> Dict[str, Any]:
    results: Dict[str, Any] = {}

    def task(label: str, site: Site, args: Tuple[str, ...]) -> None:
        try:
            results[label] = site.run(*args)
        except BaseException as exc:  # noqa: BLE001
            results[label] = exc

    threads = [threading.Thread(target=task, args=job) for job in jobs]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


def test_races_adopt_with_drop_own_copy_and_push_with_detach(bucket):
    site_a, site_b = _two_sites(bucket)
    site_a.run('bin/ops/ant-shared', 'publish', 'Sun2026/ds')
    folder = _meta(site_a.store / 'Sun2026' / 'ds.md')['shared_folder']
    site_c = bucket.site('site-c', 'c/', groups=('OnlyC',))
    _push(site_c)
    _write_manifest(site_c)
    before = bucket.snapshot()

    results = _run_together(('adopt', site_b, ('bin/ops/ant-shared', 'adopt', folder, '--download')),
                            ('drop', site_a, ('bin/ops/ant-shared', 'drop-own-copy', 'Sun2026/ds', '--apply')))
    assert all(isinstance(value, subprocess.CompletedProcess) for value in results.values()), results
    after = bucket.snapshot()
    assert not any(key.startswith('a/Sun2026/') for key in after)
    assert_untouched(before, after, ['b/OnlyB/', 'c/', '_shared/Sun2026/', 'a/OnlyA/'])
    shared_data.verify_folder(bucket.s3, bucket.name, folder)

    # C adopts; then B detaches (changed duckdb) while A pushes and C writes its manifest
    site_c.run('bin/ops/ant-shared', 'adopt', folder, '--download')
    _change_duckdb(site_b)
    before = bucket.snapshot()
    push = ('bin/ops/ant-sync', 'push', '--no-library', '--no-rebuild-variability')
    results = _run_together(('push_b', site_b, push), ('push_a', site_a, push),
                            ('manifest_c', site_c, ('bin/ops/ant-write-manifest',)))
    assert all(isinstance(value, subprocess.CompletedProcess) for value in results.values()), results
    after = bucket.snapshot()
    assert 'shared_folder' not in _meta(site_b.store / 'Sun2026' / 'ds.md')
    assert _meta(site_c.store / 'Sun2026' / 'ds.md')['shared_folder'] == folder
    assert_untouched(before, after, ['a/', 'c/', '_shared/Sun2026/'], allow=['c/_catalog/'])
    shared_data.verify_folder(bucket.s3, bucket.name, folder)


def test_evict_and_pull_on_the_adopting_site_touch_nothing_of_the_publisher(bucket):
    site_a, site_b, _folder = _publish_and_adopt(bucket)
    with site_b.config_path.open('a') as handle:
        handle.write('sync_policy:\n  mode: priority\n  max_local_gb: 0.000001\n')
    a_files = {path: (path.stat().st_ino, hashlib.sha256(path.read_bytes()).hexdigest())
               for path in (site_a.store / 'Sun2026').glob('ds.*')}
    before = bucket.snapshot()
    site_b.run('bin/ops/ant-sync', 'evict')
    site_b.run('bin/ops/ant-sync', 'pull', '--no-library', '--no-artefacts')
    assert bucket.snapshot() == before
    for path, (inode, digest) in a_files.items():
        assert path.stat().st_ino == inode and hashlib.sha256(path.read_bytes()).hexdigest() == digest

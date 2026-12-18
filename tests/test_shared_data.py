"""Shared datasets on one bucket (lib/shared_data.py, doc/DESIGN_shared_bucket.md).

Fake S3 only. Covers the folder key and the ``.md`` pointer, publish (create-only writes below ``_shared/``,
references before the ``.md``, own copies removed through the gate), copy-on-write at push time (detach),
adopt by hard link from another store, the hard-link break before every read-write duckdb open, and the
ant-sync push split.
"""
from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import json
import os
import re
from pathlib import Path
from typing import Any, Optional

import pytest

from ingest_watch_helpers import FakeS3, S3Error
import durable_io
import s3_gate
import shared_data
from metadata import parse_md_file

REPO = Path(__file__).resolve().parent.parent
SHA_LINE = re.compile(r'^sha256: .*$', re.MULTILINE)


class SharedFakeS3(FakeS3):
    """FakeS3 with the conditional writes and copies boto3 offers (IfNoneMatch, CopySourceIfMatch)."""

    def put_object(self, Bucket: str, Key: str, Body: Any, Metadata: Optional[dict] = None,  # noqa: N803
                   IfNoneMatch: Optional[str] = None, **kwargs: Any) -> None:  # noqa: N803
        if IfNoneMatch == '*' and Key in self.objects:
            raise S3Error('PreconditionFailed')
        self.calls.append(('put', Key))
        self.put(Key, Body if isinstance(Body, bytes) else Body.encode(), metadata=Metadata)

    def copy_object(self, Bucket: str, Key: str, CopySource: dict, Metadata: Optional[dict] = None,  # noqa: N803
                    MetadataDirective: str = 'COPY', CopySourceIfMatch: Optional[str] = None,  # noqa: N803
                    **kwargs: Any) -> None:
        source = self.objects[CopySource['Key']]
        if CopySourceIfMatch is not None and CopySourceIfMatch != f'"{source["etag"]}"':
            raise S3Error('PreconditionFailed')
        self.calls.append(('copy_object', CopySource['Key'], Key))
        self.objects[Key] = {**source, 'metadata': dict(Metadata or {}) if MetadataDirective == 'REPLACE'
                             else dict(source['metadata'])}

    def keys(self, prefix: str = '') -> set:
        return {key for key in self.objects if key.startswith(prefix)}

    def written_keys(self) -> list:
        return [call[-1] for call in self.calls if call[0] in ('put', 'upload', 'copy_object', 'copy')]


def _cfg(prefix: str, site_id: str) -> dict:
    return {'s3': {'bucket': 'b', 'prefix': prefix}, 'datasets_deposit_site_id': site_id}


def _quiet(_message: str) -> None:
    return None


@pytest.fixture(autouse=True)
def _fresh_registry_cache():
    s3_gate.forget_cached_registry()
    yield
    s3_gate.forget_cached_registry()


def _make_store(root: Path, h5ad: bytes = b'h5ad-bytes', duckdb: bytes = b'duckdb-bytes') -> Path:
    group = root / 'Sun2026'
    group.mkdir(parents=True)
    (group / 'index.md').write_text('---\ngroup: Sun2026\ngroup_id: sun26\n---\n', encoding='utf-8')
    (group / 'ds.h5ad').write_bytes(h5ad)
    (group / 'ds.duckdb').write_bytes(duckdb)
    (group / 'ds.layer.counts.by_gene.parquet').write_bytes(b'layer-bytes')
    sha = hashlib.sha256(h5ad).hexdigest()
    md = group / 'ds.md'
    md.write_text(f'---\nid: ds\ntitle: A dataset\nsha256: {sha}\nversion: 1.0.0\n---\nBody.\n', encoding='utf-8')
    (group / 'ds.h5ad.mus').write_text(f's3_bucket: b\ns3_key: {root.name}/Sun2026/ds.h5ad\nsha256: {sha}\n',
                                       encoding='utf-8')
    return md


def _push_own(s3: SharedFakeS3, md: Path, prefix: str) -> None:
    for path in shared_data.bundle_files(md.parent, md.stem):
        body = path.read_bytes()
        s3.put(f'{prefix}Sun2026/{path.name}', body, metadata={'sha256': hashlib.sha256(body).hexdigest()})


def _meta(md: Path) -> dict:
    meta, _ = parse_md_file(md)
    return meta or {}


def _publish(tmp_path: Path, s3: Optional[SharedFakeS3] = None, prefix: str = 'siteA/', site: str = 'siteA',
             **kwargs: Any):
    s3 = s3 or SharedFakeS3()
    md = _make_store(tmp_path / site)
    _push_own(s3, md, prefix)
    result = shared_data.publish(md, tmp_path / site, s3, 'b', _cfg(prefix, site), log=_quiet, **kwargs)
    return s3, md, result


# ── names and pointers ─────────────────────────────────────────────────────────


def test_folder_key_round_trip_and_refusals():
    files = {'ds.h5ad': {'sha256': 'a' * 64}, 'ds.duckdb': {'sha256': 'b' * 64}}
    key = shared_data.folder_key('Sun2026', 'ds', 'a' * 64, files)
    assert key.startswith('_shared/Sun2026/ds@aaaaaaaaaaaa-')
    name = shared_data.parse_folder_key(key)
    assert (name.rel_dir, name.basename, name.sha12) == ('Sun2026', 'ds', 'a' * 12)
    # the digest covers every file's sha256: another duckdb gives another folder
    other = shared_data.folder_key('Sun2026', 'ds', 'a' * 64, {**files, 'ds.duckdb': {'sha256': 'c' * 64}})
    assert other != key
    for bad in ('Sun2026/ds@aaaaaaaaaaaa-12345678', '_shared/_sites/x@aaaaaaaaaaaa-12345678',
                '_shared/../x/ds@aaaaaaaaaaaa-12345678', '_shared/ds@aaaaaaaaaaaa-12345678',
                '_shared/Sun2026/ds', '_shared/_gc/ds@aaaaaaaaaaaa-12345678'):
        with pytest.raises(shared_data.SharedError):
            shared_data.parse_folder_key(bad)
    with pytest.raises(shared_data.SharedError):
        shared_data.folder_key('', 'ds', 'a' * 64, files)
    with pytest.raises(shared_data.SharedError):
        shared_data.folder_key('_private', 'ds', 'a' * 64, files)


def test_pointer_states(tmp_path):
    md = tmp_path / 'Sun2026' / 'ds.md'
    md.parent.mkdir()
    folder = '_shared/Sun2026/ds@' + 'a' * 12 + '-12345678'
    assert shared_data.pointer_of({}, md, tmp_path).state == 'none'
    assert shared_data.pointer_of({'shared_folder': folder, 'sha256': 'a' * 64}, md, tmp_path).live
    assert shared_data.pointer_of({'shared_folder': folder, 'sha256': 'b' * 64}, md, tmp_path).state == 'stale'
    other_name = '_shared/Sun2026/other@' + 'a' * 12 + '-12345678'
    assert shared_data.pointer_of({'shared_folder': other_name, 'sha256': 'a' * 64}, md, tmp_path).state == 'invalid'
    other_dir = '_shared/Lee2025/ds@' + 'a' * 12 + '-12345678'
    assert shared_data.pointer_of({'shared_folder': other_dir, 'sha256': 'a' * 64}, md, tmp_path).state == 'invalid'
    assert shared_data.pointer_of({'shared_folder': 'x/y', 'sha256': 'a' * 64}, md, tmp_path).state == 'invalid'


# ── publish ─────────────────────────────────────────────────────────────────────


def test_publish_writes_folder_refs_then_md_and_removes_own_copies(tmp_path):
    s3, md, result = _publish(tmp_path)
    folder = result.folder
    assert _meta(md)['shared_folder'] == folder
    assert shared_data.read_pointer(md, tmp_path / 'siteA').live
    manifest = shared_data.verify_folder(s3, 'b', folder)
    assert set(manifest['files']) == {'ds.h5ad', 'ds.duckdb', 'ds.layer.counts.by_gene.parquet'}
    # the own copies went (through the gate); the .md and .mus stay the site's
    assert not s3.keys('siteA/Sun2026/')
    assert sorted(result.removed_own) == sorted(f'siteA/Sun2026/{name}' for name in manifest['files'])
    refs = shared_data.read_refs(s3, 'b', 'siteA/')
    assert refs['folders'] == {folder: ['Sun2026/ds.md']}
    assert json.loads(s3.objects['_shared/_sites/sitea.json']['body'])['prefix'] == 'siteA/'
    # the sidecar now names the shared h5ad
    assert f'{folder}/ds.h5ad' in (md.parent / 'ds.h5ad.mus').read_text()
    # every write below _shared/ went to a new key (create-only): no key was written twice
    shared_writes = [key for key in s3.written_keys() if key.startswith('_shared/') and '/_sites/' not in key]
    assert len(shared_writes) == len(set(shared_writes))


def test_publish_refs_name_the_folder_before_the_md(tmp_path, monkeypatch):
    s3 = SharedFakeS3()
    seen = {}
    original = shared_data._edit_md

    def spy(md_path, operations):
        seen['refs'] = shared_data.read_refs(s3, 'b', 'siteA/')
        return original(md_path, operations)

    monkeypatch.setattr(shared_data, '_edit_md', spy)
    _s3, _md, result = _publish(tmp_path, s3=s3)
    assert result.folder in seen['refs']['folders']


def test_publish_never_overwrites_a_shared_key(tmp_path):
    s3 = SharedFakeS3()
    md = _make_store(tmp_path / 'siteA')
    files = {path.name: shared_data._file_entry(path) for path in shared_data.bundle_files(md.parent, 'ds')}
    folder = shared_data.folder_key('Sun2026', 'ds', _meta(md)['sha256'], files)
    s3.put(f'{folder}/ds.duckdb', b'something else', metadata={'sha256': 'f' * 64})
    with pytest.raises(s3_gate.GateRefused):
        shared_data.publish(md, tmp_path / 'siteA', s3, 'b', _cfg('siteA/', 'siteA'), log=_quiet)
    assert s3.objects[f'{folder}/ds.duckdb']['body'] == b'something else'
    assert 'shared_folder' not in _meta(md)
    assert f'{folder}/_manifest.json' not in s3.objects


def test_second_site_publishing_the_same_files_reuses_the_folder(tmp_path):
    s3, _md_a, first = _publish(tmp_path)
    _s3, md_b, second = _publish(tmp_path, s3=s3, prefix='siteB/', site='siteB')
    assert second.folder == first.folder
    assert not [key for key in second.written if key.startswith('_shared/')]
    assert _meta(md_b)['shared_folder'] == first.folder


def test_publish_refuses_an_h5ad_that_is_not_the_md_version(tmp_path):
    s3 = SharedFakeS3()
    md = _make_store(tmp_path / 'siteA')
    (md.parent / 'ds.h5ad').write_bytes(b'another h5ad')
    with pytest.raises(shared_data.SharedError, match='sha256'):
        shared_data.publish(md, tmp_path / 'siteA', s3, 'b', _cfg('siteA/', 'siteA'), log=_quiet)
    assert not s3.keys('_shared/')


def test_publish_keep_own_copy(tmp_path):
    s3, _md, result = _publish(tmp_path, remove_own=False)
    assert not result.removed_own
    assert s3.keys('siteA/Sun2026/ds.')


# ── copy-on-write at push time ──────────────────────────────────────────────────


def _data_objects(s3: SharedFakeS3) -> dict:
    return {key: dict(obj) for key, obj in s3.objects.items()
            if key.startswith('_shared/') and not key.startswith('_shared/_sites/')}


def test_detach_live_copies_the_rest_and_drops_the_pointer(tmp_path):
    s3, md, result = _publish(tmp_path)
    shared_before = _data_objects(s3)
    (md.parent / 'ds.duckdb').write_bytes(b'duckdb-with-a-new-column')
    folder = shared_data.detach_for_push(md, tmp_path / 'siteA', s3, 'b', 'siteA/', [md.parent / 'ds.duckdb'],
                                         log=_quiet)
    assert folder == result.folder
    assert 'shared_folder' not in _meta(md)
    # the files the push does not replace now live below the own prefix, byte for byte
    assert s3.objects['siteA/Sun2026/ds.h5ad']['body'] == b'h5ad-bytes'
    assert s3.objects['siteA/Sun2026/ds.layer.counts.by_gene.parquet']['body'] == b'layer-bytes'
    assert 'siteA/Sun2026/ds.duckdb' not in s3.objects          # the pusher uploads its own
    assert _data_objects(s3) == shared_before                   # nothing below _shared/ changed
    assert 'siteA/Sun2026/ds.h5ad' in (md.parent / 'ds.h5ad.mus').read_text()
    # a second detach finds no pointer
    assert shared_data.detach_for_push(md, tmp_path / 'siteA', s3, 'b', 'siteA/', [], log=_quiet) is None


def test_detach_stale_pointer_only_drops_the_key(tmp_path):
    s3, md, _result = _publish(tmp_path)
    md.write_text(SHA_LINE.sub('sha256: ' + 'e' * 64, md.read_text()))
    copies_before = [call for call in s3.calls if call[0] == 'copy_object']
    shared_data.detach_for_push(md, tmp_path / 'siteA', s3, 'b', 'siteA/', [md.parent / 'ds.h5ad'], log=_quiet)
    assert 'shared_folder' not in _meta(md)
    assert [call for call in s3.calls if call[0] == 'copy_object'] == copies_before


def test_detach_refuses_an_own_prefix_below_shared(tmp_path):
    s3, md, _result = _publish(tmp_path)
    with pytest.raises(shared_data.SharedError):
        shared_data.detach(md, tmp_path / 'siteA', s3, 'b', '_shared/x/', log=_quiet)
    assert _meta(md).get('shared_folder')


# ── adopt and the hard-link invariant ───────────────────────────────────────────


def test_adopt_hard_links_and_a_writer_breaks_the_link(tmp_path):
    s3, md_a, result = _publish(tmp_path)
    store_b = tmp_path / 'siteB'
    store_b.mkdir()
    adopted = shared_data.adopt(result.folder, store_b, s3, 'b', _cfg('siteB/', 'siteB'),
                                source_store=tmp_path / 'siteA', log=_quiet)
    duck_a, duck_b = md_a.parent / 'ds.duckdb', store_b / 'Sun2026' / 'ds.duckdb'
    assert duck_b in adopted.linked
    assert duck_a.stat().st_ino == duck_b.stat().st_ino
    assert shared_data.read_pointer(adopted.md_path, store_b).live
    assert (store_b / 'Sun2026' / 'index.md').is_file()
    assert result.folder in shared_data.read_refs(s3, 'b', 'siteB/')['folders']
    # a writer on site B gets its own inode first; site A's file is untouched
    assert durable_io.break_hard_link(duck_b) is True
    duck_b.write_bytes(b'site B wrote here')     # stands in for DuckDB writing in place
    assert duck_a.read_bytes() == b'duckdb-bytes'
    assert durable_io.break_hard_link(duck_b) is False


def test_annotation_writer_leaves_the_other_name_untouched(tmp_path):
    pytest.importorskip('duckdb')
    import pandas as pd
    from anthive_db import AnnotationWriter
    from test_annotation_writer import CELL_NAMES, build_synthetic_duckdb

    original = tmp_path / 'a.duckdb'
    build_synthetic_duckdb(original)
    linked = tmp_path / 'b.duckdb'
    os.link(original, linked)
    before = hashlib.sha256(original.read_bytes()).hexdigest()
    values = pd.Series({name: float(index) for index, name in enumerate(CELL_NAMES)})
    with AnnotationWriter(linked, annotator='test', run_id='r1', catalog='c') as writer:
        writer.add_numerical('score_x', values, source_hash='h')
        writer.commit()
    assert hashlib.sha256(original.read_bytes()).hexdigest() == before
    assert original.stat().st_ino != linked.stat().st_ino
    assert original.stat().st_nlink == 1


def test_adopt_refuses_an_existing_md_that_points_elsewhere(tmp_path):
    s3, _md_a, result = _publish(tmp_path)
    store_b = tmp_path / 'siteB'
    _make_store(store_b)
    with pytest.raises(shared_data.SharedError, match='refusing'):
        shared_data.adopt(result.folder, store_b, s3, 'b', _cfg('siteB/', 'siteB'), log=_quiet)


def test_adopt_from_the_bucket_downloads_and_verifies(tmp_path):
    s3, _md_a, result = _publish(tmp_path)
    store_b = tmp_path / 'siteB'
    store_b.mkdir()
    adopted = shared_data.adopt(result.folder, store_b, s3, 'b', _cfg('siteB/', 'siteB'), download=True,
                                log=_quiet)
    assert len(adopted.downloaded) == 3
    assert (store_b / 'Sun2026' / 'ds.h5ad').read_bytes() == b'h5ad-bytes'
    assert _meta(adopted.md_path)['shared_folder'] == result.folder


#: read-write duckdb opens that need no break_hard_link: files the tool itself just made
RW_OPEN_EXEMPT = {
    ('bin/ingest/ant-convert', 'build_path'),          # a new build file
    ('bin/ingest/ant-drop-indexes', 'tmp_path'),       # a private copy
    ('lib/de_storage.py', 'ant-convert is the only writer'),   # the build file, before it is placed
    ('lib/ingest_pipeline.py', 'copy_duckdb'),         # the DE import's work copy
}
RW_CONNECT = re.compile(r'duckdb\.connect\((?P<args>.*)$')


def test_every_read_write_duckdb_open_breaks_hard_links_first():
    problems = []
    for folder in ('bin', 'lib', 'web'):
        for path in sorted((REPO / folder).rglob('*')):
            if not path.is_file() or path.suffix not in ('', '.py') or '__pycache__' in path.parts:
                continue
            try:
                lines = path.read_text(encoding='utf-8').splitlines()
            except (UnicodeDecodeError, OSError):
                continue
            rel = path.relative_to(REPO).as_posix()
            for number, line in enumerate(lines):
                if '``' in line:
                    continue                     # a docstring naming the call
                match = RW_CONNECT.search(line.split('#', 1)[0])
                if not match:
                    continue
                args = match['args'].strip()
                if args.startswith(')') or 'memory' in args or 'read_only=True' in args or args.startswith('config='):
                    continue
                window = '\n'.join(lines[max(0, number - 40):number + 1])
                if 'break_hard_link' in window:
                    continue
                if any(rel == exempt and token in window for exempt, token in RW_OPEN_EXEMPT):
                    continue
                problems.append(f'{rel}:{number + 1}: {line.strip()}')
    assert not problems, 'read-write duckdb opens without durable_io.break_hard_link:\n' + '\n'.join(problems)


# ── ant-sync ────────────────────────────────────────────────────────────────────


def _load_sync():
    script = REPO / 'bin' / 'ops' / 'ant-sync'
    loader = importlib.machinery.SourceFileLoader('ant_sync_shared_test', str(script))
    spec = importlib.util.spec_from_loader('ant_sync_shared_test', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_ant_sync_push_skips_unchanged_shared_files_and_detaches_on_change(tmp_path):
    sync = _load_sync()
    s3, md, result = _publish(tmp_path)
    store = tmp_path / 'siteA'
    files = [(path, f'Sun2026/{path.name}') for path in shared_data.bundle_files(md.parent, 'ds')]
    rest, skipped = sync._push_shared(files, s3, 'b', 'siteA/', store, dry_run=False)
    assert (rest, skipped) == ([], 3)
    assert _meta(md)['shared_folder'] == result.folder

    (md.parent / 'ds.duckdb').write_bytes(b'a newer duckdb')
    rest, skipped = sync._push_shared(files, s3, 'b', 'siteA/', store, dry_run=True)
    assert skipped == 0 and len(rest) == 3
    assert _meta(md)['shared_folder'] == result.folder            # a dry run changes nothing

    rest, skipped = sync._push_shared(files, s3, 'b', 'siteA/', store, dry_run=False)
    assert skipped == 0 and len(rest) == 3
    assert 'shared_folder' not in _meta(md)
    assert s3.objects['siteA/Sun2026/ds.h5ad']['body'] == b'h5ad-bytes'
    assert 'siteA/Sun2026/ds.duckdb' not in s3.objects


def test_ant_sync_listing_reads_a_shared_dataset_from_its_folder(tmp_path):
    sync = _load_sync()
    s3, _md, result = _publish(tmp_path)
    store = tmp_path / 'siteA'
    sync._SHARED_READ_KEYS.clear()
    index = {'Sun2026/ds.h5ad': 1}
    sync._apply_shared_overlay(index, s3, 'b', store, None, include_static=False, with_mtime=False)
    assert index['Sun2026/ds.h5ad'] == len(b'h5ad-bytes')
    assert 'Sun2026/ds.duckdb' in index
    assert sync._read_key('Sun2026/ds.h5ad', 'siteA/') == f'{result.folder}/ds.h5ad'
    assert sync._read_key('Sun2026/other.h5ad', 'siteA/') == 'siteA/Sun2026/other.h5ad'
    sync._SHARED_READ_KEYS.clear()


# ── ant-serve ───────────────────────────────────────────────────────────────────


def test_ant_serve_reads_a_shared_dataset_from_its_folder():
    pytest.importorskip('duckdb')
    from test_connection_pool import _load_serve_parts

    serve = _load_serve_parts(shared_data=shared_data)
    registry = serve.DatabaseRegistry.__new__(serve.DatabaseRegistry)
    registry._s3_config = {'bucket': 'b', 'prefix': 'siteA/'}
    folder = '_shared/Sun2026/ds@' + 'a' * 12 + '-12345678'
    registry._db_extra = {'sun26/ds': {'shared_folder': folder}, 'sun26/own': {}}
    assert registry._dataset_s3_key('sun26/ds', Path('Sun2026/ds.h5ad')) == f'{folder}/ds.h5ad'
    assert registry._dataset_s3_key('sun26/own', Path('Sun2026/own.h5ad')) == 'siteA/Sun2026/own.h5ad'
    s3 = SharedFakeS3()
    s3.put(f'{folder}/ds.duckdb', b'x')
    s3.put(f'{folder}/ds.h5ad', b'x')
    s3.put('siteA/Sun2026/own.duckdb', b'x')
    assert registry._s3_shared_duckdb_keys(s3) == {f'{folder}/ds.duckdb'}

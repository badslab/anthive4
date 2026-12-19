"""The S3 gate (lib/s3_gate.py, doc/DESIGN_multi_bucket.md "Who may write what").

Every S3 delete in lib/ and bin/ goes through the gate (the source scans below fail on a raw call), and the
dataset pushers check every write with it. The rules: a site writes and deletes only in its own collections,
in named buckets with mode rw whose marker does not name another writer; site-level keys only in the default
bucket; never a copied dataset (``source:``), never the bucket marker; the ingestion prefixes as before.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import config
import ingest_pipeline
import ingest_versions
import s3_gate
import storage
from ingest_watch_helpers import FakeS3

REPO = Path(__file__).resolve().parent.parent
SITE = 'lab-site'


@pytest.fixture(autouse=True)
def _fresh_marker_cache():
    storage.forget_cached_markers()
    yield
    storage.forget_cached_markers()


def _multi_cfg(site: str = SITE) -> dict:
    """lab (default, rw) and part (ro) side by side in bucket phys, other (rw) at the root of phys2."""
    cfg = {'datasets_deposit_site_id': site, 'storage': {'default_bucket': 'lab', 'buckets': {
        'lab': {'bucket': 'phys', 'prefix': 'lab'},
        'part': {'bucket': 'phys', 'prefix': 'part', 'mode': 'ro'},
        'other': {'bucket': 'phys2', 'prefix': ''}}}}
    config.apply_storage(cfg)
    return cfg


def _store(root: Path) -> Path:
    """Collections G1 (default bucket), P1 (part), X1 (other), C1 (a copied dataset), Q1 (an unknown bucket)."""
    for folder, bucket in (('G1', None), ('P1', 'part'), ('X1', 'other'), ('C1', None), ('Q1', 'nowhere')):
        (root / folder).mkdir(parents=True)
        line = f'bucket: {bucket}\n' if bucket else ''
        (root / folder / 'index.md').write_text(f'---\ngroup: {folder}\n{line}---\n')
    (root / 'C1' / 'ds.md').write_text('---\nid: ds\nsource:\n  site: elsewhere\n  bucket: other\n---\n')
    (root / 'G1' / 'ds.md').write_text('---\nid: ds\n---\n')
    return root


def _gate(s3, physical: str, tmp_path: Path, cfg=None, **kwargs) -> s3_gate.S3Gate:
    store = tmp_path / 'store'
    if not store.exists():
        _store(store)
    return s3_gate.S3Gate.for_config(s3, physical, cfg or _multi_cfg(), store=store, **kwargs)


def _refused(gate: s3_gate.S3Gate, key: str, deleting: bool = False) -> str:
    with pytest.raises(s3_gate.GateRefused) as caught:
        (gate.check_delete if deleting else gate.check_write)(key)
    return caught.value.reason_code


# ── the source scan: no raw delete outside the gate ─────────────────────────────


#: the gate itself, and the router that forwards its calls (it names the delete calls only to refuse them on a
#: read-only bucket; it starts none: ``test_the_router_starts_no_delete``)
GATE_MODULES = {'lib/s3_gate.py', 'lib/s3_router.py'}


def test_the_router_starts_no_delete():
    import ast
    tree = ast.parse((REPO / 'lib' / 's3_router.py').read_text(encoding='utf-8'))
    calls = [node.func.attr for node in ast.walk(tree)
             if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)]
    assert not {'delete_object', 'delete_objects', 'delete_bucket'} & set(calls)


def _sources():
    for folder in ('bin', 'lib', 'web'):
        for path in sorted((REPO / folder).rglob('*')):
            if not path.is_file() or '__pycache__' in path.parts or path.suffix in ('.pyc', '.md', '.yaml', '.html',
                                                                                    '.js', '.css'):
                continue
            try:
                text = path.read_text(encoding='utf-8')
            except (UnicodeDecodeError, OSError):
                continue
            if path.suffix == '.py' or text.startswith('#!') and 'python' in text.split('\n', 1)[0] \
                    or text.startswith('#!/usr/bin/env -S uv run'):
                yield path.relative_to(REPO).as_posix(), text


def _strip_comments(text: str) -> str:
    return '\n'.join(line.split('#', 1)[0] for line in text.splitlines())


#: a boto3 delete call: ``x.delete_object(Bucket=...)`` / ``x.delete_objects(**kwargs)``, also over several
#: lines, and the method looked up by name
RAW_DELETE = re.compile(r"""\.delete_objects?\(\s*(?:Bucket\s*=|\*\*)|['"]delete_objects?['"]""")


def test_no_raw_s3_delete_outside_the_gate():
    offenders = []
    for name, text in _sources():
        if name in GATE_MODULES:
            continue
        code = _strip_comments(text)
        for match in RAW_DELETE.finditer(code):
            line = code.count('\n', 0, match.start()) + 1
            offenders.append(f'{name}:{line}: {code.splitlines()[line - 1].strip()}')
    assert offenders == [], 'delete through lib/s3_gate.py (delete_object / delete_objects):\n' + '\n'.join(offenders)


def test_scan_catches_a_raw_delete():
    sample = "client.delete_object(\n    Bucket=bucket, Key=key)\nother.delete_objects(**kwargs)\ngetattr(c, 'delete_object')"
    assert len(RAW_DELETE.findall(sample)) == 3
    assert not RAW_DELETE.search("s3_gate.delete_object(s3, bucket, key)")


#: boto3 calls that remove or expire stored objects (the resource API's ``.delete()`` is caught by
#: ``RESOURCE_API`` below, a lifecycle rule would expire objects of every site)
DELETE_METHODS = {'delete_object', 'delete_objects', 'delete_bucket', 'put_bucket_lifecycle_configuration',
                  'put_bucket_lifecycle'}
RESOURCE_API = re.compile(r"""\.resource\(\s*['"]s3['"]|\bServiceResource\b|\.Object\(|\.Bucket\(|\.objects\.""")


def _raw_delete_offenders(name: str, text: str) -> list:
    """AST scan: a raw boto3 call takes keyword arguments only, a gate call takes the key as a positional
    argument. So every reference to a delete method is an offender unless it is called with at least one
    positional argument and no ``Bucket=`` / ``Delete=`` keyword (``**kwargs`` passes only next to a positional
    key); a bare reference (an alias such as
    ``remove = s3.delete_object``) and a lookup by name (``getattr(s3, 'delete_object')``) always are."""
    import ast
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return [f'{name}: does not parse']
    called = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    offenders = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in DELETE_METHODS:
            positional = [arg for arg in node.args if not isinstance(arg, ast.Starred)]
            keywords = {keyword.arg for keyword in node.keywords}
            if not positional or len(positional) != len(node.args) or keywords & {'Bucket', 'Delete'}:
                offenders.append(f'{name}:{node.lineno}: call of .{node.func.attr} with boto3 arguments')
        elif isinstance(node, ast.Attribute) and node.attr in DELETE_METHODS and id(node) not in called:
            offenders.append(f'{name}:{node.lineno}: reference to .{node.attr} (an alias of a raw delete)')
        elif isinstance(node, ast.Constant) and node.value in DELETE_METHODS:
            offenders.append(f'{name}:{node.lineno}: the name {node.value!r} as a string')
    for match in RESOURCE_API.finditer(_strip_comments(text)):
        line = text.count('\n', 0, match.start()) + 1
        offenders.append(f'{name}:{line}: the boto3 resource API (its .delete() bypasses the gate)')
    return offenders


def test_no_raw_s3_delete_outside_the_gate_by_syntax_tree():
    """The regex above misses ``delete_object(Key=k, Bucket=b)``, aliases and the resource API; this scan
    does not (a delete method may appear only as a gate call with a positional key)."""
    offenders = []
    for name, text in _sources():
        if name in GATE_MODULES:
            continue
        offenders.extend(_raw_delete_offenders(name, text))
    assert offenders == [], 'delete through lib/s3_gate.py:\n' + '\n'.join(offenders)


@pytest.mark.parametrize('code', [
    "client.delete_object(Key=key, Bucket=bucket)",
    "client.delete_object(\n    Key=key,\n    Bucket=bucket)",
    "remove = client.delete_object\nremove(Bucket=b, Key=k)",
    "getattr(client, 'delete_objects')(Bucket=b, Delete={})",
    "client.delete_objects(**kwargs)",
    "client.delete_object(*args)",
    "boto3.resource('s3').Bucket(b).objects.filter(Prefix=p).delete()",
    "s3.Object(b, k).delete()",
    "client.put_bucket_lifecycle_configuration(Bucket=b, LifecycleConfiguration={})",
    "gate.delete_object(key, Bucket=b)",
])
def test_syntax_tree_scan_catches_every_bypass(code):
    assert _raw_delete_offenders('sample.py', code), code


@pytest.mark.parametrize('code', [
    "s3_gate.delete_object(s3, bucket, key)",
    "gate.delete_object(own_key)",
    "gate.delete_objects(batch)",
    "s3_gate.delete_object(s3, bucket, key, extra_roots=(prefix,), IfMatch=etag)",
])
def test_syntax_tree_scan_allows_gate_calls(code):
    assert _raw_delete_offenders('sample.py', code) == []


# ── the rules ───────────────────────────────────────────────────────────────────


def test_own_collections_in_writable_buckets_pass(tmp_path):
    s3 = FakeS3()
    _gate(s3, 'phys', tmp_path).check_write('lab/G1/ds.h5ad')
    _gate(s3, 'phys', tmp_path).check_delete('lab/G1/_versions/ds/1.0.0/ds.h5ad')
    _gate(s3, 'phys2', tmp_path).check_write('X1/b.h5ad')


def test_a_read_only_bucket_is_never_written_or_deleted(tmp_path):
    gate = _gate(FakeS3(), 'phys', tmp_path)
    assert _refused(gate, 'part/P1/a.h5ad') == 'read_only_bucket'
    assert _refused(gate, 'part/P1/a.h5ad', deleting=True) == 'read_only_bucket'


def test_a_collection_counts_only_in_the_bucket_it_declares(tmp_path):
    gate = _gate(FakeS3(), 'phys', tmp_path)
    assert _refused(gate, 'lab/X1/a.h5ad') == 'other_bucket'          # X1 lives in bucket other
    assert _refused(gate, 'lab/Q1/a.h5ad') == 'other_bucket'          # Q1 names a bucket nobody configures
    assert _refused(gate, 'lab/Nope/a.h5ad') == 'no_collection'


def test_keys_outside_every_named_bucket_of_a_data_bucket_are_refused(tmp_path):
    gate = _gate(FakeS3(), 'phys', tmp_path)
    assert _refused(gate, 'elsewhere/G1/a.h5ad') == 'outside'
    assert _refused(gate, 'elsewhere/G1/a.h5ad', deleting=True) == 'outside'


def test_site_level_keys_only_in_the_default_bucket(tmp_path):
    s3 = FakeS3()
    _gate(s3, 'phys', tmp_path).check_write('lab/_catalog/manifest.json')
    _gate(s3, 'phys', tmp_path).check_write('lab/module_variability.parquet')
    assert _refused(_gate(s3, 'phys2', tmp_path), '_catalog/manifest.json') == 'site_level_not_default'


def test_the_marker_and_copied_datasets_are_refused(tmp_path):
    gate = _gate(FakeS3(), 'phys', tmp_path)
    assert _refused(gate, 'lab/_anthive_bucket.json') == 'marker_key'
    assert _refused(gate, 'lab/C1/ds.h5ad') == 'copied_dataset'
    assert _refused(gate, 'lab/C1/_versions/ds/1.0.0/ds.h5ad', deleting=True) == 'copied_dataset'


@pytest.mark.parametrize('name, writer, code', [('lab', 'another-site', 'marker_other_writer'),
                                                ('wrong', SITE, 'marker_wrong_name')])
def test_a_marker_that_names_another_writer_or_bucket_refuses(tmp_path, name, writer, code):
    s3 = FakeS3()
    s3.put('lab/_anthive_bucket.json', storage.marker_body(name, writer))
    assert _refused(_gate(s3, 'phys', tmp_path), 'lab/G1/ds.h5ad') == code


def test_a_marker_naming_this_site_or_no_marker_allows(tmp_path):
    s3 = FakeS3()
    _gate(s3, 'phys', tmp_path).check_write('lab/G1/ds.h5ad')                # missing: allowed with a warning
    storage.forget_cached_markers()
    s3.put('lab/_anthive_bucket.json', storage.marker_body('lab', SITE))
    _gate(s3, 'phys', tmp_path).check_write('lab/G1/ds.h5ad')


def test_the_ingestion_prefixes_stay_open(tmp_path):
    gate = _gate(FakeS3(), 'phys', tmp_path)
    gate.check_write('lab/__incoming/G9/x.h5ad')
    gate.check_delete('lab/__incoming/G9/x.h5ad')
    gate.check_delete(f'lab/__deposits/{SITE}/d1/x.h5ad')


def test_an_ingestion_bucket_outside_the_named_buckets_deletes_only_below_its_roots(tmp_path):
    gate = _gate(FakeS3(), 'ingest', tmp_path, extra_roots=('central/',))
    gate.check_write('anything/at/all')
    gate.check_delete('central/x')
    assert _refused(gate, 'other/x', deleting=True) == 'outside'


def test_a_site_without_buckets_deletes_at_a_root_it_declares(tmp_path):
    """No bucket in the config (a tool handed a bucket of its own): '' among the roots is the old root site."""
    store = _store(tmp_path / 'store')
    gate = s3_gate.S3Gate.for_config(FakeS3(), 'b', {'datasets_deposit_site_id': SITE}, extra_roots=('',),
                                     store=store)
    gate.check_delete('G1/_versions/ds/1.0.0/ds.h5ad')
    plain = s3_gate.S3Gate.for_config(FakeS3(), 'b', {'datasets_deposit_site_id': SITE}, store=store)
    assert _refused(plain, 'G1/a.h5ad', deleting=True) == 'outside'


def test_a_legacy_site_keeps_its_prefix_rule(tmp_path):
    cfg = {'s3': {'bucket': 'b', 'prefix': 'site'}, 'datasets_deposit_site_id': SITE}
    gate = _gate(FakeS3(), 'b', tmp_path, cfg=cfg)
    gate.check_write('site/G1/ds.h5ad')
    gate.check_delete('site/G1/_versions/ds/1.0.0/ds.h5ad')
    assert _refused(gate, 'other/G1/ds.h5ad') == 'outside'
    assert _refused(gate, '_shared/_sites/dev.json', deleting=True) == 'outside'


@pytest.mark.parametrize('key', ['', '/abs', 'a//b', 'a/../b', 'a/./b'])
def test_malformed_keys_are_refused(tmp_path, key):
    assert _refused(_gate(FakeS3(), 'phys', tmp_path), key, deleting=True) == 'malformed'


# ── the call sites ───────────────────────────────────────────────────────────


def test_batch_delete_refuses_before_deleting_anything(tmp_path):
    s3 = FakeS3()
    s3.put('lab/G1/a', b'1')
    gate = _gate(s3, 'phys', tmp_path)
    with pytest.raises(s3_gate.GateRefused):
        gate.delete_objects(['lab/G1/a', 'part/P1/y'])
    assert 'lab/G1/a' in s3.objects


def test_delete_consumed_removes_incoming_keys():
    s3 = FakeS3()
    etag = s3.put('__incoming/G1/a.h5ad', b'x')
    deleted, skipped = ingest_pipeline.delete_consumed(s3, 'b', '__incoming/', {'__incoming/G1/a.h5ad': etag})
    assert deleted == ['__incoming/G1/a.h5ad'] and skipped == []


def test_version_purge_refuses_a_key_of_a_read_only_bucket(tmp_path, monkeypatch):
    store = _store(tmp_path / 'store')
    monkeypatch.setattr(config, 'get_config', lambda: _multi_cfg())
    s3 = FakeS3()
    s3.put('part/P1/_versions/a/1.0.0/a.h5ad', b'x')
    plan = ingest_versions.PurgePlan(db_id='P1/a', dataset_dir=store / 'P1', rel_dir='P1', basename='a',
                                     current_version='2.0.0', keep=1, remove_versions=['1.0.0'],
                                     s3_keys=['part/P1/_versions/a/1.0.0/a.h5ad'], catalog_prefix='part/')
    with pytest.raises(s3_gate.GateRefused):
        ingest_versions.purge(plan, s3, 'phys')
    assert 'part/P1/_versions/a/1.0.0/a.h5ad' in s3.objects


def test_write_marker_refuses_a_read_only_bucket(tmp_path):
    s3 = FakeS3()
    result = _gate(s3, 'phys', tmp_path).write_marker('lab')
    assert json.loads(s3.objects['lab/_anthive_bucket.json']['body'])['writer'] == SITE, result
    with pytest.raises(storage.StorageError):
        _gate(s3, 'phys', tmp_path).write_marker('part')


def test_no_code_builds_a_shared_key():
    """The 2.52 shared folders are retired: no source builds a ``_shared/`` key any more (the leftover object
    ``_shared/_sites/<site>.json`` stays in the bucket until an admin removes it)."""
    offenders = sorted(name for name, text in _sources() if re.search(r"""['"]_shared/""", _strip_comments(text)))
    assert offenders == [], offenders


@pytest.mark.parametrize('path, function', [('lib/ingest_pipeline.py', '_upload'), ('lib/h5ad_merge.py', '_upload'),
                                            ('bin/ops/ant-sync', 'cmd_push')])
def test_the_dataset_pushers_check_every_write(path, function):
    """The catalog push of the ingest pipeline, the h5ad merge and ant-sync push pass each key through the
    gate's write check before the upload."""
    source = (REPO / path).read_text(encoding='utf-8')
    body = source.split(f'def {function}(', 1)[1].split('\n    def ', 1)[0].split('\ndef ', 1)[0]
    assert 'check_write(' in body and body.index('check_write(') < body.index('upload_file(')

"""The S3 delete gate and the ``_shared/`` write rules (lib/s3_gate.py, doc/DESIGN_shared_bucket.md).

Several sites live off one bucket; no site may delete what another site or the shared datasets use. Every S3
delete in lib/ and bin/ goes through the gate (the source scan below fails on a raw call), and only the shared
gc holds the capability to delete below ``_shared/``.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Optional

import pytest

import ingest_pipeline
import ingest_versions
import s3_gate
from ingest_watch_helpers import FakeS3

REPO = Path(__file__).resolve().parent.parent


class MetaFakeS3(FakeS3):
    """FakeS3 whose put_object keeps Metadata and honours IfNoneMatch (as boto3 against AWS)."""

    def put_object(self, Bucket: str, Key: str, Body: Any, Metadata: Optional[dict] = None,  # noqa: N803
                   IfNoneMatch: Optional[str] = None, **kwargs: Any) -> None:  # noqa: N803
        if IfNoneMatch == '*' and Key in self.objects:
            raise ingest_pipeline_error('PreconditionFailed')
        self.calls.append(('put', Key))
        self.put(Key, Body if isinstance(Body, bytes) else Body.encode(), metadata=Metadata)


class _CodedError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.response = {'Error': {'Code': code}}


def ingest_pipeline_error(code: str) -> Exception:
    return _CodedError(code)


def _cfg(prefix: str, site_id: str, bucket: str = 'b') -> dict:
    return {'s3': {'bucket': bucket, 'prefix': prefix}, 'datasets_deposit_site_id': site_id}


def _register(s3: FakeS3, site_id: str, prefix: str) -> None:
    record = s3_gate.SiteRecord(site_id=site_id, prefix=s3_gate.normalise_prefix(prefix),
                                catalog_prefix=s3_gate.normalise_prefix(prefix), last_seen='2026-12-18T00:00:00Z')
    s3.put(f'{s3_gate.SITES_DIR}{site_id}.json', record.to_json())


@pytest.fixture(autouse=True)
def _fresh_registry_cache():
    s3_gate.forget_cached_registry()
    yield
    s3_gate.forget_cached_registry()


# ── the source scan: no raw delete outside the gate ─────────────────────────────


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
        if name == 'lib/s3_gate.py':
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
        if name == 'lib/s3_gate.py':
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


def test_only_the_shared_gc_holds_the_gc_capability():
    users = sorted(name for name, text in _sources()
                   if name != 'lib/s3_gate.py' and re.search(r'\bgc_capability\(|_GC_CAPABILITY', _strip_comments(text)))
    assert set(users) <= {'lib/shared_gc.py'}, users


def test_shared_keys_are_built_only_by_the_shared_modules():
    """Nobody else builds a ``_shared/`` key (the place of the immutable folders and the registry)."""
    allowed = {'lib/s3_gate.py', 'lib/shared_data.py', 'lib/shared_gc.py', 'bin/ops/ant-shared'}
    offenders = sorted(name for name, text in _sources()
                       if name not in allowed and re.search(r"""['"]_shared/""", _strip_comments(text)))
    assert offenders == [], offenders


# ── check_delete ─────────────────────────────────────────────────────────────


def test_root_site_refuses_shared_and_registered_foreign_prefixes():
    s3 = FakeS3()
    _register(s3, 'intern', 'intern')
    _register(s3, 'dev', '')
    gate = s3_gate.S3Gate.for_config(s3, 'b', _cfg('', 'dev'))
    gate.check_delete('G1/a.h5ad')
    gate.check_delete('__incoming/G1/a.h5ad')
    for key in ('_shared/G1/a@0123456789ab-01234567/a.h5ad', 'intern/G1/a.h5ad', '_shared/_sites/intern.json'):
        with pytest.raises(s3_gate.GateRefused):
            gate.check_delete(key)


def test_prefixed_site_deletes_only_below_its_roots():
    s3 = FakeS3()
    _register(s3, 'dev', '')
    _register(s3, 'anthive', 'anthive')
    _register(s3, 'nested', 'anthive/inner')
    gate = s3_gate.S3Gate.for_config(s3, 'b', _cfg('anthive', 'anthive'))
    gate.check_delete('anthive/G1/a.h5ad')
    gate.check_delete('anthive/__incoming/G1/a.h5ad')
    for key in ('G1/a.h5ad', 'intern/G1/a.h5ad', 'anthive/inner/G1/a.h5ad', '_shared/x/a.h5ad'):
        with pytest.raises(s3_gate.GateRefused):
            gate.check_delete(key)


def test_malformed_keys_are_refused():
    gate = s3_gate.S3Gate.for_config(FakeS3(), 'b', _cfg('', 'dev'))
    for key in ('', '/G1/a', 'G1/../intern/a', 'G1//a', 'G1/\x00a'):
        with pytest.raises(s3_gate.GateRefused):
            gate.check_delete(key)


def test_unreadable_registry_fails_closed_for_a_root_site_only():
    s3 = FakeS3()
    s3.list_error = RuntimeError('AccessDenied')
    root = s3_gate.S3Gate.for_config(s3, 'b', _cfg('', 'dev'))
    with pytest.raises(s3_gate.GateRefused, match='registry'):
        root.check_delete('G1/a.h5ad')
    prefixed = s3_gate.S3Gate.for_config(s3, 'b', _cfg('anthive', 'anthive'))
    prefixed.check_delete('anthive/G1/a.h5ad')
    with pytest.raises(s3_gate.GateRefused):
        prefixed.check_delete('G1/a.h5ad')


def test_stale_record_with_own_prefix_is_not_foreign():
    s3 = FakeS3()
    _register(s3, 'oldname', 'anthive')
    gate = s3_gate.S3Gate.for_config(s3, 'b', _cfg('anthive', 'anthive'))
    gate.check_delete('anthive/G1/a.h5ad')


def test_bad_registry_record_is_left_out_and_named():
    s3 = FakeS3()
    s3.put(f'{s3_gate.SITES_DIR}evil.json', json.dumps({'format': 'anthive.site/1', 'site_id': 'other',
                                                         'prefix': 'x'}).encode())
    view = s3_gate.read_registry(s3, 'b')
    assert view.sites == {} and view.problems and view.error is None


def test_another_bucket_gets_only_the_deposit_roots():
    """The ingestion bucket of a central watcher is not the data bucket: never the whole bucket."""
    gate = s3_gate.S3Gate.for_config(FakeS3(), 'ingestion', _cfg('', 'dev', bucket='data'))
    gate.check_delete('__incoming/G1/a.h5ad')
    with pytest.raises(s3_gate.GateRefused):
        gate.check_delete('G1/a.h5ad')


def test_registry_cache_is_reused_and_refreshed_after_a_record_write():
    s3 = MetaFakeS3()
    gate = s3_gate.S3Gate.for_config(s3, 'b', _cfg('', 'dev'))
    gate.check_delete('G1/a')
    gate.check_delete('G1/b')
    assert [call for call in s3.calls if call == ('list', s3_gate.SITES_DIR)] == [('list', s3_gate.SITES_DIR)]
    _register(s3, 'intern', 'intern')
    s3_gate.register_site(s3, 'b', _cfg('', 'dev'))       # drops the cache
    with pytest.raises(s3_gate.GateRefused):
        gate.check_delete('intern/G1/a')


# ── the call sites ───────────────────────────────────────────────────────────


def test_delete_consumed_skips_a_key_of_another_site():
    s3 = FakeS3()
    _register(s3, 'intern', 'intern')
    etag = s3.put('intern/__incoming/G1/a.h5ad', b'x')
    deleted, skipped = ingest_pipeline.delete_consumed(s3, 'b', 'intern/__incoming/',
                                                       {'intern/__incoming/G1/a.h5ad': etag})
    # the global test config is a site without a data bucket: its own incoming prefix comes from the caller,
    # but the registered foreign prefix still wins
    assert deleted == [] and skipped == ['intern/__incoming/G1/a.h5ad']
    assert 'intern/__incoming/G1/a.h5ad' in s3.objects


def test_version_purge_refuses_a_shared_key(tmp_path):
    s3 = FakeS3()
    s3.put('_shared/G1/_versions/a/1.0.0/a.h5ad', b'x')
    plan = ingest_versions.PurgePlan(db_id='G1/a', dataset_dir=tmp_path, rel_dir='G1', basename='a',
                                     current_version='2.0.0', keep=1, remove_versions=['1.0.0'],
                                     s3_keys=['_shared/G1/_versions/a/1.0.0/a.h5ad'])
    with pytest.raises(s3_gate.GateRefused):
        ingest_versions.purge(plan, s3, 'b')
    assert '_shared/G1/_versions/a/1.0.0/a.h5ad' in s3.objects


def test_batch_delete_refuses_before_deleting_anything():
    s3 = FakeS3()
    s3.put('G1/a', b'1')
    gate = s3_gate.S3Gate.for_config(s3, 'b', _cfg('', 'dev'))
    with pytest.raises(s3_gate.GateRefused):
        gate.delete_objects(['G1/a', '_shared/x/y'])
    assert 'G1/a' in s3.objects


# ── writes below _shared/ ────────────────────────────────────────────────────


def test_shared_data_objects_are_create_only():
    s3 = MetaFakeS3()
    gate = s3_gate.S3Gate.for_config(s3, 'b', _cfg('', 'dev'))
    body = b'payload'
    sha = hashlib.sha256(body).hexdigest()
    key = '_shared/G1/a@0123456789ab-01234567/a.h5ad'
    assert gate.put_shared(key, body, sha) is True
    assert gate.put_shared(key, body, sha) is False            # same content: nothing written
    other = b'other'
    with pytest.raises(s3_gate.GateRefused, match='immutable'):
        gate.put_shared(key, other, hashlib.sha256(other).hexdigest())
    assert s3.objects[key]['body'] == body
    with pytest.raises(s3_gate.GateRefused):
        gate.put_shared('G1/a.h5ad', body, sha)                # not below _shared/


def test_site_records_and_gc_state_are_guarded():
    s3 = MetaFakeS3()
    gate = s3_gate.S3Gate.for_config(s3, 'b', _cfg('anthive', 'anthive'))
    with pytest.raises(s3_gate.GateRefused):
        gate.put_shared(f'{s3_gate.SITES_DIR}intern.json', b'{}', hashlib.sha256(b'{}').hexdigest())
    with pytest.raises(s3_gate.GateRefused):
        gate.write_gc_state(f'{s3_gate.GC_DIR}pending.json', b'{}')
    key = s3_gate.register_site(s3, 'b', _cfg('anthive', 'anthive'))
    assert key == f'{s3_gate.SITES_DIR}anthive.json'
    record = s3_gate.SiteRecord.from_json(s3.objects[key]['body'], key)
    assert record.prefix == 'anthive/' and record.tool_version


def test_site_id_collision_is_refused():
    s3 = MetaFakeS3()
    s3_gate.register_site(s3, 'b', _cfg('anthive', 'same'))
    with pytest.raises(s3_gate.GateRefused, match='site id'):
        s3_gate.register_site(s3, 'b', _cfg('intern', 'same'))


# ── review round 2026-12-18: the gate fails closed ───────────────────────────


def test_record_of_a_newer_format_still_names_its_prefix():
    """Review finding 2: a record the strict parser rejects is still foreign by its prefix."""
    s3 = FakeS3()
    s3.put(f'{s3_gate.SITES_DIR}future.json', json.dumps({'format': 'anthive.site/7', 'site_id': 'future',
                                                          'prefix': 'future/', 'new_field': [1]}).encode())
    view = s3_gate.read_registry(s3, 'b')
    assert view.sites == {} and view.prefixes == {f'{s3_gate.SITES_DIR}future.json': ('future/', 'future/')}
    gate = s3_gate.S3Gate.for_config(s3, 'b', _cfg('', 'dev'))
    gate.check_delete('G1/a.h5ad')
    with pytest.raises(s3_gate.GateRefused, match='future'):
        gate.check_delete('future/G1/a.h5ad')


def test_record_without_a_usable_prefix_stops_a_root_site():
    """Review finding 2: a record that names no prefix makes a root site refuse every delete."""
    s3 = FakeS3()
    s3.put(f'{s3_gate.SITES_DIR}odd.json', b'{"format": "anthive.site/9", "where": {"s3": "x/"}}')
    s3.put(f'{s3_gate.SITES_DIR}garbage.json', b'not json')
    view = s3_gate.read_registry(s3, 'b')
    assert sorted(view.unusable) == [f'{s3_gate.SITES_DIR}garbage.json', f'{s3_gate.SITES_DIR}odd.json']
    root = s3_gate.S3Gate.for_config(s3, 'b', _cfg('', 'dev'))
    with pytest.raises(s3_gate.GateRefused, match='no usable prefix'):
        root.check_delete('G1/a.h5ad')
    prefixed = s3_gate.S3Gate.for_config(s3, 'b', _cfg('anthive', 'anthive'))
    prefixed.check_delete('anthive/G1/a.h5ad')


def test_same_site_id_with_another_prefix_is_still_foreign():
    """Review finding 3: sites default to the host name; a record is foreign by its prefix, not its id."""
    s3 = FakeS3()
    _register(s3, 'host1', 'intern')
    root = s3_gate.S3Gate.for_config(s3, 'b', _cfg('', 'host1'))
    root.check_delete('G1/a.h5ad')
    with pytest.raises(s3_gate.GateRefused, match='intern/'):
        root.check_delete('intern/G1/a.h5ad')


def test_writing_over_a_record_without_usable_prefix_is_refused():
    s3 = MetaFakeS3()
    s3.put(f'{s3_gate.SITES_DIR}same.json', b'{"format": "anthive.site/9"}')
    with pytest.raises(s3_gate.GateRefused, match='usable prefix'):
        s3_gate.register_site(s3, 'b', _cfg('anthive', 'same'))
    assert s3.objects[f'{s3_gate.SITES_DIR}same.json']['body'] == b'{"format": "anthive.site/9"}'


def test_nested_site_owns_its_own_keys():
    s3 = FakeS3()
    _register(s3, 'anthive', 'anthive')
    _register(s3, 'inner', 'anthive/inner')
    gate = s3_gate.S3Gate.for_config(s3, 'b', _cfg('anthive/inner', 'inner'))
    gate.check_delete('anthive/inner/G1/a.h5ad')
    with pytest.raises(s3_gate.GateRefused):
        gate.check_delete('anthive/G1/a.h5ad')
    # an extra root a caller names never claims the outer site's keys
    widened = s3_gate.S3Gate.for_config(s3, 'b', _cfg('anthive/inner', 'inner'), extra_roots=('anthive/G1/',))
    with pytest.raises(s3_gate.GateRefused):
        widened.check_delete('anthive/G1/a.h5ad')


def test_extra_roots_count_only_below_the_site_roots():
    """Review finding 4: a prefixed site cannot make another prefix its own with --catalog-prefix."""
    gate = s3_gate.S3Gate.for_config(FakeS3(), 'b', _cfg('anthive', 'anthive'), extra_roots=('', 'intern/'))
    gate.check_delete('anthive/G1/a.h5ad')
    for key in ('intern/G1/a.h5ad', 'G1/a.h5ad'):
        with pytest.raises(s3_gate.GateRefused):
            gate.check_delete(key)


def test_version_purge_root_is_the_plan_catalog_prefix_not_the_key(tmp_path, monkeypatch):
    """Review finding 4: the purge no longer makes the key's own prefix a root."""
    s3 = FakeS3()
    _register(s3, 'intern', 'intern')
    monkeypatch.setattr(s3_gate, 'site_identity',
                        lambda cfg=None, bucket=None: s3_gate.SiteIdentity('anthive', 'anthive/', 'anthive/',
                                                                           ('anthive/',), 0.0, True))
    for prefix in ('intern/', 'other/'):
        key = f'{prefix}G1/_versions/a/1.0.0/a.h5ad'
        s3.put(key, b'x')
        plan = ingest_versions.PurgePlan(db_id='G1/a', dataset_dir=tmp_path, rel_dir='G1', basename='a',
                                         current_version='2.0.0', keep=1, remove_versions=['1.0.0'],
                                         s3_keys=[key], catalog_prefix=prefix)
        with pytest.raises(s3_gate.GateRefused):
            ingest_versions.purge(plan, s3, 'b')
        assert key in s3.objects
    key = 'anthive/G1/_versions/a/1.0.0/a.h5ad'
    s3.put(key, b'x')
    plan = ingest_versions.PurgePlan(db_id='G1/a', dataset_dir=tmp_path, rel_dir='G1', basename='a',
                                     current_version='2.0.0', keep=1, remove_versions=['1.0.0'],
                                     s3_keys=[key], catalog_prefix='anthive/')
    ingest_versions.purge(plan, s3, 'b')
    assert key not in s3.objects


def test_failed_registry_read_is_cached_briefly(monkeypatch):
    """Review finding 12: a prefixed site does not LIST on every delete while the registry is unreadable."""
    s3 = MetaFakeS3()
    s3.list_error = RuntimeError('AccessDenied')
    clock = [1000.0]
    monkeypatch.setattr(s3_gate.time, 'time', lambda: clock[0])
    gate = s3_gate.S3Gate.for_config(s3, 'b', _cfg('anthive', 'anthive'))
    for name in ('a', 'b', 'c'):
        gate.check_delete(f'anthive/G1/{name}')
    lists = [call for call in s3.calls if call == ('list', s3_gate.SITES_DIR)]
    assert len(lists) <= 1
    clock[0] += s3_gate.FAILED_READ_CACHE_SECONDS + 1
    s3.list_error = None
    _register(s3, 'intern', 'intern')
    gate.check_delete('anthive/G1/d')
    assert len([call for call in s3.calls if call == ('list', s3_gate.SITES_DIR)]) == len(lists) + 1
    assert s3_gate.cached_registry(s3, 'b', 300).error is None


# ── plain writes (QA 2026-12-19) ────────────────────────────────────────────────


def test_check_write_refuses_shared_and_foreign_prefixes_only():
    s3 = FakeS3()
    _register(s3, 'intern', 'intern')
    _register(s3, 'nested', 'anthive/inner')
    root = s3_gate.S3Gate.for_config(s3, 'b', _cfg('', 'dev'))
    root.check_write('G1/a.h5ad')
    root.check_write('_catalog/manifest.json')
    for key in ('intern/G1/a.h5ad', '_shared/G1/a@0123456789ab-01234567/a.h5ad', '_shared/_sites/dev.json',
                'G1/../intern/a.h5ad'):
        with pytest.raises(s3_gate.GateRefused):
            root.check_write(key)
    outer = s3_gate.S3Gate.for_config(s3, 'b', _cfg('anthive', 'anthive'))
    outer.check_write('anthive/G1/a.h5ad')
    with pytest.raises(s3_gate.GateRefused):
        outer.check_write('anthive/inner/G1/a.h5ad')
    s3_gate.S3Gate.for_config(s3, 'b', _cfg('anthive/inner', 'nested')).check_write('anthive/inner/G1/a.h5ad')


def test_check_write_goes_on_without_the_registry():
    s3 = FakeS3()
    s3.list_error = RuntimeError('AccessDenied')
    s3_gate.S3Gate.for_config(s3, 'b', _cfg('', 'dev')).check_write('G1/a.h5ad')
    with pytest.raises(s3_gate.GateRefused):
        s3_gate.S3Gate.for_config(s3, 'b', _cfg('', 'dev')).check_write('_shared/x/a.h5ad')


@pytest.mark.parametrize('path, function', [('lib/ingest_pipeline.py', '_upload'), ('lib/h5ad_merge.py', '_upload'),
                                            ('bin/ops/ant-sync', 'cmd_push')])
def test_the_dataset_pushers_check_every_write(path, function):
    """The catalog push of the ingest pipeline, the h5ad merge and ant-sync push pass each key through the
    gate's write check before the upload."""
    source = (REPO / path).read_text(encoding='utf-8')
    body = source.split(f'def {function}(', 1)[1].split('\n    def ', 1)[0].split('\ndef ', 1)[0]
    assert 'check_write(' in body and body.index('check_write(') < body.index('upload_file(')

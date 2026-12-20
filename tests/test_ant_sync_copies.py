"""``ant sync pull --include-copies`` without a server (bin/ops/ant-sync; doc/DEPLOY_CONTAINERS.md, "Keyless
containers"): the verified download writes a temp file and renames it only when the bytes are the ones the
``source:`` block records, the HEAD check follows ``share.deviations``, and the flag is opt-in. The end-to-end
scenarios against MinIO are in tests/test_keyless_copies_minio.py.
"""
from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import os
from pathlib import Path

import pytest

import share

SCRIPT = Path(__file__).resolve().parent.parent / 'bin' / 'ops' / 'ant-sync'


@pytest.fixture
def ant_sync():
    loader = importlib.machinery.SourceFileLoader('ant_sync_copies_test', str(SCRIPT))
    spec = importlib.util.spec_from_loader('ant_sync_copies_test', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class Body:
    def __init__(self, data: bytes):
        self.data = data

    def iter_chunks(self, size):
        for start in range(0, len(self.data), size):
            yield self.data[start:start + size]


class ServingClient:
    """get_object only, serving ``served`` whatever the key; records the IfMatch it was given. Any other call
    (a write) fails the test."""

    def __init__(self, served: bytes):
        self.served = served
        self.if_match = []

    def get_object(self, Bucket, Key, IfMatch=None):  # noqa: N803
        self.if_match.append(IfMatch)
        return {'Body': Body(self.served)}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_a_download_whose_bytes_are_not_the_recorded_ones_is_not_placed(ant_sync, tmp_path):
    local = tmp_path / 'G' / 'ds.duckdb'
    local.parent.mkdir()
    local.write_bytes(b'old')
    linked = tmp_path / 'archive.duckdb'
    os.link(local, linked)
    wrong = b'not the recorded duckdb'
    client = ServingClient(wrong)
    with pytest.raises(ant_sync._CopyRefused, match='not the one the copy recorded'):
        ant_sync._download_verified(client, 'phys', 'G/ds.duckdb', local, 'etag1', len(wrong),
                                    {'sha256': _sha(b'the recorded duckdb')}, 'G/ds.duckdb')
    assert local.read_bytes() == b'old' and linked.read_bytes() == b'old'
    assert sorted(path.name for path in local.parent.iterdir()) == ['ds.duckdb']        # no temp file left
    assert client.if_match == ['"etag1"']


def test_a_download_with_the_recorded_bytes_replaces_the_name_not_the_inode(ant_sync, tmp_path):
    local = tmp_path / 'G' / 'ds.duckdb'
    local.parent.mkdir()
    local.write_bytes(b'old')
    linked = tmp_path / 'archive.duckdb'
    os.link(local, linked)
    good = b'the recorded duckdb'
    ant_sync._download_verified(ServingClient(good), 'phys', 'G/ds.duckdb', local, 'etag1', len(good),
                                {'sha256': _sha(good)}, 'G/ds.duckdb')
    assert local.read_bytes() == good and linked.read_bytes() == b'old'


def test_an_etag_only_record_checks_the_md5(ant_sync, tmp_path):
    local = tmp_path / 'ds.duckdb'
    good = b'single part object'
    etag = hashlib.md5(good).hexdigest()  # noqa: S324 - an S3 single-part ETag
    ant_sync._download_verified(ServingClient(good), 'phys', 'ds.duckdb', local, etag, len(good), {'etag': etag}, 'x')
    assert local.read_bytes() == good
    with pytest.raises(ant_sync._CopyRefused):
        ant_sync._download_verified(ServingClient(b'other bytes, same size!'[:len(good)]), 'phys', 'ds.duckdb',
                                    tmp_path / 'other.duckdb', etag, len(good), {'etag': etag}, 'x')
    assert not (tmp_path / 'other.duckdb').exists()


def test_a_short_download_is_not_placed(ant_sync, tmp_path):
    with pytest.raises(ant_sync._CopyRefused, match='bytes'):
        ant_sync._download_verified(ServingClient(b'short'), 'phys', 'k', tmp_path / 'ds.h5ad', 'e', 99,
                                    {'sha256': _sha(b'short')}, 'k')
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize('expected, info, ok', [
    ({'sha256': 'a' * 64, 'etag': 'x'}, share.ObjectInfo(etag='y', sha256='a' * 64), True),     # sha decides
    ({'sha256': 'a' * 64, 'etag': 'x'}, share.ObjectInfo(etag='x', sha256='b' * 64), False),
    ({'etag': 'x'}, share.ObjectInfo(etag='x'), True),
    ({'etag': 'x'}, share.ObjectInfo(etag='y', sha256='c' * 64), False),
    ({'sha256': 'a' * 64}, share.ObjectInfo(etag='y'), True),         # nothing to compare before: the bytes decide
])
def test_the_head_check_follows_the_deviation_rule(ant_sync, expected, info, ok):
    assert ant_sync._object_matches(expected, info)[0] is ok


def test_the_source_block_values_per_file(ant_sync):
    source = {'duckdb_etag': '"abc"', 'duckdb_sha256': 'D' * 64, 'sha256': 'H' * 64}
    assert ant_sync._copy_expected(source, 'duckdb') == {'etag': 'abc', 'sha256': 'd' * 64}
    assert ant_sync._copy_expected(source, 'h5ad') == {'sha256': 'h' * 64}
    assert ant_sync._copy_expected(source, 'sidecar') == {}
    assert ant_sync._copy_expected({}, 'duckdb') == {}


def test_include_copies_is_opt_in(ant_sync, monkeypatch, capsys):
    import types
    called = []
    monkeypatch.setattr(ant_sync, '_pull_copies', lambda *args, **kwargs: called.append(args) or 0)
    args = types.SimpleNamespace(include_copies=False, filter=None)
    assert ant_sync._maybe_pull_copies(args, None, Path('.'), False, {}, {'min_free_bytes': None}) == 0
    assert called == []
    args.include_copies = True
    monkeypatch.setattr(ant_sync, '_STORAGE', None)
    assert ant_sync._maybe_pull_copies(args, None, Path('.'), False, {}, {'min_free_bytes': None}) == 1
    assert 'needs a storage: block' in capsys.readouterr().err and called == []


# ── 2.54.1 release check: an owner change of a held file, unreadable buckets, the placed-marker ──────────────


class _Refusing:
    """A DiskS3 whose reads of one physical bucket are refused, as with a revoked or wrong read key."""

    def __init__(self, inner, bucket: str, code: str = 'SignatureDoesNotMatch', calls=('list', 'head', 'get')):
        self.inner, self.bucket, self.code, self.calls = inner, bucket, code, calls

    def _refuse(self, bucket: str, call: str) -> None:
        if bucket == self.bucket and call in self.calls:
            from botocore.exceptions import ClientError
            raise ClientError({'Error': {'Code': self.code, 'Message': 'refused'}}, call)

    def get_paginator(self, name):
        pages = self.inner.get_paginator(name)
        outer = self

        class Paginator:
            def paginate(self, Bucket, Prefix=''):  # noqa: N803
                outer._refuse(Bucket, 'list')
                return pages.paginate(Bucket=Bucket, Prefix=Prefix)
        return Paginator()

    def head_object(self, Bucket, Key, **kwargs):  # noqa: N803
        self._refuse(Bucket, 'head')
        return self.inner.head_object(Bucket=Bucket, Key=Key)

    def get_object(self, Bucket, Key, **kwargs):  # noqa: N803
        self._refuse(Bucket, 'get')
        return self.inner.get_object(Bucket=Bucket, Key=Key, **kwargs)

    def download_file(self, Bucket, Key, Filename, **kwargs):  # noqa: N803
        self._refuse(Bucket, 'get')
        return self.inner.download_file(Bucket, Key, Filename, **kwargs)


def _run_pull(ant_sync, monkeypatch, config_path, client, *flags):
    """``ant sync pull --include-duckdb --no-library --no-artefacts FLAGS`` in this process with ``client``."""
    import sys
    monkeypatch.setenv('ANTHIVE_CONFIG', str(config_path))
    for name in ('ANTHIVE_H5ADSTORE', 'ANTHIVE_STATE_DIR', 'ANTHIVE_API_URL', 'ANTHIVE_SHARE_STATUS_FILE'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(ant_sync, '_s3_client', lambda s3_cfg: client)
    monkeypatch.setattr(sys, 'argv', ['ant-sync', 'pull', '--include-duckdb', '--no-library', '--no-artefacts',
                                      *flags])
    ant_sync._LISTING['failed'] = {}
    ant_sync._RESCAN['unconfirmed'] = False
    try:
        ant_sync.main()
    except SystemExit as stop:
        return stop.code or 0
    return 0


@pytest.fixture
def keyless(tmp_path):
    """The closure test's world (owner bucket part, the reader's own bucket mine, a copy of PartG/ds) plus an own
    collection Mine whose h5ad is in bucket mine."""
    from script_import_closure import DiskS3
    from test_script_import_closure import _copy, _world
    world, config_path = _world(tmp_path)
    _copy(world)
    mine = world / 'reader' / 'Mine'
    mine.mkdir()
    (mine / 'index.md').write_text('---\ngroup: Mine\ngroup_id: MI\nbucket: mine\n---\n')
    (mine / 'own.md').write_text('---\nid: OWN\ntitle: Own\nversion: 1.0.0\n---\n')
    s3 = DiskS3(world / 's3')
    s3.put('mine-phys', 'Mine/own.h5ad', b'own h5ad bytes')
    return world, config_path, s3


def test_an_owner_change_of_a_held_file_is_advice_and_keeps_the_file(ant_sync, keyless, monkeypatch, capsys):
    world, config_path, s3 = keyless
    assert _run_pull(ant_sync, monkeypatch, config_path, s3, '--include-copies') == 0
    held = (world / 'reader' / 'PartG' / 'ds.duckdb').read_bytes()
    capsys.readouterr()
    s3.put('part-phys', 'PartG/ds.duckdb', b'duckdb v2 at the owner', {'sha256': 'f' * 64})
    assert _run_pull(ant_sync, monkeypatch, config_path, s3, '--include-copies') == 0
    out = capsys.readouterr().out
    assert '[CHANGED] PartG/ds.duckdb: the owner changed it since the copy' in out
    assert 'the copy keeps its file; run `ant share copy --update PG/DS --from <owner checkout>`' in out
    assert 'changed at the owner=1' in out and 'failed=0' in out and 'DOWNLOAD' not in out
    assert (world / 'reader' / 'PartG' / 'ds.duckdb').read_bytes() == held


def test_a_head_error_on_a_held_file_is_an_error_and_keeps_the_file(ant_sync, keyless, monkeypatch, capsys):
    world, config_path, s3 = keyless
    assert _run_pull(ant_sync, monkeypatch, config_path, s3, '--include-copies') == 0
    held = {name: (world / 'reader' / 'PartG' / name).read_bytes() for name in ('ds.duckdb', 'ds.h5ad')}
    capsys.readouterr()
    refusing = _Refusing(s3, 'part-phys', code='AccessDenied', calls=('head',))
    assert _run_pull(ant_sync, monkeypatch, config_path, refusing, '--include-copies') == 1
    out = capsys.readouterr().out
    assert ("[ERROR] PartG/ds.duckdb (from site part-site, bucket part): cannot check the owner's object "
            "(forbidden, ClientError); the local file is kept") in out
    assert held == {name: (world / 'reader' / 'PartG' / name).read_bytes() for name in held}


@pytest.mark.parametrize('code', ['SignatureDoesNotMatch', 'AccessDenied', 'InvalidAccessKeyId'])
def test_an_unreadable_bucket_is_skipped_and_the_own_data_still_pulled(ant_sync, keyless, monkeypatch, capsys,
                                                                       code):
    world, config_path, s3 = keyless
    refusing = _Refusing(s3, 'part-phys', code=code)
    assert _run_pull(ant_sync, monkeypatch, config_path, refusing, '--include-copies') == 1
    captured = capsys.readouterr()
    assert f'[ERROR] bucket part: cannot list it, forbidden ({code}); skipped' in captured.err
    assert 'Traceback' not in captured.err
    assert (world / 'reader' / 'Mine' / 'own.h5ad').read_bytes() == b'own h5ad bytes'
    assert 'Error: 1 bucket(s) could not be listed (part: forbidden' in captured.err


def test_the_failure_line_counts_buckets_and_files_apart(ant_sync):
    assert ant_sync._failure_line({}, 0) == ''
    assert ant_sync._failure_line({}, 2) == ('Error: 2 file(s) of copied datasets not placed (see REFUSED and '
                                             'ERROR above)')
    assert ant_sync._failure_line({'part': 'forbidden (AccessDenied)', 'ext': 'unreachable'}, 3) == (
        'Error: 2 bucket(s) could not be listed (ext: unreachable, part: forbidden (AccessDenied)), '
        '3 file(s) of copied datasets not placed (see REFUSED and ERROR above)')


def test_an_endpoint_that_does_not_answer_is_skipped_too(ant_sync, keyless, monkeypatch, capsys):
    from botocore.exceptions import EndpointConnectionError
    world, config_path, s3 = keyless

    class Down(_Refusing):
        def _refuse(self, bucket, call):
            if bucket == self.bucket:
                raise EndpointConnectionError(endpoint_url='http://127.0.0.1:9')
    assert _run_pull(ant_sync, monkeypatch, config_path, Down(s3, 'part-phys')) == 1
    captured = capsys.readouterr()
    assert '[ERROR] bucket part: cannot list it, unreachable (EndpointConnectionError); skipped' in captured.err
    assert (world / 'reader' / 'Mine' / 'own.h5ad').exists()


def test_a_read_only_bucket_no_collection_names_is_not_listed(ant_sync, keyless, monkeypatch, capsys):
    import shutil
    world, config_path, s3 = keyless
    shutil.rmtree(world / 'reader' / 'PartG')            # no collection names bucket part any more
    assert _run_pull(ant_sync, monkeypatch, config_path, _Refusing(s3, 'part-phys')) == 0
    assert 'bucket part' not in capsys.readouterr().err
    assert (world / 'reader' / 'Mine' / 'own.h5ad').exists()


def test_other_commands_still_stop_on_an_unreadable_bucket(ant_sync, keyless, monkeypatch):
    from botocore.exceptions import ClientError

    import storage
    world, config_path, s3 = keyless
    monkeypatch.setenv('ANTHIVE_CONFIG', str(config_path))
    import config
    monkeypatch.setattr(ant_sync, '_STORAGE', storage.from_config(config.load_config(), world / 'reader'))
    assert ant_sync._LISTING['skip_unreadable'] is False
    with pytest.raises(ClientError):
        list(ant_sync._listed(_Refusing(s3, 'part-phys'), 'x', ''))


def test_the_placed_marker_is_written_only_when_the_rescan_was_not_confirmed(ant_sync, keyless, monkeypatch,
                                                                              capsys):
    world, config_path, s3 = keyless
    marker = world / 'restart-api'
    flags = ('--include-copies', '--placed-marker', str(marker))
    assert _run_pull(ant_sync, monkeypatch, config_path, s3, *flags, '--dry-run') == 0
    assert not marker.exists()
    assert _run_pull(ant_sync, monkeypatch, config_path, s3, *flags) == 0
    assert 'ant-serve catalog refresh: skipped' in capsys.readouterr().out
    assert marker.is_file() and 'did not rescan' in marker.read_text()
    marker.unlink()
    assert _run_pull(ant_sync, monkeypatch, config_path, s3, *flags) == 0
    assert not marker.exists()                                       # nothing placed: no restart needed
    (world / 'reader' / 'PartG' / 'ds.duckdb').unlink()
    monkeypatch.setattr(ant_sync, '_admin_post', lambda url, path, timeout=120.0: 200)
    assert _run_pull(ant_sync, monkeypatch, config_path, s3, *flags) == 0
    assert 'placed=1' in capsys.readouterr().out
    assert not marker.exists()                                       # the api rescanned: no restart needed

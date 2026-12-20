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

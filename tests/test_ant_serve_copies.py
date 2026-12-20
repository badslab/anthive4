"""ant-serve and copied datasets (doc/DESIGN_multi_bucket.md, phase 1): the catalogue scan lists the repo's .md
files with no bucket listing, a copy whose object is missing / unreachable / refused stays listed as unavailable
and answers 503, an own dataset with no duckdb anywhere is still dropped, deviations of a copy are compared at
the scan, ``served_from`` / ``available`` / ``unavailable_reason`` are public and the bucket is admin-only.
The registry is lifted out of ant-serve's AST (as tests/test_connection_pool.py does); fake S3, no network.
"""
from __future__ import annotations

import ast
import logging
import types
from pathlib import Path
from threading import Lock
from typing import Any, Dict, List, Optional, Set, Tuple

import pytest
import yaml

import config
import mus
import share
import storage
from ingest_watch_helpers import FakeS3
from metadata import parse_md_file

REPO = Path(__file__).resolve().parent.parent
SERVE = REPO / 'bin' / 'api' / 'ant-serve'
WANTED = {'DatabaseRegistry', 'ConnectionPool', 'UnavailableDatabaseError', 'EvictedDatabaseError', '_DbInstance',
          '_METADATA_CACHE_VERSION', '_METADATA_CACHE_TTL_S3', '_json_serial', 'UnknownDatabaseError',
          'unknown_database_detail', '_HIDDEN_DB_IDS', '_parse_size_mb', '_auto_total_memory_budget_mb', '_dir_prefix',
          'unavailable_db_for_path', '_UNAVAILABLE_ALLOWED_SUBPATHS', '_with_data_location', '_refuse_copied_dataset',
          '_unavailable_http_exception', 'UNAVAILABLE_RETRY_AFTER', 'EXPECTED_UNAVAILABLE_HEADER'}


def _serve(**extra: Any) -> types.SimpleNamespace:
    tree = ast.parse(SERVE.read_text())
    body = []
    for node in tree.body:
        name = getattr(node, 'name', None)
        if isinstance(node, ast.Assign):
            name = next((t.id for t in node.targets if isinstance(t, ast.Name)), None)
        if name in WANTED:
            if hasattr(node, 'decorator_list'):
                node.decorator_list = []
            body.append(node)
    from fastapi import HTTPException
    import time, json, os  # noqa: E401
    import duckdb
    from collections import OrderedDict
    import pandas as pd
    namespace: Dict[str, Any] = {
        'duckdb': duckdb, 'pd': pd, 'json': json, 'time': time, 'Lock': Lock, 'OrderedDict': OrderedDict,
        'Path': Path, 'Dict': Dict, 'List': List, 'Optional': Optional, 'Any': Any, 'Set': Set, 'Tuple': Tuple,
        'log': logging.getLogger('test-ant-serve-copies'), 'HTTPException': HTTPException,
        'dataset_access': __import__('dataset_access'), 'dataset_status_lib': __import__('dataset_status'),
        'storage_lib': storage, 'share_lib': share, 'mus': mus, 'analytics': __import__('analytics'),
        'sql_str': __import__('sql_quote').sql_str, '_plot_os': os,
        'parse_md_file': parse_md_file, 'get_catalog_scan_mode': lambda: 'auto',
        'generate_group_id': lambda name: name[:3].upper(), 'generate_file_id': lambda stem: stem[:3].upper(),
        '_caller_is_admin': lambda request: bool(getattr(request, 'admin', False)),
    }
    namespace.update(extra)
    exec(compile(ast.Module(body=body, type_ignores=[]), str(SERVE), 'exec'), namespace)
    return types.SimpleNamespace(**namespace)


serve = _serve()


def _site_storage(store: Path) -> storage.Storage:
    parsed = config.parse_storage_block({'default_bucket': 'bds2', 'buckets': {
        'bds2': {'bucket': 'phys', 'prefix': 'a', 'access_key_id': 'K', 'secret_access_key': 'S'},
        'bds1': {'bucket': 'phys', 'prefix': 'b', 'mode': 'ro', 'access_key_id': 'R', 'secret_access_key': 'RS'}}})
    return storage.Storage(buckets={n: storage.Bucket(**e) for n, e in parsed['buckets'].items()},
                           default_name='bds2', legacy=False, site='anthive', store=store)


def _md(folder: Path, stem: str, front: Dict[str, Any]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    if not (folder / 'index.md').exists():
        (folder / 'index.md').write_text(f'---\ngroup: {folder.name}\ngroup_id: {folder.name[:3].upper()}\n'
                                         f'bucket: {"bds1" if folder.name == "Copied" else "bds2"}\n---\n')
    (folder / f'{stem}.md').write_text('---\n' + yaml.safe_dump({'id': stem[:3].upper(), **front}) + '---\nBody.\n')


MUS = 'access=internal\nagreement=vib\n'
SOURCE = {'site': 'intern', 'db_id': 'COP/COP', 'bucket': 'bds1', 'access': 'internal', 'sha256': 'a' * 64,
          'duckdb_etag': '0' * 32}


@pytest.fixture
def world(tmp_path):
    store = tmp_path / 'store'
    _md(store / 'Copied', 'cop', {'source': SOURCE, 'title': 'A copy'})
    (store / 'Copied' / 'cop.h5ad.mus').write_text(MUS)
    _md(store / 'Own', 'own', {'title': 'Own, bucket only'})
    _md(store / 'Own', 'nodb', {'title': 'No duckdb anywhere'})
    _md(store / 'Own', 'local', {'title': 'Local'})
    (store / 'Own' / 'local.duckdb').write_bytes(b'x')
    client = FakeS3()
    client.put('b/Copied/cop.duckdb', b'owner-duckdb', metadata={})
    client.put('b/Copied/cop.h5ad.mus', MUS.encode())
    client.put('a/Own/own.duckdb', b'own-duckdb')
    return store, client


def _registry(store: Path, client: Any, monkeypatch=None) -> Any:
    registry = serve.DatabaseRegistry.__new__(serve.DatabaseRegistry)
    registry.data_folder = store
    registry._storage = _site_storage(store)
    registry._scan_router = client
    registry.connection_pool = types.SimpleNamespace(unavailable={})
    registry._scan_artefacts = lambda: {}
    registry._databases_all, registry._db_md_bases, registry._db_extra = {}, {}, {}
    registry._metadata_all = {}
    return registry


def _scan(store, client):
    registry = _registry(store, client)
    registry._s3_enabled_override = True
    registry._scan_databases()
    return registry


def test_the_scan_lists_the_md_files_and_drops_only_an_own_dataset_without_a_duckdb(world):
    store, client = world
    registry = _scan(store, client)
    assert set(registry._databases_all) == {'COP/COP', 'OWN/OWN', 'OWN/LOC'}
    assert registry._databases_all['COP/COP'] == 's3://phys/b/Copied/cop.duckdb'
    assert registry._databases_all['OWN/OWN'] == 's3://phys/a/Own/own.duckdb'
    assert registry._unavailable_all == {}
    assert not any(call[0] == 'list' for call in client.calls)          # no bucket is listed
    assert registry._source_info['COP/COP']['site'] == 'intern'
    assert registry._data_location['COP/COP'] == {'bucket': 'bds1', 'mode': 'ro'}


@pytest.mark.parametrize('failure, reason', [
    (KeyError('gone'), 'missing'),
    (type('AccessDenied', (Exception,), {'response': {'Error': {'Code': 'AccessDenied'}}})('no'), 'forbidden'),
    (type('EndpointConnectionError', (Exception,), {})('down'), 'unreachable'),
])
def test_a_copy_stays_listed_but_unavailable_and_comes_back(world, failure, reason):
    store, client = world
    good = client.head_object
    state = {'fail': True}

    def head(Bucket, Key):  # noqa: N803
        if state['fail'] and Key == 'b/Copied/cop.duckdb':
            raise failure
        return good(Bucket=Bucket, Key=Key)

    client.head_object = head
    registry = _scan(store, client)
    assert registry._unavailable_all == {'COP/COP': reason}
    assert registry.connection_pool.unavailable == {'s3://phys/b/Copied/cop.duckdb': reason}
    assert 'COP/COP' in registry._databases_all
    with pytest.raises(serve.UnavailableDatabaseError) as raised:
        registry.get_database_path('COP/COP')
    assert raised.value.reason == reason
    state['fail'] = False                       # the next scan finds it again
    registry._scan_databases()
    assert registry._unavailable_all == {} and registry.connection_pool.unavailable == {}


def test_an_own_dataset_whose_endpoint_is_down_is_listed_unavailable_not_dropped(world):
    store, client = world
    good = client.head_object

    def head(Bucket, Key):  # noqa: N803
        if Key.startswith('a/'):
            raise type('ConnectTimeoutError', (Exception,), {})('slow')
        return good(Bucket=Bucket, Key=Key)

    client.head_object = head
    registry = _scan(store, client)
    assert registry._unavailable_all['OWN/OWN'] == 'unreachable' and 'OWN/NOD' in registry._unavailable_all
    assert 'OWN/LOC' not in registry._unavailable_all                  # local files are served as before


def test_an_unreachable_bucket_is_asked_once_per_scan(world):
    store, client = world
    heads = []

    def head(Bucket, Key):  # noqa: N803
        heads.append(Key)
        raise type('ConnectTimeoutError', (Exception,), {})('slow')

    client.head_object = head
    registry = _registry(store, client)
    registry.SCAN_PROBE_THREADS = 1
    registry._scan_databases()
    assert len([key for key in heads if key.startswith('a/')]) == 1     # own: the second one is not asked


def test_a_collection_in_an_unconfigured_bucket_is_listed_unavailable(world):
    store, client = world
    (store / 'Copied' / 'index.md').write_text('---\ngroup: Copied\ngroup_id: COP\nbucket: nowhere\n---\n')
    registry = _scan(store, client)
    assert registry._unavailable_all['COP/COP'] == 'forbidden'
    assert registry._databases_all['COP/COP'].startswith('unavailable://')


def test_deviations_of_a_copy_are_found_at_the_scan_and_only_admins_see_them(world):
    store, client = world
    client.put('b/Copied/cop.duckdb', b'changed-duckdb')                         # another ETag than the copy's
    client.put('b/Copied/cop.h5ad.mus', MUS.replace('vib', 'mta').encode())
    registry = _scan(store, client)
    codes = [item['code'] for item in registry._source_info['COP/COP']['deviations']]
    assert codes == ['source_data_changed', 'source_terms_changed']
    assert registry.data_location('COP/COP')['source_deviations'][0]['code'] == 'source_data_changed'
    assert registry.data_location('OWN/LOC') is None
    metadata = {'COP/COP': {'title': 'A copy'}, 'OWN/OWN': {'title': 'Own'}}
    registry._apply_availability(metadata)
    assert metadata['COP/COP'] == {'title': 'A copy', 'served_from': {'site': 'intern'}, 'available': True}
    assert 'served_from' not in metadata['OWN/OWN']
    registry._unavailable_all = {'COP/COP': 'missing'}
    registry._apply_availability(metadata)
    assert metadata['COP/COP']['available'] is False and metadata['COP/COP']['unavailable_reason'] == 'missing'
    public = str(metadata)
    assert 'phys' not in public and 'bds1' not in public and 'b/' not in public


def test_data_location_is_added_for_admins_only(world):
    store, client = world
    registry = _scan(store, client)
    namespace = _serve(registry=registry)
    row = {'id': 'COP/COP', 'title': 'A copy'}
    admin, anonymous = types.SimpleNamespace(admin=True), types.SimpleNamespace(admin=False)
    assert namespace._with_data_location(admin, 'COP/COP', row)['data_location']['bucket'] == 'bds1'
    assert namespace._with_data_location(anonymous, 'COP/COP', row) == row
    assert namespace._with_data_location(admin, 'OWN/LOC', {'id': 'OWN/LOC'}) == {'id': 'OWN/LOC'}


def test_the_pool_refuses_an_unavailable_key_before_opening_anything(tmp_path):
    pool = serve.ConnectionPool(threads=1, memory_limit='256MB')
    pool.unavailable = {'s3://phys/b/Copied/cop.duckdb': 'forbidden'}
    with pytest.raises(serve.UnavailableDatabaseError, match='forbidden'):
        pool.get_connection('s3://phys/b/Copied/cop.duckdb')
    assert pool.total_connections == 0


@pytest.mark.parametrize('path, expected', [
    ('/databases/COP/COP/info', None), ('/databases/COP/COP', None), ('/databases/COP/COP/source', None),
    ('/databases/COP/COP/source.mus', None), ('/databases/COP/COP/journal/use', None),
    ('/databases/COP/COP/genes', ('COP/COP', 'genes')), ('/databases/COP/COP/plot/scatter', ('COP/COP', 'plot/scatter')),
    ('/databases/OWN/OWN/genes', None), ('/health', None), ('/databases/COP/COPper/genes', None)])
def test_the_guard_matches_data_routes_of_an_unavailable_dataset(path, expected):
    assert serve.unavailable_db_for_path(path, frozenset({'COP/COP'})) == expected


def test_the_guard_is_quiet_when_nothing_is_unavailable():
    assert serve.unavailable_db_for_path('/databases/COP/COP/genes', frozenset()) is None


def test_write_routes_answer_409_for_a_copy(world):
    store, client = world
    registry = _scan(store, client)
    namespace = _serve(registry=registry)
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as raised:
        namespace._refuse_copied_dataset('COP/COP')
    assert raised.value.status_code == 409 and raised.value.detail['code'] == 'copied_dataset'
    assert 'site intern' in raised.value.detail['message']
    namespace._refuse_copied_dataset('OWN/OWN')


def test_a_copy_whose_duckdb_was_pulled_locally_is_still_a_copy(world):
    store, client = world
    (store / 'Copied' / 'cop.duckdb').write_bytes(b'pulled')
    registry = _scan(store, client)
    assert registry._databases_all['COP/COP'] == str(store / 'Copied' / 'cop.duckdb')
    assert registry._source_info['COP/COP']['site'] == 'intern'
    assert registry._data_location['COP/COP'] == {'bucket': 'bds1', 'mode': 'ro'}
    assert 'OWN/LOC' not in registry._source_info
    namespace = _serve(registry=registry)
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as raised:
        namespace._refuse_copied_dataset('COP/COP')       # refresh-views and every write route refuse it
    assert raised.value.status_code == 409


def test_a_local_copy_is_checked_for_deviations(world):
    store, client = world
    (store / 'Copied' / 'cop.duckdb').write_bytes(b'pulled')
    (store / 'Copied' / 'cop.h5ad.mus').write_text('access=open\nagreement=vib\n')
    registry = _scan(store, client)
    assert registry._source_info['COP/COP']['deviations']


def test_a_copy_is_listed_unavailable_when_the_api_has_no_s3_access(world):
    store, client = world
    registry = _registry(store, client)
    registry._storage = storage.Storage(buckets={}, default_name='', legacy=True, site='anthive', store=store)
    registry._scan_databases()
    assert set(registry._databases_all) == {'COP/COP', 'OWN/LOC'}      # an own dataset without a duckdb stays dropped
    assert registry._unavailable_all == {'COP/COP': 'forbidden'}
    assert registry._source_info['COP/COP']['site'] == 'intern'
    assert registry.connection_pool.unavailable == {registry._databases_all['COP/COP']: 'forbidden'}


def test_a_legacy_site_without_storage_scans_as_before(tmp_path):
    store = tmp_path / 'store'
    _md(store / 'Own', 'local', {'title': 'Local'})
    (store / 'Own' / 'local.duckdb').write_bytes(b'x')
    _md(store / 'Own', 'nodb', {})
    registry = serve.DatabaseRegistry.__new__(serve.DatabaseRegistry)
    registry.data_folder = store
    registry._s3_config = {}
    registry.connection_pool = types.SimpleNamespace(unavailable={})
    registry._scan_artefacts = lambda: {}
    registry._databases_all, registry._db_md_bases, registry._db_extra = {}, {}, {}
    registry._scan_databases()
    assert set(registry._databases_all) == {'OWN/LOC'} and registry._unavailable_all == {}


# ── keyless containers: deviations from the host's status file ───────────────────


def _status_file(path: Path, deviations=(), probe='ok', checked_at=None) -> Path:
    from datetime import datetime, timezone
    row = share.CopyStatus(rel_md='Copied/cop.md', source=SOURCE, probe=share.Probe(probe),
                           deviations=[share.Deviation(code, f'{code} text') for code in deviations])
    share.write_status_file(path, [row], 'anthive', now=checked_at or datetime.now(timezone.utc))
    return path


def _keyless(store: Path, client: Any, monkeypatch, status_path: Path) -> Any:
    monkeypatch.setenv('ANTHIVE_SHARE_STATUS_FILE', str(status_path))
    (store / 'Copied' / 'cop.duckdb').write_bytes(b'pulled by the host')
    registry = _registry(store, client)
    registry._storage = storage.Storage(buckets={}, default_name='', legacy=True, site='anthive', store=store)
    registry._scan_databases()
    return registry


def test_a_keyless_site_takes_the_deviations_of_its_copies_from_the_host_status(world, tmp_path, monkeypatch):
    store, client = world
    status = _status_file(tmp_path / 'share_status.json', deviations=['source_data_changed'])
    registry = _keyless(store, client, monkeypatch, status)
    assert registry._databases_all['COP/COP'] == str(store / 'Copied' / 'cop.duckdb')
    assert registry._unavailable_all == {} and client.calls == []           # no bucket is asked
    location = registry.data_location('COP/COP')
    assert [item['code'] for item in location['source_deviations']] == ['source_data_changed']
    assert location['source_check']['from'] == 'host' and location['source_check']['probe'] == 'ok'
    assert location['source_check']['checked_at'].endswith('Z')
    namespace = _serve(registry=registry)
    admin, anonymous = types.SimpleNamespace(admin=True), types.SimpleNamespace(admin=False)
    row = {'id': 'COP/COP'}
    assert namespace._with_data_location(admin, 'COP/COP', row)['data_location']['source_check']['from'] == 'host'
    assert namespace._with_data_location(anonymous, 'COP/COP', row) == row
    metadata = {'COP/COP': {'title': 'A copy'}}
    registry._apply_availability(metadata)
    assert metadata['COP/COP'] == {'title': 'A copy', 'served_from': {'site': 'intern'}, 'available': True}


def test_a_changed_status_file_shows_without_a_rescan(world, tmp_path, monkeypatch):
    store, client = world
    status = _status_file(tmp_path / 'share_status.json')
    registry = _keyless(store, client, monkeypatch, status)
    assert registry.data_location('COP/COP')['source_deviations'] == []
    registry.HOST_STATUS_RECHECK_SECONDS = 0
    _status_file(status, deviations=['source_terms_changed'], probe='ok')
    import os
    os.utime(status, ns=(status.stat().st_atime_ns, status.stat().st_mtime_ns + 10 ** 9))
    assert [item['code'] for item in registry.data_location('COP/COP')['source_deviations']] == ['source_terms_changed']
    status.unlink()
    location = registry.data_location('COP/COP')
    assert location['source_deviations'] == [] and 'source_check' not in location


@pytest.mark.parametrize('content', ['{not json', '{"format": "anthive.share_status/1", "checked_at": "x"}'])
def test_an_unusable_status_file_is_ignored_with_one_log_line(world, tmp_path, monkeypatch, caplog, content):
    store, client = world
    status = tmp_path / 'share_status.json'
    status.write_text(content)
    with caplog.at_level(logging.WARNING, logger='test-ant-serve-copies'):
        registry = _keyless(store, client, monkeypatch, status)
        registry.data_location('COP/COP')
        registry._scan_databases()
    assert set(registry._databases_all) == {'COP/COP', 'OWN/LOC'}
    assert registry.data_location('COP/COP') == {'source_deviations': []}
    assert sum('share status file' in record.getMessage() for record in caplog.records) == 1


def test_a_stale_status_file_is_ignored(world, tmp_path, monkeypatch, caplog):
    from datetime import datetime, timedelta, timezone
    store, client = world
    old = datetime.now(timezone.utc) - share.STATUS_MAX_AGE - timedelta(hours=1)
    status = _status_file(tmp_path / 'share_status.json', deviations=['source_data_changed'], checked_at=old)
    with caplog.at_level(logging.WARNING, logger='test-ant-serve-copies'):
        registry = _keyless(store, client, monkeypatch, status)
    assert registry.data_location('COP/COP') == {'source_deviations': []}
    assert any('stale' in record.getMessage() for record in caplog.records)


def test_a_site_that_probes_ignores_the_status_file(world, tmp_path, monkeypatch):
    store, client = world
    monkeypatch.setenv('ANTHIVE_SHARE_STATUS_FILE',
                       str(_status_file(tmp_path / 'share_status.json', deviations=['source_terms_changed'])))
    registry = _scan(store, client)
    location = registry.data_location('COP/COP')
    codes = [item['code'] for item in location['source_deviations']]        # this scan's own probe
    assert 'source_terms_changed' not in codes and 'source_check' not in location

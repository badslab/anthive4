"""lib/share.py and bin/ops/ant-share (doc/DESIGN_multi_bucket.md, phase 1): the source: block, who may copy,
clash refusals, copy and update (presentation kept), deviations, access never more open than the owner's.
Fake S3, temporary stores; no network.
"""
from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import subprocess
from pathlib import Path

import pytest
import yaml

import mus
import share
import storage
from ingest_watch_helpers import FakeS3

REPO = Path(__file__).resolve().parent.parent
H5AD_SHA = 'a' * 64
MUS_TEXT = 'access=internal\nagreement=vib\nlicense=in-house\norganism=human\nowner=de_strooper\ntissue=brain\n'


def _storage_for(store: Path, site: str = 'anthive') -> storage.Storage:
    buckets = {'bds2': {'bucket': 'phys', 'prefix': 'a/', 'access_key_id': 'K', 'secret_access_key': 'S'},
               'bds1': {'bucket': 'phys', 'prefix': 'b/', 'mode': 'ro', 'access_key_id': 'R',
                        'secret_access_key': 'RS'}}
    import config
    parsed = config.parse_storage_block({'default_bucket': 'bds2', 'buckets': buckets})
    return storage.Storage(buckets={name: storage.Bucket(**entry) for name, entry in parsed['buckets'].items()},
                           default_name='bds2', legacy=False, site=site, store=store)


def _owner(tmp_path: Path, share_with: str = '[anthive]') -> Path:
    store = tmp_path / 'owner'
    group = store / 'Study2025'
    group.mkdir(parents=True)
    (group / 'index.md').write_text(f'---\ngroup: Study2025\ngroup_id: S25\nbucket: bds1\nshare_with: {share_with}\n---\nText.\n')
    (group / 'data.md').write_text(f'---\nid: D1\ntitle: Owner title\nversion: 1.0.0\nsha256: {H5AD_SHA}\n---\nOwner body.\n')
    (group / 'data.h5ad.mus').write_text(MUS_TEXT)
    return store


def _bucket(client: FakeS3, mus_text: str = MUS_TEXT, duckdb: bytes = b'duckdb-v1') -> None:
    client.put('b/Study2025/data.duckdb', duckdb, metadata={'sha256': 'd' * 64})
    client.put('b/Study2025/data.h5ad', b'h5ad', metadata={'sha256': H5AD_SHA})
    client.put('b/Study2025/data.h5ad.mus', mus_text.encode())
    client.put('b/_anthive_bucket.json', storage.marker_body('bds1', 'intern'))


@pytest.fixture
def world(tmp_path):
    owner = _owner(tmp_path)
    reader = tmp_path / 'reader'
    reader.mkdir()
    client = FakeS3()
    _bucket(client)
    return owner, reader, client, _storage_for(reader)


def _plan(world, **kwargs):
    owner, reader, client, site_storage = world
    return share.plan_copy(db_id='S25/D1', owner_store=owner, reader_store=reader, reader_site='anthive',
                           storage=site_storage, client=client, today='2026-12-20', **kwargs)


def test_copy_writes_md_mus_index_and_a_source_block(world):
    _owner_store, reader, _client, _storage = world
    plan = _plan(world)
    assert plan.ok and plan.new_collection and plan.owner_site == 'intern'
    written = share.apply_plan(plan, reader)
    assert {path.relative_to(reader).as_posix() for path in written} == {
        'Study2025/data.md', 'Study2025/data.h5ad.mus', 'Study2025/index.md'}
    meta, body = share.parse_md_file(reader / 'Study2025/data.md')
    source = meta['source']
    assert source['site'] == 'intern' and source['db_id'] == 'S25/D1' and source['bucket'] == 'bds1'
    assert source['sha256'] == H5AD_SHA and source['access'] == 'internal' and source['copied'] == '2026-12-20'
    assert source['duckdb_sha256'] == 'd' * 64 and source['duckdb_etag'] and source['mus_sha256'] and source['md_sha256']
    assert meta['title'] == 'Owner title' and body == 'Owner body.'
    assert 'share_with' not in share.parse_md_file(reader / 'Study2025/index.md')[0]
    assert storage.declared_bucket(reader / 'Study2025') == 'bds1'
    assert (reader / 'Study2025/data.h5ad.mus').read_text() == MUS_TEXT
    assert storage.is_copy(reader / 'Study2025/data.md') and 'copied from site intern' in storage.copy_refusal(
        reader / 'Study2025/data.duckdb')
    assert share.copy_status(reader, _storage, world[2])[0].deviations == []


def test_a_dataset_not_shared_with_this_site_is_refused(tmp_path):
    owner = _owner(tmp_path, share_with='[other]')
    client = FakeS3()
    _bucket(client)
    reader = tmp_path / 'reader'
    reader.mkdir()
    plan = share.plan_copy(db_id='S25/D1', owner_store=owner, reader_store=reader, reader_site='anthive',
                           storage=_storage_for(reader), client=client)
    assert not plan.ok and 'not shared' in plan.problems[0]
    with pytest.raises(share.ShareError):
        share.apply_plan(plan, reader)


def test_a_dataset_level_share_with_wins_over_the_collection(tmp_path):
    owner = _owner(tmp_path)
    md = owner / 'Study2025/data.md'
    md.write_text(md.read_text().replace('id: D1', 'id: D1\nshare_with: []'))
    client = FakeS3()
    _bucket(client)
    reader = tmp_path / 'reader'
    reader.mkdir()
    plan = share.plan_copy(db_id='S25/D1', owner_store=owner, reader_store=reader, reader_site='anthive',
                           storage=_storage_for(reader), client=client)
    assert not plan.ok


def test_group_folder_and_group_id_clashes_are_refused(world):
    _owner_store, reader, _client, _storage = world
    own = reader / 'Study2025'
    own.mkdir()
    (own / 'index.md').write_text('---\ngroup: Study2025\ngroup_id: S25\n---\n')
    (own / 'mine.md').write_text('---\nid: M\n---\n')
    assert any('group_clash' in problem for problem in _plan(world).problems)
    (own / 'mine.md').unlink()
    other = reader / 'Other'
    other.mkdir()
    (other / 'index.md').write_text('---\ngroup: Other\ngroup_id: S25\n---\n')
    import shutil
    shutil.rmtree(own)
    assert any('group_id_clash' in problem for problem in _plan(world).problems)


def test_the_bucket_must_be_configured_and_the_data_present(world, tmp_path):
    owner, reader, client, site_storage = world
    owner_index = owner / 'Study2025/index.md'
    owner_index.write_text(owner_index.read_text().replace('bds1', 'nowhere'))
    assert any('bucket_not_configured' in problem for problem in _plan(world).problems)
    owner_index.write_text(owner_index.read_text().replace('nowhere', 'bds1'))
    del client.objects['b/Study2025/data.duckdb']
    plan = _plan(world)
    assert not plan.ok and 'missing' in plan.problems[0]
    assert 'stale' in plan.problems[0] and 'git pull' in plan.problems[0]      # not only the owner's fault


def test_a_stale_mus_in_the_bucket_refuses_the_copy(world):
    _owner_store, _reader, client, _storage = world
    client.put('b/Study2025/data.h5ad.mus', b'access=public\n')
    assert any('ant sync push' in problem for problem in _plan(world).problems)


def test_terms_from_an_env_cascade_are_written_into_the_copy(world):
    owner, reader, client, _storage = world
    (owner / 'Study2025/data.h5ad.mus').write_text('organism=human\n')
    (owner / 'Study2025/.env').write_text('agreement=mta\naccess=internal\n')
    client.put('b/Study2025/data.h5ad.mus', b'organism=human\n')
    plan = _plan(world)
    assert plan.ok and any('.env cascade' in warning for warning in plan.warnings)
    share.apply_plan(plan, reader)
    fields = mus.parse_mus_file(reader / 'Study2025/data.h5ad.mus')
    assert fields['agreement'] == 'mta' and fields['access'] == 'internal'
    assert share.parse_md_file(reader / 'Study2025/data.md')[0]['source']['access'] == 'internal'


def test_deviations_data_terms_annotation(world):
    _owner_store, reader, client, site_storage = world
    share.apply_plan(_plan(world), reader)
    client.put('b/Study2025/data.duckdb', b'duckdb-v2', metadata={'sha256': 'e' * 64})
    (status,) = share.copy_status(reader, site_storage, client)
    assert [item.code for item in status.deviations] == ['source_data_changed']
    client.put('b/Study2025/data.h5ad.mus', MUS_TEXT.replace('agreement=vib', 'agreement=mta').encode())
    codes = [item.code for item in share.copy_status(reader, site_storage, client)[0].deviations]
    assert codes == ['source_data_changed', 'source_terms_changed']
    client.put('b/Study2025/data.h5ad.mus', MUS_TEXT.replace('tissue=brain', 'tissue=liver').encode())
    codes = [item.code for item in share.copy_status(reader, site_storage, client)[0].deviations]
    assert codes == ['source_data_changed', 'source_annotation_differs']


def test_the_reader_may_edit_annotation_and_the_data_etag_alone_counts(world):
    _owner_store, reader, client, site_storage = world
    share.apply_plan(_plan(world), reader)
    fields = mus.parse_mus_file(reader / 'Study2025/data.h5ad.mus')
    fields['tissue'] = 'cortex'
    mus.write_mus_file(reader / 'Study2025/data.h5ad.mus', fields)
    (status,) = share.copy_status(reader, site_storage, client)
    assert [item.code for item in status.deviations] == ['source_annotation_differs']
    client.put('b/Study2025/data.duckdb', b'x', metadata={})
    codes = [item.code for item in share.copy_status(reader, site_storage, client)[0].deviations]
    assert 'source_data_changed' in codes


@pytest.mark.parametrize('error, reason', [
    (KeyError('k'), 'missing'),
    (type('E', (Exception,), {'response': {'Error': {'Code': 'AccessDenied'}}})(), 'forbidden'),
    (type('E', (Exception,), {'response': {'Error': {'Code': 'InvalidAccessKeyId'}}})(), 'forbidden'),
    (type('EndpointConnectionError', (Exception,), {})(), 'unreachable'),
    (type('NoCredentialsError', (Exception,), {})(), 'forbidden'),
])
def test_classify_error(error, reason):
    assert share.classify_error(error) == reason


def test_a_failing_bucket_gives_an_unavailable_probe(world):
    _owner_store, reader, client, site_storage = world
    share.apply_plan(_plan(world), reader)

    class Down:
        def head_object(self, **kwargs):
            raise type('ConnectTimeoutError', (Exception,), {})('down')

    row = share.copy_status(reader, site_storage, Down())[0]
    assert row.probe.status == 'unreachable' and row.deviations == []


def test_access_never_more_open_than_the_owner(world):
    _owner_store, reader, _client, site_storage = world
    share.apply_plan(_plan(world), reader)
    md = reader / 'Study2025/data.md'
    assert share.access_problem(md, reader) is None
    mus.write_mus_file(reader / 'Study2025/data.h5ad.mus', {**mus.parse_mus_file(md.with_suffix('.h5ad.mus')),
                                                            'access': 'public'})
    assert 'never more open' in share.access_problem(md, reader)
    mus.write_mus_file(md.with_suffix('.h5ad.mus'), {'organism': 'human', 'access': 'private'})
    assert share.access_problem(md, reader) is None
    assert share.access_problem(reader / 'Study2025/index.md', reader) is None


def test_update_keeps_presentation_and_takes_the_new_bucket(world):
    owner, reader, client, site_storage = world
    share.apply_plan(_plan(world), reader)
    md = reader / 'Study2025/data.md'
    text = md.read_text().replace('title: Owner title', 'title: Reader title')
    md.write_text(text + '\n')
    (owner / 'Study2025/data.md').write_text(
        f'---\nid: D1\ntitle: New owner title\nversion: 2.0.0\nsha256: {H5AD_SHA}\n---\nNew body.\n')
    plan = _plan(world, update=True)
    assert plan.ok and 'version: 2.0.0' in plan.files['Study2025/data.md']
    assert 'Reader title' in plan.files['Study2025/data.md'] and 'New owner title' not in plan.files['Study2025/data.md']
    assert 'Owner body.' in plan.files['Study2025/data.md']
    assert '-version: 1.0.0' in plan.diff() or 'version' in plan.diff()
    replaced = _plan(world, update=True, replace=True)
    assert 'New owner title' in replaced.files['Study2025/data.md'] and 'New body.' in replaced.files['Study2025/data.md']
    # an existing copy is refused without --update
    assert any('--update' in problem for problem in _plan(world).problems)


def test_update_keeps_a_stricter_access(world):
    _owner_store, reader, _client, _storage = world
    share.apply_plan(_plan(world), reader)
    fields = mus.parse_mus_file(reader / 'Study2025/data.h5ad.mus')
    fields['access'] = 'private'
    mus.write_mus_file(reader / 'Study2025/data.h5ad.mus', fields)
    plan = _plan(world, update=True)
    assert plan.ok and 'access=private' in plan.files['Study2025/data.h5ad.mus']
    assert any('stricter' in warning for warning in plan.warnings)


def test_update_of_an_own_dataset_is_refused(world):
    _owner_store, reader, _client, _storage = world
    group = reader / 'Study2025'
    group.mkdir()
    (group / 'index.md').write_text('---\ngroup: Study2025\ngroup_id: S25\nbucket: bds1\n---\n')
    (group / 'data.md').write_text('---\nid: D1\n---\n')
    assert any('own dataset' in problem for problem in _plan(world, update=True).problems)


@pytest.fixture
def tool():
    loader = importlib.machinery.SourceFileLoader('ant_share_cli_test', str(REPO / 'bin/ops/ant-share'))
    spec = importlib.util.spec_from_loader('ant_share_cli_test', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_cli_copy_dry_run_copy_and_status(tool, world, tmp_path, monkeypatch, capsys):
    owner, reader, client, site_storage = world
    subprocess.run(['git', 'init', '-q', str(reader)], check=True)
    subprocess.run(['git', '-C', str(reader), 'config', 'user.email', 'a@b.c'], check=True)
    subprocess.run(['git', '-C', str(reader), 'config', 'user.name', 'T'], check=True)
    monkeypatch.setattr(tool, '_site', lambda args: site_storage)
    monkeypatch.setattr(tool, '_client', lambda s, probing=False: client)
    assert tool.main(['copy', 'S25/D1', '--from', str(owner), '--dry-run']) == 0
    assert not (reader / 'Study2025').exists() and 'Dry run' in capsys.readouterr().out
    assert tool.main(['copy', 'S25/D1', '--from', str(owner)]) == 0
    log = subprocess.run(['git', '-C', str(reader), 'log', '--format=%s'], capture_output=True, text=True).stdout
    assert 'Copy S25/D1 from site intern (bucket bds1)' in log
    assert tool.main(['copy', 'S25/D1', '--from', str(owner)]) == 1
    assert 'REFUSED' in capsys.readouterr().err
    assert tool.main(['status']) == 0
    assert 'from intern' in capsys.readouterr().out
    client.put('b/Study2025/data.duckdb', b'changed')
    assert tool.main(['status']) == 0 and 'source_data_changed' in capsys.readouterr().out
    assert tool.main(['status', '--offline']) == 0
    assert tool.main(['copy', 'S25/NOPE', '--from', str(owner)]) == 1
    assert tool.main(['copy', 'S25/D1', '--from', str(tmp_path / 'nope')]) == 2
    mus.write_mus_file(reader / 'Study2025/data.h5ad.mus', {'access': 'public'})
    assert tool.main(['status', '--offline']) == 1
    assert 'never more open' in capsys.readouterr().out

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


# ── the status file of a keyless site (ant share status --write-status) ───────────


def test_the_status_file_holds_outcomes_and_deviations_but_no_place(world, tmp_path):
    import json
    from datetime import datetime, timezone
    _owner_store, reader, client, site_storage = world
    share.apply_plan(_plan(world), reader)
    client.put('b/Study2025/data.duckdb', b'duckdb-v2', metadata={'sha256': 'e' * 64})
    rows = share.copy_status(reader, site_storage, client)
    target = tmp_path / 'state' / 'share_status.json'
    now = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)
    document = share.write_status_file(target, rows, 'anthive', now=now)
    assert json.loads(target.read_text()) == document
    assert document['format'] == share.STATUS_FORMAT and document['checked_at'] == '2026-12-20T10:00:00Z'
    (entry,) = document['copies']
    assert entry == {'rel_md': 'Study2025/data.md', 'db_id': 'S25/D1', 'owner_site': 'intern', 'bucket': 'bds1',
                     'probe': 'ok', 'deviations': [rows[0].deviations[0].public()],
                     'checked_at': '2026-12-20T10:00:00Z'}
    values = json.dumps(document)
    for secret in ('"phys"', 'b/Study2025', '"K"', '"S"', '"R"', '"RS"'):   # physical bucket, key, key pairs
        assert secret not in values
    assert [path.name for path in target.parent.iterdir()] == [target.name]   # no temp file left
    back = share.read_status_file(target, now=now)
    assert back.copies['Study2025/data.md']['deviations'][0]['code'] == 'source_data_changed'
    assert back.copies['Study2025/data.md']['probe'] == 'ok'


def test_a_bucket_this_config_does_not_name_is_written_as_forbidden(world, tmp_path):
    _owner_store, reader, client, site_storage = world
    share.apply_plan(_plan(world), reader)
    only_own = storage.Storage(buckets={'bds2': site_storage.buckets['bds2']}, default_name='bds2', legacy=False,
                               site='anthive', store=reader)
    document = share.write_status_file(tmp_path / 's.json', share.copy_status(reader, only_own, client), 'anthive')
    assert document['copies'][0]['probe'] == 'forbidden' and document['copies'][0]['deviations'] == []


def test_the_write_is_atomic(world, tmp_path, monkeypatch):
    import os
    _owner_store, reader, client, site_storage = world
    share.apply_plan(_plan(world), reader)
    target = tmp_path / 'share_status.json'
    target.write_text('previous\n')
    rows = share.copy_status(reader, site_storage, client)

    def broken_replace(source, destination):
        raise OSError('disk gone')
    monkeypatch.setattr(os, 'replace', broken_replace)
    with pytest.raises(OSError):
        share.write_status_file(target, rows, 'anthive')
    assert target.read_text() == 'previous\n'
    assert [path.name for path in tmp_path.iterdir() if path.name.endswith('.partial')] == []


@pytest.mark.parametrize('content, why', [
    ('not json', 'not JSON'),
    ('{"format": "other"}', 'not a'),
    ('{"format": "anthive.share_status/1", "checked_at": "yesterday", "copies": []}', 'UTC time'),
    ('{"format": "anthive.share_status/1", "checked_at": "2026-12-20T10:00:00Z", "copies": [{"rel_md": "a.md", '
     '"probe": "fine"}]}', 'probe'),
    ('{"format": "anthive.share_status/1", "checked_at": "2026-12-20T10:00:00Z", "copies": [{"rel_md": "a.md", '
     '"probe": "ok", "deviations": [{"code": "rm -rf"}]}]}', 'unknown code'),
])
def test_a_bad_status_file_is_refused(tmp_path, content, why):
    from datetime import datetime, timezone
    path = tmp_path / 'share_status.json'
    path.write_text(content)
    with pytest.raises(share.StatusFileError, match=why):
        share.read_status_file(path, now=datetime(2026, 12, 20, 11, tzinfo=timezone.utc))


def test_a_stale_status_file_is_refused(world, tmp_path):
    from datetime import datetime, timedelta, timezone
    _owner_store, reader, client, site_storage = world
    share.apply_plan(_plan(world), reader)
    then = datetime(2026, 12, 20, 10, tzinfo=timezone.utc)
    share.write_status_file(tmp_path / 's.json', share.copy_status(reader, site_storage, client), 'anthive', now=then)
    assert share.read_status_file(tmp_path / 's.json', now=then + timedelta(days=1)).copies
    # judged on checked_at, never the file's mtime (a fresh file with an old check is stale)
    with pytest.raises(share.StatusFileError,
                       match=r'^stale: checked_at 2026-12-20T10:00:00Z, more than 2 days ago$'):
        share.read_status_file(tmp_path / 's.json', now=then + share.STATUS_MAX_AGE + timedelta(minutes=1))
    with pytest.raises(FileNotFoundError):
        share.read_status_file(tmp_path / 'absent.json')


@pytest.mark.parametrize('age, text', [
    ({'days': 2}, '2 days'), ({'days': 1, 'hours': 3}, '1 day 3 hours'), ({'hours': 5}, '5 hours'),
    ({'minutes': 1}, '1 minute'), ({'minutes': 40, 'seconds': 59}, '40 minutes'), ({'hours': 1}, '1 hour')])
def test_format_age(age, text):
    from datetime import timedelta
    assert share.format_age(timedelta(**age)) == text


def test_the_default_path_is_below_state_dir_and_env_wins(tmp_path, monkeypatch):
    import config
    monkeypatch.delenv('ANTHIVE_SHARE_STATUS_FILE', raising=False)
    assert config.get_share_status_file({'state_dir': str(tmp_path / 'st')}) == tmp_path / 'st' / 'share_status.json'
    assert config.get_share_status_file({'state_dir': str(tmp_path),
                                         'share_status_file': str(tmp_path / 'x.json')}) == tmp_path / 'x.json'
    monkeypatch.setenv('ANTHIVE_SHARE_STATUS_FILE', str(tmp_path / 'env.json'))
    assert config.get_share_status_file({'share_status_file': str(tmp_path / 'x.json')}) == tmp_path / 'env.json'


def test_cli_write_status(tool, world, tmp_path, monkeypatch, capsys):
    import json
    _owner_store, reader, client, site_storage = world
    share.apply_plan(_plan(world), reader)
    monkeypatch.setattr(tool, '_site', lambda args: site_storage)
    monkeypatch.setattr(tool, '_client', lambda s, probing=False: client)
    target = tmp_path / 'out' / 'status.json'
    assert tool.main(['status', '--write-status', str(target)]) == 0
    assert str(target) in capsys.readouterr().out
    assert json.loads(target.read_text())['copies'][0]['probe'] == 'ok'
    monkeypatch.setenv('ANTHIVE_SHARE_STATUS_FILE', str(tmp_path / 'default.json'))
    assert tool.main(['status', '--write-status']) == 0
    assert (tmp_path / 'default.json').is_file()
    assert tool.main(['status', '--write-status', '--offline']) == 2

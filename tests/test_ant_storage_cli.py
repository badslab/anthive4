"""bin/ops/ant-storage (doc/DESIGN_multi_bucket.md): status, check, init-bucket through the s3 gate, and stamp
(minimal edits, one commit by explicit path, never on a legacy site without --bucket). A fake S3 client, a
temporary store and a temporary config; no network.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest
import yaml

import config
import storage
from ingest_watch_helpers import FakeS3

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def tool():
    loader = importlib.machinery.SourceFileLoader('ant_storage_cli_test', str(REPO / 'bin/ops/ant-storage'))
    spec = importlib.util.spec_from_loader('ant_storage_cli_test', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _site(tmp_path, monkeypatch, tool, storage_block=True, s3_client=None):
    store = tmp_path / 'store'
    store.mkdir()
    cfg = {'h5adstore': str(store), 'state_dir': str(tmp_path / 'state'), 'datasets_deposit_site_id': 'lab-site'}
    if storage_block:
        cfg['storage'] = {'default_bucket': 'lab', 'buckets': {
            'lab': {'bucket': 'phys', 'prefix': 'lab', 'access_key_id': 'K', 'secret_access_key': 'S'},
            'part': {'bucket': 'phys', 'prefix': 'part', 'mode': 'ro'}}}
    else:
        cfg['s3'] = {'bucket': 'phys', 'prefix': 'old'}
    path = tmp_path / 'anthive.yaml'
    path.write_text(yaml.safe_dump(cfg))
    monkeypatch.setenv('ANTHIVE_CONFIG', str(path))
    assert config.get_data_folder(config.load_config()) == store
    client = s3_client or FakeS3()
    monkeypatch.setattr(tool, '_client', lambda site_storage, probing=False: client)
    storage.forget_cached_markers()
    return store, client


def _collection(store: Path, name: str, line: str = '') -> Path:
    (store / name).mkdir()
    index = store / name / 'index.md'
    index.write_text(f'---\ngroup: {name}\n# keep me\n{line}---\nText.\n')
    return index


def test_init_bucket_writes_the_marker_and_refuses_a_read_only_bucket(tool, tmp_path, monkeypatch, capsys):
    _store, client = _site(tmp_path, monkeypatch, tool)
    assert tool.main(['init-bucket', 'lab', '--dry-run']) == 0
    assert client.objects == {}
    assert tool.main(['init-bucket', 'lab']) == 0
    marker = json.loads(client.objects['lab/_anthive_bucket.json']['body'])
    assert (marker['name'], marker['writer']) == ('lab', 'lab-site')
    assert 'wrote s3://phys/lab/_anthive_bucket.json' in capsys.readouterr().out
    assert tool.main(['init-bucket', 'lab']) == 0 and 'already marked' in capsys.readouterr().out
    assert tool.main(['init-bucket', 'part']) == 1
    assert 'mode ro' in capsys.readouterr().err
    assert tool.main(['init-bucket', 'nope']) == 1


def _physical_site(tmp_path, monkeypatch, tool):
    """Two named buckets, each a physical bucket of its own used from its root (the 2026-12-20 rule)."""
    from script_import_closure import DiskS3
    store = tmp_path / 'store'
    store.mkdir()
    cfg = {'h5adstore': str(store), 'state_dir': str(tmp_path / 'state'), 'datasets_deposit_site_id': 'lab-site',
           'storage': {'default_bucket': 'lab', 'buckets': {
               'lab': {'bucket': 'phys-lab', 'access_key_id': 'K', 'secret_access_key': 'S'},
               'part': {'bucket': 'phys-part', 'mode': 'ro'}}}}
    path = tmp_path / 'anthive.yaml'
    path.write_text(yaml.safe_dump(cfg))
    monkeypatch.setenv('ANTHIVE_CONFIG', str(path))
    client = DiskS3(tmp_path / 's3')
    monkeypatch.setattr(tool, '_client', lambda site_storage, probing=False: client)
    storage.forget_cached_markers()
    return store, client


def test_check_exits_1_on_another_writer(tool, tmp_path, monkeypatch, capsys):
    store, client = _physical_site(tmp_path, monkeypatch, tool)
    client.put('phys-lab', '_anthive_bucket.json', storage.marker_body('lab', 'rogue'))
    client.put('phys-part', '_anthive_bucket.json', storage.marker_body('part', 'partner'))
    _collection(store, 'Lost', 'bucket: gone\n')
    assert tool.main(['check']) == 1
    out = capsys.readouterr().out
    assert 'ERROR    lab:' in out and '[other_writer]' in out and 'INFO     part:' in out
    assert "name bucket 'gone'" in out
    storage.forget_cached_markers()
    client.put('phys-lab', '_anthive_bucket.json', storage.marker_body('lab', 'lab-site'))
    assert tool.main(['check']) == 0
    assert 'bucket_prefix_not_allowed' not in capsys.readouterr().out


def test_check_and_status_report_prefixes_and_shared_physical_buckets(tool, tmp_path, monkeypatch, capsys):
    """A keyless site's buckets live only in the host config, which ant-stack never reads: ant storage check
    applies the one-physical-bucket rule there, with ant-stack's ids (release check 2.54.1)."""
    store, client = _site(tmp_path, monkeypatch, tool)          # lab/ and part/ in one physical bucket phys
    client.put('lab/_anthive_bucket.json', storage.marker_body('lab', 'lab-site'))
    client.put('part/_anthive_bucket.json', storage.marker_body('part', 'partner'))
    assert tool.main(['check']) == 1
    out = capsys.readouterr().out
    assert out.count('[bucket_prefix_not_allowed]') == 2 and out.count('[bucket_shared_physical]') == 1
    assert 'storage.buckets.lab.prefix is' in out and 'storage.buckets.part.prefix is' in out
    assert "storage.buckets.lab and storage.buckets.part name the same physical bucket 'phys'" in out
    assert tool.main(['status', '--no-markers']) == 0
    assert capsys.readouterr().out.count('ERROR  ') == 3


def test_a_legacy_prefix_is_not_reported(tool, tmp_path, monkeypatch, capsys):
    _site(tmp_path, monkeypatch, tool, storage_block=False)
    tool.main(['check'])
    assert 'bucket_prefix_not_allowed' not in capsys.readouterr().out


def test_status_never_prints_keys(tool, tmp_path, monkeypatch, capsys):
    store, _client = _site(tmp_path, monkeypatch, tool)
    _collection(store, 'G')
    assert tool.main(['status', '--no-markers']) == 0
    out = capsys.readouterr().out
    assert 's3://phys/lab/' in out and 'default, rw' in out and 'no keys' in out
    assert 'K' not in out.split() and 'S' not in out.split()


def test_stamp_edits_one_line_and_commits_by_path(tool, tmp_path, monkeypatch, capsys):
    store, _client = _site(tmp_path, monkeypatch, tool)
    first = _collection(store, 'A')
    _collection(store, 'B', 'bucket: part\n')
    other = store / 'unrelated.txt'
    for command in (['init', '-q'], ['config', 'user.email', 't@example.org'], ['config', 'user.name', 'T']):
        subprocess.run(['git', '-C', str(store), *command], check=True)
    subprocess.run(['git', '-C', str(store), 'add', '-A'], check=True)
    subprocess.run(['git', '-C', str(store), 'commit', '-qm', 'start'], check=True)
    other.write_text('not to be committed')
    before = first.read_text()
    assert tool.main(['stamp', '--dry-run']) == 0
    assert first.read_text() == before and '[would stamp] A: bucket: lab' in capsys.readouterr().out
    assert tool.main(['stamp']) == 0
    after = first.read_text().splitlines()
    assert [line for line in after if line != 'bucket: lab'] == before.splitlines()
    assert after.count('bucket: lab') == 1
    log = subprocess.run(['git', '-C', str(store), 'show', '--name-only', '--format=%s', 'HEAD'],
                         capture_output=True, text=True, check=True).stdout.split('\n')
    assert log[0] == 'Name the bucket of 1 collection(s): bucket: lab' and 'A/index.md' in log
    status = subprocess.run(['git', '-C', str(store), 'status', '--porcelain'], capture_output=True, text=True,
                            check=True).stdout
    assert status.strip() == '?? unrelated.txt'
    assert tool.main(['stamp', '--bucket', 'nope']) == 2


def test_stamp_on_a_legacy_site_needs_a_bucket_name(tool, tmp_path, monkeypatch, capsys):
    store, _client = _site(tmp_path, monkeypatch, tool, storage_block=False)
    index = _collection(store, 'A')
    assert tool.main(['stamp', '--no-commit']) == 2
    assert 'no storage: block' in capsys.readouterr().err
    assert tool.main(['stamp', '--bucket', 'Bad Name', '--no-commit']) == 2
    assert tool.main(['stamp', '--bucket', 'lab', '--no-commit']) == 0
    assert 'bucket: lab' in index.read_text()


def test_init_bucket_says_what_it_does_and_uses_the_short_timeout_client(tool, tmp_path, monkeypatch, capsys):
    _site(tmp_path, monkeypatch, tool)
    seen = []
    monkeypatch.setattr(tool, '_client', lambda site_storage, probing=False: seen.append(probing) or FakeS3())
    assert tool.main(['init-bucket', 'lab', '--dry-run']) == 0
    assert seen == [True]
    out = capsys.readouterr().out
    assert 'reading the marker of' in out and 'gives up after 5 s to connect or 20 s' in out


def test_check_and_status_use_the_short_timeout_client(tool, tmp_path, monkeypatch, capsys):
    _site(tmp_path, monkeypatch, tool)
    seen = []
    monkeypatch.setattr(tool, '_client', lambda site_storage, probing=False: seen.append(probing) or FakeS3())
    tool.main(['check'])
    tool.main(['status'])
    assert seen == [True, True]


def test_probing_client_is_built_by_storage_probe_client(tool, tmp_path, monkeypatch):
    real_client = tool._client
    _site(tmp_path, monkeypatch, tool)
    made = []
    monkeypatch.setattr(storage, 'probe_client', lambda bucket: made.append(bucket.name) or FakeS3())
    site_storage = tool._storage(type('Args', (), {'data_folder': None})())
    real_client(site_storage, probing=True)
    assert sorted(made) == ['lab', 'part']

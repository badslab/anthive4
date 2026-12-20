"""Phase 2 of the multi-bucket design: purging archived versions, retiring a dataset (ant-inactive) and pruning
warn and need --force while ``share_with`` lists sites that read the data; ``ant ingest prune`` never deletes the
S3 files of a collection removed from the store. Fakes only, no network.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
from pathlib import Path

import pytest

from ingest_watch_helpers import FakeS3
from test_version_purge_policy import _store

REPO = Path(__file__).resolve().parent.parent


def _load(name: str, script: str):
    loader = importlib.machinery.SourceFileLoader(name, str(REPO / script))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    loader.exec_module(module)
    return module


@pytest.fixture(scope='module')
def ant_ingest():
    return _load('ant_ingest_shared_readers_test', 'bin/ingest/ant-ingest')


@pytest.fixture(scope='module')
def ant_inactive():
    return _load('ant_inactive_shared_readers_test', 'bin/ops/ant-inactive')


def _purge_args(ant_ingest, **overrides):
    values = dict(all=True, db_id=None, verified=False, local_only=False, superseded_minor=False, keep=1,
                  force=False, catalog_prefix='', dry_run=True, yes=True)
    values.update(overrides)
    return ant_ingest.argparse.Namespace(**values)


def _share(entry, line: str = 'share_with: [anthive]\n') -> None:
    md = entry['dataset_dir'] / 'ds.md'
    text = md.read_text()
    md.write_text(text.replace('---\n', '---\n' + line, 1))


@pytest.fixture
def purge_world(ant_ingest, tmp_path, monkeypatch):
    s3 = FakeS3()
    entry = _store(tmp_path, s3)
    (tmp_path / 'store' / 'G' / 'index.md').write_text('---\ngroup: G\ngroup_id: G1\n---\n')
    monkeypatch.setattr(ant_ingest, '_s3_client', lambda cfg: s3)
    monkeypatch.setattr(ant_ingest.anthive_config, 'get_facet_results_dir', lambda: tmp_path / 'facet')
    return entry, s3, tmp_path / 'store'


def test_purge_plans_a_dataset_nobody_reads(ant_ingest, purge_world, capsys):
    _entry, _s3, store = purge_world
    assert ant_ingest.cmd_purge(_purge_args(ant_ingest), {'bucket': 'b'}, store) == 0
    assert 'remove 1.0.0, 1.1.0' in capsys.readouterr().out


def test_purge_keeps_a_shared_dataset_unless_forced(ant_ingest, purge_world, capsys):
    entry, s3, store = purge_world
    _share(entry)
    assert ant_ingest.cmd_purge(_purge_args(ant_ingest), {'bucket': 'b'}, store) == 0
    out = capsys.readouterr().out
    assert 'shared with anthive' in out and 'use --force' in out and 'Nothing to purge' in out
    assert ant_ingest.cmd_purge(_purge_args(ant_ingest, force=True), {'bucket': 'b'}, store) == 0
    out = capsys.readouterr().out
    assert '--force over: shared with anthive' in out and 'remove 1.0.0, 1.1.0' in out
    assert 'G/_versions/ds/1.0.0/ds.h5ad' in s3.objects


def test_a_local_only_purge_is_not_held_back_by_readers(ant_ingest, purge_world, capsys):
    entry, _s3, store = purge_world
    _share(entry)
    assert ant_ingest.cmd_purge(_purge_args(ant_ingest, local_only=True, verified=True), {'bucket': 'b'}, store) == 0
    assert 'shared with' not in capsys.readouterr().out


def test_a_collection_level_share_with_counts_too(ant_ingest, purge_world, capsys):
    _entry, _s3, store = purge_world
    (store / 'G' / 'index.md').write_text('---\ngroup: G\ngroup_id: G1\nshare_with: [partner]\n---\n')
    assert ant_ingest.cmd_purge(_purge_args(ant_ingest), {'bucket': 'b'}, store) == 0
    assert 'shared with partner' in capsys.readouterr().out


def _mark_world(tmp_path: Path, share: str = ''):
    folder = tmp_path / 'G'
    folder.mkdir()
    md = folder / 'ds.md'
    md.write_text(f'---\nid: ds\n{share}---\n')
    (folder / 'ds.duckdb').write_bytes(b'duck')
    return md


def test_ant_inactive_retires_an_unshared_dataset(ant_inactive, tmp_path):
    md = _mark_world(tmp_path)
    assert ant_inactive.cmd_mark([str(md)]) == 0
    assert md.with_suffix('.inactive').exists() and not md.with_suffix('.duckdb').exists()


def test_ant_inactive_needs_force_for_a_shared_dataset(ant_inactive, tmp_path, capsys):
    md = _mark_world(tmp_path, 'share_with: [anthive]\n')
    assert ant_inactive.cmd_mark([str(md)]) == 1
    assert 'shared with anthive' in capsys.readouterr().out
    assert not md.with_suffix('.inactive').exists() and md.with_suffix('.duckdb').exists()
    assert ant_inactive.cmd_mark([str(md)], force=True) == 0
    assert md.with_suffix('.inactive').exists()


def test_prune_leaves_a_removed_collections_objects_alone(ant_ingest, tmp_path):
    """The store has no folder Removed; its keys in the bucket are 'foreign' to prune, never orphans."""
    store = tmp_path / 'store'
    (store / 'Live').mkdir(parents=True)
    (store / 'Live' / 'a.h5ad').write_bytes(b'a')
    s3 = FakeS3()
    for key in ('Live/a.h5ad', 'Removed/ds.h5ad', 'Removed/ds.duckdb'):
        s3.put(key, b'x')
    foreign: list = []
    assert ant_ingest._catalog_orphans(s3, 'b', store, '', foreign) == []
    assert sorted(foreign) == ['Removed/ds.duckdb', 'Removed/ds.h5ad']


def test_prune_never_deletes_a_removed_collection(ant_ingest, tmp_path, monkeypatch, capsys):
    store = tmp_path / 'store'
    (store / 'Live').mkdir(parents=True)

    class BatchS3(FakeS3):
        def delete_objects(self, Bucket, Delete):  # noqa: N803
            for item in Delete['Objects']:
                self.objects.pop(item['Key'], None)
            return {}

    s3 = BatchS3()
    s3.put('Removed/ds.h5ad', b'x')
    monkeypatch.setattr(ant_ingest, '_s3_client', lambda cfg: s3)
    monkeypatch.setattr(ant_ingest, '_load_ledger', lambda folder: {'datasets': []})
    monkeypatch.setattr(ant_ingest, '_save_ledger', lambda folder, value: None)
    monkeypatch.setattr(ant_ingest, '_work_root', lambda: tmp_path / 'work')
    args = ant_ingest.argparse.Namespace(include_catalog_orphans=True, dry_run=False, incoming_prefix='__incoming/',
                                         site_catalog_prefix='')
    assert ant_ingest.cmd_prune(args, {'bucket': 'b'}, store) == 0
    assert 'Removed/ds.h5ad' in s3.objects
    assert 'ant storage drop-collection' in capsys.readouterr().out

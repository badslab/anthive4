"""Tests for bin/ingest/ant-merge-h5ad, now a wrapper around the watcher's versioned merge.

The subprocess is always mocked: no merge, watcher or store access happens here.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / 'lib'))

SCRIPT = REPO_ROOT / 'bin' / 'ingest' / 'ant-merge-h5ad'
WATCHER = str(REPO_ROOT / 'bin' / 'ingest' / 'ant-ingest-watch')


@pytest.fixture
def wrapper():
    """The wrapper script loaded as a module."""
    loader = importlib.machinery.SourceFileLoader('ant_merge_h5ad_under_test', str(SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


@pytest.fixture
def store(tmp_path, monkeypatch):
    """A tiny store with one dataset (db_id GRP/ds1); the config points at it."""
    group = tmp_path / 'StudyA'
    group.mkdir()
    (group / 'index.md').write_text('---\ngroup_id: GRP\n---\n')
    (group / 'Data1.md').write_text('---\nid: ds1\n---\n')
    (group / 'Data1.h5ad').write_bytes(b'')
    (group / 'Data1.duckdb').write_bytes(b'')
    monkeypatch.setenv('ANTHIVE_H5ADSTORE', str(tmp_path))
    return tmp_path


@pytest.fixture
def calls(wrapper, monkeypatch):
    """Record subprocess.run calls; ``calls.codes`` lists the return codes to hand out in order."""
    class Recorder(list):
        codes: list = []

    recorder = Recorder()

    def fake_run(command, *args, **kwargs):
        recorder.append(list(command))
        code = recorder.codes[len(recorder) - 1] if len(recorder) <= len(recorder.codes) else 0
        return subprocess.CompletedProcess(command, code)

    monkeypatch.setattr(wrapper.subprocess, 'run', fake_run)
    return recorder


def test_db_id_builds_exact_command(wrapper, store, calls, capsys):
    assert wrapper.main(['GRP/ds1']) == 0
    assert calls == [[WATCHER, 'merge-pending', '--now', '--db-id', 'GRP/ds1']]
    assert 'versioned merge' in capsys.readouterr().out


@pytest.mark.parametrize('suffix', ['.h5ad', '.duckdb', '.md'])
def test_path_resolves_to_served_db_id(wrapper, store, calls, suffix):
    assert wrapper.main([str(store / 'StudyA' / f'Data1{suffix}')]) == 0
    assert calls == [[WATCHER, 'merge-pending', '--now', '--db-id', 'GRP/ds1']]


def test_readable_id_resolves(wrapper, store, calls):
    assert wrapper.main(['StudyA/Data1']) == 0
    assert calls[0][-1] == 'GRP/ds1'


def test_one_call_per_dataset(wrapper, store, calls):
    assert wrapper.main(['GRP/ds1', str(store / 'StudyA' / 'Data1.h5ad')]) == 0
    assert len(calls) == 2


@pytest.mark.parametrize('target', ['NOPE/none', '/nonexistent/x.h5ad', '/nonexistent/x.md'])
def test_unknown_target_errors_and_runs_nothing(wrapper, store, calls, capsys, target):
    assert wrapper.main([target]) == 3
    assert calls == []
    assert 'no dataset in the catalog matches' in capsys.readouterr().err


def test_unknown_target_after_known_runs_nothing(wrapper, store, calls):
    assert wrapper.main(['GRP/ds1', 'NOPE/none']) == 3
    assert calls == []


@pytest.mark.parametrize('argv', [[], ['--all', 'GRP/ds1']])
def test_bad_arguments_run_nothing(wrapper, store, calls, argv):
    assert wrapper.main(argv) == 2
    assert calls == []


def test_all_merges_every_pending_dataset(wrapper, store, calls):
    assert wrapper.main(['--all']) == 0
    assert calls == [[WATCHER, 'merge-pending', '--now']]


@pytest.mark.parametrize('returncode', [1, 3])
def test_exit_code_passed_through(wrapper, store, calls, returncode):
    calls.codes = [returncode]
    assert wrapper.main(['GRP/ds1']) == returncode


def test_first_nonzero_exit_code_wins_and_all_datasets_run(wrapper, store, calls):
    calls.codes = [3, 1]
    assert wrapper.main(['GRP/ds1', 'StudyA/Data1']) == 3
    assert len(calls) == 2


def test_dry_run_prints_command_and_runs_nothing(wrapper, store, calls, capsys):
    assert wrapper.main(['--dry-run', 'GRP/ds1']) == 0
    assert calls == []
    assert f'would run: {WATCHER} merge-pending --now --db-id GRP/ds1' in capsys.readouterr().out


def test_old_in_place_merge_code_is_gone():
    source = SCRIPT.read_text()
    assert not re.search(r"""['"]r\+['"]""", source)
    assert 'durable_replace' not in source
    assert 'h5py' not in source
    assert 'read_only=False' not in source


def test_convert_refusal_names_versioned_merge():
    source = (REPO_ROOT / 'bin' / 'ingest' / 'ant-convert').read_text()
    assert 'ant ingest-watch merge-pending --now --db-id <id>' in source
    assert "run 'ant-merge-h5ad'" not in source


def test_inactive_dataset_still_resolves(wrapper, store, calls):
    (store / 'StudyA' / 'Data1.inactive').write_text('')
    assert wrapper.main(['GRP/ds1']) == 0
    assert calls[0][-1] == 'GRP/ds1'


def test_underscore_folder_and_static_documents_are_not_datasets(wrapper, store, calls):
    for folder in ('_archive', 'StudyA/static'):
        (store / folder).mkdir(parents=True, exist_ok=True)
        (store / folder / 'Hidden.md').write_text('---\nid: hid\n---\n')
        (store / folder / 'Hidden.h5ad').write_bytes(b'')
    assert wrapper.main([str(store / '_archive' / 'Hidden.h5ad')]) == 3
    assert wrapper.main([str(store / 'StudyA' / 'static' / 'Hidden.md')]) == 3
    assert calls == []

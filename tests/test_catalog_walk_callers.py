"""The tools walk the store with the catalogue walk, not ``iter_h5adstore`` (GitLab #90).

``h5adstore.iter_h5adstore`` walked ``_`` staging folders and ``static/`` documents, kept inactive datasets and
skipped datasets with generated ids, so fleet tools saw another set of datasets than ant-serve serves (on the
store of 2026-12-18: 16 inactive datasets plus ``_XX/PFC`` from ``_synapse_raw``). Every tool now uses
``h5adstore.iter_catalog_entries``: served datasets by default, inactive ones only where a tool edits or names
them on purpose (``ant-set-replicate``, ``ant-priority``, ``ant-sync`` priorities, ``ant-migrate-to-parquet``,
the prune orphan scan of ``ant-ingest``, an explicit ``--db-id`` / ``--only``).
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / 'lib'))

import facet_data  # noqa: E402

#: Callers that keep inactive datasets on purpose (see the module docstring).
KEEP_INACTIVE = {'bin/meta/ant-set-replicate', 'bin/meta/ant-status-backfill', 'bin/ops/ant-priority', 'bin/ops/ant-sync',
                 'bin/ingest/ant-migrate-to-parquet', 'bin/annot/ant-derive-disease', 'bin/annot/ant-score-fleet',
                 'bin/ingest/ant-merge-h5ad',   # resolves a dataset the caller names
                 'bin/ingest/ant-ingest'}   # prune's orphan scan: an inactive dataset's files are not orphans


def _tools():
    for path in sorted((REPO_ROOT / 'bin').glob('*/ant-*')):
        if path.is_file():
            yield path
    yield REPO_ROOT / 'web' / 'browser.py'


def test_no_tool_walks_the_store_with_iter_h5adstore():
    offenders = [str(path.relative_to(REPO_ROOT)) for path in _tools()
                 if path.exists() and re.search(r'\biter_h5adstore\b', path.read_text(errors='replace'))]
    assert offenders == []


def test_only_the_listed_callers_include_inactive_datasets():
    including = {str(path.relative_to(REPO_ROOT)) for path in _tools()
                 if path.exists() and 'include_inactive=' in path.read_text(errors='replace')}
    assert including <= KEEP_INACTIVE, including - KEEP_INACTIVE


def _store(tmp_path: Path) -> Path:
    """A store with an active dataset, an inactive one, one without an ``id`` (generated id), a ``_`` staging
    folder and a ``static/`` document."""
    store = tmp_path / 'store'
    group = store / 'Lab2025'
    (group / 'static').mkdir(parents=True)
    (group / 'index.md').write_text('---\ngroup: Lab2025\ngroup_id: L25\n---\n')
    for stem, file_id in (('active_set', 'ACT'), ('retired_set', 'RET')):
        (group / f'{stem}.md').write_text(f'---\nid: {file_id}\n---\n')
        (group / f'{stem}.duckdb').write_bytes(b'')
    (group / 'retired_set.inactive').write_text('retired\n')
    (group / 'Seattle_PFC_MG.md').write_text('---\ntitle: no id\n---\n')
    (group / 'static' / 'notes.h5ad.md').write_text('---\nid: DOC\n---\n')
    staging = store / '_staging'
    staging.mkdir()
    (staging / 'index.md').write_text('---\ngroup_id: _XX\n---\n')
    (staging / 'raw.md').write_text('---\nid: RAW\n---\n')
    (staging / 'raw.duckdb').write_bytes(b'')
    return store


def test_facet_tools_see_the_catalogue_and_run_all_takes_the_active_datasets(tmp_path):
    store = _store(tmp_path)
    entries = facet_data.catalog_entries(store)
    assert sorted(entries) == ['L25/ACT', 'L25/RET', 'L25/SPF']
    assert facet_data.active_ids(entries) == ['L25/ACT', 'L25/SPF']


def _load(relative: str, name: str):
    path = REPO_ROOT / relative
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_ingest_index_takes_the_active_datasets_with_a_duckdb(tmp_path):
    tool = _load('bin/ingest/ant-ingest-index', 'ant_ingest_index_walk')
    assert [entry.db_id for entry in tool.active_entries(_store(tmp_path))] == ['L25/ACT']

"""Duplicate public column names in an obs view (GitLab #23).

A stored ``ant_cell_type`` next to ``obs_rename: {celltype: ant_cell_type}``
used to be served silently as ``ant_cell_type`` and ``ant_cell_type_1``.
"""
import logging

import duckdb
import pandas as pd
import pytest

import facet_lint
from anthive_db import AnnotationWriter, AnnotationWriterError, ObsViewClashError, build_obs_view_sql

API = {'obs_rename': {'celltype': 'ant_cell_type'}}
CELLS = [f'c{i}' for i in range(6)]


def _dataset(path):
    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE __cells (cell_id INTEGER PRIMARY KEY, cell_name VARCHAR)")
    con.execute("CREATE TABLE __obscat (cell_id INTEGER PRIMARY KEY, celltype VARCHAR)")
    for cell_id, name in enumerate(CELLS):
        con.execute("INSERT INTO __cells VALUES (?, ?)", [cell_id, name])
        con.execute("INSERT INTO __obscat VALUES (?, ?)", [cell_id, 'mg' if cell_id % 2 else 'astro'])
    con.execute(build_obs_view_sql('obscat', '__obscat', ['cell_id', 'celltype'], API))
    con.close()


def test_builder_refuses_or_warns_on_a_clash(caplog):
    columns = ['cell_id', 'celltype', 'ant_cell_type']
    with pytest.raises(ObsViewClashError, match='ant_cell_type'):
        build_obs_view_sql('obscat', '__obscat', columns, API, on_clash='raise')
    with pytest.raises(ObsViewClashError):
        build_obs_view_sql('obscat', '__obscat', columns, API, on_clash=['ANT_CELL_TYPE'])
    with caplog.at_level(logging.WARNING):
        build_obs_view_sql('obscat', '__obscat', columns, API, on_clash=['other_col'])
        build_obs_view_sql('obscat', '__obscat', columns, API)
    assert sum('ant_cell_type' in r.getMessage() for r in caplog.records) == 2
    # no clash, no warning
    build_obs_view_sql('obscat', '__obscat', ['cell_id', 'celltype'], API, on_clash='raise')


def test_annotation_writer_refuses_a_column_that_clashes_with_a_rename(tmp_path):
    path = tmp_path / 'ds.duckdb'
    _dataset(path)
    with pytest.raises(AnnotationWriterError, match='ant_cell_type'):     # what the tools catch
        with AnnotationWriter(path, annotator='t', run_id='r1') as writer:
            writer.api_config = API
            writer.add_categorical('ant_cell_type', pd.Series({name: 'x' for name in CELLS}))
            writer.commit()
    con = duckdb.connect(str(path), read_only=True)
    try:
        stored = [r[0] for r in con.execute("SELECT column_name FROM information_schema.columns "
                                            "WHERE table_name = '__obscat'").fetchall()]
        served = [r[0] for r in con.execute("SELECT column_name FROM information_schema.columns "
                                            "WHERE table_name = 'obscat'").fetchall()]
    finally:
        con.close()
    assert 'ant_cell_type' not in stored            # rolled back
    assert 'ant_cell_type_1' not in served


def test_lint_reports_the_clash():
    findings = facet_lint.lint_api_data(API, {'celltype': 'categorical', 'ant_cell_type': 'categorical'},
                                        lambda column: [])
    clash = [f for f in findings if f.rule == 'public_name_clash']
    assert len(clash) == 1 and clash[0].severity == facet_lint.ERROR
    hidden = dict(API, obs_hidden=['ant_cell_type'])
    assert not [f for f in facet_lint.lint_api_data(hidden, {'celltype': 'categorical',
                                                             'ant_cell_type': 'categorical'}, lambda c: [])
                if f.rule == 'public_name_clash']


# ── ant-convert and ant-serve refresh_views refuse a clash (GitLab #23) ─────

import ast  # noqa: E402
import importlib.machinery  # noqa: E402
import importlib.util  # noqa: E402
import types  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any, Dict, List, Optional  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent


def _convert_module():
    loader = importlib.machinery.SourceFileLoader('ant_convert_clash', str(REPO_ROOT / 'bin' / 'ingest' / 'ant-convert'))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _clashing_h5ad(folder: Path) -> Path:
    anndata = pytest.importorskip('anndata')
    import numpy as np
    import scipy.sparse as sparse

    rng = np.random.default_rng(0)
    matrix = sparse.csr_matrix(rng.poisson(1, (12, 4)).astype('float32'))
    obs = pd.DataFrame({'celltype': ['mg', 'astro'] * 6, 'ant_cell_type': ['x'] * 12},
                       index=[f'c{i}' for i in range(12)])
    adata = anndata.AnnData(X=matrix, obs=obs, var=pd.DataFrame(index=[f'g{i}' for i in range(4)]))
    adata.layers['counts'] = matrix.copy()
    adata.obsm['X_umap'] = rng.random((12, 2))
    adata.write_h5ad(folder / 't.h5ad')
    (folder / 't.md').write_text(
        "---\ntitle: t\nid: T\nversion: 0.1.0\nobscat_include: [celltype, ant_cell_type]\n"
        "layers_include: [X, counts]\nobsm_include: [X_umap]\n"
        "api:\n  obs_rename:\n    celltype: ant_cell_type\n---\n")
    return folder / 't.h5ad'


def test_ant_convert_refuses_a_clash_before_touching_the_served_file(tmp_path, monkeypatch):
    convert = _convert_module()
    h5ad = _clashing_h5ad(tmp_path)
    served = tmp_path / 't.duckdb'
    con = duckdb.connect(str(served))
    con.execute("CREATE TABLE marker AS SELECT 42 AS answer")
    con.close()
    before = served.read_bytes()
    monkeypatch.delenv('ANTHIVE_CONVERT_STAGING_DIR', raising=False)   # in place: the risky mode
    with pytest.raises(convert.ConversionError, match='ant_cell_type'):
        convert.convert_h5ad_to_duckdb(h5ad, convert.get_config())
    assert served.read_bytes() == before                    # served database untouched
    assert not (tmp_path / 't.duckdb.rebuilding').exists()


def test_ant_convert_builds_views_without_a_clash(tmp_path):
    convert = _convert_module()
    h5ad = _clashing_h5ad(tmp_path)
    md = tmp_path / 't.md'
    md.write_text(md.read_text().replace('obscat_include: [celltype, ant_cell_type]', 'obscat_include: [celltype]'))
    convert.convert_h5ad_to_duckdb(h5ad, convert.get_config())
    con = duckdb.connect(str(tmp_path / 't.duckdb'), read_only=True)
    try:
        served = [r[0] for r in con.execute("SELECT column_name FROM information_schema.columns "
                                            "WHERE table_name = 'obscat'").fetchall()]
    finally:
        con.close()
    assert 'ant_cell_type' in served and 'ant_cell_type_1' not in served


class _Pool:
    def __init__(self):
        self.calls = []

    def release(self, url, **_kwargs):
        self.calls.append('release')
        return {'ok': True}

    def restore(self, url):
        self.calls.append('restore')


def _refresh_views(tmp_path: Path, md_text: str):
    """ant-serve's refresh_views over a stub registry and pool, plus the dataset path."""
    from fastapi import HTTPException

    path = tmp_path / 'ds.duckdb'
    _dataset(path)
    md = tmp_path / 'ds.md'
    md.write_text(md_text)
    registry = types.SimpleNamespace(
        get_database_path=lambda db_id: f'file://{path}', _db_md_bases={'G/ds': md}, data_folder=tmp_path,
        _db_extra={}, metadata_cache={}, _load_database_metadata=lambda db_id, extra: {},
        _databases_list_cache=None, _source_info={})
    tree = ast.parse((REPO_ROOT / 'bin' / 'api' / 'ant-serve').read_text())
    body = [node for node in tree.body if getattr(node, 'name', None) in ('refresh_views', '_refuse_copied_dataset')]
    for node in body:
        node.decorator_list = []
    pool = _Pool()
    namespace: Dict[str, Any] = {
        'registry': registry, 'connection_pool': pool, 'HTTPException': HTTPException, 'Path': Path,
        'Dict': Dict, 'List': List, 'Optional': Optional, 'log': logging.getLogger('test-refresh-views'),
        'unknown_database_detail': lambda db_id: db_id}
    exec(compile(ast.Module(body=body, type_ignores=[]), 'ant-serve', 'exec'), namespace)
    return namespace['refresh_views'], path, pool, HTTPException


def _view_columns(path: Path) -> List[str]:
    con = duckdb.connect(str(path), read_only=True)
    try:
        return [r[0] for r in con.execute("SELECT column_name FROM information_schema.columns "
                                          "WHERE table_name = 'obscat' ORDER BY ordinal_position").fetchall()]
    finally:
        con.close()


def test_refresh_views_refuses_a_clash_and_keeps_the_old_views(tmp_path):
    md_text = "---\nid: ds\napi:\n  obs_rename:\n    celltype: ant_cell_type\n---\n"
    refresh_views, path, pool, http_exception = _refresh_views(tmp_path, md_text)
    con = duckdb.connect(str(path))       # a stored column under the rename's public name
    con.execute("ALTER TABLE __obscat ADD COLUMN ant_cell_type VARCHAR")
    con.close()
    before = _view_columns(path)
    with pytest.raises(http_exception) as raised:
        refresh_views('G/ds')
    assert raised.value.status_code == 409 and 'ant_cell_type' in raised.value.detail['message']
    assert _view_columns(path) == before and 'ant_cell_type_1' not in before
    assert pool.calls == ['release', 'restore']


def test_refresh_views_rebuilds_without_a_clash(tmp_path):
    md_text = "---\nid: ds\napi:\n  obs_rename:\n    celltype: cell_class\n---\n"
    refresh_views, path, pool, _ = _refresh_views(tmp_path, md_text)
    result = refresh_views('G/ds')
    assert result['rebuilt'] == ['obscat'] and 'cell_class' in _view_columns(path)

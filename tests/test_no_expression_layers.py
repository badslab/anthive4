"""A dataset without expression layers: ant-convert refuses it, ant-serve answers 409, never 500.

Found by the 2.53.0 scratch-site check: an ``.md`` without ``layers_include``
made ``ant convert`` print "(no layers to convert)" and exit 0; ant-serve then
served the dataset and every ``/databases/{id}/cells`` call with genes was a
500 ("Catalog Error: Table with name layer__X does not exist").
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / 'lib'))

from anthive_db import AnthiveDB, LayerUnavailableError, NoExpressionLayersError  # noqa: E402

N_CELLS = 24
GENES = ['APOE', 'TREM2', 'P2RY12', 'CST3']


def _convert_module():
    loader = importlib.machinery.SourceFileLoader('ant_convert_no_layers', str(REPO_ROOT / 'bin' / 'ingest' / 'ant-convert'))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _write_h5ad(path: Path) -> Path:
    anndata = pytest.importorskip('anndata')
    import scipy.sparse as sparse

    rng = np.random.default_rng(3)
    counts = rng.poisson(2, (N_CELLS, len(GENES))).astype('float32')
    obs = pd.DataFrame({'cell_type': pd.Categorical(['micro', 'astro'] * (N_CELLS // 2)),
                        'ant_group': pd.Categorical(['g0', 'g1', 'g2'] * (N_CELLS // 3)),
                        'n_counts': counts.sum(axis=1).astype('float64')},
                       index=[f'c{index:02d}' for index in range(N_CELLS)])
    adata = anndata.AnnData(X=sparse.csr_matrix(np.log1p(counts)), obs=obs, var=pd.DataFrame(index=GENES))
    adata.layers['counts'] = sparse.csr_matrix(counts)
    adata.obsm['X_umap'] = rng.random((N_CELLS, 2))
    adata.write_h5ad(path)
    return path


def _dataset(folder: Path, layers_line: str = '') -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    h5ad = _write_h5ad(folder / 'ds.h5ad')
    (folder / 'ds.md').write_text(
        "---\nid: DS\ntitle: no layers\nobscat_include: [cell_type, ant_group]\nobsnum_include: [n_counts]\n"
        f"obsm_include: [X_umap]\n{layers_line}---\n")
    return h5ad


@pytest.fixture
def convert(monkeypatch):
    monkeypatch.delenv('ANTHIVE_CONVERT_STAGING_DIR', raising=False)
    return _convert_module()


# ── ant-convert ───────────────────────────────────────────────────────────────

def test_convert_refuses_an_h5ad_with_expression_but_no_layers_include(tmp_path, convert):
    h5ad = _dataset(tmp_path / 'grp')
    with pytest.raises(convert.ConversionError, match='layers_include') as raised:
        convert.convert_h5ad_to_duckdb(h5ad, convert.get_config())
    message = str(raised.value)
    assert 'X, counts' in message and '--allow-no-layers' in message
    assert not h5ad.with_suffix('.duckdb').exists()
    assert not h5ad.with_suffix('.duckdb.rebuilding').exists()


def test_convert_refusal_leaves_the_served_database_alone(tmp_path, convert):
    h5ad = _dataset(tmp_path / 'grp')
    served = h5ad.with_suffix('.duckdb')
    connection = duckdb.connect(str(served))
    connection.execute("CREATE TABLE marker AS SELECT 42 AS answer")
    connection.close()
    before = served.read_bytes()
    with pytest.raises(convert.ConversionError):
        convert.convert_h5ad_to_duckdb(h5ad, convert.get_config())
    assert served.read_bytes() == before


def test_convert_empty_list_and_excluded_last_layer_are_refused_too(tmp_path, convert):
    h5ad = _dataset(tmp_path / 'grp', 'layers_include: []\n')
    with pytest.raises(convert.ConversionError, match='No expression layers'):
        convert.convert_h5ad_to_duckdb(h5ad, convert.get_config())
    md = h5ad.with_suffix('.md')
    md.write_text(md.read_text().replace('layers_include: []', 'layers_include: [X]'))
    with pytest.raises(convert.ConversionError, match='No expression layers'):
        convert.convert_h5ad_to_duckdb(h5ad, convert.get_config(), cli_exclude=['X'])


def test_convert_include_layer_on_the_command_line_is_enough(tmp_path, convert):
    h5ad = _dataset(tmp_path / 'grp')
    convert.convert_h5ad_to_duckdb(h5ad, convert.get_config(), cli_include=['X'])
    connection = duckdb.connect(str(h5ad.with_suffix('.duckdb')), read_only=True)
    try:
        assert 'X' in AnthiveDB(conn=connection, owns_conn=False)._get_layers()
    finally:
        connection.close()


def test_convert_cli_exits_non_zero_and_says_why(tmp_path, convert, monkeypatch, capsys):
    h5ad = _dataset(tmp_path / 'grp')
    monkeypatch.setattr(sys, 'argv', ['ant-convert', str(h5ad)])
    with pytest.raises(SystemExit) as raised:
        convert.main()
    assert raised.value.code == 1
    assert 'No expression layers to convert' in capsys.readouterr().err
    assert not h5ad.with_suffix('.duckdb').exists()


def test_convert_allow_no_layers_builds_an_obs_only_database_with_a_warning(tmp_path, convert, capsys):
    h5ad = _dataset(tmp_path / 'grp')
    convert.convert_h5ad_to_duckdb(h5ad, convert.get_config(), allow_no_layers=True)
    out = capsys.readouterr().out
    assert 'WARNING: layers_include is empty' in out and '(no layers to convert)' in out
    connection = duckdb.connect(str(h5ad.with_suffix('.duckdb')), read_only=True)
    try:
        assert AnthiveDB(conn=connection, owns_conn=False)._get_layers() == []
    finally:
        connection.close()


def test_matrix_keys_reads_names_only(tmp_path, convert):
    h5ad = _write_h5ad(tmp_path / 'm.h5ad')
    _adata, reader = convert.load_h5ad_for_convert(h5ad)
    try:
        assert reader.matrix_keys() == ['X', 'counts']
    finally:
        reader.close()


def test_h5ad_without_any_matrix_converts_with_a_warning(tmp_path, convert, capsys):
    convert.check_layers_to_convert({}, [], tmp_path / 'x.md', allow_no_layers=False)
    assert 'no X and no layers' in capsys.readouterr().out


# ── AnthiveDB ─────────────────────────────────────────────────────────────────

@pytest.fixture
def obs_only_db(tmp_path, convert):
    h5ad = _dataset(tmp_path / 'store' / 'Grp2026')
    convert.convert_h5ad_to_duckdb(h5ad, convert.get_config(), allow_no_layers=True)
    return h5ad.with_suffix('.duckdb')


def test_anthive_db_names_the_missing_expression(obs_only_db):
    connection = duckdb.connect(str(obs_only_db), read_only=True)
    try:
        database = AnthiveDB(db_path=obs_only_db, conn=connection, owns_conn=False)
        with pytest.raises(NoExpressionLayersError, match='no expression layers'):
            database.get_cell_table(genes=['APOE'])
        with pytest.raises(NoExpressionLayersError):
            database._layer_source_for_gene_filter('X')
        # obs-only questions still work
        table = database.get_cell_table(metadata_fields=['cell_type'])
        assert len(table) == N_CELLS
    finally:
        connection.close()


def test_anthive_db_unknown_layer_lists_the_known_ones(tmp_path, convert):
    h5ad = _dataset(tmp_path / 'grp', 'layers_include: [X, counts]\n')
    convert.convert_h5ad_to_duckdb(h5ad, convert.get_config())
    db_path = h5ad.with_suffix('.duckdb')
    connection = duckdb.connect(str(db_path), read_only=True)
    try:
        database = AnthiveDB(db_path=db_path, conn=connection, owns_conn=False)
        with pytest.raises(LayerUnavailableError, match=r"layer 'spliced' is not in this dataset \(available: X, counts\)") as raised:
            database.get_cell_table(genes=['APOE'], layer='spliced')
        assert not isinstance(raised.value, NoExpressionLayersError)
        assert database.get_cell_table(genes=['APOE'], layer='counts')['APOE'].sum() > 0
    finally:
        connection.close()


# ── ant-serve ─────────────────────────────────────────────────────────────────

def _load_ant_serve():
    for module in ('uvicorn', 'matplotlib', 'seaborn', 'fastapi', 'httpx'):
        pytest.importorskip(module)
    name = 'ant_serve_no_expression_layers'
    if name in sys.modules:
        return sys.modules[name]
    loader = importlib.machinery.SourceFileLoader(name, str(REPO_ROOT / 'bin' / 'api' / 'ant-serve'))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    loader.exec_module(module)
    return module


@pytest.fixture
def serve_client(obs_only_db, tmp_path, monkeypatch):
    monkeypatch.setenv('ANTHIVE_STATE_DIR', str(tmp_path / 'state'))
    monkeypatch.setenv('ANTHIVE_TMP_DIR', str(tmp_path / 'tmp'))
    monkeypatch.setenv('ANTHIVE_CATALOG_SCAN', 'local')
    serve = _load_ant_serve()
    from fastapi.testclient import TestClient
    store = tmp_path / 'store'
    pool = serve.ConnectionPool(threads=1, memory_limit='256MB', allowed_directories=[str(store)])
    monkeypatch.setattr(serve, 'connection_pool', pool)
    monkeypatch.setattr(serve, 'registry', serve.DatabaseRegistry(store, pool))
    db_id = next(iter(serve.registry.databases))
    client = TestClient(serve.app, headers={'Remote-User': 'tester'}, raise_server_exceptions=False)
    yield client, db_id
    pool.close_all()


@pytest.mark.parametrize('route,params', [
    ('cells', {'genes': 'APOE', 'metadata': 'cell_type'}),
    ('cells', {'genes': 'APOE', 'format': 'csv'}),
    ('gene_stats', {'genes': 'APOE'}),
    ('plot/violin', {'x': 'cell_type', 'y': 'APOE'}),
    ('plot/histogram', {'x': 'APOE'}),
    ('pseudobulk', {'group_by': 'cell_type', 'min_cells': 1}),
    ('gene-variance-by-facet', {'facet': 'ant_group', 'top': 2}),
])
def test_expression_routes_answer_409_not_500(serve_client, route, params):
    client, db_id = serve_client
    response = client.get(f'/databases/{db_id}/{route}', params=params)
    assert response.status_code == 409, response.text[:300]
    body = response.json()
    assert body['error'] == 'no_expression_layers'
    assert 'no expression layers' in body['detail']


def test_obs_routes_still_work_on_a_dataset_without_layers(serve_client):
    client, db_id = serve_client
    response = client.get(f'/databases/{db_id}/cells', params={'metadata': 'cell_type'})
    assert response.status_code == 200, response.text[:300]
    info = client.get(f'/databases/{db_id}/info')
    assert info.status_code == 200 and not info.json().get('layers')


def test_unknown_layer_is_a_400_on_a_dataset_with_layers(tmp_path, convert, monkeypatch):
    h5ad = _dataset(tmp_path / 'store2' / 'Grp2026', 'layers_include: [X, counts]\n')
    convert.convert_h5ad_to_duckdb(h5ad, convert.get_config())
    monkeypatch.setenv('ANTHIVE_STATE_DIR', str(tmp_path / 'state'))
    monkeypatch.setenv('ANTHIVE_TMP_DIR', str(tmp_path / 'tmp'))
    monkeypatch.setenv('ANTHIVE_CATALOG_SCAN', 'local')
    serve = _load_ant_serve()
    from fastapi.testclient import TestClient
    store = tmp_path / 'store2'
    pool = serve.ConnectionPool(threads=1, memory_limit='256MB', allowed_directories=[str(store)])
    monkeypatch.setattr(serve, 'connection_pool', pool)
    monkeypatch.setattr(serve, 'registry', serve.DatabaseRegistry(store, pool))
    db_id = next(iter(serve.registry.databases))
    client = TestClient(serve.app, headers={'Remote-User': 'tester'}, raise_server_exceptions=False)
    try:
        response = client.get(f'/databases/{db_id}/cells', params={'genes': 'APOE', 'layer': 'spliced'})
        assert response.status_code == 400, response.text[:300]
        assert response.json()['error'] == 'unknown_layer'
        assert "layer 'spliced' is not in this dataset" in response.json()['detail']
        assert client.get(f'/databases/{db_id}/cells', params={'genes': 'APOE', 'layer': 'counts'}).status_code == 200
    finally:
        pool.close_all()

"""ant-convert reads expression matrices from disk chunk by chunk (LayerReader).

The on-disk route must melt exactly the rows the old in-memory route melted:
CSR, CSC and dense matrices, float and integer dtypes, explicit zeros
dropped, a chunk size that does not divide the cell count, a missing layer
skipped. And it must not load a CSR matrix whole.
"""
import importlib.machinery
import importlib.util
import sys
from pathlib import Path

import anndata
import duckdb
import numpy as np
import pytest
import scipy.sparse

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load(relative: str, name: str):
    path = REPO_ROOT / relative
    spec = importlib.util.spec_from_loader(name, importlib.machinery.SourceFileLoader(name, str(path)))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


convert = _load('bin/ingest/ant-convert', 'ant_convert')

LAYERS = ['X', 'counts', 'dense', 'csc', 'absent']


def _write_h5ad(path: Path) -> anndata.AnnData:
    rng = np.random.default_rng(7)
    n_cells, n_genes = 53, 17
    x_matrix = scipy.sparse.random(n_cells, n_genes, density=0.3, format='csr',
                                   dtype=np.float32, random_state=rng)
    x_matrix.data[::5] = 0.0     # explicit zeros the melt must drop
    counts = scipy.sparse.random(n_cells, n_genes, density=0.3, format='csr',
                                 random_state=rng)
    counts.data = np.ceil(counts.data * 20).astype(np.int32)
    counts = counts.astype(np.int32)
    adata = anndata.AnnData(X=x_matrix,
                            layers={'counts': counts,
                                    'dense': x_matrix.toarray() * 2,
                                    'csc': scipy.sparse.csc_matrix(x_matrix * 3)})
    adata.obs_names = [f'cell{i}' for i in range(n_cells)]
    adata.var_names = [f'gene{j}' for j in range(n_genes)]
    adata.obs['group'] = (['a', 'b'] * n_cells)[:n_cells]
    adata.obs['group'] = adata.obs['group'].astype('category')
    adata.obsm['X_umap'] = rng.normal(size=(n_cells, 2))
    adata.write_h5ad(path)
    return adata


def _melt(tmp_path: Path, h5ad_path: Path, adata, layer_reader, tag: str) -> dict:
    """Run convert_layers and return {layer: sorted (cell, gene, value) rows}."""
    work = tmp_path / tag
    work.mkdir()
    target = work / h5ad_path.name
    target.hardlink_to(h5ad_path)
    conn = duckdb.connect(str(work / 'build.duckdb'))
    try:
        convert.initialize_database(conn)
        convert.create_cell_index(conn, adata)
        convert.create_gene_index(conn, adata)
        metadata = {'layers_include': LAYERS, 'layer_description': {}}
        convert.convert_layers(conn, adata, metadata, {'melt_chunk_size': 10}, target, layer_reader)
        rows = {}
        for layer in LAYERS[:-1]:
            parquet = work / f'{target.stem}.layer.{layer}.by_cell.parquet'
            rows[layer] = conn.execute(
                f"SELECT cell_id, gene_id, value FROM read_parquet('{parquet}') "
                f"ORDER BY cell_id, gene_id").fetchall()
            types = conn.execute(f"DESCRIBE SELECT value FROM read_parquet('{parquet}')").fetchall()
            rows[layer + ':type'] = types[0][1]
        return rows
    finally:
        conn.close()


def test_disk_route_melts_what_memory_route_melts(tmp_path):
    h5ad_path = tmp_path / 'source.h5ad'
    _write_h5ad(h5ad_path)

    in_memory = anndata.read_h5ad(h5ad_path)
    old_rows = _melt(tmp_path, h5ad_path, in_memory, None, 'memory')

    lazy_adata, reader = convert.load_h5ad_for_convert(h5ad_path)
    try:
        assert lazy_adata.X is None and len(lazy_adata.layers) == 0
        assert lazy_adata.n_obs == in_memory.n_obs and lazy_adata.n_vars == in_memory.n_vars
        assert list(lazy_adata.obs_names) == list(in_memory.obs_names)
        assert list(lazy_adata.var_names) == list(in_memory.var_names)
        assert lazy_adata.obs['group'].dtype == in_memory.obs['group'].dtype
        np.testing.assert_array_equal(lazy_adata.obsm['X_umap'], in_memory.obsm['X_umap'])
        new_rows = _melt(tmp_path, h5ad_path, lazy_adata, reader, 'disk')
    finally:
        reader.close()

    assert new_rows == old_rows
    assert old_rows['counts:type'] == 'BIGINT' and old_rows['X:type'] == 'FLOAT'
    expected_x = scipy.sparse.coo_matrix(in_memory.X)
    assert len(new_rows['X']) == int((expected_x.data != 0).sum())


def test_csr_layers_stay_on_disk(tmp_path):
    h5ad_path = tmp_path / 'source.h5ad'
    _write_h5ad(h5ad_path)
    _adata, reader = convert.load_h5ad_for_convert(h5ad_path)
    try:
        assert not scipy.sparse.issparse(reader.get('X'))        # an on-disk dataset
        assert not scipy.sparse.issparse(reader.get('counts'))
        assert scipy.sparse.issparse(reader.get('X')[0:5, :])    # a chunk is in memory
        assert not isinstance(reader.get('dense'), np.ndarray)   # h5py dataset
        assert scipy.sparse.issparse(reader.get('csc'))          # CSC: loaded whole, as before
        assert reader.get('absent') is None
    finally:
        reader.close()


def test_file_without_anndata_encoding_falls_back_to_full_load(tmp_path, monkeypatch):
    h5ad_path = tmp_path / 'source.h5ad'
    _write_h5ad(h5ad_path)
    import h5py
    with h5py.File(h5ad_path, 'r+') as handle:
        del handle.attrs['encoding-type']
        del handle.attrs['encoding-version']
    calls = []
    monkeypatch.setattr(convert, 'load_h5ad', lambda path: calls.append(path) or anndata.read_h5ad(path))
    adata, reader = convert.load_h5ad_for_convert(h5ad_path)
    assert calls == [h5ad_path]
    assert reader.h5_file is None and reader.get('X') is adata.X


@pytest.mark.parametrize('bad', ['missing.h5ad', 'not_hdf5.h5ad'])
def test_unreadable_file_is_an_h5ad_error(tmp_path, bad):
    path = tmp_path / bad
    if bad == 'not_hdf5.h5ad':
        path.write_text('plain text')
    with pytest.raises(convert.H5ADError):
        convert.load_h5ad_for_convert(path)

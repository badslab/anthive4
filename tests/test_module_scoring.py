"""Subset module scores (``lib/module_scoring.py``, GitLab #11).

The control-gene bins of a cell subset must use scanpy ``score_genes``' gene mean: the mean over ALL scored cells
(zeros included), not over the cells that express the gene. Reference: the dense numpy mean of the subset, which is
scanpy's ``obs_avg`` (``_sparse_nanmean(X, axis=0)`` without NaN), and an ``NTILE(25)`` cut ordered by
(mean, gene_id).
"""
from __future__ import annotations

from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
import pytest

from anthive_db import AnthiveDB
import module_scoring

N_CELLS, N_GENES = 60, 200


def _dense() -> np.ndarray:
    rng = np.random.default_rng(5)
    values = np.where(rng.random((N_CELLS, N_GENES)) < 0.4, np.round(rng.gamma(2.0, 0.6, (N_CELLS, N_GENES)), 3), 0.0)
    values[:, 0] = 0.0
    values[0, 0] = 9.0          # detected in one cell only, at a high value: a low-mean gene
    return values


@pytest.fixture()
def dataset(tmp_path: Path):
    dense = _dense()
    path = tmp_path / 'ds.duckdb'
    conn = duckdb.connect(str(path))
    conn.register('t_cells', pd.DataFrame({'cell_id': range(N_CELLS), 'cell_name': [f'c{i}' for i in range(N_CELLS)]}))
    conn.execute('CREATE TABLE __cells AS SELECT * FROM t_cells')
    conn.register('t_genes', pd.DataFrame({'gene_id': range(N_GENES), 'gene_name': [f'G{j}' for j in range(N_GENES)]}))
    conn.execute('CREATE TABLE __genes AS SELECT * FROM t_genes')
    cells, genes = np.nonzero(dense)
    conn.register('t_layer', pd.DataFrame({'cell_id': cells, 'gene_id': genes, 'value': dense[cells, genes]}))
    conn.execute('CREATE TABLE "__layer__X" AS SELECT * FROM t_layer')
    conn.close()
    with AnthiveDB(str(path)) as db:
        yield db, dense


def test_subset_bins_use_the_mean_over_all_scored_cells(dataset):
    db, dense = dataset
    subset = np.arange(0, 30)
    bins_table, _ = module_scoring.subset_tables(db, subset, db._layer_source_for_gene_filter('X'))
    bins = db._conn.execute(f'SELECT gene_id, mean_expr, expr_bin FROM {bins_table} ORDER BY gene_id').fetchdf()
    expected_mean = dense[subset].mean(axis=0)
    assert bins['mean_expr'].to_numpy() == pytest.approx(expected_mean, abs=1e-12)
    order = np.lexsort((np.arange(N_GENES), expected_mean))
    expected_bin = np.empty(N_GENES, dtype=int)
    expected_bin[order] = np.arange(N_GENES) // (N_GENES // module_scoring.N_BINS) + 1
    assert bins['expr_bin'].tolist() == expected_bin.tolist()
    assert bins.loc[0, 'expr_bin'] <= 5   # 9.0 in one of 30 cells: mean 0.3; the expressing-cells mean (9.0) gave bin 25


def test_subset_score_is_module_mean_minus_control_mean(dataset):
    db, dense = dataset
    subset = np.arange(10, 50)
    module = ['G3', 'G40', 'G77', 'G150']
    scores, meta = module_scoring.score_module_on_cells(db, module, subset, n_control=5, seed=1)
    assert meta['genes_found'] == module and scores['cell_name'].tolist() == [f'c{i}' for i in subset]
    bins_table, _ = module_scoring.subset_tables(db, subset, db._layer_source_for_gene_filter('X'))
    controls = db._conn.execute(f"""
        SELECT gene_id FROM (
            SELECT gene_id, ROW_NUMBER() OVER (PARTITION BY expr_bin
                   ORDER BY md5(CAST(gene_id AS VARCHAR) || '1')) AS rn
            FROM {bins_table}
            WHERE expr_bin IN (SELECT expr_bin FROM {bins_table} WHERE gene_id IN (3, 40, 77, 150))
              AND gene_id NOT IN (3, 40, 77, 150)) WHERE rn <= 5""").fetchdf()['gene_id'].to_numpy()
    assert meta['n_control_genes'] == len(controls)
    expected = dense[subset][:, [3, 40, 77, 150]].mean(axis=1) - dense[subset][:, controls].mean(axis=1)
    assert scores['module_score'].to_numpy() == pytest.approx(expected, abs=1e-9)


def test_subset_of_every_cell_reproduces_whole_dataset_bins(dataset):
    """All cells as a subset gives the bins ant-duckdb-check stores for a Parquet dataset (SUM / n_cells)."""
    db, dense = dataset
    bins_table, _ = module_scoring.subset_tables(db, np.arange(N_CELLS), db._layer_source_for_gene_filter('X'))
    means = db._conn.execute(f'SELECT mean_expr FROM {bins_table} ORDER BY gene_id').fetchdf()['mean_expr']
    assert means.to_numpy() == pytest.approx(dense.mean(axis=0), abs=1e-12)


def test_empty_subset_and_unknown_genes_are_refused(dataset):
    db, _ = dataset
    with pytest.raises(ValueError):
        module_scoring.score_module_on_cells(db, ['G1'], [])
    with pytest.raises(ValueError):
        module_scoring.score_module_on_cells(db, ['NOPE'], [1, 2])

"""scanpy ``score_genes``-style module scores of a cell subset, computed in DuckDB.

``ant-score-ext`` scores a module whose ``celltypes`` scope is a cell type group on the cells of that group only, and
scanpy ``score_genes`` takes its expression bins from the cells it scores. The bins of such a subset are built here.

Bin definition (scanpy, and the stored ``__gene_bins`` of a Parquet-backed dataset): the mean expression of a gene is
the sum of its values over the scored cells divided by the number of scored cells, so cells that do not express the
gene count as zeros. Genes are then cut into ``N_BINS`` (25) ``NTILE`` bins of that mean, ties broken by ``gene_id``.

``AnthiveDB._scored_cell_tables`` (``lib/anthive_db.py``) used ``AVG(value)`` over the sparse layer, the mean over the
cells that express the gene only. That put rarely detected genes with a few high values in the top bins, so the
control genes of a scoped module were matched on the wrong expression and scoped and all-cells modules of one
sidecar were on different scales (GitLab #11). Until that method is changed, ``ant-score-ext`` scores subsets with
``score_module_on_cells`` below; its control selection and score are the same SQL as ``AnthiveDB.score_module``.

Input: an open ``AnthiveDB`` (read-only is enough; TEMP tables only). Output: ``(scores_df, meta)`` as
``AnthiveDB.score_module``.
"""
from __future__ import annotations

import hashlib
from typing import Any, Dict, List, Sequence, Tuple

import numpy as np
import pandas as pd

#: Number of expression bins (scanpy ``score_genes`` default ``n_bins=25``).
N_BINS = 25


def subset_gene_bins_sql(layer_source: str, cells_table: str, bins_table: str, n_bins: int = N_BINS) -> str:
    """SQL that creates ``bins_table`` (gene_id, mean_expr, expr_bin) from the cells listed in ``cells_table``.

    Args:
        layer_source: ``FROM`` expression yielding (cell_id, gene_id, value) of the sparse layer.
        cells_table: Table with one ``cell_id`` column (the scored cells).
        bins_table: Name of the TEMP table to create.
        n_bins: Number of ``NTILE`` bins.
    """
    return f"""
        CREATE OR REPLACE TEMP TABLE {bins_table} AS
        WITH n_scored AS (SELECT COUNT(*)::DOUBLE AS n FROM {cells_table}),
        gene_means AS (
            SELECT g.gene_id, COALESCE(SUM(l.value), 0.0) / (SELECT n FROM n_scored) AS mean_expr
            FROM __genes g
            LEFT JOIN (
                SELECT v.gene_id, v.value FROM {layer_source} v
                JOIN {cells_table} sc ON v.cell_id = sc.cell_id
            ) l USING (gene_id)
            GROUP BY g.gene_id
        )
        SELECT gene_id, mean_expr,
               NTILE({int(n_bins)}) OVER (ORDER BY mean_expr, gene_id) AS expr_bin
        FROM gene_means
    """


def subset_tables(db: Any, cell_ids: Sequence[int], layer_source: str) -> Tuple[str, str]:
    """TEMP tables for scoring a cell subset: (bins table, cells source SQL), cached per connection and subset."""
    ids = np.unique(np.asarray(cell_ids, dtype='int64'))
    conn = db._conn
    digest = hashlib.sha1(ids.tobytes() + layer_source.encode()).hexdigest()[:16]
    # Bound to the connection object, not id(conn): TEMP tables die with the connection, and a reconnected
    # AnthiveDB can get a new connection at the freed object's address (AnthiveDB.close() also drops this).
    owner, cache = db.__dict__.get('_module_scoring_subsets') or (None, {})
    if owner is not conn:
        cache = {}
        db.__dict__['_module_scoring_subsets'] = (conn, cache)
    key = digest
    if key not in cache:
        cells_table, bins_table = f'__ms_cells_{digest}', f'__ms_bins_{digest}'
        conn.register(f'{cells_table}_df', pd.DataFrame({'cell_id': ids}))
        conn.execute(f'CREATE OR REPLACE TEMP TABLE {cells_table} AS SELECT * FROM {cells_table}_df')
        conn.unregister(f'{cells_table}_df')
        conn.execute(subset_gene_bins_sql(layer_source, cells_table, bins_table))
        cache[key] = (bins_table, f'(SELECT c.cell_id, c.cell_name FROM __cells c JOIN {cells_table} s '
                                  f'ON c.cell_id = s.cell_id)')
    return cache[key]


def score_module_on_cells(db: Any, module_genes: List[str], cell_ids: Sequence[int], layer: str = 'X',
                          n_control: int = 100, seed: int = 42) -> Tuple[pd.DataFrame, Dict[str, Any]]:
    """Per-cell module score of the cells ``cell_ids`` with bins built from those cells.

    score = mean over the module genes minus mean over the control genes; the control genes are up to ``n_control``
    genes per expression bin of a module gene (module genes excluded), picked in ``md5(gene_id || seed)`` order, as
    ``AnthiveDB.score_module``.

    Args:
        db: Open ``AnthiveDB``.
        module_genes: Gene symbols of the module.
        cell_ids: ``__cells.cell_id`` of the scored cells (non-empty).
        layer: Log-normalised expression layer.
        n_control: Control genes per bin.
        seed: Seed of the control-gene order.

    Returns:
        ``(scores_df[cell_name, module_score], meta)`` with ``genes_found``, ``genes_missing``, ``n_control_genes``
        and ``gene_resolution``.

    Raises:
        ValueError: No cell, or no module gene resolved.
    """
    if len(cell_ids) == 0:
        raise ValueError('cell_ids is empty: no cell to score')
    found_map, resolution = db._resolve_symbols_to_gene_ids(module_genes)
    genes_found = [g for g in module_genes if g in found_map]
    genes_missing = [g for g in module_genes if g not in found_map]
    if not genes_found:
        raise ValueError(f'None of the module genes found in database: {module_genes}')
    gene_id_list = ', '.join(str(int(found_map[g])) for g in genes_found)
    layer_source = db._layer_source_for_gene_filter(layer)
    bins_table, cells_source = subset_tables(db, cell_ids, layer_source)
    seed = int(seed)
    n_control = int(n_control)
    control_sql = f"""
        SELECT gene_id FROM (
            SELECT gb.gene_id,
                   ROW_NUMBER() OVER (
                       PARTITION BY gb.expr_bin
                       ORDER BY md5(CAST(gb.gene_id AS VARCHAR) || CAST({seed} AS VARCHAR))
                   ) AS rn
            FROM {bins_table} gb
            WHERE gb.expr_bin IN (SELECT DISTINCT expr_bin FROM {bins_table} WHERE gene_id IN ({gene_id_list}))
              AND gb.gene_id NOT IN ({gene_id_list})
        ) WHERE rn <= {n_control}
    """
    conn = db._conn
    n_control_genes = conn.execute(f'SELECT COUNT(*) FROM ({control_sql})').fetchone()[0]
    scores_df = conn.execute(f"""
        WITH control AS ({control_sql}),
        n_control_total AS (SELECT COUNT(*) AS n FROM control),
        module_avg AS (
            -- SUM / n_genes (not AVG): sparse storage omits zeros
            SELECT cell_id, SUM(value) / {len(genes_found)}.0 AS m
            FROM {layer_source} WHERE gene_id IN ({gene_id_list}) GROUP BY cell_id
        ),
        control_avg AS (
            SELECT cell_id, SUM(value) / (SELECT n FROM n_control_total)::DOUBLE AS c
            FROM {layer_source} WHERE gene_id IN (SELECT gene_id FROM control) GROUP BY cell_id
        )
        SELECT cl.cell_name, COALESCE(ma.m, 0.0) - COALESCE(ca.c, 0.0) AS module_score
        FROM {cells_source} cl
        LEFT JOIN module_avg ma ON cl.cell_id = ma.cell_id
        LEFT JOIN control_avg ca ON cl.cell_id = ca.cell_id
        ORDER BY cl.cell_id
    """).fetchdf()
    meta = {'genes_found': genes_found, 'genes_missing': genes_missing,
            'n_control_genes': int(n_control_genes), 'gene_resolution': resolution}
    return scores_df, meta

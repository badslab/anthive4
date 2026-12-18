"""Module (gene set) inputs shared by the facet module tests and donor variability (GitLab #101).

What it holds
-------------
The part of ``bin/annot/ant-facet-test-modules`` that ``ant-donor-variability``
also uses, so that tool no longer loads the modules script (and through it
``ant-facet-test``):

* constants of the module variants (``METHOD_A`` cell_mean, ``METHOD_B``
  pseudobulk, ``DEFAULT_SOURCES``, ``GENE_LIST_SOURCE``, ``N_BINS``,
  ``CTRL_SIZE``, ``MIN_MODULE_GENES``) and ``ModuleKey``;
* the modules of a scores sidecar (``sidecar_modules``), their gene lists in
  a dataset (``load_module_genes``, ``enough_module_genes``), the cell type
  scope rule per stratum (``module_in_stratum``), scanpy-style expression
  matched control genes (``control_gene_indices``), the per-unit seed
  (``unit_seed``) and the configured genesetstore (``default_geneset_store``).

The code was moved unchanged; ``ant-facet-test-modules`` imports every name
back. Inputs: a scores sidecar, the genesetstore registry, gene symbol tables.
Outputs: none.
"""
from __future__ import annotations

import subprocess
import zlib
from pathlib import Path
from typing import Any, Dict, Iterable, List, Sequence, Tuple

import duckdb
import numpy as np
import pandas as pd

import facet_rules
from celltype_scope import module_scope
from facet_data import SEED
from geneset import GenesetRegistry

#: Repository root (``lib/..``): the configured genesetstore path is relative to it.
REPO_ROOT = Path(__file__).resolve().parent.parent


N_BINS = 25                         # scanpy score_genes defaults, as ant-score


CTRL_SIZE = facet_rules.CTRL_SIZE


MIN_MODULE_GENES = facet_rules.MIN_MODULE_GENES   # both variants, ant-score and ant-score-ext


DEFAULT_SOURCES = ('geneset', 'ucell')


GENE_LIST_SOURCE = 'gene_list'      # source label of variant B (independent of the sidecar source)


METHOD_A = 'cell_mean'


METHOD_B = 'pseudobulk'


ModuleKey = Tuple[str, str, str]    # (source, catalog, module)


def unit_seed(*parts: Any) -> List[int]:
    """Deterministic numpy seed sequence from the base seed and a textual unit key."""
    return [SEED, zlib.crc32('|'.join(str(p) for p in parts).encode())]


def control_gene_indices(gene_average: np.ndarray, module_genes: np.ndarray, n_bins: int,
                         ctrl_size: int, rng: np.random.Generator) -> np.ndarray:
    """Expression-matched control genes, scanpy ``score_genes`` logic.

    Genes are cut into bins of equal rank size of their average expression
    (``rank(method='min') // round(n_genes / (n_bins - 1))``). For every module
    gene, ``ctrl_size`` genes are drawn without replacement from its bin
    (module genes excluded; the whole bin when it holds fewer), and the union
    is the control set.
    """
    n_items = max(int(np.round(len(gene_average) / (n_bins - 1))), 1)
    bins = (pd.Series(gene_average).rank(method='min').to_numpy() // n_items).astype(int)
    is_module = np.zeros(len(gene_average), dtype=bool)
    is_module[module_genes] = True
    chosen: List[np.ndarray] = []
    for gene in module_genes:
        candidates = np.flatnonzero((bins == bins[gene]) & ~is_module)
        if len(candidates) > ctrl_size:
            candidates = rng.choice(candidates, size=ctrl_size, replace=False)
        chosen.append(candidates)
    return np.unique(np.concatenate(chosen)) if chosen else np.array([], dtype=int)


def sidecar_modules(sidecar: Path, sources: Sequence[str]) -> pd.DataFrame:
    """Distinct (source, catalog, module) of the scores sidecar."""
    conn = duckdb.connect(':memory:')
    try:
        return conn.execute(
            'SELECT DISTINCT source, catalog, module FROM read_parquet(?) WHERE source IN '
            f'({",".join("?" for _ in sources)}) ORDER BY 1, 2, 3', [str(sidecar), *sources]).df()
    finally:
        conn.close()


def load_module_genes(registry: GenesetRegistry, modules: pd.DataFrame, symbols: pd.DataFrame
                      ) -> Tuple[Dict[ModuleKey, np.ndarray], Dict[Tuple[str, str], Dict[str, int]]]:
    """Gene-column indices (position in the sorted gene_id list) of every distinct
    (catalog, module) of the sidecar (a module scored by several sources counts once; its
    key carries the source label ``gene_list``).

    Genes are matched exactly on the symbol, then on the stored gene name.
    Modules without a ``.grp`` gene list or with fewer than MIN_MODULE_GENES
    genes in the dataset are left out. Returns (indices, gene counts per module).
    """
    lookup: Dict[str, int] = {}
    for column in ('gene_name', 'symbol'):               # symbol wins on conflicts
        for position, name in enumerate(symbols[column].astype(str).to_numpy()):
            lookup[name] = position
    indices: Dict[ModuleKey, np.ndarray] = {}
    counts: Dict[Tuple[str, str], Dict[str, int]] = {}
    for catalog, module in sorted(set(zip(modules['catalog'], modules['module']))):
        geneset = registry.genesets.get(f'{catalog}/{module}')
        if geneset is None or geneset.format != 'grp':
            continue
        requested = sorted(set(geneset.genes))
        found = sorted({lookup[g] for g in requested if g in lookup})
        counts[(catalog, module)] = {'requested': len(requested), 'found': len(found)}
        if len(found) >= MIN_MODULE_GENES:
            indices[(GENE_LIST_SOURCE, catalog, module)] = np.array(found, dtype=int)
    return indices, counts


def enough_module_genes(columns: Iterable[ModuleKey], gene_counts: Dict[Tuple[str, str], Dict[str, int]]
                        ) -> np.ndarray:
    """Mask over variant A columns: False for a module with fewer than MIN_MODULE_GENES genes in the dataset.

    ``gene_counts`` comes from ``load_module_genes`` (``.grp`` modules of the registry). A module without a count
    (not in the registry, or a ranked ``.rnk`` list) is kept, as before. Variant A had no gene-count rule, so 1 and 2
    gene scores entered the module BH families (GitLab #25).
    """
    return np.array([gene_counts.get((catalog, module), {}).get('found', MIN_MODULE_GENES) >= MIN_MODULE_GENES
                     for _source, catalog, module in columns], dtype=bool)


def module_in_stratum(registry: GenesetRegistry, catalog: str, module: str, stratum_label: str) -> bool:
    """Whether a module is tested in a stratum (cell type scope rule of the module docstring).

    A module the registry does not know (no ``.grp`` in the store) has no declared scope and is
    tested everywhere; a ``role: markers`` module is never tested.
    """
    geneset = registry.genesets.get(f'{catalog}/{module}')
    if geneset is None:
        return True
    scope = module_scope(geneset)
    return (not scope.is_markers) and scope.matches_label(stratum_label)


def default_geneset_store() -> Path:
    from config import get_config  # type: ignore
    value = get_config().get('geneset_store') or 'data/genesetstore'
    candidate = (REPO_ROOT / value).resolve()
    if candidate.exists():
        return candidate
    lib_dir = REPO_ROOT / 'lib'
    try:   # git worktree: the data folders live in the main checkout
        main_checkout = Path(subprocess.run(
            ['git', '-C', str(lib_dir), 'rev-parse', '--git-common-dir'],
            capture_output=True, text=True, check=True).stdout.strip())
        return ((lib_dir / main_checkout).resolve().parent / value).resolve()
    except Exception:
        return candidate

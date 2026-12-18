"""Dataset access and design planning shared by the facet test tools (GitLab #101).

What it holds
-------------
The part of ``bin/annot/ant-facet-test`` that ``ant-facet-test-modules``,
``ant-score-fleet`` and ``ant-donor-variability`` also use, so none of them
loads a sibling script any more:

* facet constants (``FACETS``, ``CONTRAST``, ``NUMERIC_FACETS``, column names,
  the base ``SEED``) and value normalisation (sex, disease, APOE, App NL-G-F);
* eligibility and scope of a dataset (``dataset_eligibility``,
  ``dataset_scope``, ``facets_for_scope``, ``counts_layer_for``);
* dataset access through the obs views of the current ``.md``
  (``open_dataset``, ``view_columns``, ``cell_table``, ``gene_symbols``,
  ``pseudobulk``);
* the replicate table, strata and batch column (``build_donor_table``,
  ``choose_strata``, ``find_batch_column``);
* the design of one unit (``plan_job``, ``split_by_design``,
  ``app_nlgf_design_from_md``, ``composition_test``);
* small helpers (``md_file_sha256``, ``git_head``, ``wait_for_load``,
  ``default_store_root``, ``_json_default``).

The code was moved unchanged; ``ant-facet-test`` imports every name back, so
its outputs, CLI and attribute names are the same as before. Thresholds live
in ``facet_rules.py``.

Inputs: a store entry (``h5adstore.H5adEntry``), its ``.md`` and duckdb (read
only). Outputs: none; pure functions and read-only DuckDB queries.
"""
from __future__ import annotations

import hashlib
import math
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import duckdb
import numpy as np
import pandas as pd

from facet_rules import (AGE_UNIT_YEARS, MIN_COVARIATE_COVERAGE, MIN_DONORS_FOR_AGE_PMI, MIN_RESIDUAL_DF, N_LT5_THRESHOLD,
                         NUMERIC_MIN_DISTINCT, NUMERIC_MIN_DONORS_FOR_P)
import facet_rules
import facet_scopes
from anthive_db import build_obs_view_sql
from h5adstore import H5adEntry, iter_catalog_entries
from celltype_groups import UNMAPPED, group_of


SEED = 20261004


# Parameters (all recorded in the run manifest).
# All thresholds (MIN_CELLS_PER_SAMPLE, MIN_DONORS_PER_LEVEL, NUMERIC_MIN_REPLICATES, NUMERIC_MIN_DISTINCT,
# MIN_RESIDUAL_DF, MIN_DONORS_FOR_AGE_PMI, the small-sample flag, the tau values, ...) come from lib/facet_rules.py
# (shared with `ant ingest-check`).
COMPOSITION_ALPHA = facet_rules.COMPOSITION_ALPHA


MAX_STRATUM_LEVELS = 40            # per-cell stratifier sanity cap


GROUP_POOL_SOURCE = 'group_pool'   # derived stratum: all labels of one cell type group pooled


FACETS = ('sex', 'graft_sex', 'host_sex', 'disease', 'apoe4_carrier', 'apoe4_dose', 'braak', 'braak_threshold', 'age', 'age_adjusted', 'app_nlgf')


#: Sensitivity facets run next to a main facet (same registry entry, own replication family).
SENSITIVITY_FACETS = ('age_adjusted', 'braak_threshold', 'apoe4_dose')


FACET_COLUMN = {
    'sex': 'ant_sex', 'graft_sex': 'ant_sex', 'host_sex': 'ant_host_sex', 'disease': 'ant_disease',
    'apoe4_carrier': 'ant_apoe4_carrier', 'braak': 'ant_braak', 'age': 'ant_age',
    'app_nlgf': 'ant_app_nlgf', 'age_adjusted': 'ant_age', 'braak_threshold': 'ant_braak', 'apoe4_dose': 'ant_apoe',
}


#: Braak stage at or above which a donor is "high" in the threshold sensitivity contrast (high: III or more).
BRAAK_HIGH_FROM = facet_rules.BRAAK_HIGH_FROM


#: Facets modelled as a numeric trend (one slope) rather than a two-group contrast. ``age_adjusted`` is the age
#: trend with the pathology (Braak, else the 2x2 disease) in the model, run next to ``age`` (v3b).
NUMERIC_FACETS = ('braak', 'age', 'age_adjusted', 'apoe4_dose')


#: Numeric facets whose value is a number of years, modelled per decade.
AGE_FACETS = ('age', 'age_adjusted')


#: Columns that carry the APOE e4 carrier status, current name first; the old
#: name (``ant_apoe_carrier``) only exists on views not rebuilt since the rename.
APOE4_CARRIER_COLUMNS = ('ant_apoe4_carrier', 'ant_apoe_carrier')


CONTRAST = {
    'sex': ('f', 'm'),                 # (reference, tested)
    'graft_sex': ('f', 'm'),
    'host_sex': ('f', 'm'),
    'disease': ('control', 'AD'),
    'apoe4_carrier': ('noncarrier', 'e4_carrier'),
    'app_nlgf': ('control', 'nlgf'),
    'braak': (None, None),
    'age': (None, None),
    'age_adjusted': (None, None),
    'apoe4_dose': (None, None),
    'braak_threshold': ('low', 'high'),
}


#: ``contrast`` label of a numeric facet in the result files.
NUMERIC_CONTRAST = {'braak': 'braak_per_unit', 'age': 'age_per_decade',
                    'age_adjusted': 'age_per_decade_pathology_adjusted', 'apoe4_dose': 'apoe4_dose_per_allele'}


# Datasets whose .h5ad.mus lacks `organism` but which are human by their own
# group description (Wachter2024): lib/facet_scopes.ASSUME_HUMAN_DB_IDS.
ASSUME_HUMAN_DB_IDS = facet_scopes.ASSUME_HUMAN_DB_IDS


COUNTS_LAYER_NAMES = ('counts', 'UMIs', 'raw', 'raw_counts')


#: Experimental systems that are never tested (cultures and bulk tissue); xenografts are a facet scope.
EXCLUDED_SYSTEMS = {'in_vitro_2d', 'organoid', 'bulk_tissue'}


#: Author cluster columns: one per cell type group (decision 2026-10-07, L35) and the retired generic column.
AUTHOR_CLUSTER_COLUMNS = ('ant_mg_author_cluster', 'ant_astro_author_cluster', 'ant_oligo_author_cluster',
                          'ant_opc_author_cluster', 'ant_exn_author_cluster', 'ant_inn_author_cluster',
                          'ant_endo_author_cluster', 'ant_author_cluster')


BATCH_NAME_RE = re.compile(r'(?i)(batch|pool|library|lane|plate|chip|chemistry|sequencing_run|run_id)')


CELLTYPE_CANDIDATE_RE = re.compile(
    r'(?i)^(author_)?(cell_?type\d*|cell_?type_(high|low|fine|coarse|broad)_?res\w*|cell_?type_(fine|coarse|broad|major|minor)\w*'
    r'|cell_class|class|subclass|annotation\w*|major_?cell_?type|anno_v\d+)$')


PROVISIONAL_FLAGS = {'disease': True}


def normalize_sex(value: Any) -> Optional[str]:
    """Map an ant_sex value to 'f' / 'm'; everything else is None."""
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    text = str(value).strip().lower()
    if text in ('f', 'female', 'woman', 'xx'):
        return 'f'
    if text in ('m', 'male', 'man', 'xy'):
        return 'm'
    return None


_AD_TOKENS = {'ad', "alzheimer's disease", 'alzheimer disease', 'alzheimers disease',
              'alzheimer', 'alzheimers'}


_CONTROL_TOKENS = {'control', 'ctrl', 'normal', 'healthy', 'healthy control', 'non-ad',
                   'not ad', 'nci_control'}


def normalize_disease(value: Any) -> Optional[str]:
    """Map an ant_disease value to 'AD' / 'control'; every other value is None.

    Compound labels (AD_DLBD, AD_vascular, ...) are deliberately dropped:
    audit decision L21 is open and v1 tests plain AD against control only.
    """
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    text = str(value).strip().lower()
    if text in _AD_TOKENS:
        return 'AD'
    if text in _CONTROL_TOKENS:
        return 'control'
    return None


def normalize_app_nlgf(value: Any) -> Optional[str]:
    """Map an ant_app_nlgf value to 'nlgf' / 'control'; everything else is None."""
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    text = str(value).strip().lower()
    return text if text in ('nlgf', 'control') else None


def derive_apoe4_carrier_from_genotype(value: Any) -> Optional[str]:
    """e4 carrier / non-carrier from an APOE genotype string (33, E3/E4, e4e4...)."""
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    text = str(value).strip().lower()
    if text in ('', 'nan', 'na', 'n/a', 'unknown', 'unk', 'none'):
        return None
    digits = re.findall(r'[234]', text)
    if len(digits) == 2:
        return 'e4_carrier' if '4' in digits else 'noncarrier'
    return None


def derive_apoe4_dose_from_genotype(value: Any) -> Optional[float]:
    """Number of APOE e4 alleles (0, 1, 2) of a genotype string (E3/E4, 44, e2e4 ...); None when not a genotype."""
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    digits = re.findall(r'[234]', str(value).strip().lower())
    return float(digits.count('4')) if len(digits) == 2 else None


def normalize_apoe4_carrier(value: Any) -> Optional[str]:
    """Map an ant_apoe4_carrier value to 'e4_carrier' / 'noncarrier' / None."""
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    text = str(value).strip().lower()
    if text in ('carrier', 'e4_carrier', 'e4 carrier', 'apoe4 carrier', 'apoe4+', 'e4+',
                'yes', 'true', '1', '1.0', 'positive', 'apoe4_carrier', 'e4'):
        return 'e4_carrier'
    if text in ('noncarrier', 'non-carrier', 'non_carrier', 'e4_noncarrier', 'non carrier',
                'no', 'false', '0', '0.0', 'negative', 'apoe4_noncarrier', 'non-e4',
                'e4_non_carrier', 'e4 non-carrier', 'apoe4-', 'e4-', 'non-apoe4'):
        return 'noncarrier'
    return None


def _as_text_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v).strip().lower() for v in value]
    return [str(value).strip().lower()]


#: Stored values of a counts sidecar read to confirm that it holds integer counts (the first row groups).
COUNTS_CHECK_ROWS = 200_000


def sidecar_holds_counts(sidecar: Path, n_rows: int = COUNTS_CHECK_ROWS) -> Tuple[bool, str]:
    """Positive evidence that a by-gene layer sidecar holds raw counts.

    Reads the first ``n_rows`` stored values: they must exist, all be integers, none negative, and the smallest
    positive value must be 1 (a log-normalised or scaled layer has fractional values or a smallest value other
    than 1). Returns (holds counts, reason when not).
    """
    path = str(sidecar).replace("'", "''")
    conn = duckdb.connect()
    try:
        n_values, smallest_positive, all_integral, smallest = conn.execute(
            f"SELECT count(*), min(value) FILTER (WHERE value > 0), bool_and(value = round(value)), min(value) "
            f"FROM (SELECT value FROM read_parquet('{path}') LIMIT {int(n_rows)})").fetchone()
    finally:
        conn.close()
    if not n_values:
        return False, 'no stored values'
    if smallest is not None and smallest < 0:
        return False, f'negative values (min {smallest:g})'
    if not all_integral:
        return False, 'non-integer values'
    if smallest_positive is None or abs(float(smallest_positive) - 1.0) > 1e-9:
        return False, f'smallest positive value {smallest_positive} is not 1'
    return True, ''


def counts_layer_for(entry: H5adEntry, md_yaml: Dict[str, Any]) -> Optional[Tuple[str, Path]]:
    """Return (layer name, by_gene parquet path) of the first served raw-counts layer.

    A layer counts as raw only on positive evidence (GitLab #68): its ``layer_stats`` ``min_nonzero``, when recorded,
    is 1, AND the stored values of its sidecar are integers whose smallest positive value is 1
    (``sidecar_holds_counts``). A layer without ``layer_stats`` used to be accepted unchecked, so a log-normalised
    ``raw`` layer could be summed as counts. (A sparse layer with stored zeros gets ``min_nonzero`` 0 from
    ``lib/layer_stats.py`` and is still refused, as before.)
    """
    stats = md_yaml.get('layer_stats') or {}
    for layer in COUNTS_LAYER_NAMES:
        sidecar = entry.duckdb_path.parent / f'{entry.stem}.layer.{layer}.by_gene.parquet'
        if not sidecar.exists():
            continue
        layer_stat = stats.get(layer) or {}
        min_nonzero = layer_stat.get('min_nonzero')
        # Raw UMI layers have min nonzero value of exactly 1.
        if min_nonzero is not None and abs(float(min_nonzero) - 1.0) > 1e-9:
            continue
        if not sidecar_holds_counts(sidecar)[0]:
            continue
        return layer, sidecar
    return None


def published_columns(api_config: Dict[str, Any]) -> set:
    """``ant_*`` (and other) columns the ``api:`` section publishes."""
    return set(api_config.get('obs_rename', {}).values()) | \
        set((api_config.get('obs_derive') or {}).keys()) | \
        set((api_config.get('obs_constant') or {}).keys())


def dataset_scope(entry: H5adEntry, annotation: Dict[str, Any], api_config: Dict[str, Any]) -> Optional[str]:
    """Facet scope of a dataset (``lib/facet_scopes.py``), None when it has none."""
    return facet_scopes.scope_of(annotation, published_columns(api_config), db_id=entry.db_id)


def facets_for_scope(scope: Optional[str], facets: Iterable[str]) -> List[str]:
    """The requested ``facets`` that the registry allows in ``scope`` (``facet_scopes`` field)."""
    return [facet for facet in facets if facet_scopes.facet_in_scope(facet, scope)]


def dataset_eligibility(entry: H5adEntry, md_yaml: Dict[str, Any],
                        annotation: Dict[str, Any], api_config: Dict[str, Any],
                        require_counts: bool = True) -> Tuple[bool, str]:
    """Metadata-level scope gate (before any data are read).

    A dataset is eligible when it is primary, belongs to a tested facet scope
    (human post-mortem, human cells xenografted into mouse; never in
    vitro, bulk or pure mouse), has a ``.duckdb`` and, unless ``require_counts`` is False, a served
    raw-counts layer. Returns ``(eligible, reason)``; the reason is the first failing criterion.
    ``require_counts=False`` is used by ``ant-facet-test-modules``, whose cell-mean
    variant does not need a raw-counts layer.
    """
    if entry.md_path.with_suffix('.inactive').exists() or \
            (entry.md_path.parent / f'{entry.stem}.inactive').exists():
        return False, 'inactive'
    if md_yaml.get('is_secondary') is True:
        return False, 'secondary (is_secondary true)'
    exclusion = facet_scopes.facet_exclusion_reason(annotation, md_yaml)
    if exclusion:
        return False, f'excluded from the facet layer: {exclusion}'
    organism = _as_text_list(annotation.get('organism'))
    if not organism and entry.db_id in ASSUME_HUMAN_DB_IDS:
        organism = ['human']
    if organism == ['mouse']:
        return False, 'mouse-only dataset: not part of the facet layer (decision 2026-10-07)'
    if len(organism) != 1 or organism[0] != 'human':
        return False, f'organism not human ({",".join(organism) or "missing"})'
    systems = set(_as_text_list(annotation.get('experimental_system')))
    excluded = systems & EXCLUDED_SYSTEMS
    if excluded:
        return False, f'experimental_system {sorted(excluded)[0]}'
    scope = dataset_scope(entry, annotation, api_config)
    if scope not in facet_scopes.TESTED_SCOPES:
        return False, f'no tested facet scope ({scope or "none"})'
    if not entry.duckdb_path.exists():
        return False, 'no .duckdb'
    if require_counts and counts_layer_for(entry, md_yaml) is None:
        return False, 'no raw counts layer served'
    return True, 'ok'


def open_dataset(entry: H5adEntry, api_config: Dict[str, Any], threads: int = 4,
                 memory_limit_gb: int = 24, temp_dir: Optional[Path] = None,
                 store_root: Optional[Path] = None) -> duckdb.DuckDBPyConnection:
    """In-memory connection with the .duckdb attached read-only as ``ds`` and
    TEMP ``obscat`` / ``obsnum`` views rebuilt from the current .md api config.
    """
    conn = duckdb.connect(':memory:', config={'threads': threads,
                                              'memory_limit': f'{memory_limit_gb}GB'})
    if temp_dir is not None:
        conn.execute(f"SET temp_directory='{temp_dir}'")
    conn.execute(f"ATTACH '{entry.duckdb_path}' AS ds (READ_ONLY)")
    conn.execute('USE ds')
    columns: Dict[str, List[str]] = {}
    for underscore in ('__obscat', '__obsnum'):
        columns[underscore] = [row[0] for row in conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_catalog='ds' AND table_name = ? ORDER BY ordinal_position",
            [underscore]).fetchall()]
    for view_name, underscore, sibling in (('obscat', '__obscat', '__obsnum'),
                                           ('obsnum', '__obsnum', '__obscat')):
        if not columns[underscore]:
            continue
        sql = build_obs_view_sql(view_name, underscore, columns[underscore], api_config,
                                 sibling_underscore_table=sibling,
                                 sibling_columns=columns[sibling],
                                 db_label=entry.db_id, group_id=entry.group_id,
                                 store_root=store_root)
        assert sql.startswith('CREATE VIEW')
        conn.execute('CREATE OR REPLACE TEMP VIEW' + sql[len('CREATE VIEW'):])
    return conn


def view_columns(conn: duckdb.DuckDBPyConnection, view_name: str) -> Dict[str, str]:
    """Column name -> type of a TEMP obs view."""
    if not _has_view(conn, view_name):
        return {}
    rows = conn.execute(f'DESCRIBE {view_name}').fetchall()
    return {row[0]: row[1] for row in rows}


def cell_table(conn: duckdb.DuckDBPyConnection, wanted: Iterable[str]) -> pd.DataFrame:
    """cell_id plus the wanted obs columns (from either TEMP view) as strings/numbers.

    Columns absent from both views are skipped. Text columns come back as
    object, numeric as float.
    """
    cat_columns = view_columns(conn, 'obscat') if _has_view(conn, 'obscat') else {}
    num_columns = view_columns(conn, 'obsnum') if _has_view(conn, 'obsnum') else {}
    pieces_cat = [c for c in wanted if c in cat_columns]
    pieces_num = [c for c in wanted if c in num_columns and c not in cat_columns]
    select_cat = ', '.join(f'o."{c}"' for c in pieces_cat) or 'NULL AS _nocat'
    frame = conn.execute(
        f'SELECT c.cell_id, {select_cat} FROM __cells c '
        f'JOIN obscat o ON o.cell_name = c.cell_name ORDER BY c.cell_id'
        if pieces_cat else 'SELECT cell_id FROM __cells ORDER BY cell_id').df()
    if pieces_num:
        select_num = ', '.join(f'o."{c}"' for c in pieces_num)
        numeric = conn.execute(
            f'SELECT c.cell_id, {select_num} FROM __cells c '
            f'JOIN obsnum o ON o.cell_name = c.cell_name ORDER BY c.cell_id').df()
        frame = frame.merge(numeric, on='cell_id', how='left')
    n_cells = conn.execute('SELECT count(*) FROM __cells').fetchone()[0]
    if len(frame) != n_cells:
        raise RuntimeError(f'cell_name join changed the row count ({len(frame)} vs {n_cells}); '
                           f'duplicate cell names in __cells')
    return frame


def _has_view(conn: duckdb.DuckDBPyConnection, name: str) -> bool:
    return bool(conn.execute(
        "SELECT count(*) FROM duckdb_views() WHERE view_name = ?", [name]).fetchone()[0]) or \
        bool(conn.execute(
            "SELECT count(*) FROM information_schema.tables WHERE table_name = ?",
            [name]).fetchone()[0])


def _single_value(series: pd.Series) -> Tuple[Any, bool]:
    """(value, conflicting). value None when all NULL or conflicting."""
    unique = series.dropna().unique()
    if len(unique) == 0:
        return None, False
    if len(unique) == 1:
        return unique[0], False
    return None, True


def build_donor_table(cells: pd.DataFrame, design_columns: Optional[Dict[str, Any]] = None
                      ) -> Tuple[pd.DataFrame, Dict[str, int]]:
    """One row per replicate (donor, animal, sample) with normalised facet values and covariates.

    Args:
        cells: per-cell frame with ant_donor (the replicate column, see ``process_target``) and any
            of ant_sex, ant_host_sex, ant_disease, ant_apoe4_carrier (or the old ant_apoe_carrier),
            ant_apoe, ant_app_nlgf, ant_braak, ant_age, ant_pmi, batch.

    Returns:
        (donor table, conflict counts per column). A replicate whose cells carry
        more than one distinct value for a facet gets NULL for it and is
        counted as conflicting (never silently picked). The table has ``sex``,
        ``host_sex``, ``disease``, ``apoe4_carrier``, ``app_nlgf`` (text) and ``braak``, ``age``,
        ``pmi`` (numbers). ``design_columns`` (``timepoint``: column, ``graft_line``: column,
        ``covariates``: [columns]) adds the text columns ``timepoint``, ``graft_line`` and ``design_cov`` (the
        covariate values joined by ``|``); a replicate with two values gets NULL.
    """
    cells = cells[cells['ant_donor'].notna()].copy()
    cells['ant_donor'] = cells['ant_donor'].astype(str)
    conflicts: Dict[str, int] = {}
    records: List[Dict[str, Any]] = []
    grouped = cells.groupby('ant_donor', sort=True)
    for donor, frame in grouped:
        record: Dict[str, Any] = {'donor': donor, 'n_cells_total': len(frame)}
        record['graft_sex_mixed'] = False
        for facet_name, column, normaliser in (
                ('sex', 'ant_sex', normalize_sex),
                ('host_sex', 'ant_host_sex', normalize_sex),
                ('app_nlgf', 'ant_app_nlgf', normalize_app_nlgf),
                ('disease', 'ant_disease', normalize_disease)):
            if column in frame:
                raw = frame[column].map(normaliser)
                value, conflict = _single_value(raw)
                record[facet_name] = value
                if conflict:
                    conflicts[facet_name] = conflicts.get(facet_name, 0) + 1
                    record['graft_sex_mixed'] = record['graft_sex_mixed'] or facet_name == 'sex'
            else:
                record[facet_name] = None
        record['graft_sex'] = record['sex']        # the donor line of the grafted cells (``ant_sex``)
        # apoe carrier: carrier column first, derive from genotype otherwise
        carrier_series = None
        carrier_column = next((column for column in APOE4_CARRIER_COLUMNS
                               if column in frame and frame[column].notna().any()), None)
        if carrier_column is not None:
            carrier_series = frame[carrier_column].map(normalize_apoe4_carrier)
        elif 'ant_apoe' in frame:
            carrier_series = frame['ant_apoe'].map(derive_apoe4_carrier_from_genotype)
        if carrier_series is not None:
            value, conflict = _single_value(carrier_series)
            record['apoe4_carrier'] = value
            if conflict:
                conflicts['apoe4_carrier'] = conflicts.get('apoe4_carrier', 0) + 1
        else:
            record['apoe4_carrier'] = None
        genotype = frame['ant_apoe'].map(derive_apoe4_dose_from_genotype) if 'ant_apoe' in frame else None
        if genotype is not None:
            unique_dose = genotype.dropna().unique()
            record['apoe4_dose'] = float(unique_dose[0]) if len(unique_dose) == 1 else np.nan
        else:
            record['apoe4_dose'] = np.nan
        for facet_name, column in (('braak', 'ant_braak'), ('age', 'ant_age'), ('pmi', 'ant_pmi')):
            if column in frame:
                numeric = pd.to_numeric(frame[column], errors='coerce')
                unique = numeric.dropna().unique()
                if len(unique) == 1:
                    record[facet_name] = float(unique[0])
                elif len(unique) == 0:
                    record[facet_name] = np.nan
                else:
                    record[facet_name] = np.nan
                    if facet_name == 'braak':
                        conflicts['braak'] = conflicts.get('braak', 0) + 1
                    else:
                        # age / pmi may legitimately vary per sample: use the mean
                        record[facet_name] = float(np.nanmean(unique))
            else:
                record[facet_name] = np.nan
        for role, column in (('timepoint', (design_columns or {}).get('timepoint')),
                             ('graft_line', (design_columns or {}).get('graft_line'))):
            if column and column in frame:
                value, _ = _single_value(frame[column].astype(object).where(frame[column].notna(), None).map(
                    lambda v: None if v is None else str(v)))
                record[role] = value
            else:
                record[role] = None
        parts = []
        for column in (design_columns or {}).get('covariates') or []:
            value, _ = _single_value(frame[column].map(lambda v: None if pd.isna(v) else str(v))) \
                if column in frame else (None, False)
            parts.append(value)
        record['design_cov'] = None if (not parts or any(p is None for p in parts)) else '|'.join(parts)
        braak_value = record.get('braak')
        record['braak_threshold'] = (None if braak_value is None or pd.isna(braak_value)
                                     else ('high' if braak_value >= BRAAK_HIGH_FROM else 'low'))
        if 'batch' in frame:
            unique = frame['batch'].dropna().unique()
            record['batch'] = str(unique[0]) if len(unique) == 1 else None
        else:
            record['batch'] = None
        n_places = [int(frame[c].dropna().nunique()) for c in ('ant_tissue', 'tissue_uberon', 'ant_region') if c in frame]
        record['n_tissues'] = max(n_places) if n_places else 0
        records.append(record)
    return pd.DataFrame.from_records(records), conflicts


def author_cluster_column(cells: pd.DataFrame) -> Optional[str]:
    """The author cluster column of a cell table (a per-cell-type one, else the retired generic one), or None."""
    return next((column for column in AUTHOR_CLUSTER_COLUMNS if column in cells), None)


def choose_strata(cells: pd.DataFrame, categorical_columns: Dict[str, str]
                  ) -> Tuple[pd.DataFrame, str]:
    """Cell type strata as a long (cell position, source, label) membership table.

    * ant_cell_type varies per cell: that column only (source 'ant_cell_type').
    * ant_cell_type is a constant (a dataset descriptor, e.g. "astrocyte"):
      two stratifier sets, because the constant can be wrong for a mixed file
      (audit L32) and per-cell subtypes can be expression-defined states:
      (a) one all-cells stratum labelled with the constant, source
      'constant_all_cells'; (b) when the dataset has a per-cell cell type
      column (ant_author_cell_type first, then an author column named like
      cell_type / class / annotation, 2..MAX_STRATUM_LEVELS levels) one
      stratum per level, source = that column name.
    * ant_cell_type absent: only (b); when no such column exists, ant_author_cluster
      (2..MAX_STRATUM_LEVELS levels) as a last resort; else a single 'all' stratum
      (source 'none': all cells pooled, not cell type specific).

    Returns (membership frame with columns pos, source, label; note).
    """
    positions = np.arange(len(cells))
    pieces: List[pd.DataFrame] = []
    notes: List[str] = []
    varying = 'ant_cell_type' in cells and cells['ant_cell_type'].nunique(dropna=True) > 1
    if varying:
        labels = cells['ant_cell_type']
        pieces.append(pd.DataFrame({'pos': positions, 'source': 'ant_cell_type',
                                    'label': labels.astype('object').to_numpy()}))
        notes.append('ant_cell_type per cell')
    else:
        constant = None
        if 'ant_cell_type' in cells and cells['ant_cell_type'].nunique(dropna=True) == 1:
            constant = str(cells['ant_cell_type'].dropna().iloc[0])
        if constant is not None:
            pieces.append(pd.DataFrame({'pos': positions, 'source': 'constant_all_cells',
                                        'label': constant}))
            notes.append(f'ant_cell_type constant ({constant})')
        candidates = ['ant_author_cell_type'] + [
            c for c in categorical_columns
            if c not in ('ant_author_cell_type', 'ant_cell_type') and not c.startswith('ant_')
            and CELLTYPE_CANDIDATE_RE.match(c)]
        for column in candidates:
            if column in cells:
                levels = cells[column].nunique(dropna=True)
                if 2 <= levels <= MAX_STRATUM_LEVELS:
                    pieces.append(pd.DataFrame({'pos': positions, 'source': column,
                                                'label': cells[column].astype('object').to_numpy()}))
                    notes.append(f'per-cell column {column} ({levels} levels)')
                    break
        cluster_column = author_cluster_column(cells)
        if not pieces and constant is None and cluster_column:
            # No cell type information at all: the author cluster column is the only
            # per-cell grouping. Expression-defined, so labelled as such in celltype_source.
            levels = cells[cluster_column].nunique(dropna=True)
            if 2 <= levels <= MAX_STRATUM_LEVELS:
                pieces.append(pd.DataFrame({'pos': positions, 'source': cluster_column,
                                            'label': cells[cluster_column].astype('object').to_numpy()}))
                notes.append(f'ant_cell_type absent; {cluster_column} used ({levels} levels)')
        if not pieces:
            pieces.append(pd.DataFrame({'pos': positions, 'source': 'none', 'label': 'all'}))
            notes.append('single stratum (no cell type information)')
    membership = pd.concat(pieces, ignore_index=True)
    membership = membership[membership['label'].notna()].copy()
    membership['label'] = membership['label'].astype(str)
    group_pools = _group_pool_strata(membership)
    if len(group_pools):
        membership = pd.concat([membership, group_pools], ignore_index=True)
        notes.append(f'{group_pools["label"].nunique()} derived cell type group pool(s)')
    return membership, '; '.join(notes)


def _group_pool_strata(membership: pd.DataFrame) -> pd.DataFrame:
    """Derived strata that pool every label of one cell type group.

    A cohort needs one all-cells unit per cell type group (replication counts
    one anchor per cohort and group). When a stratifier source has two or more
    labels in one group (Mic P2RY12 / Mic TPT1 / ... are all microglia), the
    cells of those labels are also pooled into one stratum labelled with the
    group name and source ``group_pool``. Unmapped labels and groups with a
    single label need no pool.

    Args:
        membership: Long (pos, source, label) frame of the per-source strata.

    Returns:
        Frame with columns pos, source (``group_pool``), label (the group); empty when
        no group has two labels.
    """
    pieces: List[pd.DataFrame] = []
    for source, frame in membership.groupby('source', sort=True):
        if source in ('none', GROUP_POOL_SOURCE):
            continue
        labels_by_group: Dict[str, List[str]] = {}
        for label in sorted(frame['label'].unique()):
            labels_by_group.setdefault(group_of(label), []).append(label)
        for group, labels in labels_by_group.items():
            if group == UNMAPPED or len(labels) < 2:
                continue
            positions = frame.loc[frame['label'].isin(labels), 'pos']
            pieces.append(pd.DataFrame({'pos': positions.to_numpy(), 'source': GROUP_POOL_SOURCE, 'label': group}))
    if not pieces:
        return pd.DataFrame({'pos': pd.Series(dtype=int), 'source': pd.Series(dtype=object),
                             'label': pd.Series(dtype=object)})
    pooled = pd.concat(pieces, ignore_index=True)
    return pooled.drop_duplicates(['pos', 'label'])


def find_batch_column(conn: duckdb.DuckDBPyConnection, donors_cells: pd.DataFrame) -> Optional[str]:
    """First visible non-ant obs column that looks like a batch key and is
    constant within donor (so it can enter a donor-level model)."""
    columns = view_columns(conn, 'obscat') if _has_view(conn, 'obscat') else {}
    for column in columns:
        if column.startswith('ant_') or not BATCH_NAME_RE.search(column):
            continue
        if column not in donors_cells:
            continue
        per_donor = donors_cells.groupby('ant_donor')[column].nunique(dropna=True)
        levels = donors_cells[column].nunique(dropna=True)
        if (per_donor <= 1).all() and levels >= 2:
            return column
    return None


def _is_confounded(facet_values: np.ndarray, batch_values: pd.Series) -> bool:
    """True when the facet is a function of batch (lies in the batch span)."""
    batch_dummies = pd.get_dummies(batch_values.astype(str)).to_numpy(dtype=float)
    if batch_dummies.shape[1] < 1:
        return False
    rank_batch = np.linalg.matrix_rank(batch_dummies)
    stacked = np.column_stack([batch_dummies, np.asarray(facet_values, dtype=float)])
    return int(np.linalg.matrix_rank(stacked)) == int(rank_batch)


def _meets_minimum(facet: str, design: pd.DataFrame, replicate_unit: Optional[str] = None) -> bool:
    """True when ``design`` (donors with a ``facet_value``) still allows the test of ``facet``."""
    if facet in NUMERIC_FACETS:
        return (len(design) >= facet_rules.min_numeric(replicate_unit)
                and design['facet_value'].nunique() >= NUMERIC_MIN_DISTINCT)
    floor = facet_rules.min_per_level(replicate_unit)
    counts = design['facet_value'].value_counts()
    return bool(counts.get(0.0, 0) >= floor and counts.get(1.0, 0) >= floor)


def _level_counts(facet: str, design: pd.DataFrame) -> Dict[str, Any]:
    """Replicates per level (two-group facet) or the range of a numeric facet."""
    if facet in NUMERIC_FACETS:
        values = design['facet_value'] * (AGE_UNIT_YEARS if facet in AGE_FACETS else 1.0)
        counts: Dict[str, Any] = {'n_donors': int(len(design)), 'value_min': float(values.min()),
                                  'value_max': float(values.max()), 'n_distinct': int(design['facet_value'].nunique())}
        if facet == 'braak':
            counts.update(braak_min=counts['value_min'], braak_max=counts['value_max'])
        return counts
    reference, tested = CONTRAST[facet]
    after = design['facet_value'].value_counts().to_dict()
    return {reference: int(after.get(0.0, 0)), tested: int(after.get(1.0, 0))}


def _small_sample(facet: str, design: pd.DataFrame) -> bool:
    """Informational flag (``n_lt5``): a level below 5 replicates, a numeric facet below 10. Never blocks."""
    if facet in NUMERIC_FACETS:
        return bool(len(design) < NUMERIC_MIN_DONORS_FOR_P)
    counts = design['facet_value'].value_counts()
    return bool(min(counts.get(0.0, 0), counts.get(1.0, 0)) < N_LT5_THRESHOLD)


def sex_facet_refusal(facet: str, donor_table: pd.DataFrame) -> Optional[str]:
    """Why a xenograft sex facet cannot be tested in this dataset, or None.

    ``graft_sex`` (sex of the grafted cells' donor line) is a property of an animal only when one line was grafted
    per mouse. A village (several lines per mouse) has animals whose cells carry both sexes: it is refused for the
    whole dataset. A sex facet nobody recorded is reported as not recorded, not as an empty contrast.

    Args:
        facet: Facet name; only ``graft_sex`` and ``host_sex`` are checked.
        donor_table: ``build_donor_table`` output (every replicate of the dataset).

    Returns:
        A status text, or None when the facet may be tested.
    """
    if facet not in ('graft_sex', 'host_sex') or facet not in donor_table:
        return None
    if facet == 'graft_sex' and 'graft_sex_mixed' in donor_table and donor_table['graft_sex_mixed'].any():
        n_mixed = int(donor_table['graft_sex_mixed'].sum())
        return (f'graft_sex: mixed per animal ({n_mixed} of {len(donor_table)} animals carry cells of both sexes, '
                f'several graft lines per mouse); the sex of the grafted cells is not a property of the animal')
    if not donor_table[facet].isin(['f', 'm']).any():
        column = FACET_COLUMN[facet]
        return f'{facet}: not recorded (no m or f value in {column} on any replicate)'
    return None


def pathology_covariate(donors: pd.DataFrame) -> Tuple[Optional[str], Optional[pd.Series]]:
    """The pathology term of the age-adjusted model: Braak where at least 90 percent of the donors have it,
    else the 2x2 disease (AD = 1, control = 0) where at least 90 percent have it, else none.

    Returns:
        ``(name, values)`` with ``name`` ``braak`` or ``disease``; ``(None, None)`` when neither is known enough.
    """
    if len(donors) and donors['braak'].notna().mean() >= MIN_COVARIATE_COVERAGE and donors['braak'].nunique() > 1:
        return 'braak', donors['braak'].astype(float)
    disease = donors['disease'].map({'AD': 1.0, 'control': 0.0}) if 'disease' in donors else None
    if disease is not None and len(donors) and disease.notna().mean() >= MIN_COVARIATE_COVERAGE \
            and disease.nunique() > 1:
        return 'disease', disease
    return None, None


def plan_job(donor_table: pd.DataFrame, facet: str, stratum_donors: Iterable[str],
             scope: Optional[str] = None, replicate_unit: Optional[str] = None,
             refuse_confounded: Optional[str] = None) -> Dict[str, Any]:
    """Decide design, replicates and flags for one (cell type, facet) unit.

    Eligibility is the statistical minimum (``lib/facet_rules.py``): a two-group facet needs
    ``MIN_DONORS_PER_LEVEL`` replicates per level, a numeric facet (braak, age)
    ``NUMERIC_MIN_REPLICATES`` replicates with ``NUMERIC_MIN_DISTINCT`` distinct values. Covariates
    (sex, age, PMI, batch; never the facet itself) are added in that order only while the
    test keeps its minimum and ``MIN_RESIDUAL_DF`` residual degrees of freedom: a covariate that would
    break either is dropped, never the test.

    Args:
        donor_table: build_donor_table output.
        facet: one of FACETS.
        stratum_donors: replicates that have a pseudobulk sample for this cell type
            (>= MIN_CELLS_PER_SAMPLE cells).
        scope: facet scope of the dataset; in a xenograft the sex covariate is the host's.
        replicate_unit: ``donor``, ``animal`` or ``sample``: the minimums come from ``facet_rules.min_per_level`` /
            ``min_numeric`` (the same numbers for every unit until the human p-value floor is decided).
        refuse_confounded: name of the design covariate (``batch`` slot) that, when confounded with the facet,
            makes the unit untestable instead of being dropped (``app_nlgf`` with injection or graft covariates).

    Returns:
        dict with ``status`` ('ok' or a skip reason), ``design`` (DataFrame
        indexed by donor with columns facet_value, cov_sex, cov_age, cov_pmi,
        batch) and the reporting fields. ``n_lt5`` is the informational small-sample flag.
    """
    donors = donor_table[donor_table['donor'].isin(set(stratum_donors))].copy()
    out: Dict[str, Any] = {'facet': facet, 'n_donors_with_sample': len(donors)}
    numeric_facet = facet in NUMERIC_FACETS
    floor_per_level = facet_rules.min_per_level(replicate_unit)
    floor_numeric = facet_rules.min_numeric(replicate_unit)
    if numeric_facet:
        source_column = 'age' if facet in AGE_FACETS else facet
        valid = donors[donors[source_column].notna()].copy()
        out['n_donors_facet'] = len(valid)
        distinct = valid[source_column].nunique()
        if len(valid) < floor_numeric or distinct < NUMERIC_MIN_DISTINCT:
            out.update(status=f'{facet}: {len(valid)} replicates / {distinct} distinct values '
                              f'(need {floor_numeric} / {NUMERIC_MIN_DISTINCT})')
            return out
        valid['facet_value'] = valid[source_column].astype(float) / (AGE_UNIT_YEARS if facet in AGE_FACETS else 1.0)
        out['level_counts'] = _level_counts(facet, valid)
    else:
        reference, tested = CONTRAST[facet]
        refusal = sex_facet_refusal(facet, donor_table)
        if refusal:
            out.update(status=refusal)
            return out
        valid = donors[donors[facet].isin([reference, tested])].copy()
        counts = valid[facet].value_counts().to_dict()
        out['n_donors_facet'] = len(valid)
        kept_levels = [lv for lv in (reference, tested) if counts.get(lv, 0) >= floor_per_level]
        out['level_counts'] = {reference: int(counts.get(reference, 0)), tested: int(counts.get(tested, 0))}
        if len(kept_levels) < 2:
            out.update(status=f'level with < {floor_per_level} donors '
                              f'({reference}={counts.get(reference, 0)}, {tested}={counts.get(tested, 0)})')
            return out
        valid['facet_value'] = (valid[facet] == tested).astype(float)

    design = valid.copy()
    total = len(design)
    for column in ('cov_sex', 'cov_age', 'cov_pmi', 'cov_path'):
        design[column] = np.nan
    covariates: List[str] = []
    omitted: List[str] = []
    n_columns = 2                                  # intercept + facet

    def has_room(extra_columns: int) -> bool:
        return len(design) - (n_columns + extra_columns) >= MIN_RESIDUAL_DF

    # sex covariate (the host's in a xenograft; not for the sex facet)
    sex_column = 'host_sex' if scope == facet_scopes.SCOPE_XENOGRAFT and 'host_sex' in design else 'sex'
    if facet not in ('sex', 'host_sex'):
        sex_known = design[sex_column].isin(['f', 'm'])
        if sex_known.mean() >= MIN_COVARIATE_COVERAGE and design.loc[sex_known, sex_column].nunique() == 2:
            candidate = design[sex_known].copy()
            if _meets_minimum(facet, candidate, replicate_unit) and len(candidate) - (n_columns + 1) >= MIN_RESIDUAL_DF:
                design = candidate
                design['cov_sex'] = (design[sex_column] == 'm').astype(float)
                covariates.append('sex')
                n_columns += 1
            else:
                omitted.append('sex(df)')
        else:
            omitted.append('sex')
    # pathology (the age-adjusted model only): Braak, else the 2x2 disease; without it the variant is not run
    if facet == 'age_adjusted':
        path_name, path_values = pathology_covariate(design)
        if path_name is None:
            out.update(status='age_adjusted: no pathology covariate (Braak and disease known for fewer than 90 percent)')
            return out
        candidate = design[path_values.notna()].copy()
        if not (_meets_minimum(facet, candidate, replicate_unit)
                and len(candidate) - (n_columns + 1) >= MIN_RESIDUAL_DF):
            out.update(status='age_adjusted: too few replicates left for the pathology term and 4 residual df')
            return out
        design = candidate
        design['cov_path'] = path_values.reindex(design.index).to_numpy()
        covariates.append(f'pathology:{path_name}')
        n_columns += 1
    # age (not for the age facets), pmi
    for name in (('pmi',) if facet in AGE_FACETS else ('age', 'pmi')):
        if total < MIN_DONORS_FOR_AGE_PMI:
            continue
        coverage = design[name].notna().mean() if len(design) else 0.0
        if coverage >= MIN_COVARIATE_COVERAGE and design[name].nunique() > 1:
            candidate = design[design[name].notna()].copy()
            if _meets_minimum(facet, candidate, replicate_unit) and len(candidate) - (n_columns + 1) >= MIN_RESIDUAL_DF:
                design = candidate
                sd = design[name].std(ddof=0)
                design[f'cov_{name}'] = (design[name] - design[name].mean()) / (sd if sd > 0 else 1.0)
                covariates.append(name)
                n_columns += 1
            else:
                omitted.append(f'{name}(df)')
        elif design[name].notna().any():
            omitted.append(name)

    n_dropped_covariate = total - len(design)
    out['level_counts'] = _level_counts(facet, design)
    out['n_lt5'] = _small_sample(facet, design)

    # batch: only when donor-level, >= 2 levels, not confounded with the facet, with room left
    out['batch_used'] = False
    out['batch_confounded'] = False
    design['batch_value'] = design['batch'] if 'batch' in design else None
    batch_known = design['batch_value'].notna()
    if batch_known.all() and design['batch_value'].nunique() >= 2:
        n_batches = design['batch_value'].nunique()
        if _is_confounded(design['facet_value'].to_numpy(), design['batch_value']):
            out['batch_confounded'] = True
            design['batch_value'] = None
            if refuse_confounded:
                out.update(status=f'{facet} is confounded with {refuse_confounded}: not tested')
                return out
        elif n_batches <= max(2, len(design) // 4) and has_room(n_batches - 1):
            out['batch_used'] = True
            covariates.append('batch')
        else:
            design['batch_value'] = None
            omitted.append('batch(too many levels)' if n_batches > max(2, len(design) // 4) else 'batch(df)')
    else:
        design['batch_value'] = None

    out.update(status='ok', design=design, covariates=covariates, covariates_omitted=omitted,
               n_donors_analysed=len(design), n_donors_dropped_covariate=n_dropped_covariate)
    return out


def pseudobulk(conn: duckdb.DuckDBPyConnection, counts_parquet: Path,
               sample_map: pd.DataFrame) -> pd.DataFrame:
    """Sum raw counts per sample.

    Args:
        conn: DuckDB connection.
        counts_parquet: <stem>.layer.counts.by_gene.parquet (cell_id, gene_id, value).
        sample_map: columns cell_id, sample_idx (one row per cell kept).

    Returns:
        long frame (sample_idx, gene_id, count). Donors that own several
        samples/libraries are collapsed by construction: the group key is the
        sample_idx (donor x cell type), not the library.
    """
    conn.register('sample_map_df', sample_map[['cell_id', 'sample_idx']])
    conn.execute('CREATE OR REPLACE TEMP TABLE sample_map AS SELECT * FROM sample_map_df')
    conn.unregister('sample_map_df')
    quoted = str(counts_parquet).replace("'", "''")
    frame = conn.execute(
        f"SELECT m.sample_idx, p.gene_id, SUM(p.value) AS count "
        f"FROM read_parquet('{quoted}') p JOIN sample_map m ON p.cell_id = m.cell_id "
        f"GROUP BY m.sample_idx, p.gene_id ORDER BY m.sample_idx, p.gene_id").df()
    conn.execute('DROP TABLE sample_map')
    return frame


def gene_symbols(conn: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    """gene_id, gene_id_name (the __genes name), symbol (feature_name when present)."""
    has_varcat = conn.execute(
        "SELECT count(*) FROM information_schema.columns WHERE table_catalog='ds' "
        "AND table_name='__varcat' AND column_name='feature_name'").fetchone()[0] > 0
    genes = conn.execute('SELECT gene_id, gene_name FROM __genes ORDER BY gene_id').df()
    if has_varcat:
        feature = conn.execute('SELECT gene_id, feature_name FROM __varcat').df()
        genes = genes.merge(feature, on='gene_id', how='left')
        looks_ensembl = genes['gene_name'].astype(str).str.match(r'^ENS[A-Z]*G\d+')
        genes['symbol'] = np.where(looks_ensembl & genes['feature_name'].notna(),
                                   genes['feature_name'], genes['gene_name'])
        genes = genes.drop(columns=['feature_name'])
    else:
        genes['symbol'] = genes['gene_name']
    return genes


def composition_test(proportions: pd.Series, design: pd.DataFrame, facet: str
                     ) -> Optional[float]:
    """p-value of the donor-level proportion of this cell type against the facet.

    Two-level facets: Mann-Whitney U. Numeric facets (Braak, age): Spearman. Exploratory, uncorrected.
    """
    from scipy import stats
    joined = design[['facet_value']].join(proportions.rename('proportion'), how='inner').dropna()
    if len(joined) < 4:
        return None
    if facet in NUMERIC_FACETS:
        if joined['facet_value'].nunique() < 2 or joined['proportion'].nunique() < 2:
            return None
        return float(stats.spearmanr(joined['facet_value'], joined['proportion']).pvalue)
    group_a = joined.loc[joined['facet_value'] == 0.0, 'proportion']
    group_b = joined.loc[joined['facet_value'] == 1.0, 'proportion']
    if len(group_a) < 2 or len(group_b) < 2:
        return None
    return float(stats.mannwhitneyu(group_a, group_b, alternative='two-sided').pvalue)


def split_by_design(donor_table: pd.DataFrame, donors: Iterable[str], design: Dict[str, Any]
                    ) -> List[Tuple[Optional[str], List[str]]]:
    """Replicates of one stratum grouped by timepoint and graft line (one ``app_nlgf`` unit per group).

    The amyloid response grows with age and depends on the grafted line, so a genotype contrast must not average over
    them. Without a declared ``timepoint_column`` or ``graft_line_column`` there is one group (label None). Replicates
    without a value for a declared column are left out. Labels read ``timepoint=6m|line=APOE33``.
    """
    roles = [(role, name) for role, name in (('timepoint', 'timepoint'), ('line', 'graft_line')) if design.get(name)]
    members = donor_table[donor_table['donor'].isin(set(donors))]
    if not roles:
        return [(None, list(members['donor']))]
    groups: List[Tuple[Optional[str], List[str]]] = []
    known = members.dropna(subset=[column for _, column in roles])
    for key, frame in known.groupby([column for _, column in roles], sort=True):
        key = key if isinstance(key, tuple) else (key,)
        label = '|'.join(f'{role}={value}' for (role, _), value in zip(roles, key))
        groups.append((label, list(frame['donor'])))
    return groups or [(None, [])]


CONTROL_BASES = ('wt_host', 'humanised_app_host', 'other')


def app_nlgf_design_from_md(md_yaml: Dict[str, Any]) -> Dict[str, Any]:
    """The ``app_nlgf`` design of a dataset ``.md``: ``control_basis`` and the obs columns that stratify or adjust.

    ``control_basis`` (top-level key; ``wt_host``, ``humanised_app_host`` or ``other``) says what the control
    animal is. ``app_nlgf_design`` names the animal-level obs columns that must not be averaged over:
    ``timepoint_column`` and ``graft_line_column`` stratify (one unit per value combination),
    ``covariate_columns`` (injection arm, village) enter as a factor and make the unit untestable when
    confounded with the genotype.

    Raises:
        ValueError: unknown ``control_basis`` or a malformed ``app_nlgf_design``.
    """
    basis = md_yaml.get('control_basis')
    if basis is not None and basis not in CONTROL_BASES:
        raise ValueError(f'control_basis {basis!r} is not one of {", ".join(CONTROL_BASES)}')
    raw = md_yaml.get('app_nlgf_design') or {}
    if not isinstance(raw, dict):
        raise ValueError('app_nlgf_design must be a mapping')
    unknown = set(raw) - {'timepoint_column', 'graft_line_column', 'covariate_columns'}
    if unknown:
        raise ValueError(f'app_nlgf_design has unknown keys {sorted(unknown)}')
    covariates = raw.get('covariate_columns') or []
    if isinstance(covariates, str):
        covariates = [covariates]
    return {'control_basis': basis, 'timepoint': raw.get('timepoint_column'), 'graft_line': raw.get('graft_line_column'),
            'covariates': list(covariates)}


def design_columns_of(design: Dict[str, Any]) -> List[str]:
    """All obs columns named by an ``app_nlgf`` design."""
    return [c for c in [design.get('timepoint'), design.get('graft_line'), *design.get('covariates', [])] if c]


def catalog_entries(store_root: Path) -> Dict[str, H5adEntry]:
    """``db_id -> entry`` of every catalogued dataset (``h5adstore.iter_catalog_entries``, GitLab #90): the walk and
    id rule of ant-serve, no ``_`` folders, no ``static/`` or store-root documents. Inactive datasets are included,
    so ``--db-id`` can still name one; ``run --all`` takes ``active_ids`` of it."""
    return {entry.db_id: entry for entry in iter_catalog_entries(store_root, include_inactive=True)}


def active_ids(entries: Dict[str, H5adEntry]) -> List[str]:
    """Sorted ids of the entries without an ``.inactive`` sidecar (the datasets ant-serve serves)."""
    return sorted(db_id for db_id, entry in entries.items() if not entry.md_path.with_suffix('.inactive').exists())


def md_file_sha256(md_path: Path) -> str:
    """sha256 of the dataset .md file (front matter incl. the api mapping).

    ``dataset_sha256`` in the manifest is the h5ad content hash and does not change
    when the mapping changes; this one does, so a stale output can be detected.
    """
    return hashlib.sha256(Path(md_path).read_bytes()).hexdigest()


def git_head(path: Path) -> Optional[str]:
    try:
        return subprocess.run(['git', '-C', str(path), 'rev-parse', 'HEAD'], capture_output=True,
                              text=True, check=True).stdout.strip()
    except Exception:
        return None


def facet_notes_from_md(md_yaml: Dict[str, Any]) -> Dict[str, str]:
    """Per-dataset definition notes of facets (``facet_notes`` in the .md front matter).

    A dataset can state how one of its facets was defined, for example that
    ant_disease is a pathologic proxy and not a clinical diagnosis. The notes
    are copied into the run manifest so the result page can show them next to
    the model. Keys are facet names with or without the ``ant_`` prefix.

    Args:
        md_yaml: Parsed front matter of the dataset .md.

    Returns:
        ``{facet_name: note}`` (names without the ``ant_`` prefix, empty and
        non-string entries dropped). Empty dict when the key is absent.
    """
    raw = md_yaml.get('facet_notes')
    if not isinstance(raw, dict):
        return {}
    notes: Dict[str, str] = {}
    for name, note in raw.items():
        if isinstance(note, str) and note.strip():
            key = str(name)
            notes[key[4:] if key.startswith('ant_') else key] = ' '.join(note.split())
    return notes


def disease_basis_of(md_yamls: Iterable[Dict[str, Any]]) -> Optional[str]:
    """The ``disease_basis`` of a dataset (or of the member files of a pool).

    One value when all given ``.md`` agree, ``mixed`` when they differ, None
    when none declares it. Values: nia_reagan, braak_cerad, adnc, clinical_dx, author_dx.
    """
    values = {md.get('disease_basis') for md in md_yamls}
    values.discard(None)
    if not values:
        return None
    return values.pop() if len(values) == 1 else 'mixed'


def _json_default(value: Any) -> Any:
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        return None if np.isnan(value) else float(value)
    if isinstance(value, (np.bool_,)):
        return bool(value)
    if isinstance(value, (set, tuple)):
        return list(value)
    return str(value)


def load_average() -> float:
    return os.getloadavg()[0]


def wait_for_load(max_load: float, poll_seconds: int = 60) -> None:
    while load_average() > max_load:
        print(f'  load {load_average():.1f} > {max_load}, sleeping {poll_seconds}s', file=sys.stderr)
        time.sleep(poll_seconds)


def default_store_root() -> Path:
    from config import get_data_folder  # type: ignore
    return get_data_folder()

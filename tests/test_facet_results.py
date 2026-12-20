"""Donor-level facet test results: lib/facet_results.py, the ant-serve
endpoints over it, the MCP tools and the config helpers.

The results are small fixture files written in the layout ant-facet-test and
ant-facet-test-modules use (``<results>/<group>/<stem>.facet_tests.parquet``
and friends). The ant-serve endpoints are extracted with ``ast`` (the server
is a single-file uv script with heavy imports) and run on a FastAPI app with
a fake registry.
"""
from __future__ import annotations

import ast
import json
import logging
import os
import threading
import time
from pathlib import Path
from threading import Lock
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import duckdb
import pandas as pd
import pytest
from collections import OrderedDict
from urllib.parse import urlencode

import config
import dataset_access
import donor_variability
import facet_donor_values as donor_values
import plotting
import facet_results as fr
import facet_rules
import facet_scopes
import gene_classes
import gene_detection
from facet_module_results import (DIRECTIONLESS_NOTE, ModuleResults, default_directionless, directionless_reason, module_card_forest,
                                  quality_flags)
from modality import modality_of_metadata
from facet_aliases import canonical_facet

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVE_PATH = REPO_ROOT / 'bin' / 'api' / 'ant-serve'
MCP_PATH = REPO_ROOT / 'bin' / 'api' / 'ant-mcp'

GENES = ['XIST', 'RPS4Y1', 'DDX3Y', 'UTY', 'PTPRG', 'APOE', 'GENE7', 'GENE8']


# ── fixtures ─────────────────────────────────────────────────────────────────

MOUSE_GENES = ['Xist', 'Trem2', 'Apoe', 'Cd9', 'Gene7', 'Gene8']


def _gene_rows(db_id: str, facet: str, cell_type: str, effects: Dict[str, Tuple[float, Optional[float]]],
               descriptive: bool = False, levels=('f', 'm'), donors=(10, 8), genes=None,
               scope: Optional[str] = None) -> List[Dict[str, Any]]:
    rows = []
    genes = genes or GENES
    for gene in genes:
        logfc, q_value = effects.get(gene, (0.01, 0.9))
        rows.append({
            'db_id': db_id, 'dataset': db_id.split('/')[1], 'gene_id': genes.index(gene),
            'logFC': logfc, 'se': 0.1,
            'ci_low': None if descriptive else logfc - 0.2, 'ci_high': None if descriptive else logfc + 0.2,
            't': None if descriptive else 2.0, 'p_value': None if descriptive else (q_value or 0.5) / 2,
            'q_value': None if descriptive else q_value, 'ave_expr': 4.0, 'df_total': 20.0,
            'p_treat': None if descriptive else (q_value or 0.5) ** 2,
            'q_treat': None if descriptive else q_value, 'tau_log2': 0.1375,
            'n_donors_ref': None if facet == 'braak' else float(donors[0]),
            'n_donors_test': None if facet == 'braak' else float(donors[1]),
            'contrast': {'sex': 'm_vs_f', 'braak': 'braak_per_unit', 'disease': 'AD_vs_control',
                         'apoe_carrier': 'e4_carrier_vs_noncarrier', 'age': 'age_per_decade',
                         'app_nlgf': 'nlgf_vs_control'}[facet],
            'level_ref': None if facet == 'braak' else levels[0],
            'level_test': None if facet == 'braak' else levels[1],
            'n_donors': sum(donors), 'facet': facet, 'cell_type': cell_type,
            'celltype_source': 'constant_all_cells', 'n_lt5': descriptive, 'descriptive_only': descriptive,
            'batch_used': False, 'batch_confounded': False, 'covariates': 'age,pmi' if facet == 'sex' else 'sex,age,pmi',
            'composition_p': 0.01 if facet == 'braak' else 1.0, 'composition_flag': facet == 'braak',
            'provisional': facet == 'disease', 'gene': gene, 'multi_tissue_donors': 0,
            **({'facet_scope': scope} if scope else {}),
        })
    return rows


def _module_rows(db_id: str, facet: str, cell_type: str) -> List[Dict[str, Any]]:
    rows = []
    for method, source in (('cell_mean', 'geneset'), ('pseudobulk', 'gene_list')):
        for index, module in enumerate(('modA', 'modB', 'modC')):
            q_param = 0.01 if module == 'modA' else 0.5
            q_perm = 0.2 if module == 'modA' else (0.03 if module == 'modB' else 0.6)
            rows.append({
                'db_id': db_id, 'dataset': db_id.split('/')[1], 'source': source, 'catalog': 'Study/Exp',
                'module': module, 'estimate': 0.1 * (index + 1), 'se': 0.02, 't': 3.0, 'df': 15.0,
                'p_param': q_param / 3, 'ci_low': 0.0, 'ci_high': 0.3, 'residual_sd': 0.1, 'score_sd': 0.2,
                'std_effect': 0.5 * (index + 1), 'p_perm': q_perm / 3, 'n_perm_effective': 1000,
                'q_param': q_param, 'q_perm': q_perm, 'min_score_coverage': 1.0, 'method': method,
                'facet': facet, 'cell_type': cell_type, 'celltype_source': 'constant_all_cells',
                'contrast': 'm_vs_f', 'level_ref': 'f', 'level_test': 'm', 'n_donors_ref': 10.0,
                'n_donors_test': 8.0, 'n_donors': 18, 'n_lt5': False, 'descriptive_only': False,
                'batch_used': False, 'batch_confounded': False, 'covariates': 'age,pmi',
                'composition_p': 1.0, 'composition_flag': False, 'provisional': False,
                'n_control_genes': None, 'n_genes_requested': 20, 'n_genes_found': 18,
                'no_counts': False, 'multi_tissue_donors': 0,
            })
    return rows


def _gene_manifest(db_id: str, group: str, stem: str, units: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        'tool': 'ant-facet-test/1.0', 'db_id': db_id, 'group': group, 'file': stem,
        'dataset_sha256': 'abc123', 'timestamp_utc': '2026-10-04T11:15:47+00:00', 'seed': 20261004,
        'anthive4_git': 'deadbeef', 'h5adstore_git': 'cafe',
        'parameters': {'min_cells_per_sample': 10, 'min_donors_dataset': 6, 'min_donors_per_level': 3,
                       'n_lt5_threshold': 5, 'numeric_min_donors_for_p': 10, 'min_donors_for_age_pmi': 15,
                       'min_covariate_coverage': 0.9,
                       'normalisation': 'edgeR calcNormFactors TMM + limma voom',
                       'gene_filter': 'edgeR filterByExpr(design) defaults',
                       'eBayes': 'limma eBayes defaults (trend=FALSE, robust=FALSE)'},
        'r_versions': {'R': 'R 4.4.3', 'limma': '3.62.1', 'edgeR': '4.4.0'},
        'counts_layer': 'UMIs', 'batch_column': None, 'n_cells': 1000, 'n_donors': 18,
        'units': units, 'status': 'done',
    }


def _unit(facet: str, cell_type: str, status: str = 'ok', **extra) -> Dict[str, Any]:
    record = {'facet': facet, 'cell_type': cell_type, 'celltype_source': 'constant_all_cells',
              'status': status, 'level_counts': {'f': 10, 'm': 8}, 'n_lt5': False, 'batch_used': False,
              'batch_confounded': False, 'covariates': ['age', 'pmi'], 'covariates_omitted': [],
              'n_donors_analysed': 18, 'n_donors_dropped_covariate': 0, 'composition_p': 1.0,
              'composition_flag': False, 'n_cells_in_stratum': 900, 'n_genes_tested': len(GENES),
              'n_sig_q05': 3}
    record.update(extra)
    return record


@pytest.fixture
def results(tmp_path: Path) -> Path:
    """Two tested datasets in two cohorts, one skipped by the run log, one
    without anything, plus the cohort table."""
    root = tmp_path / '_facet_tests'
    group = root / 'G1'
    group.mkdir(parents=True)
    rows = (_gene_rows('G1/ds1', 'sex', 'microglial cell',
                       {'XIST': (-9.0, 1e-20), 'RPS4Y1': (7.0, 1e-15), 'DDX3Y': (5.0, 1e-6), 'UTY': (4.0, 1e-4)})
            + _gene_rows('G1/ds1', 'braak', 'microglial cell', {'PTPRG': (0.5, 0.001), 'APOE': (-0.3, 0.02)},
                         donors=(18, 0)))
    pd.DataFrame(rows).to_parquet(group / 'ds1.facet_tests.parquet')
    pd.DataFrame(_module_rows('G1/ds1', 'sex', 'microglial cell')).to_parquet(group / 'ds1.facet_module_tests.parquet')
    braak_unit = _unit('braak', 'microglial cell', covariates=['sex', 'age', 'pmi'],
                       level_counts={'n_donors': 18, 'braak_min': 0, 'braak_max': 6, 'n_distinct': 6},
                       composition_p=0.01, composition_flag=True)
    (group / 'ds1.facet_run_manifest.json').write_text(json.dumps(_gene_manifest('G1/ds1', 'G1', 'ds1', [
        _unit('sex', 'microglial cell'),
        braak_unit,
        _unit('disease', 'microglial cell', status='level with < 3 donors (control=2, AD=16)'),
    ])))
    module_manifest = _gene_manifest('G1/ds1', 'G1', 'ds1', [
        _unit('sex', 'microglial cell', n_modules_cell_mean_geneset=3, n_sig_q05_param_cell_mean_geneset=1,
              n_sig_q05_perm_cell_mean_geneset=1)])
    module_manifest.update(tool='ant-facet-test-modules/1.0', versions={'python': '3.11'}, sources=['geneset'],
                           no_counts=False, parameters={**module_manifest['parameters'], 'n_permutations': 1000,
                                                        'permutation': 'labels shuffled',
                                                        'bh_family': '(dataset, stratum, facet, method)'})
    (group / 'ds1.facet_module_run_manifest.json').write_text(json.dumps(module_manifest))
    # second dataset, other cohort: braak, PTPRG up again, descriptive sex unit
    group2 = root / 'G2'
    group2.mkdir()
    rows2 = (_gene_rows('G2/ds2', 'braak', 'microglial cell', {'PTPRG': (0.4, 0.01), 'APOE': (0.2, 0.03)},
                        donors=(30, 0))
             + _gene_rows('G2/ds2', 'sex', 'microglial cell', {}, descriptive=True, donors=(3, 9)))
    pd.DataFrame(rows2).to_parquet(group2 / 'ds2.facet_tests.parquet')
    (group2 / 'ds2.facet_run_manifest.json').write_text(json.dumps(_gene_manifest('G2/ds2', 'G2', 'ds2', [
        _unit('braak', 'microglial cell', covariates=['sex'], n_donors_analysed=30,
              level_counts={'n_donors': 30, 'braak_min': 1, 'braak_max': 6, 'n_distinct': 5}),
        _unit('sex', 'microglial cell', n_lt5=True, level_counts={'f': 3, 'm': 9}, covariates=[],
              covariates_omitted=['pmi'], n_donors_analysed=12),
    ])))
    # extra dataset: a mouse in vivo dataset (own facet scope), sex and App NL-G-F, mouse gene symbols
    group4 = root / 'M1'
    group4.mkdir()
    rows4 = (_gene_rows('M1/mus', 'sex', 'microglial cell', {'Xist': (-8.0, 1e-12)}, genes=MOUSE_GENES,
                        scope='xenograft_human_in_mouse')
             + _gene_rows('M1/mus', 'app_nlgf', 'microglial cell', {'Trem2': (1.2, 1e-5), 'Cd9': (0.9, 0.001)},
                          levels=('control', 'nlgf'), donors=(5, 5), genes=MOUSE_GENES, scope='xenograft_human_in_mouse'))
    pd.DataFrame(rows4).to_parquet(group4 / 'mus.facet_tests.parquet')
    manifest4 = _gene_manifest('M1/mus', 'M1', 'ds4', [
        _unit('sex', 'microglial cell', facet_scope='xenograft_human_in_mouse'),
        _unit('app_nlgf', 'microglial cell', facet_scope='xenograft_human_in_mouse', n_lt5=True, small_sample=True,
              descriptive_only=False, level_counts={'control': 5, 'nlgf': 5}, covariates=['sex'],
              n_donors_analysed=10)])
    manifest4.update(tool='ant-facet-test/3.0', facet_scope='xenograft_human_in_mouse', replicate_unit='animal',
                     replicate_column='mouse_id')
    (group4 / 'mus.facet_run_manifest.json').write_text(json.dumps(manifest4))
    (root / 'run_2026-10-04.log').write_text('[skip] G3/ds3: no raw counts layer served\n[done] G1/ds1: 2/3 units\n')
    (root / fr.COHORT_TABLE_NAME).write_text(
        'status\tcohort\tcell_class\trole\tdb_id\trule_from_audit_8_3\n'
        'DRAFT\tCohortA (shared donors)\tmicroglia\tanchor\tG1/ds1\tanchor\n'
        'DRAFT\tCohortB\tmicroglia\tanchor\tG2/ds2\tanchor\n'
        'DRAFT\tCohortB\tmicroglia\tsupplement, only donors absent\tG2/ds9\tsupplement\n'
        'DRAFT\tMouseLab1\tmicroglia\tanchor\tM1/mus\tanchor\n')
    return root


DATASETS = [{'db_id': 'G1/ds1', 'group_folder': 'G1', 'stem': 'ds1', 'title': 'Dataset one'},
            {'db_id': 'G2/ds2', 'group_folder': 'G2', 'stem': 'ds2', 'title': 'Dataset two'},
            {'db_id': 'G3/ds3', 'group_folder': 'G3', 'stem': 'ds3'}]


# ── lib: summary, rows, model ────────────────────────────────────────────────

def test_summary_units_flags_and_counts(results):
    reader = fr.FacetResults(results)
    summary = reader.summary('G1/ds1', 'G1', 'ds1', current_sha256='abc123')
    assert summary['status'] == 'tested'
    assert summary['dataset_changed'] is False
    by_facet = {u['facet']: u for u in summary['units']}
    assert set(by_facet) == {'sex', 'braak', 'disease'}
    sex = by_facet['sex']
    assert sex['tested'] and sex['contrast'] == 'm_vs_f'
    assert (sex['level_ref'], sex['level_test'], sex['n_donors_ref'], sex['n_donors_test']) == ('f', 'm', 10, 8)
    # n_up / n_down: the q < 0.05 genes split by the sign of logFC (XIST down; RPS4Y1, DDX3Y, UTY up)
    assert sex['genes'] == {'n_tested': len(GENES), 'n_q05': 4, 'n_up': 3, 'n_down': 1}
    assert {k: by_facet['braak']['genes'][k] for k in ('n_q05', 'n_up', 'n_down')} == {'n_q05': 2, 'n_up': 1, 'n_down': 1}
    methods = {(m['method'], m['source']): m for m in sex['modules']}
    # n_q05 follows the replication rule (facet_module_results.select_p): df 15 < 30, so the permutation q decides
    # (modB only); n_up / n_down split those by the sign of std_effect
    assert methods[('cell_mean', 'geneset')] == {'method': 'cell_mean', 'source': 'geneset', 'n_modules': 3,
                                                 'n_q05_param': 1, 'n_q05_perm': 1, 'n_q05': 1, 'n_up': 1, 'n_down': 0}
    assert methods[('pseudobulk', 'gene_list')]['n_q05_perm'] == 1
    assert by_facet['braak']['flags']['composition_flag'] is True
    assert by_facet['braak']['level_counts']['braak_max'] == 6
    disease = by_facet['disease']
    assert not disease['tested'] and disease['reason'].startswith('level with < 3 donors')
    assert disease['flags']['provisional'] is True
    assert summary['runs']['genes']['seed'] == 20261004
    assert summary['runs']['modules']['n_permutations'] == 1000
    assert summary['cohort']['cohort_label'] == 'CohortA' and summary['cohort']['counted']
    assert reader.summary('G1/ds1', 'G1', 'ds1', current_sha256='other')['dataset_changed'] is True


def test_model_object_from_manifest(results):
    summary = fr.FacetResults(results).summary('G1/ds1', 'G1', 'ds1')
    braak = next(u for u in summary['units'] if u['facet'] == 'braak')
    model = braak['model']
    assert model['genes']['formula'] == 'expression ~ braak + sex + age_z + pmi_z'
    assert 'filterByExpr' in model['genes']['method'] and 'voom' in model['genes']['method']
    assert model['genes']['multiple_testing'].startswith('Benjamini-Hochberg')
    assert model['genes']['tool'] == 'ant-facet-test/1.0' and model['genes']['run_date'] == '2026-10-04'
    assert 'fewer than 10 cells' in model['genes']['unit_of_analysis']
    assert 'per Braak stage' in model['facet_term']
    batch = next(c for c in model['genes']['covariates'] if c['name'] == 'batch')
    assert batch['status'] == 'not used' and 'no donor-level batch column' in batch['reason']
    assert model['modules'] is None  # the module run has no braak unit
    sex = next(u for u in summary['units'] if u['facet'] == 'sex')
    assert sex['model']['genes']['formula'] == 'expression ~ sex + age_z + pmi_z'
    assert sex['model']['modules']['formula'] == 'score ~ sex + age_z + pmi_z'
    assert sex['model']['modules']['multiple_testing'] == '(dataset, stratum, facet, method)'
    assert 'pseudobulk' in sex['model']['modules']['unit_of_analysis']


def test_model_carries_dataset_facet_note(results):
    manifest_path = results / 'G1' / 'ds1.facet_run_manifest.json'
    manifest = json.loads(manifest_path.read_text())
    manifest['facet_notes'] = {'disease': 'pathologic AD proxy, not a clinical diagnosis'}
    manifest_path.write_text(json.dumps(manifest))
    summary = fr.FacetResults(results).summary('G1/ds1', 'G1', 'ds1')
    braak = next(u for u in summary['units'] if u['facet'] == 'braak')
    assert braak['model']['facet_note'] is None
    assert 'Dataset definition' not in braak['model']['facet_term']
    disease = next(u for u in summary['units'] if u['facet'] == 'disease')
    assert disease['model']['facet_note'] == 'pathologic AD proxy, not a clinical diagnosis'
    assert disease['model']['facet_term'].startswith('AD vs control')
    assert disease['model']['facet_term'].endswith('Dataset definition: pathologic AD proxy, not a clinical diagnosis')


def test_model_reasons_for_left_out_covariates(results):
    summary = fr.FacetResults(results).summary('G2/ds2', 'G2', 'ds2')
    sex = next(u for u in summary['units'] if u['facet'] == 'sex')
    rows = {c['name']: c for c in sex['model']['genes']['covariates']}
    # 12 donors: age is skipped silently by the tool below 15 donors
    assert rows['age']['status'] == 'not used' and 'fewer than 15 donors' in rows['age']['reason']
    assert rows['pmi']['status'] == 'dropped'
    assert sex['flags']['descriptive_only'] is True
    assert sex['model']['genes']['formula'] == 'expression ~ sex'


def test_model_reads_not_recorded_for_unknown_tool(results):
    manifest_path = results / 'G1' / 'ds1.facet_run_manifest.json'
    manifest = json.loads(manifest_path.read_text())
    manifest['tool'] = 'ant-facet-test/9.9'
    del manifest['parameters']['gene_filter']
    manifest_path.write_text(json.dumps(manifest))
    summary = fr.FacetResults(results).summary('G1/ds1', 'G1', 'ds1')
    sex = next(u for u in summary['units'] if u['facet'] == 'sex')
    assert sex['model']['genes']['multiple_testing'] == fr.NOT_RECORDED
    assert 'filterByExpr' not in sex['model']['genes']['method']


def test_sex_positive_control(results):
    reader = fr.FacetResults(results)
    sex = next(u for u in reader.summary('G1/ds1', 'G1', 'ds1')['units'] if u['facet'] == 'sex')
    control = sex['sex_control']
    assert control['status'] == 'passed'
    assert control['n_y_up_q01'] == 3 and control['n_y_tested'] == 3
    sex2 = next(u for u in reader.summary('G2/ds2', 'G2', 'ds2')['units'] if u['facet'] == 'sex')
    assert sex2['sex_control']['status'] == 'not assessable'  # descriptive only: no q


def test_not_tested_reasons(results):
    reader = fr.FacetResults(results)
    skipped = reader.summary('G3/ds3', 'G3', 'ds3')
    assert skipped['status'] == 'not_tested' and skipped['reason'] == 'no raw counts layer served'
    missing = reader.summary('G9/none', 'G9', 'none')
    assert missing['status'] == 'not_run' and missing['units'] == []
    (results / 'G4').mkdir()
    manifest = _gene_manifest('G4/ds4', 'G4', 'ds4', [])
    manifest.update(status='skipped', reason='4 donors (< 6)')
    (results / 'G4' / 'ds4.facet_run_manifest.json').write_text(json.dumps(manifest))
    assert reader.summary('G4/ds4', 'G4', 'ds4')['reason'] == '4 donors (< 6)'


def test_partial_files_count_as_not_available(results):
    reader = fr.FacetResults(results)
    (results / 'G1' / 'ds1.facet_tests.parquet').write_bytes(b'PAR1 truncated')
    (results / 'G1' / 'ds1.facet_module_run_manifest.json').write_text('{"units": [')
    summary = reader.summary('G1/ds1', 'G1', 'ds1')
    assert summary['files']['genes'] is False
    assert reader.gene_rows('G1', 'ds1') is None
    # the module rows still answer
    frame, n_matching = reader.module_rows('G1', 'ds1', q=1)
    assert n_matching == 6


def test_gene_rows_filters_sort_and_limit(results):
    reader = fr.FacetResults(results)
    frame, n_matching = reader.gene_rows('G1', 'ds1', facet='sex', cell_type='microglial cell')
    assert n_matching == 4
    assert list(frame['gene']) == ['XIST', 'RPS4Y1', 'DDX3Y', 'UTY']  # q ascending
    frame, _ = reader.gene_rows('G1', 'ds1', facet='sex', q=1, sort='effect', limit=2)
    assert list(frame['gene']) == ['XIST', 'RPS4Y1'] and len(frame) == 2
    frame, n_matching = reader.gene_rows('G1', 'ds1', facet='braak', gene='ptprg', q=1)
    assert n_matching == 1 and frame.loc[0, 'logFC'] == pytest.approx(0.5)
    # q < 1 drops descriptive-only rows (q NULL); q = 1 keeps them
    assert reader.gene_rows('G2', 'ds2', facet='sex')[1] == 0
    assert reader.gene_rows('G2', 'ds2', facet='sex', q=1)[1] == len(GENES)
    with pytest.raises(fr.FacetResultsError):
        reader.gene_rows('G1', 'ds1', sort='bogus')


def test_module_rows_q_by_and_method(results):
    reader = fr.FacetResults(results)
    _, either = reader.module_rows('G1', 'ds1', facet='sex')
    _, by_param = reader.module_rows('G1', 'ds1', q_by='param')
    _, by_perm = reader.module_rows('G1', 'ds1', q_by='perm')
    assert (either, by_param, by_perm) == (4, 2, 2)
    frame, n_matching = reader.module_rows('G1', 'ds1', method='pseudobulk', q=1, sort='effect')
    assert n_matching == 3 and set(frame['method']) == {'pseudobulk'}
    assert list(frame['module']) == ['modC', 'modB', 'modA']
    with pytest.raises(fr.FacetResultsError):
        reader.module_rows('G1', 'ds1', q_by='nope')


def test_records_are_json_safe(results):
    frame, _ = fr.FacetResults(results).gene_rows('G2', 'ds2', facet='sex', q=1)
    rows = fr.records(frame)
    assert rows[0]['q_value'] is None and rows[0]['ci_low'] is None
    json.dumps(rows)


def test_volcano_png_and_descriptive_unit(results):
    reader = fr.FacetResults(results)
    png = reader.volcano_png('G1', 'ds1', 'sex', 'microglial cell')
    assert png[:8] == b'\x89PNG\r\n\x1a\n'
    assert reader.volcano_png('G2', 'ds2', 'sex', 'microglial cell') is None
    assert reader.volcano_png('G9', 'none', 'sex', 'x') is None


def test_cache_follows_file_changes(results):
    reader = fr.FacetResults(results)
    assert reader.gene_rows('G1', 'ds1', facet='sex')[1] == 4
    path = results / 'G1' / 'ds1.facet_tests.parquet'
    frame = pd.read_parquet(path)
    frame.loc[frame['gene'] == 'UTY', 'q_value'] = 0.9
    frame.to_parquet(path)
    os.utime(path, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns + 10_000_000))
    assert reader.gene_rows('G1', 'ds1', facet='sex')[1] == 3


# ── lib: cohorts, replication, recurring genes, overview ─────────────────────

def test_cohort_table_roles(results):
    cohorts = fr.FacetResults(results).cohorts()
    assert cohorts['G1/ds1']['cohort_label'] == 'CohortA' and cohorts['G1/ds1']['counted']
    assert cohorts['G2/ds9']['counted'] is False  # supplement
    assert cohorts['G2/ds2']['status'] == 'DRAFT'


def _require_exclusion(results: Path, applied: bool) -> None:
    """G2/ds2 shares persons with another counted cohort (column ``donor_exclusion``);
    ``applied`` writes the manifest block of a counted run that dropped them."""
    table = results / fr.COHORT_TABLE_NAME
    lines = table.read_text().splitlines()
    out = [lines[0] + '\tdonor_exclusion']
    for line in lines[1:]:
        out.append(line + ('\tpersons of CohortA' if '\tG2/ds2\t' in line else '\t'))
    table.write_text('\n'.join(out) + '\n')
    manifest_path = results / 'G2' / 'ds2.facet_run_manifest.json'
    manifest = json.loads(manifest_path.read_text())
    if applied:
        manifest['donor_exclusion'] = {'variant': 'counted', 'counted': True, 'n_donors_before': 40,
                                       'n_donors_excluded': 10, 'n_donors_after': 30,
                                       'rule': {'reason': 'persons of CohortA'}}
    manifest_path.write_text(json.dumps(manifest))


def test_required_donor_exclusion_missing_means_not_counted(results):
    _require_exclusion(results, applied=False)
    engine = fr.FacetResults(results)
    summary = engine.summary('G2/ds2', 'G2', 'ds2')
    assert summary['cohort']['counted'] is False and summary['cohort']['exclusion_missing'] is True
    card = engine.gene_effects('braak', 'PTPRG', DATASETS)
    rep = card['replication'][0]
    assert rep['cohorts_tested'] == 1 and rep['badge'].startswith('one cohort')
    unit = [u for u in card['units'] if u['db_id'] == 'G2/ds2'][0]
    assert unit['counted'] is False and 'donor exclusion' in unit['not_counted_reason']


def test_required_donor_exclusion_applied_counts_and_is_described(results):
    _require_exclusion(results, applied=True)
    engine = fr.FacetResults(results)
    summary = engine.summary('G2/ds2', 'G2', 'ds2')
    assert summary['cohort']['counted'] is True and summary['cohort']['donor_exclusion_applied'] is True
    assert summary['donor_exclusion']['genes']['n_donors_excluded'] == 10
    unit = [u for u in summary['units'] if u['facet'] == 'braak'][0]
    assert unit['model']['donors']['exclusion'] == '10 of 40 donors left out: persons of CohortA'
    rep = engine.gene_effects('braak', 'PTPRG', DATASETS)['replication'][0]
    assert rep['cohorts_tested'] == 2


def test_supplementary_all_donors_run_is_reported_not_served(results):
    folder = results / 'G2' / fr.SUPPLEMENTARY_DIRNAME
    folder.mkdir()
    (folder / 'ds2.facet_run_manifest.json').write_text(json.dumps(
        {'status': 'done', 'n_donors': 40, 'n_cells': 1000, 'timestamp_utc': '2026-10-05T10:00:00+00:00'}))
    summary = fr.FacetResults(results).summary('G2/ds2', 'G2', 'ds2')
    assert summary['supplementary_all_donors']['counted'] is False
    assert summary['supplementary_all_donors']['n_donors'] == 40
    assert fr.FacetResults(results).summary('G1/ds1', 'G1', 'ds1')['supplementary_all_donors'] is None


def test_gene_effects_card_and_replication(results):
    card = fr.FacetResults(results).gene_effects('braak', 'PTPRG', DATASETS)
    assert card['facet']['effect_unit'] == 'log2 fold change per Braak stage'
    assert card['n_units'] == 2
    rep = card['replication'][0]
    assert (rep['cohorts_tested'], rep['cohorts_sig_same_sign'], rep['direction']) == (2, 2, 'up')
    assert rep['legacy_badge'] == 'replicates in 2 of 2 independent cohorts (up)'
    assert (rep['m'], rep['k'], rep['replicated'], rep['r_direction']) == (2, 2, True, 'up')
    assert rep['r_value'] < 0.05 and rep['badge'].startswith('replicated in at least 2 of 2 cohorts (up): r = ')
    assert {a['db_id'] for a in rep['anchors']} == {'G1/ds1', 'G2/ds2'}
    unit = card['units'][0]
    assert unit['model'].startswith('expression ~ braak') and unit['significant']
    assert card['definition'] == fr.REPLICATION_DEFINITION
    apoe = fr.FacetResults(results).gene_effects('braak', 'apoe', DATASETS)
    assert apoe['replication'][0]['sign_discordant'] is True
    assert 'sign discordant' in apoe['replication'][0]['legacy_badge']
    assert apoe['replication'][0]['replicated'] is False
    assert apoe['replication'][0]['badge'].startswith('not replicated: r = ')
    missing = fr.FacetResults(results).gene_effects('braak', 'NOPE', DATASETS)
    assert missing['units'] == [] and missing['replication'] == []


def test_replication_single_cohort_and_uncounted():
    rows = pd.DataFrame({'counted': [True, False], 'descriptive_only': [False, False],
                         'cohort': ['A', 'B'], 'q_value': [0.01, 0.001], 'logFC': [1.0, 1.0]})
    rep = fr.FacetResults._replication(rows)
    assert rep['cohorts_tested'] == 1
    assert rep['legacy_badge'] == 'one cohort, not replicated (q < 0.05, up)'
    assert rep['badge'].endswith('(no treat statistics in this run: re-run ant-facet-test)')


def test_apoe_locus_note_only_for_apoe4_carrier(results):
    reader = fr.FacetResults(results)
    assert fr.APOE_LOCUS_NOTE not in reader.gene_effects('braak', 'APOE', DATASETS)['notes']
    card = reader.gene_effects('apoe4_carrier', 'APOE', DATASETS)
    assert fr.APOE_LOCUS_NOTE in card['notes'] and card['apoe_locus']


def test_recurring_genes(results):
    out = fr.FacetResults(results).recurring_genes('braak', DATASETS)
    assert out['cell_type'] == 'microglia' and out['cohorts_in_cell_type'] == 2
    assert out['labels'] == ['microglial cell'] and out['cl_id'] == 'CL:0000129'
    top = out['rows'][0]
    assert top['gene'] == 'PTPRG' and top['cohorts_sig_same_sign'] == 2 and top['direction'] == 'up'
    assert top['k'] == 2 and top['m'] == 2 and top['replicated'] and top['r_value'] < 0.05
    assert out['n_replicated'] == 1 and out['n_genes_in_family'] == len(GENES)
    assert all(r['gene'] != 'APOE' for r in out['rows'])  # discordant: not replicated


def test_facet_overview_rows(results):
    overview = fr.FacetResults(results).facet_overview('sex', DATASETS)
    assert [r['db_id'] for r in overview['rows']] == ['G1/ds1', 'G2/ds2']  # most donors first
    first = overview['rows'][0]
    assert first['top_genes'][0]['gene'] == 'XIST'
    assert first['cohort_label'] == 'CohortA' and first['sex_control']['status'] == 'passed'
    assert first['model']['genes']['formula'] == 'expression ~ sex + age_z + pmi_z'
    disease = fr.FacetResults(results).facet_overview('disease', DATASETS)
    assert disease['rows'] == [] and disease['not_tested'][0]['db_id'] == 'G1/ds1'


@pytest.mark.parametrize('role, expected', [
    ('anchor', 'anchor'),
    ('anchor (M23/MIC merged into it 2026-10-05)', 'anchor'),
    ('anchor for astrocytes (ant_donor now served, 2026-10-05)', 'anchor for astrocytes'),
    ('anchor (donor-pooled over the member files)', 'anchor (donor-pooled over the member files)'),
    ('supplement: all donors are in M23/IMM (not counted)', 'supplement: all donors are in M23/IMM (not counted)'),
    ('', ''),
])
def test_public_role_strips_dated_notes(role, expected):
    assert fr.public_role(role) == expected


def test_cohort_role_is_public_and_raw_role_stays_internal(results):
    table = results / fr.COHORT_TABLE_NAME
    table.write_text(table.read_text().replace('\tanchor\tG1/ds1', '\tanchor (merged into it 2026-10-05)\tG1/ds1'))
    reader = fr.FacetResults(results)
    record = reader.cohorts()['G1/ds1']
    assert record['role'] == 'anchor' and record['role_internal'] == 'anchor (merged into it 2026-10-05)'
    assert 'role_internal' not in reader.summary('G1/ds1', 'G1', 'ds1')['cohort']
    assert reader.facet_overview('sex', DATASETS)['rows'][0]['role'] == 'anchor'
    card = reader.gene_effects('braak', 'PTPRG', DATASETS)
    assert {unit['role'] for unit in card['units']} == {'anchor'}


def test_role_public_column_overrides_derived_text(results):
    table = results / fr.COHORT_TABLE_NAME
    lines = table.read_text().splitlines()
    out = [lines[0] + '\trole_public'] + [line + ('\tClean text' if '\tG1/ds1\t' in line else '\t') for line in lines[1:]]
    table.write_text('\n'.join(out) + '\n')
    cohorts = fr.FacetResults(results).cohorts()
    assert cohorts['G1/ds1']['role'] == 'Clean text' and cohorts['G2/ds2']['role'] == 'anchor'


def test_dataset_disease_basis_overrides_the_run_manifest(results):
    reader = fr.FacetResults(results)
    assert reader.summary('G1/ds1', 'G1', 'ds1')['disease_basis'] is None  # old manifest: key absent
    summary = reader.summary('G1/ds1', 'G1', 'ds1', disease_basis='braak_cerad')
    assert summary['disease_basis'] == 'braak_cerad'
    assert {unit['disease_basis'] for unit in summary['units']} == {'braak_cerad'}
    manifest_path = results / 'G1' / 'ds1.facet_run_manifest.json'
    manifest = json.loads(manifest_path.read_text())
    manifest['disease_basis'] = 'clinical_dx'
    manifest_path.write_text(json.dumps(manifest))
    os.utime(manifest_path, ns=(manifest_path.stat().st_atime_ns, manifest_path.stat().st_mtime_ns + 10_000_000))
    assert reader.summary('G1/ds1', 'G1', 'ds1')['disease_basis'] == 'clinical_dx'
    assert reader.summary('G1/ds1', 'G1', 'ds1', disease_basis='braak_cerad')['disease_basis'] == 'braak_cerad'


def test_disease_basis_reaches_cards_anchors_and_overview(results):
    datasets = [{**d, 'disease_basis': 'braak_cerad'} for d in DATASETS]
    reader = fr.FacetResults(results)
    card = reader.gene_effects('braak', 'PTPRG', datasets)
    assert {unit['disease_basis'] for unit in card['units']} == {'braak_cerad'}
    assert {a['disease_basis'] for a in card['replication'][0]['anchors']} == {'braak_cerad'}
    rows = reader.facet_overview('braak', datasets)['rows']
    assert {row['disease_basis'] for row in rows} == {'braak_cerad'}
    changed = reader.facet_overview('braak', [{**d, 'disease_basis': 'nia_reagan'} for d in DATASETS])['rows']
    assert {row['disease_basis'] for row in changed} == {'nia_reagan'}


def test_overview_rows_carry_not_counted_reason(results):
    reader = fr.FacetResults(results)
    rows = reader.facet_overview('braak', DATASETS)['rows']
    assert [row['not_counted_reason'] for row in rows] == [None, None]
    assert not any(key.startswith('_') for row in rows for key in row)
    secondary = [{**d, 'is_secondary': d['db_id'] == 'G2/ds2'} for d in DATASETS]
    by_id = {row['db_id']: row for row in reader.facet_overview('braak', secondary)['rows']}
    assert by_id['G1/ds1']['not_counted_reason'] is None
    assert by_id['G2/ds2']['not_counted_reason'] == 'secondary dataset (reanalysis)'
    assert by_id['G2/ds2']['counted'] is False
    descriptive = reader.facet_overview('sex', DATASETS)['rows']
    assert {row['db_id']: row['not_counted_reason'] for row in descriptive} == {
        'G1/ds1': None, 'G2/ds2': 'descriptive only (below the p-value floor of its replicate unit)'}
    cohort_table = results / fr.COHORT_TABLE_NAME
    cohort_table.write_text('\n'.join(line for line in cohort_table.read_text().splitlines()
                                       if '\tG1/ds1\t' not in line) + '\n')
    missing = {row['db_id']: row for row in fr.FacetResults(results).facet_overview('braak', DATASETS)['rows']}
    assert missing['G1/ds1']['not_counted_reason'] == 'dataset not in the cohort table'


def test_gene_tables_and_families_do_not_evict_each_other(results):
    reader = fr.FacetResults(results)
    first_table = reader.facet_gene_table('braak', DATASETS)
    first_families = reader.replication_families('braak', DATASETS)
    for facet in fr.FACET_ORDER:
        reader.gene_effects(facet, 'PTPRG', DATASETS)
    assert reader.facet_gene_table('braak', DATASETS) is first_table
    assert reader.replication_families('braak', DATASETS) is first_families


def test_cohort_table_edit_refreshes_the_overview(results):
    reader = fr.FacetResults(results)
    assert reader.facet_overview('braak', DATASETS)['rows'][0]['role'] == 'anchor'
    table = results / fr.COHORT_TABLE_NAME
    table.write_text(table.read_text().replace('\tanchor\tG2/ds2', '\tanchor for X\tG2/ds2'))
    os.utime(table, ns=(table.stat().st_atime_ns, table.stat().st_mtime_ns + 10_000_000))
    assert reader.facet_overview('braak', DATASETS)['rows'][0]['role'] == 'anchor for X'


# ── config ───────────────────────────────────────────────────────────────────

def test_facets_visible_config(monkeypatch):
    monkeypatch.delenv('ANTHIVE_FACETS_VISIBLE', raising=False)
    assert config.get_facets_visible({}) == list(config.DEFAULT_FACETS_VISIBLE)
    assert config.get_facets_visible(config.load_default_config()) == list(config.DEFAULT_FACETS_VISIBLE)
    assert config.get_facets_visible({'facets_visible': []}) == []
    assert config.get_facets_visible({'facets_visible': None}) == []
    assert config.get_facets_visible({'facets_visible': ['ant_sex']}) == ['ant_sex']
    monkeypatch.setenv('ANTHIVE_FACETS_VISIBLE', 'ant_braak, ant_sex')
    assert config.get_facets_visible({}) == ['ant_braak', 'ant_sex']
    monkeypatch.setenv('ANTHIVE_FACETS_VISIBLE', '*')
    assert config.get_facets_visible({'facets_visible': ['ant_sex']}) == []
    assert config.facet_hidden_by_config('ant_tissue', ['ant_sex']) is True
    assert config.facet_hidden_by_config('ant_tissue', []) is False


def test_facet_results_dir_config(monkeypatch, tmp_path):
    monkeypatch.delenv('ANTHIVE_FACET_RESULTS_DIR', raising=False)
    monkeypatch.setenv('ANTHIVE_H5ADSTORE', str(tmp_path / 'store'))
    assert config.get_facet_results_dir({}) == tmp_path / 'store' / '_facet_tests'
    monkeypatch.setenv('ANTHIVE_FACET_RESULTS_DIR', str(tmp_path / 'published'))
    assert config.get_facet_results_dir({}) == tmp_path / 'published'


# ── ant-serve endpoints ──────────────────────────────────────────────────────

_SERVE_WANTED = {
    '_facet_results_reader', '_facet_results_lock', '_facet_results', '_facet_inputs_probe', '_facet_cache_dir',
    '_facet_results_location',
    '_facet_rows_response', '_FACET_ROWS_LIMIT_JSON', '_FACET_ROWS_LIMIT_CSV', '_facet_rows_limit',
    'get_facet_tests', 'get_facet_test_genes', 'get_facet_test_modules', 'get_facet_test_volcano',
    'get_facet_tests_across_datasets', '_tested_facet', '_facet_test_datasets', '_with_help_skipping',
    'get_facet_recurring_genes', 'get_facet_gene_effects', 'get_gene_facet_effects', 'get_facet_cohorts',
    '_scope_param', '_facet_scope_of', '_SCOPE_QUERY_DESC', '_with_help', '_FACET_HELP_TOPICS', '_no_scope_reason',
    # 2.45: gene detection, modality, module and gene set views
    '_module_results_instance', '_module_results', '_module_is_directionless', '_DETECTION_STATE', '_DETECTION_BUILD_LOCK', '_detection_tables',
    '_detection_lookup', '_with_gene_context', '_gene_context', '_context_gene_flags', '_GENE_CONTEXT_STATE', '_forest_mode', '_FOREST_QUERY_DESC', 'get_gene_detection', 'get_facet_effects_overview',
    'get_facet_top_modules', '_MODULE_INFO_CACHE', '_module_info', 'get_geneset_facet_effects',
    # 2.45: donor-level values and plots behind a facet cell
    '_donor_values_instance', '_DONOR_PLOT_FORMATS', '_DONOR_PLOT_CACHE', '_DONOR_PLOT_CACHE_LOCK',
    '_DONOR_PLOT_CACHE_ENTRIES', '_DONOR_SCALE_NOTE', '_donor_values', '_sidecar_exists', '_per_cell_link',
    '_donor_links', '_unit_location', '_gene_count_fetcher', '_donor_units_payload', 'get_facet_donor_values',
    '_donor_caption', 'get_facet_donor_plot', '_with_module_links', '_PLOT_MIME_TYPES',
    # 2.45: donor variability
    '_donor_variability_instance', '_DV_HELP_TOPICS', '_donor_variability', '_dv_call', 'get_dataset_donor_variability',
    'get_gene_donor_variability', 'get_geneset_donor_variability', 'get_donor_variability_top', '_dv_resolve_unit',
    # 2.45: one 404 for an unknown dataset, access=internal datasets hidden from anonymous callers
    'UnknownDatabaseError', 'unknown_database_detail', '_HIDDEN_DB_IDS', '_hidden_db_ids', '_visible_db_ids',
    # 2.46.1: 503 warming_up while the start-up warm-up builds the facet caches
    'FacetCachesWarmingUp', 'FACET_WARMUP_RETRY_AFTER', '_facet_warming_up_handler', 'EXPECTED_UNAVAILABLE_HEADER',
    '_FACET_WARMUP_PENDING', '_FACET_WARMUP_LOCK', '_facet_warm_gate', '_facet_warmup_done',
    'FACET_WARMUP_GATE_MAX_SECONDS', '_FACET_WARMUP_STARTED',
}


class _FakeStatsCache:
    @staticmethod
    def fingerprint(sha: Optional[str], mtime: float) -> Optional[str]:
        return f'{sha}:{mtime}' if sha else None


class _FakeStatsIndex:
    """Stand-in for ``GeneStatsIndex``: a frame (``dataset``, ``gene``, ``n_cells``, ``pct_nonzero``)."""

    def __init__(self, rows: Optional[List[Dict[str, Any]]] = None):
        self._frame = pd.DataFrame(rows) if rows else None

    def frame(self):
        return self._frame

    def is_fresh(self, db_id: str) -> bool:
        return True

    def lookup(self, db_id: str, gene: str, case_sensitive: bool = False):
        if self._frame is None:
            return None
        hit = self._frame[(self._frame['dataset'] == db_id) & (self._frame['gene'].str.lower() == gene.lower())]
        return None if hit.empty else {'gene': gene, 'n_cells': int(hit.iloc[0]['n_cells']),
                                       'pct_nonzero': float(hit.iloc[0]['pct_nonzero'])}


class _FakeRegistry:
    def __init__(self, store: Path, extra_databases: Sequence[str] = ()):
        self.data_folder = store.resolve()
        self.databases = {'G1/ds1': 'x', 'G2/ds2': 'x', 'G3/ds3': 'x', 'M1/mus': 'x', **{db: 'x' for db in extra_databases}}
        self._db_md_bases = {}
        for db_id in self.databases:
            group, stem = db_id.split('/')
            md = store / group / f'{stem}.md'
            md.parent.mkdir(parents=True, exist_ok=True)
            md.write_text('---\nid: x\n---\n')
            self._db_md_bases[db_id] = md
        self._db_extra = {}
        self.gene_stats_index = _FakeStatsIndex()
        self.gene_stats_cache = type('Cache', (), {'get': staticmethod(lambda *args: None)})()
        self.metadata_cache = {'G1/ds1': {'title': 'Dataset one', 'sha256': 'abc123'},
                               'G2/ds2': {'title': 'Dataset two'},
                               'M1/mus': {'title': 'Mouse dataset', 'facet_scope': 'xenograft_human_in_mouse'}}

    def unavailable_ids(self) -> frozenset:
        return frozenset()

    def unavailable_visible(self) -> list:
        return []

    def available_metadata(self) -> dict:
        return self.metadata_cache


def _no_pooled_db(db_id: str):
    raise RuntimeError('no counts database in this test')


def build_serve(results: Path, geneset_registry: Any = None, stats_rows: Optional[List[Dict[str, Any]]] = None,
                metadata: Optional[Dict[str, Dict[str, Any]]] = None, extra_databases: Sequence[str] = (),
                pooled_db: Any = None):
    """A TestClient over the facet routes extracted from ant-serve (see ``_SERVE_WANTED``), with a fake registry.

    ``geneset_registry`` stands in for the geneset store, ``stats_rows`` for the gene statistics index (dicts with
    ``dataset``, ``gene``, ``n_cells``, ``pct_nonzero``), ``metadata`` is merged into the registry metadata cache.
    """
    from fastapi import FastAPI, HTTPException, Query, Request, Response
    from fastapi.responses import JSONResponse
    from fastapi.testclient import TestClient

    store = results.parent
    registry = _FakeRegistry(store, extra_databases)
    registry.gene_stats_index = _FakeStatsIndex(stats_rows)
    for db_id, extra in (metadata or {}).items():
        registry.metadata_cache.setdefault(db_id, {}).update(extra)
    tree = ast.parse(SERVE_PATH.read_text())
    body = []
    for node in tree.body:
        name = getattr(node, 'name', None)
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            name = next((t.id for t in targets if isinstance(t, ast.Name)), None)
        if name in _SERVE_WANTED:
            body.append(node)
    app = FastAPI()
    namespace: Dict[str, Any] = {
        'app': app, 'registry': registry, 'FacetResults': fr.FacetResults, 'facet_results_lib': fr,
        'get_config': lambda: {}, 'get_facet_results_dir': config.get_facet_results_dir, 'os': os,
        'log': logging.getLogger('test-facet-results'), 'Lock': Lock, 'Path': Path, 'pd': pd,
        'facet_scopes_lib': facet_scopes, 'gene_detection_lib': gene_detection, 'gene_classes_lib': gene_classes, 'facet_rules_lib': facet_rules,
        'ModuleResults': ModuleResults, 'quality_flags': quality_flags, 'module_card_forest': module_card_forest, 'DIRECTIONLESS_NOTE': DIRECTIONLESS_NOTE,
        'directionless_reason': directionless_reason, 'default_module_directionless': default_directionless, 'modality_of_metadata': modality_of_metadata,
        'GeneStatsCache': _FakeStatsCache, 'geneset_registry': geneset_registry, 'threading': threading,
        'canonical_facet': canonical_facet, 'Response': Response, 'HTTPException': HTTPException, 'Query': Query,
        'Dict': Dict, 'List': List, 'Any': Any, 'Optional': Optional, 'Tuple': Tuple,
        'donor_values_lib': donor_values, 'donor_variability_lib': donor_variability, 'plotting': plotting, 'OrderedDict': OrderedDict, 'urlencode': urlencode,
        'duckdb': duckdb, 'dataset_access': dataset_access, 'Request': Request, 'JSONResponse': JSONResponse,
        'time': time, 'get_tmp_dir': lambda: store / '_tmp',
    }
    namespace['_pooled_db'] = pooled_db if pooled_db is not None else _no_pooled_db
    exec(compile(ast.Module(body=body, type_ignores=[]), str(SERVE_PATH), 'exec', dont_inherit=True), namespace)
    client = TestClient(app)
    client.registry = registry
    client.namespace = namespace
    return client


@pytest.fixture
def serve(results):
    return build_serve(results)


def test_serve_registers_routes_in_a_safe_order():
    source = SERVE_PATH.read_text()
    for route in ('"/databases/{db_id:path}/facet-tests"', '"/databases/{db_id:path}/facet-tests/genes"',
                  '"/databases/{db_id:path}/facet-tests/modules"', '"/databases/{db_id:path}/facet-tests/volcano.png"',
                  '"/facets/{facet_name}/tests"', '"/facets/{facet_name}/effects"',
                  '"/facets/{facet_name}/effects/top"', '"/genes/{gene}/facet-effects"', '"/facets/cohorts"'):
        assert f'@app.get({route}' in source, route
    # the greedy {db_id:path}/genes route would swallow .../facet-tests/genes
    assert source.index('"/databases/{db_id:path}/facet-tests/genes"') < source.index('@app.get("/databases/{db_id:path}/genes"')
    assert source.index('@app.get("/facets/cohorts"') < source.index('@app.get("/facets/{facet_name}",')
    assert source.index('@app.get("/facets/{facet_name}/effects/top"') < source.index('@app.get("/facets/{facet_name}/effects"')


def test_endpoint_summary(serve):
    body = serve.get('/databases/G1/ds1/facet-tests').json()
    assert body['status'] == 'tested' and body['n_units_tested'] == 2
    assert body['dataset_changed'] is False
    sex = next(u for u in body['units'] if u['facet'] == 'sex')
    assert sex['model']['genes']['formula'] == 'expression ~ sex + age_z + pmi_z'
    assert serve.get('/databases/G3/ds3/facet-tests').json()['reason'] == 'no raw counts layer served'
    assert serve.get('/databases/NO/such/facet-tests').status_code == 404


def test_endpoint_gene_rows_filters_csv_and_limits(serve):
    body = serve.get('/databases/G1/ds1/facet-tests/genes', params={'facet': 'sex'}).json()
    assert body['n_matching'] == 4 and body['rows'][0]['gene'] == 'XIST'
    body = serve.get('/databases/G1/ds1/facet-tests/genes',
                     params={'facet': 'braak', 'cell_type': 'microglial cell', 'q': 1, 'limit': 3}).json()
    assert body['n_returned'] == 3 and body['n_matching'] == len(GENES)
    csv = serve.get('/databases/G1/ds1/facet-tests/genes', params={'q': 1, 'format': 'csv', 'limit': 5000})
    assert csv.headers['content-type'].startswith('text/csv') and csv.text.startswith('facet,')
    assert 'G1_ds1_facet_genes.csv' in csv.headers['content-disposition']
    assert serve.get('/databases/G1/ds1/facet-tests/genes', params={'limit': 2001}).status_code == 400
    assert serve.get('/databases/G1/ds1/facet-tests/genes', params={'sort': 'x'}).status_code == 400
    assert serve.get('/databases/G3/ds3/facet-tests/genes').status_code == 404


def test_endpoint_module_rows(serve):
    body = serve.get('/databases/G1/ds1/facet-tests/modules', params={'method': 'cell_mean'}).json()
    assert body['n_matching'] == 2 and {r['method'] for r in body['rows']} == {'cell_mean'}
    assert serve.get('/databases/G2/ds2/facet-tests/modules').status_code == 404
    assert serve.get('/databases/G1/ds1/facet-tests/modules', params={'q_by': 'x'}).status_code == 400


def test_endpoint_volcano(serve):
    resp = serve.get('/databases/G1/ds1/facet-tests/volcano.png',
                     params={'facet': 'sex', 'cell_type': 'microglial cell'})
    assert resp.status_code == 200 and resp.headers['content-type'] == 'image/png'
    assert serve.get('/databases/G2/ds2/facet-tests/volcano.png',
                     params={'facet': 'sex', 'cell_type': 'microglial cell'}).status_code == 404


def test_endpoint_across_datasets_and_effects(serve):
    body = serve.get('/facets/ant_braak/tests').json()
    assert body['facet_column'] == 'ant_braak' and body['n_datasets_tested'] == 2
    assert body['rows'][0]['db_id'] == 'G2/ds2'  # 30 donors before 18
    assert serve.get('/facets/ant_tissue/tests').status_code == 404
    card = serve.get('/facets/braak/effects', params={'gene': 'PTPRG'}).json()
    assert card['replication'][0]['cohorts_sig_same_sign'] == 2
    top = serve.get('/facets/ant_braak/effects/top', params={'n': 5}).json()
    assert top['rows'][0]['gene'] == 'PTPRG'
    allf = serve.get('/genes/PTPRG/facet-effects').json()
    assert set(allf['facets']) == {'sex', 'graft_sex', 'host_sex', 'disease', 'apoe4_carrier', 'apoe4_dose', 'braak', 'braak_threshold', 'age',
                                   'age_adjusted', 'app_nlgf'}
    assert allf['scope'] is None and set(allf['by_scope']) == {'human_postmortem', 'xenograft_human_in_mouse'}
    assert serve.get('/facets/braak/effects', params={'gene': 'PTPRG', 'scope': 'nowhere'}).status_code == 400
    assert serve.get('/facets/braak/effects', params={'gene': 'PTPRG', 'scope': 'xenograft_human_in_mouse'}).json()['units'] == []
    cohorts = serve.get('/facets/cohorts').json()
    assert cohorts['status'] == 'DRAFT' and cohorts['n_datasets'] == 3      # G2/ds9 is not served by this site
    assert 'G2/ds9' not in {record['db_id'] for record in cohorts['datasets']}
    assert all('role_internal' not in record for record in cohorts['datasets'])


def test_endpoint_cohorts_drop_pools_with_a_member_the_site_lacks(results):
    table = results / fr.COHORT_TABLE_NAME
    lines = table.read_text().splitlines()
    out = [lines[0] + '\tpool_members'] + [line + '\t' for line in lines[1:]]
    out.append('DRAFT\tCohortB\tmicroglia\tanchor (donor-pooled)\tpool:served\tanchor\tG1/ds1,G2/ds2')
    out.append('DRAFT\tCohortB\tmicroglia\tanchor (donor-pooled)\tpool:partial\tanchor\tG2/ds2,G2/ds9')
    table.write_text('\n'.join(out) + '\n')
    ids = {record['db_id'] for record in build_serve(results).get('/facets/cohorts').json()['datasets']}
    assert 'pool:served' in ids and 'pool:partial' not in ids and 'G2/ds9' not in ids


# ── MCP ──────────────────────────────────────────────────────────────────────

def _mcp_tools() -> Dict[str, str]:
    tree = ast.parse(MCP_PATH.read_text())
    tools = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and dec.func.attr == 'tool':
                    tools[node.name] = ast.get_docstring(node) or ''
    return tools


def test_mcp_facet_tools_and_descriptions():
    tools = _mcp_tools()
    assert {'get_facet_tests', 'facet_effects', 'facet_top_genes', 'facet_units'} <= set(tools)
    doc = tools['get_facet_tests']
    for phrase in ('EXPLORATORY', 'donor', 'limma-voom', 'permutations', 'PROVISIONAL',
                   'descriptive_only', 'composition', 'state the model'):
        assert phrase in doc, phrase
    effects = ' '.join(tools['facet_effects'].split())
    assert 'partial-conjunction r-value' in effects and 'r_value < 0.05' in effects
    assert 'exactly one anchor unit per' in effects and 'EXPLORATORY' in effects
    assert 'q_treat' in effects and 'overlap_unknown' in effects
    assert 'APOE' in effects and 'PROVISIONAL' in effects
    for tool in ('facet_top_genes', 'facet_units'):
        assert 'EXPLORATORY' in tools[tool]
    assert 'r_value' in tools['facet_top_genes'] and 'n_replicated' in tools['facet_top_genes']
    assert 'analysis_level' in doc and 'cell-level, descriptive only' in doc and 'p_treat' in doc
    for tool in ('get_facet_tests', 'facet_effects', 'facet_top_genes', 'facet_units'):
        assert '—' not in tools[tool], tool


def test_json_safe_strips_nan_and_numpy():
    import numpy as np
    payload = fr.json_safe({'a': float('nan'), 'b': [np.float32(1.5), np.int64(3), pd.NA],
                            'c': {'d': float('inf'), 'e': 'x'}})
    assert payload == {'a': None, 'b': [1.5, 3, None], 'c': {'d': None, 'e': 'x'}}
    json.dumps(payload, allow_nan=False)


def test_gene_card_is_strict_json_with_mixed_levels(results):
    # braak units carry no level_ref while sex units do: the merged unit
    # columns hold NaN, which must not reach the JSON payload
    reader = fr.FacetResults(results)
    reader.facet_gene_table('sex', DATASETS)
    for facet in ('sex', 'braak'):
        json.dumps(reader.gene_effects(facet, 'PTPRG', DATASETS), allow_nan=False)
        json.dumps(reader.recurring_genes(facet, DATASETS), allow_nan=False)
        json.dumps(reader.facet_overview(facet, DATASETS), allow_nan=False)


def _legacy_apoe_store(tmp_path: Path) -> Path:
    """One dataset whose files still carry the pre-rename facet name."""
    root = tmp_path / '_facet_tests'
    group = root / 'G1'
    group.mkdir(parents=True)
    pd.DataFrame(_gene_rows('G1/ds1', 'apoe_carrier', 'microglial cell', {'APOE': (0.5, 0.001)},
                            levels=('noncarrier', 'e4_carrier'))).to_parquet(group / 'ds1.facet_tests.parquet')
    (group / 'ds1.facet_run_manifest.json').write_text(json.dumps(_gene_manifest(
        'G1/ds1', 'G1', 'ds1', [_unit('apoe_carrier', 'microglial cell')])))
    return root


@pytest.mark.parametrize('requested', ['apoe4_carrier'])
def test_results_written_under_the_old_facet_name_are_served_under_the_new_one(tmp_path, requested):
    reader = fr.FacetResults(_legacy_apoe_store(tmp_path))
    summary = reader.summary('G1/ds1', 'G1', 'ds1')
    assert [unit['facet'] for unit in summary['units']] == ['apoe4_carrier']
    rows, matching = reader.gene_rows('G1', 'ds1', facet=requested)
    assert matching > 0 and set(rows['facet']) == {'apoe4_carrier'}
    table = reader.facet_gene_table(requested, DATASETS_FOR_G1)
    assert table is not None


DATASETS_FOR_G1 = [{'db_id': 'G1/ds1', 'group_folder': 'G1', 'stem': 'ds1', 'title': 'ds1', 'group': 'G1',
                    'sha256': None}]


@pytest.mark.parametrize('name', ['ant_apoe4_carrier', 'apoe4_carrier'])
def test_endpoints_take_the_current_facet_name(serve, name):
    body = serve.get(f'/facets/{name}/tests').json()
    assert body['facet'] == 'apoe4_carrier' and body['facet_column'] == 'ant_apoe4_carrier'


@pytest.mark.parametrize('name', ['ant_apoe_carrier', 'apoe_carrier'])
def test_the_retired_facet_alias_is_gone(serve, name):
    assert serve.get(f'/facets/{name}/tests').status_code == 404


# ── facet scopes (v3): human, mouse and xenograft are never mixed ───────────────

MOUSE_DATASETS = [{'db_id': 'M1/mus', 'group_folder': 'M1', 'stem': 'mus', 'title': 'Mouse dataset'}]


def test_every_dataset_has_one_scope_and_scopes_are_listed(results):
    reader = fr.FacetResults(results)
    assert reader.dataset_scope(DATASETS[0]) == 'human_postmortem'          # run before v3: human
    assert reader.dataset_scope(MOUSE_DATASETS[0]) == 'xenograft_human_in_mouse'       # from the manifest
    assert reader.dataset_scope({**DATASETS[2], 'facet_scope': 'in_vitro'}) == 'in_vitro'
    assert reader.scopes_with_results('sex', DATASETS + MOUSE_DATASETS) == ['human_postmortem', 'xenograft_human_in_mouse']
    assert reader.scopes_with_results('app_nlgf', DATASETS + MOUSE_DATASETS) == ['xenograft_human_in_mouse']
    assert reader.default_scope('braak') == 'human_postmortem' and reader.default_scope('app_nlgf') == 'xenograft_human_in_mouse'
    summary = reader.summary('M1/mus', 'M1', 'mus')
    assert summary['facet_scope'] == 'xenograft_human_in_mouse' and {u['facet_scope'] for u in summary['units']} == {'xenograft_human_in_mouse'}
    nlgf = next(u for u in summary['units'] if u['facet'] == 'app_nlgf')
    assert nlgf['flags']['small_sample'] is True and nlgf['flags']['descriptive_only'] is False


def test_gene_effects_are_per_scope_and_genes_are_not_merged(results):
    reader = fr.FacetResults(results)
    everything = DATASETS + MOUSE_DATASETS
    human = reader.gene_effects('sex', 'xist', everything)
    assert human['scope'] == 'human_postmortem' and {u['db_id'] for u in human['units']} == {'G1/ds1', 'G2/ds2'}
    assert human['scopes'] == ['human_postmortem', 'xenograft_human_in_mouse']
    mouse = reader.gene_effects('sex', 'XIST', everything, scope='xenograft_human_in_mouse')
    assert {u['db_id'] for u in mouse['units']} == {'M1/mus'} and mouse['units'][0]['gene'] == 'Xist'
    assert mouse['units'][0]['facet_scope'] == 'xenograft_human_in_mouse'
    # the mouse symbol is not found through a human-only question and the human cohorts do not leak in
    assert reader.gene_effects('sex', 'Trem2', everything)['units'] == []
    nlgf = reader.gene_effects('app_nlgf', 'Trem2', everything)
    assert nlgf['scope'] == 'xenograft_human_in_mouse' and [u['db_id'] for u in nlgf['units']] == ['M1/mus']
    assert nlgf['units'][0]['contrast'] if 'contrast' in nlgf['units'][0] else True


def test_overview_and_recurring_genes_are_per_scope(results):
    reader = fr.FacetResults(results)
    everything = DATASETS + MOUSE_DATASETS
    human = reader.facet_overview('sex', everything)
    assert human['scope'] == 'human_postmortem' and {r['db_id'] for r in human['rows']} == {'G1/ds1', 'G2/ds2'}
    mouse = reader.facet_overview('sex', everything, scope='xenograft_human_in_mouse')
    assert {r['db_id'] for r in mouse['rows']} == {'M1/mus'} and mouse['rows'][0]['facet_scope'] == 'xenograft_human_in_mouse'
    both = reader.facet_overview('sex', everything, scope='all')
    assert {r['facet_scope'] for r in both['rows']} == {'human_postmortem', 'xenograft_human_in_mouse'}
    top = reader.recurring_genes('app_nlgf', everything)
    assert top['scope'] == 'xenograft_human_in_mouse' and top['scopes'] == ['xenograft_human_in_mouse']
    assert top['cohorts_in_cell_type'] == 1 and top['rows'] == []       # one cohort: nothing can replicate


def test_family_uses_ordinary_one_sided_p_and_a_separate_effect_gate():
    """Hand-computed: two cohorts, p_value 0.02 and 0.04 (two-sided), both up. One-sided 0.01 and 0.02; m - 1 = 1
    largest value (0.02) gives p_pc 0.02, times 2 for the two directions 0.04; with a single gene r = 0.04."""
    units = pd.DataFrame({'unit': [0, 1], 'cohort': ['A', 'B'], 'n_siblings': [1, 1]})
    rows = pd.DataFrame({'unit': [0, 1], 'gene': ['G', 'G'], 'gene_upper': ['G', 'G'], 'logFC': [0.5, 0.4],
                         'p_value': [0.02, 0.04], 'q_value': [0.03, 0.04], 'p_treat': [0.5, 0.5], 'q_treat': [0.9, 0.9]})
    family = fr.FacetResults._family(rows, units, 'sex')['frame']
    assert family.loc['G', 'p_pc'] == pytest.approx(0.04)
    assert family.loc['G', 'r_value'] == pytest.approx(0.04) and family.loc['G', 'r_direction'] == 'up'
    assert (family.loc['G', 'k'], family.loc['G', 'k_treat'], family.loc['G', 'm']) == (2, 0, 2)
    assert family.loc['G', 'median_logFC'] == pytest.approx(0.45)
    assert bool(family.loc['G', 'effect_gate_passed']) and family.loc['G', 'effect_gate_cohorts'] == ['A', 'B']
    assert bool(family.loc['G', 'replicated']) and family.loc['G', 'r_cohorts'] == ['A', 'B']
    # the treat p values are 0.5: the effect is not shown to exceed 10 percent, the second tier does not call it
    assert family.loc['G', 'r_treat'] > 0.05 and not bool(family.loc['G', 'replicated_effect'])
    # replicated does not depend on the gate: the same p values with small effects keep r < 0.05, the gate fails
    small = rows.assign(logFC=[0.06, 0.05])
    gated = fr.FacetResults._family(small, units, 'sex')['frame']
    assert bool(gated.loc['G', 'replicated']) and not bool(gated.loc['G', 'effect_gate_passed'])
    assert gated.loc['G', 'effect_gate_cohorts'] == [] and gated.loc['G', 'n_cohorts_ge_tau'] == 0
    # the Braak gate is a third of that: the same effects pass per stage
    assert bool(fr.FacetResults._family(small, units, 'braak')['frame'].loc['G', 'effect_gate_passed'])


def test_effect_gate_needs_two_cohorts_in_the_replicated_direction_not_a_median():
    """m = 5: two strong cohorts up and three powerless ones at zero: the median is 0, the gate is passed (2 cohorts)."""
    units = pd.DataFrame({'unit': range(5), 'cohort': list('ABCDE'), 'n_siblings': 1})
    rows = pd.DataFrame({'unit': range(5), 'gene': ['G'] * 5, 'gene_upper': ['G'] * 5,
                         'logFC': [0.6, 0.5, 0.0, 0.01, -0.01], 'p_value': [1e-6, 1e-6, 0.8, 0.8, 0.8],
                         'q_value': [1e-5] * 2 + [0.9] * 3, 'p_treat': [1e-4, 1e-4, 0.9, 0.9, 0.9],
                         'q_treat': [1e-3] * 2 + [0.9] * 3})
    row = fr.FacetResults._family(rows, units, 'disease')['frame'].loc['G']
    assert row['median_logFC'] == pytest.approx(0.01) and bool(row['replicated']) and bool(row['effect_gate_passed'])
    assert row['effect_gate_cohorts'] == ['A', 'B'] and set(row['r_cohorts']) == {'A', 'B'}
    # one strong cohort and one at 0.30 vs 0.00: m = 2, the old median gate would have passed one cohort
    two = pd.DataFrame({'unit': [0, 1], 'gene': ['G', 'G'], 'gene_upper': ['G', 'G'], 'logFC': [0.30, 0.0],
                        'p_value': [1e-6, 1e-6], 'q_value': [1e-5, 1e-5], 'p_treat': [1e-3, 0.9], 'q_treat': [0.01, 0.9]})
    row = fr.FacetResults._family(two, pd.DataFrame({'unit': [0, 1], 'cohort': ['A', 'B'], 'n_siblings': 1}),
                                  'sex')['frame'].loc['G']
    assert bool(row['replicated']) and not bool(row['effect_gate_passed']) and row['n_cohorts_ge_tau'] == 1


def test_discordant_cohorts_do_not_replicate_and_the_badge_wording():
    """Two cohorts strongly up, three mildly down: r from the two smallest p, signed gate on the replicated direction."""
    units = pd.DataFrame({'unit': range(5), 'cohort': list('ABCDE'), 'n_siblings': 1})
    rows = pd.DataFrame({'unit': range(5), 'gene': ['G'] * 5, 'gene_upper': ['G'] * 5,
                         'logFC': [0.6, 0.6, -0.3, -0.3, -0.3], 'p_value': [1e-6, 1e-6, 0.8, 0.8, 0.8],
                         'q_value': [1e-5] * 2 + [0.9] * 3, 'p_treat': [0.1] * 5, 'q_treat': [0.9] * 5})
    row = fr.FacetResults._family(rows, units, 'disease')['frame'].loc['G']
    assert row['r_value'] < 0.05 and row['r_direction'] == 'up' and bool(row['replicated'])
    entry = {'m': 5, 'k': 2, 'r_value': 0.01, 'r_direction': 'up', 'replicated': True, 'effect_gate_passed': False,
             'r_cohorts': ['Alpha', 'Beta'], 'effect_gate_unit': '10%', 'cohorts_tested': 5}
    badge = fr.FacetResults._badge(entry)
    assert badge.startswith('direction replicates (up) (r = 0.01, carried by Alpha and Beta); effect below 10% in fewer than 2 cohorts')
    assert 'not replicated' not in badge
    passed = fr.FacetResults._badge({**entry, 'effect_gate_passed': True, 'effect_gate_cohorts': ['Alpha', 'Beta'],
                                     'replicated_effect': True, 'r_treat': 0.03})
    assert 'replicated in at least 2 of 5 cohorts (up): r = 0.01, carried by Alpha and Beta' in passed
    assert 'effect of at least 10% in Alpha and Beta' in passed and 'r_treat = 0.03' in passed


def test_scope_parameter_on_the_endpoints(serve):
    default = serve.get('/facets/ant_sex/tests').json()
    assert default['scope'] == 'human_postmortem' and default['scopes'] == ['human_postmortem', 'xenograft_human_in_mouse']
    assert {r['db_id'] for r in default['rows']} <= {'G1/ds1', 'G2/ds2'}
    mouse = serve.get('/facets/ant_sex/tests', params={'scope': 'xenograft_human_in_mouse'}).json()
    assert {r['db_id'] for r in mouse['rows']} == {'M1/mus'}
    both = serve.get('/facets/ant_sex/tests', params={'scope': 'all'}).json()
    assert {r['facet_scope'] for r in both['rows']} == {'human_postmortem', 'xenograft_human_in_mouse'}
    card = serve.get('/facets/app_nlgf/effects', params={'gene': 'Trem2'}).json()
    assert card['scope'] == 'xenograft_human_in_mouse' and [u['db_id'] for u in card['units']] == ['M1/mus']
    assert serve.get('/facets/ant_app_nlgf/effects/top').json()['scope'] == 'xenograft_human_in_mouse'
    assert serve.get('/facets/sex/effects/top', params={'scope': 'xenograft_human_in_mouse'}).json()['rows'] == []
    assert serve.get('/facets/sex/effects', params={'gene': 'Xist', 'scope': 'bogus'}).status_code == 400
    assert serve.get('/facets/sex/tests', params={'scope': 'bogus'}).status_code == 400
    gene = serve.get('/genes/Trem2/facet-effects').json()
    assert gene['facets']['app_nlgf']['scope'] == 'xenograft_human_in_mouse' and gene['facets']['sex']['units'] == []
    assert gene['by_scope']['xenograft_human_in_mouse']['app_nlgf']['units'][0]['db_id'] == 'M1/mus'
    human_only = serve.get('/genes/Trem2/facet-effects', params={'scope': 'human_postmortem'}).json()
    assert 'by_scope' not in human_only and human_only['scope'] == 'human_postmortem'



# ── 2.44.0 API fixes: caches, single flight, scope and exclusion reasons, card fields ─────────────

EVERYTHING = DATASETS + MOUSE_DATASETS


def test_every_facet_and_scope_fits_the_family_cache(results):
    """The 2.44 facets x scopes outgrew the old LRU of 16 families, so every call recomputed them."""
    reader = fr.FacetResults(results)
    scopes = facet_scopes.SCOPES
    assert fr.FAMILY_CACHE_ENTRIES >= len(fr.FACET_ORDER) * len(scopes) * 2
    first = {(f, sc): reader.replication_families(f, EVERYTHING, True, sc) for f in fr.FACET_ORDER for sc in scopes}
    for exclude_secondary in (False,):
        for facet in fr.FACET_ORDER:
            for scope in scopes:
                reader.replication_families(facet, EVERYTHING, exclude_secondary, scope)
    for (facet, scope), families in first.items():
        assert reader.replication_families(facet, EVERYTHING, True, scope) is families


def test_gene_tables_are_built_once_for_all_facets_and_scopes(results, monkeypatch):
    reader = fr.FacetResults(results)
    calls = []
    original = fr.FacetResults._read_dataset_tables

    def counting(self, dataset, cohorts):
        calls.append(dataset['db_id'])
        return original(self, dataset, cohorts)

    monkeypatch.setattr(fr.FacetResults, '_read_dataset_tables', counting)
    for facet in fr.FACET_ORDER:
        reader.facet_gene_table(facet, EVERYTHING, 'human_postmortem')
    reader.facet_gene_table('sex', EVERYTHING)
    assert calls and len(calls) == len(set(calls))             # each result file was read once, for all facets


def test_unscoped_table_joins_the_scopes_and_is_cached(results):
    reader = fr.FacetResults(results)
    rows, units = reader.facet_gene_table('sex', EVERYTHING)
    assert set(units['facet_scope']) == {'human_postmortem', 'xenograft_human_in_mouse'}
    assert set(rows['unit']) == set(units['unit'])
    assert reader.facet_gene_table('sex', EVERYTHING)[0] is rows
    human_rows, human_units = reader.facet_gene_table('sex', EVERYTHING, 'human_postmortem')
    assert set(human_units['facet_scope']) == {'human_postmortem'} and set(human_rows['unit']) <= set(units['unit'])
    empty_rows, empty_units = reader.facet_gene_table('app_nlgf', EVERYTHING, 'human_postmortem')
    assert len(empty_rows) == 0 and len(empty_units) == 0 and list(empty_units.columns) == fr.UNIT_TABLE_COLUMNS


def test_gene_lookup_is_case_insensitive_through_the_shared_vocabulary(results):
    reader = fr.FacetResults(results)
    rows, _ = reader.facet_gene_table('sex', EVERYTHING)
    assert set(rows['gene_upper'].dropna().astype(str)) >= {'XIST', 'RPS4Y1'}
    assert 'Xist' in set(rows['gene'].astype(str)) and 'XIST' in set(rows['gene'].astype(str))
    assert reader.gene_effects('sex', 'xist', EVERYTHING)['units'] and reader.gene_effects('sex', 'Xist', EVERYTHING)['units']


def test_single_flight_one_build_for_concurrent_cold_callers(results, monkeypatch):
    reader = fr.FacetResults(results)
    builds = []
    original = fr.FacetResults._build_gene_tables

    def slow(self, datasets):
        builds.append(1)
        time.sleep(0.3)
        return original(self, datasets)

    monkeypatch.setattr(fr.FacetResults, '_build_gene_tables', slow)
    answers = []
    threads = [threading.Thread(target=lambda: answers.append(reader.facet_gene_table('sex', EVERYTHING, 'human_postmortem')))
               for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(builds) == 1 and len(answers) == 8 and all(a is answers[0] for a in answers)


def test_a_slow_build_does_not_block_other_keys(results):
    reader = fr.FacetResults(results)
    release = threading.Event()
    started = threading.Event()

    def slow_build():
        started.set()
        release.wait(5)
        return 'slow'

    holder = threading.Thread(target=lambda: reader._cached_build(reader._cards, ('slow',), ('sig',), slow_build, 8))
    holder.start()
    assert started.wait(5)
    t0 = time.monotonic()
    assert reader._cached_build(reader._cards, ('other',), ('sig',), lambda: 'fast', 8) == 'fast'
    assert time.monotonic() - t0 < 1.0                          # no global lock is held during the slow build
    release.set()
    holder.join()


def test_rebuild_after_a_change_serves_the_previous_value_to_other_callers(results):
    reader = fr.FacetResults(results)
    store = reader._cards
    assert reader._cached_build(store, ('k',), ('v1',), lambda: 'old', 8) == 'old'
    release, started = threading.Event(), threading.Event()

    def rebuild():
        started.set()
        release.wait(5)
        return 'new'

    leader = threading.Thread(target=lambda: reader._cached_build(store, ('k',), ('v2',), rebuild, 8))
    leader.start()
    assert started.wait(5)
    assert reader._cached_build(store, ('k',), ('v2',), lambda: 'never', 8) == 'old'     # stale while revalidating
    release.set()
    leader.join()
    assert reader._cached_build(store, ('k',), ('v2',), lambda: 'never', 8) == 'new'
    assert len(store) == 1                                       # replaced, not accumulated


def test_cache_evicts_the_oldest_key_beyond_the_bound(results):
    reader = fr.FacetResults(results)
    for index in range(5):
        reader._cached_build(reader._cards, (index,), ('s',), lambda index=index: index, 3)
    assert [key[0] for key in reader._cards] == [2, 3, 4]


def test_gene_cards_are_cached_until_a_result_file_changes(results):
    reader = fr.FacetResults(results)
    card = reader.gene_effects('sex', 'XIST', EVERYTHING)
    assert reader.gene_effects('sex', 'xist', EVERYTHING) is card
    assert reader.gene_effects('sex', 'XIST', EVERYTHING, exclude_secondary=False) is not card
    manifest = results / 'G1' / 'ds1.facet_run_manifest.json'
    os.utime(manifest, ns=(manifest.stat().st_atime_ns, manifest.stat().st_mtime_ns + 10_000_000))
    assert reader.gene_effects('sex', 'XIST', EVERYTHING) is not card


def test_prepare_is_idempotent_and_scopes_are_memoised(results):
    reader = fr.FacetResults(results)
    prepared = reader.prepare(EVERYTHING)
    assert reader.prepare(prepared) is prepared
    assert {d['facet_scope'] for d in prepared.datasets} >= {'human_postmortem', 'xenograft_human_in_mouse'}
    assert reader.scopes_with_results('sex', prepared) == ['human_postmortem', 'xenograft_human_in_mouse']
    assert reader.scopes_with_results('app_nlgf', prepared) == ['xenograft_human_in_mouse']
    assert reader.scopes_with_results('age', prepared) == []


def test_warm_builds_every_family_and_later_calls_hit(results):
    reader = fr.FacetResults(results)
    built = reader.warm(EVERYTHING)
    assert built == sum(len(reader.scopes_with_results(f, EVERYTHING)) for f in fr.FACET_ORDER) > 0
    families = reader.replication_families('sex', EVERYTHING, True, 'human_postmortem')
    assert reader.replication_families('sex', EVERYTHING, True, 'human_postmortem') is families
    assert len(reader._tables) == 1


def test_counting_units_are_remembered_per_table(results):
    reader = fr.FacetResults(results)
    _, units = reader.facet_gene_table('braak', DATASETS, 'human_postmortem')
    assert reader._counted_units(units, True, 'braak') is reader._counted_units(units, True, 'braak')
    assert reader._counted_units(units, False, 'braak') is not reader._counted_units(units, True, 'braak')


def test_numeric_helper_and_gene_vocabulary():
    assert fr._numeric(pd.Series([1.5, None]), 'float32').dtype == 'float32'
    parsed = fr._numeric(pd.Series(['1.5', 'x', None], dtype=object), 'float64')
    assert parsed[0] == 1.5 and pd.isna(parsed[1]) and pd.isna(parsed[2])
    first = pd.Categorical(['B', 'A'], categories=['A', 'B'])
    second = pd.Categorical(['C', 'A'], categories=['A', 'C'])
    third = pd.Categorical(['A'], categories=['A', 'C'])                   # same symbols as ``second``, another object
    vocabulary, maps = fr.FacetResults._gene_vocabulary([first, second, third])
    assert list(vocabulary) == ['A', 'B', 'C']
    assert list(maps[id(first.dtype.categories)]) == [0, 1] and list(maps[id(second.dtype.categories)]) == [0, 2]
    assert list(maps[id(third.dtype.categories)]) == [0, 2]


def test_summary_reports_the_dataset_scope_not_the_human_default(results):
    reader = fr.FacetResults(results)
    default = reader.summary('G3/ds3', 'G3', 'ds3')
    assert default['status'] == 'not_tested' and default['facet_scope'] == 'human_postmortem'
    xeno = reader.summary('G3/ds3', 'G3', 'ds3', facet_scope='xenograft_human_in_mouse')
    assert xeno['facet_scope'] == 'xenograft_human_in_mouse' and xeno['facet_exclude'] is False
    none = reader.summary('G3/ds3', 'G3', 'ds3', facet_scope=None)
    assert none['facet_scope'] is None
    tested = reader.summary('G1/ds1', 'G1', 'ds1', facet_scope='xenograft_human_in_mouse')
    assert tested['status'] == 'tested' and tested['facet_scope'] == 'human_postmortem'      # the run's own scope


def test_summary_reason_follows_the_current_rule_not_the_stale_run_log(results):
    reader = fr.FacetResults(results)
    assert reader.summary('G3/ds3', 'G3', 'ds3')['reason'] == 'no raw counts layer served'
    excluded = reader.summary('G3/ds3', 'G3', 'ds3', facet_exclude_reason='spatial technology (visium): no pseudobulk')
    assert excluded['reason'] == 'spatial technology (visium): no pseudobulk'
    assert excluded['facet_exclude'] is True and excluded['facet_exclude_reason'] == excluded['reason']
    scoped = reader.summary('G3/ds3', 'G3', 'ds3', facet_scope=None, scope_reason='no facet scope: organism not human')
    assert scoped['reason'] == 'no facet scope: organism not human' and scoped['facet_exclude'] is False
    both = reader.summary('G3/ds3', 'G3', 'ds3', facet_exclude_reason='excluded', scope_reason='no scope')
    assert both['reason'] == 'excluded'
    tested = reader.summary('G1/ds1', 'G1', 'ds1', facet_exclude_reason='excluded now')
    assert tested['status'] == 'tested' and tested['reason'] is None and tested['facet_exclude'] is True


@pytest.mark.parametrize('annotation,expected', [
    ({}, 'organism is not recorded'),
    ({'organism': 'mouse'}, 'organism not human (mouse)'),
    ({'organism': ['human', 'mouse']}, 'not a single human or mouse value'),
    ({'organism': 'human', 'experimental_system': 'bulk_tissue'}, 'bulk tissue'),
    ({'organism': 'human', 'experimental_system': 'mystery'}, 'experimental_system mystery is not a tested system'),
])
def test_no_scope_reason_names_the_rule(annotation, expected):
    assert expected in facet_scopes.no_scope_reason(annotation)
    assert facet_scopes.no_scope_reason(annotation).startswith('no facet scope')


def test_no_scope_reason_assumes_human_for_listed_datasets():
    assert 'organism is not recorded' not in facet_scopes.no_scope_reason({}, db_id='WA4/MEC')


def test_small_sample_note_does_not_claim_the_unit_is_counted():
    below = fr.unit_notes({'facet': 'sex', 'flags': {'small_sample': True, 'descriptive_only': True},
                           'analysis_level': 'below_floor'})
    assert any('descriptive only, not counted' in note for note in below) and not any('tested and counted' in n for n in below)
    below_level = fr.unit_notes({'facet': 'sex', 'flags': {'small_sample': True}, 'analysis_level': 'below_floor'})
    assert any('not counted' in note for note in below_level)
    ordinary = fr.unit_notes({'facet': 'sex', 'flags': {'small_sample': True}, 'analysis_level': 'replicate'})
    assert 'small sample: low power' in ordinary and not any('counted' in note for note in ordinary)


def test_gene_cards_carry_the_replicate_unit(results):
    reader = fr.FacetResults(results)
    mouse = reader.gene_effects('app_nlgf', 'Trem2', EVERYTHING)['units'][0]
    assert mouse['replicate_unit'] == 'animal' and mouse['replicate_column'] == 'mouse_id'
    human = reader.gene_effects('sex', 'XIST', DATASETS)['units'][0]
    assert 'replicate_unit' in human and 'replicate_column' in human


def test_recurring_genes_rows_carry_the_strong_tier_and_the_age_adjustment(results):
    reader = fr.FacetResults(results)
    top = reader.recurring_genes('braak', DATASETS, limit=50)
    assert 'n_replicated_strong' in top and isinstance(top['n_replicated_strong'], int)
    for row in top['rows']:
        assert {'r_treat', 'replicated_effect', 'r_strong', 'replicated_strong',
                'persists_after_pathology_adjustment'} <= set(row)
        assert row['persists_after_pathology_adjustment'] is None            # only the age facet has the adjusted model
        assert row['replicated_strong'] in (None, True, False)


def test_adjusted_age_family_decides_persistence(results, monkeypatch):
    reader = fr.FacetResults(results)
    assert reader._adjusted_age_family('sex', DATASETS, True, 'human_postmortem', 'microglia') is None
    frame = pd.DataFrame({'replicated': [True, False], 'r_direction': ['up', 'up']}, index=['AAA', 'BBB'])
    monkeypatch.setattr(fr.FacetResults, 'replication_families',
                        lambda self, facet, datasets, exclude, scope: {'microglia': {'frame': frame}})
    adjusted = reader._adjusted_age_family('age', DATASETS, True, 'human_postmortem', 'microglia')
    assert adjusted is frame
    assert reader._adjusted_age_family('age', DATASETS, True, 'human_postmortem', 'astrocytes') is None


def test_gene_classes_remember_the_gtf_path_briefly(monkeypatch, tmp_path):
    import gene_classes
    gtf = tmp_path / 'genes.gtf'
    gtf.write_text('chrX\tsrc\tgene\t1\t100\t.\t+\t.\tgene_name "XISTX";\n')
    monkeypatch.setenv('ANTHIVE_GENE_GTF', str(gtf))
    monkeypatch.setattr(gene_classes, '_path_memo', None)
    assert gene_classes.gtf_path() == gtf
    calls = []
    monkeypatch.setattr(gene_classes, '_gtf_path_uncached', lambda: calls.append(1) or gtf)
    gene_classes.gtf_path()
    gene_classes.gtf_path()
    assert len(calls) == 0                                       # served from the memo
    monkeypatch.setenv('ANTHIVE_GENE_GTF', str(tmp_path / 'other.gtf'))
    gene_classes.gtf_path()
    assert len(calls) == 1                                       # another setting is not answered from the memo


def test_endpoint_gene_facet_effects_subsets_and_trims(serve):
    full = serve.get('/genes/XIST/facet-effects').json()
    assert set(full['facets']) == set(fr.FACET_ORDER) and 'by_scope' in full
    one = serve.get('/genes/XIST/facet-effects', params={'facet': 'sex, ant_braak'}).json()
    assert list(one['facets']) == ['sex', 'braak']
    assert set(one['by_scope']['human_postmortem']) <= {'sex', 'braak'}
    trimmed = serve.get('/genes/XIST/facet-effects', params={'facet': 'sex', 'include_units': 'false'}).json()
    card = trimmed['facets']['sex']
    assert card['units'] == [] and card['n_units'] == one['facets']['sex']['n_units'] > 0
    assert card['replication'] == one['facets']['sex']['replication']
    scoped = serve.get('/genes/XIST/facet-effects', params={'facet': 'sex', 'scope': 'human_postmortem'}).json()
    assert 'by_scope' not in scoped and scoped['facets']['sex']['scope'] == 'human_postmortem'
    assert serve.get('/genes/XIST/facet-effects', params={'facet': 'nonsense'}).status_code == 404
    assert one['facets']['sex'] == full['facets']['sex']


def test_endpoint_facet_tests_scope_and_reason_come_from_the_dataset(serve):
    xeno = serve.get('/databases/M1/mus/facet-tests').json()
    assert xeno['facet_scope'] == 'xenograft_human_in_mouse' and xeno['facet_exclude'] is False
    cache = serve.registry.metadata_cache
    cache['G3/ds3'] = {'facet_scope': 'xenograft_human_in_mouse'}
    body = serve.get('/databases/G3/ds3/facet-tests').json()
    assert body['status'] == 'not_tested' and body['facet_scope'] == 'xenograft_human_in_mouse'
    assert body['reason'] == 'no raw counts layer served'
    cache['G3/ds3'] = {'facet_scope': 'xenograft_human_in_mouse', 'facet_exclude': True,
                       'facet_exclude_reason': 'spatial technology (novast): no replicate-level cell-type pseudobulk'}
    body = serve.get('/databases/G3/ds3/facet-tests').json()
    assert body['facet_exclude'] is True and body['reason'].startswith('spatial technology (novast)')
    assert body['facet_exclude_reason'] == body['reason'] and body['facet_scope'] == 'xenograft_human_in_mouse'
    cache['G3/ds3'] = {'facet_scope': None, 'organism': 'mouse', 'experimental_system': 'in_vivo'}
    body = serve.get('/databases/G3/ds3/facet-tests').json()
    assert body['facet_scope'] is None and body['facet_exclude'] is False
    assert 'organism not human (mouse)' in body['reason'] and body['reason'].startswith('no facet scope')


_WARMUP_FUNCTIONS = {'_lower_thread_priority', '_warm_facet_results', '_warmup_visitor_kinds', '_as_visitor',
                     '_warm_donor_values', '_module_rank_warm_ids', '_warm_module_ranks', '_warm_caches', '_start_warmup',
                     '_facet_warm_gate', '_facet_warmup_done', '_disk_counts', '_cache_note'}


class _WarmRegistry:
    def __init__(self, hidden: frozenset):
        self._hidden = hidden
        self._databases_all = {'A/a': 'x', 'B/b': 'x', 'C/c': 'x'}

    def internal_db_ids(self) -> frozenset:
        return self._hidden

    def unavailable_ids(self) -> frozenset:
        return frozenset()


def _warmup_namespace(calls: List[Any], fail: bool = False, hidden: frozenset = frozenset(),
                      auth_mode: Optional[str] = 'authelia', requires_auth: bool = True) -> Dict[str, Any]:
    """The warm-up functions of ant-serve with fakes for the caches; ``calls`` records what ran and as whom."""
    from concurrent.futures import ThreadPoolExecutor
    tree = ast.parse(SERVE_PATH.read_text())
    body = [node for node in tree.body if getattr(node, 'name', None) in _WARMUP_FUNCTIONS]
    assert {node.name for node in body} == _WARMUP_FUNCTIONS

    class _Reader:
        def warm(self, datasets):
            calls.append(('facets', dataset_access.current_hidden()))
            if fail:
                raise RuntimeError('boom')
            return 3

        def prepare(self, datasets):
            return datasets

        @staticmethod
        def default_scope(facet):
            return 'human_postmortem'

        def scopes_with_results(self, facet, prepared):
            return ['human_postmortem'] if facet in ('sex', 'braak') else []

    class _Modules:
        def warm(self, datasets):
            calls.append(('modules', dataset_access.current_hidden()))
            return 1

    def donor_payload(facet, gene, module, cell_type, *rest):
        calls.append(('donor', facet, gene, cell_type, dataset_access.current_hidden()))
        return {}

    def rank_means(db_id, status=None):
        calls.append(('rank', db_id))
        if status is not None:
            status['built'] = db_id == 'B/b'                 # A/a comes from the disk cache, B/b is built
        return (object(), '') if db_id != 'C/c' else (None, 'no per-cell scores for this dataset')

    namespace: Dict[str, Any] = {
        'os': os, 'time': time, 'threading': threading, 'log': logging.getLogger('test-warmup'),
        'List': List, 'Tuple': Tuple, 'Dict': Dict, 'Any': Any, 'Callable': Callable, 'Sequence': Sequence, 'Optional': Optional,
        'ThreadPoolExecutor': ThreadPoolExecutor, 'get_warmup_settings': config.get_warmup_settings,
        '_HIDDEN_DB_IDS': dataset_access.HIDDEN_DB_IDS, 'registry': _WarmRegistry(hidden),
        '_access_settings': lambda: {'requires_auth': requires_auth, 'auth_mode': auth_mode},
        '_facet_results': lambda: _Reader(), '_module_results': lambda: _Modules(), '_facet_test_datasets': lambda: [],
        '_detection_tables': lambda: calls.append(('detection', dataset_access.current_hidden())),
        'facet_results_lib': fr, '_donor_units_payload': donor_payload, '_module_rank_means': rank_means,
        '_FACET_WARMUP_PENDING': set(), '_FACET_WARMUP_LOCK': threading.Lock(),
        '_FACET_WARMUP_STARTED': {'at': 0.0}, 'FACET_WARMUP_GATE_MAX_SECONDS': 900,
        '_hidden_db_ids': dataset_access.current_hidden, 'FacetCachesWarmingUp': type('FacetCachesWarmingUp', (Exception,), {})}
    exec(compile(ast.Module(body=body, type_ignores=[]), str(SERVE_PATH), 'exec', dont_inherit=True), namespace)
    return namespace


@pytest.fixture
def warm_env(monkeypatch):
    """Fast, deterministic warm-up settings: no pause, empty site config."""
    for name in list(os.environ):
        if name.startswith('ANTHIVE_WARMUP') or name == 'ANTHIVE_FACET_WARMUP':
            monkeypatch.delenv(name)
    monkeypatch.setenv('ANTHIVE_WARMUP_PAUSE_SECONDS', '0')
    monkeypatch.setattr(config, 'load_config', lambda *a, **k: {})
    return monkeypatch


def _join_warmup():
    for thread in threading.enumerate():
        if thread.name == 'cache-warmup':
            thread.join(10)


def test_startup_warmup_runs_in_a_thread_and_can_be_disabled(warm_env):
    calls: List[Any] = []
    namespace = _warmup_namespace(calls)
    warm_env.setenv('ANTHIVE_FACET_WARMUP', '0')         # the older switch still works
    namespace['_start_warmup']()
    assert calls == []
    warm_env.delenv('ANTHIVE_FACET_WARMUP')
    warm_env.setenv('ANTHIVE_WARMUP', 'false')
    namespace['_start_warmup']()
    assert calls == []
    warm_env.delenv('ANTHIVE_WARMUP')
    namespace['_start_warmup']()
    _join_warmup()
    assert ('facets', frozenset()) in calls and ('rank', 'A/a') in calls


def test_warmup_builds_the_caches_of_both_visitor_kinds_when_internal_data_is_hidden(warm_env):
    calls: List[Any] = []
    hidden = frozenset({'B/b'})
    warm_env.setenv('ANTHIVE_WARMUP_MODULE_RANK_DATASETS', 'C/c,nope/x')
    _warmup_namespace(calls, hidden=hidden)['_warm_caches']()
    facets = [entry for entry in calls if entry[0] == 'facets']
    assert facets == [('facets', frozenset()), ('facets', hidden)]          # signed-in first, then anonymous
    assert ('detection', hidden) in calls and ('modules', hidden) in calls
    donors = [entry for entry in calls if entry[0] == 'donor']
    assert donors == [('donor', 'sex', 'TREM2', 'microglia', frozenset()), ('donor', 'braak', 'TREM2', 'microglia', frozenset()),
                      ('donor', 'sex', 'TREM2', 'microglia', hidden), ('donor', 'braak', 'TREM2', 'microglia', hidden)]
    ranks = [entry[1] for entry in calls if entry[0] == 'rank']
    assert ranks == ['C/c', 'A/a', 'B/b']                                    # priority list first, unknown ids dropped
    assert dataset_access.current_hidden() == frozenset()                    # the visibility does not leak


def test_warmup_visitor_kinds_follow_the_site(warm_env):
    hidden = frozenset({'B/b'})

    def kinds(anonymous: bool = True, **options) -> List[str]:
        return [label for label, _ in _warmup_namespace([], **options)['_warmup_visitor_kinds'](anonymous)]

    assert kinds() == ['all']                                                 # nothing hidden: one kind
    assert kinds(hidden=hidden, requires_auth=False) == ['all']
    assert kinds(hidden=hidden) == ['signed-in', 'anonymous']
    assert kinds(hidden=hidden, auth_mode='none') == ['anonymous']           # nobody signs in on auth.mode none
    assert kinds(False, hidden=hidden) == ['signed-in']
    assert kinds(False, hidden=hidden, auth_mode='none') == ['anonymous']    # the only visitors are anonymous


def test_warmup_module_ranks_modes(warm_env):
    calls: List[Any] = []
    namespace = _warmup_namespace(calls)
    assert namespace['_module_rank_warm_ids']('off', ['A/a']) == []
    assert namespace['_module_rank_warm_ids']('priority', ['C/c', 'Z/z']) == ['C/c']
    assert namespace['_module_rank_warm_ids']('all', ['C/c']) == ['C/c', 'A/a', 'B/b']
    assert namespace['_warm_module_ranks'](['A/a', 'C/c'], 2, 0) == 1        # C/c has no sidecar


def test_warmup_module_ranks_pause_only_after_a_build(warm_env):
    """2.46.4 paused after every dataset, also after a table read from <tmp_dir>/module_rank or a dataset without a
    sidecar: a restart with every table cached took datasets x pause (153 x 0.5 s = 77 s on intern)."""
    namespace = _warmup_namespace([])
    started = time.monotonic()
    assert namespace['_warm_module_ranks'](['A/a', 'C/c'] * 5, 1, 0.3) == 5     # cached or no sidecar: no pause
    assert time.monotonic() - started < 0.3
    started = time.monotonic()
    assert namespace['_warm_module_ranks'](['A/a', 'B/b'], 1, 0.3) == 2         # one build: one pause
    assert 0.3 <= time.monotonic() - started < 0.6


def test_warmup_failure_is_logged_not_raised(warm_env, caplog):
    calls: List[Any] = []
    namespace = _warmup_namespace(calls, fail=True)
    with caplog.at_level(logging.WARNING, logger='test-warmup'):
        namespace['_warm_caches']()
    assert calls[0] == ('facets', frozenset()) and 'warm-up failed' in caplog.text
    assert ('rank', 'A/a') in calls                                          # later stages still run


def test_warmup_settings_defaults_env_and_errors(monkeypatch):
    for name in list(os.environ):
        if name.startswith('ANTHIVE_WARMUP') or name == 'ANTHIVE_FACET_WARMUP':
            monkeypatch.delenv(name)
    settings = config.get_warmup_settings({})
    assert settings == {'enabled': True, 'anonymous': True, 'donor_genes': ['TREM2'], 'donor_cell_type': 'microglia',
                        'module_ranks': 'all', 'module_rank_datasets': [], 'workers': 1, 'pause_seconds': 0.5}
    block = {'warmup': {'enabled': False, 'donor_genes': [], 'module_ranks': 'priority',
                        'module_rank_datasets': ['L26/PSY'], 'workers': 2}}
    settings = config.get_warmup_settings(block)
    assert (settings['enabled'], settings['donor_genes'], settings['module_ranks'], settings['workers']) == (
        False, [], 'priority', 2)
    monkeypatch.setenv('ANTHIVE_WARMUP', '1')
    monkeypatch.setenv('ANTHIVE_WARMUP_DONOR_GENES', 'APOE, SPP1')
    settings = config.get_warmup_settings(block)
    assert settings['enabled'] is True and settings['donor_genes'] == ['APOE', 'SPP1']
    monkeypatch.setenv('ANTHIVE_FACET_WARMUP', '0')
    assert config.get_warmup_settings(block)['enabled'] is False
    with pytest.raises(config.ConfigError):
        config.get_warmup_settings({'warmup': {'module_ranks': 'some'}})
    with pytest.raises(config.ConfigError):
        config.get_warmup_settings({'warmup': {'workers': 4}})


def test_default_yaml_declares_the_warmup_block(monkeypatch):
    import yaml
    for name in list(os.environ):
        if name.startswith('ANTHIVE_WARMUP') or name == 'ANTHIVE_FACET_WARMUP':
            monkeypatch.delenv(name)
    defaults = yaml.safe_load((REPO_ROOT / 'anthive.default.yaml').read_text())
    assert config.get_warmup_settings(defaults) == config.get_warmup_settings({})
    assert set(defaults['warmup']) == {'enabled', 'anonymous', 'donor_genes', 'donor_cell_type', 'module_ranks',
                                       'module_rank_datasets', 'workers', 'pause_seconds'}


def test_facet_caches_keep_one_entry_per_visibility(results):
    """A signed-in and an anonymous caller do not evict each other's gene tables and families."""
    reader = fr.FacetResults(results)
    builds: List[int] = []
    original = reader._build_gene_tables

    def counting(datasets):
        builds.append(len(datasets))
        return original(datasets)

    reader._build_gene_tables = counting  # type: ignore[assignment]
    everyone = DATASETS
    anonymous = [d for d in DATASETS if d['db_id'] != 'G2/ds2']
    for _ in range(3):
        reader.facet_gene_table('braak', everyone, 'human_postmortem')
        reader.facet_gene_table('braak', anonymous, 'human_postmortem')
    assert builds == [len(reader.prepare(everyone).datasets), len(reader.prepare(anonymous).datasets)]
    assert reader.prepare(everyone).visibility != reader.prepare(anonymous).visibility
    families = reader.replication_families('braak', everyone, True, 'human_postmortem')
    assert reader.replication_families('braak', anonymous, True, 'human_postmortem') is not families
    assert reader.replication_families('braak', everyone, True, 'human_postmortem') is families


def test_xenograft_sex_facets_are_registered_with_their_columns_and_info():
    from facet_results import FACET_COLUMN, FACET_INFO, FACET_ORDER, HUMAN_CELL_SEX_FACETS
    assert FACET_ORDER[:3] == ('sex', 'graft_sex', 'host_sex')
    assert FACET_COLUMN == {'graft_sex': 'ant_sex'} and HUMAN_CELL_SEX_FACETS == ('sex', 'graft_sex')
    assert 'donor line' in FACET_INFO['graft_sex']['contrast'] and 'host mouse' in FACET_INFO['host_sex']['contrast']


def test_module_counts_use_the_parametric_q_when_residual_df_is_large(tmp_path):
    rows = _module_rows('G9/big', 'sex', 'microglial cell')
    for row in rows:
        row['df'] = 40.0                       # parametric basis: q_param decides (modA only)
        if row['module'] == 'modA':
            row['std_effect'] = -0.7
    frame = pd.DataFrame(rows)
    group = tmp_path / 'G9'
    group.mkdir()
    frame.to_parquet(group / 'big.facet_module_tests.parquet')
    summary = fr.FacetResults(tmp_path).summary('G9/big', 'G9', 'big')
    methods = {(m['method'], m['source']): m for m in summary['units'][0]['modules']}
    assert {k: methods[('pseudobulk', 'gene_list')][k] for k in ('n_q05', 'n_up', 'n_down')} == {'n_q05': 1, 'n_up': 0, 'n_down': 1}


# ── 2.46.1: facet routes answer 503 warming_up instead of blocking during the warm-up ──

def test_facet_routes_answer_warming_up_while_the_warmup_builds_their_kind(serve):
    pending = serve.namespace['_FACET_WARMUP_PENDING']
    pending.add(frozenset())                                   # signed-in / everyone: still warming up
    serve.namespace['_FACET_WARMUP_STARTED']['at'] = time.monotonic()
    try:
        # review C4: an unknown facet is still a 404, not a 503
        assert serve.get('/facets/no_such_facet/effects?gene=TREM2').status_code in (400, 404)
        assert serve.get('/genes/TREM2/facet-effects?facet=no_such_facet').status_code in (400, 404)
        assert serve.get('/facets/sex/donor-values?gene=TREM2&cell_type=microglia&scope=nonsense').status_code in (400, 404)
        assert serve.get('/facets/sex/donor-values?cell_type=microglia').status_code == 400       # neither gene nor module
        for path in ('/genes/TREM2/facet-effects', '/facets/sex/effects?gene=TREM2', '/facets/sex/effects/top',
                     '/facets/sex/effects/overview', '/facets/sex/tests', '/genes/TREM2/detection',
                     '/facets/cohorts', '/facets/sex/donor-values?gene=TREM2&cell_type=microglia',
                     '/facets/sex/donor-plot.png?gene=TREM2&cell_type=microglia'):
            response = serve.get(path)
            assert response.status_code == 503, path
            assert response.json() == {'status': 'warming_up', 'retry_after': 30,
                                       'message': 'The facet caches are being built after a server start; '
                                                  'try again in a minute.'}
            assert response.headers['Retry-After'] == '30'
        # another kind of caller (anonymous with hidden internal data) is not held back by this kind
        pending.clear()
        pending.add(frozenset({'G2/ds2'}))
        assert serve.get('/genes/TREM2/facet-effects').status_code == 200
    finally:
        pending.clear()
    assert serve.get('/genes/TREM2/facet-effects').status_code == 200
    assert serve.get('/databases/G1/ds1/facet-tests').status_code == 200     # per-dataset routes never wait


def test_warmup_marks_each_kind_ready_when_its_facet_caches_are_built(warm_env):
    calls: List[Any] = []
    hidden = frozenset({'B/b'})
    namespace = _warmup_namespace(calls, hidden=hidden)
    pending = namespace['_FACET_WARMUP_PENDING']
    seen: List[Any] = []
    original_warm = namespace['_warm_facet_results']

    def watching_warm(*args):
        seen.append(set(pending))
        return original_warm(*args)
    namespace['_warm_facet_results'] = watching_warm
    namespace['_start_warmup']()
    _join_warmup()
    assert seen == [{frozenset(), hidden}, {hidden}]        # signed-in done before the anonymous kind starts
    assert pending == set()


def test_warmup_ends_with_one_summary_line_of_its_phases(warm_env, caplog):
    """2.46.5 scratch-site check: one "warm-up done in N s" line with per-phase timings and the cache use."""
    calls: List[Any] = []
    namespace = _warmup_namespace(calls)
    with caplog.at_level(logging.INFO, logger='test-warmup'):
        namespace['_warm_caches']()
    done = [record.getMessage() for record in caplog.records if record.getMessage().startswith('warm-up done in ')]
    assert len(done) == 1
    line = done[0]
    for phase in ('facet results', 'module families', 'gene detection', 'donor values', 'module rank tables'):
        assert phase in line
    assert 'facet results' in line and '(no cache)' in line               # this reader has no disk cache
    assert 'module rank tables' in line and '1 loaded, 1 built' in line   # A/a from the cache, B/b built
    assert namespace['_cache_note']((5, 0), (9, 0), True) == 'loaded from cache'
    assert namespace['_cache_note']((5, 0), (5, 3), True) == 'built'


def test_warmup_failure_still_releases_the_gate(warm_env):
    namespace = _warmup_namespace([], fail=True)
    namespace['_start_warmup']()
    _join_warmup()
    assert namespace['_FACET_WARMUP_PENDING'] == set()
    namespace['_facet_warm_gate']()                          # does not raise


def test_the_warm_gate_opens_after_its_time_limit(serve):
    """C4: a stuck warm-up cannot keep the facet routes at 503 forever."""
    namespace = serve.namespace
    namespace['_FACET_WARMUP_PENDING'].add(frozenset())
    namespace['_FACET_WARMUP_STARTED']['at'] = time.monotonic() - namespace['FACET_WARMUP_GATE_MAX_SECONDS'] - 1
    try:
        assert serve.get('/genes/TREM2/facet-effects').status_code == 200
        assert namespace['_FACET_WARMUP_PENDING'] == set()
    finally:
        namespace['_FACET_WARMUP_PENDING'].clear()


# ── disk cache of the warm-up (lib/warm_cache.py) ──────────────────────────────

import warm_cache  # noqa: E402

ALL_DATASETS = DATASETS + MOUSE_DATASETS


def _events(reader: fr.FacetResults, prefix: str) -> List[str]:
    return [outcome for name, outcome in reader.disk.events if name.startswith(prefix)]


def _bump(path: Path) -> None:
    """Move a file's mtime forward (a rewrite within the same clock tick keeps the old mtime)."""
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))


def test_disk_cache_is_reused_by_the_next_process(results, tmp_path):
    cache = tmp_path / 'facet_cache'
    first = fr.FacetResults(results, cache_dir=cache)
    families = first.replication_families('braak', ALL_DATASETS)
    first.summary('G1/ds1', 'G1', 'ds1', current_sha256='abc123')
    assert _events(first, 'gene_tables') == ['miss', 'write']
    assert _events(first, 'gene_families') == ['miss', 'write']
    second = fr.FacetResults(results, cache_dir=cache)                  # a restart: empty memory
    again = second.replication_families('braak', ALL_DATASETS)
    assert _events(second, 'gene_tables') == ['hit'] and _events(second, 'gene_families') == ['hit']
    assert set(again) == set(families)
    for group in families:
        pd.testing.assert_frame_equal(again[group]['frame'], families[group]['frame'])
        pd.testing.assert_frame_equal(again[group]['per_cohort'], families[group]['per_cohort'])
    assert second.summary('G1/ds1', 'G1', 'ds1', current_sha256='abc123') == \
        first.summary('G1/ds1', 'G1', 'ds1', current_sha256='abc123')
    assert _events(second, 'summary') == ['hit']
    # the card served from the reloaded tables is the card of a fresh build
    assert second.gene_effects('braak', 'PTPRG', ALL_DATASETS) == fr.FacetResults(results).gene_effects(
        'braak', 'PTPRG', ALL_DATASETS)
    assert not list(cache.glob('.tmp-*'))


def test_disk_cache_misses_when_a_dataset_version_changes(results, tmp_path):
    cache = tmp_path / 'facet_cache'
    fr.FacetResults(results, cache_dir=cache).warm(ALL_DATASETS)
    fr.FacetResults(results, cache_dir=cache).summary('G1/ds1', 'G1', 'ds1', current_sha256='abc123')
    changed = [{**dataset, 'sha256': 'new-version'} if dataset['db_id'] == 'G1/ds1' else dataset
               for dataset in ALL_DATASETS]
    reader = fr.FacetResults(results, cache_dir=cache)
    reader.facet_gene_table('braak', changed, 'human_postmortem')
    assert _events(reader, 'gene_tables') == ['miss', 'write']       # a dataset attribute is part of the key
    summary = reader.summary('G1/ds1', 'G1', 'ds1', current_sha256='new-version')
    assert _events(reader, 'summary-G1/ds1') == ['miss', 'write'] and summary['dataset_changed'] is True


def test_disk_cache_misses_when_the_code_changes(results, tmp_path, monkeypatch):
    cache = tmp_path / 'facet_cache'
    fr.FacetResults(results, cache_dir=cache).warm(ALL_DATASETS)
    monkeypatch.setattr(warm_cache, 'code_version', lambda: 'another release')
    reader = fr.FacetResults(results, cache_dir=cache)
    reader.warm(ALL_DATASETS)
    assert reader.disk.hits == 0 and reader.disk.misses > 0
    assert 'hit' not in _events(reader, 'gene_')


def test_disk_cache_recomputes_only_the_families_of_a_changed_result_file(results, tmp_path):
    cache = tmp_path / 'facet_cache'
    first = fr.FacetResults(results, cache_dir=cache)
    before = first.replication_families('braak', ALL_DATASETS)['microglia']['frame'].loc['PTPRG', 'median_logFC']
    first.replication_families('sex', ALL_DATASETS, scope='xenograft_human_in_mouse')
    # ant-facet-test reruns G2/ds2: PTPRG now goes down there
    path = results / 'G2' / 'ds2.facet_tests.parquet'
    rows = pd.read_parquet(path)
    rows.loc[(rows['facet'] == 'braak') & (rows['gene'] == 'PTPRG'), 'logFC'] = -0.6
    rows.to_parquet(path)
    _bump(path)
    second = fr.FacetResults(results, cache_dir=cache)
    after = second.replication_families('braak', ALL_DATASETS)['microglia']['frame'].loc['PTPRG', 'median_logFC']
    assert after != pytest.approx(before) and after == pytest.approx((0.5 - 0.6) / 2)   # never the stale value
    mouse = second.replication_families('sex', ALL_DATASETS, scope='xenograft_human_in_mouse')
    events = [(name, outcome) for name, outcome in second.disk.events if name.startswith('gene_families')]
    assert ('gene_families-braak-human_postmortem-True', 'miss') in events
    # the mouse family's datasets did not change: loaded, not recomputed (the gene tables were rebuilt)
    assert ('gene_families-sex-xenograft_human_in_mouse-True', 'hit') in events
    assert ('gene_families-sex-xenograft_human_in_mouse-True', 'miss') not in events
    assert set(mouse) == {'microglia'}


def test_disk_cache_misses_when_the_cohort_table_changes(results, tmp_path):
    cache = tmp_path / 'facet_cache'
    fr.FacetResults(results, cache_dir=cache).replication_families('braak', ALL_DATASETS)
    table = results / fr.COHORT_TABLE_NAME
    table.write_text(table.read_text().replace('CohortB\tmicroglia\tanchor\tG2/ds2', 'CohortB\tmicroglia\tdo not count\tG2/ds2'))
    _bump(table)
    reader = fr.FacetResults(results, cache_dir=cache)
    families = reader.replication_families('braak', ALL_DATASETS)
    assert _events(reader, 'gene_families') == ['miss', 'write']
    assert int(families['microglia']['frame'].loc['PTPRG', 'm']) == 1      # G2/ds2 no longer counts


def test_untested_summaries_stay_out_of_the_disk_cache(results, tmp_path):
    reader = fr.FacetResults(results, cache_dir=tmp_path / 'facet_cache')
    assert reader.summary('G3/ds3', 'G3', 'ds3')['status'] != 'tested'
    assert reader.summary('G1/ds1', 'G1', 'ds1')['status'] == 'tested'
    names = {path.name for path in (tmp_path / 'facet_cache').glob('summary-*')}
    assert any(name.startswith('summary-G1_ds1') for name in names)
    assert not any(name.startswith('summary-G3') for name in names)


def test_module_families_disk_cache_follows_the_directionless_sets(results, tmp_path):
    cache = tmp_path / 'facet_cache'
    first = ModuleResults(fr.FacetResults(results, cache_dir=cache))
    families = first.families('sex', ALL_DATASETS)
    second_reader = fr.FacetResults(results, cache_dir=cache)
    again = ModuleResults(second_reader).families('sex', ALL_DATASETS)
    assert _events(second_reader, 'module_tables') == ['hit'] and _events(second_reader, 'module_families') == ['hit']
    assert set(again) == set(families)
    for key in families:
        pd.testing.assert_frame_equal(again[key]['frame'], families[key]['frame'])
    # the gene set store now calls modA directionless: the tables come from disk, the families are recomputed
    third_reader = fr.FacetResults(results, cache_dir=cache)
    flagged = ModuleResults(third_reader, directionless=lambda key: key.endswith('/modA')).families('sex', ALL_DATASETS)
    assert _events(third_reader, 'module_tables') == ['hit']
    assert _events(third_reader, 'module_families') == ['miss', 'write']
    assert all('Study/Exp/modA' not in family['frame'].index for family in flagged.values())

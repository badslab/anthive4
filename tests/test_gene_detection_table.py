"""detection_table on the gene statistics index as GeneStatsIndex keeps it: categorical dataset and gene columns.

A categorical's map() runs over every category, so a dataset in the index that is not a candidate (not a single
cell type, too few cells, stale) raised KeyError and every facet gene view answered 500 (2026-12-03).
"""
import pandas as pd

import gene_detection


def _candidates():
    return {
        'A/MIC': {'scope': 'human_postmortem', 'group': 'microglia', 'n_cells': 5000},
        'B/MIC': {'scope': 'human_postmortem', 'group': 'microglia', 'n_cells': 5000},
        'C/AST': {'scope': 'human_postmortem', 'group': 'astrocyte', 'n_cells': 5000},
        'D/ALL': {'scope': 'human_postmortem', 'group': None, 'n_cells': 50000},     # mixed: not eligible
    }


def _frame(categorical: bool) -> pd.DataFrame:
    frame = pd.DataFrame({
        'dataset': ['A/MIC', 'A/MIC', 'B/MIC', 'C/AST', 'D/ALL', 'E/OLD'],
        'gene': ['TREM2', 'P2RY12', 'TREM2', 'GFAP', 'TREM2', 'TREM2'],
        'n_cells': [5000] * 6,
        'pct_nonzero': [40.0, 90.0, 60.0, 80.0, 5.0, 1.0],
    })
    if categorical:
        frame['dataset'] = frame['dataset'].astype('category')
        frame['gene'] = frame['gene'].astype('category')
    return frame


def test_categorical_index_with_non_candidate_datasets():
    tables = gene_detection.detection_table(_frame(categorical=True), _candidates())
    assert set(tables) == {('human_postmortem', 'microglia'), ('human_postmortem', 'astrocyte')}
    microglia = tables[('human_postmortem', 'microglia')]
    assert microglia.loc['trem2', 'pct_median'] == 50.0
    assert microglia.loc['trem2', 'n_datasets'] == 2
    assert microglia.loc['trem2', 'n_group_datasets'] == 2
    assert list(tables[('human_postmortem', 'astrocyte')].index) == ['gfap']


def test_categorical_and_plain_frames_agree():
    plain = gene_detection.detection_table(_frame(categorical=False), _candidates())
    coded = gene_detection.detection_table(_frame(categorical=True), _candidates())
    assert plain.keys() == coded.keys()
    for key in plain:
        pd.testing.assert_frame_equal(plain[key].sort_index(), coded[key].sort_index(), check_dtype=False)


def test_stale_dataset_is_left_out():
    tables = gene_detection.detection_table(_frame(categorical=True), _candidates(), fresh=lambda db_id: db_id != 'B/MIC')
    microglia = tables[('human_postmortem', 'microglia')]
    assert microglia.loc['trem2', 'n_datasets'] == 1
    assert microglia.loc['trem2', 'n_group_datasets'] == 2

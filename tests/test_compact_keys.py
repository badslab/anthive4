"""Coded keys of the gene indexes behave like the dicts they replace (GitLab #110)."""
import pandas as pd

from compact_keys import CodedKeys
from gene_stats_index import GeneStatsIndex
from gene_variance_index import GeneVarianceIndex


def test_coded_keys_match_a_dict_with_last_row_winning():
    datasets = ['A', 'A', 'B', 'A', 'B']
    genes = ['apoe', 'trem2', 'apoe', 'apoe', 'Apoe']
    keys = CodedKeys([datasets, genes])
    reference = {key: row for row, key in enumerate(zip(datasets, genes))}
    for key, row in reference.items():
        assert keys.get(key) == row
    assert keys.get(('A', 'missing')) is None and keys.get(('Z', 'apoe')) is None and keys.get(('B', 'trem2')) is None


def test_gene_stats_index_lookups_on_coded_keys(tmp_path):
    path = tmp_path / 'gene_stats_index.parquet'
    pd.DataFrame({'dataset': ['G/a', 'G/a', 'G/b'], 'gene': ['APOE', 'apoe', 'TREM2'], 'layer': ['X'] * 3,
                  'n_cells': [10, 11, 12], 'pct_nonzero': [1.0, 2.0, 3.0]}).to_parquet(path)
    index = GeneStatsIndex(path)
    index.load()
    assert index.lookup('G/a', 'APOE', case_sensitive=True)['n_cells'] == 10
    assert index.lookup('G/a', 'apoe', case_sensitive=True)['n_cells'] == 11
    assert index.lookup('G/a', 'Apoe')['n_cells'] == 11                  # case-insensitive: last row, as before
    assert index.lookup('G/b', 'apoe') is None and index.lookup('G/c', 'TREM2') is None
    assert str(index.frame()['dataset'].dtype) == 'category'


def test_gene_variance_index_lookup_and_top_on_coded_keys(tmp_path):
    path = tmp_path / 'gene_variance_index.parquet'
    pd.DataFrame({'dataset': ['G/a'] * 3, 'gene': ['APOE', 'TREM2', 'APOE'], 'facet': ['ant_sex', 'ant_sex', 'ant_age'],
                  'signal': [0.1, 0.9, 0.5], 'facet_type': ['cat'] * 3, 'layer': ['X'] * 3,
                  'n_cells': [5] * 3, 'n_groups': [2] * 3}).to_parquet(path)
    index = GeneVarianceIndex(path)
    index.load()
    assert index.lookup('G/a', 'APOE', 'ant_age')['signal'] == 0.5
    assert index.lookup('G/a', 'APOE', 'ant_braak') is None
    assert [row['gene'] for row in index.top_by_facet('G/a', 'ant_sex', 5)] == ['TREM2', 'APOE']

"""Case-insensitive gene lookup prefers the exact-case gene (GitLab #22).

A xenograft dataset holds human and mouse genes (APOE and Apoe). 'Apoe'
used to resolve to APOE (ORDER BY gene_name LIMIT 1, and a last-wins dict in
get_gene_stats), so the mouse gene could not be plotted.
"""
import duckdb
import pytest

import test_anthive_db_query_paths as query_paths
from anthive_db import AnthiveDB, clear_obs_summary_memo


@pytest.fixture
def mixed_case_db(tmp_path, monkeypatch):
    genes = ['APOE', 'TREM2', 'CX3CR1', 'P2RY12', 'CTRL1', 'CTRL2', 'Apoe', 'SILENT']
    monkeypatch.setattr(query_paths, 'GENE_NAMES', genes)
    clear_obs_summary_memo()
    path = query_paths.build_dataset(tmp_path)
    con = duckdb.connect(str(path))
    con.execute("CREATE VIEW genes AS SELECT * FROM __genes")
    con.close()
    handle = AnthiveDB(path)
    yield handle
    handle.close()


def test_search_genes_exact_prefers_exact_case(mixed_case_db):
    assert mixed_case_db.search_genes('Apoe', exact=True, case_sensitive=False, limit=1) == ['Apoe']
    assert mixed_case_db.search_genes('APOE', exact=True, case_sensitive=False, limit=1) == ['APOE']
    # no exact-case match: the first in sort order, as before
    assert mixed_case_db.search_genes('apoe', exact=True, case_sensitive=False, limit=1) == ['APOE']
    assert mixed_case_db.search_genes('Apoe', case_sensitive=False)[0] == 'Apoe'


def test_gene_stats_case_insensitive_prefers_exact_case(mixed_case_db):
    stats = mixed_case_db.get_gene_stats(['Apoe', 'APOE', 'trem2'], case_sensitive=False)
    by_query = {row.get('query', row.get('gene')): row for row in stats}
    names = [row['gene'] for row in stats]
    assert 'Apoe' in names and 'APOE' in names
    assert len(stats) == 3, by_query

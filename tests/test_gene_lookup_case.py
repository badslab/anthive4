"""Case-insensitive gene lookup prefers the exact-case gene (GitLab #22).

A xenograft dataset holds human and mouse genes (APOE and Apoe). 'Apoe'
used to resolve to APOE (ORDER BY gene_name LIMIT 1, and a last-wins dict in
get_gene_stats), so the mouse gene could not be plotted.
"""
import duckdb
import pandas as pd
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


def test_resolve_gene_id_exact_case_first(mixed_case_db):
    ids = dict(mixed_case_db._conn.execute("SELECT gene_name, gene_id FROM __genes").fetchall())
    assert mixed_case_db.resolve_gene_id('Apoe') == ids['Apoe']
    assert mixed_case_db.resolve_gene_id('APOE') == ids['APOE']
    assert mixed_case_db.resolve_gene_id('apoe') == ids['APOE']      # no exact case: first in name order
    assert mixed_case_db.resolve_gene_id('trem2') == ids['TREM2']
    assert mixed_case_db.resolve_gene_id('NOPE') is None              # no __varcat in this dataset


def test_resolve_gene_id_varcat_fallback_picks_one_id(tmp_path, monkeypatch):
    """Ensembl-indexed dataset: a symbol shared by two ids resolves to one of them, deterministically."""
    genes = ['ENSG01', 'ENSG02', 'ENSG03', 'ENSG04', 'ENSG05', 'ENSG06', 'ENSG07', 'ENSG08']
    monkeypatch.setattr(query_paths, 'GENE_NAMES', genes)
    clear_obs_summary_memo()
    path = query_paths.build_dataset(tmp_path)
    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE __varcat (gene_id INTEGER, feature_name VARCHAR)")
    con.execute("INSERT INTO __varcat VALUES (0, 'APOE'), (1, 'Apoe'), (2, 'DUP'), (3, 'DUP'), (4, 'TREM2')")
    con.close()
    handle = AnthiveDB(path)
    try:
        assert handle.resolve_gene_id('Apoe') == 1
        assert handle.resolve_gene_id('APOE') == 0
        assert handle.resolve_gene_id('dup') == 2
        assert handle.resolve_gene_id('ENSG05') == 4                  # __genes first
        assert handle.resolve_gene_id('NOPE') is None
    finally:
        handle.close()


def test_donor_values_count_fetcher_reads_one_gene(mixed_case_db, tmp_path):
    """/facets/{facet}/donor-values read the counts of APOE and Apoe together for either name (GitLab #22)."""
    from contextlib import contextmanager

    import test_facet_results as facet_tests

    @contextmanager
    def pooled_db(db_id):
        yield mixed_case_db

    results = tmp_path / 'store' / '_facet_tests'
    results.mkdir(parents=True)
    client = facet_tests.build_serve(results, pooled_db=pooled_db)
    fetch = client.namespace['_gene_count_fetcher']('G1/ds1', 'X')
    ids = dict(mixed_case_db._conn.execute("SELECT gene_name, gene_id FROM __genes").fetchall())
    source = mixed_case_db._layer_source_for_gene_filter('X')
    for name in ('Apoe', 'APOE'):
        expected = mixed_case_db._conn.execute(
            f"SELECT cell_id, value FROM {source} WHERE gene_id = ? ORDER BY cell_id", [ids[name]]).df()
        frame = fetch(0, name)
        assert frame is not None and frame['cell_id'].is_unique
        pd.testing.assert_frame_equal(frame.sort_values('cell_id').reset_index(drop=True), expected)
    assert not fetch(0, 'Apoe').equals(fetch(0, 'APOE'))
    assert fetch(0, 'NOPE') is None

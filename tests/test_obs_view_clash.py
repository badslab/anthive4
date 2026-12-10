"""Duplicate public column names in an obs view (GitLab #23).

A stored ``ant_cell_type`` next to ``obs_rename: {celltype: ant_cell_type}``
used to be served silently as ``ant_cell_type`` and ``ant_cell_type_1``.
"""
import logging

import duckdb
import pandas as pd
import pytest

import facet_lint
from anthive_db import AnnotationWriter, AnnotationWriterError, ObsViewClashError, build_obs_view_sql

API = {'obs_rename': {'celltype': 'ant_cell_type'}}
CELLS = [f'c{i}' for i in range(6)]


def _dataset(path):
    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE __cells (cell_id INTEGER PRIMARY KEY, cell_name VARCHAR)")
    con.execute("CREATE TABLE __obscat (cell_id INTEGER PRIMARY KEY, celltype VARCHAR)")
    for cell_id, name in enumerate(CELLS):
        con.execute("INSERT INTO __cells VALUES (?, ?)", [cell_id, name])
        con.execute("INSERT INTO __obscat VALUES (?, ?)", [cell_id, 'mg' if cell_id % 2 else 'astro'])
    con.execute(build_obs_view_sql('obscat', '__obscat', ['cell_id', 'celltype'], API))
    con.close()


def test_builder_refuses_or_warns_on_a_clash(caplog):
    columns = ['cell_id', 'celltype', 'ant_cell_type']
    with pytest.raises(ObsViewClashError, match='ant_cell_type'):
        build_obs_view_sql('obscat', '__obscat', columns, API, on_clash='raise')
    with pytest.raises(ObsViewClashError):
        build_obs_view_sql('obscat', '__obscat', columns, API, on_clash=['ANT_CELL_TYPE'])
    with caplog.at_level(logging.WARNING):
        build_obs_view_sql('obscat', '__obscat', columns, API, on_clash=['other_col'])
        build_obs_view_sql('obscat', '__obscat', columns, API)
    assert sum('ant_cell_type' in r.getMessage() for r in caplog.records) == 2
    # no clash, no warning
    build_obs_view_sql('obscat', '__obscat', ['cell_id', 'celltype'], API, on_clash='raise')


def test_annotation_writer_refuses_a_column_that_clashes_with_a_rename(tmp_path):
    path = tmp_path / 'ds.duckdb'
    _dataset(path)
    with pytest.raises(AnnotationWriterError, match='ant_cell_type'):     # what the tools catch
        with AnnotationWriter(path, annotator='t', run_id='r1') as writer:
            writer.api_config = API
            writer.add_categorical('ant_cell_type', pd.Series({name: 'x' for name in CELLS}))
            writer.commit()
    con = duckdb.connect(str(path), read_only=True)
    try:
        stored = [r[0] for r in con.execute("SELECT column_name FROM information_schema.columns "
                                            "WHERE table_name = '__obscat'").fetchall()]
        served = [r[0] for r in con.execute("SELECT column_name FROM information_schema.columns "
                                            "WHERE table_name = 'obscat'").fetchall()]
    finally:
        con.close()
    assert 'ant_cell_type' not in stored            # rolled back
    assert 'ant_cell_type_1' not in served


def test_lint_reports_the_clash():
    findings = facet_lint.lint_api_data(API, {'celltype': 'categorical', 'ant_cell_type': 'categorical'},
                                        lambda column: [])
    clash = [f for f in findings if f.rule == 'public_name_clash']
    assert len(clash) == 1 and clash[0].severity == facet_lint.ERROR
    hidden = dict(API, obs_hidden=['ant_cell_type'])
    assert not [f for f in facet_lint.lint_api_data(hidden, {'celltype': 'categorical',
                                                             'ant_cell_type': 'categorical'}, lambda c: [])
                if f.rule == 'public_name_clash']

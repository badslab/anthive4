"""The served views and facet_mapping agree on value matching (GitLab #19, #20, #91).

``build_obs_view_sql`` turns the ``api:`` value operations into SQL and
``facet_mapping.translate`` describes them for ``/facets``. Both now use
``lib/value_match.py``. These tests build the views on a tmp duckdb with
generated keys and compare every cell the view serves with what
``translate`` says the cell becomes.
"""
from __future__ import annotations

import math
import random
import sys
from pathlib import Path

import duckdb
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / 'lib'))

import facet_lint  # noqa: E402
import facet_mapping  # noqa: E402
import value_match  # noqa: E402
from anthive_db import build_obs_view_sql  # noqa: E402

TEXT_VALUES = ['3', '3.0', 'NA', 'III', "o'k", '0', '-1', 'True', None]
NUMBER_VALUES = [3.0, 4.0, -1.0, 0.0, 2.5, None]
KEY_POOL = [3, 3.0, '3', '3.0', 'NA', True, -1, 0, '0', 'x', "o'k", 2.5, '2.5', 'nan']
TARGET_POOL = ['III', 'low', 30, '30', None, 'four', 7.5]


def _build(tmp_path: Path, api: dict) -> duckdb.DuckDBPyConnection:
    n_cells = len(TEXT_VALUES) * len(NUMBER_VALUES)
    con = duckdb.connect(str(tmp_path / 'ds.duckdb'))
    con.execute("CREATE TABLE __cells (cell_id INTEGER, cell_name VARCHAR)")
    con.execute("CREATE TABLE __obscat (cell_id INTEGER, txt VARCHAR)")
    con.execute("CREATE TABLE __obsnum (cell_id INTEGER, num DOUBLE)")
    for cell_id in range(n_cells):
        con.execute("INSERT INTO __cells VALUES (?, ?)", [cell_id, f'c{cell_id}'])
        con.execute("INSERT INTO __obscat VALUES (?, ?)", [cell_id, TEXT_VALUES[cell_id % len(TEXT_VALUES)]])
        con.execute("INSERT INTO __obsnum VALUES (?, ?)",
                    [cell_id, NUMBER_VALUES[(cell_id // len(TEXT_VALUES)) % len(NUMBER_VALUES)]])
    con.execute(build_obs_view_sql('obscat', '__obscat', ['cell_id', 'txt'], api, '__obsnum', ['cell_id', 'num'],
                                   group_id='TST'))
    con.execute(build_obs_view_sql('obsnum', '__obsnum', ['cell_id', 'num'], api, '__obscat', ['cell_id', 'txt'],
                                   group_id='TST'))
    return con


def _same(view_value, described) -> bool:
    if view_value is None or described is None:
        return view_value is None and described is None
    if isinstance(view_value, str):
        return view_value == str(described)
    return math.isclose(float(view_value), float(described))


def _check_parity(tmp_path: Path, api: dict) -> None:
    con = _build(tmp_path, api)
    try:
        cat_cols = [r[0] for r in con.execute("SELECT column_name FROM information_schema.columns "
                                              "WHERE table_name = 'obscat'").fetchall()]
        num_cols = [r[0] for r in con.execute("SELECT column_name FROM information_schema.columns "
                                              "WHERE table_name = 'obsnum'").fetchall()]
        entries = {e['facet']: e for e in facet_mapping.project_dataset(api, cat_cols, num_cols, group_id='TST')}
        rows = con.execute("SELECT c.cell_name, o.txt, n.num FROM __cells c JOIN __obscat o USING (cell_id) "
                           "JOIN __obsnum n USING (cell_id) ORDER BY c.cell_id").fetchall()
        stored = {name: {'txt': txt, 'num': num} for name, txt, num in rows}
        for view_name in ('obscat', 'obsnum'):
            cursor = con.execute(f"SELECT * FROM {view_name}")   # must not raise (#19)
            names = [d[0] for d in cursor.description]
            served = [dict(zip(names, row)) for row in cursor.fetchall()]
            for facet, entry in entries.items():
                if facet not in names or not entry['source_columns']:
                    continue
                source = entry['source_columns'][0]
                for row in served:
                    cell_name, view_value = row['cell_name'], row[facet]
                    described, rule = facet_mapping.translate(entry, stored[cell_name][source])
                    assert _same(view_value, described), (facet, stored[cell_name][source], view_value,
                                                          described, rule, api)
    finally:
        con.close()


def test_value_hide_with_text_on_a_numeric_column_does_not_break_obsnum(tmp_path):
    # GitLab #19: obs_value_hidden {age: ['NA']} made every obsnum query raise.
    api = {'obs_rename': {'num': 'ant_age'}, 'obs_value_hidden': {'num': ['NA', -1]},
           'obs_value_rename': {'num': {3: 30, 4: 'four'}}}
    con = _build(tmp_path, api)
    try:
        values = {row[0] for row in con.execute("SELECT ant_age FROM obsnum").fetchall()}
    finally:
        con.close()
    assert values == {30.0, 4.0, 0.0, 2.5, None}       # -1 hidden, 3 -> 30, 'four' ignored
    again = tmp_path / 'again'
    again.mkdir()
    _check_parity(again, api)


def test_categorical_3_0_is_not_described_as_mapped(tmp_path):
    # GitLab #20: a text '3.0' does not match the key 3 in the view, so the
    # description must not say it maps to III.
    api = {'obs_rename': {'txt': 'ant_braak_label'}, 'obs_value_rename': {'txt': {3: 'III'}}}
    entry = facet_mapping.project_dataset(api, ['ant_braak_label'], [])[0]
    assert facet_mapping.translate(entry, '3.0') == ('3.0', facet_mapping.RULE_PASSTHROUGH)
    assert facet_mapping.translate(entry, '3') == ('III', facet_mapping.RULE_MAPPED)
    _check_parity(tmp_path, api)


def test_derive_map_on_a_numeric_source(tmp_path):
    api = {'obs_derive': {'ant_stage': {'source': 'num', 'dtype': 'categorical',
                                        'map': {3: 'three', 'NA': 'bad', '0': 'zero'}, 'default': 'other'},
                          'ant_label': {'source': 'txt', 'dtype': 'categorical',
                                        'map': {3: 'three', 'NA': None, 3.5: 'x'}}}}
    _check_parity(tmp_path, api)


@pytest.mark.parametrize('seed', range(25))
def test_generated_configs_agree(tmp_path, seed):
    rng = random.Random(seed)

    def keys(n):
        return rng.sample(KEY_POOL, n)

    api = {
        'obs_rename': {'txt': 'ant_text_facet', 'num': 'ant_num_facet'},
        'obs_value_hidden': {'txt': keys(rng.randint(0, 2)), 'num': keys(rng.randint(0, 2))},
        'obs_value_rename': {'txt': {key: rng.choice(TARGET_POOL) for key in keys(rng.randint(0, 4))},
                             'num': {key: rng.choice(TARGET_POOL) for key in keys(rng.randint(0, 4))}},
        'obs_derive': {
            'ant_from_text': {'source': 'txt', 'dtype': 'categorical',
                              'map': {key: rng.choice(['a', 'b', None]) for key in keys(3)},
                              'default': rng.choice([None, 'z'])},
            'ant_from_num': {'source': 'num', 'dtype': 'categorical',
                             'map': {key: rng.choice(['a', 'b', None]) for key in keys(3)}},
        },
    }
    _check_parity(tmp_path, api)


def test_lint_reports_keys_the_view_ignores():
    api = {'obs_value_hidden': {'num': ['NA', -1]}, 'obs_value_rename': {'num': {4: 'four'}, 'txt': {'NA': 'x'}},
           'obs_derive': {'ant_stage': {'source': 'num', 'dtype': 'categorical', 'map': {'x': 'y', 1: 'one'}}}}
    findings = facet_lint.lint_api_data(api, {'num': 'numerical', 'txt': 'categorical'}, lambda column: [])
    messages = [f.message for f in findings if f.rule == 'numeric_value_key']
    assert len(messages) == 3
    assert "'NA'" in messages[0] and '-1' not in messages[0]
    assert "-> 'four'" in messages[1]
    assert "'x'" in messages[2]


def test_value_match_rules():
    assert value_match.value_matches('3', 3) and not value_match.value_matches('3.0', 3)
    assert value_match.value_matches(3.0, '3') and value_match.value_matches(3.0, 3)
    assert not value_match.value_matches(3.0, 'NA') and not value_match.value_matches(1.0, True)
    assert value_match.numeric_key('nan') is None and value_match.numeric_key(' 2 ') == 2.0

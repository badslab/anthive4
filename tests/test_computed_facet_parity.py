"""Computed facets: the view builder and facet_mapping use one rule (GitLab #21)."""
import duckdb
import pytest

import facet_mapping
from anthive_db import build_obs_view_sql


def _views(tmp_path, api, cat_columns, num_columns):
    con = duckdb.connect(str(tmp_path / 'ds.duckdb'))
    con.execute("CREATE TABLE __cells (cell_id INTEGER, cell_name VARCHAR)")
    con.execute("INSERT INTO __cells VALUES (0, 'a'), (1, 'b')")
    con.execute("CREATE TABLE __obscat (cell_id INTEGER, "
                + ', '.join(f'"{c}" VARCHAR' for c in cat_columns) + ")")
    con.execute("INSERT INTO __obscat VALUES (0, " + ', '.join("'2'" for _ in cat_columns) + "), "
                "(1, " + ', '.join("'5'" for _ in cat_columns) + ")")
    con.execute("CREATE TABLE __obsnum (cell_id INTEGER, "
                + ', '.join(f'"{c}" DOUBLE' for c in num_columns) + ")")
    con.execute("INSERT INTO __obsnum VALUES (0, " + ', '.join('2' for _ in num_columns) + "), "
                "(1, " + ', '.join('5' for _ in num_columns) + ")")
    stored_cat = ['cell_id', *cat_columns]
    stored_num = ['cell_id', *num_columns]
    con.execute(build_obs_view_sql('obscat', '__obscat', stored_cat, api, '__obsnum', stored_num))
    con.execute(build_obs_view_sql('obsnum', '__obsnum', stored_num, api, '__obscat', stored_cat))
    live_cat = [r[0] for r in con.execute("DESCRIBE obscat").fetchall()]
    live_num = [r[0] for r in con.execute("DESCRIBE obsnum").fetchall()]
    group = [r[0] for r in con.execute("SELECT ant_braak_group FROM obscat ORDER BY cell_name").fetchall()] \
        if 'ant_braak_group' in live_cat else None
    con.close()
    return live_cat, live_num, group


def _kinds(api, live_cat, live_num, stored=None):
    return {e['facet']: e['mapping_kind']
            for e in facet_mapping.project_dataset(api, live_cat, live_num, stored_columns=stored)}


@pytest.mark.parametrize('with_stored', [True, False])
def test_stored_undeclared_braak_is_native_and_group_is_computed(tmp_path, with_stored):
    live_cat, live_num, group = _views(tmp_path, {}, ['donor'], ['ant_braak'])
    assert group == ['low', 'high']                       # the view computes it
    kinds = _kinds({}, live_cat, live_num, ['donor', 'ant_braak'] if with_stored else None)
    assert kinds['ant_braak'] == facet_mapping.NATIVE
    assert kinds['ant_braak_group'] == facet_mapping.COMPUTED


def test_stored_group_is_native_when_stored_columns_are_known(tmp_path):
    api = {'obs_rename': {'braak': 'ant_braak'}}
    live_cat, live_num, group = _views(tmp_path, api, ['ant_braak_group'], ['braak'])
    assert group == ['2', '5']                            # the stored column, not computed
    kinds = _kinds(api, live_cat, live_num, ['ant_braak_group', 'braak'])
    assert kinds['ant_braak_group'] == facet_mapping.NATIVE


def test_hidden_source_publishes_no_computed_facet(tmp_path):
    api = {'obs_rename': {'braak': 'ant_braak'}, 'obs_hidden': ['braak']}
    live_cat, live_num, group = _views(tmp_path, api, ['donor'], ['braak'])
    assert group is None
    assert 'ant_braak_group' not in _kinds(api, live_cat, live_num, ['donor', 'braak'])
    assert 'ant_braak_group' not in _kinds(api, live_cat, live_num)

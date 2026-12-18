"""Unit tests for the ``bin/annot/ant-module-variability`` builder.

Focus areas that were the root cause of the S25/V6W visibility bug:

1. Datasets that carry module-score columns in ``__obsnum`` (the legacy
   ``<study>::<experiment>::<module>`` naming) with **no**
   ``.scores.parquet`` sidecar must still produce variability rows —
   before the fix they were silently dropped fleet-wide.
2. Datasets whose ``.md`` uses **chained** ``api.obs_rename`` (e.g.
   ``Sex_donor → sex → ant_sex``) must still map score-vs-tag against the
   view-visible intermediate column name (``sex``), because the view
   builder only applies a single hop.
3. Datasets flagged ``<basename>.inactive`` must be skipped during fleet
   rebuild — they aren't in the served catalog so their scores must not
   leak into the variability parquet.

Loads the ``ant-module-variability`` script via ``importlib`` (it has a
uv-script shebang, not a normal module).  Builds a tiny synthetic duckdb
with the shape ant-convert produces: ``__cells``, ``__obsnum``,
``__obscat`` + the ``obsnum`` / ``obscat`` VIEWs (this is what the builder
introspects, not the underlying underscore tables).

Run with:
    uv run --with pytest --with duckdb --with pandas --with numpy \
           --with scipy --with pyarrow --with pyyaml --no-project \
           env PYTHONPATH=lib python -m pytest tests/test_ant_module_variability.py -q
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Iterable

import duckdb
import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / 'lib'))


def _load_amv():
    """Load the uv-script `ant-module-variability` as a regular module."""
    path = REPO_ROOT / 'bin' / 'annot' / 'ant-module-variability'
    spec = importlib.util.spec_from_loader(
        'ant_module_variability',
        importlib.machinery.SourceFileLoader('ant_module_variability', str(path)),
    )
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses looks the module up in sys.modules while the class body runs.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


amv = _load_amv()


CELL_NAMES = [f"cell_{i:04d}" for i in range(30)]


def _write_md(md_path: Path, api_rename: dict, obs_tags: dict, extra: dict) -> None:
    """Write a minimal .md compatible with ``metadata.parse_md_file``."""
    import yaml
    payload = {
        'id': extra.pop('id', 'TST'),
        'title': 'test',
        'obs_tags': obs_tags,
        'api': {
            'obs_rename': api_rename,
            'obs_hidden': [],
            'obs_value_rename': {},
            'obs_derive': {},
        },
        **extra,
    }
    md_path.write_text('---\n' + yaml.safe_dump(payload) + '---\n\n# test\n')


def _write_index_md(dir_path: Path, group_id: str = 'TST') -> None:
    """Write the group's index.md (the group id of the catalogue walk)."""
    (dir_path / 'index.md').write_text(
        f'---\ngroup: TestStudy\ngroup_id: {group_id}\n---\n\n# Test Study\n'
    )


def _quote(identifier: str) -> str:
    """Quote a SQL identifier, doubling embedded double-quotes."""
    return '"' + identifier.replace('"', '""') + '"'


def _build_duckdb(
    path: Path,
    num_cols: dict[str, Iterable[float]],
    cat_cols: dict[str, Iterable[str]],
    view_num_rename: dict[str, str] | None = None,
    view_cat_rename: dict[str, str] | None = None,
) -> None:
    """Build a minimal duckdb whose ``obsnum`` / ``obscat`` VIEWs surface
    the exact column names the builder expects.

    ``num_cols`` / ``cat_cols`` supply the underscore-table data. The
    optional ``view_*_rename`` maps stored → published column name and
    emulates one hop of ``api.obs_rename`` as the real view builder does.
    """
    conn = duckdb.connect(str(path))
    try:
        conn.execute(
            'CREATE TABLE __cells (cell_id INTEGER PRIMARY KEY, '
            'cell_name TEXT NOT NULL UNIQUE)'
        )
        cells_df = pd.DataFrame({'cell_id': range(len(CELL_NAMES)),
                                 'cell_name': CELL_NAMES})
        conn.register('t_cells', cells_df)
        conn.execute('INSERT INTO __cells SELECT * FROM t_cells')

        # __obsnum
        num_defs = ', '.join(f'{_quote(c)} DOUBLE' for c in num_cols.keys())
        conn.execute(
            'CREATE TABLE __obsnum (cell_id INTEGER PRIMARY KEY'
            + (', ' + num_defs if num_defs else '')
            + ')'
        )
        num_df = pd.DataFrame({'cell_id': range(len(CELL_NAMES)), **num_cols})
        conn.register('t_num', num_df)
        conn.execute('INSERT INTO __obsnum SELECT * FROM t_num')

        # __obscat
        cat_defs = ', '.join(f'{_quote(c)} VARCHAR' for c in cat_cols.keys())
        conn.execute(
            'CREATE TABLE __obscat (cell_id INTEGER PRIMARY KEY'
            + (', ' + cat_defs if cat_defs else '')
            + ')'
        )
        cat_df = pd.DataFrame({'cell_id': range(len(CELL_NAMES)), **cat_cols})
        conn.register('t_cat', cat_df)
        conn.execute('INSERT INTO __obscat SELECT * FROM t_cat')

        # obsnum VIEW — one-hop rename per the builder's contract
        num_rename = view_num_rename or {}
        num_proj = ['c.cell_name']
        for col in num_cols.keys():
            alias = num_rename.get(col, col)
            num_proj.append(f'o.{_quote(col)} AS {_quote(alias)}')
        conn.execute(
            f'CREATE VIEW obsnum AS SELECT {", ".join(num_proj)} '
            'FROM __obsnum o JOIN __cells c ON o.cell_id = c.cell_id'
        )
        cat_rename = view_cat_rename or {}
        cat_proj = ['c.cell_name']
        for col in cat_cols.keys():
            alias = cat_rename.get(col, col)
            cat_proj.append(f'o.{_quote(col)} AS {_quote(alias)}')
        conn.execute(
            f'CREATE VIEW obscat AS SELECT {", ".join(cat_proj)} '
            'FROM __obscat o JOIN __cells c ON o.cell_id = c.cell_id'
        )
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Helpers                                                                     #
# --------------------------------------------------------------------------- #


@pytest.fixture
def tmp_dataset(tmp_path):
    """Return a factory that builds a (duckdb, md) pair in a fresh subdir."""
    def factory(
        subdir: str = 'sample',
        num_cols: dict | None = None,
        cat_cols: dict | None = None,
        view_num_rename: dict | None = None,
        view_cat_rename: dict | None = None,
        api_rename: dict | None = None,
        obs_tags: dict | None = None,
        with_sidecar: bool = False,
        sidecar_rows: pd.DataFrame | None = None,
        inactive: bool = False,
        extra_md: dict | None = None,
    ):
        d = tmp_path / subdir
        d.mkdir()
        _write_index_md(d, group_id='TST')
        duckdb_path = d / 'sample.duckdb'
        _build_duckdb(
            duckdb_path,
            num_cols or {},
            cat_cols or {},
            view_num_rename=view_num_rename,
            view_cat_rename=view_cat_rename,
        )
        md_path = d / 'sample.md'
        _write_md(md_path, api_rename or {}, obs_tags or {}, extra_md or {})
        if inactive:
            (d / 'sample.inactive').touch()
        if with_sidecar and sidecar_rows is not None:
            # Same module object the script imported (lib/ is on sys.path).
            from scores_parquet import upsert_scores  # type: ignore
            for (source, catalog), grp in sidecar_rows.groupby(['source', 'catalog']):
                upsert_scores(duckdb_path, source, catalog,
                              grp[['cell_id', 'module', 'score']])
        return duckdb_path, md_path
    return factory


# --------------------------------------------------------------------------- #
# _obsnum_score_columns                                                       #
# --------------------------------------------------------------------------- #


def test_obsnum_score_columns_detects_double_colon_names(tmp_path):
    """Every ``<study>::<experiment>::<module>`` column in ``__obsnum`` is
    reported with the sidecar-schema tuple ``(col, 'geneset', study/exp, mod)``."""
    duckdb_path = tmp_path / 'ds.duckdb'
    _build_duckdb(
        duckdb_path,
        num_cols={
            'Sierksma2025::WGCNA::Black_Mito': [float(i) for i in range(30)],
            'Sierksma2025::WGCNA::Blue_Innate_IR': [float(i * 2) for i in range(30)],
            'n_counts': [100.0] * 30,   # NOT a score column
        },
        cat_cols={},
    )
    conn = duckdb.connect(str(duckdb_path), read_only=True)
    try:
        cols = amv._obsnum_score_columns(conn)
    finally:
        conn.close()
    triples = {(c, s, cat, mod) for (c, s, cat, mod) in cols}
    assert (
        'Sierksma2025::WGCNA::Black_Mito', 'geneset',
        'Sierksma2025/WGCNA', 'Black_Mito',
    ) in triples
    assert (
        'Sierksma2025::WGCNA::Blue_Innate_IR', 'geneset',
        'Sierksma2025/WGCNA', 'Blue_Innate_IR',
    ) in triples
    assert not any(c == 'n_counts' for (c, _, _, _) in cols), \
        "n_counts must not be classified as a score column"


def test_obsnum_score_columns_ignores_bad_shapes(tmp_path):
    """Names with fewer/more parts, or empty parts, are ignored."""
    duckdb_path = tmp_path / 'ds.duckdb'
    _build_duckdb(
        duckdb_path,
        num_cols={
            'foo::bar': [1.0] * 30,           # only two parts
            'foo::bar::baz::qux': [1.0] * 30,  # four parts
            'foo::::baz': [1.0] * 30,          # empty middle
            'a::b::c': [1.0] * 30,             # ok
        },
        cat_cols={},
    )
    conn = duckdb.connect(str(duckdb_path), read_only=True)
    try:
        cols = amv._obsnum_score_columns(conn)
    finally:
        conn.close()
    assert [c[0] for c in cols] == ['a::b::c']


# --------------------------------------------------------------------------- #
# Per-dataset pipeline (build_dataset_inputs -> pair jobs -> _process_pair)   #
# --------------------------------------------------------------------------- #


def _entry_for(duckdb_path: Path, md_path: Path, db_id: str = 'TST/TST'):
    """Build the ``H5adEntry`` that ``iter_catalog_entries`` would yield."""
    from h5adstore import H5adEntry  # type: ignore
    group_id, file_id = db_id.split('/')
    return H5adEntry(
        db_id=db_id,
        md_path=md_path,
        h5ad_path=md_path.with_suffix('.h5ad'),
        duckdb_path=duckdb_path,
        group_id=group_id,
        file_id=file_id,
        study=md_path.parent.name,
        stem=md_path.stem,
    )


def _run_dataset(duckdb_path: Path, md_path: Path) -> pd.DataFrame:
    """Run one dataset through the same code path ``main()`` uses per pair.

    ``build_dataset_inputs`` discovers the (source, catalog) pairs,
    ``_iter_pair_jobs`` turns them into jobs with cache paths under the
    test's tmp root, ``_process_pair`` computes and writes each cache
    parquet. Returns the concatenated cache contents (empty frame if the
    dataset has no score source at all).
    """
    inputs = amv.build_dataset_inputs(_entry_for(duckdb_path, md_path))
    if inputs is None:
        return pd.DataFrame(columns=list(amv.OUTPUT_COLUMNS))
    store_root = duckdb_path.parent.parent
    frames = []
    for job in amv._iter_pair_jobs(store_root, None, [inputs]):
        result = amv._process_pair(job, force=True)
        assert result.error is None, result.error
        assert not result.from_cache
        frame = pd.read_parquet(job.cache_path)
        assert len(frame) == result.n_rows
        frames.append(frame)
    if not frames:
        return pd.DataFrame(columns=list(amv.OUTPUT_COLUMNS))
    return pd.concat(frames, ignore_index=True)


def _alternating_sex(n_cells: int) -> list[str]:
    return ['f' if i % 2 else 'm' for i in range(n_cells)]


def test_obs_fallback_when_no_sidecar(tmp_dataset):
    """Root-cause fix for S25/V6W: no sidecar but score columns in obs ->
    the builder must still emit variability rows using the obs values."""
    n_cells = len(CELL_NAMES)
    duckdb_path, md_path = tmp_dataset(
        num_cols={
            'Sierksma2025::WGCNA::Black_Mito': [float(i) for i in range(n_cells)],
            'Sierksma2025::WGCNA::Blue_Innate_IR': [float(i * 2) for i in range(n_cells)],
        },
        cat_cols={'Sex_donor': _alternating_sex(n_cells)},
        view_cat_rename={'Sex_donor': 'ant_sex'},
        api_rename={'Sex_donor': 'ant_sex'},
    )
    assert not amv.scores_path(duckdb_path).exists()

    inputs = amv.build_dataset_inputs(_entry_for(duckdb_path, md_path))
    assert inputs is not None, 'obs-only dataset must be discovered'
    assert inputs.catalogs == (('geneset', 'Sierksma2025/WGCNA'),)

    df = _run_dataset(duckdb_path, md_path)
    assert not df.empty, 'must produce rows via obs fallback'
    assert set(df['module']) == {'Black_Mito', 'Blue_Innate_IR'}
    assert (df['catalog'] == 'Sierksma2025/WGCNA').all()
    assert (df['source'] == 'geneset').all()
    assert (df['dataset'] == 'TST/TST').all()
    assert set(df['tag_column']) == {'ant_sex'}
    assert set(df['tag']) == {'sex'}
    # Values come from obs: Black_Mito is 0..29, sample variance = 77.5.
    total_var = df[(df['module'] == 'Black_Mito')
                   & (df['statistic'] == 'total_var')]['value'].iloc[0]
    assert total_var == pytest.approx(pd.Series(range(n_cells)).var(ddof=1))


def test_chained_obs_rename_maps_intermediate_column(tmp_dataset):
    """S25/V6W .md uses a two-hop chain ``Sex_donor -> sex -> ant_sex``.

    The view builder only performs a single hop, so the view surfaces
    ``sex``. The builder must recognise ``sex`` as carrying the canonical
    ``sex`` tag and produce rows against it.
    """
    n_cells = len(CELL_NAMES)
    duckdb_path, md_path = tmp_dataset(
        num_cols={
            'Sierksma2025::WGCNA::Black_Mito': [float(i) for i in range(n_cells)],
        },
        cat_cols={'Sex_donor': _alternating_sex(n_cells)},
        view_cat_rename={'Sex_donor': 'sex'},
        api_rename={'Sex_donor': 'sex', 'sex': 'ant_sex'},
    )
    tag_targets = amv._resolve_tag_targets(md_path)
    assert 'sex' in tag_targets.get('sex', [])
    assert 'sex' in tag_targets.get('Sex_donor', [])

    df = _run_dataset(duckdb_path, md_path)
    assert not df.empty
    # Only the intermediate name exists in the view.
    assert set(df['tag_column']) == {'sex'}
    assert set(df['tag']) == {'sex'}
    eta2 = df[df['statistic'] == 'eta2']['value'].iloc[0]
    assert 0.0 <= eta2 <= 1.0


def test_cyclic_obs_rename_terminates(tmp_dataset):
    """A pathological ``api.obs_rename`` cycle (A -> B -> A) must not spin
    the chain resolver forever, must not attach a canonical tag to the
    cycle members, and must not stop other canonical tags from working."""
    n_cells = len(CELL_NAMES)
    duckdb_path, md_path = tmp_dataset(
        num_cols={
            'Sierksma2025::WGCNA::Black_Mito': [float(i) for i in range(n_cells)],
        },
        cat_cols={
            'A': ['x' if i % 2 else 'y' for i in range(n_cells)],
            'ant_sex': _alternating_sex(n_cells),
        },
        api_rename={'A': 'B', 'B': 'A'},
    )
    tag_targets = amv._resolve_tag_targets(md_path)
    assert 'A' not in tag_targets and 'B' not in tag_targets

    df = _run_dataset(duckdb_path, md_path)
    assert set(df['tag_column']) == {'ant_sex'}
    assert set(df['tag']) == {'sex'}


def test_score_column_with_embedded_quotes(tmp_dataset):
    """A legacy score column whose name contains double-quotes must be
    read correctly: the identifier is escaped by quote doubling."""
    n_cells = len(CELL_NAMES)
    weird_column = 'Stu"dy::E"xp::Mo"d'
    duckdb_path, md_path = tmp_dataset(
        num_cols={weird_column: [float(i) for i in range(n_cells)]},
        cat_cols={'Sex_donor': _alternating_sex(n_cells)},
        view_cat_rename={'Sex_donor': 'ant_sex'},
        api_rename={'Sex_donor': 'ant_sex'},
    )
    df = _run_dataset(duckdb_path, md_path)
    assert not df.empty
    assert set(df['module']) == {'Mo"d'}
    assert set(df['catalog']) == {'Stu"dy/E"xp'}
    mean_score = df[df['statistic'] == 'mean_score']['value'].iloc[0]
    assert mean_score == pytest.approx((n_cells - 1) / 2)


def test_no_scores_and_no_tags_yields_nothing(tmp_dataset):
    """No score columns, no sidecar, no canonical tags: the dataset is
    not a scored dataset (``build_dataset_inputs`` returns ``None``) and
    the fleet snapshot excludes it without raising."""
    duckdb_path, md_path = tmp_dataset(
        num_cols={'n_counts': [100.0] * len(CELL_NAMES)},
        cat_cols={'batch': ['a'] * len(CELL_NAMES)},
    )
    assert amv.build_dataset_inputs(_entry_for(duckdb_path, md_path)) is None
    assert amv._collect_dataset_snapshot(duckdb_path.parent.parent) == []
    assert _run_dataset(duckdb_path, md_path).empty


def test_sidecar_takes_priority_over_obs_duplicate(tmp_dataset):
    """When the same ``(source, catalog, module)`` exists in both the
    sidecar AND obs, the sidecar wins (single row-set, no double count)."""
    n_cells = len(CELL_NAMES)
    sidecar_rows = pd.DataFrame({
        'cell_id': list(range(n_cells)),
        'module': ['Black_Mito'] * n_cells,
        'score': [10.0] * n_cells,   # constant, distinguishable from obs
        'source': ['geneset'] * n_cells,
        'catalog': ['Sierksma2025/WGCNA'] * n_cells,
    })
    duckdb_path, md_path = tmp_dataset(
        num_cols={
            # obs values would give non-zero variance and mean 14.5
            'Sierksma2025::WGCNA::Black_Mito': [float(i) for i in range(n_cells)],
        },
        cat_cols={'Sex_donor': _alternating_sex(n_cells)},
        view_cat_rename={'Sex_donor': 'ant_sex'},
        api_rename={'Sex_donor': 'ant_sex'},
        with_sidecar=True,
        sidecar_rows=sidecar_rows,
    )
    assert amv.scores_path(duckdb_path).exists()
    inputs = amv.build_dataset_inputs(_entry_for(duckdb_path, md_path))
    assert inputs is not None
    assert inputs.catalogs == (('geneset', 'Sierksma2025/WGCNA'),)

    df = _run_dataset(duckdb_path, md_path)
    triples = df[['source', 'catalog', 'module']].drop_duplicates()
    assert len(triples) == 1
    # One row per statistic: obs rows were not appended alongside.
    assert df['n_cells'].unique().tolist() == [n_cells]
    assert df.groupby(['tag', 'statistic']).size().max() == 1
    total_var = df[df['statistic'] == 'total_var']['value'].iloc[0]
    mean_score = df[df['statistic'] == 'mean_score']['value'].iloc[0]
    assert total_var == 0.0, 'sidecar (all 10.0) must win over obs'
    assert mean_score == 10.0


# --------------------------------------------------------------------------- #
# Inactive filtering (fleet main loop)                                        #
# --------------------------------------------------------------------------- #


def _write_scored_dataset(directory: Path, file_id: str) -> None:
    n_cells = len(CELL_NAMES)
    directory.mkdir()
    _write_index_md(directory, group_id='TST')
    _build_duckdb(
        directory / 'sample.duckdb',
        num_cols={'Sierksma2025::WGCNA::Black_Mito': [float(i) for i in range(n_cells)]},
        cat_cols={'Sex_donor': _alternating_sex(n_cells)},
        view_cat_rename={'Sex_donor': 'ant_sex'},
    )
    _write_md(directory / 'sample.md',
              api_rename={'Sex_donor': 'ant_sex'},
              obs_tags={},
              extra={'id': file_id})


def test_main_skips_inactive_datasets(tmp_path, monkeypatch):
    """A ``<basename>.inactive`` sidecar must exclude a dataset from the
    fleet rebuild, matching ant-serve's catalog filter.

    ``--workers 1`` keeps main() in-process. The default spawns a
    ``multiprocessing`` pool, whose children cannot re-import this
    importlib-loaded script, so ``imap_unordered`` would wait forever.
    """
    store_root = tmp_path / 'store'
    store_root.mkdir()
    _write_scored_dataset(store_root / 'active', 'ACT')
    _write_scored_dataset(store_root / 'inactive', 'INA')
    (store_root / 'inactive' / 'sample.inactive').touch()

    out_parquet = tmp_path / 'mv.parquet'
    monkeypatch.setattr(sys, 'argv', [
        'ant-module-variability',
        '--h5adstore-root', str(store_root),
        '--out', str(out_parquet),
        '--workers', '1',
    ])
    assert amv.main() == 0

    datasets = {
        row[0] for row in duckdb.execute(
            'SELECT DISTINCT dataset FROM read_parquet(?)', [str(out_parquet)],
        ).fetchall()
    }
    assert datasets == {'TST/ACT'}, 'inactive dataset must be skipped'
    cache_dirs = {p.name for p in (store_root / amv.CACHE_DIRNAME).iterdir()}
    assert cache_dirs == {'TST__ACT'}, 'inactive dataset must not be computed'


# --------------------------------------------------------------------------- #
# Scope: bulk datasets are skipped, donor columns stay categorical            #
# --------------------------------------------------------------------------- #


def _scored_bulk_candidate(tmp_dataset, **overrides):
    """A tiny scored dataset (30 observations) with a sex column."""
    options = dict(
        num_cols={'Sierksma2025::WGCNA::Black_Mito': [float(i) for i in range(len(CELL_NAMES))]},
        cat_cols={'Sex_donor': _alternating_sex(len(CELL_NAMES))},
        view_cat_rename={'Sex_donor': 'ant_sex'},
        api_rename={'Sex_donor': 'ant_sex'},
    )
    options.update(overrides)
    return tmp_dataset(**options)


def test_bulk_technology_dataset_is_skipped(tmp_dataset):
    import mus  # type: ignore
    duckdb_path, md_path = _scored_bulk_candidate(tmp_dataset)
    mus.write_mus_file(md_path.with_suffix('.h5ad.mus'), {'technology': 'bulk_RNA-seq'})
    inputs = amv.build_dataset_inputs(_entry_for(duckdb_path, md_path))
    assert 'bulk' in amv.dataset_skip_reason(inputs)
    job = next(amv._iter_pair_jobs(duckdb_path.parent.parent, None, [inputs]))
    result = amv._process_pair(job, force=True)
    assert result.error is None and result.n_rows == 0
    assert result.skipped_reason and 'bulk' in result.skipped_reason
    assert len(pd.read_parquet(job.cache_path)) == 0


def test_one_observation_per_donor_dataset_is_skipped(tmp_dataset):
    donors = [f'D{i % 24:02d}' for i in range(len(CELL_NAMES))]   # 30 observations, 24 donors
    duckdb_path, md_path = _scored_bulk_candidate(
        tmp_dataset,
        cat_cols={'Sex_donor': _alternating_sex(len(CELL_NAMES)), 'ant_donor': donors})
    inputs = amv.build_dataset_inputs(_entry_for(duckdb_path, md_path))
    assert 'about one observation per donor' in amv.dataset_skip_reason(inputs)


def test_single_cell_dataset_is_not_skipped(tmp_dataset):
    donors = [f'D{i % 3}' for i in range(len(CELL_NAMES))]       # 10 cells per donor
    duckdb_path, md_path = _scored_bulk_candidate(
        tmp_dataset,
        cat_cols={'Sex_donor': _alternating_sex(len(CELL_NAMES)), 'ant_donor': donors})
    inputs = amv.build_dataset_inputs(_entry_for(duckdb_path, md_path))
    assert amv.dataset_skip_reason(inputs) is None
    assert len(_run_dataset(duckdb_path, md_path)) > 0


def test_main_records_skipped_datasets_and_keeps_them_across_only_runs(tmp_path, monkeypatch):
    import json
    import mus  # type: ignore
    store_root = tmp_path / 'store'
    store_root.mkdir()
    _write_scored_dataset(store_root / 'active', 'ACT')
    _write_scored_dataset(store_root / 'bulk', 'BLK')
    mus.write_mus_file(store_root / 'bulk' / 'sample.h5ad.mus', {'technology': 'bulk_RNA-seq'})
    out_parquet = tmp_path / 'mv.parquet'
    argv = ['ant-module-variability', '--h5adstore-root', str(store_root),
            '--out', str(out_parquet), '--workers', '1']
    monkeypatch.setattr(sys, 'argv', argv)
    assert amv.main() == 0
    datasets = {row[0] for row in duckdb.execute(
        'SELECT DISTINCT dataset FROM read_parquet(?)', [str(out_parquet)]).fetchall()}
    assert datasets == {'TST/ACT'}
    summary_path = tmp_path / 'mv.skipped.json'
    assert set(json.loads(summary_path.read_text())) == {'TST/BLK'}
    # a run limited to the other dataset leaves the record of the skipped one alone
    monkeypatch.setattr(sys, 'argv', argv + ['--only', 'TST/ACT'])
    assert amv.main() == 0
    assert set(json.loads(summary_path.read_text())) == {'TST/BLK'}


def test_donor_column_is_categorical_even_under_a_numerical_tag(tmp_dataset):
    donors = [f'D{i % 3}' for i in range(len(CELL_NAMES))]
    duckdb_path, md_path = _scored_bulk_candidate(
        tmp_dataset,
        cat_cols={'ant_donor': donors},
        api_rename={}, view_cat_rename={},
        obs_tags={'ant_donor': ['age']})
    frame = _run_dataset(duckdb_path, md_path)
    donor_rows = frame[(frame['tag_column'] == 'ant_donor') & (frame['tag'] == 'age')]
    stats_seen = set(donor_rows['statistic'])
    assert 'omega2' in stats_seen and 'spearman' not in stats_seen

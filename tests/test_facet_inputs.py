"""Input freshness of the facet test runs and the module score coverage minimum (GitLab #26, #89).

* ``lib/facet_inputs.py``: Parquet footer fingerprints, gene set catalog digests, ``compare`` states
  (current / changed / unknown) and the one-flag summary;
* the ``run --all`` skip rule of both tools reruns a dataset whose scores or counts sidecar, ``.md``, tested gene
  set catalog or tool version changed, and a run from before the fingerprints once (``--trust-unrecorded-inputs``
  keeps the old rule);
* a module whose scores cover less than ``facet_rules.MIN_SCORE_COVERAGE`` of a sample's cells leaves the BH family
  in the tool and every replication family in the reader, and is flagged ``low_coverage``;
* the served results carry ``inputs_changed`` (summary, facet overview rows, module cards, scored-in lists); a run
  from before the fingerprints reads as unknown (None), never as stale.

Nothing here runs R; the module tool runs on the synthetic dataset of ``test_facet_test_modules.py``.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any, Dict

import numpy as np
import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / 'lib'))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import facet_inputs  # noqa: E402
import facet_module_results as fm  # noqa: E402
import facet_results as fr  # noqa: E402
import facet_rules  # noqa: E402
from h5adstore import H5adEntry  # noqa: E402
from test_facet_test_modules import _run, make_module_dataset, mod  # noqa: E402
from test_facet_views_api import VIEW_DATASETS, views  # noqa: E402,F401  (fixture)
from test_facet_results import results  # noqa: E402,F401  (fixture behind ``views``)


def _load_gene_tool():
    path = REPO_ROOT / 'bin' / 'annot' / 'ant-facet-test'
    loader = importlib.machinery.SourceFileLoader('ant_facet_test_inputs', str(path))
    spec = importlib.util.spec_from_loader('ant_facet_test_inputs', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


aft = _load_gene_tool()


def _parquet(path: Path, values) -> Path:
    pd.DataFrame({'cell_id': np.arange(len(values), dtype='int32'), 'value': np.asarray(values, dtype='float64')}
                 ).to_parquet(path, index=False)
    return path


# ── lib/facet_inputs.py ──────────────────────────────────────────────────────

def test_parquet_fingerprint_follows_the_content_not_the_path(tmp_path):
    first = _parquet(tmp_path / 'a.parquet', [1.0, 2.0, 3.0])
    copy = tmp_path / 'copy.parquet'
    copy.write_bytes(first.read_bytes())
    print_a = facet_inputs.parquet_fingerprint(first)
    assert print_a is not None and print_a.startswith(f'{first.stat().st_size}:')
    assert facet_inputs.parquet_fingerprint(copy) == print_a                  # same bytes elsewhere: same print
    _parquet(first, [1.0, 2.0, 4.0])                                          # rescore: other statistics
    assert facet_inputs.parquet_fingerprint(first) != print_a
    (tmp_path / 'not.parquet').write_text('nope')
    assert facet_inputs.parquet_fingerprint(tmp_path / 'not.parquet') is None
    assert facet_inputs.parquet_fingerprint(tmp_path / 'missing.parquet') is None


def test_catalog_digest_covers_gene_lists_and_the_index(tmp_path, monkeypatch):
    monkeypatch.setattr(facet_inputs, 'CATALOG_RECHECK_SECONDS', 0.0)
    folder = tmp_path / 'Study' / 'Exp'
    folder.mkdir(parents=True)
    (folder / 'index.md').write_text('---\ncelltypes:\n- all\n---\n')
    (folder / 'A.grp').write_text('G1\nG2\n')
    before = facet_inputs.catalog_digest(tmp_path, 'Study/Exp')
    assert before and facet_inputs.catalog_digest(tmp_path, 'Study/Exp') == before
    (folder / 'A.grp').write_text('G1\nG3\n')                               # same size, same tick: still seen
    assert facet_inputs.catalog_digest(tmp_path, 'Study/Exp') != before
    assert facet_inputs.catalog_digest(tmp_path, 'Study/Missing') is None


def _module_manifest(dataset_dir: Path, md: Path, geneset_root: Path, **override) -> Dict[str, Any]:
    inputs = facet_inputs.run_inputs('modules', md, files={'scores_sidecar': dataset_dir / 'x.scores.parquet',
                                                           'counts_sidecar': None},
                                     geneset_root=geneset_root, catalogs=['Study/Exp'])
    return {'tool': facet_inputs.MODULE_TOOL_VERSION, 'md_sha256': facet_inputs.md_sha256(md), 'status': 'done',
            'inputs': inputs, **override}


@pytest.fixture
def inputs_world(tmp_path, monkeypatch):
    monkeypatch.setattr(facet_inputs, 'CATALOG_RECHECK_SECONDS', 0.0)
    dataset_dir = tmp_path / 'G'
    dataset_dir.mkdir()
    _parquet(dataset_dir / 'x.scores.parquet', [0.1, 0.2])
    md = dataset_dir / 'x.md'
    md.write_text('---\nid: x\n---\n')
    geneset_root = tmp_path / 'genesets'
    (geneset_root / 'Study' / 'Exp').mkdir(parents=True)
    (geneset_root / 'Study' / 'Exp' / 'A.grp').write_text('G1\n')
    return dataset_dir, md, geneset_root


def test_compare_current_changed_and_unknown(inputs_world):
    dataset_dir, md, geneset_root = inputs_world
    manifest = _module_manifest(dataset_dir, md, geneset_root)
    where = dict(dataset_dir=dataset_dir, md_path=md, geneset_root=geneset_root)
    assert facet_inputs.compare(manifest, 'modules', **where)['state'] == 'current'
    # a manifest from before the fingerprints: unknown, never changed
    old = {key: value for key, value in manifest.items() if key != 'inputs'}
    assert facet_inputs.compare(old, 'modules', **where) == {
        'state': 'unknown', 'changed': [], 'unknown': ['inputs'], 'catalogs_changed': []}
    assert facet_inputs.compare(None, 'modules')['state'] == 'unknown'
    # files not on this host: unknown
    remote = facet_inputs.compare(manifest, 'modules', dataset_dir=None, md_path=md, geneset_root=geneset_root)
    assert remote['state'] == 'unknown' and remote['unknown'] == ['scores_sidecar']
    # each input on its own
    assert facet_inputs.compare({**manifest, 'tool': 'ant-facet-test-modules/2.0'}, 'modules', **where)['changed'] == ['tool']
    (geneset_root / 'Study' / 'Exp' / 'A.grp').write_text('G2\n')
    state = facet_inputs.compare(manifest, 'modules', **where)
    assert state['changed'] == ['geneset_catalogs'] and state['catalogs_changed'] == ['Study/Exp']
    _parquet(dataset_dir / 'x.scores.parquet', [0.1, 0.3])
    md.write_text('---\nid: y\n---\n')
    assert facet_inputs.compare(manifest, 'modules', **where)['changed'] == ['md', 'scores_sidecar', 'geneset_catalogs']


def test_one_flag_over_the_runs():
    current, changed, unknown = ({'state': name} for name in ('current', 'changed', 'unknown'))
    assert facet_inputs.inputs_changed([current, current]) is False
    assert facet_inputs.inputs_changed([current, changed]) is True
    assert facet_inputs.inputs_changed([current, unknown]) is None
    assert facet_inputs.inputs_changed([unknown, changed]) is True
    assert facet_inputs.inputs_changed([]) is None and facet_inputs.inputs_changed([None]) is None


def test_tools_take_their_version_from_facet_inputs():
    assert mod.TOOL_VERSION == facet_inputs.MODULE_TOOL_VERSION
    assert aft.TOOL_VERSION == facet_inputs.GENE_TOOL_VERSION
    assert mod.MIN_SCORE_COVERAGE == facet_rules.MIN_SCORE_COVERAGE == 0.9


# ── module tool: manifest inputs and the --all skip rule ─────────────────────

def test_module_run_records_its_inputs_and_the_skip_rule_notices_a_rescore(tmp_path, monkeypatch):
    monkeypatch.setattr(facet_inputs, 'CATALOG_RECHECK_SECONDS', 0.0)
    store, geneset_root, entry = make_module_dataset(tmp_path)
    manifest, out_root = _run(tmp_path, entry, store, geneset_root, n_permutations=50)
    assert manifest['status'] == 'done'
    inputs = json.loads((out_root / 'Syn2026' / 'Syn_mod.facet_module_run_manifest.json').read_text())['inputs']
    assert inputs['tool'] == mod.TOOL_VERSION and inputs['format'] == facet_inputs.INPUTS_FORMAT
    assert inputs['files']['scores_sidecar']['file'] == 'Syn_mod.scores.parquet'
    assert inputs['files']['counts_sidecar']['file'] == 'Syn_mod.layer.counts.by_gene.parquet'
    assert list(inputs['geneset_catalogs']) == ['SynStudy/Exp'] and inputs['md_sha256'] == manifest['md_sha256']

    def fresh(previous, **kwargs):
        return mod.existing_run_is_fresh(previous, entry, geneset_root, now_has_counts=True, **kwargs)

    assert fresh(manifest) == (True, '')
    # a gene set catalog edit
    grp = geneset_root / 'SynStudy' / 'Exp' / 'NULL1.grp'
    original = grp.read_text()
    grp.write_text(original + 'GENE1\n')
    skip, why = fresh(manifest)
    assert not skip and 'geneset_catalogs' in why and 'SynStudy/Exp' in why
    grp.write_text(original)
    assert fresh(manifest)[0] is True
    # a rescore rewrites the sidecar
    sidecar = entry.duckdb_path.parent / 'Syn_mod.scores.parquet'
    scores = pd.read_parquet(sidecar)
    scores.assign(score=scores['score'] + 0.01).to_parquet(sidecar, index=False)
    skip, why = fresh(manifest)
    assert not skip and why == 'inputs changed: scores_sidecar'
    # a new tool version
    assert fresh({**manifest, 'tool': 'ant-facet-test-modules/2.0', 'inputs': {
        **manifest['inputs'], 'files': {}, 'geneset_catalogs': {}}})[1] == 'inputs changed: tool'


def test_module_skip_rule_reruns_a_run_from_before_the_fingerprints_once(tmp_path):
    store, geneset_root, entry = make_module_dataset(tmp_path)
    old = {'tool': mod.TOOL_VERSION, 'status': 'done', 'no_counts': False,
           'md_sha256': facet_inputs.md_sha256(entry.md_path)}
    skip, why = mod.existing_run_is_fresh(old, entry, geneset_root, now_has_counts=True)
    assert not skip and why.startswith('inputs not recorded')
    assert mod.existing_run_is_fresh(old, entry, geneset_root, now_has_counts=True, trust_unrecorded=True)[0] is True
    assert mod.existing_run_is_fresh({**old, 'md_sha256': 'other'}, entry, geneset_root, True, trust_unrecorded=True) \
        == (False, 'inputs changed: md')
    assert mod.existing_run_is_fresh({**old, 'md_sha256': None}, entry, geneset_root, True, trust_unrecorded=True)[0] \
        is False
    assert mod.existing_run_is_fresh({**old, 'status': 'failed'}, entry, geneset_root, True)[0] is False
    assert mod.existing_run_is_fresh({**old, 'no_counts': True}, entry, geneset_root, True, trust_unrecorded=True)[0] \
        is False
    parser = mod.build_parser()
    assert parser.parse_args(['run', '--all', '--trust-unrecorded-inputs']).trust_unrecorded_inputs is True


# ── module tool: score coverage minimum (GitLab #26) ─────────────────────────

def test_fit_modules_leaves_low_coverage_modules_out_of_the_bh_family():
    rng = np.random.default_rng(5)
    design = pd.DataFrame({'facet_value': np.arange(12, dtype=float) % 2})
    scores = pd.DataFrame(rng.normal(size=(12, 4)), columns=['m1', 'm2', 'm3', 'm4'])
    scores['m1'] += design['facet_value'] * 3.0
    full = mod.fit_modules(scores, design, batch_used=False, descriptive_only=False, unit_key=('u',), n_permutations=50)
    partial = mod.fit_modules(scores, design, batch_used=False, descriptive_only=False, unit_key=('u',),
                              n_permutations=50, low_coverage=lambda key: key == 'm2')
    assert partial['low_coverage'].tolist() == [False, True, False, False] and not full['low_coverage'].any()
    assert np.isnan(partial.loc['m2', 'q_param']) and np.isnan(partial.loc['m2', 'q_perm'])
    assert np.isfinite(partial.loc['m2', 'p_param'])                      # still fitted and served descriptively
    expected = mod.benjamini_hochberg(full.loc[['m1', 'm3', 'm4'], 'p_param'].to_numpy())
    assert partial.loc[['m1', 'm3', 'm4'], 'q_param'].to_numpy() == pytest.approx(expected)


def test_module_with_scores_on_part_of_a_sample_is_flagged_and_unadjusted(tmp_path):
    store, geneset_root, entry = make_module_dataset(tmp_path)
    sidecar = entry.duckdb_path.parent / 'Syn_mod.scores.parquet'
    scores = pd.read_parquet(sidecar)
    import duckdb
    conn = duckdb.connect(str(entry.duckdb_path), read_only=True)
    donor_cells = conn.execute("SELECT cell_id FROM __obscat WHERE donor_id = 'D00' AND celltype = 'T1'").df()
    conn.close()
    dropped = set(donor_cells['cell_id'].head(20))                       # 10 of 30 cells keep a NULL1 score
    keep = ~((scores['module'] == 'NULL1') & (scores['source'] == 'geneset') & scores['cell_id'].isin(dropped))
    scores[keep].to_parquet(sidecar, index=False)
    manifest, out_root = _run(tmp_path, entry, store, geneset_root, n_permutations=50)
    table = pd.read_parquet(out_root / 'Syn2026' / 'Syn_mod.facet_module_tests.parquet')
    cell_mean = table[(table['method'] == 'cell_mean') & (table['cell_type'] == 'T1') & (table['facet'] == 'sex')]
    null1 = cell_mean[cell_mean['module'] == 'NULL1'].iloc[0]
    assert null1['min_score_coverage'] == pytest.approx(10 / 30)
    assert bool(null1['low_coverage']) and np.isnan(null1['q_param']) and np.isnan(null1['q_perm'])
    others = cell_mean[cell_mean['module'] != 'NULL1']
    assert not others['low_coverage'].any() and others['q_param'].notna().all()
    unit = next(u for u in manifest['units'] if u['facet'] == 'sex' and u['cell_type'] == 'T1')
    assert unit['n_modules_low_coverage_geneset'] == 1


# ── gene tool: the --all skip rule ───────────────────────────────────────────

def _gene_entry(tmp_path: Path) -> H5adEntry:
    folder = tmp_path / 'G1'
    folder.mkdir()
    (folder / 'ds.md').write_text('---\nid: x\n---\n')
    (folder / 'ds.duckdb').write_bytes(b'')
    _parquet(folder / 'ds.layer.counts.by_gene.parquet', [1.0, 2.0])
    return H5adEntry(db_id='G1/DS', md_path=folder / 'ds.md', h5ad_path=folder / 'ds.h5ad',
                     duckdb_path=folder / 'ds.duckdb', group_id='G1', file_id='DS', study='G1', stem='ds')


def test_gene_skip_rule_reruns_on_changed_counts_tool_or_unrecorded_inputs(tmp_path):
    entry = _gene_entry(tmp_path)
    counts = entry.duckdb_path.parent / 'ds.layer.counts.by_gene.parquet'
    manifest = {'tool': aft.TOOL_VERSION, 'status': 'done', 'md_sha256': aft.md_file_sha256(entry.md_path),
                'inputs': facet_inputs.run_inputs('genes', entry.md_path, files={'counts_sidecar': counts})}
    path = tmp_path / 'ds.facet_run_manifest.json'

    def fresh(record, **kwargs):
        path.write_text(json.dumps(record))
        return aft.existing_run_is_fresh(path, entry, **kwargs)

    assert fresh(manifest) == (True, '')
    assert fresh({**manifest, 'tool': 'ant-facet-test/3.0'}) == (False, 'inputs changed: tool')
    old = {key: value for key, value in manifest.items() if key != 'inputs'}
    assert fresh(old)[0] is False and fresh(old, trust_unrecorded=True)[0] is True
    assert fresh({**old, 'status': 'skipped'})[0] is True                # an ineligible dataset keeps the .md rule
    assert fresh({**manifest, 'md_sha256': 'other'}) == (False, 'no run from the current .md')
    _parquet(counts, [1.0, 5.0])
    assert fresh(manifest) == (False, 'inputs changed: counts_sidecar')
    assert aft.build_parser().parse_args(['run', '--all', '--trust-unrecorded-inputs']).trust_unrecorded_inputs


def test_pool_skip_rule_notices_a_new_tool_version(tmp_path):
    entry = _gene_entry(tmp_path)
    path = tmp_path / 'pool.facet_run_manifest.json'
    record = {'tool': aft.TOOL_VERSION, 'md_sha256': aft.pool_md_sha256([entry]),
              'inputs': facet_inputs.run_inputs('genes', None, files={
                  'counts_sidecar': entry.duckdb_path.parent / 'ds.layer.counts.by_gene.parquet'})}
    path.write_text(json.dumps(record))
    assert aft.pool_manifest_current(path, [entry]) is True
    path.write_text(json.dumps({**record, 'tool': 'ant-facet-test/3.0'}))
    assert aft.pool_manifest_current(path, [entry]) is False


# ── reader: coverage and the served flags ────────────────────────────────────

def test_reader_leaves_low_coverage_rows_out_of_the_families(views):
    path = views / 'G1' / 'ds1.facet_module_tests.parquet'
    frame = pd.read_parquet(path)
    low = (frame['module'] == 'modA') & (frame['method'] == 'cell_mean')
    frame['min_score_coverage'] = np.where(low, 0.5, 1.0)
    frame.loc[frame['method'] == 'pseudobulk', 'min_score_coverage'] = np.nan
    frame.to_parquet(path)
    modules = fm.ModuleResults(fr.FacetResults(views))
    families = modules.families('braak', VIEW_DATASETS)
    cell_mean = families[('microglia', 'cell_mean', 'geneset')]['frame']
    assert cell_mean.loc['Study/Exp/modA', 'm'] == 1 and not bool(cell_mean.loc['Study/Exp/modA', 'replicated'])
    assert cell_mean.loc['Study/Exp/modB', 'm'] == 2                    # other modules keep both cohorts
    pseudobulk = families[('microglia', 'pseudobulk', 'gene_list')]['frame']
    assert pseudobulk.loc['Study/Exp/modA', 'm'] == 2 and bool(pseudobulk.loc['Study/Exp/modA', 'replicated'])
    card = modules.module_effects('Study/Exp', 'modA', VIEW_DATASETS, 'braak')
    variant = next(v for v in card['replication'][0]['variants'] if v['method'] == 'cell_mean')
    points = {row['anchor']['db_id']: row['anchor']['low_coverage'] for row in variant['forest']}
    assert points == {'G1/ds1': True, 'G2/ds2': False}


def test_tool_low_coverage_column_is_honoured_without_a_coverage_value(views):
    path = views / 'G2' / 'ds2.facet_module_tests.parquet'
    frame = pd.read_parquet(path)
    frame['low_coverage'] = (frame['module'] == 'modB') & (frame['method'] == 'cell_mean')
    frame.to_parquet(path)
    families = fm.ModuleResults(fr.FacetResults(views)).families('braak', VIEW_DATASETS)
    assert families[('microglia', 'cell_mean', 'geneset')]['frame'].loc['Study/Exp/modB', 'm'] == 1


def _write_module_manifest(views: Path, group: str, stem: str, dataset_dir: Path, md: Path, with_inputs: bool):
    manifest = {'tool': facet_inputs.MODULE_TOOL_VERSION, 'db_id': f'{group}/{stem}', 'status': 'done',
                'md_sha256': facet_inputs.md_sha256(md), 'units': []}
    if with_inputs:
        manifest['inputs'] = facet_inputs.run_inputs(
            'modules', md, files={'scores_sidecar': dataset_dir / f'{stem}.scores.parquet', 'counts_sidecar': None},
            geneset_root=None, catalogs=())
        manifest['inputs']['geneset_catalogs'] = {}
    (views / group / f'{stem}.facet_module_run_manifest.json').write_text(json.dumps(manifest))


@pytest.fixture
def served(views, tmp_path):
    """G1/ds1 and G2/ds2 with module runs that recorded their inputs, G2's gene run from tool 1.0 removed; a probe
    that points at a fake store. Returns (reader, store)."""
    store = tmp_path / 'store'
    for group, stem in (('G1', 'ds1'), ('G2', 'ds2')):
        folder = store / group
        folder.mkdir(parents=True)
        (folder / f'{stem}.md').write_text(f'---\nid: {stem}\n---\n')
        _parquet(folder / f'{stem}.scores.parquet', [0.1, 0.2])
        _write_module_manifest(views, group, stem, folder, folder / f'{stem}.md', with_inputs=True)
        gene_manifest = views / group / f'{stem}.facet_run_manifest.json'
        if gene_manifest.exists():
            gene_manifest.unlink()
    reader = fr.FacetResults(views)

    def probe(db_id):
        group, stem = db_id.split('/')
        return {'dataset_dir': store / group, 'md_path': store / group / f'{stem}.md', 'geneset_root': tmp_path}

    reader.inputs_probe = probe
    return reader, store


def test_summary_flags_a_rescore_and_leaves_the_cached_summary_alone(served):
    reader, store = served
    summary = reader.summary('G1/ds1', 'G1', 'ds1', with_inputs=True)
    assert summary['inputs_changed'] is False and summary['runs']['modules']['inputs']['state'] == 'current'
    _parquet(store / 'G1' / 'ds1.scores.parquet', [0.1, 0.9])
    again = reader.summary('G1/ds1', 'G1', 'ds1', with_inputs=True)
    assert again['inputs_changed'] is True and again['runs']['modules']['inputs']['changed'] == ['scores_sidecar']
    plain = reader.summary('G1/ds1', 'G1', 'ds1')
    assert 'inputs_changed' not in plain and 'inputs' not in (plain['runs']['modules'] or {})


def test_old_manifests_read_unknown_and_stay_served(served, views):
    reader, store = served
    _write_module_manifest(views, 'G1', 'ds1', store / 'G1', store / 'G1' / 'ds1.md', with_inputs=False)
    summary = reader.summary('G1/ds1', 'G1', 'ds1', with_inputs=True)
    assert summary['inputs_changed'] is None and summary['runs']['modules']['inputs']['state'] == 'unknown'
    assert summary['status'] == 'tested'
    scored = fm.ModuleResults(reader).scored_in('Study/Exp', 'modA', VIEW_DATASETS)
    assert {entry['db_id']: entry['inputs_changed'] for entry in scored} == {'G1/ds1': None, 'G2/ds2': False}
    reader.inputs_probe = None                                               # no probe: nothing checkable
    assert reader.summary('G2/ds2', 'G2', 'ds2', with_inputs=True)['inputs_changed'] is None


def test_module_cards_and_scored_in_carry_inputs_changed_on_copies(served):
    reader, store = served
    modules = fm.ModuleResults(reader)
    card = modules.module_effects('Study/Exp', 'modA', VIEW_DATASETS, 'braak')
    assert {unit['inputs_changed'] for unit in card['units']} == {False}
    _parquet(store / 'G2' / 'ds2.scores.parquet', [0.5])
    card = modules.module_effects('Study/Exp', 'modA', VIEW_DATASETS, 'braak')
    flags = {unit['db_id']: unit['inputs_changed'] for unit in card['units']}
    assert flags == {'G1/ds1': False, 'G2/ds2': True}
    cached = next(iter(modules._cards.values()))[1]
    assert all('inputs_changed' not in unit for unit in cached['units'])  # the shared card is not modified
    scored = modules.scored_in('Study/Exp', 'modA', VIEW_DATASETS)
    assert {entry['db_id']: entry['inputs_changed'] for entry in scored} == {'G1/ds1': False, 'G2/ds2': True}


def test_facet_overview_rows_carry_inputs_changed(views):
    reader = fr.FacetResults(views)
    rows = reader.facet_overview('braak', VIEW_DATASETS)['rows']
    assert rows and all('inputs_changed' in row for row in rows)
    # the fixture's gene runs are from ant-facet-test/1.0: changed (tool), whatever else is unknown
    assert {row['inputs_changed'] for row in rows} == {True}


def test_dataset_route_serves_the_flags_through_the_ant_serve_probe(results):
    from test_facet_results import build_serve
    client = build_serve(results)
    body = client.get('/databases/G1/ds1/facet-tests').json()
    genes = body['runs']['genes']['inputs']
    # the fixture runs are from ant-facet-test/1.0 and record neither the .md hash nor the inputs
    assert body['inputs_changed'] is True and genes['state'] == 'changed' and genes['changed'] == ['tool']
    assert genes['unknown'] == ['md', 'inputs']
    assert body['status'] == 'tested'

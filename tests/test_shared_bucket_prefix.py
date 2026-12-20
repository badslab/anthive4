"""Two sites, one bucket: every S3 key a site builds lives below its own ``s3.prefix``.

Two Anthive sites (e.g. anthive.bdslab.org and intern.bdslab.org) share one bucket, each with its own
h5adstore and its own ``s3.prefix``. These tests pin the prefix fixes (doc/DEPLOY_CONTAINERS.md, "Two sites,
one bucket"); each one failed on the code before the fix:

- the catalogue manifest was always written to ``_catalog/manifest.json`` at the bucket root
  (``catalog_manifest.DEFAULT_S3_KEY``), so two sites overwrote each other's manifest;
- the watcher's catalog prefix defaulted to '' and its incoming prefix to ``__incoming/`` whatever
  ``s3.prefix`` said, so a prefixed site published to the bucket root and consumed the other site's deposits;
- ``ant-ingest`` hard-coded ``__incoming/`` and catalog prefix '', ``prune --include-catalog-orphans``
  listed the whole bucket and deleted every key without a local twin (the other site's datasets), and
  ``purge`` defaulted to the bucket root;
- ``ant-sync`` on a site without a prefix pulled the other site's ``<prefix>/<Group>/static/`` files as
  shared files;
- ``ant-stack`` derived no incoming prefix from ``s3.prefix`` and gave no advice for an empty prefix.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import sys
from pathlib import Path

import pytest

import catalog_manifest
import config
import s3_gate
from ingest_watch_helpers import FakeS3
from test_ant_sync_dry_run import RecordingS3, _args, _patch
from test_ant_sync_dry_run import ant_sync  # noqa: F401  (fixture)

REPO = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str):
    loader = importlib.machinery.SourceFileLoader(name, str(REPO / rel))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ('ANTHIVE_INGEST_WATCH_PREFIX', 'ANTHIVE_INGEST_WATCH_CATALOG_PREFIX',
                 'ANTHIVE_DATASETS_DEPOSIT_CENTRAL_WATCHER', 'ANTHIVE_DATASETS_DEPOSIT_SITE_ID'):
        monkeypatch.delenv(name, raising=False)


# ── config: one prefix rule ─────────────────────────────────────────────────────────────────────────

def test_s3_prefix_is_normalised_and_refuses_traversal():
    assert config.get_s3_prefix({'s3': {'prefix': ''}}) == ''
    assert config.get_s3_prefix({'s3': {}}) == ''
    assert config.get_s3_prefix({'s3': {'prefix': '/intern/'}}) == 'intern/'
    assert config.get_s3_prefix({'s3': {'prefix': 'sites/intern'}}) == 'sites/intern/'
    for bad in ('a/../b', 'a//b', './a'):
        with pytest.raises(config.ConfigError):
            config.get_s3_prefix({'s3': {'prefix': bad}})
    assert config.join_s3_prefix('intern/', '_catalog/manifest.json') == 'intern/_catalog/manifest.json'
    assert config.join_s3_prefix('', 'G/a.h5ad') == 'G/a.h5ad'


def test_watch_prefixes_follow_s3_prefix():
    cfg = {'s3': {'bucket': 'shared', 'prefix': 'intern'}}
    settings = config.get_ingest_watch_settings(cfg)
    assert settings['prefix'] == 'intern/__incoming/'
    assert settings['catalog_prefix'] == 'intern/'
    assert config.get_catalog_prefix(cfg) == 'intern/'
    # a site without a prefix keeps the old layout (the bucket root, where mus writes)
    root = config.get_ingest_watch_settings({'s3': {'bucket': 'shared', 'prefix': ''}})
    assert root['prefix'] == '__incoming/' and root['catalog_prefix'] == ''
    # an explicit value still wins
    explicit = config.get_ingest_watch_settings({'s3': {'prefix': 'intern'},
                                                 'ingest_watch': {'prefix': '__incoming/', 'catalog_prefix': ''}})
    assert explicit['prefix'] == '__incoming/' and explicit['catalog_prefix'] == ''


def test_watch_prefixes_from_the_merged_default_config(tmp_path, monkeypatch):
    """The defaults file is merged into every config: its prefixes must be null, not the root values."""
    path = tmp_path / 'anthive.yaml'
    path.write_text('s3:\n  bucket: shared\n  prefix: intern\n')
    monkeypatch.setenv('ANTHIVE_CONFIG', str(path))
    cfg = config.load_config()
    assert config.get_ingest_watch_settings(cfg)['prefix'] == 'intern/__incoming/'
    assert config.get_catalog_prefix(cfg) == 'intern/'
    assert config.get_artefact_settings(cfg)['catalog_prefix'] == 'intern/'


def test_deposit_settings_stay_below_the_prefix():
    cfg = {'s3': {'bucket': 'shared', 'prefix': 'intern'}, 'datasets_deposit_site_id': 'intern'}
    settings = config.get_dataset_deposit_settings(cfg)
    assert settings['prefix'] == 'intern/__incoming/'
    assert settings['catalog_prefix'] == 'intern/'
    assert settings['staging_prefix'] == 'intern/__deposits/intern/'
    # a central-watcher site keeps __deposits/ at the root, where the central watcher reads every site's records
    assert config.deposit_staging_root(cfg, central=True) == '__deposits/'
    assert config.deposit_staging_root({**cfg, 'datasets_deposit_central_watcher': True}) == '__deposits/'
    assert config.deposit_staging_root({**cfg, 'datasets_deposit_staging_prefix': 'stage'}) == 'stage/'
    # the bucket root site is unchanged
    root = config.get_dataset_deposit_settings({'s3': {'bucket': 'shared'}, 'datasets_deposit_site_id': 'web'})
    assert root['prefix'] == '__incoming/' and root['staging_prefix'] == '__deposits/web/'


def test_artefacts_use_the_same_catalog_prefix():
    assert config.get_artefact_settings({'s3': {'bucket': 'b', 'prefix': 'intern/'}})['catalog_prefix'] == 'intern/'
    assert config.get_artefact_settings({'s3': {'bucket': 'b'}})['catalog_prefix'] == ''


# ── the catalogue manifest ──────────────────────────────────────────────────────────────────────────

def _tiny_store(root: Path, group: str = 'Smith2024') -> Path:
    (root / group).mkdir(parents=True)
    (root / group / 'index.md').write_text(f'---\ngroup: {group}\ngroup_id: SM24\n---\n')
    (root / group / 'cells.md').write_text('---\ntitle: cells\nid: CEL\n---\n')
    return root


def test_manifest_key_is_below_the_prefix(tmp_path):
    store = _tiny_store(tmp_path / 'store')
    s3 = FakeS3()
    catalog_manifest.write_manifest(store, s3, 'shared', prefix='intern/')
    catalog_manifest.write_manifest(store, s3, 'shared', prefix='')
    manifests = sorted(key for key in s3.objects if not key.startswith(s3_gate.SITES_DIR))
    assert manifests == ['_catalog/manifest.json', 'intern/_catalog/manifest.json']
    assert catalog_manifest.manifest_key('intern') == 'intern/_catalog/manifest.json'
    assert catalog_manifest.manifest_key('') == '_catalog/manifest.json'
    with pytest.raises(TypeError):        # the prefix is required: a forgotten one cannot write the root
        catalog_manifest.write_manifest(store, s3, 'shared')


def test_two_sites_keep_their_own_manifest(tmp_path):
    s3 = FakeS3()
    web = _tiny_store(tmp_path / 'web', 'Web2024')
    intern = _tiny_store(tmp_path / 'intern', 'Intern2025')
    catalog_manifest.write_manifest(web, s3, 'shared', prefix='')
    catalog_manifest.write_manifest(intern, s3, 'shared', prefix='intern/')
    root = json.loads(s3.objects['_catalog/manifest.json']['body'])
    mine = json.loads(s3.objects['intern/_catalog/manifest.json']['body'])
    assert set(root['data_projects']) == {'Web2024'}
    assert set(mine['data_projects']) == {'Intern2025'}


def test_ant_write_manifest_uses_the_site_prefix(tmp_path, monkeypatch):
    tool = _load('ant_write_manifest_prefix_test', 'bin/ops/ant-write-manifest')
    store = _tiny_store(tmp_path / 'store')
    s3 = FakeS3()
    cfg = {'s3': {'bucket': 'shared', 'prefix': 'intern'}, 'datasets_deposit_site_id': 'intern'}
    monkeypatch.setattr(tool, 'get_config', lambda: cfg)
    monkeypatch.setattr(tool, '_s3_client', lambda cfg: s3)
    assert tool.main(['--data-folder', str(store)]) == 0
    # review finding 1: the site registers on every manifest write, with sharing off (the default)
    assert sorted(s3.objects) == ['_shared/_sites/intern.json', 'intern/_catalog/manifest.json']
    record = json.loads(s3.objects['_shared/_sites/intern.json']['body'])
    assert record['prefix'] == 'intern/' and record['site_id'] == 'intern'


def test_ant_write_manifest_fails_when_the_site_id_is_taken(tmp_path, monkeypatch):
    """Review finding 3: a site id registered with another prefix is an error, not a warning."""
    tool = _load('ant_write_manifest_taken_test', 'bin/ops/ant-write-manifest')
    store = _tiny_store(tmp_path / 'store')
    s3 = FakeS3()
    s3.put('_shared/_sites/intern.json', json.dumps({'format': 'anthive.site/1', 'site_id': 'intern',
                                                     'prefix': 'public/', 'catalog_prefix': 'public/'}).encode())
    cfg = {'s3': {'bucket': 'shared', 'prefix': 'intern'}, 'datasets_deposit_site_id': 'intern'}
    monkeypatch.setattr(tool, 'get_config', lambda: cfg)
    monkeypatch.setattr(tool, '_s3_client', lambda cfg: s3)
    assert tool.main(['--data-folder', str(store)]) == 1
    assert json.loads(s3.objects['_shared/_sites/intern.json']['body'])['prefix'] == 'public/'


# ── ant-ingest (manual route) ───────────────────────────────────────────────────────────────────────

@pytest.fixture(scope='module')
def ant_ingest():
    return _load('ant_ingest_prefix_test', 'bin/ingest/ant-ingest')


def test_prune_continues_after_a_failed_batch_and_keeps_its_ledger_entries(ant_ingest, tmp_path, monkeypatch):
    """Review finding 11: one failed batch neither stops the next one nor clears the ledger of its keys."""
    from botocore.exceptions import ClientError

    class FlakyS3(FakeS3):
        def __init__(self):
            super().__init__()
            self.batches = 0

        def delete_objects(self, Bucket, Delete):  # noqa: N803
            self.batches += 1
            if self.batches == 1:
                raise ClientError({'Error': {'Code': 'InternalError', 'Message': 'boom'}}, 'DeleteObjects')
            for item in Delete['Objects']:
                self.objects.pop(item['Key'], None)
            return {}

    s3 = FlakyS3()
    first = [f'__incoming/G1/f{number:04d}' for number in range(1000)]
    second = ['__incoming/G2/last']
    for key in first + second:
        s3.put(key, b'x')
    ledger = {'datasets': [{'db_id': 'G1/a', 's3_incoming_keys': first},
                           {'db_id': 'G2/b', 's3_incoming_keys': second}]}
    saved = {}
    monkeypatch.setattr(ant_ingest, '_s3_client', lambda cfg: s3)
    monkeypatch.setattr(ant_ingest, '_load_ledger', lambda folder: json.loads(json.dumps(ledger)))
    monkeypatch.setattr(ant_ingest, '_save_ledger', lambda folder, value: saved.update(value))
    monkeypatch.setattr(ant_ingest, '_work_root', lambda: tmp_path / 'work')
    args = ant_ingest.argparse.Namespace(include_catalog_orphans=False, dry_run=False,
                                         incoming_prefix='__incoming/', site_catalog_prefix='')
    assert ant_ingest.cmd_prune(args, {'bucket': 'b'}, tmp_path) == 0
    assert s3.batches == 2
    assert '__incoming/G2/last' not in s3.objects and '__incoming/G1/f0000' in s3.objects
    assert [entry['db_id'] for entry in saved['datasets']] == ['G1/a']


def _orphan_store(tmp_path: Path) -> Path:
    store = tmp_path / 'store'
    (store / 'G1').mkdir(parents=True)
    (store / 'G1' / 'a.h5ad').write_bytes(b'a')
    return store


def _shared_bucket() -> FakeS3:
    s3 = FakeS3()
    for key in ('G1/a.h5ad', 'G1/retired.h5ad', '_catalog/manifest.json', '__incoming/P/x.h5ad',
                'intern/G1/a.h5ad', 'intern/G2/b.h5ad', 'intern/G2/static/paper.pdf',
                'intern/_catalog/manifest.json', 'intern/__incoming/Q/y.h5ad', 'intern/__deposits/intern/d/z'):
        s3.put(key, key.encode())
    return s3


def test_orphan_scan_of_a_root_site_never_returns_another_sites_keys(ant_ingest, tmp_path):
    foreign: list = []
    orphans = ant_ingest._catalog_orphans(_shared_bucket(), 'shared', _orphan_store(tmp_path), '', foreign)
    assert orphans == ['G1/retired.h5ad']
    assert sorted(foreign) == sorted(key for key in _shared_bucket().objects if key.startswith('intern/'))


def test_orphan_scan_of_a_prefixed_site_lists_only_its_prefix(ant_ingest, tmp_path):
    store = _orphan_store(tmp_path)
    (store / 'G2').mkdir()
    orphans = ant_ingest._catalog_orphans(_shared_bucket(), 'shared', store, 'intern/')
    # intern/G1/a.h5ad has its local twin; the root site's G1/retired.h5ad is not looked at
    assert orphans == ['intern/G2/b.h5ad', 'intern/G2/static/paper.pdf']


def test_ant_ingest_reads_its_own_incoming_prefix(ant_ingest):
    s3 = _shared_bucket()
    incoming, catalog = ant_ingest._site_prefixes({'s3': {'bucket': 'shared', 'prefix': 'intern'}})
    assert (incoming, catalog) == ('intern/__incoming/', 'intern/')
    keys = [obj['Key'] for obj in ant_ingest._list_incoming(s3, 'shared', None, incoming)]
    assert keys == ['intern/__incoming/Q/y.h5ad']
    assert ant_ingest._site_prefixes({'s3': {'bucket': 'shared'}}) == ('__incoming/', '')


def test_de_plans_strip_the_configured_incoming_prefix(ant_ingest):
    objects = [{'Key': 'intern/__incoming/P/de/run1/res.tsv'}, {'Key': 'intern/__incoming/P/de/run1/res.tsv.mus'}]
    plans, malformed = ant_ingest._group_into_de_plans(objects, 'intern/__incoming/')
    assert malformed == [] and [(plan.data_project, plan.local_parent) for plan in plans] == [('P', 'run1')]


# ── ant-sync on a site without a prefix ─────────────────────────────────────────────────────────────

ROOT_SITE_OBJECTS = {
    'G1/a.duckdb': b'duckdb bytes',
    'G1/static/supp.xlsx': b'supp',
    'gene_stats_index.parquet': b'gsi',
    'intern/G9/c.duckdb': b'other site duckdb',
    'intern/G9/static/paper.pdf': b'other site pdf',
    'intern/_facet_tests/G9/c.facet_tests.parquet': b'other site facet results',
    'intern/_catalog/manifest.json': b'{}',
}


def test_namespace_rule(ant_sync, tmp_path):
    store = tmp_path / 'store'
    (store / 'G1').mkdir(parents=True)
    assert ant_sync._in_store_namespace('G1/static/x.pdf', store)
    assert ant_sync._in_store_namespace('gene_stats_index.parquet', store)
    assert ant_sync._in_store_namespace('_facet_tests/G1/a.parquet', store)
    assert not ant_sync._in_store_namespace('intern/G9/static/paper.pdf', store)
    assert ant_sync._s3_key('a/b', '/intern/') == 'intern/a/b'
    assert ant_sync._rel_from_s3_key('intern/a/b', 'intern') == 'a/b'
    foreign: dict = {}
    for rel in ('_catalog/manifest.json', '__incoming/_selftest/x', '__deposits/s/d/f', 'intern/G9/c.duckdb'):
        ant_sync._note_foreign(foreign, rel)
    assert foreign == {'intern': 1}            # the site's own _ folders are skipped silently, as before


@pytest.mark.parametrize('mode', ['all', 'priority'])
def test_root_site_pull_never_downloads_another_sites_keys(ant_sync, monkeypatch, tmp_path, capsys, mode):
    store = tmp_path / 'store'
    (store / 'G1').mkdir(parents=True)
    client = RecordingS3(ROOT_SITE_OBJECTS)
    _patch(ant_sync, monkeypatch, client, store, mode=mode, catalogued=('G1/a',))
    monkeypatch.setattr(ant_sync, '_read_priorities', lambda folder, default: {'G1/a.duckdb': 90})
    ant_sync.cmd_pull(_args(dry_run=False, include_duckdb=True), {'bucket': 'bk', 'prefix': ''}, store)
    touched = [entry[1] for entry in client.writes if entry[0] == 'download_file']
    assert not [key for key in touched if key.startswith('intern/')], touched
    assert not (store / 'intern').exists()
    assert 'G1/static/supp.xlsx' in touched or mode == 'priority'
    assert 'Left alone: 4 S3 key(s)' in capsys.readouterr().out


# ── ant-stack ───────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture(scope='module')
def ant_stack():
    pytest.importorskip('bcrypt')
    return _load('ant_stack_prefix_test', 'bin/ops/ant-stack')


def _stack_site(ant_stack, tmp_path, **overrides):
    from test_ant_stack_artefacts import _site
    return _site(ant_stack, tmp_path, **overrides)


S3_ON = {'enabled': True, 'endpoint': 's3.example.org', 'bucket': 'b', 'region': 'eu'}


def test_stack_prefixes_follow_s3_prefix(ant_stack, tmp_path):
    site = _stack_site(ant_stack, tmp_path, s3={**S3_ON, 'prefix': 'intern'}, services={'dataset_deposit': True})
    assert ant_stack.watch_prefixes(site) == ('intern/__incoming/', 'intern/')
    assert ant_stack.deposit_staging_root(site) == 'intern/__deposits/'
    stack = ant_stack.render(site, quiet=True)
    import yaml
    api = yaml.safe_load((stack / 'anthive-api.yaml').read_text())
    assert api['ingest_watch']['prefix'] == 'intern/__incoming/' and api['ingest_watch']['catalog_prefix'] == 'intern/'
    assert config.get_dataset_deposit_settings(api)['staging_prefix'] == 'intern/__deposits/unit/'
    assert ant_stack.shared_bucket_advice(site) == []


def test_empty_prefix_is_advice_with_an_id_and_never_blocks(ant_stack, tmp_path):
    site = _stack_site(ant_stack, tmp_path, s3=S3_ON)
    advice = ant_stack.shared_bucket_advice(site)
    assert [item.id for item in advice] == ['s3_prefix_empty']
    assert all(ant_stack.PROBLEM_ID_RE.fullmatch(item.id) for item in advice)
    assert advice[0].scope == ant_stack.ADVICE_SCOPE
    assert ant_stack.blocking_for_up(advice) == [] and ant_stack.failing_for_check(advice) == []
    assert ant_stack.watch_prefixes(site) == ('__incoming/', '')


def test_prefixed_site_watching_the_root_incoming_gets_advice(ant_stack, tmp_path):
    site = _stack_site(ant_stack, tmp_path, s3={**S3_ON, 'prefix': 'intern'}, services={'dataset_deposit': True},
                       datasets={'incoming_prefix': '__incoming/', 'catalog_prefix': ''})
    assert {item.id for item in ant_stack.shared_bucket_advice(site)} == {'s3_incoming_outside_prefix',
                                                                          's3_catalog_outside_prefix'}


def test_check_exits_zero_with_only_advice(ant_stack, capsys):
    advice = ant_stack.Problem('empty prefix', id='s3_prefix_empty', scope=ant_stack.ADVICE_SCOPE)
    ant_stack.print_problems([advice, 'real problem'])
    out = capsys.readouterr().out
    assert '  WARNING  [s3_prefix_empty] empty prefix' in out and '  PROBLEM  real problem' in out
    assert ant_stack.failing_for_check([advice]) == []


def test_problem_lines_carry_their_id_like_warnings(ant_stack, capsys):
    """2.53.0 scratch-site check: the guide names problem ids (restricted_data_public, ...) that only WARNING
    lines printed; PROBLEM lines now print `[id]` the same way (a plain str still has none)."""
    problem = ant_stack.Problem('3 datasets under a restricted agreement are access: public',
                                id='restricted_data_public')
    ant_stack.print_problems([problem])
    assert capsys.readouterr().out == ('  PROBLEM  [restricted_data_public] 3 datasets under a restricted '
                                       'agreement are access: public\n')
    assert ant_stack.problem_line('plain') == '  PROBLEM  plain'


# ── s3.shared (doc/DESIGN_shared_bucket.md) ─────────────────────────────────────────────────────────

def test_s3_shared_renders_into_every_config(ant_stack, tmp_path):
    import yaml
    site = _stack_site(ant_stack, tmp_path, s3={**S3_ON, 'prefix': 'intern',
                                                'shared': {'enabled': True, 'gc_grace_days': 45}})
    stack = ant_stack.render(site, quiet=True)
    for name in ant_stack._config_roles(site).values():
        rendered = yaml.safe_load((stack / name).read_text())
        assert rendered['shared_bucket'] == {'enabled': True, 'gc_grace_days': 45, 'refs_max_age_days': 7}
        settings = config.get_shared_bucket_settings(rendered)
        assert settings['enabled'] is True and settings['gc_grace_days'] == 45


def test_s3_shared_defaults_off_and_bad_values_refused(ant_stack, tmp_path, monkeypatch):
    site = _stack_site(ant_stack, tmp_path, s3=S3_ON)
    assert site['s3']['shared'] == {'enabled': False, 'gc_grace_days': 30, 'refs_max_age_days': 7}
    monkeypatch.setattr(ant_stack, 'SHARED_PROBE_CLIENT', lambda _site: FakeS3())
    assert ant_stack.shared_registry_advice(site) == []
    for number, bad in enumerate(({'gc_grace_days': 0}, {'refs_max_age_days': 0}, {'gc_grace_days': 'soon'})):
        folder = tmp_path / f'bad{number}'
        folder.mkdir()
        with pytest.raises(ant_stack.SiteError):
            _stack_site(ant_stack, folder, s3={**S3_ON, 'shared': bad})


def test_unreadable_registry_is_advice(ant_stack, tmp_path, monkeypatch):
    site = _stack_site(ant_stack, tmp_path, s3={**S3_ON, 'shared': {'enabled': True}})
    broken = FakeS3()
    broken.list_error = RuntimeError('AccessDenied')
    monkeypatch.setattr(ant_stack, 'SHARED_PROBE_CLIENT', lambda _site: broken)
    advice = ant_stack.shared_registry_advice(site)
    assert [item.id for item in advice] == ['shared_registry_unreadable']
    assert advice[0].scope == ant_stack.ADVICE_SCOPE and ant_stack.failing_for_check(advice) == []
    assert 'refuses every S3 delete' in advice[0]          # a root site: no prefix
    monkeypatch.setattr(ant_stack, 'SHARED_PROBE_CLIENT', lambda _site: FakeS3())
    assert ant_stack.shared_registry_advice(site) == []


def test_registry_is_probed_on_every_s3_site(ant_stack, tmp_path, monkeypatch):
    """Review finding 12: a root site refuses every delete without the registry, sharing on or off."""
    site = _stack_site(ant_stack, tmp_path, s3=S3_ON)
    assert site['s3']['shared']['enabled'] is False
    broken = FakeS3()
    broken.list_error = RuntimeError('AccessDenied')
    monkeypatch.setattr(ant_stack, 'SHARED_PROBE_CLIENT', lambda _site: broken)
    advice = ant_stack.shared_registry_advice(site)
    assert [item.id for item in advice] == ['shared_registry_unreadable']
    assert 'refuses every S3 delete' in advice[0]
    (tmp_path / 'off').mkdir()
    off = _stack_site(ant_stack, tmp_path / 'off', s3={**S3_ON, 'enabled': False})
    assert ant_stack.shared_registry_advice(off) == []


def test_record_without_usable_prefix_is_advice(ant_stack, tmp_path, monkeypatch):
    """Review finding 2: a record of a newer format makes a root site refuse deletes; check says so."""
    site = _stack_site(ant_stack, tmp_path, s3=S3_ON)
    fake = FakeS3()
    fake.put('_shared/_sites/other.json', json.dumps({'format': 'anthive.site/9', 'where': 'x/'}).encode())
    monkeypatch.setattr(ant_stack, 'SHARED_PROBE_CLIENT', lambda _site: fake)
    advice = ant_stack.shared_registry_advice(site)
    assert [item.id for item in advice] == ['shared_registry_unreadable']
    assert '_shared/_sites/other.json' in advice[0]


def test_site_id_registered_with_another_prefix_is_a_problem(ant_stack, tmp_path, monkeypatch):
    """Review finding 3: two sites with one id hide each other; ant-stack check fails on it."""
    site = _stack_site(ant_stack, tmp_path, s3={**S3_ON, 'prefix': 'intern'})
    site_id = config.deposit_site_id({'datasets_deposit_site_id': site['site']['name']})
    fake = FakeS3()
    record = {'format': 'anthive.site/1', 'site_id': site_id, 'prefix': 'public/', 'catalog_prefix': 'public/'}
    fake.put(f'_shared/_sites/{site_id}.json', json.dumps(record).encode())
    monkeypatch.setattr(ant_stack, 'SHARED_PROBE_CLIENT', lambda _site: fake)
    problems = ant_stack.shared_registry_advice(site)
    assert [item.id for item in problems] == ['shared_site_id_taken']
    assert ant_stack.failing_for_check(problems) == problems
    record.update(prefix='intern/', catalog_prefix='intern/')
    fake.put(f'_shared/_sites/{site_id}.json', json.dumps(record).encode())
    assert ant_stack.shared_registry_advice(site) == []


def test_orphan_scan_keeps_artefacts_and_files_of_catalogued_datasets(ant_ingest, tmp_path):
    """QA 2026-12-19: every artefact file (S3 only) and the S3 h5ad of a catalogued dataset whose local copy
    is evicted, never pulled (priority mode) or a dangling symlink counted as an orphan and was deleted."""
    store = _orphan_store(tmp_path)
    group = store / 'G1'
    (group / 'kept.md').write_text('---\nid: kept\nsha256: x\n---\n', encoding='utf-8')     # no local data files
    (group / 'linked.md').write_text('---\nid: linked\nsha256: y\n---\n', encoding='utf-8')
    (group / 'linked.h5ad').symlink_to(tmp_path / 'not-mounted' / 'linked.h5ad')
    (group / 'dangling.h5ad').symlink_to(tmp_path / 'not-mounted' / 'dangling.h5ad')   # not catalogued
    s3 = FakeS3()
    for key in ('G1/a.h5ad', 'G1/kept.h5ad', 'G1/kept.duckdb', 'G1/kept.layer.counts.by_gene.parquet',
                'G1/linked.h5ad', 'G1/dangling.h5ad', 'G1/static/artefacts/fig/v1/files/big.h5',
                'G1/static/artefacts/fig/artefact.md', 'G1/retired.h5ad', 'G1/retired.duckdb'):
        s3.put(key, b'x')
    orphans = ant_ingest._catalog_orphans(s3, 'shared', store, '')
    assert orphans == ['G1/retired.duckdb', 'G1/retired.h5ad']


def test_prune_with_catalog_orphans_clears_the_ledger_entries_it_deleted(ant_ingest, tmp_path, monkeypatch):
    """QA 2026-12-19: with --include-catalog-orphans the ledger was never cleared, so every later prune
    deleted the same incoming keys again (a newer upload to the same key too)."""
    class BatchS3(FakeS3):
        def delete_objects(self, Bucket, Delete):  # noqa: N803
            for item in Delete['Objects']:
                self.objects.pop(item['Key'], None)
            return {}

    s3 = BatchS3()
    s3.put('__incoming/G1/a.h5ad', b'x')
    ledger = {'datasets': [{'db_id': 'G1/a', 's3_incoming_keys': ['__incoming/G1/a.h5ad']}]}
    saved = {}
    monkeypatch.setattr(ant_ingest, '_s3_client', lambda cfg: s3)
    monkeypatch.setattr(ant_ingest, '_load_ledger', lambda folder: json.loads(json.dumps(ledger)))
    monkeypatch.setattr(ant_ingest, '_save_ledger', lambda folder, value: saved.update(value))
    monkeypatch.setattr(ant_ingest, '_work_root', lambda: tmp_path / 'work')
    args = ant_ingest.argparse.Namespace(include_catalog_orphans=True, dry_run=False,
                                         incoming_prefix='__incoming/', site_catalog_prefix='')
    assert ant_ingest.cmd_prune(args, {'bucket': 'b'}, _orphan_store(tmp_path)) == 0
    assert '__incoming/G1/a.h5ad' not in s3.objects
    assert saved['datasets'] == []


def test_catalog_prefix_of_another_site_is_a_problem(ant_stack, tmp_path, monkeypatch):
    """QA 2026-12-19: a catalog prefix set to another site's prefix made that site's keys this site's own."""
    site = _stack_site(ant_stack, tmp_path, s3={**S3_ON, 'prefix': 'intern'},
                       datasets={'catalog_prefix': 'public'})
    fake = FakeS3()
    record = {'format': 'anthive.site/1', 'site_id': 'public-site', 'prefix': 'public/', 'catalog_prefix': 'public/'}
    fake.put('_shared/_sites/public-site.json', json.dumps(record).encode())
    monkeypatch.setattr(ant_stack, 'SHARED_PROBE_CLIENT', lambda _site: fake)
    problems = ant_stack.shared_registry_advice(site)
    assert [item.id for item in problems] == ['shared_catalog_prefix_taken']
    assert ant_stack.failing_for_check(problems) == problems


def _gate_cfg(prefix: str, site_id: str, catalog_prefix: str) -> dict:
    return {'s3': {'bucket': 'b', 'prefix': prefix}, 'datasets_deposit_site_id': site_id,
            'ingest_watch': {'catalog_prefix': catalog_prefix}}


def test_gate_never_makes_another_sites_prefix_own_through_the_catalog_prefix():
    """QA 2026-12-19: site a/ with catalog prefix b/ (a copied config line) could prune and purge site b/'s keys;
    its registration now fails as well."""
    s3 = FakeS3()
    for site_id, prefix in (('site-b', 'b/'), ('site-a', 'a/')):
        record = s3_gate.SiteRecord(site_id=site_id, prefix=prefix, catalog_prefix=prefix)
        s3.put(f'{s3_gate.SITES_DIR}{site_id}.json', record.to_json())
    s3_gate.forget_cached_registry()
    misconfigured = s3_gate.S3Gate.for_config(s3, 'b', _gate_cfg('a', 'site-a', 'b/'))
    for key in ('b/G1/x.h5ad', 'b/_catalog/manifest.json'):
        with pytest.raises(s3_gate.GateRefused, match='site-b'):
            misconfigured.check_delete(key)
    misconfigured.check_delete('a/G1/x.h5ad')
    with pytest.raises(s3_gate.GateRefused, match='catalog prefix'):
        s3_gate.register_site(s3, 'b', _gate_cfg('a', 'site-a', 'b/'))
    # site b keeps its own keys; an unclaimed catalog prefix outside the site prefix still counts as own
    s3_gate.S3Gate.for_config(s3, 'b', _gate_cfg('b', 'site-b', 'b/')).check_delete('b/G1/x.h5ad')
    legacy = s3_gate.S3Gate.for_config(s3, 'b', _gate_cfg('c', 'site-c', 'cat/'))
    legacy.check_delete('cat/G1/x.h5ad')
    s3_gate.register_site(s3, 'b', _gate_cfg('c', 'site-c', 'cat/'))


def test_the_watcher_reports_a_failed_registration_as_a_warning(tmp_path, monkeypatch):
    """QA 2026-12-19: the watcher's manifest write only printed a refused registration (site id taken), so a
    watcher-only site stayed unregistered unnoticed; the pipeline now asks for it strictly and the item gets
    a warning (the manifest itself is written first)."""
    store = _tiny_store(tmp_path / 'store')
    s3 = FakeS3()
    cfg = {'s3': {'bucket': 'shared', 'prefix': 'intern'}, 'datasets_deposit_site_id': 'intern'}
    monkeypatch.setattr(config, 'get_config', lambda: cfg)
    record = s3_gate.SiteRecord(site_id='intern', prefix='public/', catalog_prefix='public/')
    s3.put('_shared/_sites/intern.json', record.to_json())
    with pytest.raises(catalog_manifest.SiteRegistrationError, match='registered with prefix'):
        catalog_manifest.write_manifest(store, s3, 'shared', prefix='intern/', strict_records=True)
    assert 'intern/_catalog/manifest.json' in s3.objects
    catalog_manifest.write_manifest(store, s3, 'shared', prefix='intern/')        # lenient: printed only
    source = (REPO / 'lib' / 'ingest_pipeline.py').read_text(encoding='utf-8')
    assert 'strict_records=True' in source.split('def _manifest(', 1)[1].split('\n    def ', 1)[0]

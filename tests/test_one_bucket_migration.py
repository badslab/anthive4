"""The 2.55.0 upgrade paths of a site that used the 2.54 multi-bucket setup (doc/DEPLOY_CONTAINERS.md, "Upgrading
to 2.55.0"; one site, one bucket).

- ant-stack reads a site.yaml ``storage:`` block with one read-write bucket as the site's bucket and advises the
  rewrite (``storage_block_deprecated``); anything more is refused with one ``storage_multi_bucket_removed``
  problem per offending entry.
- A collection whose index.md names another bucket blocks ``check`` and ``up`` (``collection_bucket_not_supported``);
  ``ant storage unstamp`` removes the line that names the site's own bucket.
- A dataset ``.md`` with a ``source:`` block is advised as ``copy_not_supported``.
- ``ant share``, ``ant sync pull --include-copies`` and the removed ``ant storage`` commands exit 2 with one line.

Temporary stores and site files; no network, no docker.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

import config
import storage
from test_ant_stack_artefacts import _keys, _write_site
from test_ant_stack_artefacts import ant_stack  # noqa: F401  (fixture)

REPO = Path(__file__).resolve().parent.parent
ONE_BUCKET = {'default_bucket': 'lab', 'buckets': {
    'lab': {'endpoint': 'https://s3.example.org', 'bucket': 'lab-phys', 'region': 'eu', 'use_path_style': True}}}


def _load(path: Path, name: str):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _site(ant_stack, tmp_path, **overrides):
    site = ant_stack.load_site(_write_site(tmp_path, **overrides))
    ant_stack.ensure_secrets(site)
    _keys(site['_state'], s3_access_key_id='RW', s3_secret_access_key='RW-SECRET',
          s3_lab_access_key_id='L', s3_lab_secret_access_key='L-SECRET')
    return site


def _ids(problems) -> list:
    return [getattr(problem, 'id', '') for problem in problems]


# ── ant-stack: the storage: block ─────────────────────────────────────────────────


def test_one_rw_bucket_keeps_working_and_is_advised_as_deprecated(ant_stack, tmp_path):
    site = _site(ant_stack, tmp_path, storage=ONE_BUCKET)
    assert site['s3']['enabled'] is True and site['s3']['bucket'] == 'lab-phys'
    assert site['s3']['endpoint'] == 'https://s3.example.org'
    advice = ant_stack.storage_block_advice(site)
    assert _ids(advice) == [config.STORAGE_DEPRECATED_ID] == ['storage_block_deprecated']
    assert advice[0].scope == ant_stack.ADVICE_SCOPE and ant_stack.blocking_for_up(advice) == []
    text = str(advice[0])
    assert 'ant storage unstamp lab' in text and 's3: {enabled: true' in text and 'bucket: lab-phys' in text
    assert 's3_lab_access_key_id' in text and 's3_access_key_id' in text
    assert 'storage_block_deprecated' in _ids(ant_stack.check(site))


def test_without_storage_there_is_no_advice(ant_stack, tmp_path):
    site = _site(ant_stack, tmp_path, s3={'enabled': True, 'endpoint': 's3.example.org', 'bucket': 'b'})
    assert ant_stack.storage_block_advice(site) == []


@pytest.mark.parametrize('block, entries', [
    ({'default_bucket': 'lab', 'buckets': {**ONE_BUCKET['buckets'],
                                           'other': {'endpoint': 'x.org', 'bucket': 'o', 'mode': 'ro'},
                                           'third': {'endpoint': 'y.org', 'bucket': 't'}}},
     ['storage.buckets.other:', 'storage.buckets.third:', 'storage.buckets.other.mode']),
    ({'default_bucket': 'lab', 'buckets': {'lab': {**ONE_BUCKET['buckets']['lab'], 'mode': 'ro'}}},
     ['storage.buckets.lab.mode']),
    ({'default_bucket': 'lab', 'buckets': {'lab': {**ONE_BUCKET['buckets']['lab'], 'holds': 'shared'}}},
     ['storage.buckets.lab.holds']),
])
def test_anything_more_is_refused_with_one_problem_per_entry(ant_stack, tmp_path, block, entries):
    with pytest.raises(ant_stack.SiteProblems) as raised:
        ant_stack.load_site(_write_site(tmp_path, storage=block))
    problems = raised.value.problems
    assert set(_ids(problems)) == {config.STORAGE_REMOVED_ID} == {'storage_multi_bucket_removed'}
    assert len(problems) == len(entries)
    for problem, entry in zip(problems, entries):
        assert entry in str(problem) and 'Upgrading to 2.55.0' in str(problem)
    assert all(ant_stack.PROBLEM_ID_RE.fullmatch(problem.id) for problem in problems)


def test_keys_in_a_site_yaml_storage_block_are_refused(ant_stack, tmp_path):
    block = {'default_bucket': 'lab', 'buckets': {'lab': {**ONE_BUCKET['buckets']['lab'], 'access_key_id': 'K'}}}
    with pytest.raises(ant_stack.SiteError, match='keys never go into site.yaml'):
        ant_stack.load_site(_write_site(tmp_path, storage=block))


# ── ant-stack: collections and copies ──────────────────────────────────────────────


def _collection(store: Path, name: str, bucket: str = '') -> Path:
    folder = store / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'index.md').write_text(f'---\ngroup: {name}\ngroup_id: {name[:3].upper()}\n'
                                     + (f'bucket: {bucket}\n' if bucket else '') + '---\n')
    return folder


def test_a_collection_naming_another_bucket_blocks_check_and_up(ant_stack, tmp_path):
    site = _site(ant_stack, tmp_path, storage=ONE_BUCKET)
    store = site['_h5adstore']
    _collection(store, 'Own', 'lab')                 # the site's own bucket name: harmless
    _collection(store, 'Plain')
    assert ant_stack.collection_bucket_check(site) == []
    _collection(store, 'Foreign', 'part')
    problems = ant_stack.collection_bucket_check(site)
    assert _ids(problems) == ['collection_bucket_not_supported'] == [storage.COLLECTION_BUCKET_ID]
    assert 'Foreign' in str(problems[0]) and "'part'" in str(problems[0]) and 'Own' not in str(problems[0])
    assert ant_stack.blocking_for_up(problems) == problems


def test_a_collection_naming_the_old_bucket_name_blocks_after_the_s3_rewrite(ant_stack, tmp_path):
    """Why the advice says to unstamp first: after the rewrite the site's bucket is 'home'."""
    site = _site(ant_stack, tmp_path, s3={'enabled': True, 'endpoint': 's3.example.org', 'bucket': 'lab-phys'})
    _collection(site['_h5adstore'], 'Own', 'lab')
    assert _ids(ant_stack.collection_bucket_check(site)) == ['collection_bucket_not_supported']


def test_a_keyless_site_leaves_the_collection_check_to_the_host(ant_stack, tmp_path):
    site = _site(ant_stack, tmp_path)
    _collection(site['_h5adstore'], 'Foreign', 'part')
    assert ant_stack.collection_bucket_check(site) == []


def test_a_copy_is_advised_as_not_supported(ant_stack, tmp_path):
    site = _site(ant_stack, tmp_path)
    folder = _collection(site['_h5adstore'], 'Study')
    (folder / 'own.md').write_text('---\nid: OWN\n---\n')
    assert ant_stack.copied_dataset_check(site) == []
    (folder / 'cp.md').write_text('---\nid: CP\nsource:\n  site: intern\n  bucket: part\n---\n')
    advice = ant_stack.copied_dataset_check(site)
    assert _ids(advice) == ['copy_not_supported'] and advice[0].scope == ant_stack.ADVICE_SCOPE
    assert 'Study/cp.md' in str(advice[0]) and storage.COPY_ADVICE in str(advice[0])
    assert 'Study/own.md' not in str(advice[0])


# ── removed commands ────────────────────────────────────────────────────────────


def test_ant_share_says_removed_and_exits_2(capsys):
    tool = _load(REPO / 'bin/ops/ant-share', 'ant_share_removed')
    for argv in (['copy', 'PG/DS', '--from', '/x'], ['status', '--write-status'], []):
        assert tool.main(argv) == 2
        err = capsys.readouterr().err
        assert err.count('\n') == 1 and 'removed in 2.55.0' in err


def test_ant_share_script_exits_2():
    done = subprocess.run([sys.executable, str(REPO / 'bin/ops/ant-share'), 'status'], capture_output=True,
                          text=True, timeout=60)
    assert done.returncode == 2 and 'removed in 2.55.0' in done.stderr


def test_ant_sync_pull_include_copies_says_removed_and_exits_2(tmp_path, monkeypatch, capsys):
    path = tmp_path / 'anthive.yaml'
    path.write_text(yaml.safe_dump({'h5adstore': str(tmp_path / 'nowhere'), 'state_dir': str(tmp_path / 'state')}))
    monkeypatch.setenv('ANTHIVE_CONFIG', str(path))
    tool = _load(REPO / 'bin/ops/ant-sync', 'ant_sync_removed')
    monkeypatch.setattr(sys, 'argv', ['ant-sync', 'pull', '--include-copies'])
    with pytest.raises(SystemExit) as stopped:
        tool.main()
    assert stopped.value.code == 2
    err = capsys.readouterr().err
    assert err.count('\n') == 1 and 'removed in 2.55.0' in err and '--include-copies' in err


@pytest.fixture
def ant_storage(tmp_path, monkeypatch):
    store = tmp_path / 'store'
    store.mkdir()
    path = tmp_path / 'anthive.yaml'
    path.write_text(yaml.safe_dump({'h5adstore': str(store), 'state_dir': str(tmp_path / 'state'),
                                    'datasets_deposit_site_id': 'unit',
                                    'storage': ONE_BUCKET}))
    monkeypatch.setenv('ANTHIVE_CONFIG', str(path))
    return _load(REPO / 'bin/ops/ant-storage', 'ant_storage_migration'), store


@pytest.mark.parametrize('command', ['status', 'stamp', 'move', 'drop-old', 'drop-collection'])
def test_the_removed_ant_storage_commands_exit_2(ant_storage, command, capsys):
    tool, _store = ant_storage
    assert tool.main([command, 'X']) == 2
    err = capsys.readouterr().err
    assert err.count('\n') == 1 and f'ant storage {command} was removed in 2.55.0' in err


def _git(store: Path, *args: str) -> str:
    return subprocess.run(['git', '-C', str(store), *args], capture_output=True, text=True, check=True).stdout


def test_ant_storage_unstamp_removes_the_sites_bucket_name_and_commits(ant_storage, capsys):
    tool, store = ant_storage
    _git(store, 'init', '-q')
    _git(store, 'config', 'user.email', 'test@example.org')
    _git(store, 'config', 'user.name', 'Test')
    _collection(store, 'One', 'lab')
    _collection(store, 'Two', 'lab')
    _collection(store, 'Other', 'part')
    _collection(store, 'Plain')
    (store / 'One' / 'index.md').write_text((store / 'One' / 'index.md').read_text() + 'Body text.\n')
    _git(store, 'add', '.')
    _git(store, 'commit', '-q', '-m', 'start')
    assert tool.main(['unstamp', '--dry-run']) == 0
    out = capsys.readouterr().out
    assert '[would remove] One: bucket: lab' in out and '2 collection(s) name bucket' in out
    assert 'bucket: lab' in (store / 'One' / 'index.md').read_text()
    assert tool.main(['unstamp']) == 0
    assert 'bucket:' not in (store / 'One' / 'index.md').read_text()
    assert 'Body text.' in (store / 'One' / 'index.md').read_text()
    assert 'bucket:' not in (store / 'Two' / 'index.md').read_text()
    assert 'bucket: part' in (store / 'Other' / 'index.md').read_text()       # another name: left for the operator
    assert _git(store, 'status', '--porcelain') == ''
    assert 'Remove bucket: lab from 2 collection(s)' in _git(store, 'log', '-1', '--format=%s')
    assert tool.main(['unstamp']) == 0                                          # nothing left: no empty commit
    assert '0 collection(s)' in capsys.readouterr().out


# ── ant-serve ───────────────────────────────────────────────────────────────────


def test_ant_serve_does_not_serve_a_copy_and_says_so_once(tmp_path, monkeypatch, caplog):
    for module in ('fastapi', 'matplotlib', 'seaborn'):
        pytest.importorskip(module)
    monkeypatch.setenv('ANTHIVE_STATE_DIR', str(tmp_path / 'state'))
    monkeypatch.setenv('ANTHIVE_TMP_DIR', str(tmp_path / 'tmp'))
    monkeypatch.setenv('ANTHIVE_CATALOG_SCAN', 'local')
    name = 'ant_serve_one_bucket'
    if name not in sys.modules:
        loader = importlib.machinery.SourceFileLoader(name, str(REPO / 'bin' / 'api' / 'ant-serve'))
        spec = importlib.util.spec_from_loader(name, loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        loader.exec_module(module)
    serve = sys.modules[name]
    store = tmp_path / 'store'
    folder = _collection(store, 'Study')
    (folder / 'cp.md').write_text('---\nid: CP\nsource:\n  site: intern\n  bucket: part\n---\n')
    (folder / 'cp.duckdb').write_bytes(b'')          # even a local file does not make a copy served
    pool = serve.ConnectionPool(threads=1, memory_limit='256MB', allowed_directories=[str(store)])
    try:
        with caplog.at_level('WARNING'):
            registry = serve.DatabaseRegistry(store, pool)
            registry._scan_databases()
        assert registry._databases_all == {}
        lines = [record.getMessage() for record in caplog.records if storage.COPY_NOT_SUPPORTED in record.getMessage()]
        assert len(lines) == 1 and 'Study/cp.md' in lines[0] and storage.COPY_ADVICE in lines[0]
    finally:
        pool.close_all()

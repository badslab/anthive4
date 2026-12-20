"""The keyless-site tools import only what their PEP-723 headers name (2.54.1 release check).

``ant share copy`` crashed on every host with ``ModuleNotFoundError: numpy``: ``lib/share.py`` found the owner's
``.md`` through ``dataset_deposit``, whose imports reach ``ingest_md_fill`` (numpy), and the ``ant-share`` header
lists boto3 and pyyaml only. Containers have numpy, so every in-process test passed. Each scenario here runs a
tool's real command paths in a child interpreter that refuses every package its header leaves out
(``tests/script_import_closure.py``) and fails on a crash or on any refused import from repository code, caught or
not. The scenarios cover the paths of a keyless host: ``ant share copy`` and ``status --write-status``,
``ant sync pull --include-copies``, ``ant storage status`` and ``check``, and ``ant-stack check``'s copied-dataset
check, which reads the host's status file.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
import yaml

import share
import storage
from script_import_closure import DiskS3, header_imports, run_scenario

REPO = Path(__file__).resolve().parent.parent
H5AD = b'h5ad-bytes:' + bytes(range(256)) * 8
DUCKDB = b'duckdb-bytes:' + bytes(range(256)) * 8
MUS_TEXT = 'access=internal\nagreement=vib\nlicense=in-house\norganism=human\nowner=de_strooper\ntissue=brain\n'


def _world(tmp_path: Path) -> tuple[Path, Path]:
    """An owner checkout (PartG/ds shared with read-site, bucket part), the owner's bucket on disk with its
    marker, the reader's empty store and the reader's host config (own bucket mine, the owner's part read only)."""
    owner = tmp_path / 'owner' / 'PartG'
    owner.mkdir(parents=True)
    (owner / 'index.md').write_text('---\ngroup: PartG\ngroup_id: PG\nbucket: part\nshare_with: [read-site]\n---\n')
    (owner / 'ds.md').write_text(f'---\nid: DS\ntitle: Owner title\nversion: 1.0.0\n'
                                 f'sha256: {hashlib.sha256(H5AD).hexdigest()}\n---\nBody.\n')
    (owner / 'ds.h5ad.mus').write_text(MUS_TEXT)
    s3 = DiskS3(tmp_path / 's3')
    s3.put('part-phys', 'PartG/ds.h5ad', H5AD, {'sha256': hashlib.sha256(H5AD).hexdigest()})
    s3.put('part-phys', 'PartG/ds.duckdb', DUCKDB, {'sha256': hashlib.sha256(DUCKDB).hexdigest()})
    s3.put('part-phys', 'PartG/ds.layer.counts.by_gene.parquet', b'parquet')
    s3.put('part-phys', 'PartG/ds.h5ad.mus', MUS_TEXT.encode())
    s3.put('part-phys', '_anthive_bucket.json', storage.marker_body('part', 'part-site'))
    s3.put('mine-phys', '_anthive_bucket.json', storage.marker_body('mine', 'read-site'))
    (tmp_path / 'reader').mkdir()
    (tmp_path / 'state').mkdir()
    endpoint = 'http://127.0.0.1:9'          # never contacted: every client is the DiskS3
    bucket = {'endpoint': endpoint, 'region': 'us-east-1', 'access_key_id': 'K', 'secret_access_key': 'S'}
    cfg = {'h5adstore': str(tmp_path / 'reader'), 'state_dir': str(tmp_path / 'state'),
           'tmp_dir': str(tmp_path / 'tmp'), 'datasets_deposit_site_id': 'read-site', 'api_url': 'off',
           'storage': {'default_bucket': 'mine', 'buckets': {
               'mine': {**bucket, 'bucket': 'mine-phys'}, 'part': {**bucket, 'bucket': 'part-phys', 'mode': 'ro'}}}}
    config_path = tmp_path / 'host-anthive.yaml'
    config_path.write_text(yaml.safe_dump(cfg))
    return tmp_path, config_path


def _copy(world: Path) -> None:
    """The reader's copy of PG/DS, made in this process (the share scenario makes its own)."""
    reader = world / 'reader'
    import config
    parsed = config.parse_storage_block(yaml.safe_load((world / 'host-anthive.yaml').read_text())['storage'])
    site_storage = storage.Storage(buckets={name: storage.Bucket(**entry) for name, entry in parsed['buckets'].items()},
                                   default_name='mine', legacy=False, site='read-site', store=reader)
    plan = share.plan_copy(db_id='PG/DS', owner_store=world / 'owner', reader_store=reader, reader_site='read-site',
                           storage=site_storage, client=DiskS3(world / 's3'))
    assert plan.ok, plan.problems
    share.apply_plan(plan, reader)


def _clean(result: dict) -> None:
    assert not result['error'], f"{result['error']}\n{result['stderr'][-4000:]}"
    assert result['refused'] == [], (f"imports the script header does not provide: {result['refused']}\n"
                                     f"{result['stderr'][-3000:]}")


def test_headers_are_read():
    assert header_imports(REPO / 'bin/ops/ant-share') == ['boto3', 'yaml']
    assert 'ruamel' in header_imports(REPO / 'bin/ops/ant-stack')
    assert 'duckdb' in header_imports(REPO / 'bin/ops/ant-sync')


def test_the_finder_catches_a_missing_package(tmp_path):
    """The check itself works: ant-share's header lacks numpy, and dataset_deposit (the old path) needs it."""
    import subprocess
    import sys
    code = ('import sys; from pathlib import Path; import script_import_closure as closure\n'
            "finder = closure.install_header_only(closure.REPO / 'bin/ops/ant-share')\n"
            'try:\n    import dataset_deposit\nexcept ImportError as exc:\n    print("REFUSED", exc)\n'
            'print("RECORDED", [item["module"] for item in finder.refused])\n')
    env = {'PYTHONPATH': f'{REPO / "lib"}:{REPO / "tests"}', 'PATH': '/usr/bin:/bin'}
    proc = subprocess.run([sys.executable, '-c', code], env=env, capture_output=True, text=True, timeout=120,
                          cwd=str(tmp_path))
    assert "REFUSED No module named 'numpy'" in proc.stdout, proc.stderr
    assert "RECORDED ['numpy']" in proc.stdout


def test_ant_share_copy_and_status_need_only_boto3_and_pyyaml(tmp_path):
    world, config_path = _world(tmp_path)
    result = run_scenario('ant-share', world, config_path)
    _clean(result)
    assert result['results'] == {'copy_dry_run': 0, 'copy': 0, 'status': 0, 'write_status': 0}, result['stderr']
    assert 'source:' in (world / 'reader' / 'PartG' / 'ds.md').read_text()
    assert (world / 'share_status.json').is_file()


def test_ant_sync_pull_include_copies_stays_in_its_header(tmp_path):
    world, config_path = _world(tmp_path)
    _copy(world)
    result = run_scenario('ant-sync', world, config_path)
    _clean(result)
    assert result['results'] == {'pull': 0, 'pull_again': 0}, result['stderr']
    assert (world / 'reader' / 'PartG' / 'ds.duckdb').read_bytes() == DUCKDB
    assert (world / 'reader' / 'PartG' / 'ds.h5ad').read_bytes() == H5AD
    # the guide's host config (api_url: off): no call, no secret, one line per run
    assert 'ant-serve catalog refresh: skipped (api_url is off)' in result['stderr']
    assert 'ant-serve: api_url is off, no rescan/release asked' in result['stderr']


def test_ant_storage_status_and_check_stay_in_their_header(tmp_path):
    world, config_path = _world(tmp_path)
    _copy(world)
    result = run_scenario('ant-storage', world, config_path)
    _clean(result)
    assert result['results'] == {'status': 0, 'check': 0}, result['stderr']


def test_ant_stack_copied_check_of_a_keyless_site_stays_in_its_header(tmp_path):
    import json
    from datetime import datetime, timezone
    world, config_path = _world(tmp_path)
    _copy(world)
    result = run_scenario('ant-stack', world, config_path)
    _clean(result)
    assert result['results']['ids'] == ['share_status_missing'], result['stderr']
    stamp = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    (world / 'state' / 'share_status.json').write_text(json.dumps({
        'format': share.STATUS_FORMAT, 'site': 'read-site', 'checked_at': stamp, 'copies': [
            {'rel_md': 'PartG/ds.md', 'probe': 'ok', 'checked_at': stamp,
             'deviations': [{'code': 'source_data_changed', 'message': 'changed'}]}]}))
    result = run_scenario('ant-stack', world, config_path)
    _clean(result)
    assert result['results']['ids'] == ['source_data_changed'], result['stderr']


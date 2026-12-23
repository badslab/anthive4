"""The keyless-site tools import only what their PEP-723 headers name (2.54.1 release check, one bucket since 2.55.0).

2.54.1's ``ant share copy`` crashed on every host with ``ModuleNotFoundError: numpy``: a lib module it reached
lazily imported ``ingest_md_fill`` (numpy), and the tool's header listed boto3 and pyyaml only. Containers have
numpy, so every in-process test passed. Each scenario here runs a tool's real command paths in a child interpreter
that refuses every package its header leaves out (``tests/script_import_closure.py``) and fails on a crash or on
any refused import from repository code, caught or not. The scenarios cover the paths of a keyless host with one
bucket: ``ant sync pull --include-duckdb``, ``ant storage check`` and ``unstamp --dry-run``, and ``ant-stack
check``'s check for 2.54 copies (``copy_not_supported``).
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import yaml

import storage
from script_import_closure import DiskS3, header_imports, run_scenario

REPO = Path(__file__).resolve().parent.parent
H5AD = b'h5ad-bytes:' + bytes(range(256)) * 8
DUCKDB = b'duckdb-bytes:' + bytes(range(256)) * 8


def _world(tmp_path: Path) -> tuple[Path, Path]:
    """A keyless host: the store with one own dataset (OwnG/ds) and one 2.54 copy (OwnG/cp, a source: block),
    the site's bucket on disk with the dataset's files and the marker, and the host config (an s3 block)."""
    store = tmp_path / 'store' / 'OwnG'
    store.mkdir(parents=True)
    (store / 'index.md').write_text('---\ngroup: OwnG\ngroup_id: OG\n---\n')
    (store / 'ds.md').write_text(f'---\nid: DS\ntitle: Own title\nversion: 1.0.0\n'
                                 f'sha256: {hashlib.sha256(H5AD).hexdigest()}\n---\nBody.\n')
    (store / 'cp.md').write_text('---\nid: CP\ntitle: Copy\nsource:\n  site: other-site\n  bucket: part\n---\n')
    s3 = DiskS3(tmp_path / 's3')
    s3.put('mine-phys', 'OwnG/ds.h5ad', H5AD, {'sha256': hashlib.sha256(H5AD).hexdigest()})
    s3.put('mine-phys', 'OwnG/ds.duckdb', DUCKDB, {'sha256': hashlib.sha256(DUCKDB).hexdigest()})
    s3.put('mine-phys', '_anthive_bucket.json', storage.marker_body('home', 'read-site'))
    (tmp_path / 'state').mkdir()
    cfg = {'h5adstore': str(tmp_path / 'store'), 'state_dir': str(tmp_path / 'state'),
           'tmp_dir': str(tmp_path / 'tmp'), 'datasets_deposit_site_id': 'read-site', 'api_url': 'off',
           's3': {'endpoint': 'http://127.0.0.1:9', 'region': 'us-east-1', 'bucket': 'mine-phys',
                  'access_key_id': 'K', 'secret_access_key': 'S'}}      # never contacted: the client is DiskS3
    config_path = tmp_path / 'host-anthive.yaml'
    config_path.write_text(yaml.safe_dump(cfg))
    return tmp_path, config_path


def _clean(result: dict) -> None:
    assert not result['error'], f"{result['error']}\n{result['stderr'][-4000:]}"
    assert result['refused'] == [], (f"imports the script header does not provide: {result['refused']}\n"
                                     f"{result['stderr'][-3000:]}")


def test_headers_are_read():
    assert header_imports(REPO / 'bin/ops/ant-storage') == ['boto3', 'yaml']
    assert header_imports(REPO / 'bin/ops/ant-share') == []
    assert 'ruamel' in header_imports(REPO / 'bin/ops/ant-stack')
    assert 'duckdb' in header_imports(REPO / 'bin/ops/ant-sync')


def test_the_finder_catches_a_missing_package(tmp_path):
    """The check itself works: ant-storage's header lacks numpy, and dataset_deposit needs it."""
    import subprocess
    import sys
    code = ('import sys; from pathlib import Path; import script_import_closure as closure\n'
            "finder = closure.install_header_only(closure.REPO / 'bin/ops/ant-storage')\n"
            'try:\n    import dataset_deposit\nexcept ImportError as exc:\n    print("REFUSED", exc)\n'
            'print("RECORDED", [item["module"] for item in finder.refused])\n')
    env = {'PYTHONPATH': f'{REPO / "lib"}:{REPO / "tests"}', 'PATH': '/usr/bin:/bin'}
    proc = subprocess.run([sys.executable, '-c', code], env=env, capture_output=True, text=True, timeout=120,
                          cwd=str(tmp_path))
    assert "REFUSED No module named 'numpy'" in proc.stdout, proc.stderr
    assert "RECORDED ['numpy']" in proc.stdout


def test_ant_sync_pull_stays_in_its_header_and_skips_the_copy(tmp_path):
    world, config_path = _world(tmp_path)
    result = run_scenario('ant-sync', world, config_path)
    _clean(result)
    assert result['results'] == {'pull': 0, 'pull_again': 0}, result['stderr']
    assert (world / 'store' / 'OwnG' / 'ds.duckdb').read_bytes() == DUCKDB
    assert 'SKIP OwnG/cp' in result['stderr'] and 'not served since 2.55.0' in result['stderr']
    # the guide's host config (api_url: off): no call, no secret, one line per run
    assert 'ant-serve catalog refresh: skipped (api_url is off)' in result['stderr']


def test_ant_storage_check_and_unstamp_stay_in_their_header(tmp_path):
    world, config_path = _world(tmp_path)
    result = run_scenario('ant-storage', world, config_path)
    _clean(result)
    assert result['results'] == {'check': 0, 'unstamp': 0}, result['stderr']


def test_ant_stack_copy_check_of_a_keyless_site_stays_in_its_header(tmp_path):
    world, config_path = _world(tmp_path)
    result = run_scenario('ant-stack', world, config_path)
    _clean(result)
    assert result['results']['ids'] == ['copy_not_supported'], result['stderr']

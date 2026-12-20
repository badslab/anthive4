"""Findings of the scratch-site check of the multi-bucket work: ant-stack check advice for copies without api S3
access, a copy listed as unavailable when the api has no S3 key, and the wording of the storage tool messages."""
from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture(scope='module')
def ant_stack():
    pytest.importorskip('bcrypt')
    loader = importlib.machinery.SourceFileLoader('ant_stack_fix2', str(REPO / 'bin/ops/ant-stack'))
    spec = importlib.util.spec_from_loader('ant_stack_fix2', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _site_with_copy(tmp_path: Path, api_access: str) -> Path:
    store = tmp_path / 'store'
    (store / 'Coll').mkdir(parents=True)
    (store / 'Coll' / 'index.md').write_text('---\ngroup: Coll\ngroup_id: COL\n---\n')
    (store / 'Coll' / 'ds.md').write_text('---\nid: DS\nsource:\n  site: other\n  bucket: bds-a\n---\n')
    doc = {'site': {'name': 'unit', 'public_url': 'https://anthive.example.org'},
           'data': {'h5adstore': str(store)}, 'state_dir': str(tmp_path / 'state'),
           's3': {'enabled': True, 'endpoint': 's3.example.org', 'bucket': 'b', 'region': 'eu',
                  'api_access': api_access},
           'auth': {'mode': 'authelia', 'admins': ['boss'], 'users': [{'name': 'boss', 'groups': ['admins']}]}}
    path = tmp_path / 'site.yaml'
    path.write_text(yaml.safe_dump(doc))
    return path


@pytest.mark.parametrize('api_access, advised', [('none', True), ('read', False)])
def test_check_says_a_site_with_copies_needs_api_read_access(tmp_path, ant_stack, capsys, api_access, advised):
    path = _site_with_copy(tmp_path, api_access)
    ant_stack.cmd_check(argparse.Namespace(site=str(path), running=True))
    captured = capsys.readouterr()
    out = captured.out + captured.err
    assert ('copied dataset(s) are read from the owning site' in out) is advised
    assert 'needs s3.api_access: read' in out if advised else True
    assert 'sync pull --include-duckdb' not in out


# ── E. the audit line names a user ───────────────────────────────────────────

def test_audit_user_prefers_the_host_user_then_the_login_then_the_uid(monkeypatch):
    import getpass
    import os
    import storage_ops
    monkeypatch.setenv('ANTHIVE_HOST_USER', 'mark')
    assert storage_ops._os_user() == 'mark'
    monkeypatch.delenv('ANTHIVE_HOST_USER')
    monkeypatch.setattr(getpass, 'getuser', lambda: 'login')
    assert storage_ops._os_user() == 'login'
    monkeypatch.setattr(getpass, 'getuser', lambda: (_ for _ in ()).throw(KeyError('no passwd entry')))
    assert storage_ops._os_user() == f'uid {os.getuid()}'


def test_ant_stack_ingest_passes_the_host_user_to_the_container(tmp_path, ant_stack, monkeypatch):
    path = _site_with_copy(tmp_path, 'read')
    site = ant_stack.load_site(path)
    ant_stack.ensure_secrets(site)
    calls = []
    monkeypatch.setattr(ant_stack, 'run_compose', lambda site, *cmd, check=True: calls.append(cmd) or 0)
    ant_stack.cmd_ingest(argparse.Namespace(site=str(path), cmd=['--', 'ant', 'storage', 'check']))
    command = calls[0]
    assert '-e' in command and command[command.index('-e') + 1].startswith('ANTHIVE_HOST_USER=')
    assert command.index('-e') < command.index('ingest', 3)        # an option of `run`, before the service name


# ── G. the move refusal says what really happens ─────────────────────────────

def test_move_refusal_says_readers_keep_the_old_copy_until_drop_old():
    import storage_ops
    plan = type('Plan', (), {'readers': {'ds.md': ['other']}, 'items': [], 'done': False})()
    with pytest.raises(storage_ops.OperationRefused) as caught:
        storage_ops.apply_move(plan, None, None, None, Path('.'), force=False)
    message = str(caught.value)
    assert 'breaks them' not in message
    assert 'keep reading the old copy until drop-old' in message and 'ant share copy --update' in message


# ── H. the empty-prefix advice names the key that exists on the site ─────────

def test_empty_prefix_advice_names_the_storage_prefix_on_a_storage_site(ant_stack, tmp_path):
    from test_ant_stack_storage import STORAGE, _storage_site
    storage = {**STORAGE, 'default_bucket': 'ext'}
    advice = ant_stack.bucket_layout_advice(_storage_site(ant_stack, tmp_path, storage=storage))
    text = advice[0].text if hasattr(advice[0], 'text') else str(advice[0])
    assert 'storage.buckets.ext.prefix' in text and 's3.prefix' not in text


def test_empty_prefix_advice_on_a_legacy_site_still_names_s3_prefix(ant_stack, tmp_path):
    site = ant_stack.load_site(_site_with_copy(tmp_path, 'read'))
    text = str(ant_stack.bucket_layout_advice(site)[0])
    assert "s3.prefix: 'unit'" in text

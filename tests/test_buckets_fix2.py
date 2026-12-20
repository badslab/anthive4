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

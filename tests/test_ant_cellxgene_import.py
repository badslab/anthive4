"""ant-cellxgene import reaches the check and convert steps with the bin/ingest paths (GitLab #105)."""
import argparse
import importlib.machinery
import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / 'bin' / 'meta' / 'ant-cellxgene'


@pytest.fixture()
def cellxgene():
    loader = importlib.machinery.SourceFileLoader('ant_cellxgene', str(SCRIPT))
    spec = importlib.util.spec_from_loader('ant_cellxgene', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_import_runs_check_and_convert_from_bin_ingest(cellxgene, tmp_path, monkeypatch):
    h5ad = tmp_path / 'G' / 'x.h5ad'
    calls = []
    monkeypatch.setattr(cellxgene, 'parse_identifier', lambda identifier: ('dataset', identifier))
    monkeypatch.setattr(cellxgene, 'resolve_dataset', lambda *args, **kwargs: {'collection_id': ''})
    monkeypatch.setattr(cellxgene, 'choose_paths', lambda *args: (h5ad, h5ad.parent))
    monkeypatch.setattr(cellxgene, 'download_h5ad', lambda meta, path: path.write_bytes(b''))
    monkeypatch.setattr(cellxgene, 'ensure_index_md', lambda *args: None)
    monkeypatch.setattr(cellxgene, 'patch_md', lambda *args: None)
    monkeypatch.setattr(cellxgene, '_run', lambda command: calls.append(command) or 0)
    args = argparse.Namespace(identifier='abc', force=False, output_dir=None, no_convert=False)
    bin_dir = SCRIPT.parent
    cellxgene.cmd_import(args, bin_dir, tmp_path)
    ingest = bin_dir.parent / 'ingest'
    assert [command[0] for command in calls] == [str(ingest / 'ant-h5ad-check'), str(ingest / 'ant-convert')]

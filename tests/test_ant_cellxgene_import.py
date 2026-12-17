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


def _stub_import(cellxgene, h5ad, monkeypatch, calls, downloads):
    monkeypatch.setattr(cellxgene, 'parse_identifier', lambda identifier: ('dataset', identifier))
    monkeypatch.setattr(cellxgene, 'resolve_dataset', lambda *args, **kwargs: {'collection_id': ''})
    monkeypatch.setattr(cellxgene, 'choose_paths', lambda *args: (h5ad, h5ad.parent))
    monkeypatch.setattr(cellxgene, 'download_h5ad', lambda meta, path: downloads.append(path))
    monkeypatch.setattr(cellxgene, 'ensure_index_md', lambda *args: calls.append(['ensure_index_md']))
    monkeypatch.setattr(cellxgene, 'patch_md', lambda *args: calls.append(['patch_md']))
    monkeypatch.setattr(cellxgene, '_run', lambda command: calls.append(command) or 0)


@pytest.mark.parametrize('existing', ['x.md', 'x.duckdb'])
@pytest.mark.parametrize('force', [False, True])
def test_import_refuses_a_dataset_already_in_the_store(cellxgene, tmp_path, monkeypatch, existing, force):
    """GitLab #105: a re-import used to run ant-h5ad-check (rewrites the live .md) and ant-convert on it."""
    h5ad = tmp_path / 'G' / 'x.h5ad'
    h5ad.parent.mkdir()
    h5ad.write_bytes(b'served h5ad')
    (h5ad.parent / existing).write_text('served')
    calls, downloads = [], []
    _stub_import(cellxgene, h5ad, monkeypatch, calls, downloads)
    args = argparse.Namespace(identifier='abc', force=force, output_dir=None, no_convert=False)
    with pytest.raises(SystemExit) as stop:
        cellxgene.cmd_import(args, SCRIPT.parent, tmp_path)
    assert stop.value.code == 2
    assert calls == [] and downloads == []
    assert h5ad.read_bytes() == b'served h5ad' and (h5ad.parent / existing).read_text() == 'served'


def test_import_refuses_when_the_md_is_a_dangling_symlink(cellxgene, tmp_path, monkeypatch):
    h5ad = tmp_path / 'G' / 'x.h5ad'
    h5ad.parent.mkdir()
    (h5ad.parent / 'x.md').symlink_to(tmp_path / 'gone.md')
    assert cellxgene.existing_dataset_files(h5ad) == [h5ad.parent / 'x.md']


def test_an_interrupted_import_with_only_the_h5ad_resumes(cellxgene, tmp_path, monkeypatch):
    h5ad = tmp_path / 'G' / 'x.h5ad'
    h5ad.parent.mkdir()
    h5ad.write_bytes(b'downloaded earlier')
    calls, downloads = [], []
    _stub_import(cellxgene, h5ad, monkeypatch, calls, downloads)
    args = argparse.Namespace(identifier='abc', force=False, output_dir=None, no_convert=True)
    cellxgene.cmd_import(args, SCRIPT.parent, tmp_path)
    assert downloads == []
    assert [call[0].rsplit('/', 1)[-1] for call in calls] == ['ensure_index_md', 'ant-h5ad-check', 'patch_md']


class _FakeResponse:
    def __init__(self, chunks):
        self._chunks = chunks

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def raise_for_status(self):
        pass

    def iter_content(self, chunk_size):
        yield from self._chunks


def _meta(size):
    return {'assets': [{'filetype': 'H5AD', 'filesize': size, 'url': 'https://example.invalid/x.h5ad'}]}


def test_download_replaces_the_name_and_never_writes_through_a_link(cellxgene, tmp_path, monkeypatch):
    """A re-download must not write into a hard-linked archive copy or a symlinked overflow file."""
    archived = tmp_path / 'archived.h5ad'
    archived.write_bytes(b'archived version')
    dest = tmp_path / 'x.h5ad'
    dest.hardlink_to(archived)
    monkeypatch.setattr(cellxgene, '_asset_url', lambda meta: 'https://example.invalid/x.h5ad')
    monkeypatch.setattr(cellxgene.requests, 'get', lambda *args, **kwargs: _FakeResponse([b'new ', b'bytes']))
    cellxgene.download_h5ad(_meta(9), dest)
    assert dest.read_bytes() == b'new bytes'
    assert archived.read_bytes() == b'archived version'
    assert [path.name for path in tmp_path.iterdir() if path.name.endswith('.part')] == []


def test_an_incomplete_download_leaves_no_file(cellxgene, tmp_path, monkeypatch):
    dest = tmp_path / 'x.h5ad'
    monkeypatch.setattr(cellxgene, '_asset_url', lambda meta: 'https://example.invalid/x.h5ad')
    monkeypatch.setattr(cellxgene.requests, 'get', lambda *args, **kwargs: _FakeResponse([b'half']))
    with pytest.raises(RuntimeError, match='incomplete'):
        cellxgene.download_h5ad(_meta(9), dest)
    assert list(tmp_path.iterdir()) == []

"""A dataset copied from another site is never changed here (doc/DESIGN_multi_bucket.md, "Who may write what"):
every tool that changes a dataset's data answers "copied from site <x>; change it there" before it opens a file,
and ``ant-md`` leaves the owner's fields alone. Temporary stores and fakes; no network.
"""
from __future__ import annotations

import ast
import importlib.machinery
import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

import config
import share
import storage
from ingest_watch_helpers import FakeS3
from test_annotation_writer import CELL_NAMES, build_synthetic_duckdb

REPO = Path(__file__).resolve().parent.parent
REASON = 'copied from site intern; change it there'
SOURCE = {'site': 'intern', 'db_id': 'S25/D1', 'bucket': 'bds1', 'access': 'internal', 'copied': '2026-12-20'}


def _dataset(store: Path, group: str = 'Study', stem: str = 'data', source: Any = SOURCE, extra: str = '') -> Path:
    folder = store / group
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'index.md').write_text(f'---\ngroup: {group}\ngroup_id: S25\n---\n')
    front = {'id': 'D1', **({'source': source} if source else {})}
    md = folder / f'{stem}.md'
    md.write_text('---\n' + yaml.safe_dump(front) + extra + '---\nBody.\n')
    return md


@pytest.fixture
def copied(tmp_path):
    return _dataset(tmp_path / 'store')


@pytest.fixture
def own(tmp_path):
    return _dataset(tmp_path / 'ownstore', source=None)


# ── the shared helpers ───────────────────────────────────────────────────────────


@pytest.mark.parametrize('name', ['data.md', 'data.h5ad', 'data.duckdb', 'data.h5ad.mus', 'data.scores.parquet',
                                  'data.layer.X.by_gene.parquet', 'data.de.parquet'])
def test_every_file_of_a_copy_is_refused(copied, name):
    assert storage.copy_refusal(copied.parent / name) == REASON
    with pytest.raises(storage.CopiedDatasetError) as raised:
        storage.refuse_copied(copied.parent / name)
    assert raised.value.code == 'copied_dataset' and REASON in str(raised.value)


def test_an_archived_version_of_a_copy_is_refused(copied):
    assert storage.copy_refusal(copied.parent / '_versions' / 'data' / '1.0.0' / 'data.h5ad') == REASON


def test_own_datasets_and_unknown_files_are_not_refused(own, tmp_path):
    assert storage.copy_refusal(own) is None
    assert storage.copy_refusal(own.parent / 'data.duckdb') is None
    assert storage.copy_refusal(tmp_path / 'nowhere' / 'x.duckdb') is None
    assert storage.copy_refusal(own.parent / 'index.md') is None


def test_write_refusal_names_the_owner_site(copied):
    assert storage.write_refusal(copied) == REASON
    assert storage.may_write(copied) is False


def test_a_source_block_without_a_site_reads_another_site(tmp_path):
    md = _dataset(tmp_path / 's', source={'bucket': 'x'})
    assert storage.copy_refusal(md) == 'copied from site another site; change it there'


# ── writers ─────────────────────────────────────────────────────────────────────


def test_annotation_writer_refuses_a_copy_before_opening_the_file(copied):
    from anthive_db import AnnotationWriter, AnnotationWriterError
    duckdb_path = copied.with_suffix('.duckdb')
    with pytest.raises(AnnotationWriterError, match=REASON):
        AnnotationWriter(duckdb_path, annotator='t', run_id='r')
    assert not duckdb_path.exists()


def test_de_writer_refuses_a_copy(copied):
    from de_storage import DEWriter, DEWriterError
    with pytest.raises(DEWriterError, match=REASON):
        DEWriter(copied.with_suffix('.duckdb'))


def test_annotation_writer_still_opens_an_own_dataset(own):
    from anthive_db import AnnotationWriter
    build_synthetic_duckdb(own.with_suffix('.duckdb'))
    with AnnotationWriter(own.with_suffix('.duckdb'), annotator='t', run_id='r'):
        pass


# ── tools ───────────────────────────────────────────────────────────────────────


def test_ant_annotate_refuses_before_touching_the_duckdb(copied, tmp_path):
    duckdb_path = copied.with_suffix('.duckdb')
    build_synthetic_duckdb(duckdb_path)
    before = duckdb_path.read_bytes()
    tsv = tmp_path / 'v.tsv'
    tsv.write_text(''.join(f'{name}\t1.0\n' for name in CELL_NAMES))
    for args in (['add-num', str(duckdb_path), 'col', str(tsv)], ['rollback', str(duckdb_path), '--run-id', 'x', '-y']):
        done = subprocess.run([str(REPO / 'bin/annot/ant-annotate'), *args], capture_output=True, text=True,
                              timeout=120)
        assert done.returncode == 4 and REASON in done.stderr, (done.stdout, done.stderr)
    assert duckdb_path.read_bytes() == before


def test_ant_merge_h5ad_wrapper_refuses(copied, tmp_path, monkeypatch, capsys):
    loader = importlib.machinery.SourceFileLoader('ant_merge_refusal', str(REPO / 'bin/ingest/ant-merge-h5ad'))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    wrapper = importlib.util.module_from_spec(spec)
    loader.exec_module(wrapper)
    monkeypatch.setenv('ANTHIVE_H5ADSTORE', str(copied.parent.parent))
    ran = []
    monkeypatch.setattr(wrapper.subprocess, 'run', lambda *a, **k: ran.append(a))
    assert wrapper.main(['S25/D1']) == 4
    assert REASON in capsys.readouterr().err and ran == []


@pytest.mark.parametrize('tool, call', [('ant-score', 'sys.exit'), ('ant-ucell', 'sys.exit'),
                                        ('ant-starcat', 'sys.exit'), ('ant-score-ext', 'print')])
def test_the_scoring_tools_refuse_right_after_finding_the_dataset(tool, call):
    """The refusal comes straight after ``find_h5ad`` and before anything is read, scored or written."""
    source = (REPO / 'bin/annot' / tool).read_text()
    tree = ast.parse(source)
    main = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'main')
    text = ast.get_source_segment(source, main)
    find, refusal = text.index('find_h5ad('), text.index('storage.copy_refusal(entry.md_path)')
    assert find < refusal
    for later in ('_process_one_h5ad(', 'AnnotationWriter(', 'AnthiveDB(', 'anndata.read_h5ad', 'upsert_scores('):
        if later in text:
            assert refusal < text.index(later), later


# ── pipelines and services without a storage: block ──────────────────────────────


def test_the_h5ad_merge_refuses_a_copy_also_without_storage(copied, tmp_path):
    from h5ad_merge import H5adMerger
    merger = H5adMerger(store_root=copied.parent.parent, state_dir=tmp_path / 'st', s3=None, bucket='b',
                        catalog_prefix='', busy=lambda: None)
    assert merger._refusal(copied) == REASON


def test_the_ingest_pipeline_blocks_a_copy_without_storage(copied):
    from ingest_pipeline import Pipeline, PipelineConfig
    pipeline = Pipeline.__new__(Pipeline)
    pipeline.config = PipelineConfig(store_root=copied.parent.parent, work_root=Path('w'), reports_root=Path('r'),
                                     bucket='b')
    assert pipeline._bucket_refusal(copied.parent, copied) == REASON


def test_the_de_deposit_path_fails_for_a_copy(copied, tmp_path):
    from ingest_pipeline import Pipeline, PipelineConfig
    pipeline = Pipeline.__new__(Pipeline)
    pipeline.config = PipelineConfig(store_root=copied.parent.parent, work_root=tmp_path / 'w',
                                     reports_root=tmp_path / 'r', bucket='b')
    outcome = pipeline.ingest_de_deposit({'update_of': 'S25/D1', 'data_project': 'Study', 'id': 'x'}, [])
    assert outcome.state == 'failed' and REASON in outcome.detail


def test_the_artefact_pipeline_stops_a_deposit_for_a_copy(copied):
    from artefact_pipeline import ArtefactPublisher, Stop
    publisher = ArtefactPublisher.__new__(ArtefactPublisher)
    publisher.storage = None
    assert publisher._write_refusal(copied) == REASON
    with pytest.raises(Stop) as stopped:
        publisher._refuse_copied('S25/D1', copied)
    assert stopped.value.state == 'failed' and REASON in str(stopped.value)


def test_the_deposit_services_answer_409_for_a_copy(copied, own):
    from artefact_deposit import ArtefactDepositService
    from dataset_deposit import DepositError
    service = ArtefactDepositService.__new__(ArtefactDepositService)
    service.store_root = copied.parent.parent
    with pytest.raises(DepositError) as raised:
        service.refuse_copied('S25/D1')
    assert raised.value.status == 409 and raised.value.body['status'] == 'copied_dataset'
    with pytest.raises(DepositError) as raised:
        service.require_dataset_update(object(), 'S25/D1')
    assert raised.value.status == 409
    service.store_root = own.parent.parent
    service.refuse_copied('S25/D1')            # an own dataset: no refusal


# ── ant-sync push ───────────────────────────────────────────────────────────────


@pytest.fixture
def ant_sync(tmp_path, monkeypatch):
    path = tmp_path / 'anthive.yaml'
    store = tmp_path / 'store'
    store.mkdir(exist_ok=True)
    path.write_text(yaml.safe_dump({'h5adstore': str(store), 'state_dir': str(tmp_path / 'state'),
                                    'datasets_deposit_site_id': 'anthive',
                                    's3': {'bucket': 'phys', 'prefix': 'p/'}}))
    monkeypatch.setenv('ANTHIVE_CONFIG', str(path))
    loader = importlib.machinery.SourceFileLoader('ant_sync_refusal', str(REPO / 'bin/ops/ant-sync'))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    storage.forget_cached_markers()
    return module, store


def _shared(store: Path, stem: str, share_with: str, source: Any = None) -> Path:
    md = _dataset(store, stem=stem, source=source, extra=f'share_with: {share_with}\n')
    md.with_suffix('.h5ad.mus').write_text(f'organism=human\nname={stem}\n')
    return md


def test_push_uploads_the_mus_of_a_shared_dataset_only_when_it_changed(ant_sync):
    module, store = ant_sync
    _shared(store, 'a', '[anthive]')
    _shared(store, 'b', '[]')                        # not shared: nothing to keep current
    _shared(store, 'c', '[other]', source=SOURCE)    # a copy: never pushed
    client = FakeS3()
    assert module._push_shared_mus(client, store, 'p/', 'phys', None, True, {}) == 1      # dry run
    assert client.objects == {}
    assert module._push_shared_mus(client, store, 'p/', 'phys', None, False, {}) == 1
    assert set(client.objects) == {'p/Study/a.h5ad.mus'}
    assert client.objects['p/Study/a.h5ad.mus']['metadata']['sha256']
    assert module._push_shared_mus(client, store, 'p/', 'phys', None, False, {}) == 0     # unchanged
    (store / 'Study/a.h5ad.mus').write_text('organism=mouse\n')
    assert module._push_shared_mus(client, store, 'p/', 'phys', None, False, {}) == 1
    assert client.objects['p/Study/a.h5ad.mus']['body'] == b'organism=mouse\n'
    assert module._push_shared_mus(client, store, 'p/', 'phys', 'Other/*', False, {}) == 0


def test_push_hashes_a_bucket_copy_without_a_sha256_stamp(ant_sync):
    module, store = ant_sync
    _shared(store, 'a', '[anthive]')
    client = FakeS3()
    client.put('p/Study/a.h5ad.mus', (store / 'Study/a.h5ad.mus').read_bytes())
    assert module._push_shared_mus(client, store, 'p/', 'phys', None, False, {}) == 0
    client.put('p/Study/a.h5ad.mus', b'stale\n')
    assert module._push_shared_mus(client, store, 'p/', 'phys', None, False, {}) == 1


def test_push_refuses_a_copied_dataset_before_reading_its_files(ant_sync, tmp_path, capsys):
    module, store = ant_sync
    md = _dataset(store, stem='z', source=SOURCE)
    (store / 'Study/z.h5ad').write_bytes(b'owner bytes')
    args = type('Args', (), {'dry_run': False, 'no_rebuild_variability': True, 'filter': None,
                             'max_concurrency': 1, 'max_bandwidth': None, 'skip_no_mtime': False})()
    client = FakeS3()
    module._STORAGE = None
    module._s3_client = lambda s3_cfg: client
    module.require_primary = lambda **kwargs: None
    module._s3_objects = lambda *a, **k: {}
    module.cmd_push(args, {'bucket': 'phys', 'prefix': 'p/'}, store)
    assert '[REFUSED] Study/z.h5ad: ' + REASON in capsys.readouterr().out
    assert client.objects == {} and md.exists()


# ── ant-md ──────────────────────────────────────────────────────────────────────


@pytest.fixture
def ant_md():
    loader = importlib.machinery.SourceFileLoader('ant_md_refusal', str(REPO / 'bin/meta/ant-md'))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


@pytest.mark.parametrize('assignment, allowed', [
    ('title=Mine', True), ('priority=10', True), ('access=internal', True), ('access=private', True),
    ('access=public', False), ('agreement=open', False), ('agreement_ref=x', False), ('owner=x', False),
    ('license=CC0-1.0', False), ('source.site=else', False), ('source=x', False)])
def test_ant_md_keeps_the_owners_fields_of_a_copy(ant_md, copied, assignment, allowed, capsys):
    before = copied.read_text()
    code = ant_md.cmd_set([assignment, str(copied)])
    assert (code == 0) is allowed
    if not allowed:
        assert copied.read_text() == before and 'ERROR' in capsys.readouterr().err


def test_ant_md_deletes_presentation_but_not_the_owners_fields(ant_md, tmp_path, capsys):
    md = _dataset(tmp_path / 's', extra='title: T\nagreement: vib\n')
    assert ant_md.cmd_delete(['agreement', str(md)]) == 1
    assert ant_md.cmd_delete(['source', str(md)]) == 1
    assert 'agreement: vib' in md.read_text() and 'source:' in md.read_text()
    assert ant_md.cmd_delete(['title', str(md)]) == 0


def test_ant_md_sets_anything_on_an_own_dataset(ant_md, own):
    assert ant_md.cmd_set(['access=public', 'agreement=open', str(own)]) == 0


def test_the_mus_and_md_editors_use_the_same_rules():
    assert share.mus_terms_refusal(None, {}, {'agreement': 'open'}) is None
    assert 'belongs to site intern' in share.mus_terms_refusal(SOURCE, {'agreement': 'vib'}, {'agreement': 'open'})
    assert share.mus_terms_refusal(SOURCE, {'agreement': 'vib'}, {'agreement': 'vib', 'organism': 'mouse'}) is None
    assert 'never more open' in share.mus_terms_refusal(SOURCE, {}, {'access': 'public'})
    assert share.mus_terms_refusal(SOURCE, {'access': 'public'}, {'access': 'internal'}) is None
    assert share.owner_field_refusal({'title': 'x'}, 'agreement', 'open') is None


# ── md-check ────────────────────────────────────────────────────────────────────


def test_md_check_reports_a_more_open_copy_and_an_incomplete_source(tmp_path):
    from md_check import MdCheckReport, check_md_folder
    store = tmp_path / 'store'
    md = _dataset(store, source={'site': 'intern', 'bucket': 'bds1', 'db_id': 'S25/D1', 'access': 'internal'})
    md.with_suffix('.h5ad.mus').write_text('access=public\n')
    other = _dataset(store, stem='other', source={'site': 'intern'})
    other.with_suffix('.h5ad.mus').write_text('access=internal\n')
    (store / 'Study/other.md').write_text((store / 'Study/other.md').read_text().replace('id: D1', 'id: D2'))
    report = MdCheckReport()
    check_md_folder(store, report)
    text = '\n'.join(report.errors)
    assert 'data.md: [copy_access_more_open]' in text
    assert 'other.md: [source_incomplete] source.bucket is missing' in text
    assert 'other.md: [copy_access_more_open]' not in text
    assert report.data_count == 2        # a copy has no local data file and is still checked

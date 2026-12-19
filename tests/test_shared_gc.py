"""``ant shared gc`` (lib/shared_gc.py) and the ant-shared tool: mark, grace period, sweep, fail closed.

Fake S3 only (tests/test_shared_data.py's SharedFakeS3).
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import s3_gate
import shared_data
import shared_gc
from test_shared_data import SharedFakeS3, _cfg, _meta, _publish, _quiet

REPO = Path(__file__).resolve().parent.parent
T0 = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
FOLDER_A = '_shared/Sun2026/ds@' + 'a' * 12 + '-11111111'
FOLDER_B = '_shared/Lee2025/x@' + 'b' * 12 + '-22222222'


@pytest.fixture(autouse=True)
def _fresh_registry_cache():
    s3_gate.forget_cached_registry()
    yield
    s3_gate.forget_cached_registry()


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec='seconds').replace('+00:00', 'Z')


def _register(s3: SharedFakeS3, site_id: str, prefix: str) -> None:
    record = s3_gate.SiteRecord(site_id=site_id, prefix=prefix, catalog_prefix=prefix, last_seen=_iso(T0))
    s3.put(f'{s3_gate.SITES_DIR}{site_id}.json', record.to_json())


def _refs(s3: SharedFakeS3, site_id: str, prefix: str, folders, when: datetime) -> None:
    body = {'format': shared_data.REFS_FORMAT, 'site_id': site_id, 'updated_at': _iso(when),
            'folders': {folder: ['G/x.md'] for folder in folders}}
    s3.put(shared_data.refs_key(prefix), json.dumps(body).encode())


def _folder(s3: SharedFakeS3, folder: str) -> None:
    for name in ('x.h5ad', 'x.duckdb', shared_data.MANIFEST_NAME):
        s3.put(f'{folder}/{name}', b'bytes')


def _bucket(when: datetime = T0) -> SharedFakeS3:
    """Two sites; A names FOLDER_A, nobody names FOLDER_B."""
    s3 = SharedFakeS3()
    _register(s3, 'sitea', 'siteA/')
    _register(s3, 'siteb', 'siteB/')
    _folder(s3, FOLDER_A)
    _folder(s3, FOLDER_B)
    _refs(s3, 'sitea', 'siteA/', [FOLDER_A], when)
    _refs(s3, 'siteb', 'siteB/', [], when)
    return s3


def _run(s3, when: datetime, apply: bool = True, **kwargs):
    return shared_gc.run(s3, 'b', _cfg('siteA/', 'sitea'), apply=apply, now=when, log=_quiet, **kwargs)


def test_dry_run_writes_and_deletes_nothing():
    s3 = _bucket()
    before = dict(s3.objects)
    report = _run(s3, T0, apply=False)
    assert report.marked == [FOLDER_B]
    assert s3.objects == before
    assert not [call for call in s3.calls if call[0] in ('put', 'delete')]


def test_mark_then_sweep_after_the_grace_period_only():
    s3 = _bucket()
    first = _run(s3, T0)
    assert first.marked == [FOLDER_B] and not first.swept
    assert FOLDER_B in shared_gc.read_pending(s3, 'b')
    # day 29: still waiting
    later = T0 + timedelta(days=29)
    _refs(s3, 'sitea', 'siteA/', [FOLDER_A], later)
    _refs(s3, 'siteb', 'siteB/', [], later)
    waiting = _run(s3, later)
    assert not waiting.swept and FOLDER_B in waiting.waiting
    # day 31: swept, manifest first; the referenced folder stays
    due = T0 + timedelta(days=31)
    _refs(s3, 'sitea', 'siteA/', [FOLDER_A], due)
    _refs(s3, 'siteb', 'siteB/', [], due)
    swept = _run(s3, due)
    assert swept.swept == [FOLDER_B]
    deletes = [call[1] for call in s3.calls if call[0] == 'delete']
    assert deletes[0] == f'{FOLDER_B}/{shared_data.MANIFEST_NAME}'
    assert not s3.keys(FOLDER_B + '/')
    assert len(s3.keys(FOLDER_A + '/')) == 3
    assert FOLDER_B not in shared_gc.read_pending(s3, 'b')


def test_a_folder_named_again_loses_its_mark():
    s3 = _bucket()
    _run(s3, T0)
    due = T0 + timedelta(days=31)
    _refs(s3, 'sitea', 'siteA/', [FOLDER_A], due)
    _refs(s3, 'siteb', 'siteB/', [FOLDER_B], due)
    report = _run(s3, due)
    assert not report.swept and FOLDER_B in report.unmarked
    assert len(s3.keys(FOLDER_B + '/')) == 3
    assert FOLDER_B not in shared_gc.read_pending(s3, 'b')


def test_a_folder_named_between_two_runs_starts_its_grace_period_again():
    """Review finding 13: named and let go again between two runs (the gc never saw it named): the site's list
    records the release, and the grace period runs from there."""
    s3 = _bucket()
    _run(s3, T0)
    released_at = T0 + timedelta(days=20)
    due = T0 + timedelta(days=31)
    _refs(s3, 'sitea', 'siteA/', [FOLDER_A], due)
    body = {'format': shared_data.REFS_FORMAT, 'site_id': 'siteb', 'updated_at': _iso(due), 'folders': {},
            'released': {FOLDER_B: _iso(released_at)}}
    s3.put(shared_data.refs_key('siteB/'), json.dumps(body).encode())
    report = _run(s3, due)
    assert not report.swept and report.waiting[FOLDER_B] == _iso(released_at + timedelta(days=30))
    assert shared_gc.read_pending(s3, 'b')[FOLDER_B] == _iso(released_at)
    assert len(s3.keys(FOLDER_B + '/')) == 3
    later = released_at + timedelta(days=31)
    _refs(s3, 'sitea', 'siteA/', [FOLDER_A], later)
    body['updated_at'] = _iso(later)
    s3.put(shared_data.refs_key('siteB/'), json.dumps(body).encode())
    assert _run(s3, later).swept == [FOLDER_B]


def test_write_refs_records_released_folders(tmp_path):
    s3, md, result = _publish(tmp_path)
    shared_data.detach(md, tmp_path / 'siteA', s3, 'b', 'siteA/', replacing=['ds.duckdb'], log=_quiet)
    body = shared_data.write_site_records(tmp_path / 'siteA', s3, 'b', _cfg('siteA/', 'siteA'), force=True)
    assert result.folder not in body['folders'] and result.folder in body['released']
    again = shared_data.write_site_records(tmp_path / 'siteA', s3, 'b', _cfg('siteA/', 'siteA'), force=True)
    assert again['released'][result.folder] == body['released'][result.folder]     # the first release time stays


def test_the_sweep_lists_the_folder_again(monkeypatch):
    """Review finding 13: a key written after the first listing (a publisher record) is deleted too."""
    s3 = _bucket()
    _run(s3, T0)
    due = T0 + timedelta(days=31)
    _refs(s3, 'sitea', 'siteA/', [FOLDER_A], due)
    _refs(s3, 'siteb', 'siteB/', [], due)
    original = shared_gc.read_all_refs
    calls = []

    def late_writer(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            s3.put(f'{FOLDER_B}/{shared_data.PUBLISHER_PREFIX}siteb.json', b'{}')
        return original(*args, **kwargs)

    monkeypatch.setattr(shared_gc, 'read_all_refs', late_writer)
    assert _run(s3, due).swept == [FOLDER_B]
    assert not s3.keys(FOLDER_B + '/')


def test_the_sweep_rereads_the_refs_right_before_it_deletes(monkeypatch):
    s3 = _bucket()
    _run(s3, T0)
    due = T0 + timedelta(days=31)
    _refs(s3, 'sitea', 'siteA/', [FOLDER_A], due)
    _refs(s3, 'siteb', 'siteB/', [], due)
    original = shared_gc.read_all_refs
    calls = []

    def racing(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:      # site B adopts FOLDER_B between the first read and the sweep
            _refs(s3, 'siteb', 'siteB/', [FOLDER_B], due)
        return original(*args, **kwargs)

    monkeypatch.setattr(shared_gc, 'read_all_refs', racing)
    report = _run(s3, due)
    assert not report.swept
    assert len(s3.keys(FOLDER_B + '/')) == 3


@pytest.mark.parametrize('problem', ['missing', 'old', 'other_site', 'no_sites', 'registry'])
def test_fails_closed(problem):
    s3 = _bucket()
    _run(s3, T0)
    due = T0 + timedelta(days=31)
    _refs(s3, 'sitea', 'siteA/', [FOLDER_A], due)
    _refs(s3, 'siteb', 'siteB/', [], due)
    if problem == 'missing':
        del s3.objects[shared_data.refs_key('siteB/')]
    elif problem == 'old':
        _refs(s3, 'siteb', 'siteB/', [], due - timedelta(days=8))
    elif problem == 'other_site':
        _refs(s3, 'sitex', 'siteB/', [], due)
    elif problem == 'no_sites':
        for key in list(s3.keys(s3_gate.SITES_DIR)):
            del s3.objects[key]
    else:
        s3.list_error = RuntimeError('listing down')
    pending_before = s3.objects.get(shared_gc.PENDING_KEY, {}).get('body')
    if problem == 'registry':
        with pytest.raises(RuntimeError):         # the folder listing itself fails first
            _run(s3, due)
    else:
        report = _run(s3, due)
        assert report.blockers and not report.swept and not report.marked
    assert len(s3.keys(FOLDER_B + '/')) == 3
    assert s3.objects.get(shared_gc.PENDING_KEY, {}).get('body') == pending_before


def test_a_malformed_pending_file_stops_the_gc():
    s3 = _bucket()
    s3.put(shared_gc.PENDING_KEY, b'not json')
    with pytest.raises(shared_gc.GcError):
        _run(s3, T0)


def test_stray_keys_are_reported_never_deleted():
    s3 = _bucket()
    s3.put('_shared/loose-file.txt', b'x')
    s3.put('_shared/Sun2026/not-a-folder/x.h5ad', b'x')
    _run(s3, T0)
    due = T0 + timedelta(days=31)
    _refs(s3, 'sitea', 'siteA/', [FOLDER_A], due)
    _refs(s3, 'siteb', 'siteB/', [], due)
    report = _run(s3, due)
    assert '_shared/loose-file.txt' in report.stray
    assert '_shared/loose-file.txt' in s3.objects and '_shared/Sun2026/not-a-folder/x.h5ad' in s3.objects


def test_grace_below_a_day_is_refused():
    with pytest.raises(shared_gc.GcError):
        _run(_bucket(), T0, grace_days=0.5)


def test_forget_site():
    s3 = _bucket()
    key = f'{s3_gate.SITES_DIR}siteb.json'
    shared_gc.forget_site(s3, 'b', 'siteb', _cfg('siteA/', 'sitea'), apply=False, log=_quiet)
    assert key in s3.objects
    shared_gc.forget_site(s3, 'b', 'siteb', _cfg('siteA/', 'sitea'), apply=True, log=_quiet)
    assert key not in s3.objects
    assert shared_data.refs_key('siteB/') in s3.objects      # its prefix is never touched
    with pytest.raises(shared_gc.GcError):
        shared_gc.forget_site(s3, 'b', 'nobody', _cfg('siteA/', 'sitea'), apply=True, log=_quiet)


def test_published_then_dropped_folder_is_collected(tmp_path):
    """End to end: publish, the site detaches (its .md no longer names the folder), gc marks and sweeps."""
    s3, md, result = _publish(tmp_path)
    (md.parent / 'ds.duckdb').write_bytes(b'changed')
    shared_data.detach(md, tmp_path / 'siteA', s3, 'b', 'siteA/', replacing=['ds.duckdb'], log=_quiet)
    shared_data.write_site_records(tmp_path / 'siteA', s3, 'b', _cfg('siteA/', 'siteA'), force=True)
    now = datetime.now(timezone.utc)
    assert _run(s3, now).marked == [result.folder]
    body = json.loads(s3.objects[shared_data.refs_key('siteA/')]['body'])
    body['updated_at'] = _iso(now + timedelta(days=31))
    s3.put(shared_data.refs_key('siteA/'), json.dumps(body).encode())
    assert _run(s3, now + timedelta(days=31)).swept == [result.folder]
    assert not s3.keys(result.folder + '/')
    assert 'shared_folder' not in _meta(md)


# ── the ant-shared tool ─────────────────────────────────────────────────────────


def _load_tool():
    script = REPO / 'bin' / 'ops' / 'ant-shared'
    loader = importlib.machinery.SourceFileLoader('ant_shared_test', str(script))
    spec = importlib.util.spec_from_loader('ant_shared_test', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_tool_adopt_from_a_site_id_and_gc_dry_run(tmp_path, monkeypatch, capsys):
    tool = _load_tool()
    s3, _md, result = _publish(tmp_path)
    store_b = tmp_path / 'siteB'
    store_b.mkdir()
    monkeypatch.setattr(tool.config_module, 'get_config', lambda: _cfg('siteB/', 'siteB'))
    monkeypatch.setattr(tool, '_s3_client', lambda _cfg: s3)
    assert tool.main(['--data-folder', str(store_b), 'adopt', 'Sun2026/ds', '--from', 'sitea', '--download']) == 0
    assert _meta(store_b / 'Sun2026' / 'ds.md')['shared_folder'] == result.folder
    assert tool.main(['--data-folder', str(store_b), 'status']) == 0
    out = capsys.readouterr().out
    assert 'live     Sun2026/ds.md' in out
    before = dict(s3.objects)
    assert tool.main(['--data-folder', str(store_b), 'gc']) == 0
    assert s3.objects == before
    # a site id that names nothing for the dataset is an error, not a guess
    with pytest.raises(SystemExit):
        tool.main(['--data-folder', str(store_b), 'adopt', 'Sun2026/other', '--from', 'sitea'])


def test_tool_header_and_dispatcher():
    text = (REPO / 'bin' / 'ops' / 'ant-shared').read_text()
    assert text.startswith('#!/usr/bin/env -S uv run --quiet --script')
    assert 'dependencies = ["boto3", "pyyaml"]' in text


def test_the_sweep_leaves_a_deeper_folder_below_the_swept_one_alone():
    """QA 2026-12-19: the sweep listed ``<folder>/`` and deleted every key below it, so a referenced folder
    whose store folder is named like a shared folder (rel_dir ``Lee2025/x@<sha12>-<digest8>``) went too."""
    s3 = _bucket()
    nested = FOLDER_B + '/y@' + 'c' * 12 + '-33333333'
    _folder(s3, nested)
    _refs(s3, 'sitea', 'siteA/', [FOLDER_A, nested], T0)
    _run(s3, T0)
    due = T0 + timedelta(days=31)
    _refs(s3, 'sitea', 'siteA/', [FOLDER_A, nested], due)
    _refs(s3, 'siteb', 'siteB/', [], due)
    swept = _run(s3, due)
    assert swept.swept == [FOLDER_B]
    assert not s3.keys(FOLDER_B + '/x.')
    assert len(s3.keys(nested + '/')) == 3

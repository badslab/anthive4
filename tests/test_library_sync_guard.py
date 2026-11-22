"""Library sync: the upload lock (GitLab #38), the manifest's S3 location and the mass-delete guard (GitLab #81).

- `sync_lock` takes the flock the API upload holds; it waits, then raises
  LibraryBusy; a child of a lock holder (ANTHIVE_LIBRARY_LOCK_HELD=1) skips it.
- A manifest recorded for another bucket/prefix is ignored, so a changed
  `s3.prefix` with --propagate-deletes deletes nothing.
- More than 5 deletes and more than 10% of the known files are refused
  unless forced.
"""
from __future__ import annotations

import argparse
import json
import threading
import time

import pytest

import library_sync as ls
import library_upload as lu
from tests.test_ant_stack_hardening import S3_ON, _put_s3_keys, _write_site, ant_stack, library_repo  # noqa: F401
from tests.test_library_upload import KEY, PDF, FakeS3, kinds, site


def _run(s3, lib, prefix='', **kw):
    return ls.sync_library_pdfs(s3, 'b', prefix, lib, today='20261002', say=lambda m: None, **kw)


# ── #38 lock ──────────────────────────────────────────────────────────────

def test_sync_lock_is_the_upload_lock(tmp_path):
    lib = site(tmp_path, 'a')
    (lib / '.git').mkdir()
    assert ls.library_lock_path(lib) == lu.private_path(lib, lu.LOCK_NAME)


def test_sync_lock_waits_for_an_upload_then_gives_up(tmp_path, monkeypatch):
    monkeypatch.delenv(ls.LIBRARY_LOCK_HELD_ENV, raising=False)
    lib = site(tmp_path, 'a')
    holding, release = threading.Event(), threading.Event()

    def upload():
        with lu.library_lock(lib):
            holding.set()
            release.wait(10)

    thread = threading.Thread(target=upload)
    thread.start()
    holding.wait(5)
    started = time.monotonic()
    with pytest.raises(ls.LibraryBusy):
        with ls.sync_lock(lib, timeout=1):
            pass
    assert time.monotonic() - started >= 1
    release.set()
    thread.join()
    with ls.sync_lock(lib, timeout=1):         # free again
        pass


def test_child_of_a_lock_holder_does_not_wait(tmp_path, monkeypatch):
    lib = site(tmp_path, 'a')
    monkeypatch.setenv(ls.LIBRARY_LOCK_HELD_ENV, '1')
    with lu.library_lock(lib):
        with ls.sync_lock(lib, timeout=0.5):    # would raise without the variable
            pass


def test_push_one_pdf_records_under_the_lock(tmp_path, monkeypatch):
    monkeypatch.delenv(ls.LIBRARY_LOCK_HELD_ENV, raising=False)
    s3, lib = FakeS3(), site(tmp_path, 'a')
    pdf = lib / 'papers' / 'reading' / 'p.pdf'
    pdf.write_bytes(PDF)
    monkeypatch.setattr(ls, 'PUSH_ONE_LOCK_TIMEOUT', 0.5)
    with lu.library_lock(lib):
        with pytest.raises(ls.LibraryBusy):
            ls.push_one_pdf(s3, 'b', '', lib, pdf)
    assert ls.push_one_pdf(s3, 'b', '', lib, pdf) == 'reading/p.pdf'
    assert 'reading/p.pdf' in ls.load_manifest(lib)


def test_publish_library_tells_the_ingest_child_it_holds_the_lock(tmp_path, ant_stack, library_repo,
                                                                   monkeypatch):
    library, _remote = library_repo
    path = _write_site(tmp_path, data={'h5adstore': str(tmp_path / 'store'), 'library': str(library)},
                       s3=S3_ON)
    ant_stack.ensure_secrets(ant_stack.load_site(path))
    _put_s3_keys(tmp_path / 'state')
    seen = []
    monkeypatch.setattr(ant_stack, 'run_compose', lambda site, *args, check=True: seen.append(args) or 0)
    assert ant_stack.cmd_publish_library(argparse.Namespace(
        site=str(path), no_push=True, no_s3=False, dry_run=False, lock_timeout=5)) == 0
    args = seen[0]
    assert args[args.index('-e') + 1] == 'ANTHIVE_LIBRARY_LOCK_HELD=1'


# ── #81 manifest location and mass deletes ────────────────────────────────

def test_manifest_records_its_location(tmp_path):
    s3, lib = FakeS3(), site(tmp_path, 'a')
    (lib / 'papers' / 'reading' / 'p.pdf').write_bytes(PDF)
    _run(s3, lib)
    doc = json.loads(ls.manifest_path(lib).read_text())
    assert doc['remote'] == ls.remote_id('b', '') == 'b/' + KEY


def test_a_changed_prefix_deletes_nothing(tmp_path):
    s3, lib = FakeS3(), site(tmp_path, 'a')
    for number in range(3):
        (lib / 'papers' / 'reading' / f'p{number}.pdf').write_bytes(PDF + bytes([number]))
    _run(s3, lib)
    # the prefix changes: the new location is empty, which looks like "all deleted on S3"
    report = _run(s3, lib, prefix='other', propagate_deletes=True)
    assert not [a for a in report.actions if a.kind.startswith('delete')]
    assert sorted(kinds(report)) == [('upload', f'reading/p{n}.pdf') for n in range(3)]
    assert all((lib / 'papers' / 'reading' / f'p{n}.pdf').exists() for n in range(3))


def test_legacy_manifest_without_location_still_counts(tmp_path):
    s3, lib = FakeS3(), site(tmp_path, 'a')
    (lib / 'papers' / 'reading' / 'p.pdf').write_bytes(PDF)
    _run(s3, lib)
    path = ls.manifest_path(lib)
    doc = json.loads(path.read_text())
    doc.pop('remote')
    path.write_text(json.dumps(doc))
    assert ls.load_manifest(lib, ls.remote_id('b', '')) == doc['files']


def test_mass_delete_is_refused_unless_forced(tmp_path):
    s3, a, b = FakeS3(), site(tmp_path, 'a'), site(tmp_path, 'b')
    for number in range(10):
        (a / 'papers' / 'reading' / f'p{number}.pdf').write_bytes(PDF + bytes([number]))
    _run(s3, a)
    _run(s3, b)
    for number in range(8):                                   # 8 of 10 gone on S3
        s3.delete_object('b', f'{KEY}reading/p{number}.pdf')
    report = _run(s3, b, propagate_deletes=True)
    assert report.errors and 'refusing to delete 8' in report.errors[0]
    assert not [x for x in report.actions if x.kind.startswith('delete')]
    assert all((b / 'papers' / 'reading' / f'p{n}.pdf').exists() for n in range(10))
    report = _run(s3, b, propagate_deletes=True, force_deletes=True)
    assert not report.errors
    assert sum(x.kind == 'delete_local' for x in report.actions) == 8
    assert not (b / 'papers' / 'reading' / 'p0.pdf').exists()


def test_few_deletes_pass_the_guard(tmp_path):
    assert ls.guard_mass_deletes([ls.Action('delete_local', f'p{n}') for n in range(5)], n_known=5) is None
    many = [ls.Action('delete_remote', f'p{n}') for n in range(6)]
    assert ls.guard_mass_deletes(many, n_known=100) is None           # 6% of a large library
    assert ls.guard_mass_deletes(many, n_known=20) is not None         # 30%

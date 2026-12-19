"""No tool writes a store file in place (GitLab #86, the hard-link invariant of lib/CLAUDE.md).

One inode can be the served file, an archived version under ``_versions/`` and an ingest-check scratch link at
once, so a write in place changes all of them. ``.md`` files go through ``metadata.atomic_write_text`` (temp
file plus rename); ``'r+'`` and ``pwrite`` are allowed only where the code works on its own copy or checks the
link count first.
"""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

#: file -> why its in-place write is safe
IN_PLACE_ALLOWED = {
    'lib/h5ad_merge.py': "h5py 'r+' on the .merge-work copy",
    'lib/ingest_pipeline.py': 'pwrite into a resume cache file after unlinking it when st_nlink > 1',
}


def _sources():
    for folder in ('bin', 'lib', 'web'):
        for path in sorted((REPO / folder).rglob('*')):
            if not path.is_file() or '__pycache__' in path.parts or path.suffix in ('.pyc', '.md', '.yaml', '.html'):
                continue
            try:
                text = path.read_text(encoding='utf-8')
            except (UnicodeDecodeError, OSError):
                continue
            if path.suffix == '.py' or text.startswith('#!') and 'python' in text.split('\n', 1)[0] \
                    or text.startswith('#!/usr/bin/env -S uv run'):
                yield path.relative_to(REPO).as_posix(), text


def _code_lines(text: str):
    for number, line in enumerate(text.splitlines(), 1):
        code = line.split('#', 1)[0]
        if code.strip():
            yield number, code


def test_no_md_file_is_written_in_place():
    offenders = [f'{name}:{number}: {code.strip()}' for name, text in _sources()
                 for number, code in _code_lines(text)
                 if re.search(r'\b[\w.]*md[\w.]*\.write_(?:text|bytes)\(', code)]
    assert offenders == [], 'use metadata.atomic_write_text for .md files:\n' + '\n'.join(offenders)


def test_in_place_writes_only_where_allowed():
    offenders = [f'{name}:{number}: {code.strip()}' for name, text in _sources() if name not in IN_PLACE_ALLOWED
                 for number, code in _code_lines(text)
                 if re.search(r"""['"]r\+b?['"]|\bpwrite\(""", code)]
    assert offenders == [], 'write a copy and rename it (lib/durable_io.py):\n' + '\n'.join(offenders)
    for name in IN_PLACE_ALLOWED:
        assert (REPO / name).is_file(), name


# ── DuckDB writes in place: every read-write open breaks hard links first ────────

#: read-write duckdb opens that need no break_hard_link: files the tool itself just made
RW_OPEN_EXEMPT = {
    ('bin/ingest/ant-convert', 'build_path'),          # a new build file
    ('bin/ingest/ant-drop-indexes', 'tmp_path'),       # a private copy
    ('lib/de_storage.py', 'ant-convert is the only writer'),   # the build file, before it is placed
    ('lib/ingest_pipeline.py', 'copy_duckdb'),         # the DE import's work copy
}
RW_CONNECT = re.compile(r'duckdb\.connect\((?P<args>.*)$')


def test_break_hard_link_gives_the_writer_its_own_inode(tmp_path):
    """An archived version under ``_versions/`` shares the served duckdb's inode; a writer copies first."""
    import durable_io

    served = tmp_path / 'ds.duckdb'
    served.write_bytes(b'duckdb-bytes')
    archived = tmp_path / 'archived.duckdb'
    os.link(served, archived)
    assert durable_io.break_hard_link(served) is True
    served.write_bytes(b'written in place')       # stands in for DuckDB writing in place
    assert archived.read_bytes() == b'duckdb-bytes'
    assert durable_io.break_hard_link(served) is False


def test_annotation_writer_leaves_the_other_name_untouched(tmp_path):
    pytest.importorskip('duckdb')
    import pandas as pd
    from anthive_db import AnnotationWriter
    from test_annotation_writer import CELL_NAMES, build_synthetic_duckdb

    original = tmp_path / 'a.duckdb'
    build_synthetic_duckdb(original)
    linked = tmp_path / 'b.duckdb'
    os.link(original, linked)
    before = hashlib.sha256(original.read_bytes()).hexdigest()
    values = pd.Series({name: float(index) for index, name in enumerate(CELL_NAMES)})
    with AnnotationWriter(linked, annotator='test', run_id='r1', catalog='c') as writer:
        writer.add_numerical('score_x', values, source_hash='h')
        writer.commit()
    assert hashlib.sha256(original.read_bytes()).hexdigest() == before
    assert original.stat().st_ino != linked.stat().st_ino
    assert original.stat().st_nlink == 1


def test_every_read_write_duckdb_open_breaks_hard_links_first():
    problems = []
    for folder in ('bin', 'lib', 'web'):
        for path in sorted((REPO / folder).rglob('*')):
            if not path.is_file() or path.suffix not in ('', '.py') or '__pycache__' in path.parts:
                continue
            try:
                lines = path.read_text(encoding='utf-8').splitlines()
            except (UnicodeDecodeError, OSError):
                continue
            rel = path.relative_to(REPO).as_posix()
            for number, line in enumerate(lines):
                if '``' in line:
                    continue                     # a docstring naming the call
                match = RW_CONNECT.search(line.split('#', 1)[0])
                if not match:
                    continue
                args = match['args'].strip()
                if args.startswith(')') or 'memory' in args or 'read_only=True' in args or args.startswith('config='):
                    continue
                window = '\n'.join(lines[max(0, number - 40):number + 1])
                if 'break_hard_link' in window:
                    continue
                if any(rel == exempt and token in window for exempt, token in RW_OPEN_EXEMPT):
                    continue
                problems.append(f'{rel}:{number + 1}: {line.strip()}')
    assert not problems, 'read-write duckdb opens without durable_io.break_hard_link:\n' + '\n'.join(problems)

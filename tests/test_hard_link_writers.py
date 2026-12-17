"""No tool writes a store file in place (GitLab #86, the hard-link invariant of lib/CLAUDE.md).

One inode can be the served file, an archived version under ``_versions/`` and an ingest-check scratch link at
once, so a write in place changes all of them. ``.md`` files go through ``metadata.atomic_write_text`` (temp
file plus rename); ``'r+'`` and ``pwrite`` are allowed only where the code works on its own copy or checks the
link count first.
"""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

#: file -> why its in-place write is safe
IN_PLACE_ALLOWED = {
    'bin/ingest/ant-merge-h5ad': "h5py 'r+' on its own .ant-merge-partial copy, renamed over the h5ad",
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

"""Every bin/ uv script that imports boto3 lists it in its PEP-723 header.

A missing header dependency does not fail loudly: the import sits in a try/except or a lazy branch, and the
tool degrades in silence. 2.52.0 shipped `ant-stack check` with a registry probe that imports boto3 lazily
while the ant-stack header did not carry it, so on a host the probe never ran ("No module named 'boto3'").
"""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HEADER_RE = re.compile(r'^# /// script\n(?P<body>(?:#.*\n)*?)# ///$', re.M)
IMPORT_RE = re.compile(r'^\s*(?:import boto3\b|from boto3\b)', re.M)


def _uv_scripts():
    for path in sorted((REPO / 'bin').rglob('*')):
        if not path.is_file() or path.suffix:
            continue
        try:
            text = path.read_text()
        except UnicodeDecodeError:
            continue
        if text.startswith('#!') and 'uv run' in text.splitlines()[0]:
            yield path, text


def test_scripts_that_import_boto3_declare_it():
    missing = []
    for path, text in _uv_scripts():
        if not IMPORT_RE.search(text):
            continue
        header = HEADER_RE.search(text)
        body = header.group('body') if header else ''
        if not re.search(r'["\']boto3(?:[<>=!~ ,\]"\']|$)', body):
            missing.append(str(path.relative_to(REPO)))
    assert not missing, f'import boto3 without boto3 in the script header: {missing}'


def test_the_check_finds_ant_stack():
    names = {path.name for path, _text in _uv_scripts()}
    assert {'ant-stack', 'ant-storage', 'ant-sync'} <= names

"""ant-mcp wording for copied datasets (doc/DESIGN_multi_bucket.md, phase 1): ``_held_by_line`` says which site
holds the data of a copy, mentions an unavailable dataset and never names a bucket or an endpoint."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

MCP_PATH = Path(__file__).resolve().parent.parent / 'bin' / 'api' / 'ant-mcp'


@pytest.fixture(scope='module')
def held_by_line():
    tree = ast.parse(MCP_PATH.read_text())
    node = next(item for item in tree.body if isinstance(item, ast.FunctionDef) and item.name == '_held_by_line')
    namespace: dict = {}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(MCP_PATH), 'exec'), namespace)
    return namespace['_held_by_line']


def test_an_own_available_dataset_has_no_line(held_by_line):
    assert held_by_line({'id': 'A/b'}) == ''
    assert held_by_line({'served_from': None, 'available': True}) == ''


def test_a_copy_names_the_holding_site(held_by_line):
    line = held_by_line({'served_from': {'site': 'partner-site'}, 'available': True})
    assert line.startswith('data held by site partner-site')
    assert 'unavailable' not in line


@pytest.mark.parametrize('reason', ['missing', 'unreachable', 'forbidden'])
def test_an_unavailable_dataset_says_why(held_by_line, reason):
    line = held_by_line({'served_from': {'site': 'partner-site'}, 'available': False, 'unavailable_reason': reason})
    assert 'data held by site partner-site' in line and f'unavailable now ({reason})' in line


def test_an_own_unavailable_dataset_without_a_reason_says_unknown(held_by_line):
    assert held_by_line({'available': False}).startswith('unavailable now (unknown)')


def test_the_tools_use_the_line():
    text = MCP_PATH.read_text()
    assert text.count('_held_by_line(') >= 3

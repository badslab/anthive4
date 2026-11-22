"""ant-mcp builds every dataset URL through ``_dataset_path`` (GitLab #48)."""
import ast
import re
from pathlib import Path
from urllib.parse import quote

import pytest

MCP_PATH = Path(__file__).resolve().parent.parent / 'bin' / 'api' / 'ant-mcp'


def dataset_path_helper():
    tree = ast.parse(MCP_PATH.read_text())
    node = next(item for item in tree.body if isinstance(item, ast.FunctionDef) and item.name == '_dataset_path')
    namespace = {'quote': quote}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(MCP_PATH), 'exec'), namespace)
    return namespace['_dataset_path']


def test_segments_are_quoted_and_dot_segments_refused():
    dataset_path = dataset_path_helper()
    assert dataset_path('AL1/CBL') == '/databases/AL1/CBL'
    assert dataset_path('AL1/a?b#c') == '/databases/AL1/a%3Fb%23c'
    for bad in ('AL1/..', '../admin', 'AL1//x', 'AL1/.'):
        with pytest.raises(ValueError):
            dataset_path(bad)


def test_no_dataset_url_is_built_by_hand():
    source = MCP_PATH.read_text()
    assert not re.search(r"""f['"]/databases/\{""", source)

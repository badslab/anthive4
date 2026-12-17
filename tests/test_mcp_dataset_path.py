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


def path_helpers():
    """ant-mcp's URL path helpers by name, for the test harnesses that lift tools out of ant-mcp."""
    names = ('_dataset_path', '_path_segment', '_slash_path')
    tree = ast.parse(MCP_PATH.read_text())
    nodes = [item for item in tree.body if isinstance(item, ast.FunctionDef) and item.name in names]
    namespace = {'quote': quote, 'Any': object}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(MCP_PATH), 'exec'), namespace)
    return {name: namespace[name] for name in names}


def _helpers():
    helpers = path_helpers()
    return helpers['_path_segment'], helpers['_slash_path']


def test_path_segment_quotes_and_refuses_dot_segments():
    path_segment, _ = _helpers()
    assert path_segment('TREM2') == 'TREM2'
    assert path_segment('a/b?c#d%e') == 'a%2Fb%3Fc%23d%25e'
    for bad in ('', ' ', '.', '..', None):
        with pytest.raises(ValueError):
            path_segment(bad)


def test_slash_path_quotes_each_segment():
    _, slash_path = _helpers()
    assert slash_path('/Habib2020/DAM/up genes/') == 'Habib2020/DAM/up%20genes'
    assert slash_path('S/E/a?b') == 'S/E/a%3Fb'
    for bad in ('S/../admin', 'S//x', '..', '', 'S/E/.'):
        with pytest.raises(ValueError):
            slash_path(bad)


# Interpolated API paths that need no helper: an int, and an artefact ref checked by _ARTEFACT_REF_RE.
_ALLOWED_RAW_PATHS = (
    "f'/journal/entries/{int(reply_to)}/replies'",
    """f"/artefacts/{match['group_id']}/{match['scope']}/{match['artefact_id']}\"""",
)


def test_every_interpolated_api_path_goes_through_a_helper():
    source = MCP_PATH.read_text()
    for allowed in _ALLOWED_RAW_PATHS:
        assert allowed in source                     # the allowlist names code that still exists
        source = source.replace(allowed, '')
    offenders = []
    for match in re.finditer(r"""f(['"])/[A-Za-z_-]+/[^'"\n]*?\{([^}]*)\}""", source):
        if not re.match(r'\s*_(dataset_path|path_segment|slash_path)\(', match.group(2)):
            offenders.append(match.group(0))
    assert offenders == []

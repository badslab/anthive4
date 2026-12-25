"""Every ant-mcp tool carries MCP tool annotations, and only the tools that write say so (GitLab #121).

Clients use ``readOnlyHint`` to decide whether a call needs the user's approval. A write marked read-only
would skip that prompt, so the writers are named here explicitly: a new tool that writes must be added to
WRITERS and given a writing annotation, or this test fails. The tools are closures inside ``main()``, so the
decorators are read with ``ast`` and the annotation objects are built with the real ``mcp.types``.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

mcp_types = pytest.importorskip('mcp.types')

MCP_PATH = Path(__file__).resolve().parent.parent / 'bin' / 'api' / 'ant-mcp'
# tool -> annotation constant; every other tool must use _READ_ONLY
WRITERS = {'rescan_databases': '_WRITES_RESCAN', 'upload_paper': '_WRITES_PAPER', 'journal_add': '_WRITES_JOURNAL'}


def _tree() -> ast.Module:
    return ast.parse(MCP_PATH.read_text())


def _tool_annotations() -> dict:
    found = {}
    for node in ast.walk(_tree()):
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        for decorator in node.decorator_list:
            if isinstance(decorator, ast.Call) and ast.unparse(decorator.func) == 'mcp.tool':
                keywords = {keyword.arg: keyword.value for keyword in decorator.keywords}
                value = keywords.get('annotations')
                found[node.name] = ast.unparse(value) if value is not None else None
    return found


def _constants() -> dict:
    names = {'_READ_ONLY', *WRITERS.values()}
    body = [node for node in _tree().body if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id in names for target in node.targets)]
    namespace = {'ToolAnnotations': mcp_types.ToolAnnotations}
    exec(compile(ast.Module(body=body, type_ignores=[]), str(MCP_PATH), 'exec'), namespace)
    assert names <= set(namespace)
    return namespace


def test_every_tool_is_annotated():
    tools = _tool_annotations()
    assert len(tools) >= 45
    missing = sorted(name for name, value in tools.items() if value is None)
    assert not missing, f'tools without annotations: {missing}'


def test_writers_and_readers_are_marked_as_such():
    tools = _tool_annotations()
    for name, constant in tools.items():
        assert constant == WRITERS.get(name, '_READ_ONLY'), name
    assert set(WRITERS) <= set(tools)


def test_annotation_values():
    constants = _constants()
    read_only = constants['_READ_ONLY']
    assert read_only.read_only_hint is True and read_only.open_world_hint is False
    for constant in WRITERS.values():
        assert constants[constant].read_only_hint is False
        assert constants[constant].open_world_hint is False
    # upload_paper with update=true replaces a record
    assert constants['_WRITES_PAPER'].destructive_hint is True
    assert constants['_WRITES_JOURNAL'].destructive_hint is False
    assert constants['_WRITES_RESCAN'].idempotent_hint is True

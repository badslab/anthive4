"""The dataset editors resolve a served id through the registry, not a store walk (GitLab #24).

``_resolve_dataset_md_path`` (``/databases/{id}/source``) and ``_dataset_h5ad_path`` (``/source.mus``) used to
call ``h5adstore.find_h5ad`` on every request: a walk of the whole store that could also pick another ``.md``
than the one the catalog scan serves. They now take the registry's own maps first and keep ``find_h5ad`` only
for ids the registry does not serve.
"""
from __future__ import annotations

import ast
import sys
import types
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import pytest
from fastapi import HTTPException

SERVE_PATH = Path(__file__).resolve().parent.parent / 'bin' / 'api' / 'ant-serve'
WANTED = {'_resolve_dataset_md_path', '_served_dataset_files', '_dataset_h5ad_path'}


def _helpers(registry) -> types.SimpleNamespace:
    tree = ast.parse(SERVE_PATH.read_text())
    body = [node for node in tree.body if getattr(node, 'name', None) in WANTED]
    assert {node.name for node in body} == WANTED
    namespace: Dict[str, Any] = {'registry': registry, 'Path': Path, 'Dict': Dict, 'Any': Any,
                                 'Optional': Optional, 'Tuple': Tuple, 'HTTPException': HTTPException}
    exec(compile(ast.Module(body=body, type_ignores=[]), str(SERVE_PATH), 'exec'), namespace)
    return types.SimpleNamespace(**namespace)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    served_md = tmp_path / 'Study2025' / 'served.md'
    other_md = tmp_path / 'Study2025' / 'other.md'
    registry = types.SimpleNamespace(
        data_folder=tmp_path, _db_md_bases={'S25/ABC': served_md},
        _db_extra={'S25/ABC': {'group_id': 'S25', 'file_id': 'ABC', 'rel_path': 'Study2025/served.duckdb'}})
    calls = []

    def find_h5ad(root, db_id):
        calls.append(db_id)
        if db_id in ('S25/ABC', 'S25/NEW', 'Study2025/Readable'):     # the walk finds another file for S25/ABC
            return types.SimpleNamespace(md_path=other_md, h5ad_path=other_md.with_suffix('.h5ad'),
                                         group_id='S25', file_id=db_id.split('/')[1], db_id='S25/NEW')
        return None

    monkeypatch.setitem(sys.modules, 'h5adstore', types.SimpleNamespace(find_h5ad=find_h5ad))
    return _helpers(registry), calls, served_md, other_md


def test_a_served_id_resolves_to_the_served_files_without_a_walk(setup):
    serve, calls, served_md, _ = setup
    assert serve._resolve_dataset_md_path('S25/ABC') == (served_md, 'S25', 'ABC')
    assert serve._dataset_h5ad_path('S25/ABC') == (served_md.with_suffix('.h5ad'), 'S25/ABC')
    assert calls == []


def test_an_unserved_id_falls_back_to_find_h5ad(setup):
    serve, calls, _, other_md = setup
    assert serve._resolve_dataset_md_path('S25/NEW') == (other_md, 'S25', 'NEW')
    assert serve._dataset_h5ad_path('Study2025/Readable') == (other_md.with_suffix('.h5ad'), 'S25/NEW')
    assert calls == ['S25/NEW', 'Study2025/Readable']


def test_an_unknown_id_gives_the_skeleton_or_404(setup):
    serve, _, _, _ = setup
    assert serve._resolve_dataset_md_path('X99/none') == (None, 'X99', 'none')
    with pytest.raises(HTTPException) as raised:
        serve._dataset_h5ad_path('X99/none')
    assert raised.value.status_code == 404

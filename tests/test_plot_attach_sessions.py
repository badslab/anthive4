"""Plot attach_sessions accepts only analytics session ids (GitLab #13)."""
import ast
from pathlib import Path
from typing import Dict, List

import pandas as pd
import pytest
from fastapi import HTTPException

import analytics

SERVE_PATH = Path(__file__).resolve().parent.parent / 'bin' / 'api' / 'ant-serve'


@pytest.fixture()
def loader(tmp_path, monkeypatch):
    monkeypatch.setattr(analytics, '_get_tmp_dir', lambda: tmp_path / 'tmp')
    tree = ast.parse(SERVE_PATH.read_text())
    node = next(item for item in tree.body
                if isinstance(item, ast.FunctionDef) and item.name == '_load_plot_session_columns')
    namespace = {'analytics': analytics, 'HTTPException': HTTPException, 'Dict': Dict, 'List': List}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(SERVE_PATH), 'exec'), namespace)
    return namespace['_load_plot_session_columns']


def test_paths_outside_the_tmp_dir_are_refused(loader, tmp_path):
    (tmp_path / 'tmp').mkdir()
    outside = tmp_path / 'secret.parquet'
    pd.DataFrame({'cell_name': ['c1'], 'value': [1.0]}).to_parquet(outside)
    for bad in (str(tmp_path / 'secret'), '../secret', 'ABCDEF' * 6):
        with pytest.raises(HTTPException) as caught:
            loader([bad])
        assert caught.value.status_code == 400 and 'invalid session id' in caught.value.detail


def test_a_real_session_is_read(loader, tmp_path):
    (tmp_path / 'tmp').mkdir()
    session_id = 'a' * 32
    pd.DataFrame({'cell_name': ['c1'], 'score': [2.0]}).to_parquet(tmp_path / 'tmp' / f'{session_id}.parquet')
    columns = loader([session_id])
    assert list(columns) == ['score']

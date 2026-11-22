"""The obs-column click counter is bounded (GitLab #46)."""
import ast
import asyncio
import logging
from pathlib import Path
from typing import Any, Optional

import pytest
from fastapi import FastAPI, HTTPException, Response
from fastapi.testclient import TestClient
from pydantic import BaseModel

import obs_clicks

SERVE_PATH = Path(__file__).resolve().parent.parent / 'bin' / 'api' / 'ant-serve'
WANTED = {'_obs_click_store_instance', '_get_obs_click_store', 'ObsClickBody', 'post_obs_click'}


class FakeRegistry:
    def get_database_metadata(self, db_id):
        if db_id != 'G1/a':
            raise KeyError(db_id)
        return {'obs': {'categorical': ['cell_type'], 'numerical': ['n_counts']}}


@pytest.fixture()
def client(tmp_path):
    tree = ast.parse(SERVE_PATH.read_text())
    body = []
    for node in tree.body:
        name = getattr(node, 'name', None)
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            name = next((t.id for t in targets if isinstance(t, ast.Name)), None)
        if name in WANTED:
            body.append(node)
    app = FastAPI()
    namespace = {'app': app, 'registry': FakeRegistry(), 'HTTPException': HTTPException, 'Response': Response,
                 'BaseModel': BaseModel, 'Optional': Optional, 'Any': Any, 'asyncio': asyncio,
                 'log': logging.getLogger('test-obs-clicks'), 'get_state_dir': lambda: tmp_path}
    exec(compile(ast.Module(body=body, type_ignores=[]), str(SERVE_PATH), 'exec'), namespace)
    return TestClient(app), namespace


def test_only_public_columns_of_served_datasets_are_counted(client):
    http, namespace = client
    assert http.post('/databases/G1/a/obs_click', json={'column': 'cell_type'}).status_code == 204
    assert http.post('/databases/G1/a/obs_click', json={'column': '<b>x</b>'}).status_code == 400
    assert http.post('/databases/G9/zz/obs_click', json={'column': 'cell_type'}).status_code == 404
    assert namespace['_get_obs_click_store']().top('G1/a') == [{'column': 'cell_type', 'count': 1}]
    assert namespace['_get_obs_click_store']().top('G9/zz') == []


def test_the_store_stops_adding_rows_at_its_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(obs_clicks, 'MAX_ROWS', 3)
    store = obs_clicks.ObsClickStore(tmp_path / 'clicks.db')
    for column in ('a', 'b', 'c', 'd'):
        store.click('G1/a', column)
    store.click('G1/a', 'a')
    assert {row['column']: row['count'] for row in store.top('G1/a', 10)} == {'a': 2, 'b': 1, 'c': 1}

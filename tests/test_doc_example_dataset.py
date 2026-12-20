"""The minimal collection in doc/examples/MyStudy2026 converts and is served as the guide says.

doc/DEPLOY_CONTAINERS.md ("Convert your own .h5ad") quotes these files; the
2.53.0 scratch-site check found that the guide named no keys at all. This
test converts the example with the real ant-convert, serves it with ant-serve
and checks that the guide still quotes the files word for word.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import shutil
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / 'lib'))

import mus  # noqa: E402
from metadata import parse_md_file  # noqa: E402

EXAMPLE = REPO_ROOT / 'doc' / 'examples' / 'MyStudy2026'
GUIDE = REPO_ROOT / 'doc' / 'DEPLOY_CONTAINERS.md'
N_CELLS = 40
GENES = ['APOE', 'TREM2', 'P2RY12', 'CX3CR1', 'SPP1']


def _write_h5ad(path: Path) -> None:
    anndata = pytest.importorskip('anndata')
    import scipy.sparse as sparse

    rng = np.random.default_rng(11)
    counts = rng.poisson(3, (N_CELLS, len(GENES))).astype('float32')
    totals = counts.sum(axis=1, keepdims=True)
    lognorm = np.log1p(counts / np.maximum(totals, 1) * 1e4).astype('float32')
    obs = pd.DataFrame({
        'cell_type': pd.Categorical(['microglia', 'BAM'] * (N_CELLS // 2)),
        'donor_id': pd.Categorical([f'D{index % 4}' for index in range(N_CELLS)]),
        'sample': pd.Categorical([f'S{index % 8}' for index in range(N_CELLS)]),
        'n_counts': totals.ravel().astype('float64'),
        'pct_mito': rng.uniform(0, 5, N_CELLS),
    }, index=[f'cell{index:03d}' for index in range(N_CELLS)])
    adata = anndata.AnnData(X=sparse.csr_matrix(lognorm), obs=obs, var=pd.DataFrame(index=GENES))
    adata.layers['counts'] = sparse.csr_matrix(counts)
    adata.obsm['X_umap'] = rng.random((N_CELLS, 2))
    adata.write_h5ad(path)


@pytest.fixture
def example_store(tmp_path, monkeypatch):
    monkeypatch.delenv('ANTHIVE_CONVERT_STAGING_DIR', raising=False)
    store = tmp_path / 'h5adstore'
    shutil.copytree(EXAMPLE, store / 'MyStudy2026')
    h5ad = store / 'MyStudy2026' / 'my_dataset.h5ad'
    _write_h5ad(h5ad)
    loader = importlib.machinery.SourceFileLoader('ant_convert_doc_example', str(REPO_ROOT / 'bin' / 'ingest' / 'ant-convert'))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    convert = importlib.util.module_from_spec(spec)
    loader.exec_module(convert)
    convert.convert_h5ad_to_duckdb(h5ad, convert.get_config())
    return store


def test_example_files_follow_the_rules_the_code_applies():
    index, _body = parse_md_file(EXAMPLE / 'index.md')
    assert index['group'] == EXAMPLE.name                      # group equals the folder
    assert len(index['group_id']) == 3
    for key in ('year', 'default_dataset'):
        assert index.get(key)
    assert index.get('doi') or index.get('paper_title')
    assert index.get('authors') or index.get('first_author')
    assert (EXAMPLE / f"{index['default_dataset']}.md").exists()

    dataset, _body = parse_md_file(EXAMPLE / 'my_dataset.md')
    assert dataset['layers_include'] and dataset['default_layer'] in dataset['layers_include']

    annotation = mus.parse_mus_file(EXAMPLE / 'my_dataset.h5ad.mus')
    findings = mus.validate_annotation(annotation)
    assert findings['missing_required'] == [] and findings['invalid_controlled'] == []
    assert annotation['access'] == 'internal'


def test_guide_quotes_the_example_files_verbatim():
    guide = GUIDE.read_text()
    for name in ('index.md', 'my_dataset.md', 'my_dataset.h5ad.mus'):
        assert (EXAMPLE / name).read_text().strip() in guide, f'{name} differs from the copy in the guide'


def test_example_converts_and_is_served_under_its_ids(example_store, tmp_path, monkeypatch):
    for module in ('uvicorn', 'matplotlib', 'seaborn', 'fastapi', 'httpx'):
        pytest.importorskip(module)
    monkeypatch.setenv('ANTHIVE_STATE_DIR', str(tmp_path / 'state'))
    monkeypatch.setenv('ANTHIVE_TMP_DIR', str(tmp_path / 'tmp'))
    monkeypatch.setenv('ANTHIVE_CATALOG_SCAN', 'local')
    name = 'ant_serve_doc_example'
    if name not in sys.modules:
        loader = importlib.machinery.SourceFileLoader(name, str(REPO_ROOT / 'bin' / 'api' / 'ant-serve'))
        spec = importlib.util.spec_from_loader(name, loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        loader.exec_module(module)
    serve = sys.modules[name]
    from fastapi.testclient import TestClient
    pool = serve.ConnectionPool(threads=1, memory_limit='256MB', allowed_directories=[str(example_store)])
    monkeypatch.setattr(serve, 'connection_pool', pool)
    monkeypatch.setattr(serve, 'registry', serve.DatabaseRegistry(example_store, pool))
    try:
        assert list(serve.registry._databases_all) == ['MS6/MYD']
        client = TestClient(serve.app, headers={'Remote-User': 'tester'})
        info = client.get('/databases/MS6/MYD/info')
        assert info.status_code == 200, info.text[:300]
        payload = info.json()
        assert set(payload['layers']) == {'X', 'counts'} and 'X_umap' in payload['embeddings']
        assert {'cell_type', 'donor_id', 'sample'} <= set(payload['obs']['categorical'])
        assert {'n_counts', 'pct_mito'} <= set(payload['obs']['numerical'])
        assert payload['collection']['group'] == 'MyStudy2026' and payload['organism'] == 'human'
        cells = client.get('/databases/MS6/MYD/cells', params={'genes': 'APOE', 'metadata': 'cell_type'})
        assert cells.status_code == 200, cells.text[:300]
        # access=internal: a visitor without a login does not see it
        anonymous = TestClient(serve.app)
        assert anonymous.get('/databases/MS6/MYD/info').status_code == 404
    finally:
        pool.close_all()

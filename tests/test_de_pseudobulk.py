"""Pseudobulk construction of ``bin/annot/ant-de-pseudobulk`` (GitLab #28).

Covers exact summing (float32 sums lost counts above 2**24), refusal of non-integer counts, refusal of a group or
covariate that varies within a pseudobulk sample, and numeric covariates staying numeric.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
from pathlib import Path

import anndata as ad
import numpy as np
import pandas as pd
import pytest
import scipy.sparse as sp

SCRIPT = Path(__file__).resolve().parent.parent / 'bin' / 'annot' / 'ant-de-pseudobulk'


def _load():
    loader = importlib.machinery.SourceFileLoader('ant_de_pseudobulk', str(SCRIPT))
    spec = importlib.util.spec_from_loader('ant_de_pseudobulk', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


adp = _load()


def _adata(values: np.ndarray, sparse: bool = True, group=None) -> ad.AnnData:
    n_cells = values.shape[0]
    obs = pd.DataFrame({'donor': [f'D{i // 2}' for i in range(n_cells)],
                        'dx': group if group is not None else ['AD' if (i // 2) % 2 else 'CT' for i in range(n_cells)],
                        'age': [60.0 + 3 * (i // 2) for i in range(n_cells)]},
                       index=[f'c{i}' for i in range(n_cells)])
    matrix = sp.csr_matrix(values) if sparse else values
    return ad.AnnData(X=matrix, obs=obs, var=pd.DataFrame(index=[f'G{j}' for j in range(values.shape[1])]))


@pytest.mark.parametrize('sparse', [True, False])
def test_sums_are_exact_above_float32_precision(sparse):
    values = np.ones((4, 2), dtype=np.float32)
    values[0, 0] = 16_777_216.0          # 2**24, exact in float32
    values[1, 0] = 13_221_001.0          # exact in float32 (below 2**24)
    counts, _, _ = adp.build_pseudobulk(_adata(values, sparse), ['donor'], 'dx', [], 'X', 1, 0)
    # The sum 29,998,217 is odd and above 2**24, so a float32 sum cannot hold it; float64 sums are exact.
    assert int(np.float32(29_998_217)) != 29_998_217
    assert counts.loc['D0', 'G0'] == 29_998_217
    assert counts.dtypes.unique().tolist() == [np.dtype('int64')]


def test_non_integer_counts_are_refused():
    values = np.full((4, 2), 0.7, dtype=np.float32)
    with pytest.raises(SystemExit):
        adp.build_pseudobulk(_adata(values), ['donor'], 'dx', [], 'X', 1, 0)


def test_group_varying_within_a_sample_is_refused():
    values = np.ones((4, 2), dtype=np.float32)
    with pytest.raises(SystemExit):
        adp.build_pseudobulk(_adata(values, group=['AD', 'CT', 'CT', 'CT']), ['donor'], 'dx', [], 'X', 1, 0)


def test_numeric_covariate_stays_numeric():
    values = np.ones((8, 2), dtype=np.float32)
    _, meta, _ = adp.build_pseudobulk(_adata(values), ['donor'], 'dx', ['age'], 'X', 1, 0)
    assert meta['age'].tolist() == [60.0, 63.0, 66.0, 69.0]
    assert adp.numeric_covariates(meta, ['age']) == ['age']
    meta['sex'] = ['f', 'm', 'f', 'm']
    meta['flag'] = [True, False, True, False]
    assert adp.numeric_covariates(meta, ['age', 'sex', 'flag']) == ['age']

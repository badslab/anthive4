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


def _sample_meta() -> pd.DataFrame:
    return pd.DataFrame({'sex': ['f', 'm', 'f', 'm'],
                         'flag': [True, False, True, False],
                         'pmi': [4.5, 6.0, 7.25, 3.0],
                         'batch': [1, 2, 1, 2],
                         'age': [60.0, 63.0, 66.0, 69.0]},
                        index=['D0', 'D1', 'D2', 'D3'])


def test_covariate_types_follow_the_values():
    types = adp.resolve_covariate_types(_sample_meta(), ['sex', 'flag', 'pmi'])
    assert types == {'sex': 'factor', 'flag': 'factor', 'pmi': 'continuous'}


@pytest.mark.parametrize('column', ['batch', 'age'])
def test_whole_number_covariate_must_be_declared(column, capsys):
    """An integer-coded batch used to become one linear term without a word (GitLab #28)."""
    with pytest.raises(SystemExit):
        adp.resolve_covariate_types(_sample_meta(), ['sex', column])
    message = capsys.readouterr().err
    assert '--factor-covariates' in message and column in message


def test_declared_whole_number_covariates():
    types = adp.resolve_covariate_types(_sample_meta(), ['batch', 'age', 'sex'],
                                        factor_covariates=['batch'], continuous_covariates=['age'])
    assert types == {'batch': 'factor', 'age': 'continuous', 'sex': 'factor'}


@pytest.mark.parametrize('factor, continuous', [(['nope'], []), (['batch'], ['batch']), ([], ['sex'])])
def test_bad_covariate_declarations_are_refused(factor, continuous):
    with pytest.raises(SystemExit):
        adp.resolve_covariate_types(_sample_meta(), ['batch', 'sex'], factor, continuous)


def test_missing_continuous_value_is_refused():
    meta = _sample_meta()
    meta.loc['D2', 'pmi'] = np.nan
    with pytest.raises(SystemExit):
        adp.resolve_covariate_types(meta, ['pmi'])


@pytest.mark.parametrize('kind, n_batch_columns', [('factor', 2), ('continuous', 1)])
def test_pydeseq2_design_follows_the_declared_type(kind, n_batch_columns, monkeypatch):
    """A three-level batch is two indicator columns as a factor and one slope as a continuous term."""
    pytest.importorskip('pydeseq2')
    from pydeseq2 import dds as dds_module
    captured = {}
    original_init = dds_module.DeseqDataSet.__init__

    def spy_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        captured['columns'] = list(self.obsm['design_matrix'].columns)

    monkeypatch.setattr(dds_module.DeseqDataSet, '__init__', spy_init)
    rng = np.random.default_rng(28)
    samples = [f'S{i}' for i in range(12)]
    counts = pd.DataFrame(rng.poisson(50, size=(12, 30)), index=samples, columns=[f'G{j}' for j in range(30)])
    meta = pd.DataFrame({'dx': ['AD', 'CT'] * 6, 'batch': [1, 1, 2, 2, 3, 3] * 2}, index=samples)
    results, contrasts, reference = adp.run_deseq2(counts, meta, 'dx', {'batch': kind}, 'CT', 1)
    batch_columns = [c for c in captured['columns'] if c.startswith('covariate_1')]
    assert len(batch_columns) == n_batch_columns
    assert contrasts == ['AD'] and reference == 'CT'
    assert len(results) == 30 and results['pvalue'].notna().all()

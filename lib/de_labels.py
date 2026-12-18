"""How stored (author or custom) DE studies are labelled, one definition for the web UI and ant-mcp
(GitLab #95): the analysis level of a study from its method name, and the model terms a biologist
cannot use directly.
"""

from __future__ import annotations

import re
from typing import Any

PSEUDOBULK_LEVEL = 'donor or sample (pseudobulk)'
CELL_LEVEL = 'cell'

_PSEUDOBULK_PREFIXES = ('deseq2', 'edger', 'limma', 'dream')
_CELL_LEVEL_METHODS = ('glmm', 'lmem', 'wilcoxon', 'mast', 't-test', 'ttest', 'logreg', 'seurat', 'scanpy')

# Model terms a biologist cannot use directly: batches, interactions, per line or per sample terms.
DE_TECHNICAL_TERM = re.compile(r'(batch|interaction|intplus|patient|relevel|sample|mouse_id|donor_id|(^|_)line(_|$)|:)',
                               re.I)


def de_method_level(method: Any) -> str:
    """Analysis level of a stored DE study from its method name.

    Returns:
        ``PSEUDOBULK_LEVEL`` for a pseudobulk-style method (the name contains 'pseudobulk' or starts with
        deseq2, edger, limma or dream), ``CELL_LEVEL`` for a cell-level model, '' when the name does not tell.
    """
    text = str(method or '').lower()
    if 'pseudobulk' in text or text.startswith(_PSEUDOBULK_PREFIXES):
        return PSEUDOBULK_LEVEL
    if text in _CELL_LEVEL_METHODS:
        return CELL_LEVEL
    return ''

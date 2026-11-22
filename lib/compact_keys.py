"""compact_keys: row lookup by a tuple of strings without a Python dict of tuples.

The gene indexes (``gene_stats_index``, ``gene_variance_index``) hold about 1.5 million rows. A
``{(dataset, gene): row}`` dict costs about 1 KB per row; this keeps one categorical code per column,
combines the codes into one int64 key, and finds a row by binary search over the sorted keys
(GitLab #110). For a key that occurs more than once the last row wins, as a dict comprehension does.
"""
from __future__ import annotations

from typing import Optional, Sequence, Tuple

import numpy as np
import pandas as pd


class CodedKeys:
    """Sorted int64 keys built from several string columns, mapped to row numbers."""

    __slots__ = ('_categories', '_radix', '_keys', '_rows')

    def __init__(self, columns: Sequence[Sequence[str]]) -> None:
        """Build from equally long columns of strings (row ``i`` has key ``(columns[0][i], columns[1][i], ...)``)."""
        categoricals = [pd.Categorical(np.asarray(column, dtype=object)) for column in columns]
        self._categories: Tuple[pd.Index, ...] = tuple(categorical.categories for categorical in categoricals)
        self._radix = tuple(max(1, len(categories)) for categories in self._categories)
        keys = np.zeros(len(categoricals[0]) if categoricals else 0, dtype=np.int64)
        for categorical, radix in zip(categoricals, self._radix):
            keys = keys * radix + categorical.codes.astype(np.int64)
        order = np.argsort(keys, kind='stable')
        self._keys = keys[order]
        self._rows = order.astype(np.int64)

    def get(self, key: Sequence[str]) -> Optional[int]:
        """Row number of ``key`` (the last such row), else None."""
        combined = 0
        for value, categories, radix in zip(key, self._categories, self._radix):
            try:
                code = categories.get_loc(value)
            except KeyError:
                return None
            if not isinstance(code, (int, np.integer)):
                return None
            combined = combined * radix + int(code)
        position = int(np.searchsorted(self._keys, combined, side='right')) - 1
        if position < 0 or self._keys[position] != combined:
            return None
        return int(self._rows[position])

    def __len__(self) -> int:
        return int(len(self._keys))

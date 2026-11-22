"""One definition of how a configured value matches a stored obs value.

The ``api:`` section of a dataset ``.md`` names author values in
``obs_value_rename``, ``obs_value_hidden`` and the ``map`` of an
``obs_derive``. Three places have to agree on which stored values those
keys hit: the served views (``anthive_db.build_obs_view_sql``), the facet
description (``facet_mapping.translate``) and the lint
(``facet_lint.lint_api_data``). They all use this module (GitLab #19, #20).

The rule follows the column's storage type:

* text column (``__obscat``, VARCHAR): the stored text equals ``str(key)``
  exactly. ``'3.0'`` does not match the key ``3``, and ``'3'`` does not
  match the key ``3.0``.
* numerical column (``__obsnum``, DOUBLE): the stored number equals the
  key read as a finite number (``3``, ``3.0`` and ``'3'`` all match 3.0).
  A key that is not a number (``'NA'``, ``true``) matches nothing and is
  left out of the SQL; it used to raise a ConversionException on every
  query of the view. A rename to a value that is not a number is left out
  too (the column stays numerical); renaming to null hides the value.

Python callers see stored values as DuckDB returns them: ``str`` for a
text column, ``int`` / ``float`` for a numerical one.
"""
from __future__ import annotations

import math
from typing import Any, Iterable, List, Mapping, Optional, Tuple


def text_key(key: Any) -> str:
    """The text a configured key matches in a text column."""
    return str(key)


def numeric_key(key: Any) -> Optional[float]:
    """The number a configured key matches in a numerical column, or None.

    Booleans, NaN, infinities and text that does not read as a number give None.
    """
    if key is None or isinstance(key, bool):
        return None
    if isinstance(key, (int, float)):
        number = float(key)
    else:
        try:
            number = float(str(key).strip())
        except (TypeError, ValueError):
            return None
    return number if math.isfinite(number) else None


def is_text_value(stored: Any) -> bool:
    """True when a stored value comes from a text column."""
    return isinstance(stored, str)


def value_matches(stored: Any, key: Any) -> bool:
    """Whether ``key`` from the ``.md`` matches the stored value ``stored``."""
    if stored is None:
        return False
    if is_text_value(stored):
        return stored == text_key(key)
    if isinstance(stored, bool):
        return False
    try:
        stored_number = float(stored)
    except (TypeError, ValueError):
        return False
    number = numeric_key(key)
    return number is not None and stored_number == number


def usable_rename(new_value: Any, numeric: bool) -> bool:
    """Whether a rename target can be served in a column of this type."""
    return not numeric or new_value is None or numeric_key(new_value) is not None


def ignored_keys(keys: Iterable[Any]) -> List[Any]:
    """Keys a numerical column can never match (left out of the view)."""
    return [key for key in keys if numeric_key(key) is None]


# ── SQL ────────────────────────────────────────────────────────────────────

def sql_text(value: Any) -> str:
    """A SQL string literal."""
    return "'" + str(value).replace("'", "''") + "'"


def sql_number(number: float) -> str:
    """A SQL DOUBLE literal for a finite float."""
    return f'CAST({float(number)!r} AS DOUBLE)'


def sql_key(key: Any, numeric: bool) -> Optional[str]:
    """The literal a key compares against, or None when it can never match."""
    if not numeric:
        return sql_text(text_key(key))
    number = numeric_key(key)
    return None if number is None else sql_number(number)


def sql_in_condition(column_sql: str, keys: Iterable[Any], numeric: bool) -> Optional[str]:
    """``column IN (...)`` over the usable keys, or None when no key is usable."""
    literals = [literal for literal in (sql_key(key, numeric) for key in keys) if literal is not None]
    if not literals:
        return None
    return f'{column_sql} IN ({", ".join(dict.fromkeys(literals))})'


def apply_value_ops(stored: Any, hidden: Iterable[Any], rename: Mapping[Any, Any]) -> Tuple[Any, str]:
    """The published value of ``stored`` under ``obs_value_hidden`` / ``obs_value_rename``.

    Returns ``(value, rule)`` with rule ``hidden``, ``mapped`` or
    ``passthrough``, exactly as the view's CASE (hidden first, then the
    renames in ``.md`` order, first match wins).
    """
    if stored is None:
        return None, 'passthrough'
    numeric = not is_text_value(stored)
    if any(value_matches(stored, key) for key in hidden):
        return None, 'hidden'
    for old_value, new_value in rename.items():
        if not usable_rename(new_value, numeric):
            continue
        if value_matches(stored, old_value):
            if new_value is None:
                return None, 'hidden'
            return (numeric_key(new_value) if numeric else text_key(new_value)), 'mapped'
    return stored, 'passthrough'

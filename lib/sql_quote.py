"""SQL string literals for DuckDB, one definition (GitLab #95).

Every place that puts a Python value into SQL text as a string literal uses
``sql_str``: ant-serve's connection setup, the analytics sandbox, the obs view
SQL of ``anthive_db`` and ``obs_derive_forms``, and the gene stats tools.
Identifiers are a different thing (``anthive_db.safe_ident``).
"""

from __future__ import annotations

from typing import Any


def sql_str(value: Any) -> str:
    """Single-quoted SQL string literal of ``str(value)`` with embedded quotes doubled.

    >>> sql_str("it's")
    "'it''s'"
    """
    return "'" + str(value).replace("'", "''") + "'"

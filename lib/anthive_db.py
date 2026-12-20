"""
Database access layer for Anthive DuckDB files

Provides a clean interface to query DuckDB databases created by ant-convert
"""

import copy
import hashlib
import json
import logging
import math
import re
import collections
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Dict, Any, Optional, Sequence, Tuple, Literal
import duckdb
import numpy as np
import pandas as pd

try:
    from obs_derive_forms import FORM_JOIN, FORM_TEMPLATE, derive_form, derive_sql as derive_form_sql
except ImportError:  # imported as lib.anthive_db
    from lib.obs_derive_forms import (FORM_JOIN, FORM_TEMPLATE, derive_form,  # type: ignore[no-redef]
                                      derive_sql as derive_form_sql)
try:
    from sql_quote import sql_str
except ImportError:  # imported as lib.anthive_db
    from lib.sql_quote import sql_str  # type: ignore[no-redef]
try:
    import value_match
except ImportError:  # imported as lib.anthive_db
    from lib import value_match  # type: ignore[no-redef]


# DuckDB identifiers we interpolate via f-strings have to be validated and
# quoted. The allowed character set covers every obs / var / layer column we
# have actually seen in the h5adstore (parentheses, spaces, hyphens, dots,
# colons — see e.g. "Antigen-presenting response (HLA)_microtype"), while
# excluding quote characters and any statement-terminator chars.
#
# Note that quoting is what makes this safe — DuckDB treats `"FOO BAR"` as
# one identifier name, never as SQL keywords. The regex just keeps quote
# characters out so the quote/escape can't be tricked.
_SAFE_IDENT_RE = re.compile(r'^[A-Za-z0-9_:.\-(), ]+$')


def safe_ident(name: str) -> str:
    """Return a double-quoted SQL identifier, validated against a strict regex.

    Raises ValueError if `name` contains any character outside the allowed
    set. Use at every f-string interpolation site that places `name` in
    identifier position — never bypass.
    """
    if not isinstance(name, str) or not _SAFE_IDENT_RE.fullmatch(name):
        raise ValueError(f"Unsafe SQL identifier: {name!r}")
    return '"' + name.replace('"', '""') + '"'


def _q(name: str) -> str:
    """Permissive double-quote ident wrap for TRUSTED identifiers (names
    that come from information_schema or the caller has already validated
    against the duckdb schema). Legacy stored col names include ``#`` /
    spaces / ``.`` / etc. — ``safe_ident``'s strict regex refuses them,
    which is right for user-supplied strings but wrong when the string
    IS the stored name. Never use with user-supplied strings — those go
    through ``safe_ident``."""
    return '"' + str(name).replace('"', '""') + '"'


#: Facets computed centrally from another facet when a dataset's ``.md``
#: does not declare them (decision L2, 2026-10-04). The rules are documented
#: in ``doc/DESIGN_canonical_columns.md`` and mirrored in
#: ``facet_mapping.COMPUTED_FACETS`` and ``facet_lint.braak_group_of``.
COMPUTED_FACETS: Dict[str, str] = {
    'ant_braak_group': 'ant_braak',
    'ant_apoe4_carrier': 'ant_apoe',
}


def _computed_facet_sql(target: str, source_expr: str) -> str:
    """SQL for a centrally computed facet over the published source facet.

    * ``ant_braak_group``: Braak 0 to 2 ``low``, 3 to 4 ``medium``, 5 to 6
      ``high``; anything else (NULL, text, 7, 2.5) is NULL.
    * ``ant_apoe4_carrier``: an ``ant_apoe`` value of the shared form
      ``E<a>/E<b>`` (a, b in 2, 3, 4) is ``E4+`` when it holds an E4 allele
      and ``E4-`` otherwise; any other value (a single allele, author codes
      the dataset did not rewrite) is NULL.
    """
    if target == 'ant_braak_group':
        stage = f'TRY_CAST({source_expr} AS DOUBLE)'
        return (f"CASE WHEN {stage} IN (0, 1, 2) THEN 'low' "
                f"WHEN {stage} IN (3, 4) THEN 'medium' "
                f"WHEN {stage} IN (5, 6) THEN 'high' ELSE NULL END")
    if target == 'ant_apoe4_carrier':
        text = f'CAST({source_expr} AS VARCHAR)'
        return (f"CASE WHEN regexp_full_match({text}, 'E[234]/E[234]') "
                f"THEN (CASE WHEN contains({text}, 'E4') THEN 'E4+' ELSE 'E4-' END) "
                f"ELSE NULL END")
    raise ValueError(f'no central rule for {target}')


class ObsViewClashError(ValueError):
    """Two columns of an obs view would get the same public name."""


class LayerUnavailableError(Exception):
    """An expression query asked for a layer the dataset does not have.

    Not a ValueError on purpose: several callers turn ValueError into their own
    message or swallow it. ant-serve finds this exception behind any
    HTTPException it caused and answers with ``status_code`` and ``error``.
    """

    status_code = 400
    error = 'unknown_layer'


class NoExpressionLayersError(LayerUnavailableError):
    """The dataset was converted without any expression layer (empty ``layers_include``)."""

    status_code = 409
    error = 'no_expression_layers'


def public_name_clashes(names: Sequence[str]) -> List[str]:
    """Public names that occur more than once, compared case-insensitively."""
    seen: Dict[str, int] = {}
    for name in names:
        seen[str(name).lower()] = seen.get(str(name).lower(), 0) + 1
    return sorted({str(name) for name in names if seen[str(name).lower()] > 1})


def build_obs_view_sql(
    view_name: str,
    underscore_table: str,
    columns: List[str],
    api_config: Optional[Dict[str, Any]] = None,
    sibling_underscore_table: Optional[str] = None,
    sibling_columns: Optional[List[str]] = None,
    db_label: Optional[str] = None,
    group_id: Optional[str] = None,
    store_root: Optional[Path] = None,
    on_clash: Any = 'warn',
) -> str:
    """Return the ``CREATE VIEW`` SQL for the obscat/obsnum view.

    Two projections with the same public name (case-insensitive, as DuckDB
    compares names), for example a stored ``ant_cell_type`` next to an
    ``obs_rename`` to ``ant_cell_type``, used to be served silently as
    ``ant_cell_type`` and ``ant_cell_type_1`` (GitLab #23). ``on_clash``
    decides: ``raise`` refuses with :class:`ObsViewClashError`; a
    collection of column names refuses only a clash one of those names is
    part of (the AnnotationWriter passes the columns it is adding, so the
    write rolls back while an older clash does not block every write);
    ``warn`` logs the clash and keeps DuckDB's suffix (callers that DROP the
    view before building the new one must not fail half way).

    Applies the ``api_config`` rename+hide+derive to the column projection
    so the resulting view exposes only public names — internal renamed
    names are unreachable from any consumer that reads the view.
    ``cell_id`` is dropped (it's the join key, not a public col);
    ``cell_name`` is added.

    ``obs_derive`` publishes new columns via a value-map CASE expression,
    or through the template or join form (``lib/obs_derive_forms.py``:
    ``{source, template}`` renders ``{group_id}`` / ``{value}``; ``{source,
    join, cohort, fallback_template}`` looks the value up in a crosswalk
    table in the store root, embedded in the view as a ``VALUES`` list so
    the view needs no file at query time). A derivation whose ``dtype``
    matches this view is emitted here (template and join are categorical).
    If the derivation's ``source`` column lives in the sibling __obs*
    table (obsnum-sourced obscat derivation, or vice versa), pass the
    sibling table + column list so we can JOIN it in. A derivation whose
    source exists in neither table is dropped with a logged warning (it
    used to be dropped silently; the audit found 28 files that lost data
    that way). Pass both tables to avoid false warnings.

    ``ant_braak_group`` and ``ant_apoe4_carrier`` are computed centrally
    from the published ``ant_braak`` / ``ant_apoe`` (``COMPUTED_FACETS``,
    ``_computed_facet_sql``) when the ``.md`` declares neither the facet
    itself nor a stored column of that name. They land in the obscat view.

    The one-release alias column ``ant_apoe_carrier`` (= ``ant_apoe4_carrier``)
    is no longer created (API 2.45.0); views built earlier keep it until they
    are rebuilt, and the facet listings hide it.

    Shared by ant-convert (initial view build) and AnnotationWriter
    (view rebuild after ALTER TABLE ADD COLUMN).

    Args:
        db_label: Dataset name used in the warning log lines.
        group_id: The dataset's group id, for ``{group_id}`` in templates.
            A template that needs it is left out (with a warning) when None.
        store_root: Folder that join tables resolve against; default the
            configured store root (``config.get_store_file``).
    """
    log = logging.getLogger(__name__)
    api = api_config or {}
    rename = api.get('obs_rename', {}) or {}
    hidden = set(api.get('obs_hidden', []) or [])
    value_rename = api.get('obs_value_rename', {}) or {}
    value_hidden = api.get('obs_value_hidden', {}) or {}
    derive_all = api.get('obs_derive', {}) or {}
    constant_all = api.get('obs_constant', {}) or {}

    # Match this view's dtype to the derivations that target it.
    view_dtype = 'categorical' if view_name.endswith('obscat') else 'numerical'
    own_cols = set(columns)
    sibling_cols = set(sibling_columns or [])
    has_sibling = bool(sibling_underscore_table)

    def _is_numeric_alias(table_alias: str) -> bool:
        """A column under this alias sits in __obsnum (own table of the
        obsnum view, sibling of the obscat view)."""
        return (table_alias == 'o') == (view_dtype == 'numerical')

    def _form_expr(spec: Dict[str, Any], table_alias: str) -> Tuple[Optional[str], Optional[str]]:
        """Template / join derive SQL over ``<alias>.<source>``."""
        return derive_form_sql(spec, f"{table_alias}.{_q(spec['source'])}", _is_numeric_alias(table_alias),
                               group_id, store_root)

    active_derive = {}
    join_sibling = False
    for new_col, spec in derive_all.items():
        form = derive_form(spec)
        spec_dtype = spec.get('dtype') or ('categorical' if form in (FORM_TEMPLATE, FORM_JOIN) else None)
        if spec_dtype != view_dtype:
            continue
        source = spec.get('source')
        if source in own_cols:
            spec = {**spec, '_source_table': 'o'}     # this view's alias
        elif source in sibling_cols and has_sibling:
            spec = {**spec, '_source_table': 's'}     # sibling alias
        else:
            # Source column not found: the derived column is not published.
            # Loud, because a typo or a renamed author column otherwise
            # turns a whole facet into nothing without anyone noticing.
            where = 'this table' if not has_sibling else 'either obs table'
            log.warning(
                "obs_derive %s%s: source column %r is not in %s; %s is not published",
                new_col, f' ({db_label})' if db_label else '', source, where, new_col)
            continue
        if form in (FORM_TEMPLATE, FORM_JOIN):
            expression, problem = _form_expr(spec, spec['_source_table'])
            if expression is None:
                log.warning("obs_derive %s%s (%s form): %s; %s is not published",
                            new_col, f' ({db_label})' if db_label else '', form, problem, new_col)
                continue
            spec = {**spec, '_expression': expression}
        if spec['_source_table'] == 's':
            join_sibling = True
        active_derive[new_col] = spec

    # Legacy stored col names include spaces / '#' / '.' etc. — see _q()
    # module-level docstring for the permissive-quote rationale. Public
    # rename targets still go through safe_ident (strict) so a malicious
    # .md can't inject SQL via a crafted alias.
    def _value_expr(col: str, table_alias: str) -> str:
        """The published value of stored column ``col``: value-level
        rename+hide via a CASE expression when the col is configured in
        ``obs_value_rename`` / ``obs_value_hidden``. Ordering inside the
        CASE: hidden values → NULL FIRST, then rename branches, else
        passthrough. That way a value that's both hidden and renamed stays
        NULL (hide wins).

        Keys match by the column's type (``value_match``): text exactly in
        __obscat, numbers in __obsnum, where a key or a rename target that
        is not a number is left out instead of failing every query of the
        view (GitLab #19)."""
        col_sql = f'{table_alias}.{_q(col)}'
        vhide = list(value_hidden.get(col, []) or [])
        vren = dict(value_rename.get(col, {}) or {})
        if not vhide and not vren:
            return col_sql
        numeric = _is_numeric_alias(table_alias)
        branches = []
        hide_condition = value_match.sql_in_condition(col_sql, vhide, numeric)
        if hide_condition is not None:
            branches.append(f'WHEN {hide_condition} THEN NULL')
        for old_val, new_val in vren.items():
            key_sql = value_match.sql_key(old_val, numeric)
            if key_sql is None or not value_match.usable_rename(new_val, numeric):
                continue
            if new_val is None:
                new_sql = 'NULL'
            elif numeric:
                new_sql = value_match.sql_number(value_match.numeric_key(new_val))
            else:
                new_sql = sql_str(new_val)
            branches.append(f'WHEN {col_sql} = {key_sql} THEN {new_sql}')
        if not branches:
            return col_sql
        return f'CASE {" ".join(branches)} ELSE {col_sql} END'

    def _projection_for(col: str) -> str:
        """Build the SELECT-list projection for a single stored column."""
        alias = rename.get(col, col)
        # Public rename targets go through the strict safe_ident (defense
        # against SQL injection via a crafted .md). The default alias
        # (=stored col name from information_schema) is trusted and can
        # contain legacy characters like '#' or spaces — quote permissively.
        alias_sql = safe_ident(alias) if col in rename else _q(alias)
        return f'{_value_expr(col, "o")} AS {alias_sql}'

    def _derive_expr(spec: Dict[str, Any], table_alias: str) -> Optional[str]:
        if '_expression' in spec:
            return spec['_expression']
        if derive_form(spec) in (FORM_TEMPLATE, FORM_JOIN):
            return _form_expr(spec, table_alias)[0]
        col_sql = f"{table_alias}.{_q(spec['source'])}"
        mapping = spec.get('map', {}) or {}
        dtype = spec.get('dtype')

        def _lit(val: Any) -> str:
            if val is None:
                return 'NULL'
            if dtype == 'numerical':
                return f'{float(val)}'
            return "'" + str(val).replace("'", "''") + "'"

        # Keys match by the source column's type (value_match); a key a
        # numerical source can never hold is left out (GitLab #19).
        source_numeric = _is_numeric_alias(table_alias)
        branches = []
        for old_val, new_val in mapping.items():
            key_sql = value_match.sql_key(old_val, source_numeric)
            if key_sql is not None:
                branches.append(f"WHEN {col_sql} = {key_sql} THEN {_lit(new_val)}")
        if not branches:
            return _lit(spec.get('default'))
        return f"CASE {' '.join(branches)} ELSE {_lit(spec.get('default'))} END"

    def _published_expr(target: str) -> Optional[Tuple[str, bool]]:
        """SQL for facet ``target`` as published in either view, as
        ``(expression, needs the sibling join)``; None when the dataset does
        not publish it from data this view can reach."""
        for col, alias in rename.items():
            if alias != target or col in hidden:
                continue
            if col in own_cols:
                return _value_expr(col, 'o'), False
            if col in sibling_cols and has_sibling:
                return _value_expr(col, 's'), True
            return None
        spec = derive_all.get(target)
        if isinstance(spec, dict) and spec.get('source'):
            source = spec['source']
            alias = 'o' if source in own_cols else ('s' if source in sibling_cols and has_sibling else None)
            if alias is None:
                return None
            expression = _derive_expr(spec, alias)
            return (expression, alias == 's') if expression is not None else None
        spec = constant_all.get(target)
        if isinstance(spec, dict) and spec.get('value') is not None:
            return sql_str(spec['value']), False
        if target not in hidden:  # a stored column already named ant_x
            if target in own_cols:
                return f'o.{_q(target)}', False
            if target in sibling_cols and has_sibling:
                return f's.{_q(target)}', True
        return None

    projections = ['c.cell_name']
    projected_names = ['cell_name']
    for col in columns:
        if col == 'cell_id':
            continue
        if col in hidden:
            continue
        projections.append(_projection_for(col))
        projected_names.append(rename.get(col, col))

    # obs_constant projections — one literal per active constant column.
    # No source col, no CASE, just SELECT '<value>' AS <alias>. Used to
    # broadcast a dataset-level annotation (typically a mus.cell_type
    # scalar) into a per-cell facet-visible column.
    for new_col, spec in constant_all.items():
        if spec.get('dtype') != view_dtype:
            continue
        raw_value = spec.get('value')
        if view_dtype == 'numerical':
            value_sql = 'NULL' if raw_value is None else f'{float(raw_value)}'
        else:
            value_sql = 'NULL' if raw_value is None else sql_str(str(raw_value))
        projections.append(f"{value_sql} AS {safe_ident(new_col)}")
        projected_names.append(new_col)

    # obs_derive projections — one CASE expression per active derivation.
    # The alias is validated by safe_ident (strict) since it's a
    # user-supplied string that lands in the public schema.
    for new_col, spec in active_derive.items():
        projections.append(f"{_derive_expr(spec, spec['_source_table'])} AS {safe_ident(new_col)}")
        projected_names.append(new_col)

    # Centrally computed facets (obscat only), unless the dataset declares
    # them or stores a column of that name.
    if view_dtype == 'categorical':
        declared = (set(rename.values()) | set(derive_all) | set(constant_all)
                    | own_cols | sibling_cols)
        for target, source_facet in COMPUTED_FACETS.items():
            if target in declared:
                continue
            published = _published_expr(source_facet)
            if published is None:
                continue
            expression, needs_sibling = published
            join_sibling = join_sibling or needs_sibling
            projections.append(f"{_computed_facet_sql(target, expression)} AS {safe_ident(target)}")
            projected_names.append(target)

    clashes = public_name_clashes(projected_names)
    if clashes:
        message = (f"{view_name}{f' ({db_label})' if db_label else ''}: public column name(s) "
                   f"{', '.join(clashes)} come from more than one source (stored column, obs_rename, "
                   f"obs_derive, obs_constant or a computed facet); fix the .md api: section or drop the "
                   f"stored column")
        if isinstance(on_clash, str):
            refuse = on_clash == 'raise'
        else:   # names being written now: refuse only a clash one of them causes
            new_names = {str(name).lower() for name in on_clash}
            refuse = any(name.lower() in new_names for name in clashes)
        if refuse:
            raise ObsViewClashError(message)
        log.warning("%s; DuckDB serves the second one with a _1 suffix", message)

    join_sql = f"JOIN __cells c ON o.cell_id = c.cell_id"
    if join_sibling and sibling_underscore_table:
        join_sql += (
            f" LEFT JOIN {_q(sibling_underscore_table)} s "
            f"ON o.cell_id = s.cell_id"
        )
    select_sql = f"SELECT {', '.join(projections)} FROM {_q(underscore_table)} o {join_sql}"
    return f"CREATE VIEW {safe_ident(view_name)} AS {select_sql}"


# Process-wide obs_summary memo. Keyed on the file signatures of the duckdb,
# its WAL and the scores sidecar, so any write (ALTER TABLE, view refresh,
# re-ingest, new scores) produces a new key and the stale entry ages out.
_OBS_SUMMARY_MEMO: "OrderedDict[tuple, Dict[str, Dict[str, Any]]]" = OrderedDict()
_OBS_SUMMARY_MEMO_MAX_ENTRIES = 256
#: Categorical columns whose HyperLogLog estimate is at most this are recounted exactly.
_OBS_SUMMARY_EXACT_UNIQUE_LIMIT = 5000
_OBS_SUMMARY_MEMO_LOCK = threading.Lock()

_NUMERIC_TYPE_PREFIXES = (
    'TINYINT', 'SMALLINT', 'INTEGER', 'BIGINT', 'HUGEINT',
    'UTINYINT', 'USMALLINT', 'UINTEGER', 'UBIGINT', 'UHUGEINT',
    'FLOAT', 'DOUBLE', 'REAL', 'DECIMAL', 'NUMERIC',
)

_OBS_SUMMARY_QUANTILES = (0.05, 0.25, 0.5, 0.75, 0.95)


# Layer keys that may appear in a sidecar filename. Anything else (path
# separators, '..', quotes) never reaches a filesystem path or SQL literal.
_LAYER_KEY_RE = re.compile(r'^[A-Za-z0-9_][A-Za-z0-9_.\-]*$')

LAYER_ORDERS = ('by_gene', 'by_cell')


def layer_sidecar_path(db_location: Any, layer: str,
                       order: str = 'by_gene') -> Optional[str]:
    """Locate a layer's parquet sidecar next to the ``.duckdb`` file itself.

    The persisted ``layer__<name>`` views carry the absolute path of the host
    that wrote them, so a duckdb synced to a host with a different store path
    cannot read through them. Served code resolves the sidecar here instead,
    from the duckdb's own location at query time.

    The returned path is NOT symlink-resolved: it sits in the duckdb's own
    directory (or the directory of its symlink target), which is exactly what
    ant-serve and the analytics sandbox put in ``allowed_directories``.
    Resolving the parquet's own symlink could land outside that set.

    Args:
        db_location: Path to the local ``.duckdb`` file.
        layer: Layer key (e.g. ``'X'``, ``'counts'``).
        order: ``'by_gene'`` (sorted by gene_id) or ``'by_cell'``.

    Returns:
        Absolute path string of the existing sidecar, or None when the layer
        has no sidecar (legacy in-DuckDB ``__layer__`` table) or the layer
        key is not filename-safe.
    """
    if db_location is None or order not in LAYER_ORDERS:
        return None
    if not isinstance(layer, str) or not _LAYER_KEY_RE.fullmatch(layer):
        return None
    import os
    db_str = str(db_location)
    if db_str.startswith('s3://'):
        return None
    abs_db = os.path.abspath(db_str)
    stem = Path(abs_db).stem
    filename = f"{stem}.layer.{layer}.{order}.parquet"
    candidates = [os.path.dirname(abs_db)]
    try:
        real_dir = os.path.dirname(os.path.realpath(abs_db))
        if real_dir not in candidates:
            candidates.append(real_dir)
    except OSError:
        pass
    for directory in candidates:
        sidecar = os.path.join(directory, filename)
        if os.path.exists(sidecar):
            return sidecar
    return None


_VIEW_PARQUET_PATH_RE = re.compile(r"read_parquet\(\s*'((?:[^']|'')+)'")
_VIEW_BODY_RE = re.compile(r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?VIEW\s+.+?\s+AS\s+(.*)$",
                           re.IGNORECASE | re.DOTALL)
_SIDECAR_BASENAME_RE = re.compile(r"^[^/\\'\x00-\x1f]+\.parquet$")
_SIDECAR_NAME_RE = re.compile(r"^.+\.layer\.(.+)\.(by_gene|by_cell)\.parquet$")


def portable_layer_views(conn: duckdb.DuckDBPyConnection, db_location: Any,
                         database_name: Optional[str] = None) -> List[Tuple[str, str, List[str]]]:
    """Build TEMP views that shadow the persisted ``layer__*`` views portably.

    For hand-written SQL (``/query/sql``, the analytics sandbox,
    ``ant-duckdb-check``) that says ``FROM layer__X``.
    Each persisted view's own SQL is reused with every ``read_parquet('<baked
    path>')`` rewritten to the same layer's sidecar next to the attached
    duckdb (``db_location``), named after the duckdb's current stem (the
    baked file name is only a fallback; renamed datasets keep stale names in
    their views). Created as TEMP views on the same connection, they take
    precedence over ``<database_name>.main.layer__*`` for unqualified names,
    so the baked path is never read.

    Views without a parquet path (legacy in-DuckDB layers, or the
    ``layer__X_by_gene`` alias over ``layer__X``) are recreated verbatim so
    their unqualified references bind to the shadowing views. A view whose
    sidecar cannot be found locally is skipped and the persisted view stays
    visible.

    Args:
        conn: Connection with the dataset attached as ``database_name``.
        db_location: Local path or ``s3://`` URL of the attached ``.duckdb``.
        database_name: Catalog the dataset is attached under; None means the
            connection's current database (``db`` after ant-serve's ``USE
            db``, the file stem for a plain ``duckdb.connect(path)``).

    Returns:
        ``(view_name, create_temp_view_sql, sidecar_paths)`` per view, in an
        order safe to execute (parquet-backed views first). ``sidecar_paths``
        must be readable under the connection's file-access settings.
    """
    import os
    if database_name is None:
        database_name = conn.execute("SELECT current_database()").fetchone()[0]
    rows = conn.execute(
        "SELECT view_name, sql FROM duckdb_views() "
        "WHERE database_name = ? AND view_name LIKE 'layer\\_\\_%' ESCAPE '\\' "
        "ORDER BY view_name",
        [database_name],
    ).fetchall()
    db_str = str(db_location)
    is_remote = db_str.startswith('s3://')
    if is_remote:
        directories = [db_str.rsplit('/', 1)[0]]
    else:
        abs_db = os.path.abspath(db_str)
        directories = [os.path.dirname(abs_db)]
        real_dir = os.path.dirname(os.path.realpath(abs_db))
        if real_dir not in directories:
            directories.append(real_dir)

    db_stem = db_str.rsplit('/', 1)[-1]
    if db_stem.endswith('.duckdb'):
        db_stem = db_stem[:-len('.duckdb')]

    def _local_sidecar(baked_path: str) -> Optional[str]:
        basename = baked_path.replace('\\', '/').rsplit('/', 1)[-1]
        if not _SIDECAR_BASENAME_RE.fullmatch(basename):
            return None
        # The canonical name follows the duckdb's CURRENT stem: datasets get
        # renamed after conversion (SerranoPozo2024_* -> Wachter2024_*), and
        # the sidecars are renamed with them while the view keeps the old
        # name. Fall back to the baked file name only if that is absent.
        names = []
        sidecar_match = _SIDECAR_NAME_RE.fullmatch(basename)
        if sidecar_match and _LAYER_KEY_RE.fullmatch(sidecar_match.group(1)):
            names.append(f"{db_stem}.layer.{sidecar_match.group(1)}.{sidecar_match.group(2)}.parquet")
        if basename not in names:
            names.append(basename)
        if is_remote:
            return f"{directories[0]}/{names[0]}"
        for name in names:
            for directory in directories:
                candidate = os.path.join(directory, name)
                if os.path.exists(candidate):
                    return candidate
        return None

    with_parquet: List[Tuple[str, str, List[str]]] = []
    without_parquet: List[Tuple[str, str, List[str]]] = []
    for view_name, view_sql in rows:
        if not isinstance(view_name, str) or not _SAFE_IDENT_RE.fullmatch(view_name):
            continue
        body_match = _VIEW_BODY_RE.match(view_sql or '')
        if body_match is None:
            continue
        body = body_match.group(1).rstrip().rstrip(';')
        sidecars: List[str] = []
        missing = False

        def _rewrite(match: 're.Match[str]') -> str:
            nonlocal missing
            local = _local_sidecar(match.group(1).replace("''", "'"))
            if local is None:
                missing = True
                return match.group(0)
            sidecars.append(local)   # noqa: B023 - called by re.sub within this iteration
            return "read_parquet('" + local.replace("'", "''") + "'"

        body = _VIEW_PARQUET_PATH_RE.sub(_rewrite, body)
        if missing:
            continue
        create_sql = f'CREATE OR REPLACE TEMP VIEW {_q(view_name)} AS {body}'
        (with_parquet if sidecars else without_parquet).append(
            (view_name, create_sql, sidecars))
    return with_parquet + without_parquet


def install_portable_layer_views(conn: duckdb.DuckDBPyConnection, db_location: Any,
                                 database_name: Optional[str] = None) -> List[str]:
    """Create the ``portable_layer_views`` TEMP views on ``conn``.

    Best effort per view: a view that fails to create is logged and left to
    the persisted definition. Returns the names of the views installed.
    """
    import logging
    installed: List[str] = []
    for view_name, create_sql, _paths in portable_layer_views(conn, db_location, database_name):
        try:
            conn.execute(create_sql)
            installed.append(view_name)
        except duckdb.Error as exc:
            logging.getLogger(__name__).warning(
                "portable layer view %s not installed: %s", view_name, exc)
    return installed


def _file_signature(path: Path) -> Optional[Tuple[int, int]]:
    """(mtime_ns, size) of a file, or None when it does not exist."""
    try:
        stat_result = path.stat()
    except OSError:
        return None
    return (stat_result.st_mtime_ns, stat_result.st_size)


def _is_numeric_type(data_type: str) -> bool:
    return str(data_type).upper().startswith(_NUMERIC_TYPE_PREFIXES)


def _numeric_filter_value(field: str, value: Any) -> float:
    """Coerce a filter value for a numerical column, or raise ValueError."""
    if isinstance(value, bool):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ValueError(
            f"Filter value {value!r} for numerical field {field!r} is not a number"
        ) from None


def _categorical_filter_values(values: List[Any]) -> List[str]:
    """Text forms to match for categorical filter values.

    Callers (e.g. /cells) turn "3" into 3.0 before we see it; an integral
    float therefore matches both "3" and "3.0" so the stored label is found
    whichever way it was written.
    """
    text_values: List[str] = []
    for value in values:
        if isinstance(value, float) and value.is_integer():
            candidates = [str(int(value)), str(value)]
        else:
            candidates = [str(value)]
        for candidate in candidates:
            if candidate not in text_values:
                text_values.append(candidate)
    return text_values


def clear_obs_summary_memo() -> None:
    """Drop every memoised obs_summary result (tests, admin rescans)."""
    with _OBS_SUMMARY_MEMO_LOCK:
        _OBS_SUMMARY_MEMO.clear()


def _load_api_config_for(duckdb_path: Path, strict: bool = False) -> Dict[str, Any]:
    """Load the api: section from the sibling .md (same stem as the duckdb).

    Best-effort by default: any error (missing file, YAML issue, validation
    failure) is swallowed and returns the empty-config dict. That is only
    safe for read-only listings. A caller that rebuilds a view must pass
    ``strict=True``: an ``.md`` that exists but cannot be read then raises,
    because a view built from the empty config publishes the ``obs_hidden``
    columns under their raw names and drops every rename and derive
    (GitLab #10). A missing ``.md`` is the empty config either way.
    """
    empty = {'obs_rename': {}, 'obs_hidden': []}
    md_path = Path(duckdb_path).with_suffix('.md')
    try:
        # Local import to avoid a top-level cycle.
        from metadata import parse_md_file, get_api_config  # noqa: PLC0415
        if not md_path.exists():
            return empty
        yaml_dict, _ = parse_md_file(md_path)
        return get_api_config(yaml_dict)
    except Exception:
        if strict:
            raise
        return empty


def _store_root_for(duckdb_path: Path) -> Optional[Path]:
    """The h5adstore root a duckdb belongs to, for join tables of the view.

    The configured store when it holds the duckdb; else the parent of the
    nearest folder (upwards) with an ``index.md``; else None (the configured
    store, ``build_obs_view_sql``'s default).
    """
    path = Path(duckdb_path).resolve()
    try:
        from config import get_data_folder  # noqa: PLC0415
        configured = Path(get_data_folder()).resolve()
        if configured in path.parents:
            return configured
    except Exception:
        pass
    for folder in list(path.parents)[:4]:
        if (folder / 'index.md').is_file():
            return folder.parent
    return None


#: score-column index per sidecar, shared by every AnthiveDB of this process (GitLab #111)
_SCORE_INDEX_CACHE: 'collections.OrderedDict[Tuple[str, int, int], Dict[str, Tuple[str, str, str]]]' = \
    collections.OrderedDict()
_SCORE_INDEX_LOCK = threading.Lock()
_SCORE_INDEX_MAX = 512


class AnthiveDB:
    """Interface to a single Anthive DuckDB database"""

    def __init__(self, db_path: Optional[Path] = None, conn=None, owns_conn: bool = True,
                 db_url: Optional[str] = None):
        """
        Initialize database connection.

        Args:
            db_path: Path to .duckdb file (used when conn is None)
            conn: Existing DuckDB connection to use (skips opening a new one)
            owns_conn: If False, close() will not close the connection (for pooled use)
            db_url: Location of a remote ``s3://`` duckdb, used only to find
                its layer parquet sidecars when ``db_path`` is None.
        """
        self.db_path = db_path
        self.db_url = db_url
        # (layer, order) -> sidecar location or None; per-instance, and pooled
        # AnthiveDB objects live for one request, so this never goes stale.
        self._layer_parquet_cache: Dict[Tuple[str, str], Optional[str]] = {}
        self._known_layers: Optional[List[str]] = None
        self.conn: Optional[duckdb.DuckDBPyConnection] = conn
        self._owns_conn = owns_conn
        # Loaded lazily on demand — currently only used when _refresh_view is
        # called from an r/w path (via AnnotationWriter). Read-only AnthiveDB
        # never rebuilds views, so this stays at the default empty config.
        self.api_config: Dict[str, Any] = {'obs_rename': {}, 'obs_hidden': []}

    def __enter__(self):
        """Context manager entry"""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit"""
        self.close()

    def connect(self) -> duckdb.DuckDBPyConnection:
        """Open database connection"""
        if self.conn is None:
            self.conn = duckdb.connect(str(self.db_path), read_only=True)
        return self.conn

    @property
    def _conn(self) -> duckdb.DuckDBPyConnection:
        """Return open connection, connecting lazily if needed."""
        return self.connect()

    def close(self):
        """Close database connection"""
        if self.conn and self._owns_conn:
            self._conn.close()
            self.conn = None
            # TEMP tables of score_module(cell_ids=...) die with the connection
            self.__dict__.pop('_subset_tables', None)
            self.__dict__.pop('_module_scoring_subsets', None)

    def get_info(self) -> Dict[str, Any]:
        """
        Get database information

        Returns:
            Dictionary with database metadata
        """

        # Get cell and gene counts
        n_cells = (self._conn.execute("SELECT COUNT(*) FROM __cells").fetchone() or (0,))[0]
        n_genes = (self._conn.execute("SELECT COUNT(*) FROM __genes").fetchone() or (0,))[0]

        # Get available layers
        layers = self._get_layers()

        # Get available embeddings
        embeddings = self._get_embeddings()

        # Get metadata fields
        numerical_fields = self._get_numerical_fields()
        categorical_fields = self._get_categorical_fields()

        return {
            'n_cells': n_cells,
            'n_genes': n_genes,
            'layers': layers,
            'embeddings': embeddings,
            'metadata_fields': {
                'numerical': numerical_fields,
                'categorical': categorical_fields
            }
        }

    def _get_layers(self) -> List[str]:
        """Get list of available layers"""

        # Get all views that match pattern layer__*
        result = self._conn.execute("""
            SELECT table_name
            FROM information_schema.tables
            WHERE table_type = 'VIEW'
            AND table_name LIKE 'layer__%'
        """).fetchall()

        layers = [row[0].replace('layer__', '') for row in result]
        return sorted(layers)

    def _get_embeddings(self) -> List[str]:
        """Get list of available embeddings"""

        # Get all views that match pattern obsm__*
        result = self._conn.execute("""
            SELECT table_name
            FROM information_schema.tables
            WHERE table_type = 'VIEW'
            AND table_name LIKE 'obsm__%'
        """).fetchall()

        embeddings = [row[0].replace('obsm__', '') for row in result]
        return sorted(embeddings)

    # -------- score sidecar (external <basename>.scores.parquet) --------
    #
    # The sidecar holds long-format per-cell module scores that used to be
    # ALTER-TABLE'd into __obsnum. See lib/scores_parquet.py and
    # bin/annot/ant-score-ext / ant-starcat-ext for the write path.
    #
    # From ant-serve's perspective the sidecar is transparent: score rows
    # appear as virtual obsnum columns with names built by _score_col_name
    # (matching the legacy `Sierksma2025::WGCNA::<mod>` /
    # `starcat__MICROGLIA_V1__<prog>` convention). Cache invalidation
    # piggybacks on the sidecar's mtime.

    @staticmethod
    def _score_col_name(source: str, catalog: str, module: str) -> str:
        """Virtual obs-column name for a (source, catalog, module) triple."""
        if source == 'geneset':
            return f"{catalog.replace('/', '::')}::{module}"
        if source == 'starcat':
            return f"starcat__{catalog}__{module}"
        return f"{source}__{catalog}__{module}"

    def _scores_sidecar_path(self) -> Optional[Path]:
        """Return the sibling `.scores.parquet` if it exists, else None."""
        if self.db_path is None:
            return None
        p = Path(self.db_path)
        if not p.name.endswith('.duckdb'):
            return None
        sc = p.with_name(p.name[: -len('.duckdb')] + '.scores.parquet')
        return sc if sc.exists() else None

    def _load_score_index(self) -> Dict[str, Tuple[str, str, str]]:
        """Return {virtual_col_name: (source, catalog, module)}.

        Cached per process (GitLab #111): ant-serve builds a new AnthiveDB per request, so an instance cache
        rescanned the whole sidecar every time. Key = (path, st_mtime_ns, st_size); a rewrite of the sidecar
        changes it. Callers get a copy.
        """
        sidecar = self._scores_sidecar_path()
        if sidecar is None:
            self._score_index_mtime = None
            self._score_index_cache = {}
            return self._score_index_cache

        stat = sidecar.stat()
        key = (str(sidecar), stat.st_mtime_ns, stat.st_size)
        with _SCORE_INDEX_LOCK:
            cached = _SCORE_INDEX_CACHE.get(key)
            if cached is not None:
                _SCORE_INDEX_CACHE.move_to_end(key)
        if cached is not None:
            self._score_index_cache = dict(cached)
            self._score_index_mtime = stat.st_mtime
            return self._score_index_cache

        rows = self._conn.execute(
            "SELECT DISTINCT source, catalog, module FROM read_parquet(?) "
            "ORDER BY source, catalog, module",
            [str(sidecar)]
        ).fetchall()
        index = {
            self._score_col_name(source, catalog, module): (source, catalog, module)
            for source, catalog, module in rows
        }
        with _SCORE_INDEX_LOCK:
            for stale in [other for other in _SCORE_INDEX_CACHE if other[0] == key[0]]:
                del _SCORE_INDEX_CACHE[stale]
            _SCORE_INDEX_CACHE[key] = index
            while len(_SCORE_INDEX_CACHE) > _SCORE_INDEX_MAX:
                _SCORE_INDEX_CACHE.popitem(last=False)
        self._score_index_cache = dict(index)
        self._score_index_mtime = stat.st_mtime
        return self._score_index_cache

    def _get_score_fields(self) -> List[str]:
        """Sorted list of virtual score column names (empty if no sidecar)."""
        return sorted(self._load_score_index().keys())

    def _fetch_score_values(self, virtual_col: str) -> pd.DataFrame:
        """Return a DataFrame [cell_name, <virtual_col>] for one score column.

        Cells with no row in the sidecar for this triple get NaN.
        """
        idx = self._load_score_index()
        if virtual_col not in idx:
            raise KeyError(f"unknown score column: {virtual_col!r}")
        source, catalog, module = idx[virtual_col]
        sidecar = self._scores_sidecar_path()
        # Read only the matching triple's rows, join to __cells for the name.
        df = self._conn.execute(
            """
            SELECT c.cell_name, s.score AS "{col}"
            FROM __cells c
            LEFT JOIN (
                SELECT cell_id, score
                FROM read_parquet(?)
                WHERE source = ? AND catalog = ? AND module = ?
            ) s ON s.cell_id = c.cell_id
            ORDER BY c.cell_id
            """.format(col=virtual_col.replace('"', '""')),
            [str(sidecar), source, catalog, module],
        ).df()
        return df

    def _fetch_score_matrix(self, virtual_cols: List[str]) -> pd.DataFrame:
        """Return a DataFrame [cell_name, *virtual_cols] for many score columns.

        One read of the sidecar for all requested triples, scattered into a
        dense cells x columns array; replaces one parquet scan plus one
        pandas merge per column. Cells without a row get NaN. Rows are in
        __cells.cell_id order.
        """
        idx = self._load_score_index()
        unknown = [col for col in virtual_cols if col not in idx]
        if unknown:
            raise KeyError(f"unknown score column(s): {unknown!r}")
        sidecar = self._scores_sidecar_path()
        cells = self._conn.execute(
            "SELECT cell_id, cell_name FROM __cells ORDER BY cell_id"
        ).fetchnumpy()
        cell_ids = np.asarray(cells['cell_id'], dtype=np.int64)
        matrix = np.full((len(cell_ids), len(virtual_cols)), np.nan, dtype=np.float64)
        if virtual_cols and len(cell_ids):
            triple_values = ', '.join(['(?, ?, ?, ?)'] * len(virtual_cols))
            triple_params: List[Any] = []
            for col_position, col in enumerate(virtual_cols):
                triple_params.extend([col_position, *idx[col]])
            long_scores = self._conn.execute(
                f"""
                SELECT s.cell_id, t.col_position, s.score
                FROM read_parquet(?) s
                JOIN (VALUES {triple_values}) t(col_position, source, catalog, module)
                  ON s.source = t.source AND s.catalog = t.catalog AND s.module = t.module
                WHERE s.score IS NOT NULL
                """,
                [str(sidecar), *triple_params],
            ).fetchnumpy()
            score_cell_ids = np.asarray(long_scores['cell_id'], dtype=np.int64)
            row_positions = np.searchsorted(cell_ids, score_cell_ids)
            in_range = row_positions < len(cell_ids)
            matched = np.zeros(len(score_cell_ids), dtype=bool)
            matched[in_range] = cell_ids[row_positions[in_range]] == score_cell_ids[in_range]
            matrix[row_positions[matched],
                   np.asarray(long_scores['col_position'], dtype=np.int64)[matched]] = (
                np.asarray(long_scores['score'], dtype=np.float64)[matched]
            )
        frame = pd.DataFrame(matrix, columns=list(virtual_cols))
        frame.insert(0, 'cell_name', cells['cell_name'])
        return frame

    def _get_numerical_fields(self) -> List[str]:
        """Get numerical metadata fields (union of duckdb obsnum + parquet scores)."""

        # Check if obsnum view exists
        exists = (self._conn.execute("""
            SELECT COUNT(*)
            FROM information_schema.tables
            WHERE table_name = 'obsnum'
        """).fetchone() or (0,))[0]

        duckdb_cols: List[str] = []
        if exists:
            result = self._conn.execute("""
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = 'obsnum'
                AND column_name NOT IN ('cell_name', 'cell_id')
            """).fetchall()
            duckdb_cols = [row[0] for row in result]

        # Score-sidecar virtual columns get merged in — they behave exactly
        # like obsnum columns from the caller's perspective. Order: duckdb
        # native first (backwards-compatible), then score fields.
        score_fields = self._get_score_fields()
        seen = set(duckdb_cols)
        merged = list(duckdb_cols)
        for name in score_fields:
            if name not in seen:
                merged.append(name)
                seen.add(name)
        return merged

    def _get_categorical_fields(self) -> List[str]:
        """Get categorical metadata fields"""

        # Check if obscat view exists
        exists = (self._conn.execute("""
            SELECT COUNT(*)
            FROM information_schema.tables
            WHERE table_name = 'obscat'
        """).fetchone() or (0,))[0]

        if not exists:
            return []

        # Get columns except cell_name and cell_id
        result = self._conn.execute("""
            SELECT column_name
            FROM information_schema.columns
            WHERE table_name = 'obscat'
            AND column_name NOT IN ('cell_name', 'cell_id')
        """).fetchall()

        return [row[0] for row in result]

    def _obs_summary_memo_key(self, top_n_categories: int) -> Optional[tuple]:
        """Memo key for obs_summary, or None when the dataset is not a local file."""
        if self.db_path is None:
            return None
        db_path = Path(self.db_path)
        db_signature = _file_signature(db_path)
        if db_signature is None:
            return None
        wal_signature = _file_signature(db_path.with_name(db_path.name + '.wal'))
        sidecar = self._scores_sidecar_path()
        sidecar_signature = _file_signature(sidecar) if sidecar is not None else None
        return (
            str(db_path.resolve()), db_signature, wal_signature,
            sidecar_signature, int(top_n_categories),
        )

    def obs_summary(self, top_n_categories: int = 3) -> Dict[str, Dict[str, Any]]:
        """Per-obs-column summary stats for the dataset-page right-column.

        Returns a dict keyed on column name:
          - categorical: {'type': 'cat', 'n_unique', 'pct_missing',
                          'top': [{value, count, pct}, ...]}
          - numerical:   {'type': 'num', 'min', 'q05', 'q25', 'mean',
                          'median', 'q75', 'q95', 'max', 'pct_missing'}
                         plus 'has_nonfinite': True when inf/nan values were
                         nulled out of the stats

        ``n_unique`` is exact up to ``_OBS_SUMMARY_EXACT_UNIQUE_LIMIT`` distinct values and
        HyperLogLog-approximate above it (the estimate is badly biased for small
        cardinalities); every quantile, the median included, is exact.
        Missing values are reported as ``pct_missing`` (0-100). Empty when
        neither obscat nor obsnum exists in this dataset.

        Results are memoised process-wide on the duckdb / WAL / scores-sidecar
        file signatures, so repeat calls are free and any write invalidates.
        """
        memo_key = self._obs_summary_memo_key(top_n_categories)
        if memo_key is not None:
            with _OBS_SUMMARY_MEMO_LOCK:
                cached = _OBS_SUMMARY_MEMO.get(memo_key)
                if cached is not None:
                    _OBS_SUMMARY_MEMO.move_to_end(memo_key)
                    return copy.deepcopy(cached)

        summary = self._compute_obs_summary(top_n_categories)

        if memo_key is not None:
            with _OBS_SUMMARY_MEMO_LOCK:
                _OBS_SUMMARY_MEMO[memo_key] = copy.deepcopy(summary)
                _OBS_SUMMARY_MEMO.move_to_end(memo_key)
                while len(_OBS_SUMMARY_MEMO) > _OBS_SUMMARY_MEMO_MAX_ENTRIES:
                    _OBS_SUMMARY_MEMO.popitem(last=False)
        return summary

    def _compute_obs_summary(self, top_n_categories: int) -> Dict[str, Dict[str, Any]]:
        """Uncached obs_summary: one aggregate scan per view, one top-N scan
        for all categorical columns, one grouped scan of the scores sidecar."""
        out: Dict[str, Dict[str, Any]] = {}
        skip_cols = {'cell_name', 'cell_id'}

        def _coerce_num(value):
            # inf/nan are not JSON-serialisable; _flag_nonfinite marks them.
            if value is None:
                return None
            try:
                number = float(value)
            except (ValueError, TypeError):
                return None
            return number if math.isfinite(number) else None

        def _flag_nonfinite(entry: Dict[str, Any], raw_values) -> None:
            for value in raw_values:
                try:
                    if value is not None and not math.isfinite(float(value)):
                        entry['has_nonfinite'] = True
                        return
                except (ValueError, TypeError):
                    continue

        def _pct_missing(total: int, non_null: int) -> float:
            return round(100.0 * (total - non_null) / total, 2) if total else 0.0

        for view_name, kind in (('obscat', 'cat'), ('obsnum', 'num')):
            column_rows = self._conn.execute(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_name = ? ORDER BY ordinal_position",
                [view_name],
            ).fetchall()
            columns = [(name, dtype) for name, dtype in column_rows if name not in skip_cols]
            if not columns:
                continue

            # Aggregate over the view (it carries the api rename / hide /
            # value-rename / derive projections), minus cell_name so the
            # string min/max/distinct work SUMMARIZE used to do on it is gone.
            has_cell_name = any(name == 'cell_name' for name, _ in column_rows)
            source_sql = (
                f"(SELECT * EXCLUDE (cell_name) FROM {safe_ident(view_name)})"
                if has_cell_name else safe_ident(view_name)
            )
            aggregate_exprs = ['COUNT(*)']
            for name, dtype in columns:
                ident = _q(name)   # trusted: from information_schema
                if kind == 'cat':
                    aggregate_exprs += [f'approx_count_distinct({ident})', f'COUNT({ident})']
                elif _is_numeric_type(dtype):
                    quantile_list = ', '.join(str(p) for p in _OBS_SUMMARY_QUANTILES)
                    aggregate_exprs += [
                        f'MIN({ident})', f'MAX({ident})', f'AVG({ident})',
                        f'quantile_cont({ident}, [{quantile_list}])', f'COUNT({ident})',
                    ]
                else:
                    # Non-numeric column in obsnum (e.g. BOOLEAN): min/max as
                    # text like SUMMARIZE reported them, no mean / quantiles.
                    aggregate_exprs += [
                        f'CAST(MIN({ident}) AS VARCHAR)', f'CAST(MAX({ident}) AS VARCHAR)',
                        'NULL', 'NULL', f'COUNT({ident})',
                    ]
            try:
                aggregate_row = self._conn.execute(
                    f"SELECT {', '.join(aggregate_exprs)} FROM {source_sql}"
                ).fetchone()
            except duckdb.Error:
                continue
            total_rows = int(aggregate_row[0] or 0)
            exact_unique: Dict[str, int] = {}
            if kind == 'cat':
                # HyperLogLog overestimates small cardinalities badly (89 donors read as 104), so a column the estimate
                # puts below the exact-count limit is counted exactly in one more pass over those columns only.
                small_columns = [name for index, (name, _dtype) in enumerate(columns)
                                 if int(aggregate_row[1 + 2 * index] or 0) <= _OBS_SUMMARY_EXACT_UNIQUE_LIMIT]
                if small_columns:
                    try:
                        exact_row = self._conn.execute(
                            f"SELECT {', '.join(f'COUNT(DISTINCT {_q(name)})' for name in small_columns)} FROM {source_sql}"
                        ).fetchone()
                        exact_unique = {name: int(count) for name, count in zip(small_columns, exact_row)}
                    except duckdb.Error:
                        exact_unique = {}

            position = 1
            for name, _dtype in columns:
                if kind == 'cat':
                    n_unique, non_null = aggregate_row[position:position + 2]
                    position += 2
                    if name in exact_unique:
                        n_unique = exact_unique[name]
                    out[name] = {
                        'type': 'cat',
                        'n_unique': int(n_unique) if n_unique is not None else 0,
                        'pct_missing': _pct_missing(total_rows, int(non_null or 0)),
                        'non_null': int(non_null or 0),
                        'top': [],
                    }
                else:
                    min_value, max_value, mean_value, quantiles, non_null = (
                        aggregate_row[position:position + 5]
                    )
                    position += 5
                    q05 = q25 = median = q75 = q95 = None
                    if quantiles is not None:
                        q05, q25, median, q75, q95 = (_coerce_num(v) for v in quantiles)
                    out[name] = {
                        'type': 'num',
                        'min': _coerce_num(min_value),
                        'max': _coerce_num(max_value),
                        'median': median,
                        'mean': _coerce_num(mean_value),
                        'q05': q05, 'q25': q25, 'q75': q75, 'q95': q95,
                        'pct_missing': _pct_missing(total_rows, int(non_null or 0)),
                    }
                    _flag_nonfinite(out[name], [min_value, max_value, mean_value, *(quantiles or [])])

            # Top-N values for every categorical column in ONE scan: unpivot
            # to (col, value) (UNPIVOT drops NULLs), count, keep the N most
            # frequent per column. Ties break on value for determinism.
            if kind == 'cat' and top_n_categories > 0:
                cast_list = ', '.join(
                    f'CAST({_q(name)} AS VARCHAR) AS {_q(name)}' for name, _ in columns
                )
                top_sql = (
                    f"WITH long_values AS ("
                    f"  UNPIVOT (SELECT {cast_list} FROM {source_sql}) "
                    f"  ON COLUMNS(*) INTO NAME col_name VALUE col_value"
                    f"), value_counts AS ("
                    f"  SELECT col_name, col_value, COUNT(*) AS n "
                    f"  FROM long_values GROUP BY col_name, col_value"
                    f") "
                    f"SELECT col_name, col_value, n FROM value_counts "
                    f"QUALIFY row_number() OVER ("
                    f"  PARTITION BY col_name ORDER BY n DESC, col_value) <= ? "
                    f"ORDER BY col_name, n DESC, col_value"
                )
                try:
                    top_rows = self._conn.execute(top_sql, [int(top_n_categories)]).fetchall()
                except duckdb.Error:
                    top_rows = []
                for col_name, col_value, count in top_rows:
                    entry = out.get(col_name)
                    if entry is None or entry['type'] != 'cat':
                        continue
                    non_missing = entry['non_null']
                    entry['top'].append({
                        'value': str(col_value) if col_value is not None else None,
                        'count': int(count),
                        'pct': round(100.0 * count / non_missing, 2) if non_missing else 0.0,
                    })
            for name, _ in columns:
                out.get(name, {}).pop('non_null', None)

        # Score-sidecar columns as numerical stats: one grouped scan of the
        # long-format parquet (cell_id, source, catalog, module, score).
        sidecar = self._scores_sidecar_path()
        if sidecar is not None:
            try:
                score_index = self._load_score_index()
                if score_index:
                    quantile_list = ', '.join(str(p) for p in _OBS_SUMMARY_QUANTILES)
                    triple_rows = self._conn.execute(f"""
                        SELECT source, catalog, module,
                               MIN(score), MAX(score), AVG(score),
                               quantile_cont(score, [{quantile_list}]),
                               COUNT(*), COUNT(*) - COUNT(score)
                        FROM read_parquet(?)
                        GROUP BY source, catalog, module
                        ORDER BY source, catalog, module
                    """, [str(sidecar)]).fetchall()
                    reverse_index = {v: k for k, v in score_index.items()}
                    # A module has sidecar rows for its cell type scope only,
                    # so the denominator of pct_missing is every cell of the
                    # dataset, not the sidecar rows (GitLab #61).
                    n_cells = int(self._conn.execute("SELECT COUNT(*) FROM __cells").fetchone()[0] or 0)
                    for (source, catalog, module, min_value, max_value, mean_value,
                         quantiles, n_rows, n_null) in triple_rows:
                        col_name = reverse_index.get((source, catalog, module))
                        if not col_name or col_name in out:
                            continue
                        q05 = q25 = median = q75 = q95 = None
                        if quantiles is not None:
                            q05, q25, median, q75, q95 = (_coerce_num(v) for v in quantiles)
                        out[col_name] = {
                            'type': 'num',
                            'min': _coerce_num(min_value),
                            'max': _coerce_num(max_value),
                            'mean': _coerce_num(mean_value),
                            'median': median,
                            'q05': q05, 'q25': q25, 'q75': q75, 'q95': q95,
                            'pct_missing': _pct_missing(n_cells or int(n_rows or 0),
                                                        int(n_rows or 0) - int(n_null or 0)),
                        }
                        _flag_nonfinite(out[col_name], [min_value, max_value, mean_value, *(quantiles or [])])
            except duckdb.Error:
                pass   # sidecar shape drift must not kill the endpoint

        return out

    def search_genes(self, query: str, case_sensitive: bool = False,
                    limit: Optional[int] = None, exact: bool = False) -> List[str]:
        """
        Search for genes by name.

        Args:
            query: Search string
            case_sensitive: Case-sensitive match (default: False)
            limit: Maximum results
            exact: If True, match full gene name only; if False (default), substring match

        Returns:
            List of matching gene names
        """

        if exact:
            where_clause = "WHERE LOWER(gene_name) = LOWER(?)" if not case_sensitive else "WHERE gene_name = ?"
            param = query
        else:
            where_clause = "WHERE gene_name ILIKE ?" if not case_sensitive else "WHERE gene_name LIKE ?"
            param = f"%{query}%"

        limit_clause = f"LIMIT {int(limit)}" if limit else ""

        # An exact-case match sorts first: in a mixed-case (xenograft)
        # dataset 'Apoe' must find the mouse gene, not human APOE (GitLab #22).
        sql = f"""
            SELECT gene_name
            FROM genes
            {where_clause}
            ORDER BY (gene_name = ?) DESC, gene_name
            {limit_clause}
        """

        result = self._conn.execute(sql, [param, query]).fetchall()
        return [row[0] for row in result]

    def resolve_gene_id(self, name: str) -> Optional[int]:
        """The one ``gene_id`` a gene name means in this dataset, ignoring case only when needed.

        An exact-case match wins, else the first case-insensitive match in name order (then ``gene_id``),
        as ``search_genes`` does. In a xenograft dataset holding human ``APOE`` and mouse ``Apoe`` each name
        resolves to its own gene, and ``apoe`` to ``APOE`` (GitLab #22). When ``__genes`` has no match the
        same rule runs on ``__varcat.feature_name`` (datasets indexed by Ensembl id), where one symbol can
        belong to several ids; one is chosen, never several.

        Args:
            name: Gene name or symbol as the caller typed it.

        Returns:
            The gene_id, or None when neither table knows the name.
        """
        for table, column in (('__genes', 'gene_name'), ('__varcat', 'feature_name')):
            try:
                row = self._conn.execute(
                    f"SELECT gene_id FROM {safe_ident(table)} WHERE lower({safe_ident(column)}) = lower(?) "
                    f"ORDER BY ({safe_ident(column)} = ?) DESC, {safe_ident(column)}, gene_id LIMIT 1",
                    [name, name]).fetchone()
            except duckdb.CatalogException:
                continue          # no __varcat, or no feature_name column in it
            if row is not None:
                return int(row[0])
        return None

    def get_gene_info(self, gene_name: str) -> Dict[str, Any]:
        """
        Get information about a specific gene

        Args:
            gene_name: Gene name

        Returns:
            Dictionary with gene information

        Raises:
            ValueError: If gene not found
        """

        # Check if gene exists
        result = self._conn.execute("""
            SELECT gene_name
            FROM genes
            WHERE gene_name = ?
        """, [gene_name]).fetchone()

        if not result:
            raise ValueError(f"Gene '{gene_name}' not found")

        return {
            'gene_name': gene_name,
            'exists': True,
            'layers': self._get_layers()
        }

    def get_cell_table(self,
                       genes: Optional[List[str]] = None,
                       metadata_fields: Optional[List[str]] = None,
                       layer: str = 'X',
                       filters: Optional[Dict[str, Any]] = None,
                       limit: Optional[int] = None,
                       sample: Optional[int] = None) -> pd.DataFrame:
        """
        Get cell table with expression and metadata

        Args:
            genes: List of gene names to include
            metadata_fields: List of metadata fields, ["*"] for all, None for none
            layer: Layer name
            filters: Dictionary of field: value/range filters
            limit: Maximum number of cells
            sample: Random subsample size (absolute row count, system sampling).
                    Applied after filters. If larger than the result set, returns
                    all rows. Uses DuckDB USING SAMPLE (reservoir) for exact row count.

        Returns:
            DataFrame with cell data
        """

        # Build SELECT clause. All literal VALUES go into `params` and are
        # bound via DuckDB `?` placeholders — never f-string'd. Identifiers
        # (column names, layer table) go through `safe_ident()` and are
        # double-quoted; that's safe because the regex blocks every char
        # that would let an attacker break out of the identifier.
        select_parts = ["c.cell_name"]
        params: List[Any] = []

        # Add gene expression columns if requested. Resolve the layer source
        # from the duckdb's own directory so a duckdb pulled from S3 works on
        # any host (see _layer_source_with_names — do NOT read through the
        # persisted layer__X view; it bakes the migrating host's absolute
        # path into the SQL, breaking every intern refresh).
        if genes:
            layer_src = self._layer_source_with_names(layer)
            for gene in genes:
                gene_alias = safe_ident(gene)
                # COALESCE the scalar subquery to 0. The layer table is
                # sparse (only non-zero entries stored), so a cell absent
                # from that table means "expression == 0", NOT "missing
                # data". Dropping to NaN would (silently) filter zeros out
                # of every plot — biasing means, hiding the ~95% zero-mass
                # in violin/KDE, and producing "TREM2 by condition" means
                # that are actually mean_nonzero_by_condition. Zero-fill
                # here matches the scanpy / CellxGene convention.
                #
                # NOTE: only apply to gene columns. Obs columns MUST keep
                # NaN — a missing category is real missing data, not zero.
                select_parts.append(f"""
                    COALESCE(
                        (SELECT value
                         FROM {layer_src} _l
                         WHERE _l.cell_name = c.cell_name
                         AND _l.gene_name = ?),
                        0.0
                    ) AS {gene_alias}
                """)
                params.append(gene)

        # Add metadata columns if requested. Score fields (parquet sidecar)
        # are handled AFTER the SQL executes — they need a separate read.
        metadata_joins = []
        score_fields_to_merge: List[str] = []
        score_index = self._load_score_index()
        # num_fields returned by _get_numerical_fields already includes score
        # virtuals — separate them so we don't try to select them from obsnum.
        num_fields_all = self._get_numerical_fields()
        num_fields_real = [f for f in num_fields_all if f not in score_index]
        if metadata_fields:
            if metadata_fields == ["*"]:
                for field in num_fields_real:
                    select_parts.append(f'n.{_q(field)}')
                if num_fields_real:
                    metadata_joins.append("LEFT JOIN obsnum n ON c.cell_name = n.cell_name")

                cat_fields = self._get_categorical_fields()
                for field in cat_fields:
                    select_parts.append(f'cat.{_q(field)}')
                if cat_fields:
                    metadata_joins.append("LEFT JOIN obscat cat ON c.cell_name = cat.cell_name")

                # All score fields when the caller asks for "*"
                score_fields_to_merge = list(score_index.keys())
            else:
                cat_fields = self._get_categorical_fields()
                real_num_set = set(num_fields_real)
                cat_set = set(cat_fields)

                has_num = any(f in real_num_set for f in metadata_fields)
                has_cat = any(f in cat_set for f in metadata_fields)

                if has_num:
                    metadata_joins.append("LEFT JOIN obsnum n ON c.cell_name = n.cell_name")
                if has_cat:
                    metadata_joins.append("LEFT JOIN obscat cat ON c.cell_name = cat.cell_name")

                for field in metadata_fields:
                    if field in real_num_set:
                        select_parts.append(f'n.{_q(field)}')
                    elif field in cat_set:
                        select_parts.append(f'cat.{_q(field)}')
                    elif field in score_index:
                        score_fields_to_merge.append(field)

        # Build WHERE clause from filters. Parameters are bound in SQL text
        # order: SELECT (gene subqueries) → JOIN (score sidecar) → WHERE.
        where_parts = []
        join_params: List[Any] = []
        where_params: List[Any] = []
        if filters:
            real_num_set = set(num_fields_real)
            cat_set = set(self._get_categorical_fields())
            filters = dict(filters)
            # cell_name restricts to an explicit cell list (the plot
            # endpoints pass the sampled embedding cells this way). Bound
            # as one LIST parameter so a 100k-cell sample is a hash semi-join.
            cell_name_filter = filters.pop('cell_name', None)
            if cell_name_filter is not None:
                cell_names = (list(cell_name_filter)
                              if isinstance(cell_name_filter, (list, tuple, set))
                              else [cell_name_filter])
                where_parts.append("c.cell_name IN (SELECT UNNEST(?::VARCHAR[]))")
                where_params.append([str(name) for name in cell_names])
            unknown = [f for f in filters if f not in real_num_set and f not in cat_set
                       and f not in score_index]
            if unknown:
                raise ValueError(f"Unknown filter field(s): {unknown!r}")

            joined = ' '.join(metadata_joins)
            if any(f in real_num_set for f in filters) and "LEFT JOIN obsnum n" not in joined:
                metadata_joins.append("LEFT JOIN obsnum n ON c.cell_name = n.cell_name")
            if any(f in cat_set for f in filters) and "LEFT JOIN obscat cat" not in joined:
                metadata_joins.append("LEFT JOIN obscat cat ON c.cell_name = cat.cell_name")

            sidecar = self._scores_sidecar_path()
            for filter_position, (field, value) in enumerate(filters.items()):
                if field in real_num_set:
                    col_sql = f'n.{_q(field)}'   # trusted: matched against the schema
                    is_numeric = True
                elif field in cat_set:
                    col_sql = f'cat.{_q(field)}'
                    is_numeric = False
                else:
                    # Score-sidecar virtual column: join just that triple.
                    alias = f'score_filter_{filter_position}'
                    metadata_joins.append(
                        f"LEFT JOIN (SELECT cell_id, score FROM read_parquet(?) "
                        f"WHERE source = ? AND catalog = ? AND module = ?) {alias} "
                        f"ON {alias}.cell_id = c.cell_id"
                    )
                    join_params.extend([str(sidecar), *score_index[field]])
                    col_sql = f'{alias}.score'
                    is_numeric = True

                if is_numeric:
                    if isinstance(value, tuple) and len(value) == 2:
                        where_parts.append(f'{col_sql} BETWEEN ? AND ?')
                        where_params.extend(_numeric_filter_value(field, v) for v in value)
                    elif isinstance(value, list):
                        placeholders = ', '.join(['?'] * len(value))
                        where_parts.append(f'{col_sql} IN ({placeholders})')
                        where_params.extend(_numeric_filter_value(field, v) for v in value)
                    else:
                        where_parts.append(f'{col_sql} = ?')
                        where_params.append(_numeric_filter_value(field, value))
                else:
                    # Categorical values compare as text. A tuple here is the
                    # /cells "a,b" syntax parsed as a numeric range, which on
                    # a categorical column means the IN-list {a, b}.
                    raw_values = list(value) if isinstance(value, (list, tuple)) else [value]
                    text_values = _categorical_filter_values(raw_values)
                    placeholders = ', '.join(['?'] * len(text_values))
                    where_parts.append(f'{col_sql} IN ({placeholders})')
                    where_params.extend(text_values)

        params = params + join_params + where_params

        # Build inner SQL (filters applied here, sampling wraps this)
        inner_sql = f"""
            SELECT {', '.join(select_parts)}
            FROM cells c
            {' '.join(metadata_joins)}
        """

        if where_parts:
            inner_sql += f" WHERE {' AND '.join(where_parts)}"

        # Wrap in USING SAMPLE when requested (applied after filters).
        # `sample` / `limit` are coerced to int — they cannot carry SQL.
        if sample:
            sql = f"SELECT * FROM ({inner_sql}) USING SAMPLE {int(sample)} ROWS (reservoir)"
        else:
            sql = inner_sql

        if limit:
            sql += f" LIMIT {int(limit)}"

        df = self._conn.execute(sql, params).fetchdf()

        # Merge in the parquet-sidecar score columns the caller asked for:
        # one sidecar read for all of them, one merge on cell_name.
        if score_fields_to_merge:
            score_df = self._fetch_score_matrix(list(dict.fromkeys(score_fields_to_merge)))
            df = df.merge(score_df, on='cell_name', how='left')
        return df

    def get_embedding_data(self, embedding_id: str,
                          limit: Optional[int] = None,
                          n_dims: Optional[int] = 2,
                          filters: Optional[Dict[str, Any]] = None,
                          sample: Optional[int] = None) -> pd.DataFrame:
        """
        Get embedding coordinates

        Args:
            embedding_id: Embedding name
            limit: Maximum cells
            n_dims: Number of dimensions (None = all)
            filters: Optional metadata filters (same format as get_cell_table)
            sample: Random subsample size (absolute row count, system sampling).
                    Applied after filters. Uses DuckDB USING SAMPLE (reservoir).

        Returns:
            DataFrame with cell names and coordinates
        """

        # embedding_id arrives from the URL path: resolve it against the
        # schema (parameterised) and only ever interpolate the stored name.
        if not isinstance(embedding_id, str) or not embedding_id:
            raise ValueError("Embedding id must be a non-empty string")
        table_name = f"obsm__{embedding_id}"
        exists = (self._conn.execute(
            "SELECT COUNT(*) FROM information_schema.tables WHERE table_name = ?",
            [table_name],
        ).fetchone() or (0,))[0]

        if not exists:
            raise ValueError(f"Embedding '{embedding_id}' not found")

        all_cols = [row[0] for row in self._conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = ? ORDER BY ordinal_position",
            [table_name],
        ).fetchall()]

        if n_dims is None:
            select_cols = all_cols
        else:
            dim_cols = [c for c in all_cols if c.startswith('dim_')][:int(n_dims)]
            select_cols = ['cell_name'] + dim_cols
        select_sql = ', '.join(_q(c) for c in select_cols)
        table_sql = _q(table_name)

        limit_clause = f"LIMIT {int(limit)}" if limit else ""

        params: List[Any] = []
        filter_where = ""
        if filters:
            num_fields = set(self._get_numerical_fields())
            cat_fields = set(self._get_categorical_fields())
            score_fields = set(self._load_score_index())
            unknown = [f for f in filters
                       if f not in num_fields and f not in cat_fields]
            if unknown:
                raise ValueError(f"Unknown filter field(s): {', '.join(map(str, unknown))}")
            scored = [f for f in filters if f in score_fields and f not in cat_fields]
            if scored:
                raise ValueError(
                    f"Filtering on module-score columns is not supported: {', '.join(scored)}")
            sub_joins = []
            sub_where = []
            if any(f in num_fields for f in filters):
                sub_joins.append("LEFT JOIN obsnum n ON c.cell_name = n.cell_name")
            if any(f in cat_fields for f in filters):
                sub_joins.append("LEFT JOIN obscat cat ON c.cell_name = cat.cell_name")

            # Same value rules as get_cell_table (GitLab #62): numeric
            # columns bind floats, categorical columns compare as text with
            # an integral float matching both "3" and "3.0", and a tuple on
            # a categorical column is the IN-list {a, b}.
            for field, value in filters.items():
                numeric = field in num_fields
                prefix = 'n' if numeric else 'cat'
                col_sql = f"{prefix}.{_q(field)}"  # field validated against schema above
                if isinstance(value, list) and not value:
                    raise ValueError(f"Empty value list for filter {field!r}")
                if numeric:
                    if isinstance(value, tuple) and len(value) == 2:
                        sub_where.append(f"{col_sql} BETWEEN ? AND ?")
                        params.extend(_numeric_filter_value(field, v) for v in value)
                    elif isinstance(value, list):
                        sub_where.append(f"{col_sql} IN ({', '.join(['?'] * len(value))})")
                        params.extend(_numeric_filter_value(field, v) for v in value)
                    else:
                        sub_where.append(f"{col_sql} = ?")
                        params.append(_numeric_filter_value(field, value))
                else:
                    raw_values = list(value) if isinstance(value, (list, tuple)) else [value]
                    text_values = _categorical_filter_values(raw_values)
                    sub_where.append(f"{col_sql} IN ({', '.join(['?'] * len(text_values))})")
                    params.extend(text_values)
            if sub_where:
                subquery = (
                    f"SELECT c.cell_name FROM __cells c "
                    f"{' '.join(sub_joins)} "
                    f"WHERE {' AND '.join(sub_where)}"
                )
                filter_where = f"WHERE cell_name IN ({subquery})"

        if sample:
            inner = f"SELECT {select_sql} FROM {table_sql} {filter_where}"
            sql = f"SELECT * FROM ({inner}) USING SAMPLE {int(sample)} ROWS (reservoir) {limit_clause}"
        else:
            sql = f"""
                SELECT {select_sql}
                FROM {table_sql}
                {filter_where}
                {limit_clause}
            """

        df = self._conn.execute(sql, params).fetchdf()
        return df

    def require_gene_bins(self) -> None:
        """Raise ValueError if __gene_bins table is missing.

        Call this at the start of any method that needs module scoring.
        __gene_bins is built by ant-duckdb-check when a log-normalized layer
        is detected. Databases without a log-normalized layer will not have it.
        """
        exists = (self._conn.execute("""
            SELECT COUNT(*) FROM information_schema.tables
            WHERE table_name = '__gene_bins'
        """).fetchone() or (0,))[0]
        if not exists:
            raise ValueError(
                "Module scoring is not available for this database: "
                "__gene_bins table is missing. "
                "Run 'ant duckdb-check' on a database that has a log-normalized layer."
            )

    def get_gene_stats(self, gene_names: List[str], layer: str = 'X',
                       case_sensitive: bool = True,
                       precomputed_dist: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        """
        Get expression statistics for one or more genes.

        Statistics over all cells (zeros included): mean, std.
        Statistics over expressing cells only: mean, std, median, q10, q90, max.

        Cross-dataset-comparable ranking fields included for every gene:

        - ``rank_mean`` (0–1): percentile rank of this gene's mean expression among
          all genes in the dataset (0 = lowest, 1 = highest).
        - ``scaled_mean`` (0–1): mean expression clipped to the [q05, q95] range
          of all gene means and rescaled to 0–1 — the canonical cross-dataset
          abundance score used by anthive-web's atlas page.
        - ``mean_expr_layer``: raw per-gene mean over the layer (zeros included)
          in the layer's native units (log-norm for ``.X``).

        Computed from the precomputed ``__gene_bins`` table when present (9/107
        datasets currently); otherwise from a full layer scan (~800 ms cold).
        Callers that batch many genes against the same dataset should cache the
        distribution and pass it via ``precomputed_dist`` to skip the scan:

            stats1 = db.get_gene_stats(['APOE'], layer='X')
            dist   = db._last_distribution        # populated when scan ran
            stats2 = db.get_gene_stats(['TREM2'], layer='X', precomputed_dist=dist)

        Args:
            gene_names: List of gene names
            layer: Layer name (default: 'X')
            case_sensitive: If False, resolve gene names case-insensitively (default: True).
                            Results include 'gene_found' with the actual stored name when
                            it differs from the queried name.
            precomputed_dist: Optional pre-cached distribution dict from a prior
                            call, of the form ``{'q05': ..., 'q95': ..., 'means':
                            {gene_name: mean_expr, ...}}``. If provided, the
                            method skips the layer-scan / __gene_bins lookup.

        Returns:
            List of dicts with stats per gene
        """
        import math

        n_cells = (self._conn.execute("SELECT COUNT(*) FROM cells").fetchone() or (0,))[0]

        # ── Step 1: resolve stored gene names (batched lookup) ────────────────
        # One query resolves every queried name at once. Keeps `resolved` a
        # queried_name → stored_name map (None when the gene is absent). We
        # also build resolved_ids so Step 3 can drive the batched aggregation
        # on gene_id (much faster than filtering by gene_name string).
        resolved: Dict[str, Optional[str]] = {n: None for n in gene_names}
        resolved_ids: Dict[str, Optional[int]] = {n: None for n in gene_names}
        stored_to_id: Dict[str, int] = {}
        if gene_names:
            placeholders = ','.join('?' * len(gene_names))
            if case_sensitive:
                lookup_rows = self._conn.execute(
                    f"SELECT gene_name, gene_id FROM __genes WHERE gene_name IN ({placeholders})",
                    gene_names,
                ).fetchall()
                stored_to_id = {r[0]: int(r[1]) for r in lookup_rows}
                for n in gene_names:
                    if n in stored_to_id:
                        resolved[n] = n
                        resolved_ids[n] = stored_to_id[n]
            else:
                lower_names = [n.lower() for n in gene_names]
                lookup_rows = self._conn.execute(
                    f"SELECT gene_name, gene_id FROM __genes WHERE LOWER(gene_name) IN ({placeholders})",
                    lower_names,
                ).fetchall()
                # An exact-case match wins (a mixed-case xenograft dataset holds
                # both APOE and Apoe); otherwise the first name in sort order,
                # as search_genes orders them (GitLab #22).
                exact_stored: Dict[str, Tuple[str, int]] = {}
                lower_to_stored: Dict[str, Tuple[str, int]] = {}
                for stored_n, gid in sorted(lookup_rows):
                    exact_stored[stored_n] = (stored_n, int(gid))
                    lower_to_stored.setdefault(stored_n.lower(), (stored_n, int(gid)))
                for n in gene_names:
                    hit = exact_stored.get(n) or lower_to_stored.get(n.lower())
                    if hit is not None:
                        stored, gid = hit
                        resolved[n] = stored
                        resolved_ids[n] = gid
                        stored_to_id[stored] = gid

        # ── Step 2: rank_mean + scaled_mean for the queried genes ─────────────
        #
        # rank_mean   = PERCENT_RANK of this gene's mean among all genes (0–1)
        # scaled_mean = mean clipped to [q05, q95] of the cross-gene distribution,
        #               rescaled to 0–1 — the cross-dataset-comparable abundance
        #               score used by the atlas page (anthive-web #193).
        # mean_expr_layer = raw per-gene mean over the layer (zeros included),
        #               in the layer's units (log-norm for .X).
        #
        # Three paths:
        #   (a) precomputed_dist passed in → constant-time lookup (the fast path
        #       /gene_stats_all hits after first call against the dataset)
        #   (b) __gene_bins table exists (9/107 datasets currently) → tiny window
        #       query against the precomputed gene_id → mean_expr table
        #   (c) neither → full layer scan to compute per-gene means + rank +
        #       q05/q95 in one SQL pass. ~800 ms cold on a 300k-cell, 25k-gene
        #       sparse layer. Result returned via self._last_distribution so
        #       ant-serve can cache it for paths (a) on subsequent queries.
        self._last_distribution: Optional[Dict[str, Any]] = None
        rank_ctx: Dict[str, Dict[str, float]] = {}
        stored_names = [s for s in resolved.values() if s is not None]

        if stored_names:
            placeholders = ','.join('?' * len(stored_names))

            if precomputed_dist is not None:
                # (a) Fast path: dist already cached at the call site.
                q05 = float(precomputed_dist.get('q05', 0.0))
                q95 = float(precomputed_dist.get('q95', 1.0))
                q_range = max(q95 - q05, 1e-9)
                means: Dict[str, float] = precomputed_dist.get('means', {}) or {}
                # PERCENT_RANK = (# below) / (n - 1) — needs sorted means.
                sorted_means = sorted(means.values())
                n_genes_total = max(len(sorted_means) - 1, 1)
                from bisect import bisect_left
                for sn in stored_names:
                    m = means.get(sn)
                    if m is None:
                        continue
                    rank = bisect_left(sorted_means, m) / n_genes_total
                    scaled = max(0.0, min(1.0, (m - q05) / q_range))
                    rank_ctx[sn] = {
                        'rank_mean':       round(rank, 4),
                        'scaled_mean':     round(scaled, 4),
                        'mean_expr_layer': round(m, 6),
                    }
            else:
                has_bins = (self._conn.execute("""
                    SELECT COUNT(*) FROM information_schema.tables
                    WHERE table_name = '__gene_bins'
                """).fetchone() or (0,))[0]

                if has_bins:
                    # (b) Precomputed bins.
                    q_row = self._conn.execute("""
                        SELECT QUANTILE_CONT(mean_expr, 0.05),
                               QUANTILE_CONT(mean_expr, 0.95)
                        FROM __gene_bins
                    """).fetchone() or (0.0, 1.0)
                    q05, q95 = float(q_row[0]), float(q_row[1])
                    bin_rows = self._conn.execute(f"""
                        WITH ranked AS (
                            SELECT gene_id, mean_expr,
                                   PERCENT_RANK() OVER (ORDER BY mean_expr) AS rank_mean
                            FROM __gene_bins
                        )
                        SELECT g.gene_name, r.rank_mean, r.mean_expr
                        FROM ranked r
                        JOIN __genes g USING (gene_id)
                        WHERE g.gene_name IN ({placeholders})
                    """, stored_names).fetchall()
                else:
                    # (c) Full layer scan + retain the distribution so the
                    # caller can cache it. Read from the local parquet
                    # sidecar (via _layer_source_with_names) rather than the
                    # persisted view — the view has a host-baked absolute
                    # path that breaks on any host other than the migrator.
                    # Aggregate on gene_id straight off the layer and map to
                    # names afterwards: joining every nonzero value to
                    # __cells + __genes first forced a read of the (wide)
                    # cell_id column and a 10^8-10^10-row hash join.
                    gene_filter_src = self._layer_source_for_gene_filter(layer)
                    try:
                        all_means = self._conn.execute(f"""
                            SELECT g.gene_name, s.sum_value / {n_cells}.0 AS mean_expr
                            FROM (
                                SELECT gene_id, SUM(value) AS sum_value
                                FROM {gene_filter_src}
                                GROUP BY gene_id
                            ) s
                            JOIN __genes g ON g.gene_id = s.gene_id
                        """).fetchall()
                    except duckdb.BinderException:
                        # Legacy layer view with (cell_name, gene_name, value) only.
                        layer_src = self._layer_source_with_names(layer)
                        all_means = self._conn.execute(f"""
                            SELECT gene_name, SUM(value) / {n_cells}.0 AS mean_expr
                            FROM {layer_src}
                            GROUP BY gene_name
                        """).fetchall()
                    means_dict = {row[0]: float(row[1]) for row in all_means}
                    if means_dict:
                        sorted_vals = sorted(means_dict.values())
                        n = len(sorted_vals)
                        # q05/q95 by linear interpolation between the
                        # bracketing values (same as DuckDB's QUANTILE_CONT).
                        def _quant(p: float) -> float:
                            if n == 0:
                                return 0.0
                            idx = p * (n - 1)
                            lo = int(idx)
                            hi = min(lo + 1, n - 1)
                            frac = idx - lo
                            return sorted_vals[lo] * (1 - frac) + sorted_vals[hi] * frac
                        q05 = _quant(0.05)
                        q95 = _quant(0.95)
                    else:
                        q05, q95 = 0.0, 1.0

                    self._last_distribution = {
                        'q05': q05, 'q95': q95, 'means': means_dict,
                    }

                    # Build bin_rows for queried genes only.
                    sorted_vals = sorted(means_dict.values())
                    n_total = max(len(sorted_vals) - 1, 1)
                    from bisect import bisect_left
                    bin_rows = []
                    for sn in stored_names:
                        m = means_dict.get(sn)
                        if m is None:
                            continue
                        rank = bisect_left(sorted_vals, m) / n_total
                        bin_rows.append((sn, rank, m))

                q_range = max(q95 - q05, 1e-9)
                for gname, rank_mean, mean_expr in bin_rows:
                    scaled = max(0.0, min(1.0, (float(mean_expr) - q05) / q_range))
                    rank_ctx[gname] = {
                        'rank_mean':       round(float(rank_mean), 4),
                        'scaled_mean':     round(scaled, 4),
                        'mean_expr_layer': round(float(mean_expr), 6),
                    }

        # ── Step 3: per-gene expression statistics (BATCHED) ──────────────────
        # One aggregated SQL query for all requested genes instead of one query
        # per gene. On a 150k-cell parquet-backed dataset this drops the 200-
        # candidate top-var path from ~7 s to ~0.5 s (measured 2026-08-24) — the
        # by_gene parquet is sorted by gene_id, so a WHERE gene_id IN (...)
        # scans only the requested gene ranges.
        #
        # Path A (fast): by_gene parquet exists → query it directly by gene_id.
        # Path B (legacy): no parquet → __layer__<safe> table has gene_id too.
        # Path C (older legacy view with gene_name): fall back to per-gene loop.
        results: List[Dict[str, Any]] = []
        stats_by_stored: Dict[str, Dict[str, Any]] = {}

        # Collect the gene_ids we need in one go (from Step 1's resolved_ids).
        ids_for_query = [
            (n, resolved_ids[n], resolved[n])
            for n in gene_names
            if resolved_ids.get(n) is not None and resolved.get(n) is not None
        ]

        if ids_for_query:
            gene_id_list = [gid for _, gid, _ in ids_for_query]
            id_to_stored: Dict[int, str] = {gid: sn for _, gid, sn in ids_for_query}
            # Unique the ids (a queried duplicate should hit cache once).
            unique_ids = list(dict.fromkeys(gene_id_list))

            layer_source = self._layer_source_for_gene_filter(layer)
            id_placeholders = ','.join('?' * len(unique_ids))
            batch_sql = f"""
                SELECT
                    gene_id,
                    COUNT(*)                          AS n_nonzero,
                    SUM(value)                        AS sum_nz,
                    SUM(value * value)                AS sum_sq_nz,
                    AVG(value)                        AS mean_nz,
                    STDDEV_POP(value)                 AS std_nz,
                    MEDIAN(value)                     AS median_nz,
                    QUANTILE_CONT(value, 0.1)         AS q10_nz,
                    QUANTILE_CONT(value, 0.9)         AS q90_nz,
                    MAX(value)                        AS max_val
                FROM {layer_source}
                WHERE gene_id IN ({id_placeholders})
                GROUP BY gene_id
            """
            try:
                batch_rows = self._conn.execute(batch_sql, unique_ids).fetchall()
            except duckdb.BinderException:
                # Older legacy views only expose (cell_name, gene_name, value)
                # with no gene_id column — fall back to per-gene loop on those.
                batch_rows = None

            if batch_rows is not None:
                by_gid: Dict[int, Tuple[Any, ...]] = {int(r[0]): r for r in batch_rows}
                for gene_name, gid, stored_name in ids_for_query:
                    row = by_gid.get(int(gid))
                    if row is None or row[1] == 0:
                        stats_by_stored[stored_name] = {
                            'n_nonzero': 0, 'pct_nonzero': 0.0,
                            'mean': 0.0, 'std': 0.0,
                            'mean_nonzero': None, 'std_nonzero': None,
                            'median_nonzero': None, 'q10_nonzero': None, 'q90_nonzero': None,
                            'max': 0.0,
                        }
                        continue
                    (_gid, n_nonzero, sum_nz, sum_sq_nz, mean_nz, std_nz,
                     median_nz, q10_nz, q90_nz, max_val) = row
                    mean_all = float(sum_nz) / n_cells if n_cells else 0.0
                    var_all = max(0.0, float(sum_sq_nz) / n_cells - mean_all ** 2) if n_cells else 0.0
                    std_all = math.sqrt(var_all)
                    cv = round(std_all / mean_all, 4) if mean_all > 0 else None
                    stats_by_stored[stored_name] = {
                        'n_nonzero': int(n_nonzero),
                        'pct_nonzero': round(n_nonzero * 100.0 / n_cells, 2) if n_cells else 0.0,
                        'mean': round(mean_all, 6),
                        'std': round(std_all, 6),
                        'cv': cv,
                        'mean_nonzero': round(float(mean_nz), 6),
                        'std_nonzero': round(float(std_nz), 6),
                        'median_nonzero': round(float(median_nz), 6),
                        'q10_nonzero': round(float(q10_nz), 6),
                        'q90_nonzero': round(float(q90_nz), 6),
                        'max': round(float(max_val), 6),
                    }
            else:
                # Fallback: per-gene loop on legacy layer view (rare — pre-parquet
                # datasets). Keeps behavior identical for these edge cases.
                layer_src = self._layer_source_with_names(layer)
                for gene_name, _gid, stored_name in ids_for_query:
                    row = self._conn.execute(f"""
                        SELECT
                            COUNT(*)                          AS n_nonzero,
                            SUM(value)                        AS sum_nz,
                            SUM(value * value)                AS sum_sq_nz,
                            AVG(value)                        AS mean_nz,
                            STDDEV_POP(value)                 AS std_nz,
                            MEDIAN(value)                     AS median_nz,
                            QUANTILE_CONT(value, 0.1)         AS q10_nz,
                            QUANTILE_CONT(value, 0.9)         AS q90_nz,
                            MAX(value)                        AS max_val
                        FROM {layer_src}
                        WHERE gene_name = ?
                    """, [stored_name]).fetchone()
                    if row is None or row[0] == 0:
                        stats_by_stored[stored_name] = {
                            'n_nonzero': 0, 'pct_nonzero': 0.0,
                            'mean': 0.0, 'std': 0.0,
                            'mean_nonzero': None, 'std_nonzero': None,
                            'median_nonzero': None, 'q10_nonzero': None, 'q90_nonzero': None,
                            'max': 0.0,
                        }
                        continue
                    n_nonzero, sum_nz, sum_sq_nz, mean_nz, std_nz, median_nz, q10_nz, q90_nz, max_val = row
                    mean_all = float(sum_nz) / n_cells if n_cells else 0.0
                    var_all = max(0.0, float(sum_sq_nz) / n_cells - mean_all ** 2) if n_cells else 0.0
                    std_all = math.sqrt(var_all)
                    cv = round(std_all / mean_all, 4) if mean_all > 0 else None
                    stats_by_stored[stored_name] = {
                        'n_nonzero': int(n_nonzero),
                        'pct_nonzero': round(n_nonzero * 100.0 / n_cells, 2) if n_cells else 0.0,
                        'mean': round(mean_all, 6),
                        'std': round(std_all, 6),
                        'cv': cv,
                        'mean_nonzero': round(float(mean_nz), 6),
                        'std_nonzero': round(float(std_nz), 6),
                        'median_nonzero': round(float(median_nz), 6),
                        'q10_nonzero': round(float(q10_nz), 6),
                        'q90_nonzero': round(float(q90_nz), 6),
                        'max': round(float(max_val), 6),
                    }

        # ── Step 4: assemble the response in queried-name order ───────────────
        for gene_name in gene_names:
            stored_name = resolved.get(gene_name)
            if stored_name is None:
                results.append({'gene': gene_name, 'error': 'not found'})
                continue

            base: Dict[str, Any] = {'gene': gene_name, 'layer': layer, 'n_cells': n_cells}
            if stored_name != gene_name:
                base['gene_found'] = stored_name
            if stored_name in rank_ctx:
                base.update(rank_ctx[stored_name])

            row_stats = stats_by_stored.get(stored_name)
            if row_stats is None:
                # Defensive: gene resolved but no stats row (shouldn't happen).
                row_stats = {
                    'n_nonzero': 0, 'pct_nonzero': 0.0,
                    'mean': 0.0, 'std': 0.0,
                    'mean_nonzero': None, 'std_nonzero': None,
                    'median_nonzero': None, 'q10_nonzero': None, 'q90_nonzero': None,
                    'max': 0.0,
                }
            results.append({**base, **row_stats})

        return results

    def _layer_parquet_path(self, layer: str, order: str = 'by_gene') -> Optional[str]:
        """Return the layer's parquet sidecar location, resolved at query time.

        Local datasets: the sidecar next to ``db_path`` (see
        ``layer_sidecar_path``). Remote ``s3://`` datasets (``db_url``): the
        sibling object in the same bucket folder, but only when the persisted
        view says the layer is parquet-backed (an S3 existence check per
        query would cost a round trip). Never the path baked into the view.

        Returns None for legacy in-DuckDB layers (``__layer__<name>`` table).
        """
        cache_key = (layer, order)
        cache = self._layer_parquet_cache
        if cache_key in cache:
            return cache[cache_key]
        resolved: Optional[str] = None
        if self.db_path is not None:
            resolved = layer_sidecar_path(self.db_path, layer, order)
        elif (self.db_url and str(self.db_url).startswith('s3://')
              and order in LAYER_ORDERS and isinstance(layer, str)
              and _LAYER_KEY_RE.fullmatch(layer)):
            view_row = self._conn.execute(
                "SELECT sql FROM duckdb_views() "
                "WHERE database_name = current_database() AND view_name = ?",
                ["layer__" + ''.join(c if c.isalnum() else '_' for c in layer)],
            ).fetchone()
            if view_row and 'read_parquet' in (view_row[0] or ''):
                base, _, filename = str(self.db_url).rpartition('/')
                stem = filename[:-len('.duckdb')] if filename.endswith('.duckdb') else filename
                resolved = f"{base}/{stem}.layer.{layer}.{order}.parquet"
        cache[cache_key] = resolved
        return resolved

    def _layer_source_for_gene_filter(self, layer: str, order: str = 'by_gene') -> str:
        """Return a SQL ``FROM`` expression yielding ``(cell_id, gene_id, value)``.

        For Parquet-backed datasets the by-gene parquet is sorted by gene_id, making
        gene-filter queries 4-100× faster than the by-cell ordering.  For legacy
        in-DuckDB datasets we return the ``__layer__<safe>`` table name directly so
        callers that do ``WHERE gene_id IN (...)`` continue to work.

        The parquet location comes from ``_layer_parquet_path`` (the duckdb's
        own directory), never from the persisted ``layer__`` view.

        Args:
            layer: Layer key (e.g. 'X', 'counts').
            order: 'by_gene' (default) or 'by_cell' sidecar.

        Returns:
            A SQL expression suitable for use in ``FROM <expr>``, either a
            ``read_parquet('...')`` call (Parquet-backed) or a quoted table name
            (legacy).
        """
        safe = ''.join(c if c.isalnum() else '_' for c in layer)
        sidecar = self._layer_parquet_path(layer, order)
        if sidecar is not None:
            # Escape single quotes in the path (SQL string-literal rules)
            # so a dataset in a directory named e.g. `O'Brien2025` still
            # produces a valid SELECT.
            escaped = sidecar.replace("'", "''")
            return f"read_parquet('{escaped}')"
        # Fallback: legacy in-DuckDB table
        self._require_layer(layer)
        return f'"__layer__{safe}"'

    def _layer_source_with_names(self, layer: str, order: str = 'by_gene') -> str:
        """Return a SQL ``FROM`` expression yielding ``(cell_name, gene_name, value)``.

        Portable across hosts: resolves the parquet sidecar from the duckdb's
        OWN location at query time (never the host-absolute path baked into
        the persisted view). This replicates the persisted ``layer__<name>``
        view's join; every served query that needs names goes through here
        instead of ``FROM layer__X``. Falls back to the persisted view only for
        legacy in-DuckDB datasets with no sidecar, where the view wraps the
        local ``__layer__`` table and carries no path.
        """
        safe = ''.join(c if c.isalnum() else '_' for c in layer)
        sidecar = self._layer_parquet_path(layer, order)
        if sidecar is not None:
            escaped = sidecar.replace("'", "''")
            # Predicate pushdown: DuckDB pushes WHERE gene_name = ? and
            # WHERE cell_name = ? down into the JOINs on __genes/__cells,
            # so a gene-filter query only touches the matching gene's rows
            # in the by_gene parquet.
            return (
                f"(SELECT c.cell_name, g.gene_name, l.value "
                f"FROM read_parquet('{escaped}') l "
                f"JOIN __cells c ON l.cell_id = c.cell_id "
                f"JOIN __genes g ON l.gene_id = g.gene_id)"
            )
        self._require_layer(layer)
        return f'"layer__{safe}"'

    def require_expression(self) -> List[str]:
        """The dataset's layers (``layer__<name>`` views and legacy ``__layer__<name>`` tables without a
        view); raises ``NoExpressionLayersError`` when there are none."""
        known = getattr(self, '_known_layers', None)
        if known is None:
            names = [row[0] for row in self._conn.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_name LIKE 'layer%' OR table_name LIKE '\\_\\_layer%' ESCAPE '\\'").fetchall()]
            found = set()
            for name in names:
                if name.startswith('__layer__'):
                    found.add(name[len('__layer__'):])
                elif name.startswith('layer__'):
                    found.add(name[len('layer__'):])
            known = sorted(item for item in found if item)
            self._known_layers = known
        if not known:
            raise NoExpressionLayersError(
                'dataset has no expression layers: it was converted without any '
                '(layers_include is empty in its .md), so it has no gene expression to query')
        return known

    def _require_layer(self, layer: str) -> None:
        """Refuse a layer the dataset lacks before a query names its missing table.

        Called only where no parquet sidecar was found, so served queries on
        current datasets never pay for it. Without this a dataset converted
        with an empty ``layers_include`` answered every expression query with a
        DuckDB catalog error (a 500 in ant-serve).

        Raises:
            NoExpressionLayersError: the dataset has no expression layer at all.
            LayerUnavailableError: other layers exist, but not this one.
        """
        known = self.require_expression()
        safe =''.join(character if character.isalnum() else '_' for character in layer)
        if safe not in known and layer not in known:
            # layer__X_by_gene / _by_cell are views of layer X, not layers of their own
            names = [name for name in known
                     if not any(name == base + suffix for base in known for suffix in ('_by_gene', '_by_cell'))]
            raise LayerUnavailableError(
                f"layer '{layer}' is not in this dataset (available: {', '.join(names)})")

    # Ordered candidates for a "human-readable symbol" column in __varcat,
    # searched when __genes.gene_name looks like Ensembl. Mirrors the
    # autodetect in ``bin/annot/ant-aucell``.
    _SYMBOL_COLUMN_CANDIDATES = (
        'feature_name', 'gene_symbol', 'Symbol', 'gene_symbols',
        'symbol', 'hgnc_symbol', 'mgi_symbol',
    )

    def _looks_like_ensembl(self, sample_size: int = 200) -> bool:
        """Return True when ``__genes.gene_name`` predominantly holds Ensembl IDs.

        Samples up to ``sample_size`` rows and returns True when at least half
        of the observed values start with ``ENSG``/``ENSMUS`` (human/mouse).
        Uses gene_id ordering so the sample is deterministic.
        """
        rows = self._conn.execute(
            "SELECT gene_name FROM __genes ORDER BY gene_id LIMIT ?",
            [int(sample_size)],
        ).fetchall()
        if not rows:
            return False
        n_ensembl = sum(
            1 for (name,) in rows
            if isinstance(name, str) and (name.startswith('ENSG') or name.startswith('ENSMUS'))
        )
        return n_ensembl / len(rows) >= 0.5

    def _find_symbol_column(self) -> Optional[str]:
        """Return the first available __varcat column that holds gene symbols.

        Returns None when __varcat does not exist or contains none of the
        candidate columns.
        """
        rows = self._conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = '__varcat'"
        ).fetchall()
        available = {name for (name,) in rows}
        if not available:
            return None
        for cand in self._SYMBOL_COLUMN_CANDIDATES:
            if cand in available:
                return cand
        return None

    def _resolve_symbols_to_gene_ids(
        self, symbols: List[str]
    ) -> Tuple[Dict[str, int], Optional[str]]:
        """Map gene symbols → gene_ids, transparently handling Ensembl-indexed DBs.

        First tries the direct ``__genes.gene_name`` match. When the direct
        match yields no hits AND ``__genes.gene_name`` looks Ensembl AND a
        symbol column exists in ``__varcat``, retries via ``__varcat`` (case-
        insensitive on the symbol column).

        Args:
            symbols: Gene symbols to resolve.

        Returns:
            Tuple of (map from input symbol to gene_id, resolution route).
            Route ∈ ``{'gene_name', 'varcat:<column>', None}``. Missing
            symbols are absent from the map.
        """
        if not symbols:
            return {}, None

        placeholders = ', '.join('?' for _ in symbols)
        direct_rows = self._conn.execute(
            f"SELECT gene_name, gene_id FROM __genes WHERE gene_name IN ({placeholders})",
            symbols,
        ).fetchall()
        if direct_rows:
            return {name: gid for name, gid in direct_rows}, 'gene_name'

        # Ensembl fallback via __varcat.<symbol_column>.
        if not self._looks_like_ensembl():
            return {}, None
        symbol_column = self._find_symbol_column()
        if symbol_column is None:
            return {}, None
        upper_placeholders = ', '.join('?' for _ in symbols)
        varcat_rows = self._conn.execute(
            f"SELECT UPPER({safe_ident(symbol_column)}) AS sym, gene_id "
            f"FROM __varcat "
            f"WHERE UPPER({safe_ident(symbol_column)}) IN ({upper_placeholders})",
            [s.upper() for s in symbols],
        ).fetchall()
        if not varcat_rows:
            return {}, f'varcat:{symbol_column}'
        upper_map: Dict[str, int] = {}
        for sym_upper, gid in varcat_rows:
            upper_map.setdefault(sym_upper, gid)
        found: Dict[str, int] = {}
        for original in symbols:
            hit = upper_map.get(original.upper())
            if hit is not None:
                found[original] = hit
        return found, f'varcat:{symbol_column}'

    def _scored_cell_tables(self, cell_ids: Sequence[int], layer_source: str) -> Tuple[str, str]:
        """TEMP tables for scoring a cell subset: (expression bins table, cells source SQL).

        The bins are ``__gene_bins`` rebuilt from the subset only (per gene the
        mean over the subset cells that express it, 25 ``NTILE`` bins; ties
        broken by gene_id so the bins are reproducible). Cached per subset and
        layer source for the life of the connection, so a catalog of modules
        scored on one subset builds them once.
        """
        ids = np.unique(np.asarray(cell_ids, dtype='int64'))
        digest = hashlib.sha1(ids.tobytes() + layer_source.encode()).hexdigest()[:16]
        cache = self.__dict__.setdefault('_subset_tables', {})
        if digest not in cache:
            cells_table, bins_table = f'__score_cells_{digest}', f'__score_bins_{digest}'
            self._conn.register(f'{cells_table}_df', pd.DataFrame({'cell_id': ids}))
            self._conn.execute(f'CREATE OR REPLACE TEMP TABLE {cells_table} AS SELECT * FROM {cells_table}_df')
            self._conn.unregister(f'{cells_table}_df')
            self._conn.execute(f"""
                CREATE OR REPLACE TEMP TABLE {bins_table} AS
                WITH gene_means AS (
                    SELECT g.gene_id, COALESCE(AVG(l.value), 0.0) AS mean_expr
                    FROM __genes g
                    LEFT JOIN (
                        SELECT v.gene_id, v.value FROM {layer_source} v
                        JOIN {cells_table} sc ON v.cell_id = sc.cell_id
                    ) l USING (gene_id)
                    GROUP BY g.gene_id
                )
                SELECT gene_id, mean_expr,
                       NTILE(25) OVER (ORDER BY mean_expr, gene_id) AS expr_bin
                FROM gene_means
            """)
            cache[digest] = (bins_table,
                             f'(SELECT c.cell_id, c.cell_name FROM __cells c JOIN {cells_table} s '
                             f'ON c.cell_id = s.cell_id)')
        return cache[digest]

    def score_module(
        self,
        module_genes: List[str],
        layer: str = 'X',
        n_control: int = 100,
        seed: int = 42,
        cell_ids: Optional[Sequence[int]] = None,
    ) -> Tuple[pd.DataFrame, Dict[str, Any]]:
        """Compute per-cell module scores (Scanpy score_genes equivalent).

        For each cell, score = mean(module genes) - mean(control genes),
        where control genes are sampled from the same expression bins as
        the module genes (using __gene_bins built by ant-duckdb-check).

        Ensembl-indexed duckdbs (``__genes.gene_name`` holds ENSG… IDs) are
        handled transparently: when a direct ``gene_name`` match yields
        nothing, the resolver retries via ``__varcat.feature_name`` (or the
        next available symbol column).

        Args:
            module_genes: List of gene symbols in the module.
            layer: Expression layer (default 'X'). Must be log-normalized.
            n_control: Control genes sampled per expression bin (default 100).
            seed: Integer seed for reproducible control gene selection.
            cell_ids: Score only these cells (``__cells.cell_id``). scanpy
                ``score_genes`` draws its control genes from the expression of
                the cells it scores, so the bins are rebuilt from these cells by
                ``module_scoring.score_module_on_cells`` (mean over all scored
                cells, 25 bins). ``None`` (default) scores every cell with the
                stored ``__gene_bins``.

        Returns:
            Tuple of (scores_df, meta_dict). ``scores_df`` has columns
            ``[cell_name, module_score]``. ``meta_dict`` has keys
            ``genes_found``, ``genes_missing``, ``n_control_genes``, and
            ``gene_resolution`` (``'gene_name'`` | ``'varcat:<col>'`` | ``None``).

        Raises:
            ValueError: If no module genes can be resolved to gene_ids.
        """
        if cell_ids is not None:
            # scanpy bins over the scored cells: sum / number of scored cells, not the mean over the expressing
            # cells (GitLab #11). One implementation, shared with ant-score-ext.
            from module_scoring import score_module_on_cells  # noqa: PLC0415
            return score_module_on_cells(self, module_genes, cell_ids, layer=layer, n_control=n_control, seed=seed)
        self.require_gene_bins()

        found_map, resolution = self._resolve_symbols_to_gene_ids(module_genes)
        genes_found = [g for g in module_genes if g in found_map]
        genes_missing = [g for g in module_genes if g not in found_map]

        if not genes_found:
            raise ValueError(
                f"None of the module genes found in database: {module_genes}"
            )

        gene_id_list = ', '.join(str(found_map[g]) for g in genes_found)
        # score_module is always a gene-centric query (filter by gene_id) so
        # we use the by-gene view for Parquet-backed datasets.
        layer_source = self._layer_source_for_gene_filter(layer)
        if cell_ids is None:
            bins_table = '__gene_bins'
            cells_source = '__cells'
        else:
            bins_table, cells_source = self._scored_cell_tables(cell_ids, layer_source)

        # Count control genes that will be selected
        n_control_genes = self._conn.execute(f"""
            SELECT COUNT(*) FROM (
                SELECT gb.gene_id,
                       ROW_NUMBER() OVER (
                           PARTITION BY gb.expr_bin
                           ORDER BY md5(CAST(gb.gene_id AS VARCHAR) || CAST({seed} AS VARCHAR))
                       ) AS rn
                FROM {bins_table} gb
                WHERE gb.expr_bin IN (
                    SELECT DISTINCT expr_bin FROM {bins_table}
                    WHERE gene_id IN ({gene_id_list})
                )
                AND gb.gene_id NOT IN ({gene_id_list})
            ) WHERE rn <= {n_control}
        """).fetchone()[0]

        # Compute per-cell module scores
        scores_df = self._conn.execute(f"""
            WITH control AS (
                SELECT gene_id FROM (
                    SELECT
                        gb.gene_id,
                        ROW_NUMBER() OVER (
                            PARTITION BY gb.expr_bin
                            ORDER BY md5(CAST(gb.gene_id AS VARCHAR) || CAST({seed} AS VARCHAR))
                        ) AS rn
                    FROM {bins_table} gb
                    WHERE gb.expr_bin IN (
                        SELECT DISTINCT expr_bin
                        FROM {bins_table}
                        WHERE gene_id IN ({gene_id_list})
                    )
                    AND gb.gene_id NOT IN ({gene_id_list})
                )
                WHERE rn <= {n_control}
            ),
            n_control_total AS (
                SELECT COUNT(*) AS n FROM control
            ),
            module_avg AS (
                -- SUM/n_genes (not AVG) because sparse storage omits zeros
                SELECT cell_id,
                       SUM(value) / {len(genes_found)}.0 AS m
                FROM {layer_source}
                WHERE gene_id IN ({gene_id_list})
                GROUP BY cell_id
            ),
            control_avg AS (
                SELECT cell_id,
                       SUM(value) / (SELECT n FROM n_control_total)::DOUBLE AS c
                FROM {layer_source}
                WHERE gene_id IN (SELECT gene_id FROM control)
                GROUP BY cell_id
            )
            -- Every scored cell gets a score: a cell with no nonzero module or
            -- control expression scores 0 - 0 = 0 (sparse storage omits zeros).
            SELECT
                cl.cell_name,
                COALESCE(ma.m, 0.0) - COALESCE(ca.c, 0.0) AS module_score
            FROM {cells_source} cl
            LEFT JOIN module_avg  ma ON cl.cell_id = ma.cell_id
            LEFT JOIN control_avg ca ON cl.cell_id = ca.cell_id
            ORDER BY cl.cell_id
        """).fetchdf()

        meta = {
            'genes_found': genes_found,
            'genes_missing': genes_missing,
            'n_control_genes': int(n_control_genes),
            'gene_resolution': resolution,
        }
        return scores_df, meta

    def execute_sql(self, query: str, limit: Optional[int] = None) -> pd.DataFrame:
        """
        Execute raw SQL query

        Args:
            query: SQL query
            limit: Optional limit to append

        Returns:
            DataFrame with results
        """

        if limit and 'LIMIT' not in query.upper():
            query = f"{query} LIMIT {limit}"

        df = self._conn.execute(query).fetchdf()
        return df


# ---------------------------------------------------------------------------
# AnnotationWriter — incremental obs column additions via ALTER TABLE
# ---------------------------------------------------------------------------
#
# Tracks added columns in a `__pending_cols` table so that ant-merge-h5ad can
# later sync them back into the h5ad. See doc/DESIGN_annotation_updates.md.
#
# Annotator names for `annotator` field — KEEP IN SYNC with ant-convert's
# discard-pending guard and with ant-merge-h5ad's audit:
#   'ant-score', 'ant-annotate', 'ant-starcat'

_ANNO_COL_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*(::[A-Za-z_][A-Za-z0-9_]*)*$')


def _validate_anno_col_name(col_name: str) -> None:
    """Annotator-created columns must be one or more bare identifiers
    (letters, digits, underscores; start with letter/underscore) joined by
    the ``::`` separator. Existing fleet columns follow the legacy
    ``<study>::<experiment>::<module>`` naming (e.g.
    ``Sierksma2025::WGCNA::Black_Mito``); we keep quoting via ``safe_ident``
    in every SQL path, so ``::`` is safe."""
    if not isinstance(col_name, str) or not _ANNO_COL_RE.fullmatch(col_name):
        raise ValueError(
            f"Annotation column name must match {_ANNO_COL_RE.pattern!r} "
            f"(bare identifier or ``::``-joined identifiers); got {col_name!r}"
        )
    if col_name.lower() in {'cell_id', 'cell_name', 'gene_id', 'gene_name'}:
        raise ValueError(f"Reserved column name: {col_name!r}")


class AnnotationWriterError(Exception):
    """Raised by AnnotationWriter for any contract violation."""


def _post_ant_serve(
    base_url: Optional[str],
    path: str,
    *,
    timeout: float = 35.0,
    on_failure: Literal['raise', 'warn', 'ignore'] = 'raise',
) -> Optional[Dict[str, Any]]:
    """POST to ant-serve and return the parsed JSON response.

    Returns None when `on_failure != 'raise'` and the call fails (server
    down, network error, etc). Re-raises AnnotationWriterError on failure
    when `on_failure == 'raise'`.

    The ``coordinate`` config switch (see config.get_coordinate_mode) shapes
    this: ``never`` skips the call entirely; ``auto`` downgrades an
    unreachable server (no HTTP response at all) to a warning, because a
    batch node simply has no server; ``always`` makes every failure raise.
    """
    from config import get_coordinate_mode  # noqa: PLC0415  (avoid import cycle)
    mode = get_coordinate_mode()
    if mode == 'never':
        return None
    if mode == 'always':
        on_failure = 'raise'
    from config import api_call_allowed  # noqa: PLC0415
    if base_url and not api_call_allowed(base_url):
        return None     # api_url: off, this host has no api (one line said so)
    if not base_url:
        if on_failure == 'raise':
            raise AnnotationWriterError(f"no ant_serve_url given")
        return None
    # Normalize: strip any trailing slashes from base, ensure path has one
    # leading slash. This makes `_post_ant_serve('http://h/api/', '/admin/x')`
    # and `_post_ant_serve('http://h/api',  '/admin/x')` both produce
    # `http://h/api/admin/x` with no double slashes.
    url = base_url.rstrip('/') + '/' + path.lstrip('/')
    from config import internal_auth_headers  # noqa: PLC0415
    headers = {'Content-Length': '0', **internal_auth_headers()}
    req = urllib.request.Request(url, method='POST', headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            try:
                return json.loads(body.decode())
            except Exception:
                return {'ok': True, 'raw': body[:200]}
    except urllib.error.URLError as exc:
        msg = f"POST {url} failed: {exc}"
        unreachable = not isinstance(exc, urllib.error.HTTPError)
        if mode == 'auto' and unreachable and on_failure == 'raise':
            print(f"  ⚠ no ant-serve reachable at {base_url}; continuing "
                  f"without coordination (coordinate=auto)")
            return None
        if on_failure == 'raise':
            raise AnnotationWriterError(msg)
        if on_failure == 'warn':
            print(f"  ⚠ {msg}")
        return None


class AnnotationWriter:
    """Context manager for adding obs columns to a duckdb via ALTER TABLE.

    Use as:

        with AnnotationWriter(duckdb_path, annotator='ant-score',
                              run_id='ws-c1d2', catalog='WGCNA_M3') as w:
            w.add_numerical('module_score_M3', series)  # series.index = cell_name
            w.add_categorical('Identity_Label', other_series)
            w.commit()

    The with-block is one DuckDB transaction: on exception, or on exit
    without `.commit()`, added columns, overwritten values, view rebuilds and
    __pending_cols rows are all rolled back.

    Locking: a cooperative flock on `<duckdb>.lock` prevents two writers.
    DuckDB does not let a second process open a file read/write while
    another process (ant-serve) holds it open read-only, so the writer asks
    ant-serve to close the file first (POST /admin/release/{db_id}) and to
    reopen it afterwards (/admin/restore). With no ant-serve reachable the
    open fails while any other process holds the file.

    Refuses to open if `<duckdb>.rebuilding` sidecar exists (set by ant-convert).
    """

    LOCK_TIMEOUT_SECONDS = 30

    def __init__(
        self,
        duckdb_path: Path,
        *,
        annotator: str,
        run_id: str,
        catalog: Optional[str] = None,
        db_id: Optional[str] = None,
        ant_serve_url: Optional[str] = None,
        verbatim_names: bool = False,
    ):
        """
        Args:
            verbatim_names: Accept the author's own obs column names (spaces,
                hyphens, ...) instead of bare identifiers; they are always
                double-quoted. For ``ant-restore-obs``, which restores columns
                that already exist under such names in the h5ad.
            duckdb_path: Path to the dataset's .duckdb file
            annotator:   Tool name (e.g. 'ant-score', 'ant-starcat')
            run_id:      Unique per-invocation id (for rollback / audit)
            catalog:     Optional catalog tag (e.g. 'MICROGLIA_V1')
            db_id:       If given together with ant_serve_url, the writer will
                         POST /admin/release/{db_id} when it gets a
                         "Conflicting lock" error from DuckDB, then retry.
            ant_serve_url: Base URL of a running ant-serve (e.g.
                         'http://localhost:8080/api'). Used together with
                         db_id to negotiate writer-vs-server lock contention.
        """
        # Slave-mode gate. Any AnnotationWriter creates a r/w handle on the
        # duckdb and would be overwritten on the next sync-pull. Refuse at
        # construction so the caller fails fast with a clear message.
        # Local import to avoid a cycle on module import.
        from config import is_slave  # noqa: PLC0415
        if is_slave():
            raise AnnotationWriterError(
                f"refusing to open {duckdb_path} for write — this deployment "
                f"is configured as a slave (sync_policy.role=slave in "
                f"anthive.yaml). Annotation writes happen on the primary."
            )

        self.duckdb_path = Path(duckdb_path)
        # A dataset copied from another site is never written here (doc/DESIGN_multi_bucket.md), checked
        # before any file is opened.
        from storage import copy_refusal  # noqa: PLC0415
        copied = copy_refusal(self.duckdb_path)
        if copied:
            raise AnnotationWriterError(f"refusing to open {self.duckdb_path}: {copied}")
        if not self.duckdb_path.exists():
            raise AnnotationWriterError(f"duckdb not found: {self.duckdb_path}")
        self.verbatim_names = verbatim_names
        self.annotator = annotator
        self.run_id = run_id
        self.catalog = catalog
        self.db_id = db_id
        self.ant_serve_url = ant_serve_url.rstrip('/') if ant_serve_url else None
        # Load the .md's api: config so view rebuilds preserve the current
        # rename+hide. A missing .md (fresh ingest) is the no-op config; an
        # .md that exists but does not parse refuses the write: a rebuild
        # from the empty config would publish obs_hidden columns (#10).
        try:
            self.api_config = _load_api_config_for(self.duckdb_path, strict=True)
        except Exception as exc:
            raise AnnotationWriterError(
                f"cannot read the api: section of {self.duckdb_path.with_suffix('.md').name} "
                f"({exc}); refusing to write, the view rebuild would drop its hides and renames. "
                f"Fix the .md first."
            ) from exc
        self.store_root = _store_root_for(self.duckdb_path)
        self.lock_path = self.duckdb_path.with_suffix(self.duckdb_path.suffix + '.lock')
        self.rebuilding_path = self.duckdb_path.with_suffix(
            self.duckdb_path.suffix + '.rebuilding'
        )
        self._lock_fd = None
        self._conn: Optional[duckdb.DuckDBPyConnection] = None
        self._released_db = False  # True if we POSTed /admin/release/...
        # Track (col_name, target_table) for each column added in this txn,
        # for rollback. Cleared on commit().
        self._txn_cols: List[Tuple[str, str]] = []
        # Value writes and view rebuilds wait for commit(): DuckDB refuses an
        # ALTER TABLE after an UPDATE of the same table in one transaction
        # (TransactionException at COMMIT), so every ADD COLUMN of the block
        # runs first and the UPDATEs after (GitLab #9).
        self._queued_updates: List[Tuple[str, Any]] = []
        self._touched_views: List[str] = []
        self._committed = False
        self._in_transaction = False

    # --------- context management ---------

    def __enter__(self) -> "AnnotationWriter":
        if self.rebuilding_path.exists():
            raise AnnotationWriterError(
                f"{self.duckdb_path.name} is being rebuilt by ant-convert "
                f"(sentinel: {self.rebuilding_path}). Refusing to open."
            )
        self._acquire_lock()
        try:
            # again under the lock: ant-convert may have set the sentinel
            # between the check above and the flock (GitLab #8)
            if self.rebuilding_path.exists():
                raise AnnotationWriterError(
                    f"{self.duckdb_path.name} is being rebuilt by ant-convert "
                    f"(sentinel: {self.rebuilding_path}). Refusing to open."
                )
            self._conn = self._open_with_release_retry()
            self._ensure_pending_table()
            # One transaction for the whole with-block: ADD COLUMN, UPDATE,
            # view rebuilds and __pending_cols rows land together or not at
            # all (DuckDB DDL is transactional). A crash before commit()
            # leaves the duckdb exactly as it was.
            self._conn.execute("BEGIN TRANSACTION")
            self._in_transaction = True
        except Exception:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None
            self._release_lock()
            raise
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        try:
            if exc_type is not None or not self._committed:
                # Either an exception was raised, or the user never called
                # commit() → rollback whatever we added in this transaction.
                self._rollback_txn()
        finally:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None
            # If we asked ant-serve to release the db, restore it now so
            # subsequent /databases/<db_id>/* requests work again.
            if self._released_db:
                _post_ant_serve(
                    self.ant_serve_url, f'/admin/restore/{self.db_id}',
                    on_failure='warn',
                )
                self._released_db = False
            self._release_lock()

    # --------- DuckDB open with release-retry ---------

    def _open_with_release_retry(self):
        """Open the duckdb r/w. If we hit DuckDB's cross-process lock error,
        attempt to coordinate with ant-serve once and retry.

        A duckdb that shares its inode with another name (an archived version under ``_versions/`` is a hard
        link of the current files) is copied to its own inode first (``durable_io.break_hard_link``),
        and ant-serve is asked to let go of the old inode so it reopens the new one after the write."""
        from durable_io import break_hard_link  # noqa: PLC0415
        if break_hard_link(self.duckdb_path) and self.ant_serve_url and self.db_id and not self._released_db:
            _post_ant_serve(self.ant_serve_url, f'/admin/release/{self.db_id}', on_failure='warn')
            self._released_db = True
        try:
            return duckdb.connect(str(self.duckdb_path), read_only=False)
        except duckdb.IOException as exc:
            if 'Conflicting lock' not in str(exc):
                raise
            # Could be ant-serve holding the file. Try to coordinate.
            if not self.ant_serve_url or not self.db_id:
                raise AnnotationWriterError(
                    f"DuckDB lock conflict on {self.duckdb_path.name}, and no "
                    f"(db_id, ant_serve_url) given for coordination. Stop "
                    f"ant-serve manually, or pass db_id + ant_serve_url to "
                    f"AnnotationWriter.\n\nOriginal error: {exc}"
                )
            print(f"  ⚠ DuckDB lock held — asking ant-serve to release {self.db_id}…")
            result = _post_ant_serve(
                self.ant_serve_url, f'/admin/release/{self.db_id}',
                on_failure='raise',
            )
            if not (result and result.get('ok')):
                raise AnnotationWriterError(
                    f"ant-serve release of {self.db_id!r} did not succeed: {result}"
                )
            self._released_db = True
            # Retry once
            try:
                return duckdb.connect(str(self.duckdb_path), read_only=False)
            except duckdb.IOException as exc2:
                # Best-effort cleanup of the eviction we set
                _post_ant_serve(
                    self.ant_serve_url, f'/admin/restore/{self.db_id}',
                    on_failure='ignore',
                )
                self._released_db = False
                raise AnnotationWriterError(
                    f"DuckDB still locked after ant-serve release: {exc2}"
                )

    # --------- locking ---------

    def _acquire_lock(self) -> None:
        # duckdb_lock: the inode check after the flock makes removing the anchor file on release safe
        import duckdb_lock  # noqa: PLC0415
        try:
            self._lock_fd = duckdb_lock.acquire(self.lock_path, self.LOCK_TIMEOUT_SECONDS)
        except duckdb_lock.LockBusy:
            self._lock_fd = None
            raise AnnotationWriterError(
                f"Could not acquire lock on {self.lock_path} within "
                f"{self.LOCK_TIMEOUT_SECONDS}s — another writer is active."
            )

    def _release_lock(self) -> None:
        import duckdb_lock  # noqa: PLC0415
        handle, self._lock_fd = self._lock_fd, None
        duckdb_lock.release(handle, self.lock_path)     # unlinks the anchor while still holding it

    # --------- schema bootstrap ---------

    def _ensure_pending_table(self) -> None:
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS __pending_cols (
                col_name      VARCHAR PRIMARY KEY,
                target_table  VARCHAR NOT NULL,
                kind          VARCHAR NOT NULL,
                added_at      TIMESTAMP NOT NULL,
                annotator     VARCHAR NOT NULL,
                run_id        VARCHAR NOT NULL,
                catalog       VARCHAR,
                source_hash   VARCHAR
            )
        """)

    # --------- public API ---------

    def add_numerical(
        self,
        col_name: str,
        values: pd.Series,
        *,
        source_hash: Optional[str] = None,
        on_conflict: Literal['fail', 'overwrite'] = 'fail',
        record_pending: bool = True,
    ) -> None:
        """Add a DOUBLE obs column. `values.index` must be cell_name.

        ``record_pending=False`` skips the ``__pending_cols`` row, for columns
        that already exist in the h5ad (``ant-restore-obs``): nothing is left
        for ``ant-merge-h5ad`` to write back.
        """
        self._add_column(
            col_name=col_name,
            values=values,
            target='obsnum',
            sql_type='DOUBLE',
            kind='num',
            on_conflict=on_conflict,
            source_hash=source_hash,
            record_pending=record_pending,
        )

    def add_categorical(
        self,
        col_name: str,
        values: pd.Series,
        *,
        source_hash: Optional[str] = None,
        on_conflict: Literal['fail', 'overwrite'] = 'fail',
        max_cardinality: int = 10000,
        record_pending: bool = True,
    ) -> None:
        """Add a VARCHAR obs column. `values.index` must be cell_name.

        Refuses if non-null cardinality exceeds `max_cardinality` (default 10k)
        — protects against accidentally writing cell-id-like columns.
        """
        non_null = values.dropna()
        n_unique = non_null.nunique()
        if n_unique > max_cardinality:
            raise AnnotationWriterError(
                f"Categorical '{col_name}' has {n_unique:,} unique values "
                f"(>{max_cardinality:,} limit). Refusing as likely cell-id-like."
            )
        self._add_column(
            col_name=col_name,
            values=values,
            target='obscat',
            sql_type='VARCHAR',
            kind='cat',
            on_conflict=on_conflict,
            source_hash=source_hash,
            record_pending=record_pending,
        )

    def add_frame(
        self,
        frame: pd.DataFrame,
        kinds: Dict[str, str],
        *,
        source_hash: Optional[str] = None,
        on_conflict: Literal['fail', 'overwrite'] = 'fail',
        overwrite: Sequence[str] = (),
        max_cardinality: int = 10000,
        record_pending: bool = True,
        memory_limit: str = '2GB',
        threads: int = 2,
    ) -> None:
        """Add several obs columns at once from a frame with a ``cell_id`` column (one row per cell to set).

        The bulk path of :meth:`add_numerical` / :meth:`add_categorical` for large tables (obs-columns
        deposits): one ``ALTER TABLE ... ADD COLUMN`` per new column and ONE ``UPDATE ... FROM`` per target
        table over the registered frame, so memory stays near the frame's own size (a categorical column can be
        a pandas Categorical). ``kinds``: column -> ``num`` or ``cat``. Columns in ``overwrite`` (or every column
        with ``on_conflict='overwrite'``) may exist and get the frame's values (cells the frame leaves out keep
        theirs; a NaN or None sets NULL). Same transaction, ``__pending_cols``, view rebuild and lock as the
        single-column methods.
        """
        if self._conn is None:
            raise AnnotationWriterError("Writer not entered (use `with`).")
        if self._committed:
            raise AnnotationWriterError("Writer already committed.")
        if 'cell_id' not in frame.columns:
            raise AnnotationWriterError("add_frame needs a cell_id column")
        columns = [name for name in frame.columns if name != 'cell_id']
        if set(columns) != set(kinds) or any(kind not in ('num', 'cat') for kind in kinds.values()):
            raise AnnotationWriterError("kinds must name every value column as num or cat")
        for name in columns:
            _validate_anno_col_name(name)
            if kinds[name] == 'cat':
                distinct = frame[name].nunique(dropna=True)
                if distinct > max_cardinality:
                    raise AnnotationWriterError(
                        f"Categorical '{name}' has {distinct:,} unique values (>{max_cardinality:,} limit). "
                        f"Refusing as likely cell-id-like.")
        # this connection only (never persisted): DuckDB's default, 80% of RAM and every core, let one bulk
        # UPDATE of 5 million cells x 40 columns take 10 GB
        self._conn.execute(f"SET memory_limit = '{memory_limit}'")
        self._conn.execute(f"SET threads = {int(threads)}")
        self._conn.register('temp_frame', frame)
        try:
            unknown = self._conn.execute(
                "SELECT count(*) FROM temp_frame f ANTI JOIN __cells c ON f.cell_id = c.cell_id").fetchone()[0]
            if unknown:
                raise AnnotationWriterError(f"{unknown:,} cell_ids of the frame are not in __cells")
            for kind, target, sql_type in (('num', 'obsnum', 'DOUBLE'), ('cat', 'obscat', 'VARCHAR')):
                names = [name for name in columns if kinds[name] == kind]
                if not names:
                    continue
                table = f"__{target}"
                if not self._table_exists(table):
                    self._conn.execute(f"CREATE TABLE {safe_ident(table)} (cell_id INTEGER PRIMARY KEY)")
                    self._conn.execute(f"INSERT INTO {safe_ident(table)} SELECT cell_id FROM __cells")
                existing = {name.lower(): name for name in self._column_names(table)}
                for name in names:
                    if name.lower() in existing:
                        if on_conflict != 'overwrite' and name not in overwrite:
                            raise AnnotationWriterError(
                                f"Column '{name}' already exists in {table}; pass on_conflict='overwrite' to replace.")
                        if existing[name.lower()] != name:
                            raise AnnotationWriterError(
                                f"Column '{name}' exists as '{existing[name.lower()]}' in {table}; a replacement "
                                f"keeps the exact name")
                        continue
                    self._conn.execute(f"ALTER TABLE {safe_ident(table)} ADD COLUMN {self._ident(name)} {sql_type}")
                    self._txn_cols.append((name, target))
                cast = 'DOUBLE' if kind == 'num' else 'VARCHAR'
                assignments = ', '.join(f"{self._ident(name)} = CAST(f.{self._ident(name)} AS {cast})"
                                        for name in names)
                self._queued_updates.append(('frame', (table, assignments, frame)))
                if record_pending:
                    for name in names:
                        self._record_pending(name, target, kind, source_hash)
                self._touch_view(target)
        finally:
            self._conn.unregister('temp_frame')

    def commit(self) -> None:
        """Write the queued values, rebuild the touched views, then COMMIT the
        with-block's transaction and seal the writer."""
        if self._committed:
            return
        if self._conn is None:
            raise AnnotationWriterError("Writer not entered (use `with`).")
        try:
            self._flush()
        except ObsViewClashError as exc:
            # The tools catch AnnotationWriterError only; a clash is a refused write like any other
            # (the with-block rolls the transaction back).
            raise AnnotationWriterError(f"{self.duckdb_path.name}: write refused, {exc}") from exc
        if self._in_transaction:
            try:
                self._conn.execute("COMMIT")
            except Exception as exc:
                # DuckDB aborts the transaction on a failed COMMIT; nothing of
                # the block was written, so there is nothing to undo by hand.
                self._in_transaction = False
                self._txn_cols = []
                try:
                    self._conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise AnnotationWriterError(
                    f"COMMIT of {self.duckdb_path.name} failed, nothing was written: {exc}"
                ) from exc
            self._in_transaction = False
        self._txn_cols = []
        self._committed = True

    def _flush(self) -> None:
        """Run the queued UPDATEs (after every ADD COLUMN of the block) and
        rebuild the views the block touched."""
        queued, self._queued_updates = self._queued_updates, []
        for op, payload in queued:
            if op == 'frame':
                table, assignments, frame = payload
                self._conn.register('temp_frame', frame)
                try:
                    self._conn.execute(f"UPDATE {safe_ident(table)} t SET {assignments} FROM temp_frame f "
                                       f"WHERE t.cell_id = f.cell_id")
                finally:
                    self._conn.unregister('temp_frame')
            else:
                table, col_name, frame = payload
                self._conn.register('temp_anno', frame)
                try:
                    self._conn.execute(
                        f"UPDATE {safe_ident(table)} t "
                        f"SET {self._ident(col_name)} = ta.val "
                        f"FROM temp_anno ta WHERE t.cell_id = ta.cell_id"
                    )
                finally:
                    self._conn.unregister('temp_anno')
        touched, self._touched_views = self._touched_views, []
        if touched:
            # Rebuild both views: a derive or computed facet in one view can
            # read a column of the other table (GitLab #10).
            for target in ('obsnum', 'obscat'):
                if self._table_exists(f"__{target}"):
                    self._refresh_view(target, f"__{target}")

    def _touch_view(self, target: str) -> None:
        if target not in self._touched_views:
            self._touched_views.append(target)

    # --------- internals ---------

    def _add_column(
        self,
        *,
        col_name: str,
        values: pd.Series,
        target: str,                # 'obsnum' | 'obscat'
        sql_type: str,              # 'DOUBLE' | 'VARCHAR'
        kind: str,                  # 'num' | 'cat'
        on_conflict: str,
        source_hash: Optional[str],
        record_pending: bool = True,
    ) -> None:
        if self._conn is None:
            raise AnnotationWriterError("Writer not entered (use `with`).")
        if self._committed:
            raise AnnotationWriterError("Writer already committed.")

        if self.verbatim_names:
            if (not isinstance(col_name, str) or not col_name.strip() or '\x00' in col_name
                    or col_name.lower() in {'cell_id', 'cell_name', 'gene_id', 'gene_name'}):
                raise AnnotationWriterError(f"Unusable column name: {col_name!r}")
        else:
            _validate_anno_col_name(col_name)

        underscore_table = f"__{target}"  # __obsnum / __obscat

        # --- cell_name alignment check ---
        cell_rows = self._conn.execute(
            "SELECT cell_id, cell_name FROM __cells"
        ).fetchall()
        cell_id_by_name = {row[1]: row[0] for row in cell_rows}
        valid_names = set(cell_id_by_name)

        provided = set(values.index.astype(str))
        extra = provided - valid_names
        if extra:
            sample = sorted(extra)[:5]
            raise AnnotationWriterError(
                f"{len(extra):,} cell_names in values are not in __cells "
                f"(sample: {sample})"
            )
        missing = valid_names - provided
        if missing:
            # Allowed but warned — those rows will be NULL.
            print(
                f"  ⚠ {col_name}: {len(missing):,}/{len(valid_names):,} cells "
                f"missing from values; will be NULL"
            )

        # --- type coercion ---
        if kind == 'num':
            try:
                values = values.astype('float64')
            except Exception as exc:
                raise AnnotationWriterError(
                    f"Cannot coerce '{col_name}' to float64: {exc}"
                )
        else:
            # Categorical → object/string, NaN → None
            values = values.astype('object')
            values = values.where(values.notna(), None)
            values = values.map(lambda v: str(v) if v is not None else None)

        # --- existing column check ---
        underscore_exists = self._table_exists(underscore_table)
        if underscore_exists:
            existing = self._column_names(underscore_table)
            # DuckDB identifiers are case-insensitive when unquoted, but the
            # __pending_cols PK is exact. Check both ways to be safe.
            existing_lower = {c.lower() for c in existing}
            if col_name in existing or col_name.lower() in existing_lower:
                if on_conflict == 'fail':
                    raise AnnotationWriterError(
                        f"Column '{col_name}' already exists in {underscore_table}; "
                        f"pass on_conflict='overwrite' to replace."
                    )
                if col_name not in existing:
                    # Same refusal as add_frame: the UPDATE would hit the
                    # stored column while __pending_cols records the new
                    # spelling, and pending_state_diagnosis would then
                    # report it missing and unrecorded.
                    stored = next(c for c in existing if c.lower() == col_name.lower())
                    raise AnnotationWriterError(
                        f"Column '{col_name}' exists as '{stored}' in {underscore_table}; "
                        f"a replacement keeps the exact name"
                    )
                # Overwrite path: skip ADD COLUMN, just UPDATE (at commit).
                self._update_values(underscore_table, col_name, values, cell_id_by_name)
                if record_pending:
                    self._record_pending(col_name, target, kind, source_hash)
                self._touch_view(target)
                return

        # --- ensure base table exists (first annotation of this kind) ---
        if not underscore_exists:
            self._create_obs_base_table(underscore_table, col_name, sql_type, cell_rows)
            self._txn_cols.append((col_name, target))
            self._touch_view(target)
            self._update_values(underscore_table, col_name, values, cell_id_by_name)
            if record_pending:
                self._record_pending(col_name, target, kind, source_hash)
            return

        # --- ALTER TABLE ADD COLUMN, then UPDATE ---
        safe_col = self._ident(col_name)
        try:
            self._conn.execute(
                f"ALTER TABLE {safe_ident(underscore_table)} "
                f"ADD COLUMN {safe_col} {sql_type}"
            )
        except Exception as exc:
            raise AnnotationWriterError(
                f"ALTER TABLE add {col_name} on {underscore_table} failed: {exc}"
            )
        self._txn_cols.append((col_name, target))

        self._update_values(underscore_table, col_name, values, cell_id_by_name)
        if record_pending:
            self._record_pending(col_name, target, kind, source_hash)
        self._touch_view(target)

    def _ident(self, name: str) -> str:
        """Quoted identifier: strict for annotator names, verbatim-quoted for restored author names."""
        return _q(name) if self.verbatim_names else safe_ident(name)

    def _create_obs_base_table(
        self,
        underscore_table: str,
        col_name: str,
        sql_type: str,
        cell_rows: List[Tuple[int, str]],
    ) -> None:
        """Create __obsnum or __obscat with the new column; populate one row
        per cell (all NULL in the new column)."""
        self._conn.execute(
            f"CREATE TABLE {safe_ident(underscore_table)} ("
            f"  cell_id INTEGER PRIMARY KEY, "
            f"  {self._ident(col_name)} {sql_type}"
            f")"
        )
        # Insert (cell_id, NULL) rows
        df = pd.DataFrame({'cell_id': [r[0] for r in cell_rows]})
        df[col_name] = None
        self._conn.register('temp_obs_init', df)
        self._conn.execute(
            f"INSERT INTO {safe_ident(underscore_table)} SELECT * FROM temp_obs_init"
        )
        self._conn.unregister('temp_obs_init')

    def _update_values(
        self,
        underscore_table: str,
        col_name: str,
        values: pd.Series,
        cell_id_by_name: Dict[str, int],
    ) -> None:
        """Queue ``UPDATE underscore_table SET col = ta.val FROM temp_anno ta
        WHERE ...`` for commit(). Cells the annotator did not provide keep
        their value (NULL for a new column); an explicit None sets NULL."""
        df = pd.DataFrame({
            'cell_id': [cell_id_by_name[str(n)] for n in values.index],
            'val':     list(values.values),
        })
        self._queued_updates.append(('column', (underscore_table, col_name, df)))

    def _refresh_view(self, view_name: str, underscore_table: str) -> None:
        """DROP & re-CREATE the obscat/obsnum view so new columns are visible.
        DuckDB binds ``o.*`` at view creation time, so re-CREATE also
        applies the current api-config rename+hide+derive from
        ``self.api_config``. Renamed cols surface under their public
        alias; hidden cols are omitted from the view entirely — that's
        how the API layer enforces "old internal names not accessible
        from outside". Derivation sources may live in the sibling
        __obs* table; look up sibling columns so cross-table CASE
        expressions can reference them."""
        cols = [row[0] for row in self._conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = ?", [underscore_table]
        ).fetchall()]
        sibling_underscore = (
            '__obsnum' if underscore_table.endswith('obscat') else '__obscat'
        )
        try:
            sibling_cols = [row[0] for row in self._conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = ?", [sibling_underscore]
            ).fetchall()]
        except Exception:
            sibling_cols = []
        # Built before the DROP, and a public-name clash (a new column named
        # like an obs_rename / obs_derive target) refuses the write instead
        # of serving it as <name>_1 (GitLab #23); the with-block rolls back.
        view_sql = build_obs_view_sql(
            view_name, underscore_table, cols,
            getattr(self, 'api_config', None),
            sibling_underscore_table=sibling_underscore,
            sibling_columns=sibling_cols,
            group_id=self._group_id_for_views(),
            store_root=getattr(self, 'store_root', None),
            on_clash=[name for name, _target in self._txn_cols],
        )
        self._conn.execute(f"DROP VIEW IF EXISTS {safe_ident(view_name)}")
        self._conn.execute(view_sql)

    def _group_id_for_views(self) -> Optional[str]:
        """Group id for ``{group_id}`` templates: the db_id prefix when the
        writer was given one, else the dataset's index.md."""
        db_id = getattr(self, 'db_id', None)
        if db_id and '/' in str(db_id):
            return str(db_id).split('/', 1)[0]
        duckdb_path = getattr(self, 'duckdb_path', None)
        if duckdb_path is None:
            return None
        try:
            from obs_derive_forms import group_id_for_md  # noqa: PLC0415
        except ImportError:
            return None
        return group_id_for_md(Path(duckdb_path).with_suffix('.md'))

    def _record_pending(
        self,
        col_name: str,
        target: str,
        kind: str,
        source_hash: Optional[str],
    ) -> None:
        # If overwriting an existing pending row, replace it.
        self._conn.execute(
            "DELETE FROM __pending_cols WHERE col_name = ?", [col_name]
        )
        self._conn.execute(
            "INSERT INTO __pending_cols "
            "(col_name, target_table, kind, added_at, annotator, run_id, "
            " catalog, source_hash) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                col_name, target, kind, datetime.now(timezone.utc),
                self.annotator, self.run_id, self.catalog, source_hash,
            ],
        )

    def _rollback_txn(self) -> None:
        """ROLLBACK the with-block's transaction (schema, values, views and
        __pending_cols all revert). If ROLLBACK itself fails, nothing is done
        by hand: an uncommitted DuckDB transaction never reaches the file, and
        closing the connection discards it. (A manual DROP COLUMN or view
        rebuild in autocommit could leave the dataset without an obs view.)"""
        self._queued_updates = []
        self._touched_views = []
        if self._conn is None:
            return
        if self._in_transaction:
            try:
                self._conn.execute("ROLLBACK")
            except Exception as exc:
                print(f"  ⚠ rollback: ROLLBACK failed ({exc}); the uncommitted transaction is discarded "
                      f"when the connection closes")
            self._in_transaction = False
        self._txn_cols = []

    def _table_exists(self, name: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_name = ? AND table_type = 'BASE TABLE'",
            [name],
        ).fetchone()
        return row is not None

    def _column_names(self, table_name: str) -> List[str]:
        rows = self._conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = ?",
            [table_name],
        ).fetchall()
        return [r[0] for r in rows]


# ---------------------------------------------------------------------------
# Standalone helpers (used by ant-convert, ant-merge-h5ad)
# ---------------------------------------------------------------------------

def read_pending_cols(duckdb_path: Path) -> pd.DataFrame:
    """Read the __pending_cols table. Returns empty DataFrame if not present."""
    con = duckdb.connect(str(duckdb_path), read_only=True)
    try:
        exists = con.execute(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_name = '__pending_cols'"
        ).fetchone()
        if not exists:
            return pd.DataFrame(columns=[
                'col_name', 'target_table', 'kind', 'added_at',
                'annotator', 'run_id', 'catalog', 'source_hash',
            ])
        return con.execute("SELECT * FROM __pending_cols").fetchdf()
    finally:
        con.close()


def pending_state_diagnosis(
    duckdb_path: Path,
    h5ad_obs_keys: set,
) -> Dict[str, Any]:
    """Return diagnosis of a duckdb's pending-column state without raising.

    Used by ant-convert (refuse-on-pending guard) and ant-merge-h5ad
    (sanity check). Performs BOTH the `__pending_cols` table check and an
    independent column diff against the provided h5ad obs keys.

    Returns dict with:
      - clean (bool):           True iff both signals are empty
      - pending_table (DataFrame): contents of __pending_cols (may be empty)
      - duck_obs_cols (Set[str]): all obs cols present in the duckdb
      - only_in_duckdb (List[str]): obs cols in duckdb but not h5ad
                                    (the actual merge work-list)
      - already_merged (List[str]): __pending_cols rows whose col is ALREADY
                                    in h5ad (previous merge half-succeeded)
      - unrecorded (List[str]):  only_in_duckdb cols absent from __pending_cols
                                 (divergent — written without AnnotationWriter)
      - missing_from_duckdb (List[str]): __pending_cols rows for cols NOT in
                                    the duckdb obs (table out-of-sync)
    """
    pending_df = read_pending_cols(duckdb_path)
    try:
        duck_cols = duckdb_obs_columns(duckdb_path)
    except Exception:
        duck_cols = {'obsnum': [], 'obscat': []}
    duck_all = set(duck_cols.get('obsnum', [])) | set(duck_cols.get('obscat', []))
    only_in_duckdb = sorted(duck_all - h5ad_obs_keys)
    recorded = set(pending_df['col_name'].tolist())
    unrecorded = sorted(set(only_in_duckdb) - recorded)
    already_merged = sorted(recorded & h5ad_obs_keys)
    missing_from_duckdb = sorted(recorded - duck_all)
    clean = pending_df.empty and not only_in_duckdb
    return {
        'clean': clean,
        'pending_table': pending_df,
        'duck_obs_cols': duck_all,
        'only_in_duckdb': only_in_duckdb,
        'already_merged': already_merged,
        'unrecorded': unrecorded,
        'missing_from_duckdb': missing_from_duckdb,
    }


def duckdb_obs_columns(duckdb_path: Path) -> Dict[str, List[str]]:
    """Return {'obsnum': [...], 'obscat': [...]} of obs columns in this duckdb.
    Cell-id helper columns are excluded."""
    con = duckdb.connect(str(duckdb_path), read_only=True)
    try:
        out: Dict[str, List[str]] = {}
        for target in ('obsnum', 'obscat'):
            underscore_table = f"__{target}"
            rows = con.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = ? AND column_name NOT IN "
                "('cell_id', 'cell_name')",
                [underscore_table],
            ).fetchall()
            out[target] = sorted(r[0] for r in rows)
        return out
    finally:
        con.close()

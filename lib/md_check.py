"""
Anthive .md file sanity checks.

Checks all metadata .md files in a folder tree for:
  - index.md:  presence and validity of group_id (3 chars), no cross-group duplicates;
    ``collection_kind`` is ``datasets`` (the default) or ``analysis``. An analysis
    collection (no datasets, doc/DESIGN_artefacts.md 2.6) needs the naming rule,
    ``group`` equal to the folder, a group_id, a title and authors, and never
    ``default_dataset``; its index.md is only reported on, never fixed
  - data .md:  presence and validity of id (3 chars), no within-group duplicates
  - data .md:  the ``api:`` facet mapping and the lineage keys
    (``lib/facet_lint.py``: closed ``ant_*`` namespace, mapping rules,
    ``reanalysis_of`` / ``is_secondary`` / ``donor_group``); with
    ``with_data=True`` also the rules that read the dataset's ``.duckdb``.

Reports missing IDs; writes generated ones only when fix=True (opt-in, an
edit of that one line through ``md_edit``, written atomically).
"""

import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple


class MdCheckReport:
    """Accumulator for md-check results."""

    def __init__(self):
        self.errors: List[str] = []
        self.warnings: List[str] = []
        # missing ids with the value generated for them; written to disk
        # only when check_md_folder ran with fix=True (fix_applied)
        self.fixed: List[str] = []
        self.fix_applied: bool = False
        self.checked: int = 0
        self.index_count: int = 0
        self.data_count: int = 0
        # facet lint: rule id -> files that violate it (relative paths)
        self.rule_files: Dict[str, Set[str]] = {}
        self.data_checked: int = 0
        self.data_unavailable: List[str] = []

    def add_finding(self, rel_path: str, finding) -> None:
        """Record one ``facet_lint.Finding`` for ``rel_path``."""
        message = f"{rel_path}: [{finding.rule}] {finding.message}"
        if finding.severity == 'error':
            self.errors.append(message)
        else:
            self.warnings.append(message)
        self.rule_files.setdefault(finding.rule, set()).add(rel_path)

    def rule_summary(self) -> List[str]:
        """One line per violated facet-lint rule: files affected."""
        from facet_lint import RULES  # noqa: PLC0415
        lines = []
        for rule in RULES:
            files = self.rule_files.get(rule)
            if files:
                lines.append(f"{rule:28s} {len(files):4d} file(s)  {RULES[rule]}")
        return lines

    def has_errors(self) -> bool:
        return len(self.errors) > 0

    def has_warnings(self) -> bool:
        return len(self.warnings) > 0

    def collect_log_messages(self) -> List[str]:
        messages = []
        for e in self.errors:
            messages.append(f"✗ {e}")
        for w in self.warnings:
            messages.append(f"⚠ {w}")
        return messages

    def print_summary(self) -> None:
        if not self.errors and not self.warnings and not self.fixed:
            return
        print(f"\n{'='*70}")
        print("WARNINGS & ERRORS")
        print(f"{'='*70}")
        if self.errors:
            print()
            for e in self.errors:
                print(f"  ✗ {e}")
        if self.warnings:
            print()
            for w in self.warnings:
                print(f"  ⚠ {w}")
        if self.fixed:
            if self.fix_applied:
                print(f"\nIDs auto-generated ({len(self.fixed)}):")
            else:
                print(f"\nIDs missing, not written (ant md-check --fix writes them) ({len(self.fixed)}):")
            for f in self.fixed:
                print(f"  {'✓' if self.fix_applied else '-'} {f}")


def generate_group_id(name: str) -> str:
    """Generate a 3-char group_id from a collection name like 'Zielonka2025'.

    Strategy:
      - Extract trailing 4-digit year
      - Take first letter of each CamelCase word in the stem as initials
      - Combine: up to 3 initials, then year digits to fill to 3 chars

    Examples:
      Zielonka2025          → Z25
      AlbertiniZielonka2025 → AZ5
      LuChen2025            → LC5
      SalaFrigerio2019      → SF9
      Simpson2025           → S25
    """
    year_match = re.search(r'(\d{4})$', name)
    year = year_match.group(1) if year_match else ''
    stem = name[:year_match.start()] if year_match else name

    parts = re.findall(r'[A-Z][a-z0-9]*', stem)
    if not parts and stem:
        parts = [stem]

    initials = ''.join(p[0].upper() for p in parts if p)
    if not initials:
        initials = name[0].upper() if name else 'X'

    n_initials = min(len(initials), 3)
    n_year = 3 - n_initials
    year_suffix = year[-n_year:] if year and n_year > 0 else ''

    result = (initials[:n_initials] + year_suffix).upper()
    return result.ljust(3, 'X')[:3]


def generate_file_id(filename_stem: str) -> str:
    """Generate a 3-char id from an h5ad filename stem.

    Strategy: split by underscores/dashes, take first letter of the
    first three non-numeric word parts.

    Examples:
      Seattle_PFC_MG             → SPM
      seurat_obj_final           → SOF
      seurat_obj_trisomy_initial → SOT
    """
    parts = re.split(r'[_\-\.\s]+', filename_stem)

    # Expand CamelCase within parts
    all_parts: List[str] = []
    for part in parts:
        camel = re.findall(r'[A-Z][a-z]*|[a-z]+', part)
        all_parts.extend(camel if camel else ([part] if part else []))

    word_parts = [p for p in all_parts if p and not p.isdigit()]
    if not word_parts:
        return filename_stem[:3].upper().ljust(3, 'X')

    if len(word_parts) >= 3:
        return ''.join(p[0].upper() for p in word_parts[:3])
    elif len(word_parts) == 2:
        return (word_parts[0][0] + word_parts[1][:2]).upper().ljust(3, 'X')[:3]
    else:
        return word_parts[0][:3].upper().ljust(3, 'X')[:3]


def _top_level_name(md_path: Path, folder: Path) -> str:
    """Return the name of the top-level subdirectory under folder.

    e.g. folder=h5adstore, md_path=h5adstore/LuChen2025/visium/index.md → 'LuChen2025'
    """
    parts = md_path.relative_to(folder).parts
    return parts[0] if parts else md_path.parent.name


def _write_generated_key(md_path: Path, key: str, value: Any) -> None:
    """Set one top-level key with a verified minimal edit, then replace the file atomically.

    A YAML round trip (``metadata.write_md_file``) would re-quote and refold
    the whole front matter and drop its comments.
    """
    import md_edit  # noqa: PLC0415
    from metadata import atomic_write_text  # noqa: PLC0415
    text = md_path.read_text(encoding='utf-8')
    atomic_write_text(md_path, md_edit.apply_edits(text, [md_edit.set_top(key, value)]))


def check_md_folder(
    folder: Path,
    report: MdCheckReport,
    fix: bool = False,
    verbose: bool = False,
    namespace_mode: Optional[str] = None,
    with_data: bool = False,
    known_db_ids: Optional[Set[str]] = None,
    store_root: Optional[Path] = None,
) -> None:
    """Check all anthive .md files under folder.

    Anthive files recognised:
      - index.md anywhere in the tree     → needs group_id
      - <stem>.md where <stem>.h5ad exists → needs id

    group_id is always derived from the **top-level folder** under the scan
    root, so nested index.md files (e.g. LuChen2025/visium/index.md) share
    the same group_id as the parent collection (LC5).  Duplicate group_ids
    are only flagged when two *different* top-level folders resolve to the
    same ID.

    Other .md files (docs, READMEs, etc.) are ignored.

    Args:
        folder:  Root directory to scan
        report:  Accumulator for results (modified in-place)
        fix:     Write generated IDs into the .md files (default False). The
                 edit touches only the id line (``md_edit``) and the file is
                 replaced atomically
        verbose: Print a status line for every file processed
        namespace_mode: ``warn`` or ``error`` for ``ant_*`` targets that are
            not registered facets (default ``facet_lint.NAMESPACE_DEFAULT_MODE``)
        with_data: Also run the facet rules that read each dataset's
            ``.duckdb`` (source columns and values); datasets without a
            local ``.duckdb`` are listed in ``report.data_unavailable``
        known_db_ids: Dataset ids that ``reanalysis_of`` may name. Default:
            the ids found under ``folder`` (``<group_id>/<id>``)
        store_root: Where ``obs_derive`` join tables live. Default:
            ``folder`` when it holds the table, else the configured store.
    """
    lib_dir = Path(__file__).parent
    if str(lib_dir) not in sys.path:
        sys.path.insert(0, str(lib_dir))
    from metadata import parse_md_file
    import facet_lint  # noqa: PLC0415
    namespace_mode = namespace_mode or facet_lint.NAMESPACE_DEFAULT_MODE
    report.fix_applied = bool(fix)

    index_files: List[Path] = []
    data_files: List[Path] = []

    for md_path in sorted(folder.rglob('*.md')):
        # `_`-prefixed folders are staging / archive, excluded everywhere
        if any(part.startswith('_') for part in md_path.relative_to(folder).parts[:-1]):
            continue
        if md_path.name == 'index.md':
            index_files.append(md_path)
        elif (md_path.with_suffix('.h5ad').exists() or md_path.with_suffix('.duckdb').exists()
              or _is_copy(md_path)):
            # a dataset whose .h5ad lives only on S3 (trimmed from disk) still has its .duckdb
            data_files.append(md_path)
        # other .md files are silently skipped

    report.checked = len(index_files) + len(data_files)
    report.index_count = len(index_files)
    report.data_count = len(data_files)

    # ── index.md files ────────────────────────────────────────────────────────

    # Map: normalised gid → top-level folder name that first claimed it
    group_ids: Dict[str, str] = {}
    # Map: top-level folder → its group_id (for <group_id>/<id> dataset ids)
    folder_group_id: Dict[str, str] = {}

    for md_path in index_files:
        try:
            metadata, body = parse_md_file(md_path)
        except Exception as e:
            report.errors.append(f"{md_path.relative_to(folder)}: failed to parse: {e}")
            continue

        # group_id is always derived from the top-level folder name
        top_level = _top_level_name(md_path, folder)
        group_id = metadata.get('group_id')
        changed = False

        # Analysis collections (collection_kind: analysis) hold artefacts, not
        # datasets: checked with the artefact store's rules and never fixed
        # (their index.md is written by the collection deposit only).
        rel_parts = md_path.relative_to(folder).parts
        collection_folder = rel_parts[0] if len(rel_parts) > 1 else folder.name
        raw_kind = metadata.get('collection_kind')
        kind = str(raw_kind).strip().lower() if raw_kind is not None else 'datasets'
        if kind not in ('datasets', 'analysis'):
            report.errors.append(f"{md_path.relative_to(folder)}: collection_kind {raw_kind!r} "
                                 f"is not datasets or analysis")
        is_analysis = kind == 'analysis'
        if is_analysis and len(rel_parts) <= 2:      # the collection-root index.md
            from artefacts import analysis_collection_problems  # noqa: PLC0415
            for problem in analysis_collection_problems(collection_folder, metadata):
                report.errors.append(f"{md_path.relative_to(folder)}: analysis collection: {problem}")

        if not group_id and is_analysis:
            if verbose:
                print(f"  ! {md_path.relative_to(folder)}  (analysis collection without group_id, not fixed)")
            continue
        if not group_id:
            group_id = generate_group_id(top_level)
            metadata['group_id'] = group_id
            changed = True
            report.fixed.append(
                f"{md_path.relative_to(folder)}: "
                f"group_id = '{group_id}' (generated from '{top_level}')"
            )

        gid_str = str(group_id)
        if md_path.parent == folder / top_level:
            folder_group_id[top_level] = gid_str
        else:
            folder_group_id.setdefault(top_level, gid_str)
        if len(gid_str) != 3:
            report.errors.append(
                f"{md_path.relative_to(folder)}: "
                f"group_id '{gid_str}' is not exactly 3 characters"
            )

        gid_upper = gid_str.upper()
        if gid_upper in group_ids:
            existing_top = group_ids[gid_upper]
            if existing_top != top_level:
                # Two different top-level folders share the same group_id
                report.errors.append(
                    f"★ DUPLICATE group_id '{gid_upper}':  "
                    f"{existing_top}  vs  {top_level}"
                )
        else:
            group_ids[gid_upper] = top_level

        if changed and fix and not is_analysis:
            try:
                _write_generated_key(md_path, 'group_id', metadata['group_id'])
            except Exception as e:
                report.errors.append(
                    f"{md_path.relative_to(folder)}: failed to write: {e}"
                )

        if verbose:
            mark = '+' if changed else '✓'
            print(f"  {mark} {md_path.relative_to(folder)}  (group_id={group_id})")

    # ── data .md files ────────────────────────────────────────────────────────

    # Track ids per parent directory for within-group duplicate detection
    dir_ids: Dict[Path, Dict[str, Path]] = {}
    # (relative path, md path, frontmatter) for the facet and lineage lint
    linted: List[tuple] = []

    for md_path in data_files:
        try:
            metadata, body = parse_md_file(md_path)
        except Exception as e:
            report.errors.append(f"{md_path.relative_to(folder)}: failed to parse: {e}")
            continue

        file_id = metadata.get('id')
        changed = False

        if not file_id:
            file_id = generate_file_id(md_path.stem)
            metadata['id'] = file_id
            changed = True
            report.fixed.append(
                f"{md_path.relative_to(folder)}: "
                f"id = '{file_id}' (generated from '{md_path.stem}')"
            )

        id_str = str(file_id)
        if len(id_str) != 3:
            report.errors.append(
                f"{md_path.relative_to(folder)}: "
                f"id '{id_str}' is not exactly 3 characters"
            )

        parent = md_path.parent
        id_upper = id_str.upper()
        if parent not in dir_ids:
            dir_ids[parent] = {}

        if id_upper in dir_ids[parent]:
            existing = dir_ids[parent][id_upper]
            report.errors.append(
                f"★ DUPLICATE id '{id_upper}' in "
                f"{parent.relative_to(folder)}:  "
                f"{existing.name}  vs  {md_path.name}"
            )
        else:
            dir_ids[parent][id_upper] = md_path

        if changed and fix:
            try:
                _write_generated_key(md_path, 'id', metadata['id'])
            except Exception as e:
                report.errors.append(
                    f"{md_path.relative_to(folder)}: failed to write: {e}"
                )

        if verbose:
            mark = '+' if changed else '✓'
            print(f"  {mark} {md_path.relative_to(folder)}  (id={file_id})")

        group_id_here = metadata.get('group_id') or folder_group_id.get(_top_level_name(md_path, folder))
        linted.append((str(md_path.relative_to(folder)), md_path, metadata,
                       f"{group_id_here}/{file_id}" if group_id_here else None))

    # ── facet mapping and lineage lint ───────────────────────────────────────

    if known_db_ids is None:
        known_db_ids = {db_id for _, _, _, db_id in linted if db_id}
    for rel_path, md_path, metadata, db_id in linted:
        api = metadata.get('api') or {}
        join_root = store_root if store_root is not None else _join_root(folder, api)
        group_id = db_id.split('/', 1)[0] if db_id else None
        for finding in facet_lint.lint_api(api, namespace_mode=namespace_mode, store_root=join_root,
                                           group_id=group_id):
            report.add_finding(rel_path, finding)
        for finding in facet_lint.lint_lineage(metadata, known_db_ids):
            report.add_finding(rel_path, finding)
        if isinstance(metadata.get('source'), dict):
            import share  # noqa: PLC0415
            for problem in share.source_problems(metadata['source']):
                report.errors.append(f"{rel_path}: [source_incomplete] {problem}")
            access_issue = share.access_problem(md_path, store_root if store_root is not None else folder)
            if access_issue:
                report.errors.append(f"{rel_path}: [copy_access_more_open] {access_issue}")
        for finding in facet_lint.lint_replicate(metadata, api):
            report.add_finding(rel_path, finding)
        for finding in facet_lint.lint_disease_basis(metadata, api):
            report.add_finding(rel_path, finding)
        for finding in facet_lint.lint_app_nlgf_design(metadata, api):
            report.add_finding(rel_path, finding)
        for finding in facet_lint.lint_facet_exclude(metadata):
            report.add_finding(rel_path, finding)
        scope_info = _facet_scope(md_path, api, folder, db_id, metadata)
        for finding in facet_lint.lint_facet_scope(api, scope_info[0], mouse_only=scope_info[1]):
            report.add_finding(rel_path, finding)
        for finding in facet_lint.lint_age_human_only(api, _organisms(md_path, folder)):
            report.add_finding(rel_path, finding)
        if not with_data:
            continue
        duckdb_path = md_path.with_suffix('.duckdb')
        reader = facet_lint.duckdb_reader(duckdb_path) if duckdb_path.exists() else None
        if reader is None:
            report.data_unavailable.append(rel_path)
            continue
        columns, distinct_values, close = reader
        try:
            for finding in facet_lint.lint_replicate(metadata, api, stored_columns=columns):
                if finding.rule == 'replicate_column_missing':
                    report.add_finding(rel_path, finding)
            if api:
                for finding in facet_lint.lint_api_data(api, columns, distinct_values, store_root=join_root,
                                                         metadata=metadata):
                    report.add_finding(rel_path, finding)
            report.data_checked += 1
        finally:
            close()


def _is_copy(md_path: Path) -> bool:
    """True for a dataset ``.md`` copied from another site (a ``source:`` block): it has no local data files."""
    import storage  # noqa: PLC0415
    return storage.is_copy(md_path)


def _facet_scope(md_path: Path, api: Any, folder: Path, db_id: Optional[str],
                 metadata: Optional[Dict[str, Any]] = None) -> Tuple[Optional[str], bool]:
    """``(facet scope, mouse_only)`` of a dataset from its ``.h5ad.mus`` cascade (``(None, False)`` when unreadable).

    A dataset excluded from the facet layer (``facet_scopes.facet_exclusion_reason``) has no scope.
    """
    try:
        import facet_lint  # noqa: PLC0415
        import facet_scopes  # noqa: PLC0415
        import mus  # noqa: PLC0415
        annotation = mus.resolve_annotation(md_path.with_suffix('.h5ad'), root=folder)
        if facet_scopes.facet_exclusion_reason(annotation, metadata) is not None:
            return None, False
        return (facet_lint.facet_scope_of_dataset(api if isinstance(api, dict) else {}, annotation, db_id),
                facet_scopes.is_mouse_only(annotation))
    except Exception:
        return None, False


def _organisms(md_path: Path, folder: Path) -> List[str]:
    """Organism values of the dataset's ``.h5ad.mus`` cascade (empty when unreadable or not recorded)."""
    try:
        import mus  # noqa: PLC0415
        value = mus.resolve_annotation(md_path.with_suffix('.h5ad'), root=folder).get('organism')
    except Exception:
        return []
    if value is None:
        return []
    return [str(item) for item in value] if isinstance(value, (list, tuple, set)) else [str(value)]


def _join_root(folder: Path, api: Any) -> Optional[Path]:
    """``folder`` when every join table the api names exists under it
    (md-check run on the store itself), else None (configured store)."""
    derive = (api or {}).get('obs_derive') if isinstance(api, dict) else None
    names = [spec.get('join') for spec in (derive or {}).values()
             if isinstance(spec, dict) and isinstance(spec.get('join'), str)]
    if names and all('..' not in Path(n).parts and (folder / n).is_file() for n in names):
        return folder
    return None


def collect_db_ids(store_root: Path) -> Set[str]:
    """``<group_id>/<id>`` of every data ``.md`` under ``store_root``.

    The group id comes from the collection-root ``index.md`` (or the data
    ``.md``'s own ``group_id``). Underscore folders are skipped. Used for
    ``reanalysis_of`` targets when only part of the store is checked.
    """
    lib_dir = Path(__file__).parent
    if str(lib_dir) not in sys.path:
        sys.path.insert(0, str(lib_dir))
    from metadata import parse_md_file  # noqa: PLC0415

    store_root = Path(store_root)
    group_of: Dict[str, Optional[str]] = {}
    ids: Set[str] = set()
    for md_path in sorted(store_root.rglob('*.md')):
        parts = md_path.relative_to(store_root).parts
        if any(part.startswith('_') for part in parts[:-1]) or len(parts) < 2:
            continue
        if md_path.name == 'index.md' or not (md_path.with_suffix('.h5ad').exists()
                                              or md_path.with_suffix('.duckdb').exists()):
            continue
        top = parts[0]
        if top not in group_of:
            index = store_root / top / 'index.md'
            try:
                group_of[top] = parse_md_file(index)[0].get('group_id') if index.exists() else None
            except Exception:
                group_of[top] = None
        try:
            metadata, _ = parse_md_file(md_path)
        except Exception:
            continue
        group_id = metadata.get('group_id') or group_of[top]
        if group_id and metadata.get('id'):
            ids.add(f"{group_id}/{metadata['id']}")
    return ids


def log_path_for_today() -> Path:
    """Today's ``ant-YYYYMMDD.log`` in the configured log dir (``config.get_log_dir``)."""
    lib_dir = Path(__file__).parent
    if str(lib_dir) not in sys.path:
        sys.path.insert(0, str(lib_dir))
    from config import get_log_dir  # noqa: PLC0415
    return get_log_dir() / f"ant-{datetime.now().strftime('%Y%m%d')}.log"


def write_log_entry(folder: Path, tool_name: str, messages: List[str]) -> Optional[Path]:
    """Append warnings/errors to today's log file in the configured log dir.

    The log dir comes from ``config.get_log_dir`` (``log_dir`` / ``ANTHIVE_LOG_DIR``,
    default the tmp dir), never the working directory, which is read-only in
    the images. Returns the log path, or None when nothing was written (no
    messages, or the log dir is not writable: the log is a convenience and
    never fails the check).
    """
    if not messages:
        return None
    now = datetime.now()
    try:
        log_path = log_path_for_today()
    except Exception:
        return None
    timestamp = now.strftime('%H:%M:%S')
    try:
        with open(log_path, 'a') as lf:
            lf.write(f"\n{timestamp}  {tool_name}  {folder}\n")
            for msg in messages:
                lf.write(f"  {msg}\n")
    except OSError:
        return None
    return log_path

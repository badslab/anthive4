"""Input fingerprints of the facet test runs and their comparison with the current inputs (GitLab #26, #89).

Until 2026-12 a facet result was linked to its inputs only by the ``.md``
sha256, so a rescore (new ``.scores.parquet``), a gene set catalog change or a
new tool version left the results unflagged and the ``--all`` skip rule never
reran them. The run manifests now carry an ``inputs`` block::

    "inputs": {
      "format": 1,
      "tool": "ant-facet-test-modules/2.1",
      "md_sha256": "...",
      "files": {"scores_sidecar": {"file": "<stem>.scores.parquet", "fingerprint": "..."},
                "counts_sidecar": {"file": "<stem>.layer.counts.by_gene.parquet", "fingerprint": "..."}},
      "geneset_catalogs": {"Study/Experiment": "<digest>", ...}      # modules only
    }

``compare`` checks a manifest against the files as they are now and answers
``state``:

* ``current``: every recorded input is unchanged;
* ``changed``: at least one input differs (``changed`` names which: ``tool``,
  ``md``, ``scores_sidecar``, ``counts_sidecar``, ``geneset_catalogs``);
* ``unknown``: nothing differs, but something could not be checked
  (``unknown`` names what): a manifest from before this block, a dataset whose
  files are not on this host, no gene set store. Unknown is never stale: the
  results stay served and the skip rule keeps its old behaviour for them.

Fingerprints are content based, so they agree across hosts and S3 copies:

* a Parquet file: its size plus the sha256 of its footer (schema, row groups,
  column chunk offsets, sizes and statistics), read from the end of the file
  without reading the data. Two writes of different data with an identical
  footer would compare equal; that needs equal sizes and statistics for every
  column chunk, which a rescore or reconvert does not produce in practice.
* a gene set catalog (``Study/Experiment`` folder of the genesetstore): the
  sha256 over the sorted relative paths and sha256 of every file in it
  (gene lists, ``index.md`` with ``celltypes``, per-set ``.md`` overrides).

The tool versions are defined here, so the tools and the readers agree.
Inputs: paths. Outputs: none (pure functions with stat-keyed caches).
"""
from __future__ import annotations

import hashlib
import os
import struct
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

#: Tool versions written into the run manifests (``tool``). Bump when a code change alters results.
GENE_TOOL_VERSION = 'ant-facet-test/3.1'
MODULE_TOOL_VERSION = 'ant-facet-test-modules/2.1'
TOOL_OF_KIND = {'genes': GENE_TOOL_VERSION, 'modules': MODULE_TOOL_VERSION}
#: Format of the ``inputs`` block.
INPUTS_FORMAT = 1

STATE_CURRENT = 'current'
STATE_CHANGED = 'changed'
STATE_UNKNOWN = 'unknown'

#: Seconds a gene set catalog digest is reused before its files are stat-ed again.
CATALOG_RECHECK_SECONDS = 30.0
#: A file changed less than this long ago is hashed again on every call (its stat could repeat after an in-place
#: rewrite within one timestamp tick; the same rule as git's racy index entries).
RACY_SECONDS = 2.0

_lock = threading.Lock()
_file_cache: Dict[str, Tuple[Tuple[int, ...], Optional[str]]] = {}
_catalog_cache: Dict[Tuple[str, str], Tuple[float, Tuple, Optional[str]]] = {}
_MAX_CACHE = 4096


def _stat_key(path: Path) -> Optional[Tuple[int, int, int, int]]:
    """(size, mtime, inode, ctime): a file replaced by a rename gets a new inode, so only an in-place rewrite of the
    same size within one timestamp tick could go unnoticed."""
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_size, stat.st_mtime_ns, stat.st_ino, stat.st_ctime_ns)


def _settled(key: Optional[Tuple[int, ...]]) -> bool:
    """True when the file of a stat key last changed more than ``RACY_SECONDS`` ago (safe to cache by stat)."""
    return key is not None and time.time_ns() - max(key[1], key[3]) > RACY_SECONDS * 1e9


def _remember(cache: Dict, key: Any, value: Any) -> None:
    with _lock:
        if len(cache) >= _MAX_CACHE:
            cache.clear()
        cache[key] = value


def parquet_fingerprint(path: Path) -> Optional[str]:
    """``<size>:<sha256 of the footer, 16 hex>`` of a Parquet file; None when it is missing or not Parquet.

    Cached by stat (``_stat_key``), so an unchanged file is not reopened; a file changed in the last
    ``RACY_SECONDS`` is read every time.
    """
    path = Path(path)
    key = _stat_key(path)
    if key is None:
        return None
    with _lock:
        cached = _file_cache.get(str(path))
    if cached is not None and cached[0] == key:
        return cached[1]
    value: Optional[str] = None
    try:
        with open(path, 'rb') as handle:
            size = handle.seek(0, os.SEEK_END)
            if size >= 12:
                handle.seek(size - 8)
                tail = handle.read(8)
                footer_length = struct.unpack('<I', tail[:4])[0]
                if tail[4:] == b'PAR1' and 0 < footer_length <= size - 12:
                    handle.seek(size - 8 - footer_length)
                    footer = handle.read(footer_length)
                    digest = hashlib.sha256(str(size).encode() + b'\0' + footer).hexdigest()[:16]
                    value = f'{size}:{digest}'
    except OSError:
        value = None
    if _settled(key):
        _remember(_file_cache, str(path), (key, value))
    return value


def md_sha256(md_path: Path) -> Optional[str]:
    """sha256 of a dataset ``.md`` (the same value as ``facet_data.md_file_sha256``), cached by stat."""
    path = Path(md_path)
    key = _stat_key(path)
    if key is None:
        return None
    cache_key = 'md:' + str(path)
    with _lock:
        cached = _file_cache.get(cache_key)
    if cached is not None and cached[0] == key:
        return cached[1]
    try:
        value: Optional[str] = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        value = None
    if _settled(key):
        _remember(_file_cache, cache_key, (key, value))
    return value


def _catalog_files(folder: Path) -> List[Path]:
    return sorted(path for path in folder.rglob('*')
                  if path.is_file() and not any(part.startswith(('.', '_'))
                                                for part in path.relative_to(folder).parts))


def catalog_digest(geneset_root: Path, catalog: str) -> Optional[str]:
    """Digest of one gene set catalog folder (``<root>/<Study>/<Experiment>``); None when it does not exist.

    Re-stat-ed at most every ``CATALOG_RECHECK_SECONDS``; the files are hashed again only when a stat changed.
    """
    root = Path(geneset_root)
    folder = root / catalog
    cache_key = (str(root), catalog)
    now = time.monotonic()
    with _lock:
        cached = _catalog_cache.get(cache_key)
    if cached is not None and now - cached[0] < CATALOG_RECHECK_SECONDS:
        return cached[2]
    if not folder.is_dir() or '..' in Path(catalog).parts:
        _remember(_catalog_cache, cache_key, (now, (), None))
        return None
    files = _catalog_files(folder)
    stats = tuple((str(path.relative_to(folder)), _stat_key(path)) for path in files)
    if cached is not None and cached[1] == stats:
        _remember(_catalog_cache, cache_key, (now, stats, cached[2]))
        return cached[2]
    digest = hashlib.sha256()
    for path in files:
        digest.update(str(path.relative_to(folder)).encode() + b'\0')
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    value = digest.hexdigest()[:16]
    settled = all(_settled(key) for _name, key in stats)
    # a catalog with a file changed in the last RACY_SECONDS is hashed again on the next call
    _remember(_catalog_cache, cache_key, (now, stats, value) if settled else (now - CATALOG_RECHECK_SECONDS, None, value))
    return value


def file_entry(path: Optional[Path]) -> Optional[Dict[str, Any]]:
    """``{file, fingerprint}`` of an input file (name only, so the entry is host independent); None for no path."""
    if path is None:
        return None
    path = Path(path)
    return {'file': path.name, 'fingerprint': parquet_fingerprint(path)}


def run_inputs(kind: str, md_path: Optional[Path], files: Optional[Dict[str, Optional[Path]]] = None,
               geneset_root: Optional[Path] = None, catalogs: Iterable[str] = ()) -> Dict[str, Any]:
    """The ``inputs`` block of a new run manifest.

    Args:
        kind: ``genes`` or ``modules``.
        md_path: The dataset ``.md`` (None for a pooled unit; its md hash stays in ``md_sha256``).
        files: Input files by role (``scores_sidecar``, ``counts_sidecar``); a None path is recorded as no file.
        geneset_root: The genesetstore (modules).
        catalogs: The gene set catalogs the run tested (modules).
    """
    block: Dict[str, Any] = {'format': INPUTS_FORMAT, 'tool': TOOL_OF_KIND[kind],
                             'md_sha256': md_sha256(md_path) if md_path is not None else None,
                             'files': {role: file_entry(path) for role, path in (files or {}).items()}}
    if kind == 'modules':
        block['geneset_catalogs'] = ({catalog: catalog_digest(geneset_root, catalog) for catalog in sorted(set(catalogs))}
                                     if geneset_root is not None else None)
    return block


def compare(manifest: Optional[Dict[str, Any]], kind: str, dataset_dir: Optional[Path] = None,
            md_path: Optional[Path] = None, geneset_root: Optional[Path] = None,
            catalog_digest_of: Optional[Callable[[str], Optional[str]]] = None) -> Dict[str, Any]:
    """Compare a run manifest with the current inputs.

    Args:
        manifest: The run manifest (None: no run, ``unknown``).
        kind: ``genes`` or ``modules`` (selects the current tool version).
        dataset_dir: Folder of the dataset's files on this host; None when they are not local (S3 only).
        md_path: The dataset's ``.md`` on this host; None when unknown (pooled units).
        geneset_root: The genesetstore on this host; None when there is none.
        catalog_digest_of: Optional override of ``catalog_digest(geneset_root, name)`` (tests, callers with
            a precomputed map).

    Returns:
        ``{state, changed, unknown, catalogs_changed}``; see the module docstring.
    """
    changed: List[str] = []
    unknown: List[str] = []
    catalogs_changed: List[str] = []
    if not manifest:
        return {'state': STATE_UNKNOWN, 'changed': [], 'unknown': ['manifest'], 'catalogs_changed': []}
    if manifest.get('tool') and manifest.get('tool') != TOOL_OF_KIND.get(kind):
        changed.append('tool')
    recorded_md = manifest.get('md_sha256')
    current_md = md_sha256(md_path) if md_path is not None else None
    if recorded_md is None or current_md is None:
        unknown.append('md')
    elif recorded_md != current_md:
        changed.append('md')
    inputs = manifest.get('inputs')
    if not isinstance(inputs, dict) or inputs.get('format') != INPUTS_FORMAT:
        unknown.append('inputs')
    else:
        for role, entry in sorted((inputs.get('files') or {}).items()):
            if entry is None:
                continue          # no such file at run time (e.g. no counts layer): checked by the tools' own rules
            if dataset_dir is None:
                unknown.append(role)
                continue
            current = parquet_fingerprint(Path(dataset_dir) / str(entry.get('file')))
            if entry.get('fingerprint') is None or current != entry.get('fingerprint'):
                changed.append(role)
        if kind == 'modules':
            recorded_catalogs = inputs.get('geneset_catalogs')
            if recorded_catalogs is None or (geneset_root is None and catalog_digest_of is None):
                unknown.append('geneset_catalogs')
            else:
                digest_of = catalog_digest_of or (lambda name: catalog_digest(geneset_root, name))
                catalogs_changed = sorted(name for name, digest in recorded_catalogs.items()
                                          if digest is None or digest_of(name) != digest)
                if catalogs_changed:
                    changed.append('geneset_catalogs')
    state = STATE_CHANGED if changed else (STATE_UNKNOWN if unknown else STATE_CURRENT)
    return {'state': state, 'changed': changed, 'unknown': unknown, 'catalogs_changed': catalogs_changed}


def inputs_changed(states: Iterable[Optional[Dict[str, Any]]]) -> Optional[bool]:
    """One flag over the runs of a dataset: True when any run changed, False when every run is current,
    None (unknown) otherwise or when there is no run."""
    values = [state['state'] for state in states if state]
    if not values:
        return None
    if STATE_CHANGED in values:
        return True
    return False if all(value == STATE_CURRENT for value in values) else None

"""Named buckets: where a collection's files are, and whether this site may write there (doc/DESIGN_multi_bucket.md).

A named bucket is an endpoint, a physical bucket and a fixed prefix (``config.get_storage``). Each collection
(a top-level folder of the store) says which bucket holds its files with ``bucket: <name>`` in its
``index.md``; a collection without that line is in the site's default bucket. Site-level folders
(``_catalog/``, ``_library/``, ``_facet_tests/``, the caches, anything that starts with ``_``) and files at
the store root are always in the default bucket. A site without ``storage:`` has one bucket, ``home``, made
from its ``s3`` block, so every key stays ``<s3.prefix><store path>`` as before.

Each bucket holds one marker object, ``<prefix>_anthive_bucket.json`` (``{"format": "anthive.bucket/1",
"name": "bds1", "writer": "intern"}``), written once by ``ant storage init-bucket`` from its writer site.
:func:`marker_verdict` compares it with this site's config: a site writes or deletes in a bucket only when the
marker names it as the writer. A bucket without a marker (a site from before named buckets) is allowed with a
warning until ``init-bucket`` runs.

Input: the config (``lib/config.py``) and the store's ``index.md`` files. Output: :class:`Bucket`,
:class:`ObjectLocation`, marker states, boto3 clients and a :class:`s3_router.BucketRouter` over every bucket.
Phase 1: ``source:`` blocks (copied datasets, ``lib/share.py``); :func:`copy_refusal`, :func:`refuse_copied` and
:func:`write_refusal` are the refusals every tool that changes a dataset's data calls first.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import weakref
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterable, List, Optional, Tuple

import config as config_module

log = logging.getLogger(__name__)

MARKER_NAME = '_anthive_bucket.json'
MARKER_FORMAT = 'anthive.bucket/1'
#: the key in a collection's index.md
BUCKET_FIELD = 'bucket'
#: the block a copied dataset's .md carries (phase 1)
SOURCE_FIELD = 'source'


class StorageError(ValueError):
    """A collection names a bucket the config does not have, or a path that is no store path."""

    def __init__(self, message: str, code: str = 'storage_error'):
        super().__init__(message)
        self.code = code


class BucketNotConfigured(StorageError):
    """A collection's ``bucket:`` is not one of this site's buckets (``check``: ``bucket_not_configured``)."""

    def __init__(self, collection: str, name: str):
        super().__init__(f'collection {collection!r} is in bucket {name!r}, which this site\'s config does not name',
                         code='bucket_not_configured')
        self.collection = collection
        self.name = name


@dataclass(frozen=True)
class Bucket:
    """One named bucket of this site."""

    name: str
    bucket: str
    prefix: str = ''
    endpoint: Optional[str] = None
    region: str = 'us-east-1'
    mode: str = 'rw'
    holds: str = 'any'
    use_path_style: bool = False
    access_key_id: Optional[str] = field(default=None, repr=False)
    secret_access_key: Optional[str] = field(default=None, repr=False)
    #: the CA certificate (PEM) of a server with its own CA; None = the system trust store
    ca_bundle: Optional[str] = None
    #: where this bucket is configured (``s3`` or ``storage.buckets.<name>``), for error messages
    config_block: str = field(default='', compare=False, repr=False)

    @property
    def writable(self) -> bool:
        return self.mode == 'rw'

    @property
    def has_keys(self) -> bool:
        return bool(self.access_key_id and self.secret_access_key)

    @property
    def marker_key(self) -> str:
        return self.prefix + MARKER_NAME

    @property
    def scope(self) -> str:
        """``s3://<bucket>/<prefix>``, the scope of this bucket's DuckDB secret."""
        return f's3://{self.bucket}/{self.prefix}'

    def key(self, rel: str) -> str:
        return self.prefix + str(rel).lstrip('/')

    def url(self, rel: str) -> str:
        return f's3://{self.bucket}/{self.key(rel)}'

    def s3_block(self) -> Dict[str, Any]:
        """The fields of an ``s3:`` block for this bucket (for code that takes one)."""
        return {'endpoint': self.endpoint, 'region': self.region, 'bucket': self.bucket, 'prefix': self.prefix,
                'use_path_style': self.use_path_style, 'access_key_id': self.access_key_id,
                'secret_access_key': self.secret_access_key, 'ca_bundle': self.ca_bundle}

    @property
    def where(self) -> str:
        """The config block of this bucket, as error messages name it."""
        return self.config_block or f'storage.buckets.{self.name}'

    def public(self) -> Dict[str, Any]:
        """Name, place and mode, never the keys (for logs and ``ant storage status``)."""
        return {'name': self.name, 'bucket': self.bucket, 'prefix': self.prefix, 'endpoint': self.endpoint or '',
                'mode': self.mode, 'holds': self.holds, 'keys': self.has_keys, 'ca_bundle': self.ca_bundle or ''}


@dataclass(frozen=True)
class ObjectLocation:
    """Where one store path lives: the named bucket, the physical bucket and the full key."""

    name: str
    bucket: str
    key: str
    rel: str
    mode: str = 'rw'

    @property
    def url(self) -> str:
        return f's3://{self.bucket}/{self.key}'

    @property
    def writable(self) -> bool:
        return self.mode == 'rw'


@dataclass(frozen=True)
class Storage:
    """The buckets of one config, with the store they serve."""

    buckets: Dict[str, Bucket]
    default_name: str
    legacy: bool
    site: str
    store: Optional[Path] = None

    @property
    def default(self) -> Optional[Bucket]:
        return self.buckets.get(self.default_name)

    @property
    def enabled(self) -> bool:
        """True when the site has at least one bucket (S3 is configured)."""
        return bool(self.buckets)

    def bucket(self, name: str) -> Bucket:
        try:
            return self.buckets[name]
        except KeyError:
            raise StorageError(f'no bucket named {name!r} in this site\'s config', code='bucket_not_configured') \
                from None

    def physical_buckets(self) -> List[str]:
        return sorted({bucket.bucket for bucket in self.buckets.values()})

    def bucket_of(self, collection: str) -> str:
        return bucket_of(self._store() / collection, self.default_name) if collection else self.default_name

    def locate(self, store_rel_path: Any) -> Optional[ObjectLocation]:
        return locate(store_rel_path, self._store(), storage=self)

    def resolve_key(self, physical: str, key: str) -> Optional[Bucket]:
        """The named bucket a key of ``physical`` lies in (the longest prefix wins), or None."""
        best: Optional[Bucket] = None
        for bucket in self.buckets.values():
            if bucket.bucket == physical and key.startswith(bucket.prefix):
                if best is None or len(bucket.prefix) > len(best.prefix):
                    best = bucket
        return best

    def collections_by_bucket(self) -> Dict[str, List[str]]:
        """{bucket name: [collection folder, ...]} over the store's top-level folders (no ``_`` folders)."""
        out: Dict[str, List[str]] = {}
        root = self._store()
        if not root.is_dir():
            return out
        for entry in sorted(root.iterdir()):
            if entry.name.startswith(('_', '.')) or not entry.is_dir():
                continue
            out.setdefault(bucket_of(entry, self.default_name), []).append(entry.name)
        return out

    def _store(self) -> Path:
        if self.store is None:
            raise StorageError('this Storage has no store root')
        return self.store


def site_name(cfg: Optional[Dict[str, Any]] = None) -> str:
    """This site's name in bucket markers (``datasets_deposit_site_id``; ant-stack renders ``site.name`` there)."""
    try:
        return config_module.deposit_site_id(cfg)
    except Exception:  # noqa: BLE001 - an unusable id: no site may claim to be it
        return ''


def from_config(cfg: Optional[Dict[str, Any]] = None, store: Optional[Path] = None) -> Storage:
    """The :class:`Storage` of a config (``store`` default: the configured h5adstore)."""
    cfg = cfg if cfg is not None else config_module.get_config()
    raw = config_module.get_storage(cfg)
    buckets = {name: Bucket(**entry, config_block='s3' if raw['legacy'] else f'storage.buckets.{name}')
               for name, entry in raw['buckets'].items()}
    if store is None:
        try:
            store = config_module.get_data_folder(cfg)
        except Exception:  # noqa: BLE001
            store = None
    return Storage(buckets=buckets, default_name=raw['default_bucket'], legacy=bool(raw['legacy']),
                   site=site_name(cfg), store=Path(store) if store is not None else None)


def from_s3_block(s3_block: Optional[Dict[str, Any]], store: Optional[Path] = None, site: str = '') -> Storage:
    """The legacy :class:`Storage` of one ``s3`` block: bucket ``home`` (none without ``bucket``). For code
    handed only an ``s3`` block (tests, old callers)."""
    raw = config_module.get_storage({'s3': dict(s3_block or {})})
    buckets = {name: Bucket(**entry, config_block='s3') for name, entry in raw['buckets'].items()}
    return Storage(buckets=buckets, default_name=raw['default_bucket'], legacy=True, site=site,
                   store=Path(store) if store is not None else None)


def buckets(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Bucket]:
    """name -> :class:`Bucket` (a legacy config gives ``home``)."""
    return from_config(cfg).buckets


# ── collections ───────────────────────────────────────────────────────────────

_INDEX_CACHE: Dict[str, Tuple[Tuple[int, int], str]] = {}
_INDEX_LOCK = threading.Lock()


def declared_bucket(collection_dir: Path) -> str:
    """The ``bucket:`` of ``<collection_dir>/index.md``, or '' (no line, no file). Cached by mtime."""
    index = Path(collection_dir) / 'index.md'
    try:
        stat = index.stat()
    except OSError:
        return ''
    signature = (stat.st_mtime_ns, stat.st_size)
    cache_key = str(index)
    with _INDEX_LOCK:
        cached = _INDEX_CACHE.get(cache_key)
    if cached is not None and cached[0] == signature:
        return cached[1]
    from metadata import parse_md_file  # noqa: PLC0415

    try:
        meta, _body = parse_md_file(index)
    except Exception:  # noqa: BLE001 - an unreadable index.md: the default bucket, as for a missing line
        meta = {}
    value = str((meta or {}).get(BUCKET_FIELD) or '').strip() if isinstance(meta, dict) else ''
    with _INDEX_LOCK:
        _INDEX_CACHE[cache_key] = (signature, value)
    return value


def bucket_of(group_dir: Path, default: Optional[str] = None) -> str:
    """The bucket name of a collection folder: its ``index.md`` ``bucket:``, else the default bucket
    (``home`` on a legacy site)."""
    declared = declared_bucket(Path(group_dir))
    if declared:
        return declared
    if default is None:
        default = config_module.get_storage()['default_bucket']
    return default


def _rel_parts(store_rel_path: Any) -> Tuple[str, ...]:
    text = str(store_rel_path).replace('\\', '/').lstrip('/')
    parts = PurePosixPath(text).parts if text else ()
    if any(part in ('..', '.') for part in parts):
        raise StorageError(f'{store_rel_path!r} is no store path', code='bad_path')
    return tuple(parts)


def is_site_level(store_rel_path: Any) -> bool:
    """True for a site-level path: a file at the store root, or anything below a ``_`` folder."""
    parts = _rel_parts(store_rel_path)
    return len(parts) <= 1 or parts[0].startswith('_')


def collection_of(store_rel_path: Any) -> str:
    """The collection folder of a dataset path ('' for a site-level path)."""
    parts = _rel_parts(store_rel_path)
    return '' if len(parts) <= 1 or parts[0].startswith('_') else parts[0]


def locate(store_rel_path: Any, store: Optional[Path] = None, cfg: Optional[Dict[str, Any]] = None,
           storage: Optional[Storage] = None) -> Optional[ObjectLocation]:
    """Where a store path lives. None when the site has no buckets (no S3). Raises
    :class:`BucketNotConfigured` for a collection whose ``bucket:`` this site does not name."""
    storage = storage if storage is not None else from_config(cfg, store)
    if not storage.enabled:
        return None
    parts = _rel_parts(store_rel_path)
    rel = '/'.join(parts)
    collection = collection_of(rel)
    if collection:
        root = store if store is not None else storage.store
        if root is None:
            raise StorageError('locate needs the store root')
        name = bucket_of(Path(root) / collection, storage.default_name)
    else:
        name = storage.default_name
    bucket = storage.buckets.get(name)
    if bucket is None:
        raise BucketNotConfigured(collection or rel, name)
    return ObjectLocation(name=name, bucket=bucket.bucket, key=bucket.key(rel), rel=rel, mode=bucket.mode)


# ── datasets: copies (``source:``) and ``share_with`` ─────────────────────────


class CopiedDatasetError(StorageError):
    """A tool was asked to change the data of a dataset copied from another site (``code='copied_dataset'``)."""

    def __init__(self, message: str):
        super().__init__(message, code='copied_dataset')


def dataset_md_of(path: Any) -> Optional[Path]:
    """The dataset ``.md`` a dataset file belongs to: the file itself, a sibling ``<stem>.<suffixes>`` of
    ``<stem>.md`` (h5ad, duckdb, ``.h5ad.mus``, sidecars), or a file of an archived version below
    ``_versions/<stem>/``. None when no such ``.md`` exists (``index.md`` is no dataset)."""
    path = Path(path)
    parts = list(path.parts)
    if path.suffix == '.md' and path.name != 'index.md':
        return path if path.is_file() else None
    if '_versions' in parts[:-1]:
        index = parts.index('_versions')
        if index + 1 < len(parts) - 1:
            candidate = Path(*parts[:index]) / (parts[index + 1] + '.md')
            return candidate if candidate.is_file() else None
        return None
    pieces = path.name.split('.')
    for count in range(len(pieces) - 1, 0, -1):
        candidate = path.parent / ('.'.join(pieces[:count]) + '.md')
        if candidate.name != 'index.md' and candidate.is_file():
            return candidate
    return None


def read_source(md_path: Any) -> Optional[Dict[str, Any]]:
    """The ``source:`` block of a dataset ``.md`` (a dict), or None for an own dataset or an unreadable file."""
    from metadata import parse_md_file  # noqa: PLC0415

    try:
        meta, _body = parse_md_file(Path(md_path))
    except Exception:  # noqa: BLE001
        return None
    value = meta.get(SOURCE_FIELD) if isinstance(meta, dict) else None
    return value if isinstance(value, dict) else None


def is_copy(md_path: Path) -> bool:
    """True when a dataset ``.md`` has a ``source:`` block (copied from another site). Its data are the
    owner's; this site never writes them."""
    return read_source(md_path) is not None


def copy_refusal(path: Any) -> Optional[str]:
    """``copied from site <x>; change it there`` when ``path`` (a dataset ``.md`` or any file of the dataset)
    belongs to a copied dataset, else None. Reads only the ``.md``; call it before a file is opened."""
    md_path = dataset_md_of(path)
    source = read_source(md_path) if md_path is not None else None
    if source is None:
        return None
    return f'copied from site {str(source.get("site") or "another site")}; change it there'


def refuse_copied(path: Any) -> None:
    """Raise :class:`CopiedDatasetError` when ``path`` belongs to a copied dataset (see :func:`copy_refusal`)."""
    reason = copy_refusal(path)
    if reason:
        raise CopiedDatasetError(reason)


SHARE_WITH_FIELD = 'share_with'


def _site_list(value: Any) -> List[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def share_with_of(md_path: Path) -> List[str]:
    """The sites that may copy a dataset (``share_with:`` of its ``.md``, else of its collection's
    ``index.md``; the dataset's own list wins, also when empty). [] when neither names any."""
    from metadata import parse_md_file  # noqa: PLC0415

    md_path = Path(md_path)
    for candidate in (md_path, md_path.parent / 'index.md'):
        try:
            meta, _body = parse_md_file(candidate)
        except Exception:  # noqa: BLE001 - missing or unreadable: look further up
            continue
        if isinstance(meta, dict) and SHARE_WITH_FIELD in meta:
            return _site_list(meta.get(SHARE_WITH_FIELD))
    return []


def write_refusal(md_path: Path, cfg: Optional[Dict[str, Any]] = None,
                  storage: Optional[Storage] = None) -> Optional[str]:
    """Why this site may not change a dataset's data, or None. Local checks only (the marker is the gate's):
    a copied dataset, a collection in a bucket the config does not name or names read-only."""
    md_path = Path(md_path)
    copied = copy_refusal(md_path)
    if copied:
        return copied
    storage = storage if storage is not None else from_config(cfg)
    if not storage.enabled:
        return None
    try:
        rel = md_path.resolve().relative_to(Path(storage.store).resolve()) if storage.store else None
    except ValueError:
        rel = None
    collection = rel.parts[0] if rel is not None and len(rel.parts) > 1 else md_path.parent.name
    name = bucket_of(md_path.parent if rel is None else Path(storage.store) / collection, storage.default_name)
    bucket = storage.buckets.get(name)
    if bucket is None:
        return f'its collection is in bucket {name!r}, which this site\'s config does not name'
    if not bucket.writable:
        return f'its collection is in bucket {name!r}, which this site reads only (mode ro)'
    return None


def may_write(md_path: Path, cfg: Optional[Dict[str, Any]] = None, storage: Optional[Storage] = None) -> bool:
    """True when :func:`write_refusal` finds nothing."""
    return write_refusal(md_path, cfg, storage) is None


# ── the bucket marker ─────────────────────────────────────────────────────────


@dataclass(frozen=True)
class MarkerState:
    """What one read of a bucket marker gave: ``ok`` (parsed), ``missing``, ``invalid`` or ``unreadable``."""

    status: str
    name: str = ''
    writer: str = ''
    error: str = ''
    read_at: float = 0.0


@dataclass(frozen=True)
class Verdict:
    """The marker compared with this site: ``code`` is ``ok``, ``missing`` (allowed with a warning),
    ``wrong_name``, ``other_writer``, ``invalid`` or ``unreadable``. ``allows_write`` decides."""

    code: str
    message: str

    @property
    def allows_write(self) -> bool:
        return self.code in ('ok', 'missing')

    @property
    def problem(self) -> bool:
        """True when the marker contradicts the config (a ``check`` failure)."""
        return self.code in ('wrong_name', 'invalid')


def marker_body(name: str, writer: str) -> bytes:
    body = {'format': MARKER_FORMAT, 'name': name, 'writer': writer,
            'created': datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')}
    return (json.dumps(body, indent=2, sort_keys=True) + '\n').encode('utf-8')


def _error_code(exc: BaseException) -> str:
    response = getattr(exc, 'response', None) or {}
    return str((response.get('Error') or {}).get('Code') or type(exc).__name__)


def _absent(exc: BaseException) -> bool:
    code = _error_code(exc)
    return (code in ('404', 'NoSuchKey', 'NotFound', 'KeyError') or isinstance(exc, (KeyError, FileNotFoundError))
            or 'NoSuchKey' in str(exc) or 'Not Found' in str(exc))


def parse_marker(raw: bytes) -> MarkerState:
    try:
        data = json.loads(raw.decode('utf-8'))
    except (ValueError, UnicodeDecodeError) as exc:
        return MarkerState('invalid', error=f'not JSON ({exc})', read_at=time.time())
    if not isinstance(data, dict) or data.get('format') != MARKER_FORMAT:
        return MarkerState('invalid', error=f'not an {MARKER_FORMAT} marker', read_at=time.time())
    name, writer = str(data.get('name') or ''), str(data.get('writer') or '')
    if not name or not writer:
        return MarkerState('invalid', error='the marker names no bucket or no writer', read_at=time.time())
    return MarkerState('ok', name=name, writer=writer, read_at=time.time())


def read_marker(client: Any, bucket: Bucket) -> MarkerState:
    """GET ``<prefix>_anthive_bucket.json``. Never raises: a failure is ``unreadable``."""
    try:
        raw = client.get_object(Bucket=bucket.bucket, Key=bucket.marker_key)['Body'].read()
    except Exception as exc:  # noqa: BLE001 - any failure means unknown, never "no marker"
        if _absent(exc):
            return MarkerState('missing', read_at=time.time())
        return MarkerState('unreadable', error=f'{_error_code(exc)}: {exc}', read_at=time.time())
    return parse_marker(raw)


def marker_verdict(state: MarkerState, bucket: Bucket, site: str) -> Verdict:
    """Compare a marker with this site's name for the bucket and its own site name."""
    where = f'bucket {bucket.name!r} (s3://{bucket.bucket}/{bucket.marker_key})'
    if state.status == 'missing':
        return Verdict('missing', f'{where} has no marker yet; writes are allowed until `ant storage init-bucket '
                                  f'{bucket.name}` is run on its writer site')
    if state.status == 'unreadable':
        return Verdict('unreadable', f'the marker of {where} cannot be read ({state.error})')
    if state.status == 'invalid':
        return Verdict('invalid', f'the marker of {where} is not usable ({state.error})')
    if state.name != bucket.name:
        return Verdict('wrong_name', f'{where} is marked as bucket {state.name!r}; this site calls it '
                                     f'{bucket.name!r}: two names for one bucket, or one name for two buckets')
    if not site or state.writer != site:
        return Verdict('other_writer', f'{where} is written by site {state.writer!r}, not by this site '
                                       f'({site or "no site name"})')
    return Verdict('ok', f'{where} is written by this site')


_MARKER_CACHE: 'weakref.WeakKeyDictionary[Any, Dict[Tuple[str, str], MarkerState]]' = weakref.WeakKeyDictionary()
_MARKER_LOCK = threading.Lock()
#: seconds an unreadable marker read is reused (a transient failure must not stop writes for long)
FAILED_MARKER_CACHE_SECONDS = 30.0
_WARNED_MISSING: set = set()


def cached_marker(client: Any, bucket: Bucket, max_age: float = config_module.MARKER_CACHE_SECONDS) -> MarkerState:
    """:func:`read_marker`, reused for ``max_age`` seconds per (client, bucket, prefix)."""
    now = time.time()
    cache_key = (bucket.bucket, bucket.prefix)
    with _MARKER_LOCK:
        try:
            per_client = _MARKER_CACHE.setdefault(client, {})
        except TypeError:
            per_client = {}
        cached = per_client.get(cache_key)
    if cached is not None:
        limit = max_age if cached.status in ('ok', 'missing', 'invalid') else min(max_age,
                                                                                    FAILED_MARKER_CACHE_SECONDS)
        if now - cached.read_at < limit:
            return cached
    state = read_marker(client, bucket)
    with _MARKER_LOCK:
        try:
            _MARKER_CACHE.setdefault(client, {})[cache_key] = state
        except TypeError:
            pass
    return state


def forget_cached_markers(client: Any = None) -> None:
    """Drop cached marker reads (of one client, or all). Tests and ``init-bucket`` call it."""
    with _MARKER_LOCK:
        if client is None:
            _MARKER_CACHE.clear()
        else:
            try:
                _MARKER_CACHE.pop(client, None)
            except TypeError:
                pass


def write_verdict(client: Any, bucket: Bucket, site: str) -> Verdict:
    """The cached marker of ``bucket`` compared with this site; a missing marker is logged once."""
    verdict = marker_verdict(cached_marker(client, bucket), bucket, site)
    if verdict.code == 'missing' and (bucket.bucket, bucket.prefix) not in _WARNED_MISSING:
        _WARNED_MISSING.add((bucket.bucket, bucket.prefix))
        log.warning('storage: %s', verdict.message)
    return verdict


def marker_report(storage: Storage, client: Any) -> List[Tuple[str, str, Verdict]]:
    """Every bucket's marker compared with the config: ``(level, bucket name, verdict)`` with level ``info``,
    ``warning`` or ``error``. A read-only bucket written by another site is the normal case (info); a
    writable one written by another site refuses every write (error), as does a marker naming another bucket.
    Start-up logs and ``ant storage check`` use it."""
    rows: List[Tuple[str, str, Verdict]] = []
    for name in sorted(storage.buckets):
        bucket = storage.buckets[name]
        verdict = marker_verdict(cached_marker(client, bucket), bucket, storage.site)
        if verdict.code == 'ok':
            level = 'info'
        elif verdict.code == 'other_writer':
            level = 'info' if not bucket.writable else 'error'
        elif verdict.code == 'missing':
            level = 'info' if not bucket.writable else 'warning'
        elif verdict.code == 'unreadable':
            level = 'warning'
        else:
            level = 'error'
        rows.append((level, name, verdict))
    return rows


def init_bucket(client: Any, bucket: Bucket, site: str, dry_run: bool = False) -> Dict[str, Any]:
    """Write the marker of ``bucket`` naming ``site`` as its writer (``ant storage init-bucket``).

    Refuses a read-only bucket, a site without a name, and a bucket whose marker exists with another name or
    writer (it is never overwritten; an admin removes a wrong marker by hand after checking it). An existing
    marker that already says the same is left alone. Verified by a GET afterwards."""
    if not bucket.writable:
        raise StorageError(f'bucket {bucket.name!r} has mode ro on this site: init-bucket runs on its writer site',
                           code='read_only_bucket')
    if not site:
        raise StorageError('this site has no name (datasets_deposit_site_id, site.name in site.yaml)',
                           code='no_site_name')
    state = read_marker(client, bucket)
    if state.status == 'ok':
        verdict = marker_verdict(state, bucket, site)
        if verdict.code == 'ok':
            return {'action': 'exists', 'key': bucket.marker_key, 'name': state.name, 'writer': state.writer}
        raise StorageError(verdict.message + '; the marker is never overwritten', code=verdict.code)
    if state.status != 'missing':
        raise StorageError(marker_verdict(state, bucket, site).message + '; not written', code=state.status)
    if dry_run:
        return {'action': 'would_write', 'key': bucket.marker_key, 'name': bucket.name, 'writer': site}
    client.put_object(Bucket=bucket.bucket, Key=bucket.marker_key, Body=marker_body(bucket.name, site),
                      ContentType='application/json', CacheControl='no-cache')
    forget_cached_markers()
    after = read_marker(client, bucket)
    verdict = marker_verdict(after, bucket, site)
    if verdict.code != 'ok':
        raise StorageError(f'the marker of {bucket.name!r} does not read back as written: {verdict.message}',
                           code='marker_not_verified')
    return {'action': 'written', 'key': bucket.marker_key, 'name': bucket.name, 'writer': site}


# ── clients ──────────────────────────────────────────────────────────────────


def _endpoint_url(endpoint: Optional[str]) -> Optional[str]:
    if not endpoint:
        return None
    return endpoint if '://' in endpoint else 'https://' + endpoint


def make_client(bucket: Bucket, **kwargs: Any) -> Any:
    """A boto3 client with this bucket's endpoint, region and key pair (path style when configured), verifying
    the server against the bucket's ``ca_bundle`` when it names one (``config.s3_tls_options``; a missing file
    raises :class:`config.ConfigError` here, naming the block and the path)."""
    import boto3  # noqa: PLC0415
    from botocore.config import Config as BotoConfig  # noqa: PLC0415

    options: Dict[str, Any] = dict(config_module.s3_tls_options({'ca_bundle': bucket.ca_bundle}, bucket.where))
    if bucket.use_path_style:
        options['config'] = BotoConfig(s3={'addressing_style': 'path'})
    options.update(kwargs)
    return boto3.client('s3', endpoint_url=_endpoint_url(bucket.endpoint), region_name=bucket.region or 'us-east-1',
                        aws_access_key_id=bucket.access_key_id or None,
                        aws_secret_access_key=bucket.secret_access_key or None, **options)


#: connect and read timeouts (seconds) of the clients that probe a bucket during a catalogue scan
PROBE_CONNECT_TIMEOUT = 5
PROBE_READ_TIMEOUT = 20


def probe_client(bucket: Bucket) -> Any:
    """A client for checks that must not hang on an unreachable endpoint (the catalogue scan, ``ant share``):
    short timeouts and one attempt."""
    from botocore.config import Config as BotoConfig  # noqa: PLC0415

    options: Dict[str, Any] = {'connect_timeout': PROBE_CONNECT_TIMEOUT, 'read_timeout': PROBE_READ_TIMEOUT,
                               'retries': {'max_attempts': 1}}
    if bucket.use_path_style:
        options['s3'] = {'addressing_style': 'path'}
    return make_client(bucket, config=BotoConfig(**options))


def _same_account(first: Bucket, second: Bucket) -> bool:
    """Whether one client serves both buckets: same endpoint, region, key pair, addressing and CA."""
    return (first.endpoint or '', first.region, first.access_key_id or '', first.secret_access_key or '',
            first.use_path_style, first.ca_bundle or '') == (
        second.endpoint or '', second.region, second.access_key_id or '', second.secret_access_key or '',
        second.use_path_style, second.ca_bundle or '')


def router(storage: Storage, client_factory: Any = None, extra_clients: Optional[Dict[str, Any]] = None,
           copy_mode: str = 'auto', default_client: Any = None) -> Any:
    """A :class:`s3_router.BucketRouter` over every named bucket (one client per distinct key pair), plus
    ``extra_clients`` by physical bucket (the ingestion bucket). Every write call on a read-only bucket is
    refused before a request is sent."""
    import s3_router  # noqa: PLC0415

    factory = client_factory or make_client
    clients: List[Tuple[Bucket, Any]] = []
    routes = []
    for bucket in storage.buckets.values():
        client = next((made for other, made in clients if _same_account(other, bucket)), None)
        if client is None:
            client = factory(bucket)
            clients.append((bucket, client))
        routes.append(s3_router.Route(name=bucket.name, bucket=bucket.bucket, prefix=bucket.prefix, client=client,
                                      writable=bucket.writable))
    default = default_client
    if default is None:
        default_bucket = storage.default
        default = next((made for other, made in clients if default_bucket is not None
                        and _same_account(other, default_bucket)), clients[0][1] if clients else None)
    return s3_router.BucketRouter(default, dict(extra_clients or {}), copy_mode=copy_mode, routes=routes)


def site_router(cfg: Optional[Dict[str, Any]] = None, store: Optional[Path] = None, **kwargs: Any) -> Any:
    """:func:`router` of the loaded config."""
    return router(from_config(cfg, store), **kwargs)


#: The ids of :func:`physical_bucket_findings` (``ant-stack`` and ``ant storage check`` use the same ones).
PREFIX_NOT_ALLOWED = 'bucket_prefix_not_allowed'
SHARED_PHYSICAL = 'bucket_shared_physical'


def physical_bucket_findings(entries: Dict[str, Any]) -> List[Tuple[str, str]]:
    """The rule of one physical bucket per named bucket, used from its root (Mark, 2026-12-20;
    doc/DESIGN_multi_bucket.md): ``(id, text)`` for every entry with a prefix (:data:`PREFIX_NOT_ALLOWED`) and every
    entry that names an endpoint and physical bucket an earlier entry names (:data:`SHARED_PHYSICAL`), all of them,
    in name order. ``entries`` are the raw ``storage.buckets`` mappings (site.yaml, a host config) or
    :class:`Bucket` objects; a malformed entry is left to :func:`config.parse_storage_block`. The one definition:
    ``ant-stack`` refuses a site.yaml with any of these when it loads it, and ``ant storage check`` reports them as
    errors for a hand-written or host config (a keyless site's buckets live only there). ``parse_storage_block``
    itself still accepts prefixes (the legacy ``s3.prefix`` of a site without ``storage:``, and tests)."""
    findings: List[Tuple[str, str]] = []
    places: Dict[Tuple[str, str], str] = {}
    for name in sorted(entries):
        entry = entries[name]
        if isinstance(entry, Bucket):
            entry = {'prefix': entry.prefix, 'bucket': entry.bucket, 'endpoint': entry.endpoint}
        if not isinstance(entry, dict):
            continue
        prefix = str(entry.get('prefix') or '').strip().strip('/')
        if prefix:
            findings.append((PREFIX_NOT_ALLOWED, f"storage.buckets.{name}.prefix is {prefix!r}: a named bucket is a "
                                                 f"physical bucket of its own, used from its root; leave prefix out"))
        physical = str(entry.get('bucket') or '').strip()
        place = (config_module.endpoint_host(entry.get('endpoint')), physical)
        if physical and place in places:
            findings.append((SHARED_PHYSICAL, f"storage.buckets.{places[place]} and storage.buckets.{name} name the "
                                              f"same physical bucket {physical!r}: give every named bucket a physical "
                                              f"bucket of its own"))
        else:
            places.setdefault(place, name)
    return findings


def storage_findings(storage: Storage) -> List[Tuple[str, str]]:
    """:func:`physical_bucket_findings` of a parsed config; none for a site without ``storage:`` (its one bucket
    ``home`` keeps its ``s3.prefix``)."""
    return [] if storage.legacy else physical_bucket_findings(storage.buckets)


def bucket_rows(storage: Storage) -> Iterable[Dict[str, Any]]:
    """One public row per bucket (``ant storage status``)."""
    for name in sorted(storage.buckets):
        row = storage.buckets[name].public()
        row['default'] = name == storage.default_name
        yield row


# ── ant storage stamp ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class StampItem:
    """One collection of a stamp plan: ``action`` is ``stamp`` (the line is added), ``has`` (it names a bucket
    already) or ``skip`` (no index.md, or it does not parse; ``reason`` says which)."""

    collection: str
    action: str
    bucket: str = ''
    reason: str = ''


def stamp_plan(store: Path, name: str) -> List[StampItem]:
    """Which collections of ``store`` lack ``bucket:`` in their index.md (they would get ``bucket: <name>``).
    Reads only."""
    from metadata import parse_md_file  # noqa: PLC0415

    plan: List[StampItem] = []
    for entry in sorted(Path(store).iterdir()):
        if entry.name.startswith(('_', '.')) or not entry.is_dir():
            continue
        index = entry / 'index.md'
        if not index.is_file():
            plan.append(StampItem(entry.name, 'skip', reason='no index.md'))
            continue
        try:
            meta, _body = parse_md_file(index)
        except Exception as exc:  # noqa: BLE001
            plan.append(StampItem(entry.name, 'skip', reason=f'index.md does not parse ({exc})'))
            continue
        declared = str((meta or {}).get(BUCKET_FIELD) or '').strip() if isinstance(meta, dict) else ''
        plan.append(StampItem(entry.name, 'has', bucket=declared) if declared
                    else StampItem(entry.name, 'stamp', bucket=name))
    return plan


def stamp_apply(store: Path, plan: Iterable[StampItem]) -> List[Path]:
    """Add ``bucket: <name>`` to the index.md of every ``stamp`` item: a verified minimal edit (lib/md_edit.py,
    never a YAML round trip) written through ``metadata.atomic_write_text``. Returns the files changed."""
    import md_edit  # noqa: PLC0415
    from metadata import atomic_write_text  # noqa: PLC0415

    changed: List[Path] = []
    for item in plan:
        if item.action != 'stamp':
            continue
        index = Path(store) / item.collection / 'index.md'
        text = index.read_text(encoding='utf-8')
        atomic_write_text(index, md_edit.apply_edits(text, [md_edit.set_top(BUCKET_FIELD, item.bucket)]))
        changed.append(index)
    return changed

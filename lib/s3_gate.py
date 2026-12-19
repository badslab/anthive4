"""The one gate for S3 deletes and for writes into ``_shared/`` (doc/DESIGN_shared_bucket.md).

Several sites can live off one bucket, each below its own ``s3.prefix``, with datasets that more than one
site uses stored once under ``_shared/``. Nothing a site runs may delete or overwrite what another site uses.
Every S3 delete in ``lib/`` and ``bin/`` goes through :func:`delete_object` / :func:`delete_objects` here
(``tests/test_s3_gate.py`` fails on a raw ``delete_object`` / ``delete_objects`` call anywhere else), and
every write below ``_shared/`` goes through :class:`S3Gate`. The dataset pushers check every plain upload with
:meth:`S3Gate.check_write` (never below ``_shared/`` or another registered site's prefix).

What the gate refuses to delete:

- a key below ``_shared/`` (only ``ant shared gc``, through :mod:`shared_gc`, may delete there);
- a key below another registered site's prefix (the registry ``_shared/_sites/<site_id>.json``);
- a key outside this site's own roots (``s3.prefix``, the catalog prefix, the incoming prefix, its own
  deposit staging folder). A site with an empty prefix owns the bucket root, so for it everything except
  ``_shared/`` and the registered prefixes is its own; it refuses every delete when it cannot read the
  registry (it could not tell another site's keys from its own). A prefixed site whose registry read fails
  still deletes below its own prefix (no other site may live inside it) and logs a warning.

Writes below ``_shared/``: data folders are create-only and immutable (HEAD first, conditional write with
``IfNoneMatch`` where the call takes it (Hetzner accepts and ignores it, so the HEAD is the real check), then a HEAD
that checks size and sha256), a site writes only its own
registry record ``_shared/_sites/<site_id>.json``, and only the gc writes ``_shared/_gc/``.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import weakref
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

log = logging.getLogger(__name__)

SHARED_ROOT = '_shared/'
SITES_DIR = SHARED_ROOT + '_sites/'
GC_DIR = SHARED_ROOT + '_gc/'
SITE_RECORD_FORMAT = 'anthive.site/1'
SITE_ID_RE = re.compile(r'^[a-z0-9][a-z0-9._-]{0,63}$')


class GateRefused(PermissionError):
    """The gate refused a delete or a write. ``code`` is what S3 error handlers log (``S3GateRefused``)."""

    code = 'S3GateRefused'

    def __init__(self, key: str, reason: str):
        super().__init__(f'refusing {key!r}: {reason}')
        self.key = key
        self.reason = reason
        # botocore-style response, so the callers' error-code helpers name the refusal
        self.response = {'Error': {'Code': self.code, 'Message': self.args[0]}}


def normalise_prefix(prefix: Optional[str]) -> str:
    """'' or ``x/`` (surrounding slashes and blanks dropped)."""
    clean = str(prefix or '').strip().strip('/')
    return clean + '/' if clean else ''


def key_problem(key: Any) -> Optional[str]:
    """Why a key is malformed (empty, absolute, an empty / ``.`` / ``..`` segment, control characters), or None."""
    if not isinstance(key, str) or not key:
        return 'empty key'
    if key.startswith('/'):
        return 'absolute key'
    if any(ord(char) < 32 for char in key):
        return 'control character in key'
    parts = key.split('/')
    if any(part in ('.', '..') for part in parts) or any(part == '' for part in parts[:-1]):
        return 'empty, "." or ".." segment'
    return None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def _error_code(exc: BaseException) -> str:
    response = getattr(exc, 'response', None) or {}
    return str((response.get('Error') or {}).get('Code') or type(exc).__name__)


def _absent(exc: BaseException) -> bool:
    code = _error_code(exc)
    return (code in ('404', 'NoSuchKey', 'NotFound', 'KeyError') or isinstance(exc, KeyError)
            or 'NoSuchKey' in str(exc))


# ── the registry ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SiteRecord:
    """One site in ``_shared/_sites/<site_id>.json``."""

    site_id: str
    prefix: str
    catalog_prefix: str = ''
    last_seen: str = ''
    tool_version: str = ''

    def to_json(self) -> bytes:
        body = {'format': SITE_RECORD_FORMAT, 'site_id': self.site_id, 'prefix': self.prefix,
                'catalog_prefix': self.catalog_prefix, 'last_seen': self.last_seen,
                'tool_version': self.tool_version}
        return json.dumps(body, indent=2, sort_keys=True).encode('utf-8')

    @classmethod
    def from_json(cls, raw: bytes, key: str) -> 'SiteRecord':
        data = json.loads(raw.decode('utf-8'))
        if not isinstance(data, dict) or data.get('format') != SITE_RECORD_FORMAT:
            raise ValueError(f'{key}: not an {SITE_RECORD_FORMAT} record')
        site_id = str(data.get('site_id') or '')
        if key != f'{SITES_DIR}{site_id}.json' or not SITE_ID_RE.fullmatch(site_id):
            raise ValueError(f'{key}: site_id {site_id!r} does not match the key')
        prefix = normalise_prefix(data.get('prefix'))
        catalog_prefix = normalise_prefix(data.get('catalog_prefix'))
        for value in (prefix, catalog_prefix):
            if value and key_problem(value + 'x'):
                raise ValueError(f'{key}: malformed prefix {value!r}')
            if value.startswith(SHARED_ROOT):
                raise ValueError(f'{key}: a site prefix may not lie below {SHARED_ROOT}')
        return cls(site_id=site_id, prefix=prefix, catalog_prefix=catalog_prefix,
                   last_seen=str(data.get('last_seen') or ''), tool_version=str(data.get('tool_version') or ''))


def record_prefixes(raw: bytes, key: str) -> Optional[Tuple[str, str]]:
    """``(prefix, catalog_prefix)`` of any registry object that names a usable ``prefix``, whatever its format
    (a newer release's record still marks its prefix as foreign); None when it names none."""
    try:
        data = json.loads(raw.decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get('prefix'), str):
        return None
    values = []
    for name in ('prefix', 'catalog_prefix'):
        value = normalise_prefix(data.get(name) if isinstance(data.get(name), str) else data.get('prefix'))
        if (value and key_problem(value + 'x')) or value.startswith(SHARED_ROOT):
            return None
        values.append(value)
    return values[0], values[1]


@dataclass
class RegistryView:
    """What one listing of ``_shared/_sites/`` gave: the records and, when the listing failed, why.

    ``sites`` holds the records that parse as ``anthive.site/1``; ``prefixes`` every registry object's
    prefixes (also of a record in another format), keyed by its object key; ``unusable`` the objects that name
    no usable prefix (a root site refuses deletes while there is one)."""

    sites: Dict[str, SiteRecord] = field(default_factory=dict)
    error: Optional[str] = None
    problems: List[str] = field(default_factory=list)   # records that did not parse as anthive.site/1
    prefixes: Dict[str, Tuple[str, str]] = field(default_factory=dict)
    unusable: List[str] = field(default_factory=list)
    read_at: float = 0.0


def read_registry(s3: Any, bucket: str) -> RegistryView:
    """List and parse every ``_shared/_sites/*.json``. A record that does not parse is left out and named in
    ``problems``; a failed listing or GET sets ``error`` (the caller decides how to fail closed)."""
    view = RegistryView(read_at=time.time())
    try:
        keys: List[str] = []
        for page in s3.get_paginator('list_objects_v2').paginate(Bucket=bucket, Prefix=SITES_DIR):
            keys.extend(str(obj['Key']) for obj in (page.get('Contents') or []))
        for key in sorted(keys):
            if not key.endswith('.json') or '/' in key[len(SITES_DIR):]:
                continue
            raw = s3.get_object(Bucket=bucket, Key=key)['Body'].read()
            prefixes = record_prefixes(raw, key)
            if prefixes is None:
                view.unusable.append(key)
            else:
                view.prefixes[key] = prefixes
            try:
                record = SiteRecord.from_json(raw, key)
            except (ValueError, UnicodeDecodeError) as exc:
                view.problems.append(str(exc))
                continue
            view.sites[record.site_id] = record
    except Exception as exc:  # noqa: BLE001 - any failure means "unknown", never "empty"
        view.error = f'cannot read the site registry {SITES_DIR} ({_error_code(exc)}: {exc})'
    return view


_REGISTRY_CACHE: 'weakref.WeakKeyDictionary[Any, Dict[str, RegistryView]]' = weakref.WeakKeyDictionary()
#: seconds a failed registry read is reused (a prefixed site whose read fails must not LIST before every delete)
FAILED_READ_CACHE_SECONDS = 60.0
_REGISTRY_LOCK = threading.Lock()


def cached_registry(s3: Any, bucket: str, max_age: float) -> RegistryView:
    """:func:`read_registry`, reused for ``max_age`` seconds per (client, bucket); a failed read for at most
    :data:`FAILED_READ_CACHE_SECONDS`."""
    now = time.time()
    with _REGISTRY_LOCK:
        try:
            per_client = _REGISTRY_CACHE.setdefault(s3, {})
        except TypeError:          # a client that takes no weak reference: never cached
            per_client = {}
        cached = per_client.get(bucket)
        if cached is not None:
            limit = max_age if cached.error is None else min(max_age, FAILED_READ_CACHE_SECONDS)
            if now - cached.read_at < limit:
                return cached
    view = read_registry(s3, bucket)
    with _REGISTRY_LOCK:
        try:
            _REGISTRY_CACHE.setdefault(s3, {})[bucket] = view
        except TypeError:
            pass
    return view


def forget_cached_registry(s3: Any = None) -> None:
    """Drop the cached registry (of one client, or all). Tests and the writers of a record call it."""
    with _REGISTRY_LOCK:
        if s3 is None:
            _REGISTRY_CACHE.clear()
        else:
            try:
                _REGISTRY_CACHE.pop(s3, None)
            except TypeError:
                pass


def claimed_by_another_site(view: RegistryView, catalog_prefix: str, own_prefix: str) -> List[str]:
    """Registry keys of the other sites whose ``s3.prefix`` is ``catalog_prefix`` or lies above it (a site's
    catalog prefix that another site owns). Empty for a catalog prefix equal to ``own_prefix`` or ''."""
    if not catalog_prefix or catalog_prefix == own_prefix:
        return []
    return sorted(key for key, (prefix, _catalog) in view.prefixes.items()
                  if prefix and prefix != own_prefix and catalog_prefix.startswith(prefix))


# ── the site's own identity ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class SiteIdentity:
    """Who is asking: the site id, its prefix and every root it may delete below in the data bucket."""

    site_id: str
    prefix: str
    catalog_prefix: str
    roots: Tuple[str, ...]
    registry_cache_seconds: float = 300.0
    #: the config names this bucket as its data bucket, so ``prefix`` is known; extra roots then count only
    #: below ``roots``
    data_bucket: bool = False


def site_identity(cfg: Optional[Dict[str, Any]] = None, bucket: Optional[str] = None) -> SiteIdentity:
    """This site's identity from its config. ``bucket`` other than ``s3.bucket`` (the ingestion bucket of a
    central watcher) gives only the incoming prefix and the deposit staging folder as roots."""
    import config as config_module  # noqa: PLC0415

    cfg = cfg if cfg is not None else config_module.get_config()
    prefix = normalise_prefix(config_module.get_s3_prefix(cfg))
    try:
        catalog_prefix = normalise_prefix(config_module.get_catalog_prefix(cfg))
    except Exception:  # noqa: BLE001
        catalog_prefix = prefix
    try:
        incoming = normalise_prefix(config_module.get_ingest_watch_settings(cfg)['prefix'])
    except Exception:  # noqa: BLE001 - an invalid watch block: no incoming root
        incoming = ''
    try:
        site_id = config_module.deposit_site_id(cfg)
    except Exception:  # noqa: BLE001
        site_id = 'site'
    try:
        staging = normalise_prefix(config_module.deposit_staging_root(cfg)) + site_id + '/'
    except Exception:  # noqa: BLE001
        staging = ''
    data_bucket = str((cfg.get('s3') or {}).get('bucket') or '')
    if data_bucket and (bucket is None or bucket == data_bucket):
        roots = tuple(sorted({prefix, catalog_prefix} | {root for root in (incoming, staging) if root}))
    else:
        # the ingestion bucket of a central watcher, or a config without the data bucket (the api of a site
        # with s3.api_access none): only the deposit prefixes are this site's, never the bucket root
        roots = tuple(sorted({root for root in (incoming, staging) if root}))
    try:
        cache_seconds = float(config_module.get_shared_bucket_settings(cfg)['registry_cache_seconds'])
    except Exception:  # noqa: BLE001
        cache_seconds = 300.0
    return SiteIdentity(site_id=site_id, prefix=prefix, catalog_prefix=catalog_prefix, roots=roots,
                        registry_cache_seconds=cache_seconds,
                        data_bucket=bool(data_bucket) and (bucket is None or bucket == data_bucket))


# ── the gate ────────────────────────────────────────────────────────────────────

#: Only lib/shared_gc.py holds this; with it a gate may delete below ``_shared/`` and write ``_shared/_gc/``.
_GC_CAPABILITY = object()


def gc_capability() -> object:
    """The capability object of the shared gc. ``tests/test_s3_gate.py`` fails when anything but
    ``lib/shared_gc.py`` calls this."""
    return _GC_CAPABILITY


class S3Gate:
    """Checks and carries out deletes and ``_shared/`` writes for one site in one bucket."""

    def __init__(self, s3: Any, bucket: str, identity: SiteIdentity, *, capability: Optional[object] = None,
                 registry: Optional[RegistryView] = None):
        self.s3 = s3
        self.bucket = bucket
        self.identity = identity
        self.is_gc = capability is _GC_CAPABILITY
        self._registry = registry

    @classmethod
    def for_config(cls, s3: Any, bucket: str, cfg: Optional[Dict[str, Any]] = None,
                   extra_roots: Iterable[str] = (), capability: Optional[object] = None) -> 'S3Gate':
        """The gate of the site the config describes. ``extra_roots`` are prefixes a caller names as its own
        (an explicit ``--catalog-prefix``, the pipeline's incoming and catalog prefixes). When the config names
        this bucket as its data bucket, an extra root counts only below a root the config gives (a site at the
        bucket root may name any prefix), so a prefixed site can never make another site's prefix its own. A
        config without the data bucket (the api, a central watcher's ingestion bucket, a pipeline configured by
        its caller) takes the caller's prefixes as they are. A key below ``_shared/`` or below a registered
        foreign prefix is refused at check time whatever the roots say."""
        identity = site_identity(cfg, bucket)
        extra = tuple(normalise_prefix(value) for value in extra_roots if value is not None)
        if identity.data_bucket:
            extra = tuple(root for root in extra if any(root.startswith(own) for own in identity.roots))
        if extra:
            identity = SiteIdentity(identity.site_id, identity.prefix, identity.catalog_prefix,
                                    tuple(sorted(set(identity.roots) | set(extra))),
                                    identity.registry_cache_seconds, identity.data_bucket)
        return cls(s3, bucket, identity, capability=capability)

    # registry -------------------------------------------------------------------

    def registry(self) -> RegistryView:
        if self._registry is None:
            return cached_registry(self.s3, self.bucket, self.identity.registry_cache_seconds)
        return self._registry

    def foreign_prefixes(self, view: Optional[RegistryView] = None) -> List[Tuple[str, str]]:
        """(registry key, prefix) of every non-empty prefix in the registry (s3 and catalog prefix of every
        object that names one, whatever its format) that is not this site's own prefix. The site id plays no
        part: sites on one host default to the same id, and a record is foreign by its prefix alone."""
        view = view or self.registry()
        own = self.own_prefixes(view)
        foreign: List[Tuple[str, str]] = []
        for key, values in sorted(view.prefixes.items()):
            for value in sorted(set(values)):
                if value and value not in own:
                    foreign.append((key, value))
        return foreign

    def own_prefixes(self, view: Optional[RegistryView] = None) -> set:
        """This site's prefixes in the foreign check: its ``s3.prefix``, and its catalog prefix unless another
        registry object names that prefix (or one above it) as its own ``s3.prefix``. A catalog prefix set to
        another site's prefix (a copied config line) must not make that site's keys this site's own."""
        view = view or self.registry()
        own = {self.identity.prefix}
        catalog = self.identity.catalog_prefix
        if catalog == self.identity.prefix or not claimed_by_another_site(view, catalog, self.identity.prefix):
            own.add(catalog)
        return own

    # deletes --------------------------------------------------------------------

    def check_delete(self, key: str) -> None:
        """Raise :class:`GateRefused` unless this site may delete ``key``."""
        problem = key_problem(key)
        if problem:
            raise GateRefused(str(key), problem)
        if key.startswith(SHARED_ROOT):
            if not self.is_gc:
                raise GateRefused(key, f'keys below {SHARED_ROOT} are deleted only by `ant shared gc`')
            return
        roots = self.identity.roots
        root_site = '' in roots
        view = self.registry()
        if view.error is not None:
            if root_site:
                raise GateRefused(key, f'this site owns the bucket root and {view.error}: it cannot tell '
                                       f'another site\'s keys from its own')
            log.warning('s3_gate: %s; deleting below this site\'s own prefix only', view.error)
        elif view.unusable:
            if root_site:
                raise GateRefused(key, f'this site owns the bucket root and the registry holds '
                                       f'{", ".join(view.unusable)}, which names no usable prefix: it cannot tell '
                                       f'that site\'s keys from its own')
            log.warning('s3_gate: registry objects without a usable prefix: %s', ', '.join(view.unusable))
        # a site nested below another site's prefix (``anthive/inner/`` below ``anthive/``) owns its own keys:
        # the longer prefix wins, and only the config's own prefixes count for that, never a caller's extra root
        own_depth = max((len(own) for own in self.own_prefixes(view) if own and key.startswith(own)), default=0)
        for record_key, prefix in self.foreign_prefixes(view):
            if key.startswith(prefix) and len(prefix) > own_depth:
                raise GateRefused(key, f'below the prefix {prefix!r} of the site registered in {record_key}')
        if root_site:
            return
        if not any(key.startswith(root) for root in roots):
            raise GateRefused(key, f'outside this site\'s roots {list(roots)}')

    def check_write(self, key: str) -> None:
        """Raise :class:`GateRefused` for a plain write (upload, put, copy target) this site must never make: a
        malformed key, a key below ``_shared/`` (written only through :meth:`put_shared` and friends) or a key
        below another registered site's prefix (the longer of two nested prefixes owns a key, as for deletes).
        Unlike a delete, an unreadable registry does not stop a write (it would stop every publication of a
        root site); it is logged. The dataset pushers call it (ant-sync push, the ingest pipeline's catalog
        push, the h5ad merge), so a store folder or a catalog prefix named like another site's prefix cannot
        write over that site's objects."""
        problem = key_problem(key)
        if problem:
            raise GateRefused(str(key), problem)
        if key.startswith(SHARED_ROOT):
            raise GateRefused(key, f'{SHARED_ROOT} is written only by `ant shared` (create-only, verified)')
        view = self.registry()
        if view.error is not None:
            log.warning('s3_gate: %s; writing %s without the foreign-prefix check', view.error, key)
            return
        own_depth = max((len(own) for own in self.own_prefixes(view) if own and key.startswith(own)), default=0)
        for record_key, prefix in self.foreign_prefixes(view):
            if key.startswith(prefix) and len(prefix) > own_depth:
                raise GateRefused(key, f'below the prefix {prefix!r} of the site registered in {record_key}: '
                                       f'never written from here')

    def delete_object(self, key: str, **kwargs: Any) -> Any:
        """One ``DeleteObject`` after :meth:`check_delete` (extra arguments such as ``IfMatch`` pass through)."""
        self.check_delete(key)
        return self.s3.delete_object(Bucket=self.bucket, Key=key, **kwargs)

    def delete_objects(self, keys: Sequence[str]) -> Tuple[int, List[Tuple[str, str]]]:
        """Batch delete (1000 per call). Every key is checked first; a refused key fails the whole call
        before anything is deleted. Returns ``(deleted count, [(key, error message)])``."""
        for key in keys:
            self.check_delete(key)
        deleted = 0
        errors: List[Tuple[str, str]] = []
        for start in range(0, len(keys), 1000):
            batch = list(keys[start:start + 1000])
            if not batch:
                continue
            response = self.s3.delete_objects(Bucket=self.bucket,
                                              Delete={'Objects': [{'Key': key} for key in batch], 'Quiet': True})
            failed = list((response or {}).get('Errors') or [])
            deleted += len(batch) - len(failed)
            errors.extend((str(err.get('Key')), str(err.get('Message'))) for err in failed)
        return deleted, errors

    # writes below _shared/ --------------------------------------------------------

    def check_shared_write(self, key: str) -> str:
        """Kind of a ``_shared/`` write this site may make (``data``, ``site_record``, ``gc``); raises otherwise."""
        problem = key_problem(key)
        if problem:
            raise GateRefused(str(key), problem)
        if not key.startswith(SHARED_ROOT):
            raise GateRefused(key, f'not below {SHARED_ROOT}')
        if key.startswith(SITES_DIR):
            if key != f'{SITES_DIR}{self.identity.site_id}.json':
                raise GateRefused(key, f'a site writes only its own record {SITES_DIR}{self.identity.site_id}.json')
            return 'site_record'
        if key.startswith(GC_DIR):
            if not self.is_gc:
                raise GateRefused(key, f'only `ant shared gc` writes {GC_DIR}')
            return 'gc'
        return 'data'

    def _head(self, key: str) -> Optional[Dict[str, Any]]:
        try:
            return self.s3.head_object(Bucket=self.bucket, Key=key)
        except Exception as exc:  # noqa: BLE001
            if _absent(exc):
                return None
            raise

    def _require_absent(self, key: str, sha256: str) -> bool:
        """True when ``key`` is free. An existing object with the same sha256 is the same content (folder names
        are content-derived): False, nothing to write. Anything else there is refused."""
        head = self._head(key)
        if head is None:
            return True
        stored = str((head.get('Metadata') or {}).get('sha256') or '')
        if stored and stored == sha256:
            return False
        raise GateRefused(key, f'{SHARED_ROOT} objects are immutable and this one exists '
                               f'(sha256 {stored[:12] or "unknown"}, wanted {sha256[:12]})')

    def _verify(self, key: str, sha256: str, size: int) -> Dict[str, Any]:
        head = self._head(key)
        if head is None:
            raise IOError(f'{key} is missing right after its write')
        if int(head.get('ContentLength', -1)) != int(size):
            raise IOError(f'{key} has {head.get("ContentLength")} bytes, expected {size}')
        stored = str((head.get('Metadata') or {}).get('sha256') or '')
        if stored != sha256:
            raise IOError(f'{key} carries sha256 {stored[:12] or "(none)"}, expected {sha256[:12]}')
        return head

    def put_shared(self, key: str, body: bytes, sha256: str, content_type: str = 'application/octet-stream') -> bool:
        """Create a small ``_shared/`` data object (never over an existing one). Returns False when the same
        content was already there. Verified by a HEAD afterwards."""
        if self.check_shared_write(key) != 'data':
            raise GateRefused(key, 'use write_site_record / write_gc_state for this key')
        if not self._require_absent(key, sha256):
            return False
        kwargs = {'Bucket': self.bucket, 'Key': key, 'Body': body, 'ContentType': content_type,
                  'Metadata': {'sha256': sha256}}
        try:
            self.s3.put_object(IfNoneMatch='*', **kwargs)
        except TypeError:                          # a client without conditional writes
            self.s3.put_object(**kwargs)
        except Exception as exc:  # noqa: BLE001
            code = _error_code(exc)
            if code in ('PreconditionFailed', '412', 'ConditionalRequestConflict'):
                if not self._require_absent(key, sha256):
                    return False
                raise
            if code in ('NotImplemented', '501', 'InvalidArgument'):
                if not self._require_absent(key, sha256):
                    return False
                self.s3.put_object(**kwargs)
            else:
                raise
        self._verify(key, sha256, len(body))
        return True

    def upload_shared(self, path: Any, key: str, sha256: str, size: int,
                      extra_metadata: Optional[Dict[str, str]] = None, **transfer: Any) -> bool:
        """Upload a local file to a free ``_shared/`` key (HEAD first, then a HEAD after that checks size and
        sha256; the ETag check against the local file is the caller's). False when the same content is
        already there."""
        if self.check_shared_write(key) != 'data':
            raise GateRefused(key, 'not a data key')
        if not self._require_absent(key, sha256):
            return False
        metadata = {**(extra_metadata or {}), 'sha256': sha256}
        self.s3.upload_file(str(path), self.bucket, key, ExtraArgs={'Metadata': metadata}, **transfer)
        self._verify(key, sha256, size)
        return True

    def copy_into_shared(self, source_key: str, key: str, sha256: str, size: int, source_etag: str,
                         single_copy_max: int = 5 * 1024 ** 3,
                         extra_metadata: Optional[Dict[str, str]] = None) -> bool:
        """Server-side copy of ``source_key`` (pinned to ``source_etag``) to a free ``_shared/`` key, with the
        sha256 the caller computed from the local file that matches the source. False when already there."""
        if self.check_shared_write(key) != 'data':
            raise GateRefused(key, 'not a data key')
        if not self._require_absent(key, sha256):
            return False
        source = {'Bucket': self.bucket, 'Key': source_key}
        condition = f'"{source_etag.strip(chr(34))}"'
        metadata = {**(extra_metadata or {}), 'sha256': sha256}
        if size <= single_copy_max:
            self.s3.copy_object(Bucket=self.bucket, Key=key, CopySource=source, Metadata=metadata,
                                MetadataDirective='REPLACE', CopySourceIfMatch=condition)
        else:
            self.s3.copy(source, self.bucket, key, ExtraArgs={'Metadata': metadata,
                                                             'MetadataDirective': 'REPLACE',
                                                             'CopySourceIfMatch': condition})
        self._verify(key, sha256, size)
        return True

    def write_site_record(self, record: SiteRecord) -> str:
        """Write this site's registry record (the only ``_shared/_sites/`` key it may write). Refuses when the
        record there names another prefix: two sites with one site id would hide each other."""
        key = f'{SITES_DIR}{record.site_id}.json'
        if record.site_id != self.identity.site_id:
            raise GateRefused(key, 'a site writes only its own record')
        self.check_shared_write(key)
        try:
            existing = self.s3.get_object(Bucket=self.bucket, Key=key)['Body'].read()
        except Exception as exc:  # noqa: BLE001
            if not _absent(exc):
                raise
            existing = None
        view = read_registry(self.s3, self.bucket)
        if view.error is None:
            claimed = claimed_by_another_site(view, record.catalog_prefix, record.prefix)
            if claimed:
                raise GateRefused(key, f'this site\'s catalog prefix {record.catalog_prefix!r} lies below the prefix of '
                                       f'the site registered in {", ".join(claimed)}: fix ingest_watch.catalog_prefix '
                                       f'(datasets.catalog_prefix in site.yaml), or this site writes into that '
                                       f'site\'s keys')
        if existing is not None:
            old = record_prefixes(existing, key)
            if old is None:
                raise GateRefused(key, f'{key} exists and names no usable prefix (another format?): not '
                                       f'overwritten; look at it, then remove it with `ant shared forget-site`')
            if old != (record.prefix, record.catalog_prefix):
                raise GateRefused(key, f'site id {record.site_id!r} is registered with prefix {old[0]!r} (catalog '
                                       f'{old[1]!r}); this site has {record.prefix!r} (catalog '
                                       f'{record.catalog_prefix!r}). Give each site its own site.name '
                                       f'(datasets.site_id), or remove the stale record with '
                                       f'`ant shared forget-site {record.site_id} --apply`')
        self.s3.put_object(Bucket=self.bucket, Key=key, Body=record.to_json(), ContentType='application/json',
                           CacheControl='no-cache')
        forget_cached_registry(self.s3)
        return key

    def write_gc_state(self, key: str, body: bytes) -> None:
        """Write a ``_shared/_gc/`` object (gc only)."""
        if self.check_shared_write(key) != 'gc':
            raise GateRefused(key, f'not a {GC_DIR} key')
        self.s3.put_object(Bucket=self.bucket, Key=key, Body=body, ContentType='application/json',
                           CacheControl='no-cache')


def tool_version() -> str:
    """The release of this checkout (``__version__`` of ``lib/__init__.py``, read as text: ``lib`` is on
    ``sys.path`` as a folder, not importable as a package)."""
    from pathlib import Path  # noqa: PLC0415

    try:
        text = (Path(__file__).resolve().parent / '__init__.py').read_text(encoding='utf-8')
    except OSError:
        return ''
    match = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', text)
    return match.group(1) if match else ''


# ── module-level helpers for the call sites ─────────────────────────────────────


def gate_for(s3: Any, bucket: str, cfg: Optional[Dict[str, Any]] = None, extra_roots: Iterable[str] = ()) -> S3Gate:
    """The gate of this site (config from ``cfg`` or the loaded anthive config)."""
    return S3Gate.for_config(s3, bucket, cfg, extra_roots=extra_roots)


def delete_object(s3: Any, bucket: str, key: str, *, cfg: Optional[Dict[str, Any]] = None,
                  extra_roots: Iterable[str] = (), **kwargs: Any) -> Any:
    """``s3.delete_object`` through the gate. Raises :class:`GateRefused` for a key this site may not delete."""
    return gate_for(s3, bucket, cfg, extra_roots).delete_object(key, **kwargs)


def delete_objects(s3: Any, bucket: str, keys: Sequence[str], *, cfg: Optional[Dict[str, Any]] = None,
                   extra_roots: Iterable[str] = ()) -> Tuple[int, List[Tuple[str, str]]]:
    """Batch delete through the gate (every key checked before the first delete)."""
    return gate_for(s3, bucket, cfg, extra_roots).delete_objects(list(keys))


def check_write(s3: Any, bucket: str, key: str, *, cfg: Optional[Dict[str, Any]] = None) -> None:
    """:meth:`S3Gate.check_write` for this site (config from ``cfg`` or the loaded anthive config)."""
    gate_for(s3, bucket, cfg).check_write(key)


def register_site(s3: Any, bucket: str, cfg: Optional[Dict[str, Any]] = None) -> str:
    """Write (or refresh) this site's record ``_shared/_sites/<site_id>.json``. Returns the key."""
    gate = gate_for(s3, bucket, cfg)
    identity = gate.identity
    record = SiteRecord(site_id=identity.site_id, prefix=identity.prefix, catalog_prefix=identity.catalog_prefix,
                        last_seen=_now_iso(), tool_version=tool_version())
    return gate.write_site_record(record)

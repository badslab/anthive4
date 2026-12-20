"""The one gate for S3 writes and deletes (doc/DESIGN_multi_bucket.md, "Who may write what").

Every S3 delete in ``lib/`` and ``bin/`` goes through :func:`delete_object` / :func:`delete_objects` here
(``tests/test_s3_gate.py`` fails on a raw ``delete_object`` / ``delete_objects`` call anywhere else), and the
dataset pushers (ant-sync push, the ingest pipeline's catalog push, the h5ad merge) check every upload with
:func:`check_write` first. The rules, for a key of a physical bucket:

1. a malformed key is refused;
2. the ingestion zone stays as before named buckets: writes below the incoming prefix and the deposit staging
   root, deletes below the incoming prefix and this site's own staging folder (and, outside every named
   bucket, below the roots a caller names), unless the key lies in a read-only bucket;
3. any other key must lie in one of this site's named buckets (``lib/storage.py``; the longest prefix wins),
   and that bucket must have ``mode: rw`` and a marker that names this site as its writer (a bucket without a
   marker is allowed with a warning, see ``storage.marker_verdict``);
4. the marker object itself is written only by ``ant storage init-bucket`` (:meth:`S3Gate.write_marker`);
5. site-level keys (a file at the bucket prefix, anything below a ``_`` folder: ``_catalog/``, ``_library/``,
   ``_facet_tests/``, the caches) only in the default bucket;
6. dataset keys only for a collection folder that exists in this site's store, whose ``bucket:`` is this
   bucket, and whose dataset has no ``source:`` block (a copy, phase 1).

``ant storage move``, ``drop-old`` and ``drop-collection`` work on a collection while its ``bucket:`` names
another bucket than the one they touch (the copy is made before the line changes, the old copy is removed after)
or while its folder is gone from the store. They pass ``explicit_collections`` (``{collection: bucket name}``):
for those collections the named bucket replaces the ``bucket:`` line and a missing folder is allowed. Every
other rule (mode rw, a marker naming this site, no ``source:`` block, site-level keys) stays.

Rule 6 makes a nested prefix harmless: a site at the bucket root never touches ``intern/...``, because its
store has no ``intern`` collection. A key outside every named bucket in a bucket the site does not name as a
data bucket (a central watcher's ingestion bucket) may be written as before, and deleted only below the
ingestion roots. The router (``lib/s3_router.py``) refuses writes to read-only buckets a second time, before
any request is sent.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import storage as storage_module

log = logging.getLogger(__name__)


class GateRefused(PermissionError):
    """The gate refused a delete or a write. ``code`` is what S3 error handlers log (``S3GateRefused``);
    ``reason_code`` says which rule (``malformed``, ``outside``, ``read_only_bucket``, ``marker_<verdict>``,
    ``marker_key``, ``site_level_not_default``, ``no_collection``, ``other_bucket``, ``copied_dataset``)."""

    code = 'S3GateRefused'

    def __init__(self, key: str, reason: str, reason_code: str = 'refused'):
        super().__init__(f'refusing {key!r}: {reason}')
        self.key = key
        self.reason = reason
        self.reason_code = reason_code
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


# ── the site's own identity ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class SiteIdentity:
    """Who is asking: the site name, its buckets and store, and the ingestion roots."""

    site_id: str
    storage: storage_module.Storage
    #: where this site writes deposits: the incoming prefix and the deposit staging root
    write_roots: Tuple[str, ...]
    #: where it deletes them: the incoming prefix and its own staging folder
    delete_roots: Tuple[str, ...]
    #: the watcher's catalog prefix ('' or ``x/``); equal to the default bucket's prefix on a storage: site
    catalog_prefix: str = ''


def site_identity(cfg: Optional[Dict[str, Any]] = None, store: Optional[Path] = None) -> SiteIdentity:
    """This site's identity from its config (``store`` default: the configured h5adstore)."""
    import config as config_module  # noqa: PLC0415

    cfg = cfg if cfg is not None else config_module.get_config()
    storage = storage_module.from_config(cfg, store)
    try:
        incoming = normalise_prefix(config_module.get_ingest_watch_settings(cfg)['prefix'])
    except Exception:  # noqa: BLE001 - an invalid watch block: no incoming root
        incoming = ''
    try:
        staging_root = normalise_prefix(config_module.deposit_staging_root(cfg))
    except Exception:  # noqa: BLE001
        staging_root = ''
    own_staging = staging_root + storage.site + '/' if staging_root and storage.site else ''
    try:
        catalog_prefix = normalise_prefix(config_module.get_catalog_prefix(cfg))
    except Exception:  # noqa: BLE001
        catalog_prefix = storage.default.prefix if storage.default else ''
    return SiteIdentity(site_id=storage.site, storage=storage,
                        write_roots=tuple(root for root in (incoming, staging_root) if root),
                        delete_roots=tuple(root for root in (incoming, own_staging) if root),
                        catalog_prefix=catalog_prefix)


def _dataset_md(store: Path, rel_parts: List[str]) -> Optional[Path]:
    """The dataset ``.md`` a store file belongs to (``<stem>.<suffixes>`` next to ``<stem>.md``, or an archived
    version below ``_versions/<stem>/``), or None."""
    if '_versions' in rel_parts[:-1]:
        index = rel_parts.index('_versions')
        if index + 1 < len(rel_parts):
            candidate = store.joinpath(*rel_parts[:index], rel_parts[index + 1] + '.md')
            return candidate if candidate.is_file() else None
        return None
    folder = store.joinpath(*rel_parts[:-1])
    pieces = rel_parts[-1].split('.')
    for count in range(len(pieces) - 1, 0, -1):
        candidate = folder / ('.'.join(pieces[:count]) + '.md')
        if candidate.is_file():
            return candidate
    return None


# ── the gate ────────────────────────────────────────────────────────────────────


class S3Gate:
    """Checks and carries out writes and deletes for one site in one physical bucket."""

    def __init__(self, s3: Any, bucket: str, identity: SiteIdentity, extra_roots: Iterable[str] = (),
                 explicit_collections: Optional[Dict[str, str]] = None):
        self.s3 = s3
        #: collection -> bucket name an operator command works on explicitly (see the module docstring)
        self.explicit_collections = dict(explicit_collections or {})
        self.bucket = bucket
        self.identity = identity
        given = [normalise_prefix(value) for value in extra_roots if value is not None]
        self.extra_roots = tuple(root for root in given if root)
        #: '' among the extra roots: the caller works at the root of a bucket. Counted only on a site without any
        #: bucket in its config (a tool handed a bucket of its own, the tests' fake buckets), as before named
        #: buckets; a site with buckets lets its named-bucket rules decide.
        self.root_declared = '' in given

    @classmethod
    def for_config(cls, s3: Any, bucket: str, cfg: Optional[Dict[str, Any]] = None,
                   extra_roots: Iterable[str] = (), store: Optional[Path] = None,
                   explicit_collections: Optional[Dict[str, str]] = None) -> 'S3Gate':
        """The gate of the site the config describes. ``extra_roots`` are deletion roots a caller names for a
        bucket outside the site's named buckets (a central watcher's ingestion bucket); inside a named bucket the
        rules above decide alone. ``store`` is the h5adstore the dataset keys belong to (default: the config's)."""
        return cls(s3, bucket, site_identity(cfg, store), extra_roots=extra_roots,
                   explicit_collections=explicit_collections)

    @property
    def storage(self) -> storage_module.Storage:
        return self.identity.storage

    # rules ----------------------------------------------------------------------

    def named_bucket(self, key: str) -> Optional[storage_module.Bucket]:
        return self.storage.resolve_key(self.bucket, key)

    def _check(self, key: str, deleting: bool) -> None:
        problem = key_problem(key)
        if problem:
            raise GateRefused(str(key), problem, 'malformed')
        named = self.named_bucket(key)
        roots = self.identity.delete_roots if deleting else self.identity.write_roots
        if any(key.startswith(root) for root in roots):
            if named is not None and not named.writable:
                raise GateRefused(key, f'bucket {named.name!r} is read-only on this site', 'read_only_bucket')
            return
        if named is None:
            if self.bucket in self.storage.physical_buckets():
                raise GateRefused(key, f'outside every named bucket of this site in s3://{self.bucket}/',
                                  'outside')
            if not deleting:
                return             # the ingestion bucket of a central watcher: writes as before named buckets
            if any(key.startswith(root) for root in self.extra_roots):
                return
            if self.root_declared and not self.storage.enabled:
                return
            raise GateRefused(key, f'outside this site\'s deposit roots {list(roots + self.extra_roots)}',
                              'outside')
        if not named.writable:
            raise GateRefused(key, f'bucket {named.name!r} is read-only on this site', 'read_only_bucket')
        verdict = storage_module.write_verdict(self.s3, named, self.identity.site_id)
        if not verdict.allows_write:
            raise GateRefused(key, verdict.message, f'marker_{verdict.code}')
        rel = key[len(named.prefix):]
        catalog = self.identity.catalog_prefix
        if (named.name == self.storage.default_name and catalog != named.prefix and catalog.startswith(named.prefix)
                and key.startswith(catalog)):
            rel = key[len(catalog):]   # a legacy watcher catalog prefix nested inside s3.prefix
        if rel == storage_module.MARKER_NAME:
            raise GateRefused(key, 'the bucket marker is written only by `ant storage init-bucket`', 'marker_key')
        parts = rel.split('/')
        if len(parts) == 1 or parts[0].startswith('_'):
            if named.name != self.storage.default_name:
                raise GateRefused(key, f'site-level keys go only to the default bucket '
                                       f'{self.storage.default_name!r}, not to {named.name!r}',
                                  'site_level_not_default')
            return
        store = self.storage.store
        collection = store / parts[0] if store is not None else None
        explicit = self.explicit_collections.get(parts[0])
        if explicit is None and (collection is None or not collection.is_dir()):
            raise GateRefused(key, f'{parts[0]!r} is not a collection of this site\'s store; this site writes '
                                   f'and deletes only below its own collections', 'no_collection')
        declared = explicit or storage_module.bucket_of(collection, self.storage.default_name)
        if declared != named.name:
            raise GateRefused(key, f'collection {parts[0]!r} is in bucket {declared!r}, not in {named.name!r}',
                              'other_bucket')
        md_path = _dataset_md(store, parts) if store is not None else None
        if md_path is not None and storage_module.is_copy(md_path):
            raise GateRefused(key, f'{md_path.name} is a copied dataset; change it on the site that owns it',
                              'copied_dataset')

    def check_delete(self, key: str) -> None:
        """Raise :class:`GateRefused` unless this site may delete ``key``."""
        self._check(key, deleting=True)

    def check_write(self, key: str) -> None:
        """Raise :class:`GateRefused` unless this site may write ``key`` (an upload, a put, a copy target)."""
        self._check(key, deleting=False)

    # carrying out ------------------------------------------------------------------

    def delete_object(self, key: str, **kwargs: Any) -> Any:
        """One ``DeleteObject`` after :meth:`check_delete` (extra arguments such as ``IfMatch`` pass through)."""
        self.check_delete(key)
        return self.s3.delete_object(Bucket=self.bucket, Key=key, **kwargs)

    def delete_objects(self, keys: Sequence[str]) -> Tuple[int, List[Tuple[str, str]]]:
        """Batch delete (1000 per call, one call per key pair when a router holds several). Every key is checked
        first; a refused key fails the whole call before anything is deleted. Returns ``(deleted count,
        [(key, error message)])``."""
        keys = list(keys)
        for key in keys:
            self.check_delete(key)
        client_for = getattr(self.s3, 'client_for', None)
        groups: Dict[int, List[str]] = {}
        for key in keys:
            group = id(client_for(self.bucket, key)) if callable(client_for) else 0
            groups.setdefault(group, []).append(key)
        deleted = 0
        errors: List[Tuple[str, str]] = []
        for group_keys in groups.values():
            for start in range(0, len(group_keys), 1000):
                batch = group_keys[start:start + 1000]
                response = self.s3.delete_objects(Bucket=self.bucket,
                                                  Delete={'Objects': [{'Key': key} for key in batch], 'Quiet': True})
                failed = list((response or {}).get('Errors') or [])
                deleted += len(batch) - len(failed)
                errors.extend((str(err.get('Key')), str(err.get('Message'))) for err in failed)
        return deleted, errors

    def write_marker(self, name: str, dry_run: bool = False) -> Dict[str, Any]:
        """Write the marker of named bucket ``name`` (``ant storage init-bucket``): this site as its writer."""
        bucket = self.storage.bucket(name)
        if bucket.bucket != self.bucket:
            raise GateRefused(bucket.marker_key, f'bucket {name!r} is not in s3://{self.bucket}/', 'outside')
        return storage_module.init_bucket(self.s3, bucket, self.identity.site_id, dry_run=dry_run)


# ── module-level helpers for the call sites ─────────────────────────────────────


def gate_for(s3: Any, bucket: str, cfg: Optional[Dict[str, Any]] = None, extra_roots: Iterable[str] = (),
             store: Optional[Path] = None, explicit_collections: Optional[Dict[str, str]] = None) -> S3Gate:
    """The gate of this site (config from ``cfg`` or the loaded anthive config)."""
    return S3Gate.for_config(s3, bucket, cfg, extra_roots=extra_roots, store=store,
                             explicit_collections=explicit_collections)


def delete_object(s3: Any, bucket: str, key: str, *, cfg: Optional[Dict[str, Any]] = None,
                  extra_roots: Iterable[str] = (), store: Optional[Path] = None, **kwargs: Any) -> Any:
    """``s3.delete_object`` through the gate. Raises :class:`GateRefused` for a key this site may not delete."""
    return gate_for(s3, bucket, cfg, extra_roots, store).delete_object(key, **kwargs)


def delete_objects(s3: Any, bucket: str, keys: Sequence[str], *, cfg: Optional[Dict[str, Any]] = None,
                   extra_roots: Iterable[str] = (), store: Optional[Path] = None) -> Tuple[int, List[Tuple[str, str]]]:
    """Batch delete through the gate (every key checked before the first delete)."""
    return gate_for(s3, bucket, cfg, extra_roots, store).delete_objects(list(keys))


def check_write(s3: Any, bucket: str, key: str, *, cfg: Optional[Dict[str, Any]] = None,
                store: Optional[Path] = None) -> None:
    """:meth:`S3Gate.check_write` for this site (config from ``cfg`` or the loaded anthive config)."""
    gate_for(s3, bucket, cfg, store=store).check_write(key)

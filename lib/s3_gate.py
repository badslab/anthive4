"""The one gate for S3 writes and deletes.

Every S3 delete in ``lib/`` and ``bin/`` goes through :func:`delete_object` / :func:`delete_objects` here
(``tests/test_s3_gate.py`` fails on a raw ``delete_object`` / ``delete_objects`` call anywhere else), and the
dataset pushers (ant-sync push, the ingest pipeline's catalog push, the h5ad merge) check every upload with
:func:`check_write` first. A site has one bucket (2.55.0). The rules, for a key of a physical bucket:

1. a malformed key is refused;
2. the ingestion zone: writes below the incoming prefix and the deposit staging root, deletes below the incoming
   prefix and this site's own staging folder;
3. any other key in the site's bucket must lie below its prefix, and the bucket's marker must name this site as
   its writer (a bucket without a marker is allowed with a warning, see ``storage.marker_verdict``); so a
   watcher configured with another site's bucket writes nothing there;
4. the marker object itself is written only by ``ant storage init-bucket`` (:meth:`S3Gate.write_marker`);
5. site-level keys (a file at the bucket prefix, anything below a ``_`` folder: ``_catalog/``, ``_library/``,
   ``_facet_tests/``, the caches) are allowed;
6. dataset keys only for a collection folder that exists in this site's store, whose ``index.md`` names no other
   bucket, and whose dataset has no ``source:`` block (a 2.54 copy).

Rule 6 makes a nested prefix harmless: a site at the bucket root never touches ``intern/...``, because its
store has no ``intern`` collection. A key in a bucket that is not the site's (a central watcher's ingestion
bucket) may be written, and deleted only below the ingestion roots or the caller's ``extra_roots``.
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
    ``reason_code`` says which rule (``malformed``, ``outside``, ``marker_<verdict>``, ``marker_key``,
    ``no_collection``, ``other_bucket``, ``copied_dataset``)."""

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
    """Who is asking: the site name, its bucket and store, and the ingestion roots."""

    site_id: str
    storage: storage_module.Storage
    #: where this site writes deposits: the incoming prefix and the deposit staging root
    write_roots: Tuple[str, ...]
    #: where it deletes them: the incoming prefix and its own staging folder
    delete_roots: Tuple[str, ...]
    #: the watcher's catalog prefix ('' or ``x/``); equal to the bucket's prefix on a storage: site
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
    """The dataset ``.md`` a store file belongs to (``storage.dataset_md_of``), or None."""
    return storage_module.dataset_md_of(store.joinpath(*rel_parts))


# ── the gate ────────────────────────────────────────────────────────────────────


class S3Gate:
    """Checks and carries out writes and deletes for one site in one physical bucket."""

    def __init__(self, s3: Any, bucket: str, identity: SiteIdentity, extra_roots: Iterable[str] = ()):
        self.s3 = s3
        self.bucket = bucket
        self.identity = identity
        given = [normalise_prefix(value) for value in extra_roots if value is not None]
        self.extra_roots = tuple(root for root in given if root)
        #: '' among the extra roots: the caller works at the root of a bucket. Counted only on a site without a
        #: bucket in its config (a tool handed a bucket of its own, the tests' fake buckets).
        self.root_declared = '' in given

    @classmethod
    def for_config(cls, s3: Any, bucket: str, cfg: Optional[Dict[str, Any]] = None,
                   extra_roots: Iterable[str] = (), store: Optional[Path] = None) -> 'S3Gate':
        """The gate of the site the config describes. ``extra_roots`` are deletion roots a caller names for a
        bucket that is not the site's (a central watcher's ingestion bucket); in the site's bucket the rules
        above decide alone. ``store`` is the h5adstore the dataset keys belong to (default: the config's)."""
        return cls(s3, bucket, site_identity(cfg, store), extra_roots=extra_roots)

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
            return
        if named is None:
            if self.bucket in self.storage.physical_buckets():
                raise GateRefused(key, f'outside the prefix of this site\'s bucket s3://{self.bucket}/', 'outside')
            if not deleting:
                return             # the ingestion bucket of a central watcher
            if any(key.startswith(root) for root in self.extra_roots):
                return
            if self.root_declared and not self.storage.enabled:
                return
            raise GateRefused(key, f'outside this site\'s deposit roots {list(roots + self.extra_roots)}',
                              'outside')
        verdict = storage_module.write_verdict(self.s3, named, self.identity.site_id)
        if not verdict.allows_write:
            raise GateRefused(key, verdict.message, f'marker_{verdict.code}')
        rel = key[len(named.prefix):]
        catalog = self.identity.catalog_prefix
        if catalog != named.prefix and catalog.startswith(named.prefix) and key.startswith(catalog):
            rel = key[len(catalog):]   # a legacy watcher catalog prefix nested inside s3.prefix
        if rel == storage_module.MARKER_NAME:
            raise GateRefused(key, 'the bucket marker is written only by `ant storage init-bucket`', 'marker_key')
        parts = rel.split('/')
        if len(parts) == 1 or parts[0].startswith('_'):
            return
        store = self.storage.store
        collection = store / parts[0] if store is not None else None
        if collection is None or not collection.is_dir():
            raise GateRefused(key, f'{parts[0]!r} is not a collection of this site\'s store; this site writes '
                                   f'and deletes only below its own collections', 'no_collection')
        declared = storage_module.declared_bucket(collection)
        if declared and declared != named.name:
            raise GateRefused(key, f'collection {parts[0]!r} names bucket {declared!r} in its index.md, not this '
                                   f'site\'s bucket {named.name!r}; remove the bucket: line', 'other_bucket')
        md_path = _dataset_md(store, parts) if store is not None else None
        if md_path is not None and storage_module.is_copy(md_path):
            raise GateRefused(key, f'{md_path.name} has a source: block (a 2.54 copy); '
                                   f'{storage_module.COPY_ADVICE}', 'copied_dataset')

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
        """Batch delete (1000 per call). Every key is checked first; a refused key fails the whole call before
        anything is deleted. Returns ``(deleted count, [(key, error message)])``."""
        keys = list(keys)
        for key in keys:
            self.check_delete(key)
        deleted = 0
        errors: List[Tuple[str, str]] = []
        for start in range(0, len(keys), 1000):
            batch = keys[start:start + 1000]
            response = self.s3.delete_objects(Bucket=self.bucket,
                                              Delete={'Objects': [{'Key': key} for key in batch], 'Quiet': True})
            failed = list((response or {}).get('Errors') or [])
            deleted += len(batch) - len(failed)
            errors.extend((str(err.get('Key')), str(err.get('Message'))) for err in failed)
        return deleted, errors

    def write_marker(self, name: str, dry_run: bool = False) -> Dict[str, Any]:
        """Write the marker of the site's bucket ``name`` (``ant storage init-bucket``): this site as its
        writer."""
        bucket = self.storage.bucket(name)
        if bucket.bucket != self.bucket:
            raise GateRefused(bucket.marker_key, f'bucket {name!r} is not in s3://{self.bucket}/', 'outside')
        return storage_module.init_bucket(self.s3, bucket, self.identity.site_id, dry_run=dry_run)


# ── module-level helpers for the call sites ─────────────────────────────────────


def gate_for(s3: Any, bucket: str, cfg: Optional[Dict[str, Any]] = None, extra_roots: Iterable[str] = (),
             store: Optional[Path] = None) -> S3Gate:
    """The gate of this site (config from ``cfg`` or the loaded anthive config)."""
    return S3Gate.for_config(s3, bucket, cfg, extra_roots=extra_roots, store=store)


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

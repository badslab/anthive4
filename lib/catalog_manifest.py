"""Catalog manifest builder.

Writes ``s3://<bucket>/<s3.prefix>_catalog/manifest.json`` on every ingest / build-all
run (``manifest_key``; the bucket root for a site without a prefix) so that mus (and any other tooling) can validate sidecar fields
against the canonical list of data_projects / file_ids / basenames /
titles before a deposit reaches anthive's ingest gate.

The manifest reflects the LOCAL catalog state at time of write — what's
in ``data/h5adstore/``. Anthive's ingest tools always produce a fresh
manifest; there's no merge-with-S3 step, so the file is authoritative
per-run.

## Schema (version 1)

```json
{
  "version": 1,
  "updated_at": "2026-06-24T18:55:00Z",
  "data_projects": {
    "Sun2026": {
      "group_id": "S26",
      "datasets": {
        "AQR": {
          "basename": "adata_qc_removed_clusters.h5ad",
          "title":    "adata_qc_removed_clusters",
          "inactive": false
        }
      }
    }
  }
}
```

## What's included / excluded

- ``index.md`` and ``README.md`` are NOT datasets (group-level docs).
- Folders prefixed with ``_`` or ``.`` are skipped (staging / archive).
- ``.h5ad`` and ``.duckdb`` need NOT exist locally for an entry to land —
  the ``.md`` is the source of truth; presence-of-data is the ingester's
  problem at the next step.
- **Inactive datasets ARE included** with ``inactive: true``. This is the
  whole point: mus surfaces a warning when the user references an inactive
  dataset rather than silently failing the lookup.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

from h5adstore import catalog_dataset_mds
from md_check import generate_file_id, generate_group_id
from metadata import parse_md_file

MANIFEST_VERSION = 1
DEFAULT_S3_KEY = "_catalog/manifest.json"


def _iso_z(dt: datetime) -> str:
    """ISO 8601 with seconds precision and Zulu suffix (no '+00:00')."""
    return dt.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def _read_group_id(item: Path, data_folder: Path, data_project: str) -> str:
    """Resolve group_id for an entry's data_project.

    Looks at the sibling ``index.md`` first; falls back to the
    data_project-level ``index.md``; finally falls back to the same
    generator ant-serve uses (``generate_group_id``) so the manifest's
    key matches whatever the live catalog assigns.
    """
    # sibling
    sibling_index = item.parent / 'index.md'
    if sibling_index.exists():
        try:
            meta, _ = parse_md_file(sibling_index)
            gid = str(meta.get('group_id') or '').strip()
            if gid:
                return gid
        except Exception:
            pass
    # top-level index
    top_index = data_folder / data_project / 'index.md'
    if top_index.exists() and top_index != sibling_index:
        try:
            meta, _ = parse_md_file(top_index)
            gid = str(meta.get('group_id') or '').strip()
            if gid:
                return gid
        except Exception:
            pass
    return generate_group_id(data_project)


def build_manifest(data_folder: Path) -> Dict[str, Any]:
    """Walk ``data_folder`` and produce the manifest dict.

    Mirrors ant-serve's ``_scan_databases`` discovery rules:
      - the dataset ``.md`` files of ``h5adstore.catalog_dataset_mds`` (the
        catalog scan's walk: no ``_`` folders, no ``static/`` or store-root
        documents, no ``index.md`` / ``README.md``) become entries
      - file_id comes from frontmatter ``id:`` or falls back to
        ``generate_file_id`` (same as ant-serve)
      - group_id comes from the data_project-level ``index.md``
      - presence of a ``<basename>.inactive`` sidecar marks the dataset
        ``inactive: true`` (NOT excluded — mus needs to surface the warning)
    """
    data_folder = data_folder.resolve()
    data_projects: Dict[str, Dict[str, Any]] = {}

    # The catalog's own walk (GitLab #90): no ``_`` folders, no ``static/`` or store-root documents, the same
    # .md files ant-serve serves; inactive datasets are kept and marked (mus surfaces the warning).
    for item, _resolved, rel in catalog_dataset_mds(data_folder, include_inactive=True):
        data_project = rel.parts[0]

        try:
            meta, _ = parse_md_file(item)
        except Exception:
            continue

        file_id = str(meta.get('id') or '').strip() or generate_file_id(rel.stem)
        group_id = _read_group_id(item, data_folder, data_project)
        basename = item.with_suffix('.h5ad').name
        title = str(meta.get('title') or '').strip() or item.stem
        inactive = item.with_suffix('.inactive').exists()

        project_entry = data_projects.setdefault(
            data_project,
            {'group_id': group_id, 'datasets': {}},
        )
        # If a later entry resolves a non-empty group_id and the
        # current one is empty, upgrade it. (Shouldn't happen in
        # practice since data_project-level index.md is consulted
        # uniformly, but defensive.)
        if not project_entry.get('group_id') and group_id:
            project_entry['group_id'] = group_id

        if file_id in project_entry['datasets']:
            # ID collision within a data_project — append the stem to
            # disambiguate, matching ant-serve's path-fallback behaviour.
            file_id = str(rel.with_suffix(''))

        project_entry['datasets'][file_id] = {
            'basename': basename,
            'title': title,
            'inactive': inactive,
        }

    return {
        'version': MANIFEST_VERSION,
        'updated_at': _iso_z(datetime.now(timezone.utc)),
        'data_projects': data_projects,
    }


def manifest_key(prefix: str) -> str:
    """The manifest's key for a site whose catalogue lives below ``prefix`` (``s3.prefix`` / the catalog
    prefix; '' for the bucket root): ``<prefix>_catalog/manifest.json``. Two sites on one bucket have two
    prefixes and so two manifests; mus reads the one at the bucket root."""
    clean = str(prefix or '').strip().strip('/')
    return f'{clean}/{DEFAULT_S3_KEY}' if clean else DEFAULT_S3_KEY


def write_manifest_to_s3(
    manifest: Dict[str, Any],
    s3_client,
    bucket: str,
    *,
    prefix: str,
) -> str:
    """Upload the manifest JSON to ``s3://<bucket>/<prefix>_catalog/manifest.json`` atomically; returns the key.

    ``prefix`` is required (no default): a writer that forgets the site's prefix would overwrite the manifest
    of the site that owns the bucket root. Uses ``put_object`` so the write is atomic at the S3 layer: clients
    won't ever see half a JSON document during the upload. ``CacheControl``
    is set so a CDN / browser-cache layer doesn't re-serve a stale copy
    (mus does its own TTL via the cache file under XDG_CACHE_HOME).
    """
    key = manifest_key(prefix)
    body = json.dumps(manifest, indent=2, sort_keys=True).encode('utf-8')
    s3_client.put_object(
        Bucket=bucket,
        Key=key,
        Body=body,
        ContentType='application/json',
        CacheControl='no-cache',
    )
    return key


def write_manifest(
    data_folder: Path,
    s3_client,
    bucket: str,
    *,
    prefix: str,
    strict_records: bool = False,
) -> Dict[str, Any]:
    """Convenience: build + upload in one call (below the site's ``prefix``). Returns the manifest dict.

    Also registers the site in ``_shared/_sites/`` and writes ``<prefix>_catalog/shared_refs.json`` when the
    site takes part in a shared bucket (:func:`write_shared_records`). With ``strict_records`` a failed
    registration raises :class:`SiteRegistrationError` after the manifest is written (the watcher reports it as
    a warning of the item instead of only printing it)."""
    manifest = build_manifest(data_folder)
    write_manifest_to_s3(manifest, s3_client, bucket, prefix=prefix)
    write_shared_records(data_folder, s3_client, bucket, strict=strict_records)
    return manifest


class SiteRegistrationError(RuntimeError):
    """This site could not register in ``_shared/_sites/`` (another site holds its id with another prefix, or
    the registry object is unreadable): the other sites' delete gates do not know its prefix."""


def write_shared_records(data_folder: Path, s3_client, bucket: str, cfg: Dict[str, Any] = None,
                         strict: bool = False) -> str:
    """The site registry record (every site, always) and the shared reference list (a site with
    ``shared_bucket.enabled`` or ``.md`` files that name a shared folder), written with the manifest
    (doc/DESIGN_shared_bucket.md). Returns a one-line status. A refused registration (a site id taken by
    another prefix) is printed as an ERROR and, with ``strict``, raised as :class:`SiteRegistrationError`;
    other failures are warnings (the manifest is written already, and the gc fails closed on a missing list)."""
    import s3_gate  # noqa: PLC0415
    import shared_data  # noqa: PLC0415
    try:
        body = shared_data.write_site_records(Path(data_folder), s3_client, bucket, cfg)
    except s3_gate.GateRefused as exc:
        message = (f'site not registered: {exc.reason}. Until this is fixed the other sites on the bucket do '
                   f'not know this site\'s prefix and their deletes do not avoid it')
        print(f'ERROR: {message}')
        if strict:
            raise SiteRegistrationError(message) from exc
        return message
    except Exception as exc:  # noqa: BLE001 - the gc fails closed on a missing or old list
        message = f'site record or shared refs not written ({exc}); `ant shared gc` stays blocked until they are'
        print(f'WARNING: {message}')
        if strict:
            raise SiteRegistrationError(message) from exc
        return message
    if body is None:
        return 'site registered; this site does not share datasets (no shared refs written)'
    return f'site registered; shared refs: {len(body["folders"])} folder(s) referenced'

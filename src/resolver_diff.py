#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["pyyaml>=6.0", "httpx>=0.27"]
# ///
"""Read-only comparison of the dataset id resolvers of anthive (GitLab #90, step 1).

Several pieces of code turn the store's ``.md`` files into ``<group_id>/<file_id>``
dataset ids, with different rules for own versus folder group ids, generated ids,
``_`` folders and inactive datasets. This script runs each of them over one store
and prints which ids each yields that the reference does not, and the reverse.

Reference: ``h5adstore.iter_catalog_entries`` (ant-serve's walk and id rule).
Also compared, when the server answers: the ids ant-serve actually serves
(``GET /databases`` on the loopback, which counts as a local tool and sees every
dataset; nothing is written).

Resolvers compared:
  catalog            iter_catalog_entries (active datasets; the reference)
  catalog+inactive   iter_catalog_entries(include_inactive=True)
  iter_h5adstore     h5adstore.iter_h5adstore (about 25 tool callers)
  md_check           md_check.collect_db_ids (reanalysis_of targets, ingest-check)
  derive_forms       obs_derive_forms.group_id_for_md + the .md id, over the catalog walk
  manifest           catalog_manifest.build_manifest (the S3 catalog manifest mus reads)
  served             ant-serve /databases

Input: the store folder (default: the configured data folder). Output: a report on
stdout; with --json, the full id sets per resolver. Nothing is written.

Usage:
  src/resolver_diff.py [--store PATH] [--api URL | --no-api] [--json]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / 'lib'))


def catalog_ids(store: Path, include_inactive: bool = False) -> Set[str]:
    from h5adstore import iter_catalog_entries
    return {entry.db_id for entry in iter_catalog_entries(store, include_inactive=include_inactive)}


def h5adstore_ids(store: Path) -> Set[str]:
    from h5adstore import iter_h5adstore
    return {entry.db_id for entry in iter_h5adstore(store)}


def md_check_ids(store: Path) -> Set[str]:
    from md_check import collect_db_ids
    return set(collect_db_ids(store))


def derive_forms_ids(store: Path) -> Set[str]:
    from h5adstore import catalog_dataset_mds
    from md_check import generate_file_id
    from metadata import parse_md_file
    from obs_derive_forms import group_id_for_md
    ids: Set[str] = set()
    for walked, _resolved, _rel in catalog_dataset_mds(store):
        group_id = group_id_for_md(walked)
        try:
            meta, _ = parse_md_file(walked)
        except Exception:  # noqa: BLE001 (a broken .md is a difference worth listing, not a crash)
            meta = {}
        file_id = str(meta.get('id') or '').strip() or generate_file_id(walked.stem)
        ids.add(f'{group_id}/{file_id}' if group_id else f'<no group>/{file_id}')
    return ids


def manifest_ids(store: Path) -> Set[str]:
    from catalog_manifest import build_manifest
    manifest = build_manifest(store)
    ids: Set[str] = set()
    for project in (manifest.get('data_projects') or {}).values():
        group_id = project.get('group_id') or '<no group>'
        for file_id in (project.get('datasets') or {}):
            ids.add(f'{group_id}/{file_id}')
    return ids


def served_ids(api_url: str) -> Optional[Set[str]]:
    import httpx
    try:
        response = httpx.get(f'{api_url.rstrip("/")}/databases', timeout=60)
        response.raise_for_status()
    except httpx.HTTPError as error:
        print(f'served: not compared ({type(error).__name__}: {error})', file=sys.stderr)
        return None
    payload = response.json()
    rows = payload.get('databases', payload) if isinstance(payload, dict) else payload
    ids: Set[str] = set()
    for row in rows:
        if isinstance(row, dict):
            ids.add(str(row.get('id') or row.get('db_id')))
        else:
            ids.add(str(row))
    return ids


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--store', type=Path, default=None, help='store folder (default: the configured data folder)')
    parser.add_argument('--api', default='http://127.0.0.1:8080', help='ant-serve URL on the loopback')
    parser.add_argument('--no-api', action='store_true', help='do not compare with the served ids')
    parser.add_argument('--json', action='store_true', help='print the full id sets as JSON')
    parser.add_argument('--limit', type=int, default=15, help='ids listed per difference (default 15)')
    args = parser.parse_args(argv)

    store = args.store
    if store is None:
        from config import get_data_folder  # type: ignore
        store = Path(get_data_folder())
    resolvers: Dict[str, Callable[[], Optional[Set[str]]]] = {
        'catalog': lambda: catalog_ids(store),
        'catalog+inactive': lambda: catalog_ids(store, include_inactive=True),
        'iter_h5adstore': lambda: h5adstore_ids(store),
        'md_check': lambda: md_check_ids(store),
        'derive_forms': lambda: derive_forms_ids(store),
        'manifest': lambda: manifest_ids(store),
    }
    if not args.no_api:
        resolvers['served'] = lambda: served_ids(args.api)

    results: Dict[str, Set[str]] = {}
    for name, resolve in resolvers.items():
        try:
            ids = resolve()
        except Exception as error:  # noqa: BLE001
            print(f'{name}: failed ({type(error).__name__}: {error})', file=sys.stderr)
            continue
        if ids is not None:
            results[name] = ids

    if args.json:
        print(json.dumps({name: sorted(ids) for name, ids in results.items()}, indent=1))
        return 0

    reference = results.get('catalog', set())
    print(f'store: {store}')
    print(f'reference catalog (iter_catalog_entries): {len(reference)} ids\n')
    for name, ids in results.items():
        if name == 'catalog':
            continue
        extra, missing = sorted(ids - reference), sorted(reference - ids)
        print(f'{name}: {len(ids)} ids, {len(extra)} not in the catalog, {len(missing)} catalog ids missing')
        for label, items in (('  + ', extra), ('  - ', missing)):
            for db_id in items[:args.limit]:
                print(f'{label}{db_id}')
            if len(items) > args.limit:
                print(f'{label}... {len(items) - args.limit} more')
    return 0


if __name__ == '__main__':
    sys.exit(main())

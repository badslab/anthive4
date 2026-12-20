"""The ``holds:`` attribute of a named bucket checked against the datasets in it (doc/DESIGN_multi_bucket.md,
"Privacy").

A bucket may say what it is meant to hold: ``open`` (openly licensed data), ``restricted`` (data under a
restricted agreement, kept private), ``public`` (data anyone may read) or ``any`` (the default, no claim). The
check compares each dataset's agreement class (``lib/dataset_status.py``) and access with the ``holds:`` of the
bucket its collection is in:

* a dataset under a restricted agreement in a bucket marked ``open`` or ``public``;
* a dataset with ``access: public`` in a bucket marked ``restricted``.

It is a check only: it reports, it never refuses a placement. ``ant storage check`` and ``ant-stack check`` use it.

Input: the store, the buckets' ``holds`` values and the agreement list. Output: a list of :class:`HoldsFinding`.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

import dataset_status
import storage


@dataclass(frozen=True)
class HoldsFinding:
    """One dataset that does not fit the ``holds:`` of its bucket. ``code`` is ``restricted_in_open_bucket`` or
    ``public_in_restricted_bucket``."""

    dataset: str
    collection: str
    bucket: str
    holds: str
    code: str
    message: str


def holds_findings(store: Path, default_bucket: str, holds_by_bucket: Mapping[str, str],
                   agreements: Optional[Mapping[str, str]] = None,
                   cfg: Optional[Mapping[str, Any]] = None) -> List[HoldsFinding]:
    """Datasets whose agreement class or access does not fit the ``holds:`` of their bucket.

    Args:
        store: The h5adstore root.
        default_bucket: The bucket of a collection whose ``index.md`` names none.
        holds_by_bucket: ``{bucket name: holds}``; a bucket missing here or holding ``any`` is not checked.
        agreements: Known agreements and classes (``dataset_status.known_agreements``); default from ``cfg``.
        cfg: Config to read the agreements from when ``agreements`` is None (default: the loaded config).

    Returns:
        The findings, sorted by dataset. A dataset whose sidecar cannot be read, or that has no agreement, is
        not a finding (its terms are unknown, which ``ant-check`` reports).
    """
    import mus  # noqa: PLC0415
    from h5adstore import catalog_dataset_mds  # noqa: PLC0415

    if not any(value in ('open', 'restricted', 'public') for value in holds_by_bucket.values()):
        return []
    agreements = agreements if agreements is not None else dataset_status.known_agreements(cfg)
    store = Path(store)
    findings: List[HoldsFinding] = []
    for _walked, resolved, rel in catalog_dataset_mds(store, include_inactive=True):
        if len(rel.parts) < 2 or any(part.startswith('.') for part in rel.parts):
            continue
        collection = rel.parts[0]
        name = storage.bucket_of(store / collection, default_bucket)
        holds = holds_by_bucket.get(name, 'any')
        if holds not in ('open', 'restricted', 'public'):
            continue
        try:
            annotation = mus.resolve_annotation(resolved.with_suffix('.h5ad'), root=store)
        except Exception:  # noqa: BLE001 - an unreadable sidecar has no stated terms
            continue
        status = dataset_status.status_summary(annotation, agreements=agreements, internal_agreements=())
        label = str(rel.with_suffix(''))
        if holds in ('open', 'public') and status['agreement_class'] == dataset_status.CLASS_RESTRICTED:
            findings.append(HoldsFinding(
                label, collection, name, holds, 'restricted_in_open_bucket',
                f"{label} is under the restricted agreement {status['agreement']!r} but bucket {name!r} holds "
                f"{holds} data"))
        elif holds == 'restricted' and status['visibility'] == dataset_status.VISIBILITY_PUBLIC:
            findings.append(HoldsFinding(
                label, collection, name, holds, 'public_in_restricted_bucket',
                f"{label} has access public but bucket {name!r} holds restricted data"))
    return sorted(findings, key=lambda finding: finding.dataset)


def holds_of(site_storage: storage.Storage) -> Dict[str, str]:
    """``{bucket name: holds}`` of a :class:`storage.Storage`."""
    return {name: bucket.holds for name, bucket in site_storage.buckets.items()}

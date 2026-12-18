"""Dataset status: visibility, agreement and owner (doc/DESIGN_dataset_status.md).

Every dataset carries three parts of status, all read from its resolved
annotation (``.h5ad.mus`` + ``.env`` cascade, ``mus.resolve_annotation``):

* visibility, ``private`` or ``public``, derived from ``access``. Only
  ``access: public`` is public (``dataset_access.is_public``); ``access``
  stays the one enforced switch.
* ``agreement``, the terms the data are held under, and its class from the
  config (``config.get_dataset_agreements``): ``open`` or ``restricted``. An
  agreement outside the list counts as restricted (fail closed); a missing
  agreement has no class.
* ``owner``, the lab that answers for the data on this site, checked against
  ``config.get_dataset_owners``.

Values are normalised before they are compared or served: lower case, runs of
spaces and hyphens become ``_``. Nothing here gates access: the findings are
curation checks, used by ant-serve (startup log, admin counts), the deposit
check, ``ant ingest-check`` and ``ant-stack check``.

Pure functions, no I/O apart from reading the config when no lists are given.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import config
import dataset_access

VISIBILITY_PUBLIC = 'public'
VISIBILITY_PRIVATE = 'private'
VISIBILITIES = (VISIBILITY_PRIVATE, VISIBILITY_PUBLIC)

CLASS_OPEN = 'open'
CLASS_RESTRICTED = 'restricted'
AGREEMENT_CLASSES = (CLASS_OPEN, CLASS_RESTRICTED)

ERROR = 'error'
WARNING = 'warning'

#: Finding codes and their level (the rule table of doc/DESIGN_dataset_status.md).
FINDING_LEVELS: Dict[str, str] = {
    'public_restricted': ERROR,       # access: public with a restricted (or unlisted) agreement
    'agreement_missing': WARNING,
    'agreement_not_listed': WARNING,
    'owner_missing': WARNING,
    'owner_not_listed': WARNING,
    'open_without_license': WARNING,
    'data_use_mismatch': WARNING,
}

#: The annotation keys this module reads (besides ``access``, ``license`` and ``data_use``).
STATUS_KEYS = ('agreement', 'agreement_ref', 'owner')

_SEPARATORS = re.compile(r'[\s\-]+')


def normalise(value: Any) -> Optional[str]:
    """Lower case, spaces and hyphens as ``_``; None for an empty value. A list joins its items with ``,``
    (so several agreements never match a known one and count as restricted)."""
    if value is None:
        return None
    if isinstance(value, (list, tuple, set)):
        items = [normalise(item) for item in value]
        items = [item for item in items if item]
        return ','.join(items) if items else None
    text = _SEPARATORS.sub('_', str(value).strip().lower()).strip('_')
    return text or None


def _plain(value: Any) -> Optional[str]:
    """Free text as one stripped string (a list joined with ``, ``); None when empty."""
    if value is None:
        return None
    if isinstance(value, (list, tuple, set)):
        items = [str(item).strip() for item in value if str(item).strip()]
        return ', '.join(items) if items else None
    text = str(value).strip()
    return text or None


def known_agreements(cfg: Optional[Mapping[str, Any]] = None) -> Dict[str, str]:
    """``{normalised agreement: class}`` from the config; any class but ``open`` is restricted."""
    raw = config.get_dataset_agreements(dict(cfg) if cfg is not None else None)
    known: Dict[str, str] = {}
    for name, klass in raw.items():
        key = normalise(name)
        if key:
            known[key] = CLASS_OPEN if normalise(klass) == CLASS_OPEN else CLASS_RESTRICTED
    return known


def known_owners(cfg: Optional[Mapping[str, Any]] = None) -> List[str]:
    """The normalised known owner ids from the config, in config order, without duplicates."""
    owners: List[str] = []
    for name in config.get_dataset_owners(dict(cfg) if cfg is not None else None):
        key = normalise(name)
        if key and key not in owners:
            owners.append(key)
    return owners


def agreement_class(agreement: Any, agreements: Mapping[str, str]) -> Optional[str]:
    """The class of an agreement: its listed class, ``restricted`` when unlisted, None when there is none."""
    key = normalise(agreement)
    if key is None:
        return None
    return agreements.get(key, CLASS_RESTRICTED)


def visibility(annotation: Optional[Mapping[str, Any]]) -> str:
    """``public`` only for ``access: public``, otherwise ``private``."""
    return VISIBILITY_PUBLIC if dataset_access.is_public(annotation) else VISIBILITY_PRIVATE


def status_summary(annotation: Optional[Mapping[str, Any]], cfg: Optional[Mapping[str, Any]] = None,
                   agreements: Optional[Mapping[str, str]] = None) -> Dict[str, Optional[str]]:
    """The served status of one dataset.

    Args:
        annotation: The resolved annotation (or a dataset's metadata, which carries the same keys).
        cfg: Config to read the known agreements from (default: the loaded config).
        agreements: Known agreements (``known_agreements``); pass them when summarising many datasets.

    Returns:
        ``{visibility, agreement, agreement_class, agreement_ref, owner}``; agreement and owner normalised,
        missing values None.
    """
    annotation = annotation or {}
    if agreements is None:
        agreements = known_agreements(cfg)
    agreement = normalise(annotation.get('agreement'))
    return {
        'visibility': visibility(annotation),
        'agreement': agreement,
        'agreement_class': agreement_class(agreement, agreements),
        'agreement_ref': _plain(annotation.get('agreement_ref')),
        'owner': normalise(annotation.get('owner')),
    }


def _finding(code: str, message: str) -> Dict[str, str]:
    return {'code': code, 'level': FINDING_LEVELS[code], 'message': message}


def findings(annotation: Optional[Mapping[str, Any]], cfg: Optional[Mapping[str, Any]] = None,
             agreements: Optional[Mapping[str, str]] = None,
             owners: Optional[Sequence[str]] = None) -> List[Dict[str, str]]:
    """The status findings of one dataset, errors first.

    Each finding is ``{code, level, message}`` with ``code`` from ``FINDING_LEVELS`` and ``level`` ``error``
    or ``warning``. ``public_restricted`` needs a stated agreement: a public dataset without one gets
    ``agreement_missing`` (a deposit is held for it as ``agreement_unknown``).
    """
    annotation = annotation or {}
    if agreements is None:
        agreements = known_agreements(cfg)
    if owners is None:
        owners = known_owners(cfg)
    status = status_summary(annotation, agreements=agreements)
    agreement, klass, owner = status['agreement'], status['agreement_class'], status['owner']
    found: List[Dict[str, str]] = []
    if status['visibility'] == VISIBILITY_PUBLIC and klass == CLASS_RESTRICTED:
        why = 'a restricted agreement' if agreement in agreements else 'an agreement this site does not list'
        found.append(_finding('public_restricted',
                              f'access is public but agreement {agreement} is {why}: anyone who can reach the '
                              f'site sees the data. Set access=internal, or correct the agreement'))
    if agreement is None:
        found.append(_finding('agreement_missing', 'agreement is not set: say under which terms the data are held '
                                                   f'({", ".join(agreements) or "no agreements listed"})'))
    elif agreement not in agreements:
        found.append(_finding('agreement_not_listed', f'agreement {agreement} is not one of this site\'s agreements '
                                                      f'({", ".join(agreements) or "none listed"}); it counts as '
                                                      'restricted'))
    if owner is None:
        found.append(_finding('owner_missing', 'owner is not set: name the lab that answers for the data '
                                               f'({", ".join(owners) or "no owners listed"})'))
    elif owner not in owners:
        found.append(_finding('owner_not_listed', f'owner {owner} is not one of this site\'s owners '
                                                  f'({", ".join(owners) or "none listed"})'))
    if klass == CLASS_OPEN and not _plain(annotation.get('license') or annotation.get('licence')):
        found.append(_finding('open_without_license', f'agreement {agreement} is open but license is not set: '
                                                      'give the SPDX id of the licence'))
    data_use = normalise(annotation.get('data_use'))
    if data_use == 'open' and klass == CLASS_RESTRICTED:
        found.append(_finding('data_use_mismatch', f'data_use is open but agreement {agreement} is restricted'))
    elif data_use == 'controlled' and klass == CLASS_OPEN:
        found.append(_finding('data_use_mismatch', f'data_use is controlled but agreement {agreement} is open'))
    found.sort(key=lambda item: item['level'] != ERROR)
    return found


def exposure(statuses: Mapping[str, Mapping[str, Any]], auth_mode: Optional[str],
             requires_auth: bool) -> Dict[str, Any]:
    """Restricted data a visitor without a login can see, for the ant-serve startup log.

    Args:
        statuses: ``{db_id: status}`` (``status_summary`` fields; dataset metadata works too).
        auth_mode: ``auth.mode`` (None when not declared).
        requires_auth: ``internal_requires_auth``.

    Returns:
        ``{restricted, public_restricted, site_warning}``: the sorted db_ids with a restricted agreement,
        those of them with ``access: public`` (the ``public_restricted`` error, served to anyone on every
        site), and one warning line when the site itself is open to anonymous visitors (``auth.mode: none``
        or ``internal_requires_auth: false``) while it holds restricted datasets, else None.
    """
    restricted = sorted(db_id for db_id, status in statuses.items()
                        if (status or {}).get('agreement_class') == CLASS_RESTRICTED)
    public = sorted(db_id for db_id in restricted if (statuses[db_id] or {}).get('visibility') == VISIBILITY_PUBLIC)
    warning = None
    if restricted and (auth_mode == 'none' or not requires_auth):
        if not requires_auth:
            how = ('internal_requires_auth is false, so private datasets are served to visitors without a login'
                   + (' and this site has no login at all (auth.mode none)' if auth_mode == 'none' else ''))
        else:
            how = ('auth.mode is none: this is a site without login. Its private datasets are hidden from '
                   'visitors, but the data sit on a public website')
        warning = (f'{len(restricted)} dataset(s) with a restricted agreement on this site: {how}. Check that the '
                   f'agreements allow it, or remove the datasets from this store')
    return {'restricted': restricted, 'public_restricted': public, 'site_warning': warning}


def counts(statuses: Iterable[Mapping[str, Any]]) -> Dict[str, Dict[str, int]]:
    """Counts of datasets by ``visibility``, ``agreement``, ``agreement_class`` and ``owner`` (missing values
    under ``none``), for the admin view of ``GET /stats``."""
    result: Dict[str, Dict[str, int]] = {key: {} for key in ('visibility', 'agreement', 'agreement_class', 'owner')}
    for status in statuses:
        for key, bucket in result.items():
            value = (status or {}).get(key) or 'none'
            bucket[value] = bucket.get(value, 0) + 1
    return {key: dict(sorted(bucket.items())) for key, bucket in result.items()}


def parse_filter(raw: Optional[str]) -> Optional[frozenset]:
    """A comma separated list filter, normalised; None when empty (no filter). ``none`` matches a missing
    value."""
    if raw is None:
        return None
    values = {normalise(item) for item in str(raw).split(',')}
    values.discard(None)
    return frozenset(values) or None


def matches(status: Mapping[str, Any], owner: Optional[frozenset] = None,
            agreement: Optional[frozenset] = None, visibility_filter: Optional[frozenset] = None) -> bool:
    """True when a dataset's status passes the list filters (``parse_filter`` values; None = no filter)."""
    def ok(key: str, wanted: Optional[frozenset]) -> bool:
        if not wanted:
            return True
        return (normalise((status or {}).get(key)) or 'none') in wanted
    return ok('owner', owner) and ok('agreement', agreement) and ok('visibility', visibility_filter)


def filter_problem(visibility_filter: Optional[frozenset]) -> Optional[str]:
    """An error text for a visibility filter with a value other than private / public, else None."""
    unknown = sorted(set(visibility_filter or ()) - set(VISIBILITIES))
    return f'visibility is private or public, not {", ".join(unknown)}' if unknown else None


def deposit_holds(annotation: Mapping[str, Any]) -> List[Tuple[str, str]]:
    """``[(held reason, message)]`` of a deposit's annotation: ``agreement_unknown`` without an agreement,
    ``owner_unknown`` without an owner (both like ``licence_unknown``: an admin decides)."""
    holds: List[Tuple[str, str]] = []
    if normalise(annotation.get('agreement')) is None:
        holds.append(('agreement_unknown', 'no agreement= in the sidecar'))
    if normalise(annotation.get('owner')) is None:
        holds.append(('owner_unknown', 'no owner= in the sidecar'))
    return holds

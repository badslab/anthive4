"""Dataset status: visibility, agreement, owner and access tier (doc/DESIGN_dataset_status.md).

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

From the first two follows the ``access_tier`` that the web UI, the API and
the MCP server show (``access_tier``, the one definition): ``public`` (access
public), ``internal`` (private, and the agreement is the lab's own in-house
data from ``config.get_dataset_internal_agreements`` or of class open),
``private`` (private, and a restricted agreement that is not in-house, or no
agreement at all).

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

TIER_PUBLIC = 'public'
TIER_INTERNAL = 'internal'
TIER_PRIVATE = 'private'
#: The access tiers from the most to the least open (the order the web UI and the help use).
ACCESS_TIERS = (TIER_PUBLIC, TIER_INTERNAL, TIER_PRIVATE)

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


def known_internal_agreements(cfg: Optional[Mapping[str, Any]] = None) -> frozenset:
    """The normalised in-house agreements from the config (``config.get_dataset_internal_agreements``)."""
    values = {normalise(name) for name in config.get_dataset_internal_agreements(
        dict(cfg) if cfg is not None else None)}
    values.discard(None)
    return frozenset(values)


def agreement_class(agreement: Any, agreements: Mapping[str, str]) -> Optional[str]:
    """The class of an agreement: its listed class, ``restricted`` when unlisted, None when there is none."""
    key = normalise(agreement)
    if key is None:
        return None
    return agreements.get(key, CLASS_RESTRICTED)


def visibility(annotation: Optional[Mapping[str, Any]]) -> str:
    """``public`` only for ``access: public``, otherwise ``private``."""
    return VISIBILITY_PUBLIC if dataset_access.is_public(annotation) else VISIBILITY_PRIVATE


def access_tier(annotation: Optional[Mapping[str, Any]], agreements: Mapping[str, str],
                internal_agreements: Iterable[str]) -> str:
    """The access tier of one dataset: ``public``, ``internal`` or ``private``.

    * ``public``: ``access: public``, whatever the agreement. A restricted one is the ``public_restricted``
      finding, but the data are served to anyone, so the tier says so.
    * ``internal``: private, and the agreement is one of the in-house agreements (``internal_agreements``,
      the lab's own data) or its class is ``open`` (openly licensed data kept to this site's users).
    * ``private``: private, and the agreement is restricted and not in-house (synapse, mta, an agreement the
      site does not list), or there is no agreement (unknown terms get the most careful tier).

    Args:
        annotation: The resolved annotation or a dataset's metadata (``access`` and ``agreement`` are read).
        agreements: Known agreements and their class (``known_agreements``).
        internal_agreements: Normalised in-house agreements (``known_internal_agreements``).
    """
    annotation = annotation or {}
    if visibility(annotation) == VISIBILITY_PUBLIC:
        return TIER_PUBLIC
    agreement = normalise(annotation.get('agreement'))
    if agreement is None:
        return TIER_PRIVATE
    if agreement in set(internal_agreements) or agreement_class(agreement, agreements) == CLASS_OPEN:
        return TIER_INTERNAL
    return TIER_PRIVATE


def status_summary(annotation: Optional[Mapping[str, Any]], cfg: Optional[Mapping[str, Any]] = None,
                   agreements: Optional[Mapping[str, str]] = None,
                   internal_agreements: Optional[Iterable[str]] = None) -> Dict[str, Optional[str]]:
    """The served status of one dataset.

    Args:
        annotation: The resolved annotation (or a dataset's metadata, which carries the same keys).
        cfg: Config to read the known and in-house agreements from (default: the loaded config).
        agreements: Known agreements (``known_agreements``); pass them when summarising many datasets.
        internal_agreements: In-house agreements (``known_internal_agreements``); likewise.

    Returns:
        ``{visibility, access_tier, agreement, agreement_class, agreement_ref, owner}``; agreement and owner
        normalised, missing values None.
    """
    annotation = annotation or {}
    if agreements is None:
        agreements = known_agreements(cfg)
    if internal_agreements is None:
        internal_agreements = known_internal_agreements(cfg)
    agreement = normalise(annotation.get('agreement'))
    return {
        'visibility': visibility(annotation),
        'access_tier': access_tier(annotation, agreements, internal_agreements),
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
    """Counts of datasets by ``visibility``, ``access_tier``, ``agreement``, ``agreement_class`` and ``owner``
    (missing values under ``none``), for the admin view of ``GET /stats``."""
    result: Dict[str, Dict[str, int]] = {key: {} for key in ('visibility', 'access_tier', 'agreement',
                                                             'agreement_class', 'owner')}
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
            agreement: Optional[frozenset] = None, visibility_filter: Optional[frozenset] = None,
            tier: Optional[frozenset] = None) -> bool:
    """True when a dataset's status passes the list filters (``parse_filter`` values; None = no filter)."""
    def ok(key: str, wanted: Optional[frozenset]) -> bool:
        if not wanted:
            return True
        return (normalise((status or {}).get(key)) or 'none') in wanted
    return (ok('owner', owner) and ok('agreement', agreement) and ok('visibility', visibility_filter)
            and ok('access_tier', tier))


def filter_problem(visibility_filter: Optional[frozenset]) -> Optional[str]:
    """An error text for a visibility filter with a value other than private / public, else None."""
    unknown = sorted(set(visibility_filter or ()) - set(VISIBILITIES))
    return f'visibility is private or public, not {", ".join(unknown)}' if unknown else None


def tier_filter_problem(tier: Optional[frozenset]) -> Optional[str]:
    """An error text for an access_tier filter with a value other than public / internal / private, else None."""
    unknown = sorted(set(tier or ()) - set(ACCESS_TIERS))
    return f'access_tier is public, internal or private, not {", ".join(unknown)}' if unknown else None


def deposit_holds(annotation: Mapping[str, Any]) -> List[Tuple[str, str]]:
    """``[(held reason, message)]`` of a deposit's annotation: ``agreement_unknown`` without an agreement,
    ``owner_unknown`` without an owner (both like ``licence_unknown``: an admin decides)."""
    holds: List[Tuple[str, str]] = []
    if normalise(annotation.get('agreement')) is None:
        holds.append(('agreement_unknown', 'no agreement= in the sidecar'))
    if normalise(annotation.get('owner')) is None:
        holds.append(('owner_unknown', 'no owner= in the sidecar'))
    return holds

"""``ant shared gc``: the only code that deletes below ``_shared/`` (doc/DESIGN_shared_bucket.md).

Two phases, so no folder goes the moment the last site stops naming it:

1. Mark. Every folder below ``_shared/`` that no registered site's reference list
   (``<prefix>_catalog/shared_refs.json``) names gets a first-seen time in ``_shared/_gc/pending.json``. A folder
   that is named again loses its mark.
2. Sweep. A folder marked at least ``gc_grace_days`` ago (default 30) and still named by nobody is deleted:
   the reference lists are read again right before the deletes, its ``_manifest.json`` goes first (the folder
   is then incomplete for every reader), then its other objects.

It fails closed. Nothing is marked or swept when the registry cannot be read, when no site is registered, or
when any registered site's reference list is missing, unreadable or older than ``refs_max_age_days`` (default
7): a site that cannot be heard from may still use any folder. A site that is gone for good is removed from
the registry with ``forget_site`` (its record only; its prefix is never touched).

Without ``apply`` nothing is written or deleted: the run only reports what it would mark and sweep.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import s3_gate
import shared_data

PENDING_KEY = s3_gate.GC_DIR + 'pending.json'
PENDING_FORMAT = 'anthive.shared_gc_pending/1'

Log = Callable[[str], None]


class GcError(RuntimeError):
    """The gc cannot run (a malformed pending file, an unknown site)."""


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def _parse_time(text: Any) -> Optional[datetime]:
    try:
        moment = datetime.fromisoformat(str(text).replace('Z', '+00:00'))
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _gc_gate(s3: Any, bucket: str, cfg: Optional[Dict[str, Any]]) -> s3_gate.S3Gate:
    return s3_gate.S3Gate.for_config(s3, bucket, cfg, capability=s3_gate.gc_capability())


# ── what is in the bucket ───────────────────────────────────────────────────────


def list_folders(s3: Any, bucket: str) -> Tuple[Dict[str, List[str]], List[str]]:
    """``({folder: [keys]}, [stray keys])`` below ``_shared/``, without the registry and the gc state. A stray
    key is one that lies in no well-formed folder; the gc reports it and never deletes it."""
    folders: Dict[str, List[str]] = {}
    stray: List[str] = []
    for page in s3.get_paginator('list_objects_v2').paginate(Bucket=bucket, Prefix=s3_gate.SHARED_ROOT):
        for obj in page.get('Contents') or []:
            key = str(obj['Key'])
            if key.startswith((s3_gate.SITES_DIR, s3_gate.GC_DIR)):
                continue
            folder = key.rsplit('/', 1)[0]
            try:
                folder = shared_data.parse_folder_key(folder).key
            except shared_data.SharedError:
                stray.append(key)
                continue
            folders.setdefault(folder, []).append(key)
    return {folder: sorted(keys) for folder, keys in sorted(folders.items())}, sorted(stray)


@dataclass
class RefsState:
    """The reference lists of every registered site, and what keeps the gc from trusting them."""

    sites: Dict[str, s3_gate.SiteRecord] = field(default_factory=dict)
    bodies: Dict[str, Dict[str, Any]] = field(default_factory=dict)     # site_id -> refs body
    blockers: List[str] = field(default_factory=list)

    @property
    def referenced(self) -> Set[str]:
        return shared_data.referenced_folders(self.bodies.values())

    def last_released(self, folder: str) -> Optional[datetime]:
        """The latest time any site's list let ``folder`` go (``released``), None when none did."""
        moments = [_parse_time(body.get('released', {}).get(folder)) for body in self.bodies.values()
                   if isinstance(body.get('released'), dict)]
        moments = [moment for moment in moments if moment is not None]
        return max(moments) if moments else None


def read_all_refs(s3: Any, bucket: str, now: datetime, refs_max_age_days: float) -> RefsState:
    """Read the registry (fresh, never the cache) and every registered site's reference list."""
    state = RefsState()
    view = s3_gate.read_registry(s3, bucket)
    if view.error is not None:
        state.blockers.append(view.error)
        return state
    state.blockers.extend(f'unreadable site record: {problem}' for problem in view.problems)
    if not view.sites:
        state.blockers.append(f'no site is registered in {s3_gate.SITES_DIR}: no folder can be shown unused')
        return state
    state.sites = dict(view.sites)
    max_age = timedelta(days=refs_max_age_days)
    for site_id, record in sorted(view.sites.items()):
        try:
            body = shared_data.read_refs(s3, bucket, record.catalog_prefix)
        except shared_data.SharedError as exc:
            state.blockers.append(f'site {site_id}: {exc}')
            continue
        if str(body.get('site_id') or '') != site_id:
            state.blockers.append(f'site {site_id}: its reference list names site {body.get("site_id")!r}')
            continue
        updated = _parse_time(body.get('updated_at'))
        if updated is None or now - updated > max_age:
            state.blockers.append(f'site {site_id}: reference list last written {body.get("updated_at") or "never"}, '
                                  f'older than {refs_max_age_days:g} days')
            continue
        state.bodies[site_id] = body
    return state


def read_pending(s3: Any, bucket: str) -> Dict[str, str]:
    """``{folder: first seen unreferenced (ISO time)}``; ``{}`` when the gc never ran. Raises GcError when the
    file exists but does not parse (the gc then does nothing until someone looks)."""
    try:
        raw = s3.get_object(Bucket=bucket, Key=PENDING_KEY)['Body'].read()
    except Exception as exc:  # noqa: BLE001
        if s3_gate._absent(exc):
            return {}
        raise GcError(f'cannot read {PENDING_KEY} ({exc})') from exc
    try:
        body = json.loads(raw.decode('utf-8'))
    except (ValueError, UnicodeDecodeError) as exc:
        raise GcError(f'{PENDING_KEY} is not JSON ({exc})') from exc
    if not isinstance(body, dict) or body.get('format') != PENDING_FORMAT or not isinstance(body.get('folders'), dict):
        raise GcError(f'{PENDING_KEY} is not an {PENDING_FORMAT} file')
    pending: Dict[str, str] = {}
    for folder, first_seen in body['folders'].items():
        if _parse_time(first_seen) is None:
            raise GcError(f'{PENDING_KEY}: {folder!r} has no usable first-seen time')
        pending[str(folder)] = str(first_seen)
    return pending


# ── one run ─────────────────────────────────────────────────────────────────────


@dataclass
class GcReport:
    applied: bool
    folders: int = 0
    referenced: List[str] = field(default_factory=list)
    marked: List[str] = field(default_factory=list)          # newly marked this run
    waiting: Dict[str, str] = field(default_factory=dict)     # marked, grace not over: folder -> due date
    swept: List[str] = field(default_factory=list)           # deleted (or, dry run, would be)
    unmarked: List[str] = field(default_factory=list)        # named again, mark dropped
    stray: List[str] = field(default_factory=list)
    blockers: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)


def run(s3: Any, bucket: str, cfg: Optional[Dict[str, Any]] = None, *, apply: bool = False,
        now: Optional[datetime] = None, grace_days: Optional[float] = None,
        refs_max_age_days: Optional[float] = None, log: Log = print) -> GcReport:
    """Mark and sweep once. ``grace_days`` / ``refs_max_age_days`` default to the ``shared_bucket`` settings."""
    import config as config_module  # noqa: PLC0415

    cfg = cfg if cfg is not None else config_module.get_config()
    settings = config_module.get_shared_bucket_settings(cfg)
    grace = timedelta(days=float(grace_days if grace_days is not None else settings['gc_grace_days']))
    if grace < timedelta(days=1):
        raise GcError('the grace period is at least one day')
    max_age = float(refs_max_age_days if refs_max_age_days is not None else settings['refs_max_age_days'])
    now = now or datetime.now(timezone.utc)
    report = GcReport(applied=apply)

    folders, report.stray = list_folders(s3, bucket)
    report.folders = len(folders)
    pending = read_pending(s3, bucket)
    refs = read_all_refs(s3, bucket, now, max_age)
    if refs.blockers:
        report.blockers = refs.blockers
        log('gc blocked, nothing marked or deleted:')
        for blocker in refs.blockers:
            log(f'  {blocker}')
        return report
    referenced = refs.referenced
    report.referenced = sorted(folder for folder in folders if folder in referenced)
    unreferenced = [folder for folder in folders if folder not in referenced]
    report.unmarked = sorted(folder for folder in pending if folder in referenced)
    new_pending: Dict[str, str] = {}
    due: List[str] = []
    for folder in unreferenced:
        # the grace period runs from the later of the mark and the last time a site's list let the folder go:
        # a folder named again between two runs (and let go again) starts over, so it is swept only after
        # it was unreferenced for the whole grace period
        first_seen = pending.get(folder)
        released = refs.last_released(folder)
        if first_seen is None:
            new_pending[folder] = _iso(max(now, released) if released else now)
            report.marked.append(folder)
            continue
        seen_at = _parse_time(first_seen)
        if released is not None and released > seen_at:
            seen_at = released
            report.unmarked.append(folder)
            report.marked.append(folder)
        new_pending[folder] = _iso(seen_at)
        if now - seen_at >= grace:
            due.append(folder)
        else:
            report.waiting[folder] = _iso(seen_at + grace)

    gate = _gc_gate(s3, bucket, cfg)
    if due:
        # the sweep re-reads the registry and every reference list right before it deletes
        again = read_all_refs(s3, bucket, now, max_age)
        if again.blockers:
            report.blockers = again.blockers
            log('gc sweep blocked at the re-check, nothing deleted:')
            for blocker in again.blockers:
                log(f'  {blocker}')
            due = []
        else:
            named_now = again.referenced
            for folder in list(due):
                released = again.last_released(folder)
                if folder in named_now:
                    due.remove(folder)
                    new_pending.pop(folder, None)
                    report.unmarked.append(folder)
                elif released is not None and now - released < grace:
                    due.remove(folder)
                    new_pending[folder] = _iso(released)
                    report.waiting[folder] = _iso(released + grace)
    for folder in due:
        if not apply:
            report.swept.append(folder)
            continue
        # listed again now: a key written since the first listing (a publisher record, a file of a racing
        # publish) goes too, and the manifest still goes first
        try:
            # only the folder's own objects: a store folder may itself be named like a shared folder
            # (``_shared/G/x@<12 hex>-<8 hex>/y@...``), and that deeper folder is judged on its own
            keys = sorted(str(obj['Key']) for page in s3.get_paginator('list_objects_v2').paginate(
                Bucket=bucket, Prefix=folder + '/') for obj in page.get('Contents') or []
                if '/' not in str(obj['Key'])[len(folder) + 1:])
        except Exception as exc:  # noqa: BLE001
            report.errors.append(f'{folder}: cannot list it again ({exc})')
            continue
        manifest = shared_data.object_key(folder, shared_data.MANIFEST_NAME)
        ordered = ([manifest] if manifest in keys else []) + [key for key in keys if key != manifest]
        try:
            for key in ordered:
                gate.delete_object(key)
        except Exception as exc:  # noqa: BLE001 - the folder stays marked; the next run tries again
            report.errors.append(f'{folder}: {exc}')
            continue
        report.swept.append(folder)
        new_pending.pop(folder, None)
    if apply:
        body = {'format': PENDING_FORMAT, 'updated_at': _iso(now), 'grace_days': grace.total_seconds() / 86400,
                'folders': dict(sorted(new_pending.items()))}
        gate.write_gc_state(PENDING_KEY, json.dumps(body, indent=2, sort_keys=True).encode('utf-8'))
    verb = 'deleted' if apply else 'would delete'
    log(f'{report.folders} shared folder(s): {len(report.referenced)} in use, {len(report.marked)} newly marked, '
        f'{len(report.waiting)} waiting for the grace period, {len(report.swept)} {verb}'
        + ('' if apply else ' (dry run: nothing written; --apply marks and deletes)'))
    for folder in report.swept:
        log(f'  {verb} {folder}/')
    for key in report.stray:
        log(f'  left alone (not in a shared folder): {key}')
    for error in report.errors:
        log(f'  ERROR {error}')
    return report


def forget_site(s3: Any, bucket: str, site_id: str, cfg: Optional[Dict[str, Any]] = None, *,
                apply: bool = False, log: Log = print) -> str:
    """Remove a retired site's registry record, so its missing reference list no longer blocks the gc. Its
    prefix and objects are not touched. A site that still runs registers again at its next manifest write."""
    view = s3_gate.read_registry(s3, bucket)
    if view.error is not None:
        raise GcError(view.error)
    key = f'{s3_gate.SITES_DIR}{site_id}.json'
    listed = set(view.prefixes) | set(view.unusable)
    if key not in listed:
        names = sorted(name[len(s3_gate.SITES_DIR):].removesuffix('.json') for name in listed)
        raise GcError(f'site {site_id!r} is not registered (registered: {", ".join(names) or "none"})')
    if not apply:
        prefix = view.prefixes.get(key, ('(none usable)',))[0]
        log(f'would remove {key} (prefix {prefix!r}); --apply removes it')
        return key
    _gc_gate(s3, bucket, cfg).delete_object(key)
    s3_gate.forget_cached_registry()
    log(f'removed {key}; the folders only {site_id} named are marked at the next gc run')
    return key

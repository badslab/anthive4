"""Datasets shared between sites by copying their metadata (doc/DESIGN_multi_bucket.md, phase 1).

The owner site keeps a dataset's data in a named bucket and lists the sites that may copy it in ``share_with``
(``storage.share_with_of``). A reader site copies the dataset's ``.md`` and ``.h5ad.mus`` (and, for a new
collection, ``index.md``) into its own repo at the same store path and adds a ``source:`` block to the ``.md``::

    source:
      site: intern             # the owner site (the writer named in the bucket marker)
      db_id: Group/file_id     # the owner's db_id
      bucket: bds1             # the owner's bucket, by name
      copied: '2026-12-20'
      access: internal         # the owner's access at copy time (a reader may be stricter, never more open)
      sha256: <hex>            # the h5ad
      duckdb_etag: <hex>       # ETag of the owner's duckdb at copy time
      duckdb_sha256: <hex>     # x-amz-meta-sha256 of the duckdb, when the object has one
      md_sha256: <hex>         # the owner's .md as copied
      mus_sha256: <hex>        # the owner's .h5ad.mus as copied

The reader then serves the dataset from the owner's bucket with a read key and never writes its data
(:func:`storage.copy_refusal`). :func:`probe_dataset` reads what the bucket holds now (HEADs and one small
GET of the ``.h5ad.mus``, cached by ETag) and :func:`deviations` compares it with the copy: the codes
``source_data_changed``, ``source_terms_changed`` and ``source_annotation_differs``. :func:`plan_copy` builds
the copy (or an update) and :func:`apply_plan` writes it; ``bin/ops/ant-share`` is the command line.

A site whose containers hold no S3 key (keyless, 2.54.1) cannot probe. There the host runs
``ant share status --write-status``: :func:`write_status_file` stores the probe outcome and deviations per copy
in a small JSON file (never an endpoint, physical bucket or key), and ant-serve reads it back with
:func:`read_status_file`.

Input: two stores (owner checkout, reader repo), the reader's :class:`storage.Storage` and a client with the
reader's read key. Output: files in the reader's store and one git commit by path.
"""
from __future__ import annotations

import difflib
import hashlib
import subprocess
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import md_edit
import mus as mus_module
import storage as storage_module
from metadata import atomic_write_text, parse_md_file

SOURCE_FIELD = storage_module.SOURCE_FIELD
#: fields of the ``.h5ad.mus`` the owner decides and a reader never edits (``access`` only stricter)
OWNER_TERMS = ('agreement', 'agreement_ref', 'owner', 'license')
#: the terms plus ``access``: what ``source_terms_changed`` compares
COMPARED_TERMS = OWNER_TERMS + ('access',)
#: ``.md`` fields that belong to the reader after a copy; ``copy --update`` keeps them unless ``--replace``
PRESENTATION_FIELDS = ('title', 'description', 'caveats', 'api', 'top_cat', 'top_num', 'top_genes',
                       'default_layer', 'priority')
SHA_METADATA_KEY = 'sha256'

DEVIATION_DATA = 'source_data_changed'
DEVIATION_TERMS = 'source_terms_changed'
DEVIATION_ANNOTATION = 'source_annotation_differs'
UNAVAILABLE_REASONS = ('missing', 'unreachable', 'forbidden')


class ShareError(ValueError):
    """A copy cannot be made or updated; ``code`` names the reason (``not_shared``, ``group_clash``, ...)."""

    def __init__(self, message: str, code: str = 'share_error'):
        super().__init__(message)
        self.code = code


# ── access ─────────────────────────────────────────────────────────────────────


def access_openness(value: Any) -> int:
    """0 for ``public`` (open to anyone who reaches the site), 1 for anything else (a login is needed)."""
    if isinstance(value, (list, tuple, set)):
        values = {str(item).strip().lower() for item in value}
        return 0 if values == {'public'} else 1
    return 0 if str(value or '').strip().lower() == 'public' else 1


def resolved_access(md_path: Path, store: Path) -> str:
    """The ``access`` of a dataset as its site resolves it (``.h5ad.mus``, else the ``.env`` cascade); '' when
    none is set."""
    annotation = mus_module.resolve_annotation(Path(md_path).with_suffix('.h5ad'), root=Path(store))
    value = annotation.get('access')
    if isinstance(value, list):
        value = value[0] if len(value) == 1 else ','.join(str(item) for item in value)
    return str(value or '').strip()


def access_problem(md_path: Path, store: Path) -> Optional[str]:
    """Why this copied dataset's access is a problem (more open than the owner's ``source.access``), or None."""
    source = storage_module.read_source(md_path)
    if source is None:
        return None
    owner_access = str(source.get('access') or '')
    own = resolved_access(md_path, store)
    if access_openness(own) < access_openness(owner_access):
        return (f'access is {own!r} here but {owner_access or "not public"!r} at site '
                f'{source.get("site") or "?"}: a copy may be stricter than the owner, never more open')
    return None


def stricter_access(reader_value: str, owner_value: str) -> bool:
    """True when ``reader_value`` is at least as strict as ``owner_value``."""
    return access_openness(reader_value) >= access_openness(owner_value)


def owner_field_refusal(metadata: Dict[str, Any], key: str, value: Any = None, deleting: bool = False) -> Optional[str]:
    """Why ``ant-md`` may not set (or delete) ``key`` of a copied dataset's ``.md``, or None. The owner's fields
    (:data:`OWNER_TERMS`) and the ``source:`` block are never edited here, and ``access`` only to something at
    least as strict as ``source.access``. An own dataset (no ``source:`` block) has no such rule."""
    source = metadata.get(SOURCE_FIELD)
    if not isinstance(source, dict):
        return None
    site = str(source.get('site') or 'another site')
    top = key.split('.', 1)[0]
    if top == SOURCE_FIELD:
        return f'{key} is the record of the copy from site {site}; it changes only with `ant share copy --update`'
    if top in OWNER_TERMS:
        return f'{key} belongs to site {site} (copied from there); change it there and copy again'
    if top == 'access' and not deleting and not stricter_access(_normal(value), str(source.get('access') or '')):
        return (f'access {_normal(value)!r} is more open than {str(source.get("access") or "not public")!r}, '
                f'the owner\'s (site {site}); a copy may be stricter, never more open')
    return None


def mus_terms_refusal(source: Optional[Dict[str, Any]], existing: Dict[str, Any],
                      client_fields: Dict[str, Any]) -> Optional[str]:
    """Why a ``.h5ad.mus`` edit of a copied dataset is refused, or None: a changed owner term, or an ``access``
    more open than ``source.access``. ``source`` None (an own dataset) never refuses."""
    if not isinstance(source, dict):
        return None
    site = str(source.get('site') or 'another site')
    for name in OWNER_TERMS:
        if name in client_fields and _normal(client_fields[name]) != _normal(existing.get(name)):
            return f'{name} belongs to site {site} (copied from there); change it there and copy again'
    if 'access' in client_fields and _normal(client_fields['access']) != _normal(existing.get('access')) \
            and not stricter_access(_normal(client_fields['access']), str(source.get('access') or '')):
        return (f'access {_normal(client_fields["access"])!r} is more open than the owner\'s '
                f'{str(source.get("access") or "not public")!r} (site {site}); a copy may be stricter, never more open')
    return None


SOURCE_REQUIRED = ('site', 'bucket', 'db_id')


def source_problems(source: Any) -> List[str]:
    """What is missing in a ``source:`` block (``site``, ``bucket`` and ``db_id`` are needed to serve and compare
    a copy); [] when it is complete."""
    if not isinstance(source, dict):
        return ['source: is not a mapping']
    return [f'source.{name} is missing' for name in SOURCE_REQUIRED if not str(source.get(name) or '').strip()]


# ── bucket probes ──────────────────────────────────────────────────────────────


def _error_code(exc: BaseException) -> str:
    response = getattr(exc, 'response', None) or {}
    return str((response.get('Error') or {}).get('Code') or '')


def classify_error(exc: BaseException) -> str:
    """``missing``, ``forbidden`` or ``unreachable`` for an exception of a bucket read."""
    code = _error_code(exc)
    name = type(exc).__name__
    if code in ('404', 'NoSuchKey', 'NotFound', 'NoSuchBucket') or isinstance(exc, (FileNotFoundError, KeyError)):
        return 'missing'
    if (code in ('403', '401', 'AccessDenied', 'Forbidden', 'InvalidAccessKeyId', 'SignatureDoesNotMatch',
                 'ExpiredToken', 'InvalidToken', 'AllAccessDisabled', 'S3GateRefused')
            or name in ('NoCredentialsError', 'PartialCredentialsError')):
        return 'forbidden'
    return 'unreachable'


@dataclass
class ObjectInfo:
    """What a HEAD of one object returned."""

    etag: str = ''
    size: int = 0
    sha256: str = ''


@dataclass
class Probe:
    """What the owner's bucket holds for one dataset now. ``status`` is ``ok`` or an unavailable reason
    (``missing``, ``unreachable``, ``forbidden``); ``detail`` says which object or error."""

    status: str = 'ok'
    detail: str = ''
    duckdb: Optional[ObjectInfo] = None
    h5ad: Optional[ObjectInfo] = None
    mus_etag: str = ''
    mus_text: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.status == 'ok'


def _clean_etag(value: Any) -> str:
    return str(value or '').strip('"')


def head_info(client: Any, bucket: str, key: str) -> ObjectInfo:
    """HEAD one object. Raises the client's exception when it cannot be read."""
    head = client.head_object(Bucket=bucket, Key=key)
    metadata = {str(name).lower(): str(value) for name, value in (head.get('Metadata') or {}).items()}
    return ObjectInfo(etag=_clean_etag(head.get('ETag')), size=int(head.get('ContentLength') or 0),
                      sha256=metadata.get(SHA_METADATA_KEY, '').lower())


_MUS_CACHE: Dict[Tuple[str, str], Tuple[str, str]] = {}
_MUS_LOCK = threading.Lock()


def _read_mus(client: Any, bucket: str, key: str) -> Tuple[str, Optional[str]]:
    """``(etag, text)`` of the owner's ``.h5ad.mus``, fetched again only when its ETag changed; ``('', None)``
    when the object does not exist."""
    try:
        head = client.head_object(Bucket=bucket, Key=key)
    except Exception as exc:  # noqa: BLE001
        if classify_error(exc) == 'missing':
            return '', None
        raise
    etag = _clean_etag(head.get('ETag'))
    with _MUS_LOCK:
        cached = _MUS_CACHE.get((bucket, key))
    if cached is not None and cached[0] == etag:
        return etag, cached[1]
    text = client.get_object(Bucket=bucket, Key=key)['Body'].read().decode('utf-8', errors='replace')
    with _MUS_LOCK:
        _MUS_CACHE[(bucket, key)] = (etag, text)
    return etag, text


def dataset_keys(storage: storage_module.Storage, bucket_name: str, rel_md: str) -> Dict[str, Tuple[str, str]]:
    """``{'duckdb' | 'h5ad' | 'mus': (physical bucket, key)}`` of the dataset ``rel_md`` (``Group/file.md``)
    in the named bucket ``bucket_name``."""
    bucket = storage.bucket(bucket_name)
    stem = rel_md[:-len('.md')] if rel_md.endswith('.md') else rel_md
    return {'duckdb': (bucket.bucket, bucket.key(stem + '.duckdb')),
            'h5ad': (bucket.bucket, bucket.key(stem + '.h5ad')),
            'mus': (bucket.bucket, bucket.key(stem + '.h5ad.mus'))}


def probe_dataset(client: Any, storage: storage_module.Storage, bucket_name: str, rel_md: str) -> Probe:
    """HEAD the duckdb and the h5ad and read the ``.h5ad.mus`` of a dataset in its owner's bucket.

    The duckdb must exist (it is what is served); the h5ad and the ``.h5ad.mus`` are optional (absent ones stay
    None). A failure is returned, never raised: ``missing`` (the duckdb is not there), ``forbidden`` (the key is
    refused or absent) or ``unreachable`` (the endpoint does not answer)."""
    try:
        keys = dataset_keys(storage, bucket_name, rel_md)
    except storage_module.StorageError as exc:
        return Probe('missing', str(exc))
    probe = Probe()
    try:
        probe.duckdb = head_info(client, *keys['duckdb'])
    except Exception as exc:  # noqa: BLE001 - every failure becomes a state, the scan goes on
        status = classify_error(exc)
        return Probe(status, f'{keys["duckdb"][1]}: {_error_code(exc) or type(exc).__name__}')
    try:
        probe.h5ad = head_info(client, *keys['h5ad'])
    except Exception as exc:  # noqa: BLE001
        if classify_error(exc) != 'missing':
            return Probe(classify_error(exc), f'{keys["h5ad"][1]}: {_error_code(exc) or type(exc).__name__}')
    try:
        probe.mus_etag, probe.mus_text = _read_mus(client, *keys['mus'])
    except Exception as exc:  # noqa: BLE001
        return Probe(classify_error(exc), f'{keys["mus"][1]}: {_error_code(exc) or type(exc).__name__}')
    return probe


# ── deviations ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Deviation:
    """One way the reader's copy differs from what the owner's bucket holds now."""

    code: str
    message: str

    def public(self) -> Dict[str, str]:
        return {'code': self.code, 'message': self.message}


def _normal(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return ','.join(str(item).strip() for item in value)
    return str(value if value is not None else '').strip()


def deviations(source: Dict[str, Any], reader_mus: Dict[str, Any], probe: Probe) -> List[Deviation]:
    """The deviations of a copied dataset: its ``source:`` block and the reader's ``.h5ad.mus`` fields compared
    with a :class:`Probe` of the owner's bucket. Empty when the probe failed (the dataset is unavailable then)."""
    found: List[Deviation] = []
    if not probe.ok or probe.duckdb is None:
        return found
    changed: List[str] = []
    recorded_sha = str(source.get('sha256') or '').lower()
    if recorded_sha and probe.h5ad is not None and probe.h5ad.sha256 and probe.h5ad.sha256 != recorded_sha:
        changed.append('the h5ad sha256')
    recorded_duckdb_sha = str(source.get('duckdb_sha256') or '').lower()
    if recorded_duckdb_sha and probe.duckdb.sha256 and probe.duckdb.sha256 != recorded_duckdb_sha:
        changed.append('the duckdb sha256')
    elif (not recorded_duckdb_sha or not probe.duckdb.sha256) and source.get('duckdb_etag') \
            and probe.duckdb.etag and _clean_etag(source.get('duckdb_etag')) != probe.duckdb.etag:
        changed.append('the duckdb ETag')
    if changed:
        found.append(Deviation(DEVIATION_DATA, f'the owner\'s data changed since the copy ({", ".join(changed)})'))
    if probe.mus_text is None:
        return found
    owner_mus = mus_module.parse_mus_text(probe.mus_text)
    differing_terms = [name for name in COMPARED_TERMS
                       if name in owner_mus and _normal(owner_mus.get(name)) != _normal(reader_mus.get(name))]
    if differing_terms:
        found.append(Deviation(DEVIATION_TERMS, 'the owner\'s terms differ from this copy: '
                                                + ', '.join(differing_terms)))
    differing_annotation = sorted(
        name for name in set(owner_mus) | set(reader_mus)
        if name not in COMPARED_TERMS and name not in ('updated', 'created', 'sha256')
        and _normal(owner_mus.get(name)) != _normal(reader_mus.get(name)))
    if differing_annotation:
        found.append(Deviation(DEVIATION_ANNOTATION, 'the annotation differs from the owner\'s in: '
                               + ', '.join(differing_annotation[:12])
                               + (' ...' if len(differing_annotation) > 12 else '')))
    return found


# ── copying ────────────────────────────────────────────────────────────────────


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass
class SharePlan:
    """What ``ant share copy`` would write. ``problems`` refuse the copy; ``warnings`` do not."""

    db_id: str
    owner_site: str
    bucket: str
    rel_md: str
    update: bool
    new_collection: bool
    files: Dict[str, str] = field(default_factory=dict)       # store-relative path -> new text
    old_files: Dict[str, str] = field(default_factory=dict)   # store-relative path -> current text (update)
    source: Dict[str, Any] = field(default_factory=dict)
    problems: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    def diff(self) -> str:
        """A unified diff of every file an update changes (empty for a first copy)."""
        parts = []
        for rel, new_text in sorted(self.files.items()):
            old_text = self.old_files.get(rel)
            if old_text is None or old_text == new_text:
                continue
            parts.extend(difflib.unified_diff(old_text.splitlines(keepends=True), new_text.splitlines(keepends=True),
                                              f'a/{rel}', f'b/{rel}'))
        return ''.join(parts)


def _read_text(path: Path) -> str:
    return path.read_text(encoding='utf-8')


def _group_ids(store: Path) -> Dict[str, str]:
    """``{group_id: folder}`` of every collection of a store."""
    out: Dict[str, str] = {}
    for entry in sorted(Path(store).iterdir()):
        if entry.name.startswith(('_', '.')) or not entry.is_dir():
            continue
        try:
            meta, _body = parse_md_file(entry / 'index.md')
        except Exception:  # noqa: BLE001
            continue
        group_id = str((meta or {}).get('group_id') or '').strip()
        if group_id:
            out[group_id] = entry.name
    return out


def _find_md(store: Path, db_id: str) -> Optional[Path]:
    # never through dataset_deposit: its imports reach numpy, which `ant share` (boto3, pyyaml) does not have
    # on a host (tests/test_script_import_closure.py)
    import ingest_versions  # noqa: PLC0415

    return ingest_versions.find_dataset_md(Path(store), db_id)


def _owner_site(client: Any, storage: storage_module.Storage, bucket_name: str, given: str) -> str:
    if given:
        return given
    state = storage_module.read_marker(client, storage.bucket(bucket_name))
    if state.status == 'ok':
        return state.writer
    raise ShareError(f'the marker of bucket {bucket_name!r} names no writer ({state.status}); pass --site <owner>',
                     'owner_unknown')


def _strip_share_with(text: str) -> str:
    """A copy never carries ``share_with`` (a reader does not pass the dataset on)."""
    front = md_edit.FRONT_RE.match(text)
    if front is None or 'share_with' not in (parse_md_file_text(text)[0] or {}):
        return text
    return md_edit.apply_edits(text, [md_edit.delete_path(['share_with'])])


def parse_md_file_text(text: str) -> Tuple[Dict[str, Any], str]:
    """Front matter and body of ``.md`` text (no file)."""
    import yaml  # noqa: PLC0415

    front = md_edit.FRONT_RE.match(text)
    if front is None:
        return {}, text
    return (yaml.safe_load(front.group(1)) or {}), text[front.end():].strip()


def _materialise_terms(mus_text: str, owner_mus_file: Dict[str, Any], resolved: Dict[str, Any]) -> Tuple[str, List[str]]:
    """Terms and access the owner set through a ``.env`` cascade are written into the copy's ``.h5ad.mus``
    (the reader has no such cascade). Returns the new text and the names added."""
    added = [name for name in COMPARED_TERMS if name not in owner_mus_file and resolved.get(name) not in (None, '', [])]
    if not added:
        return mus_text, []
    lines = mus_text.rstrip('\n').split('\n') if mus_text.strip() else []
    for name in added:
        lines.append(f'{name}={mus_module._serialize_value(resolved[name])}')
    return '\n'.join(lines) + '\n', added


def plan_copy(*, db_id: str, owner_store: Path, reader_store: Path, reader_site: str,
              storage: storage_module.Storage, client: Any, owner_site: str = '', update: bool = False,
              replace: bool = False, today: Optional[str] = None) -> SharePlan:
    """Plan the copy of the owner's dataset ``db_id`` into the reader's store (or, with ``update``, a fresh copy
    over an earlier one). Reads the owner's checkout, the reader's repo and the owner's bucket; writes nothing.

    Raises:
        ShareError: the dataset is not in the owner's store, or has no ``.h5ad.mus`` (nothing to plan).
    """
    owner_store, reader_store = Path(owner_store), Path(reader_store)
    owner_md = _find_md(owner_store, db_id)
    if owner_md is None:
        raise ShareError(f'{db_id} is not a dataset of {owner_store}', 'not_found')
    rel = owner_md.relative_to(owner_store)
    if len(rel.parts) != 2:
        raise ShareError(f'{rel} is not a dataset directly in a collection folder; only Group/file.md is copied',
                         'bad_path')
    group, rel_md = rel.parts[0], rel.as_posix()
    owner_mus = owner_md.with_suffix('.h5ad.mus')
    if not owner_mus.is_file():
        raise ShareError(f'{owner_mus} does not exist: a dataset is copied with its .h5ad.mus', 'no_mus')
    owner_group = owner_store / group
    bucket_name = storage_module.declared_bucket(owner_group)
    plan = SharePlan(db_id=db_id, owner_site='', bucket=bucket_name, rel_md=rel_md, update=update,
                     new_collection=False)
    owner_meta, owner_body = parse_md_file(owner_md)
    owner_index_meta, _index_body = parse_md_file(owner_group / 'index.md')
    plan.db_id = f"{str(owner_index_meta.get('group_id') or '').strip()}/{str(owner_meta.get('id') or '').strip()}"

    # who may copy
    if reader_site not in storage_module.share_with_of(owner_md):
        plan.problems.append(f'not shared: share_with of {rel_md} (or of {group}/index.md) does not name site '
                             f'{reader_site!r}')
    if not bucket_name:
        plan.problems.append(f'the owner\'s collection {group} names no bucket (run `ant storage stamp` there first, or `git pull` the owner checkout if it is stale)')
    elif bucket_name not in storage.buckets:
        plan.problems.append(f'bucket {bucket_name!r} (the owner\'s bucket of {group}) is not in this site\'s config '
                             f'(bucket_not_configured)')
    if plan.problems and (not bucket_name or bucket_name not in storage.buckets):
        return plan
    try:
        plan.owner_site = _owner_site(client, storage, bucket_name, owner_site)
    except ShareError as exc:
        plan.problems.append(str(exc))
        return plan
    if plan.owner_site == reader_site:
        plan.problems.append(f'the owner site is this site ({reader_site}); there is nothing to copy')

    # clashes in the reader's repo
    reader_group = reader_store / group
    reader_md = reader_store / rel_md
    group_id = str(owner_index_meta.get('group_id') or '').strip()
    plan.new_collection = not reader_group.is_dir()
    taken = _group_ids(reader_store)
    if plan.new_collection:
        if taken.get(group_id):
            plan.problems.append(f'group_id {group_id!r} is used by the folder {taken[group_id]!r} of this repo '
                                 f'(group_id_clash)')
    else:
        reader_index_meta, _ = parse_md_file(reader_group / 'index.md')
        reader_bucket = storage_module.declared_bucket(reader_group)
        own_datasets = sorted(path.name for path in reader_group.glob('*.md')
                              if path.name != 'index.md' and not storage_module.is_copy(path)
                              and path != reader_md)
        if not update and reader_md.exists():
            plan.problems.append(f'{rel_md} exists in this repo already (use --update to copy again)')
        if own_datasets:
            plan.problems.append(f'the folder {group} of this repo holds own datasets ({", ".join(own_datasets[:3])}'
                                 f'); a collection is the reader\'s own or copied, never both (group_clash)')
        if str(reader_index_meta.get('group_id') or '').strip() != group_id:
            plan.problems.append(f'group_id of {group}/index.md differs from the owner\'s ({group_id!r}) '
                                 f'(group_id_clash)')
        if reader_bucket and reader_bucket != bucket_name and not update:
            plan.problems.append(f'the folder {group} is in bucket {reader_bucket!r}, the owner\'s dataset in '
                                 f'{bucket_name!r} (group_clash)')
        if not update and not reader_group.joinpath('index.md').is_file():
            plan.problems.append(f'{group}/index.md is missing in this repo (group_clash)')
    if update and not reader_md.exists():
        plan.problems.append(f'{rel_md} is not in this repo; nothing to update (copy it first)')
    if update and reader_md.exists() and not storage_module.is_copy(reader_md):
        plan.problems.append(f'{rel_md} is an own dataset of this repo, not a copy')
    if update and reader_md.exists() and storage_module.is_copy(reader_md):
        recorded = storage_module.read_source(reader_md) or {}
        if recorded.get('site') and recorded.get('site') != plan.owner_site:
            plan.problems.append(f'{rel_md} was copied from site {recorded.get("site")!r}, not {plan.owner_site!r}')

    # what the bucket holds
    probe = probe_dataset(client, storage, bucket_name, rel_md)
    if not probe.ok:
        plan.problems.append(f'the owner\'s data are not readable in bucket {bucket_name!r} ({probe.status}: '
                             f'{probe.detail}); either the owner has not pushed them yet (`ant sync push`) or the owner checkout '
                             f'{owner_store} is stale and names an old bucket (`git pull` it, and if the owner moved '
                             f'the collection add the new bucket to this site first)')
        return plan
    owner_md_text, owner_mus_text = _read_text(owner_md), _read_text(owner_mus)
    if probe.h5ad is None:
        plan.warnings.append('the owner\'s h5ad is not in the bucket (the data can be served, not downloaded)')
    recorded_h5ad_sha = str(owner_meta.get('sha256') or '').lower()
    if probe.h5ad is not None and probe.h5ad.sha256 and recorded_h5ad_sha and probe.h5ad.sha256 != recorded_h5ad_sha:
        plan.problems.append('the h5ad in the bucket has another sha256 than the owner\'s .md records '
                             f'({probe.h5ad.sha256[:12]} vs {recorded_h5ad_sha[:12]}); the owner pushes first')
    if probe.mus_text is None or sha256_bytes(probe.mus_text.encode('utf-8')) != sha256_bytes(
            owner_mus_text.encode('utf-8')):
        plan.problems.append('the .h5ad.mus in the bucket is not the owner\'s current one; the owner runs '
                             '`ant sync push` so the bucket holds the terms this copy is compared with')
    if not plan.ok:
        return plan

    # the files
    owner_mus_fields = mus_module.parse_mus_text(owner_mus_text)
    resolved = mus_module.resolve_annotation(owner_md.with_suffix('.h5ad'), root=owner_store)
    mus_text, materialised = _materialise_terms(owner_mus_text, owner_mus_fields, resolved)
    if materialised:
        plan.warnings.append('set through the owner\'s .env cascade and written into the copy\'s .h5ad.mus: '
                             + ', '.join(materialised))
    md_text = _strip_share_with(owner_md_text)
    owner_access = str(resolved.get('access') or '').strip() if not isinstance(resolved.get('access'), list) \
        else ','.join(map(str, resolved.get('access')))
    if update:
        old_md = _read_text(reader_md)
        old_mus_path = reader_md.with_suffix('.h5ad.mus')
        old_mus = _read_text(old_mus_path) if old_mus_path.is_file() else ''
        plan.old_files[rel_md], plan.old_files[rel_md[:-3] + '.h5ad.mus'] = old_md, old_mus
        if not replace:
            md_text = _keep_presentation(md_text, old_md)
        # access stays at the reader's stricter value
        reader_mus_fields = mus_module.parse_mus_text(old_mus)
        reader_access = _normal(reader_mus_fields.get('access'))
        if reader_access and stricter_access(reader_access, owner_access) and reader_access != owner_access:
            mus_text = _set_mus_field(mus_text, 'access', reader_access)
            plan.warnings.append(f'access stays {reader_access!r} here (stricter than the owner\'s '
                                 f'{owner_access or "unset"!r})')
    plan.source = {
        'site': plan.owner_site, 'db_id': plan.db_id, 'bucket': bucket_name,
        'copied': today or date.today().isoformat(), 'access': owner_access,
        'sha256': recorded_h5ad_sha or (probe.h5ad.sha256 if probe.h5ad else ''),
        'duckdb_etag': probe.duckdb.etag, 'duckdb_sha256': probe.duckdb.sha256,
        'md_sha256': sha256_bytes(owner_md_text.encode('utf-8')),
        'mus_sha256': sha256_bytes(owner_mus_text.encode('utf-8')),
    }
    plan.source = {name: value for name, value in plan.source.items() if value not in ('', None)}
    plan.files[rel_md] = md_edit.apply_edits(md_text, [md_edit.set_top(SOURCE_FIELD, plan.source)])
    plan.files[rel_md[:-3] + '.h5ad.mus'] = mus_text
    index_rel = f'{group}/index.md'
    owner_index_text = _read_text(owner_group / 'index.md')
    if plan.new_collection:
        plan.files[index_rel] = _strip_share_with(owner_index_text)
    elif update:
        old_index = _read_text(reader_group / 'index.md')
        if storage_module.declared_bucket(reader_group) != bucket_name:
            plan.old_files[index_rel] = old_index
            plan.files[index_rel] = md_edit.apply_edits(old_index, [md_edit.set_top(storage_module.BUCKET_FIELD,
                                                                                   bucket_name)])
            siblings = sorted(path.name for path in reader_group.glob('*.md')
                              if path.name not in ('index.md', Path(rel_md).name) and storage_module.is_copy(path))
            if siblings:
                plan.warnings.append(f'the bucket of {group} changes to {bucket_name!r}: update its other copied '
                                     f'datasets too ({", ".join(siblings[:5])})')
    return plan


def _keep_presentation(new_text: str, old_text: str) -> str:
    """``new_text`` with the reader's presentation fields (and body) of ``old_text``."""
    old_meta, old_body = parse_md_file_text(old_text)
    operations = []
    for name in PRESENTATION_FIELDS:
        if name in old_meta:
            operations.append(md_edit.set_top(name, old_meta[name]))
    result = md_edit.apply_edits(new_text, operations) if operations else new_text
    front = md_edit.FRONT_RE.match(result)
    if front is not None:
        result = result[:front.end()] + ('\n' + old_body + '\n' if old_body else '')
    return result


def _set_mus_field(mus_text: str, name: str, value: str) -> str:
    fields = mus_module.parse_mus_text(mus_text)
    fields[name] = value
    return ''.join(f'{key}={mus_module._serialize_value(fields[key])}\n' for key in sorted(fields))


def apply_plan(plan: SharePlan, reader_store: Path) -> List[Path]:
    """Write the files of an ok plan into the reader's store (atomic writes). Returns the paths written."""
    if not plan.ok:
        raise ShareError('; '.join(plan.problems), 'plan_refused')
    written: List[Path] = []
    for rel, text in sorted(plan.files.items()):
        target = Path(reader_store) / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(target, text)
        written.append(target)
    return written


def commit_paths(store: Path, paths: List[Path], message: str) -> Optional[str]:
    """One commit of ``paths`` in the store's git repo, by explicit path. Returns an error text, or None."""
    store = Path(store)
    if not (store / '.git').exists():
        return f'{store} is not a git checkout; the files are written but not committed'
    rel = [str(path.relative_to(store)) for path in paths]
    for command in (['git', '-C', str(store), 'add', '--', *rel],
                    ['git', '-C', str(store), 'commit', '-m', message, '--', *rel]):
        done = subprocess.run(command, capture_output=True, text=True)
        if done.returncode != 0:
            return f"{' '.join(command[:4])} failed: {(done.stderr or done.stdout).strip()[:300]}"
    return None


# ── the reader's list of copies ────────────────────────────────────────────────


@dataclass
class CopyStatus:
    """One copied dataset of a reader store: its source block, its probe and its findings."""

    rel_md: str
    source: Dict[str, Any]
    probe: Optional[Probe] = None
    deviations: List[Deviation] = field(default_factory=list)
    problems: List[str] = field(default_factory=list)


def copied_datasets(store: Path) -> List[Tuple[Path, Dict[str, Any]]]:
    """``(md path, source block)`` of every copied dataset of a store (``_`` folders and ``index.md`` skipped)."""
    out: List[Tuple[Path, Dict[str, Any]]] = []
    for md_path in sorted(Path(store).glob('*/*.md')):
        if md_path.name in ('index.md', 'README.md') or md_path.parent.name.startswith(('_', '.')):
            continue
        source = storage_module.read_source(md_path)
        if source is not None:
            out.append((md_path, source))
    return out


def copy_status(store: Path, storage: storage_module.Storage, client: Optional[Any]) -> List[CopyStatus]:
    """Status of every copy in ``store``: the access problem always, the probe and deviations when a client is
    given (``None``: offline)."""
    rows: List[CopyStatus] = []
    for md_path, source in copied_datasets(store):
        rel_md = md_path.relative_to(store).as_posix()
        row = CopyStatus(rel_md=rel_md, source=source)
        problem = access_problem(md_path, store)
        if problem:
            row.problems.append(problem)
        bucket_name = str(source.get('bucket') or storage_module.bucket_of(md_path.parent, storage.default_name))
        if bucket_name not in storage.buckets:
            row.problems.append(f'bucket {bucket_name!r} is not in this site\'s config (bucket_not_configured)')
        elif client is not None:
            row.probe = probe_dataset(client, storage, bucket_name, rel_md)
            reader_mus = mus_module.parse_mus_file(md_path.with_suffix('.h5ad.mus'))
            row.deviations = deviations(source, reader_mus, row.probe)
        rows.append(row)
    return rows


# ── the status file of a keyless site ──────────────────────────────────────────
#
# A site whose containers hold no S3 key (``s3.enabled: false``) cannot probe the owner's bucket at the scan. A
# host cron with the keys runs ``ant share status --write-status`` and ant-serve reads the result. The file holds
# only what ``data_location`` may show admins: store paths, ids, site and bucket names, outcomes and deviation
# messages. Never an endpoint, a physical bucket, a key or an error detail (those name keys).

STATUS_FORMAT = 'anthive.share_status/1'
#: a status file whose check is older than this is ignored by ant-serve (the host cron stopped)
STATUS_MAX_AGE = timedelta(days=2)
STATUS_PROBES = ('ok',) + UNAVAILABLE_REASONS
STATUS_DEVIATIONS = (DEVIATION_DATA, DEVIATION_TERMS, DEVIATION_ANNOTATION)


class StatusFileError(ValueError):
    """The status file cannot be used (unreadable, malformed, or older than :data:`STATUS_MAX_AGE`)."""


@dataclass
class HostStatus:
    """A status file as read back: the time of the check and one entry per copy, by store-relative ``.md``."""

    checked_at: datetime
    copies: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    def stale(self, now: Optional[datetime] = None, max_age: Optional[timedelta] = None) -> bool:
        """True when the check is older than ``max_age`` (default :data:`STATUS_MAX_AGE`)."""
        return (now or datetime.now(timezone.utc)) - self.checked_at > (max_age or STATUS_MAX_AGE)


def status_file_path(cfg: Optional[Dict[str, Any]] = None) -> Path:
    """Where the status file lives (``share_status_file``, default ``<state_dir>/share_status.json``)."""
    import config as config_module  # noqa: PLC0415

    return config_module.get_share_status_file(cfg)


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def format_age(age: timedelta) -> str:
    """``2 days``, ``1 day 3 hours``, ``5 hours`` or ``40 minutes``: an age for a message, never ``2 days, 0:00:00``."""
    def unit(count: int, name: str) -> str:
        return f'{count} {name}' + ('' if count == 1 else 's')

    minutes = max(int(age.total_seconds() // 60), 0)
    days, rest = divmod(minutes, 24 * 60)
    hours, minutes = divmod(rest, 60)
    if days:
        return unit(days, 'day') + (f' {unit(hours, "hour")}' if hours else '')
    if hours:
        return unit(hours, 'hour')
    return unit(minutes, 'minute')


def probe_outcome(row: CopyStatus) -> str:
    """``ok``, ``missing``, ``forbidden`` or ``unreachable`` of one row; a bucket this config does not name could
    not be probed and counts as ``forbidden``, as in ant-serve's scan."""
    return 'forbidden' if row.probe is None else row.probe.status


def status_document(rows: List[CopyStatus], site: str, now: Optional[datetime] = None) -> Dict[str, Any]:
    """The JSON document of :func:`write_status_file` for the rows of :func:`copy_status` (probed rows)."""
    stamp = _stamp(now or datetime.now(timezone.utc))
    copies = [{'rel_md': row.rel_md, 'db_id': str(row.source.get('db_id') or ''),
               'owner_site': str(row.source.get('site') or ''), 'bucket': str(row.source.get('bucket') or ''),
               'probe': probe_outcome(row), 'deviations': [item.public() for item in row.deviations],
               'checked_at': stamp} for row in rows]
    return {'format': STATUS_FORMAT, 'site': site, 'checked_at': stamp, 'copies': copies}


def write_status_file(path: Path, rows: List[CopyStatus], site: str, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Write :func:`status_document` atomically (temp file, fsync, rename: lib/durable_io). Returns it."""
    import json  # noqa: PLC0415

    from durable_io import durable_write_text  # noqa: PLC0415

    document = status_document(rows, site, now)
    durable_write_text(Path(path), json.dumps(document, indent=2, sort_keys=True) + '\n')
    return document


def _parse_stamp(value: Any) -> datetime:
    text = str(value or '').strip()
    try:
        moment = datetime.strptime(text, '%Y-%m-%dT%H:%M:%SZ')
    except ValueError:
        raise StatusFileError(f'checked_at {text!r} is not a UTC time like 2026-12-20T10:00:00Z') from None
    return moment.replace(tzinfo=timezone.utc)


def read_status_file(path: Path, now: Optional[datetime] = None,
                     max_age: timedelta = STATUS_MAX_AGE) -> HostStatus:
    """Read a status file back. Only the fields :func:`status_document` writes are kept, each checked.

    Raises:
        FileNotFoundError: there is no file.
        StatusFileError: it cannot be read or parsed, is not this format, or its check is older than ``max_age``.
    """
    import json  # noqa: PLC0415

    try:
        raw = Path(path).read_text(encoding='utf-8')
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise StatusFileError(f'cannot read it: {exc.strerror or exc}') from None
    try:
        document = json.loads(raw)
    except ValueError as exc:
        raise StatusFileError(f'not JSON: {exc}') from None
    if not isinstance(document, dict) or document.get('format') != STATUS_FORMAT:
        raise StatusFileError(f'not a {STATUS_FORMAT} document')
    checked_at = _parse_stamp(document.get('checked_at'))
    age = (now or datetime.now(timezone.utc)) - checked_at
    if age > max_age:
        raise StatusFileError(f'stale: checked_at {_stamp(checked_at)}, more than {format_age(max_age)} ago')
    if not isinstance(document.get('copies'), list):
        raise StatusFileError('copies is not a list')
    status = HostStatus(checked_at=checked_at)
    for entry in document['copies']:
        if not isinstance(entry, dict) or not isinstance(entry.get('rel_md'), str):
            raise StatusFileError('a copy without rel_md')
        probe = entry.get('probe')
        if probe not in STATUS_PROBES:
            raise StatusFileError(f'{entry["rel_md"]}: probe {probe!r} is not one of {", ".join(STATUS_PROBES)}')
        found: List[Dict[str, str]] = []
        for item in entry.get('deviations') or []:
            if not isinstance(item, dict) or item.get('code') not in STATUS_DEVIATIONS:
                raise StatusFileError(f'{entry["rel_md"]}: a deviation with an unknown code')
            found.append({'code': str(item['code']), 'message': str(item.get('message') or '')})
        status.copies[entry['rel_md']] = {
            'db_id': str(entry.get('db_id') or ''), 'probe': probe, 'deviations': found,
            'checked_at': _stamp(_parse_stamp(entry.get('checked_at') or document['checked_at']))}
    return status


__all__: List[str] = [
    'ShareError', 'SharePlan', 'Probe', 'Deviation', 'CopyStatus', 'plan_copy', 'apply_plan', 'commit_paths',
    'probe_dataset', 'deviations', 'copy_status', 'copied_datasets', 'access_problem', 'access_openness',
    'classify_error', 'OWNER_TERMS', 'COMPARED_TERMS', 'PRESENTATION_FIELDS',
    'StatusFileError', 'HostStatus', 'status_file_path', 'status_document', 'write_status_file', 'read_status_file',
    'STATUS_MAX_AGE',
]

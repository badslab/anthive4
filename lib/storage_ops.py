"""Moving and deleting a collection's objects between named buckets (doc/DESIGN_multi_bucket.md, phase 2).

Three operations, each a plan (reads only) followed by an apply step, used by ``ant storage move``,
``drop-old`` and ``drop-collection``:

* :func:`plan_move` / :func:`apply_move`: copy every object of a collection from its bucket to another bucket of
  this site (server side, or streamed when the key pairs differ), verify size and sha256 of each copy, then change
  the ``bucket:`` line of the collection's ``index.md`` (a verified one-line edit) and commit it by path. The old
  copy stays; ``<state_dir>/storage_moves.json`` records where it is (``from``, ``to``, ``date``). A rerun skips
  objects already copied, so an interrupted move resumes.
* :func:`plan_drop_old` / :func:`apply_drop_old`: delete the old copy a move left, after every object is found in
  the new bucket with the same size and sha256, then clear the record.
* :func:`plan_drop_collection` / :func:`apply_drop_collection`: delete every key below ``<prefix><Group>/`` in
  one bucket of this site (the only way a collection's data are ever deleted).

Every write and delete goes through ``lib/s3_gate.py`` with ``explicit_collections`` naming the collection and
the bucket the command works on. Applied operations append a JSON line to ``<state_dir>/storage_audit.jsonl``
(time, action, collection, buckets, counts, the ``--approved-by`` name, the OS user).

Input: a :class:`storage.Storage`, a boto3-like client (normally ``storage.router``), the config and the state
folder. Output: plans and result dicts; :class:`OperationRefused` for everything the commands refuse.
"""
from __future__ import annotations

import difflib
import getpass
import hashlib
import json
import os
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import s3_gate
import storage

MOVES_FILE = 'storage_moves.json'
AUDIT_FILE = 'storage_audit.jsonl'
READ_BYTES = 8 * 1024 * 1024


class OperationRefused(storage.StorageError):
    """A move or delete the rules do not allow; ``code`` names the rule (``read_only_bucket``, ``copied_dataset``,
    ``readers_depend`` ...)."""


# ── state, audit, git ──────────────────────────────────────────────────────────


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def load_moves(state_dir: Path) -> Dict[str, Dict[str, str]]:
    """The old copies moves left: ``{collection: {from, to, date}}`` (empty when none)."""
    path = Path(state_dir) / MOVES_FILE
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        raise OperationRefused(f'{path} is not valid JSON ({exc}); fix or remove it', code='bad_state') from None
    return data if isinstance(data, dict) else {}


def save_moves(state_dir: Path, moves: Dict[str, Dict[str, str]]) -> None:
    """Write the move records (an atomic, durable write)."""
    from durable_io import durable_write_text  # noqa: PLC0415

    Path(state_dir).mkdir(parents=True, exist_ok=True)
    durable_write_text(Path(state_dir) / MOVES_FILE, json.dumps(moves, indent=2, sort_keys=True) + '\n')


def audit(state_dir: Path, action: str, **fields: Any) -> Dict[str, Any]:
    """Append one JSON line to the audit file and return it."""
    record = {'time': _now(), 'action': action, 'os_user': _os_user(), **fields}
    Path(state_dir).mkdir(parents=True, exist_ok=True)
    with (Path(state_dir) / AUDIT_FILE).open('a', encoding='utf-8') as handle:
        handle.write(json.dumps(record, sort_keys=True) + '\n')
    return record


HOST_USER_ENV = 'ANTHIVE_HOST_USER'


def _os_user() -> str:
    """Who ran the tool: the host user ``ant-stack ingest`` passes in ``ANTHIVE_HOST_USER`` (a container's uid has
    no passwd entry), else the login name, else ``uid <n>``. A name only, never a secret."""
    host_user = os.environ.get(HOST_USER_ENV, '').strip()
    if host_user:
        return host_user
    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001 - no passwd entry in a container
        return f'uid {os.getuid()}'


def git_commit(store: Path, paths: List[Path], message: str) -> Optional[str]:
    """One commit of ``paths`` in the store repo (by explicit path). Returns an error text, or None."""
    if not (Path(store) / '.git').exists():
        return f'{store} is not a git checkout; the files are changed but not committed'
    rel = [str(path.relative_to(store)) for path in paths]
    for command in (['git', '-C', str(store), 'add', '--', *rel],
                    ['git', '-C', str(store), 'commit', '-m', message, '--', *rel]):
        done = subprocess.run(command, capture_output=True, text=True)
        if done.returncode != 0:
            return f"{' '.join(command[:4])} failed: {(done.stderr or done.stdout).strip()[:300]}"
    return None


# ── objects ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class RemoteObject:
    """One object of a collection: its key in the bucket and its size."""

    key: str
    size: int


def _group_problem(group: str) -> Optional[str]:
    if not group or '/' in group or group in ('.', '..') or group.startswith(('_', '.')):
        return f'{group!r} is no collection name (a top-level folder of the store, not starting with "_" or ".")'
    return None


def list_collection(client: Any, site_storage: storage.Storage, bucket: storage.Bucket,
                    group: str) -> List[RemoteObject]:
    """Every key below ``<bucket prefix><group>/`` that lies in ``bucket`` (a key that belongs to another named
    bucket nested below it is not listed)."""
    prefix = bucket.key(group + '/')
    found: List[RemoteObject] = []
    for page in client.get_paginator('list_objects_v2').paginate(Bucket=bucket.bucket, Prefix=prefix):
        for entry in page.get('Contents') or []:
            owner = site_storage.resolve_key(bucket.bucket, entry['Key'])
            if owner is not None and owner.name == bucket.name:
                found.append(RemoteObject(str(entry['Key']), int(entry.get('Size') or 0)))
    return sorted(found, key=lambda item: item.key)


def _head(client: Any, bucket: storage.Bucket, key: str) -> Optional[Dict[str, Any]]:
    try:
        return client.head_object(Bucket=bucket.bucket, Key=key)
    except Exception as exc:  # noqa: BLE001
        if storage._absent(exc):
            return None
        raise


def _metadata_sha(head: Dict[str, Any]) -> str:
    return str({str(name).lower(): value for name, value in (head.get('Metadata') or {}).items()}.get('sha256') or '')


def object_sha256(client: Any, bucket: storage.Bucket, key: str, head: Dict[str, Any]) -> str:
    """The object's ``x-amz-meta-sha256``, else the sha256 of its bytes (streamed)."""
    declared = _metadata_sha(head)
    if declared:
        return declared
    digest = hashlib.sha256()
    body = client.get_object(Bucket=bucket.bucket, Key=key)['Body']
    while True:
        chunk = body.read(READ_BYTES)
        if not chunk:
            return digest.hexdigest()
        digest.update(chunk)


def collection_datasets(store: Path, group: str) -> List[Path]:
    """The dataset ``.md`` files of a collection (not ``index.md``, not documents, inactive ones included)."""
    from h5adstore import is_dataset_md_rel  # noqa: PLC0415

    folder = Path(store) / group
    return [path for path in sorted(folder.rglob('*.md'))
            if path.name != 'index.md' and is_dataset_md_rel(path.relative_to(store))]


def readers_of(store: Path, group: str) -> Dict[str, List[str]]:
    """``{dataset .md name: sites}`` for the datasets of a collection whose ``share_with`` is not empty."""
    readers: Dict[str, List[str]] = {}
    for md_path in collection_datasets(store, group):
        sites = storage.share_with_of(md_path)
        if sites:
            readers[md_path.name] = sites
    return readers


def reader_text(readers: Dict[str, List[str]]) -> str:
    sites = sorted({site for names in readers.values() for site in names})
    return (f'{len(readers)} dataset(s) are shared with {", ".join(sites)}; those sites read the data from the '
            f'bucket it is in now')


def _usable_bucket(client: Any, site_storage: storage.Storage, name: str, what: str) -> storage.Bucket:
    """The bucket ``name`` when it is rw here and its marker names this site; else :class:`OperationRefused`."""
    try:
        bucket = site_storage.bucket(name)
    except storage.StorageError as exc:
        raise OperationRefused(str(exc), code='bucket_not_configured') from None
    if not bucket.writable:
        raise OperationRefused(f'bucket {name!r} has mode ro on this site; {what} needs mode rw',
                               code='read_only_bucket')
    verdict = storage.marker_verdict(storage.read_marker(client, bucket), bucket, site_storage.site)
    if verdict.code != 'ok':
        raise OperationRefused(f'{verdict.message}; {what} needs a marker that names this site '
                               f'(`ant storage init-bucket {name}`)', code=f'marker_{verdict.code}')
    return bucket


def _collection_dir(site_storage: storage.Storage, group: str) -> Path:
    problem = _group_problem(group)
    if problem:
        raise OperationRefused(problem, code='bad_collection')
    folder = (site_storage.store or Path('.')) / group
    if not (folder / 'index.md').is_file():
        raise OperationRefused(f'{folder} has no index.md: no such collection in this store', code='no_collection')
    return folder


def _gate(client: Any, bucket: storage.Bucket, cfg: Optional[Dict[str, Any]], site_storage: storage.Storage,
          group: str) -> s3_gate.S3Gate:
    return s3_gate.S3Gate.for_config(client, bucket.bucket, cfg, store=site_storage.store,
                                     explicit_collections={group: bucket.name})


def _refusal(exc: s3_gate.GateRefused) -> OperationRefused:
    return OperationRefused(str(exc), code=f'gate_{exc.reason_code}')


# ── move ───────────────────────────────────────────────────────────────────────


@dataclass
class MoveItem:
    """One object of a move: ``copy`` (absent in the target), ``skip`` (already there with the same size and
    sha256) or ``conflict`` (there, but different)."""

    key: str
    target_key: str
    size: int
    action: str


@dataclass
class MovePlan:
    """What ``ant storage move`` would do. ``done`` means the collection is in the target bucket already."""

    group: str
    source: str
    target: str
    items: List[MoveItem] = field(default_factory=list)
    readers: Dict[str, List[str]] = field(default_factory=dict)
    done: bool = False

    def count(self, action: str) -> int:
        return sum(item.action == action for item in self.items)

    @property
    def copy_bytes(self) -> int:
        return sum(item.size for item in self.items if item.action == 'copy')


def plan_move(site_storage: storage.Storage, client: Any, group: str, target_name: str,
              state_dir: Path) -> MovePlan:
    """Plan the move of collection ``group`` to bucket ``target_name``. Reads only.

    Raises:
        OperationRefused: no such collection, target not rw or its marker not naming this site, a copied dataset
            (``source:``) in the collection, an old copy from an earlier move still recorded, or nothing in the
            source bucket. Readers in ``share_with`` are listed in ``plan.readers``; :func:`apply_move` needs
            ``force`` for them.
    """
    _collection_dir(site_storage, group)
    source_name = site_storage.bucket_of(group)
    if source_name == target_name:
        return MovePlan(group, source_name, target_name, done=True)
    pending = load_moves(state_dir).get(group)
    if pending and (pending.get('from'), pending.get('to')) != (source_name, target_name):
        raise OperationRefused(f'{group} still has an old copy from an earlier move; run `ant storage drop-old '
                               f'{group}` first', code='old_copy_pending')
    if source_name not in site_storage.buckets:
        raise OperationRefused(f'collection {group!r} is in bucket {source_name!r}, which this site does not '
                               f'configure', code='bucket_not_configured')
    target = _usable_bucket(client, site_storage, target_name, 'a move target')
    for md_path in collection_datasets(site_storage.store, group):
        if storage.is_copy(md_path):
            raise OperationRefused(f'{md_path.name} is a copied dataset (source:); its data are the owner\'s and '
                                   f'cannot be moved from here', code='copied_dataset')
    plan = MovePlan(group, source_name, target_name, readers=readers_of(site_storage.store, group))
    source = site_storage.bucket(source_name)
    objects = list_collection(client, site_storage, source, group)
    if not objects:
        raise OperationRefused(f'no object of {group} in bucket {source_name!r} (s3://{source.bucket}/'
                               f'{source.key(group + "/")}); nothing to move', code='source_empty')
    for item in objects:
        target_key = target.key(item.key[len(source.prefix):])
        head = _head(client, target, target_key)
        action = 'copy'
        if head is not None:
            source_head = client.head_object(Bucket=source.bucket, Key=item.key)
            same = (int(head.get('ContentLength') or -1) == item.size
                    and object_sha256(client, target, target_key, head)
                    == object_sha256(client, source, item.key, source_head))
            action = 'skip' if same else 'conflict'
        plan.items.append(MoveItem(item.key, target_key, item.size, action))
    return plan


def set_collection_bucket(store: Path, group: str, name: str) -> Path:
    """Set ``bucket: <name>`` in ``<store>/<group>/index.md``: a verified minimal edit (``lib/md_edit.py``), at
    most one line changed or added, the new value read back. Returns the file."""
    import md_edit  # noqa: PLC0415
    from metadata import atomic_write_text  # noqa: PLC0415

    index = Path(store) / group / 'index.md'
    before = index.read_text(encoding='utf-8')
    after = md_edit.apply_edits(before, [md_edit.set_top(storage.BUCKET_FIELD, name)])
    changed = [line for line in difflib.ndiff(before.splitlines(), after.splitlines()) if line[:1] in '+-']
    if len(changed) > 2:
        raise OperationRefused(f'{index}: the edit would change {len(changed)} lines, not one; not written',
                               code='edit_not_minimal')
    atomic_write_text(index, after)
    if storage.declared_bucket(index.parent) != name:
        atomic_write_text(index, before)
        raise OperationRefused(f'{index}: bucket: {name} does not read back; the file is restored',
                               code='edit_not_verified')
    return index


def apply_move(plan: MovePlan, site_storage: storage.Storage, client: Any, cfg: Optional[Dict[str, Any]],
               state_dir: Path, approved_by: str = '', commit: bool = True, force: bool = False,
               overwrite_differing: bool = False) -> Dict[str, Any]:
    """Carry out a :class:`MovePlan`: copy, verify, record the old copy, change ``bucket:``, commit.

    Returns ``{copied, skipped, bytes, committed (error text or None)}``. A plan with conflicts is refused
    unless ``overwrite_differing``. Raises :class:`OperationRefused`; objects copied before a failure stay, a
    rerun skips them.
    """
    if plan.done:
        return {'copied': 0, 'skipped': 0, 'bytes': 0, 'committed': None}
    conflicts = [item.target_key for item in plan.items if item.action == 'conflict']
    if plan.readers and not force:
        raise OperationRefused(f'{reader_text(plan.readers)}; moving does not break them, they keep reading the '
                               f'old copy until drop-old, and follow by adding the new bucket (mode: ro) and '
                               f'running `ant share copy --update`. Use --force to go on', code='readers_depend')
    if conflicts and not overwrite_differing:
        raise OperationRefused(f'{len(conflicts)} object(s) exist in bucket {plan.target!r} with other content '
                               f'(first: {conflicts[0]}); use --overwrite-differing to replace them',
                               code='target_differs')
    source, target = site_storage.bucket(plan.source), site_storage.bucket(plan.target)
    gate = _gate(client, target, cfg, site_storage, plan.group)
    copied = 0
    try:
        for item in plan.items:
            if item.action == 'skip':
                continue
            gate.check_write(item.target_key)
            _copy_verified(client, source, target, item)
            copied += 1
    except s3_gate.GateRefused as exc:
        raise _refusal(exc) from None
    moves = load_moves(state_dir)
    moves[plan.group] = {'from': plan.source, 'to': plan.target, 'date': _now()}
    save_moves(state_dir, moves)
    index = set_collection_bucket(site_storage.store, plan.group, plan.target)
    problem = git_commit(site_storage.store, [index],
                         f'Move collection {plan.group} to bucket {plan.target}') if commit else None
    audit(state_dir, 'move', collection=plan.group, source=plan.source, target=plan.target, copied=copied,
          skipped=plan.count('skip'), bytes=plan.copy_bytes, approved_by=approved_by, forced=bool(force))
    return {'copied': copied, 'skipped': plan.count('skip'), 'bytes': plan.copy_bytes, 'committed': problem}


def _copy_verified(client: Any, source: storage.Bucket, target: storage.Bucket, item: MoveItem) -> None:
    head = client.head_object(Bucket=source.bucket, Key=item.key)
    sha = object_sha256(client, source, item.key, head)
    metadata = {str(name).lower(): value for name, value in (head.get('Metadata') or {}).items()}
    metadata['sha256'] = sha
    extra: Dict[str, Any] = {'Metadata': metadata, 'MetadataDirective': 'REPLACE'}
    if head.get('ContentType'):
        extra['ContentType'] = head['ContentType']
    client.copy({'Bucket': source.bucket, 'Key': item.key}, target.bucket, item.target_key, ExtraArgs=extra)
    copy_head = client.head_object(Bucket=target.bucket, Key=item.target_key)
    if int(copy_head.get('ContentLength') or -1) != item.size or _metadata_sha(copy_head) != sha:
        raise OperationRefused(f'{item.target_key}: the copy has another size or sha256 than {item.key}',
                               code='copy_not_verified')


# ── drop-old ───────────────────────────────────────────────────────────────────


@dataclass
class DropOldPlan:
    """What ``ant storage drop-old`` would delete. ``problems`` lists objects of the old copy that the new
    bucket does not hold identically; with any, nothing may be deleted."""

    group: str
    old: str
    new: str
    keys: List[RemoteObject] = field(default_factory=list)
    problems: List[str] = field(default_factory=list)
    readers: Dict[str, List[str]] = field(default_factory=dict)


def plan_drop_old(site_storage: storage.Storage, client: Any, group: str, approved_by: str,
                  state_dir: Path) -> DropOldPlan:
    """Plan the removal of the old copy a move of ``group`` left. Reads only.

    Raises:
        OperationRefused: no ``--approved-by`` name, no recorded old copy, the collection no longer in the bucket
            the move went to, or the old bucket not rw with a marker naming this site. Readers in ``share_with``
            are listed in ``plan.readers``; :func:`apply_drop_old` needs ``force`` for them.
    """
    if not approved_by.strip():
        raise OperationRefused('--approved-by needs the name of the person who approved the deletion',
                               code='no_approver')
    _collection_dir(site_storage, group)
    record = load_moves(state_dir).get(group)
    if not record:
        raise OperationRefused(f'no old copy of {group} is recorded (storage_moves.json): nothing to drop',
                               code='no_old_copy')
    current = site_storage.bucket_of(group)
    if current != record.get('to'):
        raise OperationRefused(f'{group} is in bucket {current!r} now, not in {record.get("to")!r}, where the '
                               f'move put it; check index.md before dropping anything', code='record_stale')
    old = _usable_bucket(client, site_storage, str(record.get('from')), 'dropping the old copy')
    new = site_storage.bucket(current)
    plan = DropOldPlan(group, old.name, new.name, readers=readers_of(site_storage.store, group))
    plan.keys = list_collection(client, site_storage, old, group)
    for item in plan.keys:
        new_key = new.key(item.key[len(old.prefix):])
        new_head = _head(client, new, new_key)
        if new_head is None:
            plan.problems.append(f'{new_key} is missing in bucket {new.name!r}')
            continue
        old_head = client.head_object(Bucket=old.bucket, Key=item.key)
        if int(new_head.get('ContentLength') or -1) != item.size:
            plan.problems.append(f'{new_key} has another size than {item.key}')
        elif object_sha256(client, new, new_key, new_head) != object_sha256(client, old, item.key, old_head):
            plan.problems.append(f'{new_key} has another sha256 than {item.key}')
    return plan


def apply_drop_old(plan: DropOldPlan, site_storage: storage.Storage, client: Any, cfg: Optional[Dict[str, Any]],
                   state_dir: Path, approved_by: str, force: bool = False) -> Dict[str, Any]:
    """Delete the old copy through the gate and clear the move record. Returns ``{deleted, errors}``."""
    if plan.readers and not force:
        raise OperationRefused(f'{reader_text(plan.readers)}; dropping the old copy breaks them until they follow '
                               f'with `ant share copy --update`. Use --force to go on', code='readers_depend')
    if plan.problems:
        raise OperationRefused(f'{len(plan.problems)} object(s) are not identical in the new bucket '
                               f'(first: {plan.problems[0]}); nothing deleted', code='not_verified')
    old = site_storage.bucket(plan.old)
    gate = _gate(client, old, cfg, site_storage, plan.group)
    try:
        deleted, errors = gate.delete_objects([item.key for item in plan.keys])
    except s3_gate.GateRefused as exc:
        raise _refusal(exc) from None
    if not errors and not list_collection(client, site_storage, old, plan.group):
        moves = load_moves(state_dir)
        moves.pop(plan.group, None)
        save_moves(state_dir, moves)
    audit(state_dir, 'drop-old', collection=plan.group, bucket=plan.old, new_bucket=plan.new, deleted=deleted,
          errors=len(errors), bytes=sum(item.size for item in plan.keys), approved_by=approved_by,
          forced=bool(force))
    return {'deleted': deleted, 'errors': errors}


# ── drop-collection ────────────────────────────────────────────────────────────


@dataclass
class DropCollectionPlan:
    """What ``ant storage drop-collection`` would delete."""

    group: str
    bucket: str
    keys: List[RemoteObject] = field(default_factory=list)

    @property
    def total_bytes(self) -> int:
        return sum(item.size for item in self.keys)


def _store_documents(store: Path, group: str) -> str:
    """What still keeps ``group`` in the store checkout: ``index.md`` and the number of dataset ``.md`` files,
    or '' when neither exists. Git-ignored data files left in the folder after ``git rm`` do not count."""
    folder = store / group
    if not folder.is_dir():
        return ''
    index = 'index.md' if (folder / 'index.md').is_file() else ''
    datasets = [path for path in folder.rglob('*.md')
                if path.name not in ('index.md', 'README.md')
                and not any(part.startswith('_') or part == 'static' for part in path.relative_to(folder).parts)]
    parts = ([index] if index else []) + ([f'{len(datasets)} dataset .md file(s)'] if datasets else [])
    return ', '.join(parts)


def plan_drop_collection(site_storage: storage.Storage, client: Any, group: str, bucket_name: str,
                         approved_by: str) -> DropCollectionPlan:
    """Plan the deletion of every key of ``group`` in bucket ``bucket_name``. Reads only.

    Raises:
        OperationRefused: no ``--approved-by`` name, a bad collection name, the bucket not rw with a marker naming
            this site, or the collection still in the store (an ``index.md`` or a dataset ``.md``) with ``bucket:``
            naming this bucket (git rm and commit them first; one whose ``bucket:`` names another bucket means
            this is a leftover copy). Data files left in the folder after ``git rm`` do not keep a collection.
    """
    if not approved_by.strip():
        raise OperationRefused('--approved-by needs the name of the person who approved the deletion',
                               code='no_approver')
    problem = _group_problem(group)
    if problem:
        raise OperationRefused(problem, code='bad_collection')
    bucket = _usable_bucket(client, site_storage, bucket_name, 'deleting a collection')
    found = _store_documents(site_storage.store or Path('.'), group)
    if found and site_storage.bucket_of(group) == bucket.name:
        raise OperationRefused(f'collection {group} is still in the store ({found}) and its bucket is '
                               f'{bucket.name!r}; remove its .md files from the repository first (git rm, commit), '
                               f'then delete its data', code='collection_in_store')
    return DropCollectionPlan(group, bucket.name, list_collection(client, site_storage, bucket, group))


def apply_drop_collection(plan: DropCollectionPlan, site_storage: storage.Storage, client: Any,
                          cfg: Optional[Dict[str, Any]], state_dir: Path, approved_by: str) -> Dict[str, Any]:
    """Delete the planned keys through the gate, audit the deletion. Returns ``{deleted, errors}``."""
    bucket = site_storage.bucket(plan.bucket)
    gate = _gate(client, bucket, cfg, site_storage, plan.group)
    try:
        deleted, errors = gate.delete_objects([item.key for item in plan.keys])
    except s3_gate.GateRefused as exc:
        raise _refusal(exc) from None
    moves = load_moves(state_dir)
    if moves.get(plan.group, {}).get('from') == plan.bucket and not errors:
        moves.pop(plan.group)
        save_moves(state_dir, moves)
    audit(state_dir, 'drop-collection', collection=plan.group, bucket=plan.bucket, deleted=deleted,
          errors=len(errors), bytes=plan.total_bytes, approved_by=approved_by)
    return {'deleted': deleted, 'errors': errors}

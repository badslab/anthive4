"""Datasets stored once under ``_shared/`` and used by several sites (doc/DESIGN_shared_bucket.md).

Layout. One immutable folder per published version of a dataset::

    _shared/<rel_dir>/<basename>@<sha12>-<digest8>/
        <basename>.h5ad
        <basename>.duckdb
        <basename>.layer.<layer>.by_gene.parquet / .by_cell.parquet
        <basename>.scores.parquet, <basename>.de.parquet      (when the dataset has them)
        _manifest.json                                        (written last: the folder is complete)

``rel_dir`` is the dataset's folder in the store (``Sun2026``), ``sha12`` the first 12 hex digits of the h5ad's
sha256 (the ``sha256`` of the ``.md``) and ``digest8`` the first 8 hex digits of the sha256 over the folder's
file list with their sha256s. The name is derived from the content, so two sites that publish the same files
write the same bytes to the same keys, and a changed file (new scores, a new duckdb) can never land in an
existing folder. The ``.duckdb`` and its parquet sidecars keep their stem and sit together, as ant-serve's
S3 reads (``ATTACH s3://.../<stem>.duckdb``, sidecars next to it) need.

Pointer. A site's dataset ``.md`` names its folder in ``shared_folder: _shared/<rel_dir>/<name>``. The pointer
is honoured (live) only while the ``.md``'s ``sha256`` starts with the folder's ``sha12``: a new h5ad version
makes the pointer stale by itself, and readers then use the site's own prefix again.

Copy-on-write. Writers change local files only (a hard-linked file first gets its own inode,
``durable_io.break_hard_link``). The first push of a changed file of a shared dataset (``ant sync push``, the
ingest pipeline, the h5ad merge, an obs-columns deposit) calls :func:`detach`: every file of the folder the
push does not replace is copied (server side) below the site's own prefix, verified, and the ``shared_folder``
key is removed from the site's ``.md``. Nothing is ever written into an existing ``_shared/`` folder.

References. Each site writes ``<prefix>_catalog/shared_refs.json`` (the folders its ``.md`` files name) with
its catalogue manifest; ``ant shared gc`` (lib/shared_gc.py) deletes only folders no registered site names.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import s3_gate
from checksum import sha256_file

SHARED_FIELD = 'shared_folder'
MANIFEST_NAME = '_manifest.json'
MANIFEST_FORMAT = 'anthive.shared_folder/1'
REFS_NAME = 'shared_refs.json'
REFS_FORMAT = 'anthive.shared_refs/1'
FOLDER_RE = re.compile(r'^(?P<basename>[^/@]+)@(?P<sha12>[0-9a-f]{12})-(?P<digest>[0-9a-f]{8})$')
LAYER_RE = re.compile(r'^\.layer\.[A-Za-z0-9_][A-Za-z0-9_.\-]*\.(?:by_gene|by_cell)\.parquet$')
#: per-dataset files that travel with a shared dataset (never the .md, .h5ad.mus, locks, WAL or sentinels)
PLAIN_SUFFIXES = ('.h5ad', '.duckdb', '.scores.parquet', '.de.parquet')
SINGLE_COPY_MAX = 5 * 1024 ** 3

Log = Callable[[str], None]


class SharedError(RuntimeError):
    """A shared-dataset operation cannot go on (nothing half-done is left in ``_shared/`` that is referenced)."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


# ── names and keys ──────────────────────────────────────────────────────────────


def is_bundle_name(name: str, basename: str) -> bool:
    """True for a file of the dataset ``basename`` that a shared folder holds."""
    if not name.startswith(basename + '.'):
        return False
    rest = name[len(basename):]
    return rest in PLAIN_SUFFIXES or bool(LAYER_RE.fullmatch(rest))


def bundle_files(directory: Path, basename: str) -> List[Path]:
    """The dataset's files in ``directory`` (sorted), regular files only."""
    if not directory.is_dir():
        return []
    return sorted(path for path in directory.iterdir()
                  if path.is_file() and is_bundle_name(path.name, basename))


def files_digest(files: Dict[str, Dict[str, Any]]) -> str:
    """sha256 over the canonical ``{name: sha256}`` list of a folder."""
    canonical = json.dumps({name: entry['sha256'] for name, entry in sorted(files.items())},
                           sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def _rel_dir_problem(rel_dir: str) -> Optional[str]:
    if not rel_dir:
        return 'a shared dataset lives in a group folder, not at the store root'
    problem = s3_gate.key_problem(rel_dir + '/x')
    if problem:
        return problem
    if any(part.startswith(('_', '.')) for part in rel_dir.split('/')):
        return 'a folder starting with "_" or "." is not a catalogue folder'
    return None


def folder_key(rel_dir: str, basename: str, h5ad_sha256: str, files: Dict[str, Dict[str, Any]]) -> str:
    """``_shared/<rel_dir>/<basename>@<sha12>-<digest8>`` (no trailing slash)."""
    problem = _rel_dir_problem(rel_dir)
    if problem:
        raise SharedError(f'{rel_dir!r}: {problem}')
    if '@' in basename or '/' in basename or not basename:
        raise SharedError(f'basename {basename!r} cannot name a shared folder')
    if not re.fullmatch(r'[0-9a-f]{64}', h5ad_sha256 or ''):
        raise SharedError(f'h5ad sha256 {h5ad_sha256!r} is not a sha256')
    return f'{s3_gate.SHARED_ROOT}{rel_dir}/{basename}@{h5ad_sha256[:12]}-{files_digest(files)[:8]}'


@dataclass(frozen=True)
class FolderName:
    """A parsed folder key."""

    key: str
    rel_dir: str
    basename: str
    sha12: str
    digest: str


def parse_folder_key(key: Any) -> FolderName:
    """Parse and check ``_shared/<rel_dir>/<basename>@<sha12>-<digest8>``; raises SharedError."""
    if not isinstance(key, str) or not key.startswith(s3_gate.SHARED_ROOT):
        raise SharedError(f'{key!r} is not below {s3_gate.SHARED_ROOT}')
    rest = key[len(s3_gate.SHARED_ROOT):].rstrip('/')
    rel_dir, _, name = rest.rpartition('/')
    problem = _rel_dir_problem(rel_dir) or s3_gate.key_problem(rest)
    if problem:
        raise SharedError(f'{key!r}: {problem}')
    if rel_dir.split('/', 1)[0] in ('_sites', '_gc'):
        raise SharedError(f'{key!r} is not a dataset folder')
    match = FOLDER_RE.fullmatch(name)
    if not match:
        raise SharedError(f'{key!r}: the last part must be <basename>@<12 hex>-<8 hex>')
    return FolderName(key=f'{s3_gate.SHARED_ROOT}{rest}', rel_dir=rel_dir, basename=match['basename'],
                      sha12=match['sha12'], digest=match['digest'])


@dataclass(frozen=True)
class Pointer:
    """The ``shared_folder`` of one ``.md``: ``state`` none, live, stale (another h5ad sha256) or invalid."""

    state: str
    folder: Optional[FolderName] = None
    reason: str = ''

    @property
    def live(self) -> bool:
        return self.state == 'live'


def pointer_of(meta: Dict[str, Any], md_path: Path, store_root: Optional[Path] = None) -> Pointer:
    """Read and check the ``shared_folder`` of a dataset ``.md`` (its parsed front matter ``meta``).

    Live only when the folder's basename is the ``.md``'s stem, its folder is the ``.md``'s folder in the
    store (when ``store_root`` is given) and the ``.md``'s ``sha256`` starts with the folder's sha12."""
    raw = meta.get(SHARED_FIELD)
    if raw in (None, ''):
        return Pointer('none')
    try:
        folder = parse_folder_key(str(raw).strip())
    except SharedError as exc:
        return Pointer('invalid', reason=str(exc))
    if folder.basename != md_path.stem:
        return Pointer('invalid', folder, f'{folder.key} holds {folder.basename!r}, not {md_path.stem!r}')
    if store_root is not None:
        try:
            rel_dir = md_path.parent.resolve().relative_to(Path(store_root).resolve()).as_posix()
        except ValueError:
            rel_dir = None
        if rel_dir is not None and rel_dir != folder.rel_dir:
            return Pointer('invalid', folder, f'{folder.key} belongs to {folder.rel_dir}/, the .md is in {rel_dir}/')
    sha = str(meta.get('sha256') or '')
    if not sha.startswith(folder.sha12):
        return Pointer('stale', folder, f'the .md sha256 {sha[:12] or "(none)"} is not the folder\'s {folder.sha12}')
    return Pointer('live', folder)


def read_pointer(md_path: Path, store_root: Optional[Path] = None) -> Pointer:
    """:func:`pointer_of` for a ``.md`` on disk (an unreadable ``.md`` has no pointer)."""
    from metadata import parse_md_file  # noqa: PLC0415
    try:
        meta, _ = parse_md_file(md_path)
    except Exception:  # noqa: BLE001
        return Pointer('none')
    return pointer_of(meta or {}, md_path, store_root)


def object_key(folder: str, name: str) -> str:
    return f'{folder.rstrip("/")}/{name}'


# ── the folder manifest ─────────────────────────────────────────────────────────


def _file_entry(path: Path) -> Dict[str, Any]:
    info = path.stat()
    return {'sha256': sha256_file(path), 'size': info.st_size, 'mtime': int(info.st_mtime)}


def read_manifest(s3: Any, bucket: str, folder: str) -> Dict[str, Any]:
    """GET and check a folder's ``_manifest.json``; raises SharedError when it is missing or does not fit."""
    name = parse_folder_key(folder)
    key = object_key(name.key, MANIFEST_NAME)
    try:
        raw = s3.get_object(Bucket=bucket, Key=key)['Body'].read()
        manifest = json.loads(raw.decode('utf-8'))
    except Exception as exc:  # noqa: BLE001
        raise SharedError(f'cannot read {key} ({exc}): the folder is missing or incomplete') from exc
    if not isinstance(manifest, dict) or manifest.get('format') != MANIFEST_FORMAT:
        raise SharedError(f'{key} is not an {MANIFEST_FORMAT} manifest')
    if manifest.get('folder') != name.key or manifest.get('basename') != name.basename:
        raise SharedError(f'{key} describes {manifest.get("folder")!r}, not this folder')
    files = manifest.get('files')
    if not isinstance(files, dict) or not files:
        raise SharedError(f'{key} lists no files')
    for file_name, entry in files.items():
        if not is_bundle_name(file_name, name.basename) or not isinstance(entry, dict) \
                or not re.fullmatch(r'[0-9a-f]{64}', str(entry.get('sha256') or '')):
            raise SharedError(f'{key}: bad entry {file_name!r}')
    if files_digest(files)[:8] != name.digest:
        raise SharedError(f'{key}: the file list does not give the folder digest {name.digest}')
    h5ad = files.get(name.basename + '.h5ad')
    if not h5ad or not str(h5ad['sha256']).startswith(name.sha12):
        raise SharedError(f'{key}: the h5ad is not the one the folder name says ({name.sha12})')
    return manifest


def verify_folder(s3: Any, bucket: str, folder: str, manifest: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """HEAD every file of the folder against its manifest (size and the sha256 metadata). Returns the manifest."""
    manifest = manifest if manifest is not None else read_manifest(s3, bucket, folder)
    for file_name, entry in sorted(manifest['files'].items()):
        key = object_key(folder, file_name)
        try:
            head = s3.head_object(Bucket=bucket, Key=key)
        except Exception as exc:  # noqa: BLE001
            raise SharedError(f'{key} is missing ({exc})') from exc
        if int(head.get('ContentLength', -1)) != int(entry['size']):
            raise SharedError(f'{key} has {head.get("ContentLength")} bytes, the manifest says {entry["size"]}')
        if str((head.get('Metadata') or {}).get('sha256') or '') != entry['sha256']:
            raise SharedError(f'{key} does not carry the sha256 the manifest records')
    return manifest


def local_file_matches(path: Path, entry: Dict[str, Any]) -> bool:
    """The local file is the manifest's file: same size, and the recorded mtime or (when that differs) the
    same sha256."""
    try:
        info = path.stat()
    except OSError:
        return False
    if info.st_size != int(entry['size']):
        return False
    if int(info.st_mtime) == int(entry.get('mtime') or -1):
        return True
    return sha256_file(path) == entry['sha256']


def local_changes(directory: Path, basename: str, manifest: Dict[str, Any]) -> Tuple[List[Path], List[str]]:
    """(local files that differ from the folder or are not in it, manifest names with no local file)."""
    files = manifest['files']
    changed: List[Path] = []
    for path in bundle_files(directory, basename):
        entry = files.get(path.name)
        if entry is None or not local_file_matches(path, entry):
            changed.append(path)
    missing = sorted(name for name in files if not (directory / name).exists())
    return changed, missing


# ── references and the registry ─────────────────────────────────────────────────


def build_refs(store_root: Path) -> Dict[str, List[str]]:
    """``{folder: [store-relative .md path, ...]}`` of every dataset ``.md`` (inactive ones too) that names
    a shared folder, live or stale (a stale or odd pointer still keeps its folder from the gc)."""
    from h5adstore import catalog_dataset_mds  # noqa: PLC0415
    from metadata import parse_md_file  # noqa: PLC0415

    refs: Dict[str, List[str]] = {}
    for _item, resolved, rel in catalog_dataset_mds(Path(store_root), include_inactive=True):
        try:
            meta, _ = parse_md_file(resolved)
        except Exception:  # noqa: BLE001
            continue
        raw = (meta or {}).get(SHARED_FIELD)
        if raw in (None, ''):
            continue
        try:
            folder = parse_folder_key(str(raw).strip()).key
        except SharedError:
            continue
        refs.setdefault(folder, []).append(rel.as_posix())
    return {folder: sorted(paths) for folder, paths in sorted(refs.items())}


def refs_key(prefix: str) -> str:
    """``<prefix>_catalog/shared_refs.json``."""
    return f'{s3_gate.normalise_prefix(prefix)}_catalog/{REFS_NAME}'


def write_refs(s3: Any, bucket: str, prefix: str, store_root: Path, site_id: str,
               extra: Iterable[str] = ()) -> Dict[str, Any]:
    """Write this site's reference list (own prefix; ``extra`` folders count as referenced, for an adopt or
    publish that is about to point a ``.md`` at them). Returns the body."""
    refs = build_refs(store_root)
    for folder in extra:
        refs.setdefault(parse_folder_key(folder).key, []).append('(pending)')
    body = {'format': REFS_FORMAT, 'site_id': site_id, 'updated_at': _now_iso(),
            'folders': {folder: sorted(set(paths)) for folder, paths in sorted(refs.items())}}
    s3.put_object(Bucket=bucket, Key=refs_key(prefix), Body=json.dumps(body, indent=2, sort_keys=True).encode('utf-8'),
                  ContentType='application/json', CacheControl='no-cache')
    return body


def read_refs(s3: Any, bucket: str, prefix: str) -> Dict[str, Any]:
    """A site's reference list; raises SharedError when missing or malformed."""
    key = refs_key(prefix)
    try:
        body = json.loads(s3.get_object(Bucket=bucket, Key=key)['Body'].read().decode('utf-8'))
    except Exception as exc:  # noqa: BLE001
        raise SharedError(f'cannot read {key} ({exc})') from exc
    if not isinstance(body, dict) or body.get('format') != REFS_FORMAT or not isinstance(body.get('folders'), dict):
        raise SharedError(f'{key} is not an {REFS_FORMAT} list')
    return body


def write_site_records(store_root: Path, s3: Any, bucket: str, cfg: Optional[Dict[str, Any]] = None,
                       extra: Iterable[str] = (), force: bool = False) -> Optional[Dict[str, Any]]:
    """Register this site (always: another site's delete gate learns this site's prefix only from the
    registry), then write its reference list when it takes part (``shared_bucket.enabled``), when its ``.md``
    files name a shared folder, or with ``force``. Returns the refs body, or None when no list was written.
    Raises :class:`s3_gate.GateRefused` when the site id is registered with another prefix."""
    import config as config_module  # noqa: PLC0415

    cfg = cfg if cfg is not None else config_module.get_config()
    extra = list(extra)
    identity = s3_gate.site_identity(cfg, bucket)
    s3_gate.register_site(s3, bucket, cfg)
    enabled = config_module.get_shared_bucket_settings(cfg)['enabled']
    if not (force or enabled or extra or build_refs(store_root)):
        return None
    return write_refs(s3, bucket, identity.catalog_prefix, store_root, identity.site_id, extra)


# ── publish ─────────────────────────────────────────────────────────────────────


@dataclass
class PublishResult:
    folder: str
    written: List[str] = field(default_factory=list)       # keys written below the folder
    reused: List[str] = field(default_factory=list)        # keys that were there with the same content
    removed_own: List[str] = field(default_factory=list)   # own-prefix keys removed through the gate
    kept_own: List[str] = field(default_factory=list)


def _verify_etag(s3: Any, bucket: str, key: str, path: Path, source_etag: str = '') -> None:
    """The object's ETag (computed by S3 from what it stored) matches the local file, or is the ETag of the
    copy source that was matched against the local file before the copy."""
    from s3_etag import etag_matches_file  # noqa: PLC0415
    etag = str(s3.head_object(Bucket=bucket, Key=key).get('ETag', '')).strip('"')
    if etag and source_etag and etag == source_etag:
        return
    if not etag or not etag_matches_file(etag, path):
        raise SharedError(f'{key} has ETag {etag or "(none)"}, which does not match {path.name}: not verified')


def _restamp_mus(mus_path: Path, bucket: str, key: str, endpoint: str, s3: Any) -> None:
    """Point a sidecar's ``s3_*`` block at the h5ad object now serving the dataset (only when it has one)."""
    from sidecar_merge import restamp_s3_block, write_sidecar_atomic  # noqa: PLC0415
    if not mus_path.is_file():
        return
    text = mus_path.read_text(encoding='utf-8')
    if 's3_key' not in text:
        return
    head = s3.head_object(Bucket=bucket, Key=key)
    url = f'https://{endpoint}/{bucket}/{key}' if endpoint else f's3://{bucket}/{key}'
    write_sidecar_atomic(mus_path, restamp_s3_block(text, bucket=bucket, key=key, url=url,
                                                    etag=str(head.get('ETag', '')).strip('"'),
                                                    uploaded_at=_now_iso()))


def _edit_md(md_path: Path, operations: Sequence[Dict[str, Any]]) -> None:
    from md_edit import apply_edits  # noqa: PLC0415
    from metadata import atomic_write_text  # noqa: PLC0415
    text = md_path.read_text(encoding='utf-8')
    atomic_write_text(md_path, apply_edits(text, list(operations)))


def publish(md_path: Path, store_root: Path, s3: Any, bucket: str, cfg: Optional[Dict[str, Any]] = None, *,
            remove_own: bool = True, dry_run: bool = False, log: Log = print) -> PublishResult:
    """Copy a site's dataset into an immutable ``_shared/`` folder, verify it, point the ``.md`` at it and
    (``remove_own``) remove the site's own copies of those files through the gate.

    The local files are the source of truth (their sha256 is computed here). A file whose own-prefix object
    matches it (ETag) is copied server side; any other is uploaded. Each written object is checked by HEAD
    (size, sha256 metadata) and ETag against the local file; the manifest is written last. The reference list
    names the folder before the ``.md`` does, and the own copies go only after the whole folder verified
    again. Raises SharedError when anything does not fit; a half-written folder has no manifest and no
    reference, so the gc removes it."""
    import config as config_module  # noqa: PLC0415
    from metadata import parse_md_file  # noqa: PLC0415

    cfg = cfg if cfg is not None else config_module.get_config()
    store_root = Path(store_root)
    md_path = Path(md_path)
    meta, _ = parse_md_file(md_path)
    meta = meta or {}
    current = pointer_of(meta, md_path, store_root)
    if current.live:
        raise SharedError(f'{md_path.name} already points at {current.folder.key}')
    basename = md_path.stem
    directory = md_path.parent
    rel_dir = directory.resolve().relative_to(store_root.resolve()).as_posix()
    sha = str(meta.get('sha256') or '')
    paths = bundle_files(directory, basename)
    names = {path.name for path in paths}
    if f'{basename}.h5ad' not in names or f'{basename}.duckdb' not in names:
        raise SharedError(f'{rel_dir}/{basename}: publish needs the local .h5ad and .duckdb (pull them first)')
    files = {path.name: _file_entry(path) for path in paths}
    if files[f'{basename}.h5ad']['sha256'] != sha:
        raise SharedError(f'{rel_dir}/{basename}.h5ad has sha256 {files[basename + ".h5ad"]["sha256"][:12]}, '
                          f'the .md says {sha[:12] or "(none)"}')
    folder = folder_key(rel_dir, basename, sha, files)
    result = PublishResult(folder=folder)
    identity = s3_gate.site_identity(cfg, bucket)
    own_prefix = identity.catalog_prefix
    log(f'publish {rel_dir}/{basename} -> {folder}/ ({len(files)} files)')
    if dry_run:
        for name in sorted(files):
            log(f'  would write {object_key(folder, name)}')
        return result
    gate = s3_gate.S3Gate.for_config(s3, bucket, cfg)
    for path in paths:
        entry = files[path.name]
        key = object_key(folder, path.name)
        own_key = f'{own_prefix}{rel_dir}/{path.name}'
        own_head = _head_or_none(s3, bucket, own_key)
        own_etag = str((own_head or {}).get('ETag', '')).strip('"')
        from s3_etag import etag_matches_file  # noqa: PLC0415
        source_etag = ''
        if own_head is not None and int(own_head.get('ContentLength', -1)) == entry['size'] \
                and own_etag and etag_matches_file(own_etag, path):
            source_etag = own_etag
            wrote = gate.copy_into_shared(own_key, key, entry['sha256'], entry['size'], own_etag,
                                          extra_metadata={'original-mtime': str(entry['mtime'])})
        else:
            wrote = gate.upload_shared(path, key, entry['sha256'], entry['size'],
                                       extra_metadata={'original-mtime': str(entry['mtime'])})
        _verify_etag(s3, bucket, key, path, source_etag)
        (result.written if wrote else result.reused).append(key)
    mus_path = directory / f'{basename}.h5ad.mus'
    index_md = directory / 'index.md'
    group_index = store_root / rel_dir.split('/', 1)[0] / 'index.md'
    manifest = {
        'format': MANIFEST_FORMAT, 'folder': folder, 'rel_dir': rel_dir, 'basename': basename,
        'h5ad_sha256': sha, 'files': files, 'published_by': identity.site_id, 'published_at': _now_iso(),
        'tool_version': s3_gate.tool_version(),
        'md_text': md_path.read_text(encoding='utf-8'),
        'mus_text': mus_path.read_text(encoding='utf-8') if mus_path.is_file() else None,
        'index_md_text': (index_md if index_md.is_file() else group_index).read_text(encoding='utf-8')
        if (index_md.is_file() or group_index.is_file()) else None,
    }
    raw = json.dumps(manifest, indent=2, sort_keys=True).encode('utf-8')
    manifest_key = object_key(folder, MANIFEST_NAME)
    existing = _head_or_none(s3, bucket, manifest_key)
    if existing is None:
        gate.put_shared(manifest_key, raw, hashlib.sha256(raw).hexdigest(), content_type='application/json')
        result.written.append(manifest_key)
    else:
        result.reused.append(manifest_key)   # same folder name = same files; another site published it first
    # the reference list names the folder before the .md does, so a gc never sees it unreferenced; the folder
    # is verified after that (a sweep that ran before the list was written would show here)
    write_site_records(store_root, s3, bucket, cfg, extra=[folder], force=True)
    verify_folder(s3, bucket, folder)
    _edit_md(md_path, [_set_top(SHARED_FIELD, folder)])
    # and again now that the .md names it: the list carries the .md path instead of the (pending) mark
    write_site_records(store_root, s3, bucket, cfg, force=True)
    endpoint = str((cfg.get('s3') or {}).get('endpoint') or '')
    _restamp_mus(mus_path, bucket, object_key(folder, f'{basename}.h5ad'), endpoint, s3)
    if remove_own:
        verify_folder(s3, bucket, folder)
        for name in sorted(files):
            own_key = f'{own_prefix}{rel_dir}/{name}'
            if _head_or_none(s3, bucket, own_key) is None:
                continue
            try:
                gate.delete_object(own_key)
                result.removed_own.append(own_key)
            except s3_gate.GateRefused as exc:
                log(f'  kept {own_key}: {exc.reason}')
                result.kept_own.append(own_key)
    log(f'  {len(result.written)} written, {len(result.reused)} already there, '
        f'{len(result.removed_own)} own copies removed')
    return result


def _set_top(key: str, value: Any) -> Dict[str, Any]:
    from md_edit import set_top  # noqa: PLC0415
    return set_top(key, value)


def _head_or_none(s3: Any, bucket: str, key: str) -> Optional[Dict[str, Any]]:
    try:
        return s3.head_object(Bucket=bucket, Key=key)
    except Exception:  # noqa: BLE001
        return None


# ── copy-on-write: detach before the first push of a changed file ───────────────


def detach(md_path: Path, store_root: Path, s3: Any, bucket: str, own_prefix: str, *,
           replacing: Iterable[str] = (), endpoint: str = '', dry_run: bool = False,
           log: Log = print) -> Optional[str]:
    """Make the site's own copy of a shared dataset before a push writes into its own prefix.

    No ``shared_folder`` in the ``.md``: nothing to do (returns None). A live pointer: every file of the folder
    that ``replacing`` (the file names the caller is about to push) does not name is copied server side to
    ``<own_prefix><rel_dir>/<name>`` (pinned to the shared object's ETag) and checked by HEAD, then the key is
    removed from the ``.md``. A stale or invalid pointer (the h5ad moved on): only the key is removed, nothing
    is copied (the old derived files belong to the old h5ad). Never writes below ``_shared/``. Returns the
    folder the dataset was detached from."""
    md_path = Path(md_path)
    pointer = read_pointer(md_path, store_root)
    if pointer.state == 'none':
        return None
    folder = pointer.folder.key if pointer.folder else '(unreadable)'
    replacing = set(replacing)
    rel_dir = md_path.parent.resolve().relative_to(Path(store_root).resolve()).as_posix()
    copied: List[str] = []
    if pointer.live:
        manifest = verify_folder(s3, bucket, folder)
        for name, entry in sorted(manifest['files'].items()):
            if name in replacing:
                continue
            source = object_key(folder, name)
            target = f'{s3_gate.normalise_prefix(own_prefix)}{rel_dir}/{name}'
            if target.startswith(s3_gate.SHARED_ROOT):
                raise SharedError(f'refusing to copy into {target}: the own prefix lies below _shared/')
            if dry_run:
                log(f'  would copy {source} -> {target}')
                continue
            head = s3.head_object(Bucket=bucket, Key=source)
            condition = f'"{str(head.get("ETag", "")).strip(chr(34))}"'
            copy_source = {'Bucket': bucket, 'Key': source}
            if int(entry['size']) <= SINGLE_COPY_MAX:
                s3.copy_object(Bucket=bucket, Key=target, CopySource=copy_source, MetadataDirective='COPY',
                               CopySourceIfMatch=condition)
            else:
                s3.copy(copy_source, bucket, target, ExtraArgs={'MetadataDirective': 'COPY',
                                                                'CopySourceIfMatch': condition})
            check = s3.head_object(Bucket=bucket, Key=target)
            if int(check.get('ContentLength', -1)) != int(entry['size']):
                raise SharedError(f'copy {target} has {check.get("ContentLength")} bytes, expected {entry["size"]}')
            copied.append(target)
    if dry_run:
        log(f'  would remove {SHARED_FIELD} from {md_path.name}')
        return folder
    from md_edit import delete_path  # noqa: PLC0415
    _edit_md(md_path, [delete_path([SHARED_FIELD])])
    h5ad_target = f'{s3_gate.normalise_prefix(own_prefix)}{rel_dir}/{md_path.stem}.h5ad'
    if pointer.live and _head_or_none(s3, bucket, h5ad_target) is not None:
        _restamp_mus(md_path.with_suffix('.h5ad.mus'), bucket, h5ad_target, endpoint, s3)
    log(f'{rel_dir}/{md_path.stem}: own copy made from {folder} ({len(copied)} files copied, '
        f'{SHARED_FIELD} removed from the .md)')
    return folder


def detach_for_push(md_path: Path, store_root: Path, s3: Any, bucket: str, own_prefix: str,
                    pushing: Iterable[Path], endpoint: str = '', log: Log = print) -> Optional[str]:
    """:func:`detach` for a pusher that is about to upload ``pushing`` (local paths) of this dataset."""
    return detach(md_path, store_root, s3, bucket, own_prefix, replacing={Path(path).name for path in pushing},
                  endpoint=endpoint, log=log)


# ── adopt ───────────────────────────────────────────────────────────────────────


@dataclass
class AdoptResult:
    folder: str
    md_path: Path
    linked: List[Path] = field(default_factory=list)
    copied: List[Path] = field(default_factory=list)
    downloaded: List[Path] = field(default_factory=list)
    missing: List[str] = field(default_factory=list)       # left for `ant sync pull`
    index_written: bool = False


def _link_or_copy(source: Path, target: Path) -> str:
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f'.{target.name}.adopt')
    temp.unlink(missing_ok=True)
    try:
        os.link(source, temp)
        how = 'linked'
    except OSError:
        shutil.copy2(source, temp)
        how = 'copied'
    os.replace(temp, target)
    return how


def adopt(folder: str, store_root: Path, s3: Any, bucket: str, cfg: Optional[Dict[str, Any]] = None, *,
          source_store: Optional[Path] = None, download: bool = False, dry_run: bool = False,
          log: Log = print) -> AdoptResult:
    """Make a published shared dataset part of this site's store.

    Writes the reference list (with the folder) first, then the data: a file that ``source_store`` (another
    site's store on this host) holds unchanged is hard-linked (copied across file systems), else downloaded
    from the folder with ``download``, else left for ``ant sync pull``. Then the group ``index.md`` when this
    store has no such group yet, the ``.h5ad.mus`` and last the ``.md`` (from the source store, else the
    copy in the manifest) with ``shared_folder`` set. Refuses a ``.md`` that already exists here unless it
    points at the same folder. The store is not committed."""
    from metadata import atomic_write_text  # noqa: PLC0415
    from md_edit import apply_edits  # noqa: PLC0415
    from durable_io import durable_write_text  # noqa: PLC0415

    name = parse_folder_key(folder)
    manifest = verify_folder(s3, bucket, name.key)
    store_root = Path(store_root)
    directory = store_root / name.rel_dir
    md_path = directory / f'{name.basename}.md'
    result = AdoptResult(folder=name.key, md_path=md_path)
    if md_path.exists():
        existing = read_pointer(md_path, store_root)
        if existing.live and existing.folder.key == name.key:
            log(f'{md_path} already points at {name.key}')
            return result
        raise SharedError(f'{md_path} exists here and does not point at {name.key}: refusing to replace it')
    source_dir = Path(source_store) / name.rel_dir if source_store else None
    source_md = source_dir / f'{name.basename}.md' if source_dir else None
    if source_md is not None and source_md.is_file():
        source_pointer = read_pointer(source_md, source_store)
        if not (source_pointer.live and source_pointer.folder.key == name.key):
            raise SharedError(f'{source_md} does not point at {name.key} (publish it there first)')
        md_text = source_md.read_text(encoding='utf-8')
    else:
        md_text = str(manifest.get('md_text') or '')
    if not md_text:
        raise SharedError(f'no .md text for {name.key}: give --from the store that published it')
    md_text = apply_edits(md_text, [_set_top(SHARED_FIELD, name.key)])
    if dry_run:
        log(f'would adopt {name.key} as {md_path}')
        return result
    if cfg is None:
        import config as config_module  # noqa: PLC0415
        cfg = config_module.get_config()
    write_site_records(store_root, s3, bucket, cfg, extra=[name.key], force=True)
    verify_folder(s3, bucket, name.key, manifest)      # still there now that this site's list names it
    directory.mkdir(parents=True, exist_ok=True)
    for file_name, entry in sorted(manifest['files'].items()):
        target = directory / file_name
        source = source_dir / file_name if source_dir else None
        if target.exists() and local_file_matches(target, entry):
            continue
        if source is not None and source.is_file() and local_file_matches(source, entry):
            how = _link_or_copy(source, target)
            (result.linked if how == 'linked' else result.copied).append(target)
        elif download:
            temp = target.with_name(f'.{target.name}.download')
            s3.download_file(bucket, object_key(name.key, file_name), str(temp))
            if sha256_file(temp) != entry['sha256']:
                temp.unlink(missing_ok=True)
                raise SharedError(f'{file_name} downloaded with another sha256 than the manifest records')
            os.utime(temp, (int(entry['mtime']), int(entry['mtime'])))
            os.replace(temp, target)
            result.downloaded.append(target)
        else:
            result.missing.append(file_name)
    group_dir = store_root / name.rel_dir.split('/', 1)[0]
    group_index = group_dir / 'index.md'
    if not group_index.exists():
        source_index = (Path(source_store) / name.rel_dir.split('/', 1)[0] / 'index.md') if source_store else None
        index_text = source_index.read_text(encoding='utf-8') if source_index is not None and source_index.is_file() \
            else manifest.get('index_md_text')
        if index_text:
            atomic_write_text(group_index, index_text)
            result.index_written = True
    mus_target = directory / f'{name.basename}.h5ad.mus'
    if not mus_target.exists():
        source_mus = source_dir / mus_target.name if source_dir else None
        mus_text = source_mus.read_text(encoding='utf-8') if source_mus is not None and source_mus.is_file() \
            else manifest.get('mus_text')
        if mus_text:
            durable_write_text(mus_target, mus_text)
    atomic_write_text(md_path, md_text)
    write_site_records(store_root, s3, bucket, cfg, force=True)   # the .md path instead of (pending)
    log(f'adopted {name.key} as {md_path.relative_to(store_root)}: {len(result.linked)} linked, '
        f'{len(result.copied)} copied, {len(result.downloaded)} downloaded, {len(result.missing)} left for '
        f'`ant sync pull`' + ('; group index.md written' if result.index_written else ''))
    return result


def find_folder_for(store_root: Path, db_id: str) -> Tuple[Path, Pointer]:
    """The ``.md`` of ``db_id`` (canonical, readable or path form) in a store and its pointer."""
    from h5adstore import find_h5ad  # noqa: PLC0415
    entry = find_h5ad(Path(store_root), db_id)
    if entry is None:
        raise SharedError(f'{db_id!r} is not a dataset of {store_root}')
    return entry.md_path, read_pointer(entry.md_path, store_root)


def referenced_folders(refs_bodies: Iterable[Dict[str, Any]]) -> Set[str]:
    """Every folder any of the reference lists names."""
    folders: Set[str] = set()
    for body in refs_bodies:
        folders.update(str(folder) for folder in (body.get('folders') or {}))
    return folders

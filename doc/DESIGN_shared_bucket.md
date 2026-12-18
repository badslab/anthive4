# Several sites on one bucket, sharing datasets safely

Status: built 2026-12-18 (unreleased). Operator guide: `doc/DEPLOY_CONTAINERS.md`, "Two sites, one bucket",
"Sharing a dataset between sites", "Cleaning up shared folders" and "Bucket versioning and lifecycle".

## Goal

Several Anthive sites on one host keep their data in one S3 bucket, each below its own `s3.prefix` (2.51.0).
Two things were decided:

1. One copy of a dataset in the bucket can serve several sites.
2. No site may purge, prune, delete or overwrite data another site uses.

Keeping the sites' credentials apart is not a goal. All sites hold key pairs that can write the whole bucket.

## What the second goal can and cannot mean

With shared write keys nothing on the server side stops a delete. The protection lives in Anthive's own code:
every delete any `lib/` or `bin/` tool makes passes one gate, and `tests/test_s3_gate.py` fails on a raw
`delete_object` or `delete_objects` call anywhere else. It does not protect against

- a person with the keys and the `aws` command,
- a site that runs a release from before the gate (2.51.0 and older), whose deletes do not know about
  `_shared/` or the registry. Upgrade every site on a bucket before the first `ant shared publish`.

Bucket versioning with a 30 day window for noncurrent versions is the safety net for both. The deployment
guide gives the commands and recommends it for every shared bucket.

## The delete gate (`lib/s3_gate.py`)

`S3Gate.check_delete(key)` refuses

- a malformed key (empty, absolute, an empty, `.` or `..` segment, control characters);
- a key below `_shared/`, unless the caller holds the gc capability, which only `lib/shared_gc.py` asks for
  (`tests/test_s3_gate.py` checks that);
- a key below the prefix of another registered site;
- a key outside the site's own roots: `s3.prefix`, the catalog prefix, the incoming prefix and its own deposit
  staging folder `<staging root><site_id>/`. A caller may add roots it knows are its own (an explicit
  `--catalog-prefix`, the prefix of the key it is purging); they never widen past `_shared/` or a foreign
  prefix, which are checked first.

A site with an empty prefix owns the bucket root. For it, every registered prefix and `_shared/` are foreign,
and it refuses every delete while it cannot read the registry: without the list it cannot tell another site's
key from its own. A prefixed site still deletes below its own prefix when the registry read fails, because no
other site may live inside its prefix (the deployment guide forbids nested prefixes; ant-stack cannot see the
other sites to check it), and it logs a warning. A nested prefix that is registered is still refused, since the
foreign prefixes are checked before the own roots.

The api container of a site with `s3.api_access: none` has no `s3.bucket` in its config. Its gate counts only
the deposit roots (incoming and its staging folder) as its own, never the bucket root. The same holds for the
ingestion bucket of a central watcher.

`GateRefused` is a `PermissionError` with `code = 'S3GateRefused'` and a botocore-style `response`, so the
callers' existing error-code helpers log it like an S3 error and go on. Batch deletes check every key before
the first call, so one refused key deletes nothing.

Call sites, all through `s3_gate.delete_object` / `delete_objects`:

| Where | What it deletes | Roots it adds |
| --- | --- | --- |
| `ingest_pipeline.delete_consumed` | consumed `__incoming/` objects (also the remote deposits copies) | the incoming prefix |
| `ingest_pipeline._delete_selftest_object` | the IfMatch self-test scratch key | the incoming prefix |
| `ingest_versions.purge` | `_versions/` keys of an archived version | the prefix of the key itself |
| `artefact_pipeline` (guarded incoming delete, DE sidecar push) | deposit copies and a replaced DE sidecar | the catalog prefixes |
| `dataset_deposit` (staging delete and sweep) | the site's own staging objects | the staging prefix |
| `library_sync` (remote move and delete) | library PDFs | the site prefix |
| `bin/ingest/ant-ingest` (`_bulk_delete`) | prune and consumed deletes | incoming and catalog prefixes; a refused key is reported as kept |
| `shared_data.publish` | the site's own copies after a verified publish | none |
| `shared_gc` | unused shared folders, a retired site's record | gc capability |

`abort_multipart_upload` (`dataset_deposit`, `s3_router.streamed_copy`) is not gated: it drops the parts of an
upload the same code started and removes no stored object. `ant-sync` and `ant_s3` make no deletes.

## The site registry

`_shared/_sites/<site_id>.json` holds `format` (`anthive.site/1`), `site_id`, `prefix`, `catalog_prefix`,
`last_seen` and `tool_version`. Every tool that writes the catalogue manifest (`catalog_manifest.write_manifest`,
so the watcher after each publication and `ant write-manifest`) also writes the record, through the gate, which
lets a site write only its own record and refuses a site id that is already registered with another prefix.
The gate reads the registry once per client and caches it for `shared_bucket.registry_cache_seconds`
(default 300); a failed read is not cached. A record with the site's own id or its own prefix is never foreign.

The site id is `datasets_deposit_site_id` (`site.name` or `datasets.site_id` in `site.yaml`), the same name
the deposit staging folder uses, so two sites on a bucket already need different ids.

## Shared datasets

### Key layout

```
_shared/<rel_dir>/<basename>@<sha12>-<digest8>/
    <basename>.h5ad
    <basename>.duckdb
    <basename>.layer.<layer>.by_gene.parquet / .by_cell.parquet
    <basename>.scores.parquet, <basename>.de.parquet       (when the dataset has them)
    _manifest.json                                         (written last)
```

- `rel_dir` is the dataset's folder in the store, so a folder listing reads like the store.
- `sha12` is the start of the h5ad's sha256, which is the `sha256` the `.md` records.
- `digest8` is the start of a sha256 over the canonical `{file name: sha256}` list of the folder.

Why this layout:

- **The duckdb and its sidecars keep their stem and sit together.** ant-serve ATTACHes
  `s3://.../<stem>.duckdb` and reads the parquet sidecars next to it. The pool's `allowed_directories` gets the
  folder of the duckdb key, so a shared folder works like a prefixed one.
- **The name is derived from the content.** Two sites that publish the same files write the same bytes to the
  same keys. A changed file (new scores, a new duckdb) gives another digest and so another folder. No object
  is ever written over, which is what makes "never overwrite" checkable: a write first HEADs the key, writes
  with `IfNoneMatch: '*'` where the store takes it, and verifies size and the `sha256` metadata by HEAD
  afterwards. When the key exists with the same sha256 the write is skipped, otherwise refused. The HEAD then
  write order has a race, but the only writer that could win it writes the same bytes.
  Hetzner Object Storage (fsn1, probed 2026-12-18) accepts `IfNoneMatch: '*'` on PutObject and CopyObject and
  then ignores it: the second write replaced the object without an error. `CopySourceIfMatch` does work (a
  wrong ETag gives 412). So on that store the protection is the HEAD before the write, the content-derived
  key and bucket versioning, not the conditional header; the code must never rely on a 412 from it.
- **The manifest goes last.** It lists every file with sha256, size and mtime, plus the `.md`, `.h5ad.mus` and
  group `index.md` texts at publication, so a site can adopt from the bucket alone. A folder without a valid
  manifest is incomplete; nothing points at it, and the gc removes it after the grace period.

### The `.md` field

`shared_folder: _shared/<rel_dir>/<basename>@<sha12>-<digest8>` in the dataset's `.md`. It is live only when

- the folder's basename is the `.md`'s stem,
- the folder's `rel_dir` is the `.md`'s folder in the store,
- the `.md`'s `sha256` starts with the folder's `sha12`.

Otherwise it is stale (another h5ad) or invalid, and every reader uses the site's own prefix. The sha check
makes a new h5ad version end the sharing by itself: the ingest pipeline bumps the `.md`'s sha256, the pointer
goes stale, and its next push drops the key. A field in the `.md` (rather than a list on S3) was chosen
because the `.md` already decides what a site serves, travels with the h5adstore git history, and is read by
every tool that walks the store.

### Who honours the pointer

- `ant sync` lists, pulls, HEADs and reports a live shared dataset from its folder (`_SHARED_READ_KEYS`,
  `_read_key`), and never uploads its unchanged files.
- ant-serve, for a dataset without a local duckdb, serves the duckdb from the folder, and its file listing and
  download links point there (`_dataset_s3_key`). A dataset with a local duckdb is served locally as before.
- The site's reference list names the folder (below).

### Copy-on-write

The brief asked that the first write make the site's own copy below its prefix and repoint the `.md`. That is
done at the first push, not at the local write, for these reasons:

- Most writers (ant-score, ant-annotate, the DE writers, AnnotationWriter) change local files only and hold no
  S3 keys in every context. Making them write S3 at once would add S3 to each of them.
- A local file is already the site's own once its hard link is broken (below), and a site with a local duckdb
  serves it locally, so between the write and the push the site serves its change and the other site serves
  the shared folder. Nothing is inconsistent in that window.
- Every write to S3 already passes one of four pushers, so the copy-on-write sits in four places.

`shared_data.detach(md, ..., replacing=<names about to be pushed>)` is called by `ant sync push`, the ingest
pipeline's catalog push, the h5ad merge and the obs-columns duckdb push. For a live pointer it copies every file
of the folder that the push does not replace to `<own prefix><rel_dir>/<name>` (server side, pinned to the
shared object's ETag, checked by HEAD), removes `shared_folder` from the `.md` and restamps the `.h5ad.mus`
s3 block. For a stale or invalid pointer it only removes the key. It never writes below `_shared/` and refuses
an own prefix that lies there. `ant sync push` skips a live dataset whose local files all match the manifest.

This changes one documented rule: `ant sync` used to never touch a `.md`; it now edits it in that one case, and
the edit must be committed like any other.

### The hard-link invariant

`adopt --from <store>` hard-links the files of another store on the same file system (a copy across file
systems). DuckDB writes a file in place, which would change both sites' duckdb. So every read-write duckdb open
now calls `durable_io.break_hard_link` first: when the file has more than one name it is copied next to itself
and renamed over the name, and the other names keep the old inode. AnnotationWriter, DEWriter and the h5ad
merge then ask ant-serve to release the dataset, because ant-serve still holds the old inode open.
`tests/test_shared_data.py` fails on a read-write `duckdb.connect` without the call (files the tool just made
are listed as exempt). Parquet sidecars and the h5ad were already written as new files and renamed.

### Publish and adopt (`ant shared publish`, `ant shared adopt`)

Publish takes the local files as the source of truth. It requires the local h5ad and duckdb and an h5ad whose
sha256 is the `.md`'s. A file whose own-prefix object matches it (ETag) is copied server side, any other is
uploaded; each written object is checked by size, sha256 metadata and ETag. The order is: data files, manifest,
folder verified, the site's reference list naming the folder, the folder verified again, the `.md` edit, and
last the removal of the own copies through the gate (unless `--keep-own-copy`). A failure before the `.md`
edit leaves the site as it was plus an unreferenced folder the gc will collect.

Adopt verifies the folder, refuses a `.md` that exists and points elsewhere, writes the reference list first,
verifies again, then links, copies or downloads (sha256 checked) the files, writes the group `index.md` when the
group is new, the `.h5ad.mus` and last the `.md`. Neither command commits the store.

## References and the gc

Each site writes `<prefix>_catalog/shared_refs.json` (`anthive.shared_refs/1`: `site_id`, `updated_at`,
`folders: {folder: [.md paths]}`) with its manifest. It lists every dataset `.md` with a `shared_folder`,
inactive ones and stale pointers included, so the gc keeps anything a site might still turn back to. A site
writes the list only when `shared_bucket.enabled` is on, when one of its `.md` files names a shared folder, or
for a publish or adopt, so a single site with no shared datasets writes nothing new.

`ant shared gc` (`lib/shared_gc.py`) is the only holder of the gc capability.

- Mark. A folder no list names gets a first-seen time in `_shared/_gc/pending.json`. A named folder loses its
  mark.
- Sweep. A folder marked at least `gc_grace_days` ago (default 30) is deleted, manifest first. The registry and
  every list are read again right before the deletes, and a folder named again is kept.
- Fail closed. Nothing is marked or swept when the registry cannot be read, when no site is registered, or
  when a registered site's list is missing, names another site, or is older than `refs_max_age_days`
  (default 7). A malformed pending file stops the gc until someone looks.
- Dry run by default; `--apply` writes the marks and deletes. Stray keys below `_shared/` outside a well-formed
  folder are reported and never deleted.
- `forget-site <id> --apply` removes a retired site's record so it stops blocking the gc. Its prefix is never
  touched, and once forgotten a root site no longer treats that prefix as foreign.

## Known limits

- **Unregistered sites are invisible to the gc.** A site with sharing off, or on an older release, that points
  at a shared folder can lose it after the grace period. Turn sharing on for every site on the bucket.
- **Read-only mirrors** (`sync_policy.role: slave`) write no manifest and so no list. A mirror whose h5adstore
  checkout lags the primary by more than the grace period can point at a folder the primary has left and the
  gc has removed. Keep mirrors' checkouts current or give the grace period room.
- **A narrow race** remains between the gc and a publish or adopt of an old, unused folder: the gc may have read
  the lists just before the other site wrote its list and delete just after the other site's second
  verification. It needs the folder to have been unused for the whole grace period and the two runs to meet
  within seconds. Versioning recovers it.
- **An S3-only site that publishes** loses its own copies right after the `.md` edit; until its api rescans it
  still points at the old keys. Rescan right after publishing.

## Not changed

No REST or MCP route changed. The shared download keys are internal to ant-serve, so pyvark, vark and the
skills need nothing.

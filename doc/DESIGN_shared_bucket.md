# Several sites on one bucket, sharing datasets safely

> **Superseded 2026-12-23 (2.55.0).** Mark decided to drop the multi-bucket setup: one site has one local h5adstore backed by its own single bucket (the `s3:` block, `ca_bundle` kept), files that live only in the bucket are still served through signed links, and each site has its own ingestion with its own ingest bucket and watcher. Named buckets (`storage:`), collection `bucket:` routing, read-only buckets of other sites, copies between sites (`source:`, `ant share`, `--include-copies`) and the `ant storage` move commands were removed; the `_anthive_bucket.json` marker stays as the guard against a watcher writing into the wrong site's bucket. The upgrade path is in `doc/DEPLOY_CONTAINERS.md`, "Upgrading to 2.55.0". The text below is kept as the record of what 2.52 to 2.54 did.

Status: released in 2.52.0 (2026-12-18). Operator guide: `doc/DEPLOY_CONTAINERS.md`, "Two sites, one bucket",
"Sharing a dataset between sites", "Cleaning up shared folders" and "Bucket versioning and lifecycle".
Retired 2026-12-19 with phase 0 of named buckets (`doc/DESIGN_multi_bucket.md`): the shared folders, the
registry `_shared/_sites/`, the reference lists and `ant shared` are gone from the code. Objects they left
in a bucket are not deleted by any tool. This file is kept as the record of the 2.52 design.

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
- a key below the prefix of another registered site. Every object in the registry that names a prefix counts,
  whatever its format version and whatever its site id: a record is foreign when its prefix is not this
  site's own. Ids play no part, because sites on one host default to the same id (the host name);
- a key outside the site's own roots: `s3.prefix`, the catalog prefix, the incoming prefix and its own deposit
  staging folder `<staging root><site_id>/`. A caller may add roots it knows are its own (an explicit
  `--catalog-prefix`, the pipeline's incoming and catalog prefixes). When the config names this bucket as its
  data bucket, such an extra root counts only below the config's own roots, so a prefixed site cannot make
  another prefix its own; a site at the bucket root may name any. Extra roots never widen past `_shared/` or a
  foreign prefix, which are checked first.

A site with an empty prefix owns the bucket root. For it, every registered prefix and `_shared/` are foreign,
and it refuses every delete while it cannot read the registry, and while any object in the registry names no
usable prefix: without the full list it cannot tell another site's key from its own. A prefixed site still
deletes below its own prefix in both cases, because no other site may live inside its prefix (the deployment
guide forbids nested prefixes; ant-stack cannot see the other sites to check it), and it logs a warning. When
two registered prefixes nest all the same, the longer one owns a key: the inner site may delete its own keys,
the outer site may not delete them. Only the config's prefixes count for that, never a caller's extra root.

A config without the data bucket (the api container of a site with `s3.api_access: none`, the ingestion bucket
of a central watcher, a pipeline configured by its caller) does not know the site's catalog prefix. Its gate
takes the caller's roots as they are; the foreign prefixes and `_shared/` are refused all the same.

Without a caller's roots, such a gate counts only the deposit roots (incoming and its staging folder) as its
own, never the bucket root.

The catalog prefix counts as the site's own only while no other registry object names it, or a folder above
it, as its `s3.prefix` (`own_prefixes`, `claimed_by_another_site`). A catalog prefix copied from another site's
config therefore never makes that site's keys deletable, and the site's registration fails on it (`ant
write-manifest` exits 1, `ant-stack check` fails `shared_catalog_prefix_taken`).

`check_write(key)` is the gate's rule for plain writes (uploads, puts, copy targets): it refuses a malformed key,
a key below `_shared/` and a key below another registered site's prefix (the longer prefix owns a key, as for
deletes). An unreadable registry does not stop a write; it is logged. The dataset pushers call it before every
upload: `ant sync push` (prints `[REFUSED]` and goes on), the ingest pipeline's catalog push and the h5ad merge.
Other writers (artefacts, library, deposits, manifests) build their keys from the site's own prefixes and do
not call it.

`GateRefused` is a `PermissionError` with `code = 'S3GateRefused'` and a botocore-style `response`, so the
callers' existing error-code helpers log it like an S3 error and go on. Batch deletes check every key before
the first call, so one refused key deletes nothing.

Call sites, all through `s3_gate.delete_object` / `delete_objects`:

| Where | What it deletes | Roots it adds |
| --- | --- | --- |
| `ingest_pipeline.delete_consumed` | consumed `__incoming/` objects (also the remote deposits copies) | the incoming prefix |
| `ingest_pipeline._delete_selftest_object` | the IfMatch self-test scratch key | the incoming prefix |
| `ingest_versions.purge` | `_versions/` keys of an archived version | the plan's catalog prefix (only below the site's roots) |
| `artefact_pipeline` (guarded incoming delete, DE sidecar push) | deposit copies and a replaced DE sidecar | the catalog prefixes |
| `dataset_deposit` (staging delete and sweep) | the site's own staging objects | the staging prefix |
| `library_sync` (remote move and delete) | library PDFs | the site prefix |
| `bin/ingest/ant-ingest` (`_bulk_delete`) | prune and consumed deletes, per batch of 1000; a failed batch is reported and the next one runs; the ledger keeps the entries whose keys were not deleted | incoming and catalog prefixes; a refused key is reported as kept |
| `shared_data.drop_own_copy` | the site's own copies of a published dataset (`ant shared drop-own-copy --apply`) | none |
| `shared_gc` | unused shared folders, a retired site's record | gc capability |

`abort_multipart_upload` (`dataset_deposit`, `s3_router.streamed_copy`) is not gated: it drops the parts of an
upload the same code started and removes no stored object. `ant-sync` and `ant_s3` make no deletes.

## The site registry

`_shared/_sites/<site_id>.json` holds `format` (`anthive.site/1`), `site_id`, `prefix`, `catalog_prefix`,
`last_seen` and `tool_version`. Every tool that writes the catalogue manifest (`catalog_manifest.write_manifest`,
so the watcher after each publication and `ant write-manifest`) also writes the record, on every site and
whether sharing is on or off: a site at the bucket root learns another site's prefix only from the registry.
The write goes through the gate, which lets a site write only its own record and refuses a site id that is
already registered with another prefix, or whose existing record names no usable prefix. That refusal is an
error: `ant write-manifest` exits 1 and `ant-stack check` reports `shared_site_id_taken`. Until it is fixed the
other sites' gates do not know this site's prefix.

The gate reads the registry once per client and caches it for `shared_bucket.registry_cache_seconds`
(default 300); a failed read is cached for at most 60 seconds, so a prefixed site does not LIST the registry on
every delete while it is unreadable. The registry is read leniently for prefixes (any JSON object with a string
`prefix`) and strictly for everything else; a record the strict reader rejects still counts as foreign by its
prefix, and one with no usable prefix is named in `RegistryView.unusable`.

The site id is `datasets_deposit_site_id` (`site.name` or `datasets.site_id` in `site.yaml`), the same name
the deposit staging folder uses, so two sites on a bucket already need different ids. `ant-stack check` probes
the registry on every S3 site and reports an unreadable registry or an unusable record as advice
(`shared_registry_unreadable`) and a taken id as a problem.

## Shared datasets

### Key layout

```
_shared/<rel_dir>/<basename>@<sha12>-<digest8>/
    <basename>.h5ad
    <basename>.duckdb
    <basename>.layer.<layer>.by_gene.parquet / .by_cell.parquet
    <basename>.scores.parquet, <basename>.de.parquet       (when the dataset has them)
    _publisher.<site_id>.json                              (one per publishing site)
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
- **The manifest is derived from the content and goes last.** It holds the folder, `rel_dir`, basename, the
  h5ad sha256 and every file's name, sha256 and size, nothing else, so two sites that publish the same files
  write the same bytes and a race between them on a store that ignores `IfNoneMatch` changes nothing. A
  publisher that finds a manifest skips the write and checks that it lists the same files (another list is an
  error). What differs per site (the publisher, the time, the tool version, the local mtimes and the `.md`,
  `.h5ad.mus` and group `index.md` texts that let a site adopt from the bucket alone) goes to that site's own
  `_publisher.<site_id>.json`, written once and before the manifest. A folder without a valid manifest is
  incomplete; nothing points at it, and the gc removes it after the grace period.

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

The detach has two phases, so a failed or killed push never leaves a `.md` that points nowhere:

1. `shared_data.prepare_detach(md, ..., replacing=<names about to be pushed>)` (or `detach_for_push`) runs
   before the push. For a live pointer it copies every file of the folder that the push does not replace to
   `<own prefix><rel_dir>/<name>`: server side, pinned to the shared object's ETag, with the object's metadata
   given explicitly and `MetadataDirective: REPLACE` (a managed multipart copy above 5 GiB does not carry
   metadata with `COPY`), checked by HEAD for size and sha256. A target that already holds the same size and
   sha256 is left alone, so a retry copies nothing twice. So is a target stored after the folder's file
   (LastModified of both, the same store's clock): a newer file of the site, for example a DE sidecar pushed
   while the pointer was live, or the layer files of a data update whose pointer went stale before a merge
   with `copy_stale`; the folder's older file never replaces it (QA 2026-12-19). The `.md` is not touched.
2. `shared_data.finish_detach(detachment, ...)` runs after the pusher uploaded and verified the files it
   replaces. It removes `shared_folder` from the `.md`, only when the `.md` still names the folder the first
   phase saw, and restamps the `.h5ad.mus` s3 block when the pusher has not.

A stale pointer (the `.md` sha256 moved on) copies nothing in phase 1, since the folder's derived files belong
to the old h5ad, unless the caller passes `copy_stale`: the h5ad merge and an ingest `update_patch` keep the
matrix, so the folder's layer, score and DE files still fit the new version. The merge runs phase 1 before it
writes the new `.md` and again in its post steps, and fails (nothing pushed, retried at the next run) when the
copy fails. An invalid pointer copies nothing. Nothing here writes below `_shared/`, and an own prefix that lies
there is refused.

Callers: `ant sync push` (phase 2 after a HEAD of every pushed file), the ingest pipeline's catalog push (only
files that exist locally count as replaced; phase 2 after the h5ad is verified and every derived file has its
size), the h5ad merge (phase 2 when the h5ad and the duckdb pushes are verified) and the obs-columns duckdb push
(phase 2 after the size and sha256 check). `ant sync push` skips a live dataset whose local files all match the
manifest. A change to any one file of a shared dataset, a sidecar such as `.scores.parquet` included, ends the
sharing for that site: the whole rest of the folder is copied server side below its prefix.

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
uploaded; each written object is checked by size, sha256 metadata and ETag. The order is: data files, the
site's publisher record, the manifest (or the check of an existing one), the site's reference list naming the
folder, the folder verified, the `.md` edit. A failure before the `.md` edit leaves the site as it was plus an
unreferenced folder the gc will collect.

Publish keeps the site's own copies. Removing them at once would break two readers: a read-only mirror whose
h5adstore checkout is older than the `.md` edit (it reads the own keys), and a pending metadata-only deposit
that reuses the published h5ad (`method: reuse`, copied in from the own key when the depositor completes).
`ant shared drop-own-copy <db_id>` removes them as a separate step: dry run unless `--apply`, only own objects
whose size and sha256 (or ETag) are the shared file's (others are kept and named), and it refuses while a
deposit in this site's `deposits.sqlite` that is still uploading, or uploaded and neither live nor rejected,
reuses one of those keys. Run it only after every read-only mirror has pulled the `.md` commit.

Adopt verifies the folder, refuses a `.md` that exists and points elsewhere, writes the reference list first,
verifies again, then links, copies or downloads (sha256 checked) the files, writes the group `index.md` when the
group is new, the `.h5ad.mus` and last the `.md`. Neither command commits the store.

## References and the gc

Each site writes `<prefix>_catalog/shared_refs.json` (`anthive.shared_refs/1`: `site_id`, `updated_at`,
`folders: {folder: [.md paths]}`, `released: {folder: time}`) with its manifest. It lists every dataset `.md`
with a `shared_folder`, inactive ones and stale pointers included, so the gc keeps anything a site might still
turn back to. A folder the previous list named and this one does not goes to `released` with the time the site
let it go, kept for a year (at least twice the grace period). A site writes the list only when
`shared_bucket.enabled` is on, when one of its `.md` files names a shared folder, or for a publish or adopt; a
single site with no shared datasets writes only its registry record.

`ant shared gc` (`lib/shared_gc.py`) is the only holder of the gc capability.

- Mark. A folder no list names gets a first-seen time in `_shared/_gc/pending.json`. A named folder loses its
  mark. When a list released the folder after its mark (it was named again and let go between two gc runs,
  which the gc did not see), the mark moves to that release time, so the folder must be unreferenced for the
  whole grace period, not only at the gc's runs.
- Sweep. A folder whose mark is at least `gc_grace_days` old (default 30) is deleted, manifest first. The
  registry and every list are read again right before the deletes; a folder named again, or released again
  within the grace period, is kept. The folder is listed again for the delete, so a key written since the
  first listing goes too. Only the folder's own objects go: a deeper folder below it (a store folder named like a shared
  folder) is judged on its own.
- Fail closed. Nothing is marked or swept when the registry cannot be read, when no site is registered, or
  when a registered site's list is missing, names another site, or is older than `refs_max_age_days`
  (default 7). A malformed pending file stops the gc until someone looks.
- Dry run by default; `--apply` writes the marks and deletes. Stray keys below `_shared/` outside a well-formed
  folder are reported and never deleted.
- `forget-site <id> --apply` removes a retired site's record so it stops blocking the gc. Its prefix is never
  touched, and once forgotten a root site no longer treats that prefix as foreign.

## Known limits

- **Unregistered sites are invisible.** Every site registers at its first manifest write, but one that never
  wrote a manifest, or runs a release from before the gate, is unknown: a root site's gate may delete below its
  prefix, and the gc may remove a folder it points at. Write a manifest on every site
  (`ant write-manifest`, or one publication) before the first delete on a shared bucket.
- **Mixed releases.** The `released` times come only from sites on this release; a site on an older one
  writes a list without them, and for its folders the gc again sees only what holds at its runs.
- **Read-only mirrors** (`sync_policy.role: slave`) write no manifest and so no list. A mirror whose h5adstore
  checkout lags the primary by more than the grace period can point at a folder the primary has left and the
  gc has removed. Keep mirrors' checkouts current or give the grace period room.
- **A narrow race** remains between the gc and a publish or adopt of an old, unused folder: the gc may have read
  the lists just before the other site wrote its list and delete just after the other site's second
  verification. It needs the folder to have been unused for the whole grace period and the two runs to meet
  within seconds. Versioning recovers it.
- **After `drop-own-copy`** a metadata-only deposit for that dataset cannot reuse the published h5ad (the
  deposit API reads the own catalog key); the depositor deposits the h5ad again. The pending deposit check sees
  only this host's `deposits.sqlite`, not deposits a central watcher holds for this site elsewhere.
- **The pending deposit check of `drop-own-copy`** and the gate's registry are per bucket; a site on another
  bucket is out of scope.

## Review round, 2026-12-18

An independent review of the first build found the gate fail-open on unparseable registry records, on a
shared site id and on unregistered root sites with sharing off, a version purge that made any prefix a root,
copy-on-write that lost layer files on the merge and pointed the `.md` nowhere after a failed push, metadata
lost on multipart copies, publish removing copies that mirrors and deposits still read, and a gc and manifest
that relied on what a single run sees or on `IfNoneMatch`. All are fixed as described above. Two points are
handled differently from the review's wording:

- "Root = the site's configured catalog prefix" holds only where the config names the bucket as its data
  bucket. The api with `s3.api_access: none`, a central watcher's ingestion bucket and a pipeline configured by
  its caller do not know the catalog prefix; their gates take the caller's roots and still refuse every
  registered foreign prefix and `_shared/`.
- "Unreferenced continuously across runs" needs history the gc cannot observe; it comes from the sites'
  `released` times. A site that never wrote a manifest, or one on an older release, cannot supply it.

## Not changed

No REST or MCP route changed. The shared download keys are internal to ant-serve, so pyvark, vark and the
skills need nothing.

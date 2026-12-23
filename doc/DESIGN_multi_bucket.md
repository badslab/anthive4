# Several buckets, datasets shared by copying their metadata

> **Superseded 2026-12-23 (2.55.0).** Mark decided to drop the multi-bucket setup: one site has one local h5adstore backed by its own single bucket (the `s3:` block, `ca_bundle` kept), files that live only in the bucket are still served through signed links, and each site has its own ingestion with its own ingest bucket and watcher. Named buckets (`storage:`), collection `bucket:` routing, read-only buckets of other sites, copies between sites (`source:`, `ant share`, `--include-copies`) and the `ant storage` move commands were removed; the `_anthive_bucket.json` marker stays as the guard against a watcher writing into the wrong site's bucket. The upgrade path is in `doc/DEPLOY_CONTAINERS.md`, "Upgrading to 2.55.0". The text below is kept as the record of what 2.52 to 2.54 did.

Phases 0 (2026-12-19), 1 and 2 (2026-12-20) are built and released in 2.54.0 (see "Deviations in phase 0", "Deviations in phase 1"
and "Deviations in phase 2" at the end). Phase 3 (a log of dataset use) is not built. 2.54.1 adds one physical
bucket per named bucket (decided 2026-12-20, item 9 of "Answered") and keyless containers (see "Keyless
containers and one physical bucket per bucket (2.54.1)").
Written 2026-12-19 from Mark's model of that day. It replaces two earlier designs:

- the parked proposal of the same morning (one site with a home, a restricted and a partner bucket, placement
  derived from the agreement class; in git history before this rewrite);
- the shared folders of `doc/DESIGN_shared_bucket.md` (released in 2.52.0): `_shared/` folders, the site
  registry `_shared/_sites/`, reference lists, `ant shared gc` and copy-on-write detach. They are retired by this
  design (decided 2026-12-19). No dataset uses them; sharing is off on every site.

## Decisions (Mark, 2026-12-19)

1. Several buckets, so datasets, projects and hosts can be kept apart.
2. What a site shows depends on its own h5adstore git repo, and only on that.
3. Per data group (collection) we decide which bucket holds its files.
4. One copy of the data in one bucket can be shown by several sites.
5. Every site has a default bucket that ingest writes to (anthive.bdslab.org into one bucket, intern into
   another).
6. Sharing is per dataset. To share, the dataset's current metadata is copied into the other site's repo, with
   the bucket it is in. From then on the two copies of the metadata may differ.
7. A site that shows a copied dataset cannot change its data (annotate, rescore, merge). That work runs on the
   site that owns the data.
8. A read key reaches every object in a bucket, also datasets that are not shared. This is accepted for now.
   Where it is not acceptable, the data go into separate buckets. Hetzner key pairs are per project, so a
   separate key scope means a separate Hetzner project.
9. The 2.52 shared-folder mechanism is retired, not fixed. 2.53.0 is released without the DE copy-on-write fix.
10. Simplicity of maintenance comes first.

## The model

1. **A bucket has a name**, the same on every site: `bds1`, `bds2`. A bucket here is an endpoint and a physical
   bucket, used from its root. Every named bucket has a physical bucket of its own (decided 2026-12-20). The
   first version of this text let a fixed prefix belong to the bucket, so that several named buckets could sit
   in one physical bucket; that is dropped, and `ant-stack` refuses a prefix in a `storage:` bucket.
2. **Each collection says where its files are**: `bucket: bds1` in its `index.md`. A key is `<Group>/<file>` at
   the root of that bucket, exactly the key of today on a site with an empty `s3.prefix`.
3. **Each bucket has one writer site**, named in the bucket's marker object. Other sites may hold a read-only key
   pair for it.
4. **Every site has a default bucket.** Ingest, deposits and new collections go there, and the watcher stamps
   `bucket:` into the new collection's `index.md`.
5. **A site shows its own repo.** Nothing else decides what it shows. There are no links between repos.
6. **Sharing copies metadata, never data.** `ant share copy` puts the owner's `.md`, `.h5ad.mus` and collection
   `index.md` into the reader's repo at the same store path, with a `source:` block that names the owner site,
   the dataset id, the bucket and the sha256 of the files at copy time. The reader then serves the dataset from
   the owner's bucket with a read key.

Rule 3 is what keeps it simple. Every object has exactly one site that may write or delete it, so there is
nothing to coordinate between sites: no registry, no reference lists, no garbage collector, no copy-on-write, and
no site has to know which other sites exist.

## What a site sees

```
site anthive (anthive.bdslab.org)          site intern (intern.bdslab.org)
  repo  h5adstore                            repo  h5adstore-intern
  default bucket  bds2   rw                  default bucket  bds1   rw
  also reads      bds1   ro                  also reads      bds2   ro
```

The anthive site shows every dataset in its own repo. Some of them were copied from intern; their `index.md` says
`bucket: bds1` and their `.md` has a `source:` block. Their files are read from `bds1` with a read-only key.

`access` and login work on copied datasets as on any other.

### What may differ between the two copies, and what may not

| Part | After the copy |
| --- | --- |
| presentation in the `.md`: title, description, caveats, facet mapping (`api:`), `top_cat`, default views, `.inactive` | the reader's own; may differ freely |
| `access` | the reader may make it stricter than the owner's, never more open (`check` compares with `source.access`) |
| `agreement`, `agreement_ref`, `owner`, `license` | copied once from the owner; never edited on the reader; a deviation from the owner's warns (below) |
| experimental annotation in the `.h5ad.mus` (organism, tissue, cell type, ...) | copied once; the reader may edit it; a deviation from the owner's warns (below) |
| the data: h5ad, duckdb, obs columns, scores, DE tables, versions | the owner's bucket only; the reader cannot write them |

Annotation that lives in the data (new obs columns, module scores) is made on the owner's site and reaches the
reader with the bytes. Annotation the reader wants of its own is limited to the `.md`.

### Copied once, never refreshed; deviations warn

The metadata is copied once and never refreshed automatically (Mark, 2026-12-19). The copies may drift apart;
the reader warns when the parts that describe the data or its terms no longer match the owner's.

This works although the two sites run on different servers, because both look at the same bucket. The owner
pushes the dataset's files there. Its `.h5ad.mus` reaches the bucket today only at ingest (`ingest_pipeline
._push_catalog`); `ant sync push` never uploads it, so a later edit in git (such as the 2.53.0 status backfill)
leaves a stale copy in the bucket. Phase 1 therefore makes `ant sync push` upload the `.h5ad.mus` of every own
dataset whose `share_with` is not empty when its sha256 differs from the bucket's copy, so the bucket always
holds the owner's current terms and annotation.
The reader holds a read key, so at each catalogue scan (cheap HEADs and one small GET per copied dataset, cached
by ETag) it compares:

| Compared | Reader side | Owner side, in the bucket | Warning |
| --- | --- | --- | --- |
| the data | `source.sha256` of the h5ad and the duckdb ETag at copy time | the objects' `x-amz-meta-sha256` and ETags (`ant sync stamp-sha256` stamps older objects) | `source_data_changed` |
| terms | `agreement`, `agreement_ref`, `owner`, `license`, `access` of its `.h5ad.mus` | the owner's `.h5ad.mus` | `source_terms_changed`; a more open `access` on the reader than on the owner is a `check` problem, not a warning |
| annotation | the rest of its `.h5ad.mus` | the owner's `.h5ad.mus` | `source_annotation_differs` (information only; the reader may have edited it) |
| presence | | the objects exist | unavailable (`missing`) |

The dataset stays served in every case except a missing object. Warnings show to admins on the dataset page, in
`ant-stack check` and in `ant share status`; non-admins see nothing. The owner's `.md` is not in the bucket, so
presentation drift (titles, caveats, facet mappings) is not compared, which is intended: those are the reader's.

A reader that wants the owner's current metadata copies again by hand: `ant share copy --update <db_id> --from
<owner store>` shows the diff, keeps the reader's presentation fields unless `--replace` is given, and commits.
A facet mapping of the reader that names a column the new data lack is reported by `ant md-check` as today.

### The `source:` block

`ant share copy` adds this block to the copied `.md` (a minimal front-matter edit). Keys with no value are
left out.

```yaml
source:
  site: intern                 # the owner site: the writer in the bucket marker, or --site
  db_id: ABC/DEF               # the id at the owner
  bucket: bds1                 # the owner's bucket, as named on the reader
  copied: 2026-12-20
  access: internal             # the owner's access at copy time (resolved from its .h5ad.mus and .env cascade)
  sha256: <h5ad sha256>        # the owner's .md sha256 field, checked against the bucket's h5ad
  duckdb_etag: <etag>          # of the duckdb in the bucket at copy time
  duckdb_sha256: <sha256>      # when the object carries one
  md_sha256: <sha256>          # of the owner's .md at copy time
  mus_sha256: <sha256>         # of the owner's .h5ad.mus at copy time
```

`site`, `db_id` and `bucket` are required (`source_incomplete` in `md-check` and `ant-stack check` otherwise).
A copy never carries `share_with`.

### Who may copy

`share_with: [anthive]` in the owner's `.md` (or its collection's `index.md`, for all its datasets) lists the
sites that may copy a dataset. `ant share copy` refuses a dataset that does not name the reader. It is also how
the owner knows who depends on a dataset: the owner's `ant ingest-versions purge`, `ant storage move` and
withdrawal of a dataset warn and ask for `--force` while `share_with` is not empty, because they break the
readers.

`ant share copy` reads the owner's files from a local checkout of the owner's repo (`--from <path>`), once. On our
own host both repos are there; for another host a shallow clone of the owner's repo is enough, deleted after the
copy. Only the copied dataset's files enter the reader's repo, so the reader holds no metadata of datasets that
were not shared with it.

A collection is either the reader's own or copied: its `bucket:` decides, and a copied collection carries the
owner's bucket. The reader cannot add its own datasets to a copied collection (its writes to that bucket are
refused). Group folder names and `group_id`s must be unique within the reader's repo, as now; `ant share copy`
refuses a clash.

## Configuration

```yaml
# site.yaml of the anthive site
site:
  name: anthive                       # exists today; the name used in share_with and in bucket markers
storage:
  default_bucket: bds2
  buckets:
    bds2:
      endpoint: fsn1.your-objectstorage.com
      region: fsn1
      bucket: anthive-public          # a physical bucket of its own (not created yet), used from its root
      mode: rw
      holds: any                      # any | open | restricted (optional, checked, see "Safety")
    bds1:
      endpoint: fsn1.your-objectstorage.com
      region: fsn1
      bucket: anthive4a               # the intern site's data, at the root of anthive4a
      mode: ro
```

No `prefix`: `ant-stack check` and `up` refuse one (`bucket_prefix_not_allowed`) and two names for one endpoint
and physical bucket (`bucket_shared_physical`). `lib/config.parse_storage_block` still reads a prefix (a
hand-written `anthive.yaml`, older tests); only `ant-stack` enforces the rule.

- Keys go in `secrets/s3_<bucket>_access_key_id` and `s3_<bucket>_secret_access_key`, read-only pairs in
  `s3_<bucket>_read_*` for the api, as `s3_read_*` today. `ant-stack` renders them into the roles that need them
  (ingest and watcher get the rw pairs, the api the pair its `api_access` names, web and mcp none).
- A site without `storage:` keeps working: its `s3:` block is one bucket named `home`, rw, default, with
  `s3.prefix` as its prefix, and every collection without `bucket:` is in `home`. Every key stays what it is.
- `check` reports a collection whose `bucket:` the config does not name (`bucket_not_configured`): its datasets
  are listed but unavailable.

### The bucket marker

Each named bucket holds one small object at its root, `_anthive_bucket.json`: `{"name": "bds1", "writer": "intern"}`,
written once by `ant storage init-bucket` from the writer site. Every site checks at start and in `check` that
the marker's name equals the name it uses (two sites that call one bucket by two names, or one name for two
buckets, are caught), and writes or deletes only when the marker names itself as writer. This replaces the
registry of the shared-bucket design with one object that never changes.

## Safety

### Who may write what

One rule set in `lib/s3_gate.py`, replacing the registry, foreign-prefix and `_shared/` logic:

- a write or a delete goes only to a bucket with `mode: rw` in this site's config whose marker names this site;
- below that bucket, dataset keys only for collections whose `bucket:` is that bucket and whose datasets have no
  `source:` block;
- site-level folders (`_catalog/`, `_library/`, `_library_index/`, `_facet_tests/`, the gene and module caches)
  only in the default bucket;
- deposit staging and incoming stay as today (the ingestion bucket).

Every tool that changes a dataset's data (ant-sync push, the pipeline, merge-pending, ant-score, ant-starcat,
ant-annotate, obs-column and DE deposits, artefacts on a dataset) refuses a dataset with a `source:` block before
it opens a file, with the reason "copied from site intern; change it there". `ant-md` may edit the presentation
fields and refuses the owner's fields of the table above. The N-bucket client router refuses every write call on a
read-only bucket before a request is sent, as a second layer. The static test that every S3 delete passes the
gate stays.

With one physical bucket per named bucket there are no nested prefixes. The rule that a site deletes only below
its own collections still protects the older layout of two sites without `storage:` in one physical bucket (one
at the root, one below its `s3.prefix`).

### Privacy: three layers, each protects one thing

| Layer | Decides | Set by |
| --- | --- | --- |
| the site's repo (copies made with `share_with`) | which datasets a site's users can find | the reader's repo, with the owner's consent |
| `access` and login | which users of a site see a dataset | the reader's repo (never more open than the owner), the reader's auth |
| bucket keys | what a broken-into site could read | which buckets a site holds keys for |

Per-dataset sharing is a layer-1 choice. At layer 3 a site that holds a read key for a bucket can read every
object in it, also the datasets not shared with it (decision 8). In the example above, anthive can read all of
intern's data in `bds1`. Where that matters, intern keeps the datasets it shares in a separate bucket in a
separate Hetzner project (`bds3`, intern writes, anthive reads) and `bds1` stays intern's alone. Moving a
collection is `ant storage move` (below). Named buckets that share a physical bucket, or physical buckets in one
Hetzner project, are never separated at layer 3.

The optional `holds:` attribute lets `ant-stack check` warn when a dataset's agreement class does not fit its
bucket (a restricted agreement in a bucket marked `open`, a public dataset in one marked `restricted`). It is a
check, not a placement rule: the curator decides the bucket per collection.

## Reading and writing

`lib/storage.py` (new) is the one resolver:

```python
buckets(cfg) -> dict[str, Bucket]                  # name -> endpoint, bucket, prefix, mode, holds, keys
bucket_of(group_dir) -> str                         # index.md bucket:, 'home' on a legacy site
locate(store_rel_path, store) -> ObjectLocation     # bucket name, physical bucket, key
is_copy(md_path) -> bool                            # a source: block
may_write(md_path, cfg) -> bool
```

The bucket name is a single value today in about a dozen places: `PipelineConfig.bucket`, `H5adMerger.bucket`,
`ArtefactPublisher.bucket`, `DepositSettings.bucket` and `catalog_bucket`, `DatabaseRegistry._s3_config`,
`ConnectionPool.s3_config`, `analytics.execute_query(s3_config=)`, `ant-sync cmd_push`, `cmd_pull` and
`cmd_status`, `ant-stack _s3_block`. Each becomes `storage.locate` for the dataset at hand. In more detail:

| Code | Change |
| --- | --- |
| ant-serve catalogue scan | the dataset list comes from the repo's `.md` files, keys from `locate`. No bucket listing is needed to find datasets, which also takes the slow S3 listing out of start-up |
| ant-serve `ConnectionPool._configure_s3`, presigning, `analytics` | one DuckDB secret per bucket, scoped to `s3://<bucket>/<prefix>`, holding the read pair of that bucket only |
| `ant sync push` | own datasets only (no `source:`), each file to the bucket of its collection |
| `ant sync pull` | every dataset, each from its collection's bucket |
| pipeline, merge-pending, artefacts, DE sidecars, version archive | the dataset's collection bucket; a new collection gets the default bucket; copies refused |
| `catalog_manifest.write_manifest` | the default bucket, own datasets only |
| central watcher (`remote_deposits`) | unchanged: it publishes into its own repo and default bucket |
| `ant share copy <db_id> --from <owner store>` (new) | checks `share_with`, copies `.md`, `.h5ad.mus` and (for a new collection) `index.md` with `bucket:`, writes `source:`, HEADs the objects with the read key, commits |
| `ant share status`, `ant share copy --update` (new) | see "Copied once, never refreshed; deviations warn" |
| `ant storage move <group> --to <bucket>` (new) | streamed copy, sha256 verified, then the `index.md` line changes and is committed. The old copy is removed only by `ant storage drop-old --approved-by` after the readers that copied it have moved too (the owner warns while `share_with` lists them; readers follow with `ant share copy --update`, which takes the new `bucket:` from the owner's repo and keeps the reader's presentation fields) |
| `ant storage stamp` (new) | writes `bucket: <name>` into every collection that has none, one commit |

### A copied dataset that cannot be read

Unreachable endpoint, revoked key, a missing object: the dataset stays in the list from its `.md`, marked
unavailable with the reason, and data routes answer 503. It comes back at the next scan. The owner withdrawing a
dataset does not remove the reader's copy; the reader sees it unavailable (`missing`) and retires it.

## What users, admins and clients see (AA)

| Channel | Change |
| --- | --- |
| REST | `/databases` and `/databases/{id}/info` add `served_from` (`{site: "intern"}` for copied datasets, absent for own ones), `available` and `unavailable_reason`. Admins get `data_location` (`bucket`, `mode`, `source_deviations`; on a keyless site since 2.54.1 also `source_check`). No endpoint, physical bucket or prefix for non-admins |
| Web | a "from intern" badge on copied datasets next to the owner chip, an "unavailable" badge; annotate and rescore controls hidden on copied datasets. Help page topic in the same round |
| MCP | `get_dataset_info` and `search_datasets` say "data held by site intern"; tools that change data refuse copied datasets with that reason |
| vark, pyvark | readers need nothing (new fields are optional); writes to a copied dataset get 409 `copied_dataset` |
| skills | `anthive-server-setup`: buckets, `share_with`, `ant share`; `anthive-dataset-deposit`: the dataset goes to the site's default bucket |
| docs | `doc/DEPLOY_CONTAINERS.md` replaces "Two sites, one bucket", "Sharing a dataset between sites" and "Cleaning up shared folders" with "Buckets" and "Sharing a dataset with another site"; `site.example.yaml`; `doc/API_CHANGELOG.md`; `lib/CLAUDE.md`; `bin/ops/CLAUDE.md` |

## What is retired

After phase 2, once every bucket is checked to hold nothing below `_shared/` and no `.md` has `shared_folder`
(never delete objects without asking Mark): `lib/shared_data.py`, `lib/shared_gc.py`, `bin/ops/ant-shared`, the
`_shared/` code in `ant-sync` (`_push_shared`, `_finish_detachments`, `_apply_shared_overlay`), the `_shared/`
listing in ant-serve, the `shared_folder` handling in `h5ad_merge`, `ingest_pipeline` and `artefact_pipeline`,
`catalog_manifest.write_shared_records`, the registry and foreign-prefix parts of `s3_gate`, and the hard-link
breaking that only adopted shared datasets need. With them go the open calls on the DE copy-on-write fix and on
gc, renamed sites, nested prefixes and an unreadable registry.

## Migration

Corrected 2026-12-20. The intern site's data are at the root of the physical bucket `anthive4a` (its
`s3.prefix` is `''`), not below `intern/`. Under the one-physical-bucket rule:

1. The intern site names `anthive4a` as its default bucket (`bds1`), with no prefix. Every key stays the same, so
   this needs no data move.
2. The new anthive site gets a physical bucket of its own (`bds2`; not created yet) and writes only there. It
   names `bds1` with `mode: ro` where it reads the intern site's datasets.
3. `ant storage init-bucket` on each writer site writes the marker at the root of its bucket.
4. `ant storage stamp` on each site writes `bucket:` into its collections. Commit.
5. Set `share_with` on the owner's datasets and run `ant share copy` on the reader.
6. Later, where layer-3 separation matters, create further buckets in separate Hetzner projects and
   `ant storage move` collections into them.

A site that still runs with a non-empty `s3.prefix` keeps working without `storage:`. To name its buckets it first
copies its objects to the root of a physical bucket of its own (`doc/DEPLOY_CONTAINERS.md`, "Naming the buckets
of a running site").

## Phases

| Phase | Content |
| --- | --- |
| 0 | `storage:` config, `lib/storage.py`, the marker, the N-bucket router with read-only refusal, the new gate rules, `bucket:` read by every reader and writer, `ant storage stamp` and `init-bucket`. A single-bucket site behaves exactly as today |
| 1 | `share_with`, `source:`, `ant sync push` keeping the `.h5ad.mus` of shared datasets current in the bucket, `ant share copy / status`, refusals in every tool that changes data, deviation warnings and unavailable states, AA, docs; share between the anthive and intern sites |
| 2 | `ant storage move`, `drop-old` and `drop-collection`, `holds:` checks (the shared-folder code went in phase 0). Built 2026-12-20 |
| 3 (later) | a per-repo log of dataset use in the bucket, to find datasets no site uses; informs only |

## Tests

- Unit: `buckets` (legacy config gives `home`), `locate` for every path kind, the marker checks (wrong name,
  other writer), the gate rules, refusals for copied datasets in every tool that changes data, `ant-md` on owner
  fields, `share_with` (dataset over collection), `access` never more open than the source, clash refusals,
  each deviation warning, `copy --update` keeping presentation fields, `ant-stack` rendering and `check`.
- Regression: the whole suite unchanged on single-bucket configs, plus a key-for-key comparison of old and new
  key builders.
- End to end on MinIO (after `tests/test_shared_bucket_minio.py`): two sites, two named buckets in one physical
  bucket and one separate bucket; ingest on each lands in its default bucket; a copied dataset is served by the
  reader and every write path there is refused with the objects unchanged (ETags); the owner rescores, the reader
  warns `source_data_changed`, the owner changes the agreement and the reader warns `source_terms_changed`; a revoked read key gives
  unavailable; `move` and `drop-old`.

## Deviations in phase 0

Where the code built in phase 0 differs from the text above, and why.

1. **ant-serve still lists the buckets at the scan.** The table under "Reading and writing" says the dataset
   list comes from the `.md` files with no bucket listing. Phase 0 keeps one listing per named bucket (keys
   resolved through `locate`, a key counted only in the bucket its collection names): a dataset whose `.duckdb`
   is not in its bucket must stay out of the catalogue, and the unavailable state that would let it be listed
   anyway ("A copied dataset that cannot be read") is phase 1. The listing moves out with that state.
2. **The shared-folder code is retired now, not in phase 2.** Decided with the build: no dataset uses it, and
   keeping both rule sets in `s3_gate` would have doubled the gate. The leftover object
   `_shared/_sites/dev-mark.json` stays in the bucket; no code deletes it, an admin may.
3. **One physical bucket name per endpoint, per site.** S3 calls name a bucket, never an endpoint, so the
   router could not tell two `anthive4a` buckets at two endpoints apart. The config refuses that.
4. **A bucket with no marker is allowed** (a warning, `bucket_marker_missing` in `check`), so a site upgraded
   from 2.53 keeps writing until `init-bucket` runs. A marker naming another writer or another bucket refuses
   every write there.
5. **`ant_s3`** (the older low-level toolkit) refuses its write commands on a `storage:` site instead of learning
   named buckets; `ant sync push` covers them.
6. **A conflicting `s3` block stops loading site.yaml** (`storage_conflicts_s3` in the message, a `SiteError`)
   rather than being a `check` problem, as every other site.yaml validation error does.
7. **`ant storage stamp` on a site without `storage:`** needs `--bucket <name>`: `home` is an internal name, and
   stamping it would tie the collections to a name no `storage:` block has to use.
8. **Gate rule for a root site in a shared physical bucket**: a key below another site's prefix is refused because
   the root site's store has no collection of that name (`no_collection`), not because the gate knows the other
   site. A store folder named like another site's prefix would therefore be writable by the root site; the
   marker of the other site's bucket does not help there, since the key lies in the root site's own bucket.
   Name no collection after another site's prefix (as in 2.51).

## Deviations in phase 1

Where the code differs from the text above, and why. Item 1 of "Deviations in phase 0" is resolved: the scan no
longer lists buckets.

1. **Which datasets are listed.** An own dataset with no duckdb anywhere (local or in its bucket) is dropped, as
   before. A copy whose duckdb is missing is listed unavailable (`missing`). Any dataset whose endpoint does not
   answer or whose key is refused is listed unavailable (`unreachable`, `forbidden`), own ones too, so a network
   fault does not empty the catalogue. A collection in a bucket the config does not name counts as `forbidden`.
2. **Terms from a folder `.env`.** Terms and `access` that the owner sets through a `.env` cascade are written
   into the copy's `.h5ad.mus`, so the copy is self-contained. The terms and annotation comparison covers only
   the keys the owner's bucket `.h5ad.mus` holds.
3. **No facet rebuild on a copy.** The reader's `api:` mapping is presentation, but views live inside the
   owner's DuckDB, so `refresh-views` answers 409 `copied_dataset`. The reader's mapping applies where views
   are built from the `.md` at query time.
4. **`ant sync pull` of a copy** still reads from the owner's bucket. A local duckdb would be preferred by the
   scan and would no longer be compared with the owner's, so pull of copies is not advised. Since 2.54.1 a
   keyless site is the exception: its api cannot read any bucket, so the host pulls copies with
   `--include-copies`, checked against the `source:` block (see the 2.54.1 section below).
5. **A stale bucket `.h5ad.mus` stops `copy`.** The owner must run `ant sync push` first, or the copy would
   record terms the bucket does not hold. The owner site name comes from the bucket marker's writer, or `--site`.
6. **`copy --update`** takes the owner's `.h5ad.mus` entirely, except a stricter reader `access`, which stays.
   Only datasets directly in a collection folder (`Group/file.md`) are copied.
7. **No MCP tool changes dataset data** (only `rescan_databases` and `upload_paper` write), so none needed a
   refusal; the wording change is in `get_dataset_info` and `search_datasets`.
8. **Aggregate routes audited (done).** Every route and job that iterates datasets skips an unavailable one and
   reports it in `skipped_unavailable` where the answer reports coverage; see the changelog of `doc/API_CHANGELOG.md`
   ("2.54.0", "Named buckets and datasets shared between sites"). Precomputed tables (module variability, facet results) are filtered the same way:
   the stored rows of an unreadable dataset are not served as if its data were there.
9. **No new dependency.** Every script header uses packages already in `docker/requirements-app.lock`.

## Deviations in phase 2

Where the code built in phase 2 differs from the text above, and why. Phase 2 is `ant storage move`, `drop-old`,
`drop-collection`, the `holds:` check and the `--force` guards.

1. **The three new commands are dry runs unless `--apply`; `stamp` and `init-bucket` still act unless
   `--dry-run`.** Those two change a line or write one marker and are easy to undo, so their default was left.
   Moving and deleting objects is not, so the safe default is the dry run.
2. **The old copy is recorded in a state file, not in `index.md`.** `<state_dir>/storage_moves.json`
   (`{collection: {from, to, date}}`). A `moved_from:` line in `index.md` would have travelled to every reader
   with `ant share copy`, which has no use for it, and needed a nested edit. The record lives on the host that ran
   the move; `drop-old` refuses without it. A second move of the same collection waits for `drop-old`, except a
   rerun of the same move (that is how an interrupted move resumes).
3. **`S3Gate` takes `explicit_collections`.** Rule 6 refuses a key when the collection's `bucket:` is not the
   bucket written to, or the folder is gone. A move writes to the target before `bucket:` changes, `drop-old`
   deletes in the old bucket after it changed, and `drop-collection` runs with the folder removed. The three
   commands name `{collection: bucket}` for exactly the collection and bucket they work on. Mode rw, the marker,
   the `source:` check and the site-level rules stay in force.
4. **A target marker that is missing is refused**, although the gate allows writes to a bucket without a marker.
   Moving data is a deliberate step, so `move`, `drop-old` and `drop-collection` need a marker that names this
   site (`ant storage init-bucket` first).
5. **`move` stops at an object that exists in the target with other content** and offers
   `--overwrite-differing`. Neither skipping nor silently replacing is safe when the source changed between two
   runs of an interrupted move.
6. **A source copy without `x-amz-meta-sha256` is copied with the computed hash** written into the target's
   metadata, so the new bucket holds a verifiable hash for every object `move` made. `drop-old` compares the
   hashes of old and new (metadata, else the bytes) and sizes.
7. **Audit lines go to `<state_dir>/storage_audit.jsonl`** (the state dir, not the log dir: the log dir defaults to
   the disposable tmp dir). `move` and `drop-old` write them too, not only `drop-collection`.
8. **`ant ingest prune` needed no code change.** Phase 0 already left the keys of a folder the store does not have
   alone ("foreign"); only its message now names `drop-collection`, and a test pins that.
9. **"Withdrawal of a dataset" is `ant-inactive mark`**, the only retirement tool. Purge of versions
   (`ant ingest purge`) and `mark` keep a shared dataset until `--force`; `purge --local-only` removes no object
   a reader uses and is not held back.
10. **The MinIO scenarios are in `tests/test_storage_move_minio.py`** (skips without a MinIO binary; passed on a
    local MinIO on 2026-12-20). The streamed copy between two key pairs is covered by the router's unit tests, not
    by a second key pair on MinIO.

## Keyless containers and one physical bucket per bucket (2.54.1)

An extension of phase 1, not a change of its rules: copies are still read-only, carry their `source:` block and
are refused by every tool that changes data.

1. **One physical bucket per named bucket** (decided 2026-12-20). `ant-stack` refuses, when it loads site.yaml (so
   `check`, `up` and every other command stop, as for `storage_conflicts_s3`), a `storage:` bucket with a
   non-empty `prefix` (`bucket_prefix_not_allowed`) and two named buckets on the same endpoint and physical bucket
   (`bucket_shared_physical`; endpoints compared by host name, so `https://x` and `x` are one). The advice
   `s3_prefix_empty` is gone: under this rule the bucket root is the normal case. A site without `storage:` keeps
   its `s3.prefix` and the advice about incoming and catalog prefixes outside it.
2. **Keyless sites.** site.yaml has no `storage:` and `s3.enabled: false`; the host's `anthive.yaml`
   (`ANTHIVE_CONFIG`, mode 0600 in a 0700 folder) has the `storage:` block with the keys, the site's store and
   `state_dir`. `check` does not report `bucket_not_configured` with S3 off: the containers name no bucket, the
   host config does.
3. **`ant sync pull --include-copies`** (opt-in; without it copies are skipped as before). For each copy it lists
   the owner's bucket from `source.bucket` (the bucket must be named in the host config, a read pair is enough)
   and pulls the duckdb first. The duckdb must match `source.duckdb_sha256`, else `source.duckdb_etag`; the h5ad
   `source.sha256`. Both are checked on the HEAD before any download and on the bytes afterwards (the GET carries
   `If-Match` with the HEAD's ETag, the sha256 is computed while streaming, the size compared). A mismatch is
   `[REFUSED]` with the `ant share copy --update` hint, nothing is placed, and the run exits 1 at the end. A copy
   whose `source:` has no duckdb hash is refused; an h5ad without `source.sha256` is skipped with a note.
   Sidecar files (DE and score parquets) cannot be checked against the `source:` block, so they are pulled only
   when the duckdb matched in the same run (or they are missing locally), and checked against their own ETag and
   size. Files are written to a temporary name in the same folder and renamed (the hard-link invariant); the
   owner's bucket gets no write. What was placed is recorded in `<state_dir>/copy_pulls.json` (expected hash,
   size, mtime), so an unchanged file is not hashed again each hour. A copy whose duckdb is not in the bucket is
   `[MISSING]` and not a failure (the api lists it unavailable anyway). Copies are pulled whole, outside the
   priority budget.
4. **The host's check reaches the api through a file.** `ant share status --write-status [PATH]` writes
   `anthive.share_status/1` JSON (key `share_status_file`, env `ANTHIVE_SHARE_STATUS_FILE`, default
   `<state_dir>/share_status.json`) with `lib/durable_io`: per copy the store path, db id, owner site, named
   bucket, probe outcome (`ok`, `missing`, `forbidden`, `unreachable`), deviations (code and message, as
   `lib/share` makes them) and the check time. No endpoint, physical bucket or key. An api with S3 off reads it at
   each scan and, outside scans, again when its mtime changes (at most every 30 s, on a `data_location` call), so
   the hourly check shows without a rescan. A file older than two days or one it cannot parse is ignored with one
   log line per file version. Admins see `source_check: {from: host, checked_at, probe}` in `data_location`.
   An api that probes the buckets itself ignores the file. `_METADATA_CACHE_VERSION` stays 12: `data_location`
   is added per request, never cached.

## Answered (Mark, 2026-12-19 and 2026-12-20)

1. Copying a dataset gets no caveat and no version bump, on either side. The "from intern" badge says where the
   data are held.
2. Bucket names are free; descriptive names are recommended (`bds-public`, `bds-intern`), the site admin picks.
   A site cannot see other sites' buckets, so uniqueness of names within the lab is a rule in the guide; the
   marker check catches one name used for two buckets by a site that holds keys to both.
3. No lab-wide summaries. Every site computes its own summaries (gene stats, variance and module caches, facet
   results) over the datasets it shows, copied ones included, and keeps them in its own default bucket.
4. Copied metadata is never refreshed automatically; the reader warns when the data, the terms or the annotation
   deviate from the owner's in the bucket, and an admin copies again by hand when wanted.

5. (2026-12-20) Deleting a collection's objects is always explicit. `ant ingest prune` no longer deletes the S3
   files of a collection removed from the store; phase 2 adds `ant storage drop-collection <Group> --approved-by
   <name>` (dry run unless `--apply`, own buckets only, only that collection's keys).
6. (2026-12-20) A later phase (3, not built) keeps a log of dataset use per repo in the bucket, so a writer can see
   which of its datasets no site uses any more (copies by other sites included). It only informs: deleting stays
   explicit. It matters more once dataset versions pile up.
7. (2026-12-20) One release: the bucket work (phases 0 to 2) merges into main when finished and ships together with
   the 2.54.0 work, as 2.54.0.
8. (2026-12-20) The guide's new sections are checked on a scratch site with two local MinIO buckets and two sites
   (a writer and a reader), `ant share copy` and a deviation warning included, before the merge into main.
9. (2026-12-20) Buckets are physically different buckets and always live at the bucket root: no prefixes, one
   physical bucket per named bucket. `ant-stack` enforces it for `storage:`; the legacy single-bucket
   `s3.prefix` keeps working.

No open questions left.

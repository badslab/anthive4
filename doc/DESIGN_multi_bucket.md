# Several buckets, sites that link each other's datasets

A proposal, not built. Written 2026-12-19 from Mark's model of that day. It replaces two earlier designs:

- the parked proposal of the same morning (one site with a home, a restricted and a partner bucket, placement
  derived from the agreement class; in git history before this rewrite);
- the shared folders of `doc/DESIGN_shared_bucket.md` (released in 2.52.0): `_shared/` folders, the site
  registry `_shared/_sites/`, reference lists, `ant shared gc` and copy-on-write detach. They are retired by this
  design (decided 2026-12-19). No dataset uses them; sharing is off on every site.

## Decisions (Mark, 2026-12-19)

1. Several buckets, so datasets, projects and hosts can be kept apart.
2. What a site shows depends on the h5adstore git repo it links to.
3. Per data group (collection) we decide which bucket holds its files.
4. One copy of the data in one bucket can be shown by several sites.
5. Every site has a default bucket that ingest writes to (anthive.bdslab.org into one bucket, intern into
   another).
6. Sharing is per dataset, not per repo.
7. A site that only shows another site's dataset cannot annotate or rescore it. That work runs on the site that
   owns the dataset.
8. The 2.52 shared-folder mechanism is retired, not fixed. 2.53.0 is released without the DE copy-on-write fix.
9. Simplicity of maintenance comes first.

## The model

1. **A bucket has a name**, the same on every site: `bds1`, `bds2`. A bucket here is an endpoint, a bucket and a
   fixed prefix. The prefix belongs to the bucket, not to a site, so one physical bucket can hold several named
   buckets side by side (this is how the current data migrate without a copy, see "Migration").
2. **Each collection says where its files are**: `bucket: bds1` in its `index.md`. A key is
   `<bucket prefix><Group>/<file>`, exactly the key of today when the bucket prefix equals today's `s3.prefix`.
3. **Each dataset has one owning site**, the site whose h5adstore repo holds its `.md`. A repo is written by
   its own site only.
4. **Each bucket has one writer site.** Other sites may hold a read-only key pair for it.
5. **Every site has a default bucket.** Ingest, deposits and new collections go there, and the watcher stamps
   `bucket:` into the new collection's `index.md`.
6. **Sharing is per dataset, decided by the owner.** A dataset's `.md` (or its collection's `index.md`, for all
   its datasets) lists the sites that may show it: `share_with: [anthive]`. A site that links the owner's repo
   shows exactly the datasets that name it.

Rules 3 and 4 are what keep it simple. Every object has exactly one site that may write or delete it, so there is
nothing to coordinate between sites: no registry, no reference lists, no garbage collector, no copy-on-write, and
no site ever has to know which other sites exist.

## What a site sees

```
site anthive (anthive.bdslab.org)          site intern (intern.bdslab.org)
  own repo  h5adstore         rw             own repo  h5adstore-intern   rw
  linked    h5adstore-intern  ro             linked    h5adstore          ro
  default bucket  bds2        rw             default bucket  bds1         rw
  also reads      bds1        ro             also reads      bds2         ro
```

The anthive site shows all datasets of its own repo, plus the datasets of the intern repo whose `share_with`
names `anthive`. Their files are read from `bds1` with a read-only key. Nothing is copied.

`access` and login work on every dataset as today, linked ones included: a linked `access: internal` dataset is
visible only to the reader site's users who may see internal data.

### Why the selection lives in the owner's repo

Three places were possible for the per-dataset choice: the owner's `.md`, a list in the reader's repo, or the
reader's `site.yaml`. The owner's `.md` wins because the owner holds the data and the agreement, it is one field
next to `access` and `agreement` where `ant-stack check` and the dataset status already look, and it needs no
second list that drifts. The reader's `site.yaml` only says which repos it links. A reader that wants fewer
datasets than it is offered can hide them as today (`.inactive` is the owner's; a reader uses
`linked_stores.<name>.exclude`, a list of dataset ids).

### Why the reader reads the owner's repo, not a copy

The `.md` carries the version and the sha256 of the files. A copy in the reader's repo goes stale the moment the
owner re-merges or rescores, and the reader then serves metadata that does not match the bytes. A read-only
clone of the owner's repo, pulled every few minutes, is always in step.

## Configuration

```yaml
# site.yaml of the anthive site
site:
  name: anthive                       # exists today; the name used in share_with
storage:
  default_bucket: bds2
  buckets:
    bds2:
      endpoint: fsn1.your-objectstorage.com
      region: fsn1
      bucket: anthive4a
      prefix: ''                      # part of the bucket, the same on every site that names bds2
      mode: rw
      holds: any                      # any | open | restricted (optional, checked, see "Safety")
    bds1:
      endpoint: fsn1.your-objectstorage.com
      region: fsn1
      bucket: anthive4a
      prefix: intern/
      mode: ro
data:
  h5adstore: /srv/anthive/h5adstore   # own repo, unchanged
  linked_stores:
    intern:
      repo: git@gitlab.kuleuven.be:bdslab/anthive/h5adstore-intern.git
      path: /srv/anthive/linked/intern
      exclude: []                     # dataset ids this site does not show although offered
```

- Keys go in `secrets/s3_<bucket>_access_key_id` and `s3_<bucket>_secret_access_key`, read-only pairs in
  `s3_<bucket>_read_*` for the api, as `s3_read_*` today. `ant-stack` renders them into the roles that need them
  (ingest and watcher get the rw pairs, the api the pair its `api_access` names, web and mcp none).
- A site without `storage:` keeps working: its `s3:` block is one bucket named `home`, rw, default, with
  `s3.prefix` as its prefix, and every collection without `bucket:` is in `home`. Every key stays what it is.
- Linked clones are mounted read-only into api, web and mcp (like `data.extra_mounts`). The deploy key for a
  linked repo is read-only.

### The bucket marker

Each named bucket holds one small object, `<prefix>_anthive_bucket.json`: `{"name": "bds1", "writer": "intern"}`,
written once by `ant storage init-bucket` from the writer site. Every site checks at start and in `check` that
the marker's name equals the name it uses (two sites that call one bucket by two names, or one name for two
buckets, are caught), and writes or deletes only when the marker names itself as writer. This replaces the
registry of the shared-bucket design with one object that never changes.

## Safety

### Who may write what

One rule set in `lib/s3_gate.py`, replacing the registry, foreign-prefix and `_shared/` logic:

- a write or a delete goes only to a bucket with `mode: rw` in this site's config whose marker names this site;
- below that bucket, dataset keys only for collections of this site's own repo whose `bucket:` is that bucket;
- site-level folders (`_catalog/`, `_library/`, `_library_index/`, `_facet_tests/`, the gene and module caches)
  only in the default bucket;
- deposit staging and incoming stay as today (the ingestion bucket).

Every tool that writes the store (ant-sync push, the pipeline, merge-pending, ant-score, ant-starcat,
ant-annotate, artefacts, `ant-md`) refuses a path below a linked store before it opens a file
(`storage.is_linked(path)`). The N-bucket client router refuses every write call on a read-only bucket before a
request is sent, as a second layer. The static test that every S3 delete passes the gate stays.

Nested prefixes become harmless: a site deletes only below its own collections, so `intern/` inside the root of
`anthive4a` is never touched by the root site, whatever its gate knows.

### Privacy: three layers, each protects one thing

| Layer | Decides | Set by |
| --- | --- | --- |
| repos and `share_with` | which datasets a site's users can find | the owner's repo |
| `access` and login | which users of a site see a dataset | the owner's repo, the reader's auth |
| bucket keys | what a broken-into site could read | which buckets a site holds keys for |

Per-dataset sharing is a layer-1 choice. At layer 3 a site that holds a read key for a bucket can read every
object in it, also the datasets not shared with it. So split buckets by who may hold the data: a bucket must hold
nothing that a site with a key to it may not have. In the example above, anthive can read all of intern's data in
`bds1`. If that is not acceptable, intern keeps the datasets it shares in a third bucket (`bds3`, intern writes,
anthive reads) and `bds1` stays intern's alone. Moving a collection is `ant storage move` (below).

Whether that separation is real depends on the provider. To my knowledge (medium confidence, to check before
relying on it) a Hetzner Object Storage key pair belongs to a project and reaches every bucket of that project;
then separate key scopes need separate Hetzner projects or bucket policies. A named bucket that shares a physical
bucket with another (the migration below) is never separated at layer 3.

The optional `holds:` attribute lets `ant-stack check` warn when a dataset's agreement class does not fit its
bucket (a restricted agreement in a bucket marked `open`, a public dataset in one marked `restricted`). It is a
check, not a placement rule: the curator decides the bucket per collection.

The linked clone holds the owner's whole repo, so a reader site has the titles and descriptions of every dataset
of the owner, also unshared ones (open question 2).

## Reading and writing

`lib/storage.py` (new) is the one resolver:

```python
buckets(cfg) -> dict[str, Bucket]                  # name -> endpoint, bucket, prefix, mode, holds, keys
bucket_of(group_dir) -> str                         # index.md bucket:, 'home' on a legacy site
locate(store_rel_path, store) -> ObjectLocation     # bucket name, physical bucket, key
is_linked(path, cfg) -> bool
stores(cfg) -> list[Store]                          # own store first, then the linked ones
```

The bucket name is a single value today in about a dozen places (listed in the parked proposal, now in git history):
`PipelineConfig.bucket`, `H5adMerger.bucket`, `ArtefactPublisher.bucket`, `DepositSettings.bucket` and
`catalog_bucket`, `DatabaseRegistry._s3_config`, `ConnectionPool.s3_config`, `analytics.execute_query(s3_config=)`,
`ant-sync cmd_push`, `cmd_pull` and `cmd_status`, `ant-stack _s3_block`. Each becomes `storage.locate` for the
dataset at hand. In more detail:

| Code | Change |
| --- | --- |
| ant-serve catalogue scan | walks the own store and each linked store (shared datasets only); the dataset list comes from the `.md` files, keys from `locate`. No bucket listing is needed to find datasets, which also takes the slow S3 listing out of start-up |
| ant-serve `ConnectionPool._configure_s3`, presigning, `analytics` | one DuckDB secret per bucket, scoped to `s3://<bucket>/<prefix>`, holding the read pair of that bucket only |
| `ant sync push` | own store only, each file to the bucket of its collection |
| `ant sync pull` | own store and linked stores (into the linked clone's ignored files), each from its collection's bucket |
| pipeline, merge-pending, artefacts, DE sidecars, version archive | the dataset's collection bucket; a new collection gets the default bucket |
| `catalog_manifest.write_manifest` | the default bucket, own datasets only |
| central watcher (`remote_deposits`) | unchanged: it publishes into its own repo and default bucket |
| `ant links pull` (new) | `git pull --ff-only` in every linked clone, then a rescan; run by the supervisor every `linked_stores_pull_minutes` (default 5) |
| `ant storage move <group> --to <bucket>` (new) | streamed copy, sha256 verified, then the `index.md` line changes and is committed. The old copy is removed only by `ant storage drop-old --approved-by` after the readers have pulled |
| `ant storage stamp` (new) | writes `bucket: <name>` into every collection of the own store that has none, one commit |

Group folder names and `group_id`s must be unique over the own store and all linked stores. A clash is a
`check` problem and the linked collection is not shown (the own one wins).

### A linked dataset that cannot be read

Unreachable endpoint, revoked key, a missing object: the dataset stays in the list from its `.md`, marked
unavailable with the reason, and data routes answer 503. It comes back at the next scan. A dataset the owner
unshares (removes the site from `share_with`) disappears at the next `ant links pull`.

## What users, admins and clients see (AA)

| Channel | Change |
| --- | --- |
| REST | `/databases` and `/databases/{id}/info` add `served_from` (`{site: "intern", label}` for linked datasets, absent for own ones), `available` and `unavailable_reason`. Admins get `data_location` (`bucket`, `mode`). No endpoint, physical bucket or prefix for non-admins |
| Web | a "from intern" badge on linked datasets next to the owner chip, an "unavailable" badge; the annotate and rescore controls are hidden on linked datasets. Help page topic in the same round |
| MCP | `get_dataset_info` and `search_datasets` say "shown from site intern"; tools that write refuse linked datasets with that reason |
| vark, pyvark | readers need nothing (new fields are optional); writes to a linked dataset get 409 `linked_dataset` |
| skills | `anthive-server-setup`: buckets, linked stores, `share_with`; `anthive-dataset-deposit`: the dataset goes to the site's default bucket |
| docs | `doc/DEPLOY_CONTAINERS.md` replaces "Two sites, one bucket", "Sharing a dataset between sites" and "Cleaning up shared folders" with "Buckets" and "Showing another site's datasets"; `site.example.yaml`; `doc/API_CHANGELOG.md`; `lib/CLAUDE.md`; `bin/ops/CLAUDE.md` |

## What is retired

After phase 2, once every bucket is checked to hold nothing below `_shared/` and no `.md` has `shared_folder`
(never delete objects without asking Mark): `lib/shared_data.py`, `lib/shared_gc.py`, `bin/ops/ant-shared`, the
`_shared/` code in `ant-sync` (`_push_shared`, `_finish_detachments`, `_apply_shared_overlay`), the `_shared/`
listing in ant-serve, the `shared_folder` handling in `h5ad_merge`, `ingest_pipeline` and `artefact_pipeline`,
`catalog_manifest.write_shared_records`, and the registry and foreign-prefix parts of `s3_gate`. With them go
the open calls on the DE copy-on-write fix and on gc, renamed sites, nested prefixes and an unreadable registry.

## Migration (no data move)

Today one physical bucket, `anthive4a`, holds the dev site at its root and the intern site below `intern/`.

1. Name both: the root becomes one named bucket, `intern/` another. Their prefixes are today's `s3.prefix`
   values, so every key stays the same.
2. `ant storage init-bucket` on each writer site writes the marker.
3. `ant storage stamp` on each site writes `bucket:` into its collections. Commit.
4. Add `share_with` to the datasets one site should show of the other, and `linked_stores` to the reader.
5. Later, where layer-3 separation matters, create real separate buckets (separate key scopes) and
   `ant storage move` collections into them.

## Phases

| Phase | Content |
| --- | --- |
| 0 | `storage:` config, `lib/storage.py`, the marker, the N-bucket router with read-only refusal, the new gate rules, `bucket:` read by every reader and writer, `ant storage stamp` and `init-bucket`. A single-bucket site behaves exactly as today |
| 1 | `linked_stores`, `share_with`, `ant links pull`, the catalogue scan over linked stores, read-only enforcement in every writing tool, unavailable state, AA, docs; set up the anthive and intern pair |
| 2 | `ant storage move` and `drop-old`, `holds:` checks; retire the shared-folder code |

## Tests

- Unit: `buckets` (legacy config gives `home`), `locate` for every path kind, the marker checks (wrong name,
  other writer), the gate rules, `is_linked` refusals in every writing tool, `share_with` resolution (dataset
  over collection, `exclude`), group and id clashes between stores, `ant-stack` rendering and `check`.
- Regression: the whole suite unchanged on single-bucket configs, plus a key-for-key comparison of old and new
  key builders.
- End to end on MinIO (after `tests/test_shared_bucket_minio.py`): two sites, two named buckets in one physical
  bucket and one separate bucket; ingest on each lands in its default bucket; a shared dataset is served by the
  reader and every write path there is refused with the objects unchanged (ETags); the owner rescores, the
  reader shows the new version after `ant links pull`; unsharing removes it; a revoked read key gives
  unavailable; `move` and `drop-old`.

## Open questions for Mark

1. Does adding or removing a site in `share_with` need a version bump and a caveat (the house rule for curation
   decisions)? Proposed: no, it changes who sees the data, not the data; the reader shows "from intern".
2. A reader's clone holds the owner's whole repo (titles and descriptions of unshared datasets too). Acceptable
   between our own sites? The alternative is a partial clone with sparse checkout of the shared collections
   only; file names of the other collections still arrive.
3. In the example, anthive's read key to `bds1` reaches all of intern's data. Accept, or give intern a separate
   bucket for what it shares?
4. Bucket names: `bds1`, `bds2`, or descriptive (`bds-public`, `bds-intern`)? Names are hard to change once
   they are in every `index.md`.
5. Fleet-wide summaries (gene stats, variance and module caches) a reader computes over linked restricted
   datasets go to the reader's default bucket. Allowed under the Synapse and VIB terms?

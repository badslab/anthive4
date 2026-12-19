# One site, several buckets

A proposal, not built. Written 2026-12-19 for the two use cases Mark chose that day. It is the reverse of
`doc/DESIGN_shared_bucket.md` (several sites on one bucket): here one site keeps its data in several buckets.
It builds on the dataset status of `doc/DESIGN_dataset_status.md` and names the code that changes.

## Goal

- **A. Restricted data apart.** Data under a restricted agreement (class `restricted` in
  `lib/dataset_status.py`: `synapse`, `vib`, `kuleuven`, `mta`, and any agreement the site does not list) live
  in their own bucket with their own key pair, possibly at another provider or in another region. A leaked or
  shared key pair of the main bucket then exposes none of it. Placement follows the dataset status by itself,
  with an explicit override per collection.
- **B. A partner's bucket, read only.** The site serves datasets from another lab's or site's bucket with that
  partner's keys, without copying them into its own bucket. Every write and every delete there is refused.

Out of scope for now are storage tiers and moving a site to another provider. The section "Later" says how the
same model carries them.

## What exists today

One data bucket per site, the `s3:` block (endpoint, region, bucket, prefix, key pair), plus optional key pairs
for other purposes on the same or a second bucket:

| Block | Used by | Bucket |
| --- | --- | --- |
| `s3` | every reader and writer | the data bucket |
| `datasets_deposit_s3` (`config.get_dataset_deposit_settings`) | the api presigns deposits | the data bucket, or the ingestion bucket |
| `ingest_watch.incoming_s3` (`config.get_ingestion_s3`, `get_incoming_s3`) | the watcher reads `__incoming/` | the ingestion bucket |
| `artefacts_s3` (`config.get_artefact_settings`) | the api HEADs and signs artefact GETs | always the data bucket |

`lib/s3_router.BucketRouter` routes calls between exactly two key pairs (data and ingestion) by the `Bucket=`
argument and streams copies between them (`streamed_copy`). Every key is `<s3.prefix><store-relative path>`
(`config.get_s3_prefix`, `get_catalog_prefix`, `ant-sync _s3_key`, `ingest_pipeline.Pipeline._catalog_key`,
`artefacts.s3_key`, `ConnectionPool` and `DatabaseRegistry._build_s3_url` in ant-serve). The only exception is a
live `shared_folder` pointer, which reads from `_shared/...` of the same bucket.

The bucket name is a single value in many places: `PipelineConfig.bucket`, `H5adMerger.bucket`,
`ArtefactPublisher.bucket`, `DepositSettings.bucket` / `catalog_bucket`, `RemoteSites.catalog_bucket`,
`DatabaseRegistry._s3_config['bucket']`, `ConnectionPool.s3_config`, `analytics.execute_query(s3_config=...)`,
`ant-sync cmd_push` / `cmd_pull` / `cmd_status`, `ant-stack _s3_block`. Multi-bucket support means replacing
each of these with a lookup per dataset.

### What the dev store holds now

A read-only scan (`h5adstore.iter_catalog_entries`, `mus.resolve_annotation`, `dataset_status.status_summary`
with the default `dataset_agreements`, 2026-12-19):

| | active datasets | with inactive |
| --- | --- | --- |
| class `open` | 86 (68 public, 18 private) | 88 |
| class `restricted` | 71 (all private: `vib` 39, `synapse` 30, `kuleuven` 2) | 85 |
| no agreement | 2 (Gazestani2023/microglia, Yang2022_BBB, both private) | 2 |
| total | 159 in 65 collections | 175 |

23 collections hold only restricted datasets, 39 only open ones, two only datasets without an agreement, and
one is mixed (Hou2025: four open public datasets and two `vib` private ones, counting the inactive ones). The restricted datasets that have a local h5ad
(44 of 71) take 610 GB of h5ad and 9 GB of duckdb here; the size of all of them in the bucket needs a listing,
which `ant storage plan` will do (this scan did not touch S3). No dataset has a `shared_folder` yet.

So use case A moves 73 active datasets (87 with the inactive ones, which `ant sync push` also stores) out of the
main bucket, if datasets without an agreement count as restricted (open question 1).

## 1. Configuration

### Named buckets

The `s3:` block stays as it is and is the **home** bucket. Extra buckets go in a mapping below it, keyed by a
name. A mapping rather than a list, because the name is used in secret file names, in the `.md` and in the
logs, and YAML refuses a duplicate key.

```yaml
# site.yaml
s3:
  enabled: true
  endpoint: s3.example.org          # the home bucket, unchanged
  region: example-region
  bucket: lab-anthive
  prefix: intern
  api_access: read
  buckets:
    restricted:
      role: restricted              # home | restricted | partner; home is only the s3 block itself
      mode: rw                      # rw | ro; default rw for restricted, ro for partner (the only mode a partner may have)
      endpoint: s3.other-provider.eu
      region: eu-west
      bucket: lab-anthive-restricted
      prefix: intern                # this site's folder in that bucket, same rules as s3.prefix
      use_path_style: false
      api_access: read              # none | read | write, as s3.api_access
    holstege:
      role: partner
      mode: ro
      endpoint: s3.partner.example
      region: partner-region
      bucket: holstege-anthive
      prefix: ''                    # the partner's own s3.prefix (its _shared/ sits at the bucket root)
      label: Holstege lab           # shown to users as the source of the data
      accept_agreements: [open, cellxgene, mta]
      agreement_ref: MTA 2027-014   # the agreement between the two labs
  placement:
    restricted: restricted          # agreement class -> bucket name (default: the restricted bucket when one exists)
```

Rules, checked by `config.get_buckets` and by `ant-stack load_site`:

- The name matches `[a-z][a-z0-9_]{0,31}` and is not `home` (the `s3:` block is `home`).
- Exactly one home bucket, the `s3:` block. A `buckets:` entry with `role: home` is refused.
- At most one bucket with `role: restricted` in this proposal. Tiers would allow more (see "Later").
- A partner bucket must have `mode: ro`. `mode` and `role` are closed vocabularies; an unknown value is an
  error in every process, lenient servers included, because a silent fallback would change what may be
  written. `s3_buckets` joins `config.CRITICAL_KEYS` and `_CRITICAL_BLOCKS` for that reason.
- No two buckets may have the same bucket name, whatever their endpoints. DuckDB's `s3://bucket/key` URLs carry
  no endpoint, so ant-serve could not tell two such buckets apart (section 3).
- A restricted bucket must not be the home bucket (same endpoint and bucket name) and must not lie inside it.

### Backwards compatibility

A site without `s3.buckets` has one bucket, `home`, and every helper returns what it returns today:
`config.get_buckets(cfg)` gives `{'home': <the s3 block>}`, the placement of every dataset is `home`, and every
key is the key of today. Nothing in the store changes (no new `.md` fields are written for home datasets). The
existing tests must pass unchanged; a new test compares, for a single-bucket config, every key that `lib/storage`
computes with the key the old code built.

### Precedence and secrets

Per field, the same order as the other location settings: env > secret file > `anthive.yaml`.

| Where | Home bucket (unchanged) | Bucket `<name>` |
| --- | --- | --- |
| env | `ANT_S3_*` (ant_s3 only), none in `lib/config` | `ANTHIVE_S3_<NAME>_<FIELD>` (`_ACCESS_KEY_ID`, `_SECRET_ACCESS_KEY`, `_ENDPOINT`, ...) |
| secret files (ant-stack) | `secrets/s3_access_key_id`, `s3_secret_access_key` (rw); `s3_read_*` (api read) | `secrets/s3_<name>_access_key_id`, `s3_<name>_secret_access_key` (rw or the partner's pair); `s3_<name>_read_access_key_id`, `s3_<name>_read_secret_access_key` (api read); `s3_<name>_incoming_*` (deposit presigning, restricted only) |
| anthive.yaml | `s3:` | `s3_buckets.<name>:` (rendered by ant-stack, keys included per role) |

`ant-stack` renders `s3_buckets` the way `_s3_block(site, role)` renders `s3` today: the ingest and watcher roles
get the rw pair of each rw bucket and the partner pairs, the api gets the pair its `api_access` names, web and
mcp get no keys. `_s3_block` becomes `_s3_blocks(site, role)`, and `secret_files(site)` binds each file only into
the services that use it. A hand-written `anthive.yaml` (a watcher host outside ant-stack) writes the
`s3_buckets:` block directly; `config` also reads `<state_dir>/secrets/s3_<name>_*` when the block has no keys,
like `get_ingestion_s3` reads `incoming_s3_*` today.

`ant_s3` (the old toolkit with `~/.anthive/credentials.yaml`) stays home only.

### `ant-stack check` per bucket

`_check_s3` and `shared_registry_advice` loop over the buckets. New problem ids:

| Id | Level | Finding |
| --- | --- | --- |
| `s3_bucket_key_missing` | problem | a bucket's key file is missing or empty |
| `s3_bucket_unreachable` | advice | list or HEAD fails (network, wrong endpoint); never blocks `up` |
| `s3_bucket_rw_cannot_write` | problem | the rw pair cannot write and delete a probe key `<prefix>_anthive_probe/<site_id>-<random>` in its own bucket (put, HEAD, gated delete) |
| `s3_bucket_ro_can_write` | advice | a read-only pair (a partner's pair, or an `s3_<name>_read_*` pair) can write. For the site's own buckets the probe is a real put to the probe key, removed with the rw pair. For a partner it is a `CopyObject` of an object the pair can read onto the probe key, with a `CopySourceIfMatch` that cannot match: 412 means the key may write, 403 that it may not. It runs only where the endpoint was seen to honour `CopySourceIfMatch` (the self-test of `ingest_pipeline.if_match_selftest`, extended to copies), since a store that ignored the condition would write. Elsewhere check says it cannot test and asks for the partner's word |
| `s3_key_not_scoped` | advice | the pair lists keys outside its prefix (a key scoped to `P/*` is better) |
| `restricted_reachable_with_home_key` | problem | the home rw or read pair can list or read the restricted bucket. This is the property use case A is for, so it fails `check` |
| `s3_bucket_name_duplicate`, `s3_restricted_is_home` | problem | the config rules above |
| `restricted_in_home`, `public_in_restricted` | problem (does not block `up`) | from the store audit (section 4); taking the site down would not move the data |
| `storage_misplaced` | advice | a dataset whose recorded bucket is not the one its status asks for |
| `partner_unavailable` | advice | partner datasets that cannot be read now |
| `central_watcher_multi_bucket` | problem | a site with `datasets.central_watcher` and a restricted bucket (not supported before phase 3) |

## 2. Which bucket holds a dataset

### Declared and recorded

Two things are kept apart: where a dataset **should** be (its placement, derived from rules) and where it **is**
(recorded). Readers follow the record; writers check that the record equals the placement. Without the record a
status change would point every reader at a bucket that does not hold the data yet.

| Field | File | Written by | Meaning |
| --- | --- | --- | --- |
| `storage: <bucket name>` | collection `index.md` | a curator (or `ant partner adopt`) | override for every dataset of the collection |
| `stored_in: <bucket name>` | dataset `.md` | the first push to a non-home bucket, `ant storage move`, `ant partner adopt` | where the dataset's objects are; absent means `home` |

Both are catalogue fields, so they live in the `.md` (not the `.h5ad.mus`), travel with the h5adstore git history
to read-only mirrors, and are read by every tool that walks the store, as `shared_folder` is (the same argument
as in `doc/DESIGN_shared_bucket.md`). `stored_in` is absent on every dataset today, which is correct: they are all
in the home bucket.

### The one resolver: `lib/storage.py` (new)

```python
placement(md_path, store_root, cfg, annotation=None) -> Placement   # bucket name + reason
recorded(md_path) -> str                                            # stored_in, default 'home'
locate(rel, store_root, cfg) -> ObjectLocation                      # bucket name, physical bucket, key
target_for_write(md_path, store_root, cfg, annotation=None) -> ObjectTarget  # raises PlacementError
data_class(annotation, cfg) -> 'restricted' | 'public' | 'private_open'
```

`placement` decides in this order:

1. The collection's `index.md` `storage:` names a partner bucket: that bucket (reason `partner`).
2. The collection's `storage:` names a rw bucket: that bucket (reason `collection_override`), unless it breaks
   the class rule below, which makes it an error, never a silent fallback.
3. The agreement class of the resolved annotation (`dataset_status.status_summary`): `restricted`, an unlisted
   agreement and a missing agreement (open question 1) go to `placement.restricted` when a restricted bucket is
   configured (reason `agreement`).
4. Otherwise `home` (reason `default`).

The class rule, checked by `placement` and again at write time: a restricted bucket never receives a dataset with
`access: public`, and the home bucket never receives a restricted one. Open private data (18 datasets today) may
sit in either; a collection override can keep a collection such as Hou2025 together in the restricted bucket, but
only for its private datasets, since its public ones may not go there. A per-dataset placement already splits a
mixed collection correctly, so the override is for keeping things together, not for correctness.

`locate(rel)` maps any store-relative path to an object:

| Path | Bucket |
| --- | --- |
| a dataset bundle file (`shared_data.is_bundle_name`: `.h5ad`, `.duckdb`, `.layer.*.parquet`, `.scores.parquet`, `.de.parquet`, `.h5ad.mus`) | the dataset's recorded bucket; below its `shared_folder` when that is live |
| `<Group>/_versions/<basename>/...` | the dataset's recorded bucket |
| `<Group>/static/artefacts/<scope>/...` | the artefact's placement (section 3) |
| `<Group>/static/...` other files | the collection's bucket: the most restrictive placement of its datasets |
| `_facet_tests/<Group>/...` | the collection's bucket (the per-sample sidecars hold donor-level pseudobulk) |
| root files, `_catalog/`, `_library/`, `_library_index/`, `_gene_stats_cache/`, `_module_variability_cache/`, `_gene_variance_cache/`, `_facet_tests/` root files | home (open question 3 asks whether the fleet-wide summaries of restricted datasets may stay there) |

### The existing `s3_bucket` / `s3_key` stamps

The `.h5ad.mus` machine keys (`sidecar_merge.S3_KEYS`: `s3_bucket`, `s3_key`, `s3_url`, `s3_etag`,
`s3_uploaded_at`) are written by mus at deposit and re-stamped by `restamp_s3_block` after every catalogue push.
They stay records, never routing: no reader takes a bucket from them, because they are mus's format (Mark's
separate tool), they name a physical bucket rather than a logical one, and a stale stamp must not send a reader
to the wrong place. What changes:

- every caller of `restamp_s3_block` (`Pipeline._push_catalog`, `H5adMerger` post steps,
  `shared_data._restamp_mus`) passes the bucket and endpoint of `locate`, so the stamp names the bucket the h5ad
  was pushed to;
- `ant storage move` re-stamps them after a verified move;
- the audit maps a stamp (`s3_bucket` plus the endpoint in `s3_url`) to a configured bucket and reports
  `stamp_mismatch` (warning) when it is not the recorded one.

### Partner datasets in the catalogue

Options considered:

| Option | What the site gets | Verdict |
| --- | --- | --- |
| The partner's `_catalog/manifest.json` | names, basenames, titles; no `.md`, no annotation, no checksums | not enough to serve |
| A listing of the partner's catalog prefix | files and the `.h5ad.mus` the watcher pushes; no `.md` (no `api:` facet mapping, caveats, version) | not enough; keys can change under us |
| The partner's `_shared/` folders (`lib/shared_data.py`) | immutable, content-named folders with `_manifest.json` (every file's sha256 and size) and `_publisher.<site_id>.json`, which carries the `.md`, `.h5ad.mus` and group `index.md` texts | **chosen** |
| Read access to the partner's h5adstore git repo | full metadata and history | possible later for metadata, does not tell where the bytes are |

The shared folders were made so that a site can adopt a dataset from the bucket alone (`shared_data.adopt`), and
their content-derived names mean an object we read can never change under the same key. So a partner is an
Anthive site (2.52 or later) that runs `ant shared publish` for the datasets it shares. A partner that does not
run Anthive is not supported in this proposal (open question 5).

`ant partner` (new, `bin/ops/ant-partner` over `lib/partner.py`):

- `ant partner list <bucket>` lists the partner's `_shared/*/_manifest.json` and publisher records: dataset,
  version, agreement and owner (from the publisher's `.h5ad.mus` text), size, publish time.
- `ant partner adopt <bucket> <folder>` verifies the folder (`shared_data.verify_folder` through the read-only
  client), refuses an agreement the bucket's `accept_agreements` does not list (a missing agreement counts as
  restricted, as everywhere), refuses a group folder name or `group_id` that this store already uses for another
  collection (the pointer rule of `shared_data.pointer_of` needs the partner's `rel_dir`, and two collections with
  one group id would collide in `_resolve_db_id`), then writes the group `index.md` with `storage: <bucket>`, the
  `.h5ad.mus` and the `.md` from the publisher record, adding `stored_in: <bucket>`, `shared_folder: <folder>`, a
  `partner:` block (`bucket`, `site_id` of the publisher, `folder`, `published_at`, `adopted_at`) and a caveat
  that the data are served read-only from that partner's bucket. It downloads nothing. It does not commit the
  store, like `ant shared adopt`.
- `ant partner update [<db_id>|--all]` looks for a newer folder of the same `rel_dir` and basename (another
  sha12), shows the `.md` and `.h5ad.mus` diff, and on `--apply` writes the new texts and pointer, keeping the
  local keys (`stored_in`, `shared_folder`, `partner`, the local caveat). Local edits to other keys are shown in
  the diff and lost on apply. The old folder is the partner's to delete.
- `ant partner status` lists every partner dataset with its state (section 4).

The partner owns the metadata and the version number. This site adds no version bump of its own; the adoption is
recorded as a caveat (open question 7, since the house rule asks for a bump and changelog per decision).

The dataset status of a partner dataset is the partner's: its `agreement`, `agreement_ref` and `owner` come with
the publisher's `.h5ad.mus`. Its owner is the partner lab, which the site adds to `dataset_owners` (otherwise
`owner_not_listed` warns). The agreement between the two labs is the bucket's `agreement_ref`, shown to admins.
The site's existing checks (`restricted_data_anonymous`, `restricted_data_public`, the ant-serve startup log)
treat partner datasets like any other.

## 3. Every reader and writer

### The client layer: `BucketRouter` for N buckets

`lib/s3_router.BucketRouter` today maps a bucket name to one of two clients. It becomes a router over every
configured bucket, built once per process by `storage.clients(cfg, purpose)`:

- keyed by the physical bucket name (unique by the config rule), with the logical name, mode and role attached;
- every call that writes (`put_object`, `upload_file`, `copy_object` and `copy` to that bucket,
  `create_multipart_upload`, `upload_part`, `complete_multipart_upload`, `delete_object(s)`) on a `mode: ro`
  bucket raises `GateRefused` before any request is sent. This sits below the gate, so a writer that forgot the
  gate still cannot write a partner's bucket. `abort_multipart_upload` stays allowed only for uploads the same
  process started, as today;
- a copy between two clients is streamed (`streamed_copy`, unchanged: ETag-pinned GET, sha256 against the
  target metadata before completing). A copy within one client stays server-side. A restricted bucket at
  another provider therefore costs one stream per moved object;
- `purpose` picks the key pair: `write` (ingest, watcher, ant-sync push), `read` (api with `api_access: read`),
  `presign` (deposit presigning). A bucket whose pair is missing for that purpose has no client, and a call
  for it raises a clear `ConfigError`, never a fallback to another bucket's keys.

`ant-ingest-watch s3_clients` builds this router instead of the two-pair one; the ingestion bucket of
`config.get_ingestion_s3` becomes one more entry.

### The gate per bucket (`lib/s3_gate.py`)

`S3Gate` is already per (client, bucket); `site_identity(cfg, bucket)` learns the bucket's own prefix from
`get_buckets`, so a restricted bucket's roots are its `prefix`, its catalog prefix and its incoming and staging
folders. Added:

- `mode: ro` refuses every `check_delete` and `check_write` (a second layer under the router);
- `check_write(key, data_class=...)` refuses `restricted` on a non-restricted bucket and `public` on a
  restricted bucket. Callers pass the class from `storage.target_for_write`, computed from the annotation at the
  moment of the write, never from a cache;
- the registry `_shared/_sites/`, `shared_refs.json` and `ant shared gc` work per rw bucket:
  `catalog_manifest.write_shared_records` writes the site record and the reference list into every rw bucket
  where the site has a prefix, and `ant shared gc --bucket <name>` sweeps one bucket. Nothing of this runs on a
  partner bucket.

### Readers and writers

| Code | Today | Change |
| --- | --- | --- |
| ant-serve `DatabaseRegistry._scan_databases` | lists `.duckdb` below `s3.prefix` and in `_shared/` of one bucket | lists per bucket that holds recorded datasets; a partner dataset is HEAD-checked in its folder; a failed listing marks that bucket's datasets unavailable instead of dropping them (section 4) |
| ant-serve `_build_s3_url`, `_dataset_s3_key`, `_s3_head_size`, `list_artifacts`, `artifact_download` | home bucket and prefix | `storage.locate`; presigned with the dataset bucket's read pair |
| ant-serve `ConnectionPool._configure_s3` | one secret `_s3` | one `CREATE SECRET _s3_<name> (..., SCOPE 's3://<bucket>/<prefix>')` for the bucket of the dataset being opened only, so an instance of a home dataset holds no restricted key; `allowed_directories` gets that bucket's folder |
| `analytics.execute_query`, `run_query_json`, `query_json_answer` (`s3_config=registry._s3_config`) | home keys passed to every worker | `registry.s3_config_for(db_id)`: only the dataset's bucket |
| ant-serve `paper_file`, library sync | home | unchanged (library stays home) |
| `ant sync push` (`cmd_push`, `_s3_key`, `_push_shared`, `_finish_detachments`) | every file to `<prefix><rel>` of one bucket | each file through `storage.target_for_write`; refused (printed `[REFUSED]`, push goes on) when the recorded bucket is not the placement (`misplaced: run ant storage move`); a partner dataset's files are never pushed |
| `ant sync pull`, `_s3_objects`, `_s3_index_with_mtime`, `_run_priority`, `_apply_shared_overlay` | one listing | one listing per bucket that holds recorded datasets, merged by store path; partner files pulled only with `sync_policy.partner_pull: true` (open question 8); `_in_store_namespace` and `_print_foreign` per bucket |
| `ant sync evict`, `plan` | local only | unchanged; `plan` shows a bucket column |
| `ant sync status` | one bucket | per bucket, plus `misplaced` and `stray` rows from the audit |
| `ant sync stamp-sha256` | one bucket | rw buckets only |
| `ingest_pipeline.Pipeline._push_catalog`, `_upload`, `_verify_catalog`, `_catalog_key` (`PipelineConfig.bucket`) | one catalogue bucket | the target of `storage.target_for_write` for the item (its sidecar is in hand); the incoming bucket stays `PipelineConfig.incoming` |
| `ingest_versions.archive_s3`, `plan_purge`, `purge` | catalogue bucket | the dataset's recorded bucket |
| `ingest_watch.Watcher.poll`, `delete_consumed` | one incoming prefix | one incoming prefix per rw bucket that takes deposits (home and restricted), each with its own gate; `if_match_selftest` cached per bucket |
| `catalog_manifest.write_manifest` | `<prefix>_catalog/manifest.json` in the data bucket | unchanged, home only: mus reads it there, and it holds names and titles, no data. The site record and refs go to every rw bucket |
| `h5ad_merge.H5adMerger` (`self.bucket`, `_push`, `_upload`, archive, restamp) | one bucket | the dataset's recorded bucket; the merge refuses a misplaced dataset |
| `artefact_pipeline.ArtefactPublisher` (`bucket`, `catalog_prefix`), `artefacts.ArtefactService` (`settings['bucket']`, presign) | the data bucket | per artefact (rule below) |
| `dataset_deposit.DepositService` (`DepositSettings.bucket`, `catalog_bucket`, `catalog`, `_published_files`), `artefact_deposit` | one presigning bucket | staging and incoming in the bucket of the deposit's placement; a metadata-only update reuses the published h5ad from the dataset's recorded bucket |
| `remote_deposits.RemoteSites` (`catalog_bucket`) | one | unchanged in phase 1; a central watcher with several buckets is phase 3 |
| `lib/de_storage.py`, DE sidecar push in `artefact_pipeline` | data bucket | the dataset's recorded bucket (a `.de.parquet` is a bundle file) |
| `scores_parquet`, layer parquets | pushed as bundle files | follow the dataset |
| `library_sync` | home | unchanged |

### Artefacts

An artefact goes where its most restricted input lives:

- scope a dataset (`<Group>/static/artefacts/<db file id>/...`): the dataset's placement, so a `de_table` or a
  figure of a `synapse` dataset lands in the restricted bucket;
- scope `_group`: the most restrictive placement of the collection's datasets, the same rule
  `artefacts.AccessPolicy` uses for visibility;
- an analysis collection without datasets: the most restrictive placement of its `made_from` datasets, else home.

An artefact with `made_from` naming a restricted dataset already gets the `made_from_internal` hold; the bucket
rule is separate from that hold and applies whether or not an admin releases it. `get_artefact_settings` gets
the read pair per bucket instead of the single `artefacts_s3` pair (which stays the home bucket's).

### Deposits of restricted data

Uploads are presigned before the server has seen the sidecar, so the agreement must be known at create time:

- `POST /datasets/deposit` takes an optional `agreement` for a new dataset. With a restricted bucket configured
  it is required (422 `agreement_required`). An update takes the placement of the stored dataset.
- The server resolves the placement (collection override, then the agreement class; a missing or unlisted
  agreement counts as restricted) and presigns into `<bucket prefix>__deposits/<site_id>/` of that bucket with
  that bucket's presigning pair (`s3_<name>_incoming_*`).
- At complete, the sidecar is read back (`dataset_deposit` already does). When its agreement class does not fit
  the bucket the files went to, complete refuses (`agreement_mismatch`). If restricted data went to a
  non-restricted staging folder, the staged objects are deleted at once (the gate allows the site's own staging)
  and the depositor is told to deposit again. Open data that went to the restricted staging only gets refused.
- The copy into `__incoming/` and the watcher's publication stay within that bucket.

So restricted data never touch the home bucket, staging included. vark sends `agreement` from the sidecar it
already builds in `vark datasets init` (section 5).

## 4. Safety

### Enforced at write time, checked twice more

1. The router refuses every write to a `mode: ro` bucket (no request leaves the host).
2. `storage.target_for_write` refuses a misplaced dataset and a placement that breaks the class rule.
3. The gate of the target bucket checks the class again with the key (`check_write(key, data_class)`).
4. `ant-stack check` reports config-level breaches and runs `storage.audit(listing=False)`, which compares
   `stored_in` with the placement of every dataset in the store.
5. `ant storage audit` (new, read-only) lists every rw bucket below the site's prefixes and every live shared
   folder and reports, per dataset, inactive ones included:

| Finding | Level |
| --- | --- |
| `restricted_in_home`: an object of a restricted dataset (bundle, version, artefact, facet results) in the home bucket | error |
| `public_in_restricted`: an object of an `access: public` dataset in the restricted bucket | error |
| `misplaced`: `stored_in` is not the placement | warning |
| `stray`: objects of a dataset in a bucket other than `stored_in` (left after a move, or written by hand) | warning |
| `restricted_versions_in_home`: noncurrent versions of a restricted object in a versioned home bucket (only when the pair may list versions) | error |
| `stamp_mismatch`: the `.h5ad.mus` stamp names another bucket | warning |
| `missing`: no objects in the recorded bucket and no local copy | warning |

It writes a TSV and a JSON report and exits 1 on errors. A tests-level rule like the one in
`tests/test_s3_gate.py` fails on `_s3_config['bucket']`, `cfg['s3']['bucket']` or `s3_cfg['bucket']` outside
`lib/config.py`, `lib/storage.py` and `bin/ops/ant-stack`, so a new writer cannot skip the resolver.

### A dataset whose status changes

When an agreement changes (a `vib` dataset is released as `open`, or a dataset turns out to be ROSMAP-joined
and becomes `synapse`), its placement changes at once but its objects do not. From then on it is `misplaced`:
readers keep serving it from `stored_in`, every pusher refuses it, the audit and `check` name it. A change to
restricted also leaves data in the home bucket, so for that direction the finding is `restricted_in_home` until
the move is done. The move is explicit:

```
ant storage plan                      # read-only: misplaced datasets, objects, sizes, what a move would copy
ant storage move <db_id> [--all-misplaced] [--apply]
ant storage drop-old <db_id> --apply --approved-by <admin>
```

`move` (dry run unless `--apply`):

1. Lists every object of the dataset in the recorded bucket: bundle files, `_versions/`, its artefacts, its
   facet test files, a live shared folder.
2. Copies each one to the target bucket below the target's prefix, through the router (server side within one
   client, streamed across clients), pinned to the source ETag, with `sha256` metadata.
3. Verifies each target by HEAD (size, sha256 metadata) and, for files with a local copy, by ETag against the
   local file, as `Pipeline._verify_catalog` does.
4. Switches the pointer: writes `stored_in` in the `.md` (`md_edit`, verified minimal edit), re-stamps the
   `.h5ad.mus`, adds a caveat naming the status change and the move (house rule) and bumps the PATCH version.
   It does not commit; the admin commits and pushes the store like after `ant shared publish`.
5. Records the move in `<ingest_state_dir>/storage_moves.json` (`copied`, `switched`, `old_pending`, `deleted`).

A shared dataset (live `shared_folder`) is copied to the same folder name in the target bucket's `_shared/`,
which the content-derived name allows. Each site that points at it moves its own `.md`; the old folder in the
home bucket becomes unreferenced and `ant shared gc` removes it after its grace period.

`drop-old` deletes the old copies only when an admin names themselves (`--approved-by`), the switch is in the
store's git history on its remote (so read-only mirrors read the new place, the rule `drop-own-copy` already
follows), a grace period has passed (`storage.drop_grace_days`, default 7), the target is verified once more, and
no pending deposit reuses the old keys (`shared_data.pending_reuse`). Deletes go through the gate of the old
bucket. In a versioned bucket a delete leaves a noncurrent version, readable with the old key for the lifecycle
window (30 days in the guide's recommendation). For a move out of the home bucket that is the exposure use case A
wants gone, so `drop-old` also deletes the noncurrent versions of those keys when the pair may (`DeleteObjectVersion`)
and otherwise says that they stay until the lifecycle rule removes them.

### Local store and caches

The local h5adstore stays one tree. Store paths do not change, only the remote key of a file does. Local files of
restricted datasets are on the server's disk as today; use case A is about bucket keys, not about the host.
Hard links (`adopt`, `_versions/`), the swap journal and `durable_io` are unaffected. The watcher's `_pull/`
cache and work dirs are local. ant-serve reads remote duckdbs through httpfs without a disk cache; the metadata
cache (`<tmp_dir>/metadata_cache.json`) holds metadata only. The presigned links ant-serve hands out name the
endpoint, the bucket and the access key id of the read pair (never the secret), so the bucket of a restricted
dataset is visible to a user who downloads its h5ad (open question 13).

### Failure modes of a partner bucket

| Event | What the site does |
| --- | --- |
| Unreachable (network, endpoint down) | The scan keeps the dataset in the catalogue with its metadata (from the local `.md`) and marks it `unavailable` (`source_unreachable`). Data routes answer 503 with `X-Anthive-Unavailable` and `Retry-After`. A probe every `storage.partner_probe_minutes` (default 10) and every rescan flips it back. Never dropped, unlike today's home behaviour (`log.warning("S3 listing failed; S3-only datasets skipped")`), which this proposal also changes for every bucket |
| The partner deletes the folder (its gc, or by hand) | HEAD 404: `unavailable` with `missing`; `ant partner status` and `check` name it; `ant partner update` adopts a newer folder when there is one. Our site cannot register in their bucket, so their gc does not know we use a folder (open question 6) |
| The partner rewrites an object | Not possible without a new folder name for a well-behaved partner; a size or sha256 metadata that differs from the manifest at the scan's HEAD marks it `unavailable` (`integrity`) and it is not served |
| Key revoked or expired | 403: `unavailable` with `access_denied` for every dataset of that bucket, one log line per bucket, `check` reports `partner_unavailable` |
| The partner's agreement with us ends | Remove the bucket from `site.yaml`: its datasets become `unavailable` (`bucket_not_configured`); `ant partner remove <bucket>` retires their `.md` files (`.inactive`, recoverable) |

Unavailable datasets stay in counts and lists, marked; cross-dataset routes leave them out of computations and
say so, as they do for datasets without facet results.

## 5. What users, admins and clients see (AA)

| Channel | Change |
| --- | --- |
| REST, everyone | `/databases` and `/databases/{id}/info` add `available` (bool), `unavailable_reason` (`source_unreachable`, `missing`, `access_denied`, `integrity`, `bucket_not_configured`; absent when available) and `served_from` (`{kind: site}` or `{kind: partner, label}`). No bucket name, endpoint or prefix. The name `storage` is taken (`/module_scores` uses it for duckdb vs sidecar), so the admin field is `data_location` |
| REST, admins | `data_location` on `/databases/{id}/info`: `{bucket, role, mode, placement, placement_reason, misplaced, state}`; `GET /stats` adds counts per bucket and per state; `GET /admin/storage` lists the buckets (name, role, mode, reachable, dataset counts, last audit) |
| Web | dataset page and list: a "from partner X" badge and an "unavailable" badge for everyone; admins see a storage line. Help page: a topic on partner data and unavailable datasets (`lib/help_content/`), in the same round |
| MCP | `get_dataset_info` and `search_datasets` print "served read-only from partner X" and "unavailable now (reason)". `catalog_stats` shows the bucket counts to admins. No new tool; nothing that moves data goes to the MCP |
| vark | readers: none needed (new fields are optional; check vark's field mapping, `reference_vark_cli_schema`). Deposits: `vark datasets upload` sends `agreement` at create from the sidecar; older vark gets 422 `agreement_required` on a site with a restricted bucket |
| pyvark | readers: none needed. If it creates dataset deposits, the same `agreement` field |
| skills | `anthive-dataset-deposit`: the agreement now also decides where the data are stored, and `agreement_required`. `anthive-server-setup`: several buckets in `site.yaml`, the secret files, the new `check` ids |
| docs | `doc/DEPLOY_CONTAINERS.md` new section "Restricted data in its own bucket" and "Serving a partner's datasets"; `site.example.yaml`; `doc/API_CHANGELOG.md`; `lib/CLAUDE.md` (`storage.py`, router, gate); `bin/ops/CLAUDE.md` (`ant-storage`, `ant-partner`) |

## 6. Migration, phases, tests

### Phases

| Phase | Content | Why in this order |
| --- | --- | --- |
| 0 | Config model and checks (`get_buckets`, ant-stack secrets and `check` per bucket), `lib/storage.py` (`placement`, `recorded`, `locate`), the N-bucket router with read-only refusal, the gate per bucket, ant-serve readers through `locate` (scoped DuckDB secrets, per-dataset `s3_config_for`, presigning), the unavailable state, the static test. No behaviour change on a single-bucket site | Every later phase needs it; it can ship alone and be verified on the existing sites with no new bucket |
| 1 (A) | Writers (ant-sync, pipeline, versions, merge, artefacts, deposits with `agreement`, gc and registry per bucket), `ant storage plan / audit / move / drop-old`, `check` findings, vark change, docs; migrate the dev site | A fixes an exposure that exists now: 73 restricted or unclassified datasets sit in a bucket whose key pair several sites and hosts hold. It also changes the writers, where a mistake would leak data, so it should get the review time first |
| 2 (B) | `ant partner list / adopt / update / status / remove`, `served_from`, partner probes and failure states, the read-only key probe, docs and help | B is read only, so most of its reader side is done by phase 0. It needs a partner that publishes shared folders to test against, which does not exist yet |
| 3 (later) | A central watcher with several buckets (`remote_deposits`, `get_ingestion_s3`), tiers, provider migration | See "Later" |

If Mark has a partner waiting and no urgency on A, phases 1 and 2 can swap: phase 2 touches no writer.

### Migrating the dev site (phase 1)

1. Create the restricted bucket with its own key pair that cannot reach the home bucket and that the home pair
   cannot reach. Whether the provider can scope a key pair to one bucket decides between another project of the
   same provider and another provider (open question 4). Turn on versioning and the 30 day lifecycle rule.
2. Put the keys in `secrets/s3_restricted_*`, add `s3.buckets.restricted` and run `ant-stack check`
   (`restricted_reachable_with_home_key` must not fire).
3. `ant storage plan` (read-only): it should list 87 datasets (71 restricted and 2 without agreement that are
   active, 14 inactive) with their objects and sizes.
4. `ant storage move --all-misplaced --apply`, commit and push the h5adstore, restart the stack. Check every
   moved dataset through `/databases/{id}/info` and one query.
5. Wait for the grace period and for every mirror to pull the commit, then
   `ant storage drop-old --all --apply --approved-by mark`. `ant storage audit` must then report no error.
6. Rotate the home key pair. Data that were in the home bucket before the move may already have been copied by
   anyone who held that pair; the move protects from now on, not backwards.

### The lab's other sites

Each site runs `ant storage plan` on its own store after phase 0 (read-only). A site that holds no restricted
datasets changes nothing. A site that holds restricted datasets gets the restricted bucket with its own prefix
there (the bucket can be shared by several sites like the home bucket, with the registry and gate per bucket).
A public site whose private restricted datasets are hidden either gets the restricted read pair or drops those
datasets (open question 9).

### Tests

- Unit: `get_buckets` (rules, legacy config gives home only), `placement` table tests (every agreement, missing,
  unlisted, collection override, class rule violations, partner), `locate` for every path kind, the router's
  read-only refusal with a recording fake (no request sent), the gate's class check, `target_for_write` on a
  misplaced dataset, `ant-stack` rendering and `check` with `SHARED_PROBE_CLIENT`-style fakes, the static test
  against direct bucket use, the ant-serve secret per instance (an instance of a home dataset has no restricted
  secret), deposit create and complete with matching and mismatching agreements.
- Regression: the whole current suite unchanged on single-bucket configs, plus a key-for-key comparison of old
  and new key builders.
- End to end, `tests/test_multi_bucket_minio.py` modelled on `tests/test_shared_bucket_minio.py`: three MinIO
  servers on free ports with different root credentials stand for three providers (home, restricted, partner), so
  key separation is real and copies between them stream. After each step the test lists every bucket and checks
  that nothing it did not expect changed. Scenarios:
  1. an open and a restricted deposit through the watcher land in home and restricted; home holds nothing of the
     restricted one, staging included;
  2. a status change makes the dataset misplaced, `ant sync push` refuses it, `move` copies and verifies,
     `drop-old` refuses without approval and before the grace period, then deletes only the old copies;
  3. `ant storage audit` finds a planted restricted object in home and a planted public object in restricted;
  4. the partner server publishes a shared folder, `ant partner adopt` writes the `.md`, the dataset is read through
     the read-only pair, and every write path (push, merge, artefact, gc) is refused with the partner server's
     objects unchanged;
  5. the partner server stopped, its folder deleted and its key changed give `unavailable` with the right reason,
     and the dataset comes back when the server does;
  6. `check` reports a read-only pair that can write (a MinIO user with a write policy) and a home pair that can
     read the restricted bucket (one server holding both buckets);
  7. if the httpfs extension is available offline, ant-serve opens a restricted and a partner duckdb from MinIO.

## Later: tiers and provider migration

- **Tiers** (for example a cold bucket for inactive or large datasets): more roles and more placement rules in
  the same resolver, evaluated in order after the class rule (`placement: {inactive: cold}`), with the class rule
  still checked per bucket (a cold bucket is either restricted or not). The recorded `stored_in` and
  `ant storage move` already do the work; only the rules are new.
- **Provider migration**: add the new provider as a second rw bucket, `ant storage move --all --to new`
  (streamed copies, verified), then make it the home bucket by swapping the `s3:` block and the entry, with
  `stored_in` rewritten by one `ant storage rename-bucket old new`. The per-dataset record lets the move run over
  days while the site serves from both.

## Open questions for Mark

1. Datasets without an agreement (Gazestani2023/microglia, Yang2022_BBB) count as restricted for placement (fail
   closed, the same rule as an unlisted agreement)?
2. Open private datasets (18 active) stay in the home bucket by default, and a collection override may move a
   whole collection's private datasets to the restricted bucket?
3. Summary statistics of restricted datasets: the per-dataset DE tables and facet gene results follow the dataset
   in this proposal, but the fleet-wide files (`gene_stats_index.parquet`, the variance and module variability
   caches, the facet cohort tables) mix all datasets and stay in home. Is that allowed under the Synapse and VIB
   terms, or must they be split or move to the restricted bucket?
4. Which provider and region for the restricted bucket? Can the current provider scope a key pair to one bucket
   (if its keys are per project, a second bucket in the same project does not separate anything)?
5. Who is the first partner, and does it run Anthive 2.52 or later so it can publish shared folders? Is a partner
   without Anthive needed?
6. A partner's `ant shared gc` cannot see that we use its folders. Agree a retention with the partner, or let a
   partner grant us write rights to our own registry record and reference list in its bucket only (which breaks
   "every write refused")?
7. Partner metadata: is a local caveat without a local version bump enough, and may an admin keep local edits of a
   partner's `.md` across `ant partner update`?
8. May a site pull a partner's files to local disk (`partner_pull`), or must they only be read remotely?
9. Public sites that hide private restricted datasets: give them the restricted read pair, or drop those datasets
   there?
10. Central watcher sites with a restricted bucket: phase 3, or not needed?
11. After the dev migration: rotate the home key pair, and purge the noncurrent versions of moved objects at once
    (needs `DeleteObjectVersion` on the home pair) rather than waiting 30 days?
12. Should a depositor be able to ask for the restricted bucket for open data at create, or only curators through
    the collection's `storage:`?
13. Presigned links show the bucket, endpoint and read key id of a restricted dataset to the user who downloads
    it. Acceptable, or should restricted downloads stream through ant-serve?
14. Approval of `drop-old`: the command line with `--approved-by` only, or also a button on the admin page?

# bin/ingest/ — h5ad → duckdb pipeline

The conversion + maintenance tools that turn `.h5ad` files into the
`.duckdb` files served by `bin/api/ant-serve`.

| Tool | Role |
| --- | --- |
| `ant-convert` | Full rebuild of a `.duckdb` from a `.h5ad`. Refuses if `__pending_cols` is non-empty (`--force-discard-pending` to override), checked again under the duckdb writer lock right before the served file is unlinked (in-place) or replaced (staged) (`_replace_served_duckdb`). Always stores the obs columns the `api:` section reads (`add_api_source_columns`, `obs_derive_forms.api_source_columns`), whatever the include lists say, and prints them. `--group-id` fills `{group_id}` when the folder has no `index.md` (the watcher passes it). Reads obs, var and obsm into memory but X and the layers from disk, one melt chunk at a time (`LayerReader`: CSR as an anndata sparse dataset, dense as h5py; CSC and pre-0.7 files are loaded whole), so peak memory is DuckDB's `duckdb_memory_limit` plus a chunk, not the matrix size. Refuses (before any destructive step) an `.md` whose `layers_include` is missing or empty while the h5ad has X or layers (`check_layers_to_convert`, `LayerReader.matrix_keys`); `--allow-no-layers` builds an obs-only database on purpose. |
| `ant-merge-h5ad` | Thin wrapper around the watcher's versioned merge, `ant ingest-watch merge-pending --now --db-id <id>` (one call per dataset, `--all` for every pending one, `--dry-run` prints the command). Takes a db_id, a readable id or a path to a `.md`, `.h5ad` or `.duckdb` and resolves it through the catalog walk `h5adstore.iter_catalog_entries`. The exit code is the watcher's; its refusals (no config, busy lock, failed gates) show unchanged and there is no in-place fallback. The old in-place merge is gone (it never bumped the version, archived, updated the sha256, pushed or took the watcher lock). |
| `ant-restore-obs` | Writes the obs columns an `.md` lists (`obscat_include` / `obsnum_include`) but the `.duckdb` lacks, reading the `.h5ad` **obs only** (h5py, no X). For datasets converted with empty include lists, where a full `ant-convert` would need the whole h5ad in RAM (over 100 GB for Gabitto2024 ExN). Goes through `AnnotationWriter(verbatim_names=True)` with `record_pending=False`: author column names with spaces are accepted and nothing lands in `__pending_cols` (the columns are already in the h5ad). `plan` / `apply`; afterwards run `ant-rebuild-obs-views --only <db_id>`. |
| `ant-build-all` | Walk the whole h5adstore, rebuild stale `.duckdb` (h5ad newer than duckdb), refresh `.md` (sha256/n_obs/layer_stats). Parallel-friendly. |
| `ant-h5ad-check` | Validate one `.h5ad` against the ingestion contract — log-norm in `.X`, raw counts in `layers['counts']`, embedding present, etc. |
| `ant-drop-indexes` | Rewrite existing `.duckdb` files without the redundant ART indexes older ant-convert runs created (flock + sentinel + ant-serve release/restore, verified content, atomic swap). `--dry-run` first. |
| `ant-duckdb-check` | Validate a `.duckdb` schema (`__cells`, `__genes`, `__obscat`, `__obsnum`, `__layer__*`, views, schema_version). |
| `ant-ingest-check` | **Read-only** check of a dataset submission (a group folder or one h5ad) before publication: 33 checks with frozen ids (`ant ingest-check --list-checks`), JSON report `anthive.ingest_check/1` plus markdown, exit 0 / 1 / 2. Runs `ant-convert` on a hard-linked scratch copy when there is no `.duckdb`, runs `ant-duckdb-check` on a private copy, never writes into the folder or the store. Package `lib/ingest_check/`, thresholds in `lib/ingest_check/thresholds.py` and `lib/facet_rules.py`. Docs: `doc/DATASET_INGESTION.md`. |
| `ant-ingest-index` | Builds the overlap indexes `ant-ingest-check` reads (donor digests with demographics, hashed cell barcodes, gene names per organism) under `config.get_ingest_index_dir()`, never in the store. Incremental; `build`, `status`. |
| `ant-ingest` | Manual ingestion from S3 `__incoming/` (one run by hand). h5ad deposits go through the shared pipeline `lib/ingest_pipeline.py` (pull pinned to the ETag, sha256 against the sidecar, catalogue `.md` fill or version bump, `ant-convert` in `config.get_ingest_work_dir()/manual`, `ant-ingest-check` where errors and held reasons block, atomic placement, rescan, catalog push with re-stamped `s3_*`). The prune ledger lives in `<ingest_state_dir>/pending_prune.json` (the old `<store>/.staging/_pending_prune.json` is read once and renamed `.migrated`). `prune` removes recorded work files and `__incoming/` keys (and clears their ledger entries, also with `--include-catalog-orphans`, whose orphans are only files of datasets the store no longer catalogues: never artefact files, never files of a catalogued dataset that is not local); `purge <db_id> [--keep N]` / `purge --all` remove archived versions (`_versions/`) locally and on S3 with `--dry-run`, a typed confirmation or `--yes`, `--local-only`. A dataset whose `share_with` is not empty keeps its versions on S3 until `--force` (readers use them). `prune` never deletes the files of a collection removed from the store (`ant storage drop-collection` does). DE-only deposits still go through `ant-de-ingest` here. Uses `lib.sidecar_merge`. |
| `ant-ingest-watch` | The S3 watch route (design section 21, how-to in `doc/DATASET_INGESTION.md`): a long-running poller of `ingest_watch.prefix` (`--once`, `status [--json]`, `approve <item> --by NAME`, `reject <item> --by NAME`, `retry <item> --by NAME` for needs_decision/failed after the cause is fixed). Keys with unsafe segments are malformed and never touched. Ready after two identical listings and `settle_seconds`; one item at a time at nice 19 / idle IO; file lock `<ingest_state_dir>/ingest_watch.lock` (shared with `ant-ingest`); SQLite state `ingest_watch.sqlite` (seen/stable/pulled/checked/live/held/failed/needs_decision/rejected, events, deletions, versions). Placement through a swap journal in `<ingest_state_dir>/swaps/` (hidden staged siblings, hard links into `_versions/`, `.md` renamed last; `recover_swaps` before every poll). Updates: minor (data) or patch (sidecar / seed caveats), store-wins sidecar merge with `override_<key>=true`, access/license changes and update-marker mismatches are `needs_decision` (a data_use change is applied with a changelog line and a caveat since 2.47.0); public data is always held. Deletes only consumed keys of a live, served (new sha256 + version via `/info`), catalog-verified item, each HEAD-compared with the pulled ETag right before its delete (`IfMatch` only on top when the `_selftest` check shows the backend enforces it; the lab bucket ignores it), keeping shared static while a sibling is pending; a swap rolled forward by recovery is finished (push, post steps, versions, commit) when its item comes back. Refuses runtime dirs inside the checkout (`make ingest-watch` sets them to `INGEST_WATCH_DIR`). Runs as its own systemd unit or `make ingest-watch`, never under ant-supervisor. API deposits (2.46, `lib/dataset_deposit.py`): an item whose h5ad and sidecar ETags are a completed deposit's gets `Item.deposit` (identity and `update_of` from the record, the deposit id in the content signature, only its own deposit's static/DE files), items locked by a completing deposit wait, an unlinked item carrying `x-amz-meta-deposit` (or any unlinked item with `accept_unlinked: false`) is refused as `needs_decision`, an unreadable deposit store stops the poll, each poll expires stale deposits, deletes the incoming objects of rejected deposits (`clean_rejected`; a reject is final and never continued), sweeps the staging prefix and writes owner caveats (`owner set` command), and after each final state the record, a redacted report copy (`<ingest_state_dir>/deposit_reports/`) and a depositor e-mail are written; the api must share `ingest_state_dir`. Core in `lib/ingest_watch.py`, `lib/ingest_pipeline.py`, `lib/ingest_md_fill.py`, `lib/ingest_versions.py`; tests `tests/test_ingest_watch*.py` (fake S3, runner and server; one test runs the real `ant-ingest-check`). Artefact and collection deposits (2.47, `lib/artefact_pipeline.py`): each poll ends with `ArtefactPublisher.poll` (purges first, then the completed artefact and collection deposits, then a `needs_decision` row for any unlinked object under `<prefix><data_project>/artefacts/`); `plan_items` never turns those keys into dataset items. Several sites, one watcher (2.47, design section 24): the ingestion bucket for incoming, pulls and deletes is `datasets_deposit_s3` (2.47.1, `config.get_ingestion_s3`; `ingest_watch.incoming_s3` only overrides it, `ingest_watch.incoming_bucket` is gone; the catalog stays in `s3.bucket`), site secrets in `ingest_watch.sites_dir` (`<site_id>.keys`), `remote_deposits.RemoteSites` imports the signed `record.json` of known sites before linking (signature over the exact bytes before parsing; objects must carry this deposit's mark and be claimed by no other deposit, a rewrite after signing disputes both; `is_admin` only for `ingest_watch.trusted_admin_sites`) and writes signed `result.json` after the poll; pulled files of remote deposits are checked against the signed sha256; `result-key` and `sites` commands. `ANTHIVE_INGEST_SWAP_PAUSE_SECONDS` is a test hook (pause inside a commit) for the crash-recovery e2e only. Obs-columns deposits (2.47, design section 26) go through the artefact route (`publish_obs_columns`: AnnotationWriter, minor or major bump, duckdb push, `.md` commit; the h5ad untouched). After each poll, inside the lock, `lib/h5ad_merge.py` merges pending obs columns into new h5ad versions in `ingest_watch.merge_window` (gates: load, memory, disk, no pending deposit or unsettled item for the dataset); `merge-pending [--now] [--db-id X]` runs it by hand, `status` lists pending datasets and the last merge. The header needs pandas (AnnotationWriter). A site whose api runs on another host: `ingest_watch.served_elsewhere` (start rules in `ingest_watch.api_mode_refusal`: top-level `api_url` off, no `ingest_watch.api_url` or `--api-url`, `store_git_commit` and `store_git_push` on; without the key an api that is off is still refused) makes no api call anywhere (pipeline guards on `PipelineConfig.served_elsewhere`, `api=None` for the artefact route and the merge), records `served` as NULL (`SERVED_ELSEWHERE_NOTE`), and deletes incoming objects only when the catalog copy is verified and `Pipeline.store_on_remote` finds the item's `.md`, `.h5ad.mus` and `index.md` committed and on the upstream (reason in the row's `incoming_kept`); tests `tests/test_ingest_watch_served_elsewhere.py`. |

## Which tools rewrite files (do not run these on a submission or a live dataset)

- `ant-h5ad-check` rewrites the dataset `.md`, and `bin/meta/ant-check` calls it as a subprocess.
- `ant-duckdb-check` is **not** read-only: it builds a missing `__gene_bins` table inside the database,
  may write `default_layer` into the `.md`, and appends to `./ant-<date>.log` in the working directory.
  Run it on a copy. (It modified a served database once during the P1 work.)
- `bin/meta/ant-md-check` reports only; it writes generated ids only with `--fix` (one-line `md_edit` edit, atomic); `lib/md_check.py` skips `_` folders below the scan
  root, so pass the group folder itself as the root.
- `ant-convert` resolves symlinks: a scratch copy must be a hard link or a copy, or the `.duckdb` lands
  next to the original.

For anything that must stay untouched use `ant-ingest-check`. `ant-ingest` and `ant-ingest-watch` never call
the legacy h5ad checker or `bin/meta/ant-check` (`tests/test_ingest_watch_rules.py` greps their sources).

## DE sidecar

`ant-convert` re-imports `<stem>.de.parquet` into the fresh duckdb (full study rows
included). A failed reimport aborts the conversion (non-zero exit); a staged
build leaves the served duckdb untouched. `ant-duckdb-check` flags sidecar
studies the duckdb lacks.

## Dependencies

These tools rely on `lib/h5ad_utils.py` (load_h5ad, dtype inspection),
`lib/layer_stats.py` (per-layer min/max/median/q90/%zeros), `lib/metadata.py`
(parse/write `.md` frontmatter), and `lib/anthive_db.py` (DuckDB schema).

## Coordination with ant-serve

`ant-convert` needs **read-write** access to the
duckdb, but `ant-serve` holds it **read-only**. The `AnnotationWriter` context
manager (in `lib/anthive_db.py`) handles the dance:

1. POST `/admin/release/{db_id}` to ant-serve → pool closes idle handles, evicts the db key.
2. Open duckdb r/w, do work, commit.
3. POST `/admin/restore/{db_id}` → re-enable.

`--no-coordinate` skips this when ant-serve isn't running.

## Pending columns

`__pending_cols` is the audit trail for obs columns added incrementally by
`bin/annot/ant-score`, `ant-starcat`, `ant-annotate`. `ant-convert` refuses
to rebuild if anything is pending (you'd lose those columns); run
`ant ingest-watch merge-pending --now --db-id <id>` (or its wrapper `ant-merge-h5ad <id>`) first to push
them back into the .h5ad as a new version.

`pending_state_diagnosis()` in `lib/anthive_db.py` is the shared truth used
by `ant-convert`'s guard and `lib/h5ad_merge.py`: returns `clean`,
`only_in_duckdb`, `already_merged`, `unrecorded`, `missing_from_duckdb`.

## Required-h5ad-contract

For ant-convert to accept a file, the .h5ad must have:
- `.X` = **log-normalized expression** (not raw counts, not SCT residuals)
- `layers['counts']` = raw integer counts
- At least one `obsm['X_*']` embedding (UMAP recommended)
- Consistent `var` index (gene symbols, not Ensembl IDs unless you're OK
  with `top_genes` being empty)

See `doc/H5AD_INGESTION_SPEC.md` for the longer form and `doc/DATASET_INGESTION.md` for the checks.

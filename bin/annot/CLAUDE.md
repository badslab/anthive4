# bin/annot/ — module scoring + obs annotation

Compute new obs columns and add them to a `.duckdb` (and eventually back to
the `.h5ad`).

| Tool | Role |
| --- | --- |
| `ant-score` | Scanpy module scores from the **genesetstore** (`data/genesetstore/`) → one numerical obs column per geneset. Default: writes to duckdb via `AnnotationWriter`. `--rebuild` does the legacy h5ad rewrite. |
| `ant-score-ext` / `ant-ucell` | The module scores the facet tests and the Genesets tab use: scanpy-style `score_genes` computed from the duckdb (`ant-score-ext`, sidecar source `geneset`) and UCell (`ant-ucell`, source `ucell`), both written to `<stem>.scores.parquet` (read-only on the duckdb, no ant-serve coordination). Per-cell-type scope, see below. |
| `ant-score-fleet` | `plan` / `run`: score every facet-eligible dataset (and every dataset that already has a sidecar) with each catalog whose cell type scope contains at least one of its cells, via `ant-score-ext` + `ant-ucell`; removes stale catalogs; nice 19, pinned CPUs, resumable state file, pauses on other users' load. Supersedes the two older `ant-score-*-fleet` scripts for scoring (the microglia one also runs starCAT). The facet gate is `facet_data.dataset_eligibility`. |
| `ant-starcat` | Project a dataset onto the `MICROGLIA_V1` starCAT catalog → 43 `starcat__MICROGLIA_V1__*` obs columns. Human-only; needs raw integer counts (not SCT). |
| `ant-annotate` | Load obs columns from a TSV. `status` shows what's pending, `rollback --run-id` reverts a batch. |
| `ant-facet-test` | Replicate-level facet tests (sex, AD vs control, APOE e4, Braak, age per decade, App NL-G-F vs control) by pseudobulk limma-voom per cell type and facet scope (human post-mortem, human xenograft in mouse; pure mouse datasets have no facet layer); exploratory. Output only under `<h5adstore>/_facet_tests/`. R with limma and edgeR from `envs/facet-test-r` (`make facet-test-r-env`, lock `envs/facet-test-r.linux-64.explicit.txt`). See `doc/DESIGN_facet_testing.md`. |
| `ant-facet-test-modules` | Same facets for module scores (shared code in `lib/facet_data.py` and `lib/facet_module_data.py`, GitLab #101): donor means of the `.scores.parquet` scores (variant A) and pseudobulk background-matched scores (variant B, needs counts), OLS + 10,000-shuffle permutation p (default), BH per (dataset, stratum, facet, method). A variant A module with less than 90 percent of a sample's cells scored leaves the BH family (`low_coverage`, GitLab #26). |
| `ant-donor-variability` | How much donors (animals in xenografts) differ per gene and per module, per cell type stratum (>= 12 replicates of >= 40 cells): split-half covariance estimator with TMM on the full replicate, bootstrap intervals, unexplained variance after nested designs (technical block D0, + sex / age / PMI / batch D1, + disease D2, + APOE D3, + Braak D4, + latent factors F), Shapley term shares at n - p >= 30, `excess_z` ranking. Writes `<group>/<stem>.donor_variability[_modules].parquet` + manifest under `_facet_tests/`. Run niced and pinned (`nice -n 19 ionice -c3 taskset -c ...`); `--max-load` defaults to 12 and waits otherwise. Design `doc/DESIGN_donor_variability.md`, library `lib/donor_variance.py`; dataset and module inputs from `lib/facet_data.py` and `lib/facet_module_data.py`. |
| `ant-derive-disease` | The common pathology-based `ant_disease` (Braak x CERAD 2x2, `disease_basis: braak_cerad`): writes the stored column `disease_braak_cerad` for SEA-AD, ROSMAP, MADRC WA4 and Prater (table `DERIVATIONS`), edits the `.md` (verified text edit: rename to `ant_disease`, `disease_derivation`, notes, version bump) and sets `disease_basis: author_dx` on the other datasets. `plan` shows counts. After `apply`: `bin/ops/ant-rebuild-obs-views --only <db_id>`, then `ant-sync push`. Needs `ANTHIVE_H5ADSTORE` / `ANTHIVE_CONFIG` when run from a worktree (the view rebuild resolves the crosswalk join through the configured store). |
| `ant-suggest-tops` | Walk all `.md` files and propose `top_genes` / `top_cat` / `top_num` from curated marker panels + the cell's actual obs/var. See the script's docstring for the panels. |

Input freshness (2026-12, GitLab #26, #89): both facet tools write an `inputs` block into new run manifests (`lib/facet_inputs.py`:
tool version, `.md` hash, scores and counts sidecar fingerprints, tested gene set catalog digests) and `run --all` reruns a dataset when
any of them changed. A manifest from before the block is rerun once (a rescore since then cannot be ruled out);
`--trust-unrecorded-inputs` keeps the old `.md` and tool version rule for those. The served results carry `inputs_changed`
(null = unknown, never hidden). See "Input freshness" in `doc/DESIGN_facet_testing.md`.

Xenograft sex facets (2026-10-10): `sex` is human post-mortem only; in a xenograft `graft_sex` (`ant_sex`, donor line of the grafted cells, refused as "mixed per animal" in villages) and `host_sex` (`ant_host_sex`) are tested; API names `graft_sex` / `ant_graft_sex` (no column of that name, the dataset Facets tab maps it to `ant_sex`) and `host_sex`. See `doc/DESIGN_facet_testing.md`.

Donor variability (2026-10-09, `doc/DESIGN_donor_variability.md`): `ant-donor-variability` writes `<stem>.donor_variability.parquet` (genes, sorted by gene, row groups of 20000 rows), `.donor_variability_modules.parquet` and `.donor_variability_manifest.json` next to the facet results (synced by the `_facet_tests/` prefix of `ant-sync`). Quarters come from the hash of the cell id and the seed, so a rerun is bitwise identical. `--min-cells 20` is the sensitivity run (files carry a `.min20` marker). No donor id is written anywhere.

Module run memory (2026-10-10): `ant-facet-test-modules` computes the donor means of the sidecar scores in module batches (`SCORE_BATCH_VALUES`; the ordered AVG buffers every value and cannot spill, a 1M-cell dataset with 348 module scores hit the 24 GB limit and aborted the whole `--all` run), spills to `ANT_FACET_TMP` or the configured DuckDB temp dir (`lib/config.get_duckdb_temp_dir`), and a failing dataset writes a run manifest with `status: failed` and the reason (reader and `summarize` ignore its stale results) instead of ending the run. CA6/QTL (817k cells): 172 s, 4.4 GB peak RSS.

Module statistics fixes (2026-10-09, `doc/DESIGN_facet_testing.md`): per-facet effect gate on the 95 percent lower confidence bound
(`facet_rules.module_gate`), parametric p from 30 residual df else permutation p, directionless (GWAS/MAGMA) sets out of the BH
families (`directionless` column, q NaN), `ant-facet-test-modules` is `/2.1`. SEA-AD and MADRC count their regional anchor file
(`per_region_only`); there are still no pooled module units. Existing result files need no rerun for the reader changes, a rerun
(`run --all --force`) refreshes the `directionless` column.

Facet engine v3b (2026-10-06, review): the effect gate is a separate field (at least 2 cohorts with log2FC >= tau), `r_treat` is the second tier, units carry lambda / inflated / notes / covariates_dropped / sex-discordance, `age` and `age_adjusted` run side by side (age floor 60), `app_nlgf` is stratified by timepoint and graft line from the `.md` (`control_basis`, `app_nlgf_design`), limma uses quality weights and robust eBayes, residual df floor 4.

Modules and `app_nlgf` (2026-10-09): `ant-facet-test-modules` runs `app_nlgf` with the gene tool's design (`app_nlgf_design_from_md`, `split_by_design`, `@subset` in `celltype_source`, `design_subset`, `control_basis`); it used to strip it, leaving the xenograft module layer empty. Facet views carry `n_cohorts_tested` and `not_tested`.

Donor plots (2026-10-09): both facet tools write per-sample sidecars next to the results (`<stem>.facet_samples.parquet` and
`.facet_sample_cells.parquet`; `.facet_module_samples.parquet` and `.facet_module_sample_scores.parquet`) that `lib/facet_donor_values.py`
turns into the replicate-level values of a result cell. `facet_test_limma.R` writes `sample_norm.csv` (library size after
`filterByExpr`, TMM factor). `run --samples-only` (both tools) backfills the sidecars of existing results without touching them and
refuses results made from another `.md` or with other tested units. Never write a replicate id into a sidecar.

Facet engine v3c (2026-10-07): `dataset_eligibility` also refuses datasets excluded from the facet layer
(`facet_scopes.facet_exclusion_reason`: spatial or mass spectrometry technology, `facet_exclude: true` in the `.md`); `n_tissues` counts
`ant_tissue`, `tissue_uberon` and `ant_region`; `ant_tissue` is a coarse facet (`lib/tissue_groups.yaml`). See the v3c section of
`doc/DESIGN_facet_testing.md`.

Facet engine v3 (2026-10-06, `doc/DESIGN_facet_testing.md`): datasets run in their facet scope (`lib/facet_scopes.py`; manifests
and result rows carry `facet_scope`; a facet is only tested where its registry `facet_scopes` allow it), eligibility is the
statistical minimum (`lib/facet_rules.py`: small cohorts are tested, counted and flagged `small_sample`), `app_nlgf` and `age`
are tested facets, replication uses the ordinary one-sided p values plus an effect gate, and `summarize` writes per scope
(`replicated_<scope>_<facet>_<group>.tsv`). `ant-facet-test-modules summarize` adds `module_replicated.tsv` (partial conjunction; since 2026-10-09 on the parametric p
of units with >= 30 residual df, else the permutation p; the effect gate is the separate `effect_gate_passed` on the lower 95
percent bound of the standardised effect, `facet_rules.module_gate`, see "Module statistics fixes" above). The modules tool
has no donor-pooled units.

Facet engine v2 (2026-10-05, `doc/DESIGN_facet_testing.md`): `ant-facet-test` writes limma treat
columns (`p_treat`, `q_treat`, tau log2(1.1), Braak per stage log2(1.1)/3), pools a donor's cells over
the member files of a cohort (`run --pool ID`, cohort table column `pool_members`, output
`_facet_tests/_pooled/`), adds a derived `group_pool` stratum per cell type group, uses the dataset's
`replicate_column` as the pseudobulk unit and records `replicate_unit` / `analysis_level` per unit;
`ant-facet-test summarize --out-dir DIR --genes ...` writes the replication tables.
`ant-facet-test-modules` records the same replicate fields and (v2 only, replaced 2026-10-09) gated hits on `|std_effect| >= 0.2`.

## Module scores are per cell type (2026-10-08)

`celltypes` is REQUIRED in every genesetstore experiment `index.md` (Cell Ontology labels of the `.h5ad.mus`
`cell_type` vocabulary, or `all`; `lib/geneset.py` refuses an experiment without it and `ant geneset validate`
reports it). A per-geneset `.md` may override `celltypes` and `role`. `role: markers` marks QC marker panels
(`LuChen2025/nbb_celltypes`, `PanglaoDB2019/*_markers`): scored on all cells, never facet-tested.

- `lib/celltype_scope.py` resolves the scope: a label scope matches the cells whose `ant_cell_type` has the same
  `group_of` group (`lib/celltype_groups.yaml`); `all` and markers match every cell. The per-cell label is read through
  the obs views of the current `.md` (as the facet tools do), with the `.h5ad.mus` `cell_type` as fallback. A dataset
  without any cell type information only receives `all` and markers modules; a label outside the group table is
  `unmapped` and does the same.
- Cells outside a module's scope get NO row in the sidecar (NULL, never zero). A catalog with no matching cell is not
  scored and its stale `(source, catalog)` rows are removed (`scores_parquet.delete_scores`).
- scanpy `score_genes` takes its control genes from the expression of the cells it scores, so a restricted module is scored
  with bins rebuilt from the matching cells only (`lib/module_scoring.score_module_on_cells`: gene mean over all scored
  cells, zeros included, as scanpy; `ant-score` scores a copy of the matching cells). All-cells modules use the stored
  `__gene_bins`. Until 2026-11-22 `ant-score-ext` used `AnthiveDB.score_module(cell_ids=...)`, whose subset bins average
  over the expressing cells only (GitLab #11); `score_module(cell_ids=...)` now delegates to `score_module_on_cells`, and
  `ant-duckdb-check` builds `__gene_bins` as SUM / n_cells with a `gene_id` tie-break in both branches. UCell ranks genes within a cell, so its scores do not
  depend on which other cells are scored.
- `ant-facet-test-modules` tests a module only in strata of a matching group (all: every stratum, markers: never); the BH
  family is the set of in-scope modules of the stratum. No donor-pooled module units exist.
- `ant-aucell` is not scoped and not part of the defaults (no `aucell` rows exist in the store).

Default build steps of a dataset (decision 2026-10-08): scanpy `score_genes` (`ant-score-ext`, source `geneset`) plus ONE
rank scorer, UCell (`ant-ucell`, source `ucell`), both per cell type scope, automatically after `ant-convert`
(`ant-score-fleet run --only <db_id>`; design in `doc/DESIGN_dataset_ingestion.md`). `ant-facet-test-modules` tests exactly
these two sources (`DEFAULT_SOURCES`), fleet-wide. Why UCell and not AUCell (benchmark 2026-10-08, same modules
`Sierksma2025/WGCNA` + `Mancuso2024/Cell_states`, `--dry-run`, 4 CPUs, nice 19): on G24/MMG (40k cells) UCell took 1:35 wall
and 14 GB, AUCell (pyscenic, single thread) 13:44 and 45 GB (8.7 times slower); on L26/PSY (289k cells, 252k microglia) UCell
took 10:01 and 40 GB, AUCell was not run (it scales to well over 100 GB, 45 GB at 40k cells). `ant-ucell` ranks the cells of a
scope once for all catalogs of the call (ranking dominates the cost), so pass every catalog in one call.

`ant-ucell` reads the duckdb layer (by-cell parquet sidecar, `--layer`, default the `.md` `default_layer`), not the h5ad, and ranks the
cells of a scope in chunks (`--chunk-cells`, default 50000; sparse read per chunk, dense rank batches of 2000 cells). Scores do not
depend on the chunk size (verified bitwise against the old whole-h5ad path on F24/MIC). Each catalog is written once at the end.
Before this (2026-10-09) the whole h5ad was loaded, which was OOM-killed on RX4/ALL (433k cells) and G24/PEx (661k cells).
`ant-score-ext` is not chunked: DuckDB computes the control bins once per scope and scores a module per query (3.8 GB peak on RX4/ALL).

## Write path (the shared contract)

All three write-tools use `lib/anthive_db.AnnotationWriter`:

1. `flock` on `<duckdb>.lock` — serialises writers.
2. `ALTER TABLE __obsnum / __obscat ADD COLUMN <new_col> <type>`.
3. Insert the new values.
4. Record an entry in `__pending_cols` (col_name, target_table, kind,
   added_at, annotator, run_id, catalog, source_hash) — the audit trail
   the versioned merge (`lib/h5ad_merge.py`) and `ant-convert`'s guard read.
5. Refresh the `obsnum` / `obscat` **views** (so `o.*` sees the new column).
6. All-or-nothing per `with` block. Auto-rollback on exception or no-commit.

Categorical cardinality is capped (rejects cell-id-like columns).
Numerical writes go to `__obsnum` (DOUBLE); categorical to `__obscat`
(VARCHAR).

## Coordination

If `ant-serve` is up and serving the same duckdb, AnnotationWriter
auto-handles the release/restore POST cycle when given `db_id` and
`ant_serve_url`. `--no-coordinate` skips this.

## After scoring

The new columns are queryable immediately on the duckdb (so plotting
endpoints work) but are NOT in the `.h5ad` yet. Run `ant ingest-watch merge-pending --now --db-id <id>`
(the versioned merge) to push them into the .h5ad before the next `ant-convert` rebuild.

## Heuristics in ant-suggest-tops

See `src/sierksma2025/build_wgcna_modules.py` for an example of a
one-off panel build. `ant-suggest-tops` uses curated marker panels for
~16 cell types + disease modifiers (AD GWAS, PD genes, etc.), intersected
with the genes actually present in the duckdb. Mouse case-fallback via
title-case.

## DE sidecar repair

`ant-de-restore` scans every dataset for `.de.parquet` studies that the
duckdb does not serve (exit 1 on any gap). `--fix` restores them through
`DEWriter` (ant-serve release/restore, no restart); `--embed-metadata`
rewrites legacy sidecars so they carry the full `__de_study` rows. Push
the changed files with `ant-sync push` afterwards.

## Per-cell variability tools: scope

`ant-module-variability` and `ant-gene-variance-precompute` describe
differences between groups of cells and share `lib/cell_level_scope.py`:
bulk datasets (technology containing "bulk", or at most 1.5 observations per
donor) are skipped and listed with the reason in `<aggregate>.skipped.json`
(read by ant-serve: `/module-variability` `skipped_datasets`,
`gene-variance-by-facet` `precompute_skipped`); donor-like columns
(`ant_donor`, `ant_donor_uid`, ...) are always categorical, never quantile
binned. Caution: `ant-module-variability --only` writes an aggregate that
holds only the datasets it ran, so never use it on the fleet parquet.
`ant-gene-variance-precompute --only` keeps the other datasets.

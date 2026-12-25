# Development history

Dated notes moved out of the CLAUDE.md files (GitLab #96), so those files keep the rules that hold now and
this file keeps how each feature came to be. The text is as it was written at the time; where a later note
disagrees, the later one wins, and the code and tests win over both.

## Web UI (from web/CLAUDE.md)

### Effect bar, ranked shifts, genes tab (2026-10)

- **One effect bar for the site** (`_effect_bar.html`, loaded by `base.html`, `window.antEffectBar`): fixed scale per unit (log2FC two-group +/-1 with a faint 10 percent tick, per Braak stage and per decade +/-0.3, per e4 allele +/-0.5; SD units the same), arrowhead when capped, warm up / cool down / grey not counted, filled = cohort q < 0.05, whisker = 95% CI (forest) or min to max (summary tables). Used by `V.forestHtml`, the fxf forest and anchors in `_facet_effects.html`, and the replicated genes / gene sets tables in `_view_facet.html`. No page draws its own effect marks; point size by donors is gone. `antEffectBar.pointStats` gives the donors cell ("n_test vs n_ref" for two-group facets), the small marker (smaller group < 10, trend n < 30, served `small` as fallback) and `informative`.
- **Geneset "What shifts it"**: matrix cells show the module result only; "Ranked shifts" (per scope, sorted by `p_pc`, top 5, rest folded) sits above the matrix and opens the cell on click; member genes are one line per facet under each matrix (`block.after`). API additions: `family_rank`/`family_size` on module variants, `min_effect`/`max_effect` on module top rows, `min_logFC`/`max_logFC` on gene top rows, `exclude_sex_chromosome` for the sex facet member counts.
- **Geneset tabs**: `Genes` (#genes) lists members with their own facet calls, provenance sits in the header (`_geneset_provenance`), the Donor variability tab is `hidden` on gene and gene set pages until panel 3 exists.

### Genes landing and expression grouping (2026-10)

- `/genes` shows "Your favourites" (client-side from `antSettings.favouriteGenes()`, localStorage only, signed-in users only), "Examples" (`LANDING_EXAMPLE_GENES` in browser.py, single genes) and "Compare several genes" (own entry, expression-only heatmap; comma-list pages carry `#gv-multi-note`).
- Gene panel 1 groups by cell type across all datasets (no scope split). Dataset category tags come from `VIEW_CATEGORIES` / `_view_category` in browser.py (a human dataset with one dataset-level cell type that maps to a group sits in that cell type's row whatever its category, spatial and unclassified excepted; only post-mortem, xenograft and biopsy rows are pooled into the row summary, in vitro and bulk rows are listed, tagged and marked "not pooled"; bulk shows n/a for % expressing and n counts samples; datasets without a mapped cell type, spatial and unclassified go under "Datasets without per-cell cell types"). Panel 2 keeps its scope separation. Cell-type names are never hyphenated.

### Approved views, Expression tab, gene set search (2026-10-12)

- **Approved views.** `VIEW_REGISTRY` / `APPROVED_VIEWS` at the top of `browser.py` are the one list of reviewed data views (keys such as `datasets`, `genes`, `genesets`, `gene-expression`, `geneset-expression`; everything else is greyed). Jinja globals `view_approved(key)` (raises KeyError on unknown keys), `view_class(key)` (`vw-preview`), `view_tip(key, text)`, and the macro `review_banner(key)` in `_macros.html` (slim muted banner, `.review-banner`). Greyed nav links get `vw-preview` plus a "preview" badge, tabs get `vw-preview` (CSS `::after` marker), pages and tab panels start with the banner. Approving a view = add its key to `APPROVED_VIEWS`. Utility pages are outside the mechanism. Nothing is hidden or removed.
- **Expression tab** (`_view_expression.html`, first and default tab of `/genes/{gene}` and `/genesets/{s}/{e}/{n}`). One renderer `window.antExpression` for both; gene rows come from `/gene_stats_all` (`rank_mean`: share of the genes of the dataset with a lower mean log-normalised expression over all cells), gene set rows from `GET /genesets/{s}/{e}/{n}/rank?db_id=` (share of the other sets scored on the same cells with a lower mean scanpy score, ties half; peers are in scope by construction because modules only have scores on cells of their scope), 3 requests at a time, ranks fill in. Same dataset-to-block rule for both (single known cell type, not spatial/unclassified; in vitro and bulk listed but not pooled; the rest under "Datasets without per-cell cell types"). Cell types sort by the median percent once every rank is in. The earlier gene panel 1 is the `Detection` tab, the earlier gene set panel 1 is `Module score` (built lazily on first open, so the slow rank calls are not made twice). No backend change.
- **Gene set search.** `/genesets` embeds every set (`_geneset_search_rows`, from `GET /genesets`) as JSON and filters client-side (all words, case, accents and `_ - /` ignored; arrows, Enter, Escape; `?q=`).

### Facet DE tab (2026-10-12, round 3)

- The tab formerly called "What shifts it" is **Facet DE** (`data-vtab="shifts"` kept as the internal name, `data-hash="facet-de"`, `data-alias="shifts"` so old links work; registry keys `gene-shifts` / `geneset-shifts`). The facet headline sentence sits at the top of this tab. Two equal unnumbered sections: "Facet DE by cell type" and "Facet DE in other datasets", each with its own (?) panel.
- Matrix columns are always `V.GROUPS` (microglia first) in every scope block, on gene and gene set pages; untested cells are dashes, so columns line up (table-layout fixed). Facet rows keep the fixed `HUMAN_FACETS` / `XENO_FACETS` order.
- An opened cell is `V.unitsTable(rows, EFFECT)`: one row per dataset (name, id, cohort, donors, LFC for genes or Effect (SD) for gene sets, adjusted p, a muted "not counted" line). No forest, boxplot or donor plot there (`V.linksHtml` is still defined in `_views.html` for other pages).
- "Other datasets" (`V.otherDatasetsHtml`): replication entries whose `celltype_group` is not a column (mixed groups such as "glia (mixed)", `unmapped`, rare cell types), flattened to dataset x facet rows from the served forests, first 25 shown; plus one line for untested datasets built from `view_dbs[...].facet_exclude_reason` (spatial, proteomics, metacell sets, set aside by decision) and scope `in_vitro` / pure mouse. No extra API call.

### Dataset Facet GS tab (2026-10-13)

- (Superseded in layout by the Facet tab group below: Facet GS is now the GS pill of that group.) The dataset page's Genesets tab (`data-tab="modules"`, `#modules`) holds only the rank table (`#obs-tbl-modrank`, `/module-ranks`). The per-cell association explorer (`_module_view.html`, `mv_ctx.id` `mv-modules-tab`) moved to its own tab: **Facet GS** (after Genesets and Facets) (`data-tab="facet-gs"`, panel `#tab-facet-gs`, hash `#facet-gs`, filter state `#facet-gs&mv=...`), shown under the same `n_module_scores` condition. Heading "Gene set scores by annotation column" with the (i), no count.
- Not approved: registry key `dataset-facet-gs` (tab `vw-preview`, panel starts with `review_banner`).
- Lazy: `mv_ctx.lazy_tab = 'facet-gs'` makes `_module_view.html` wait for `anthive:tab-activated` with that name (or an already active panel) before fetching `/module-variability`; the spinner is `data-tab-loading="facet-gs"` and is dismissed with the same name. Pages without `lazy_tab` load at once.
- Aliases in `handleHash`: `#modules&mv=...` and the legacy `#tab-modules-mv=...` open Facet GS and are rewritten to `#facet-gs&mv=...`; `#tab-facet-gs` opens Facet GS, `#tab-modules` opens Genesets; bare `#modules` stays on Genesets. `datasetUrl()` in the explorer (gene set pages) links `#facet-gs&mv=...`.

### Facet tab group (2026-10-13)

- Facets and Facet GS are one grouped tab, `<span class="tab-group" id="tab-group-facet">` in the bar (a span so the bar stays one flat `<div>`), holding three plain `.tab-btn` buttons the existing tab wiring treats as ordinary tabs: the label **Facet** (`data-tab="facets"`, `.tab-group-label`, panel `#tab-facets`, hash `#facets`), the pill **Gene** (`data-tab="facet-gene"`, `.tab-sub`, panel `#tab-facet-gene`, hash `#facet-gene`) and the pill **GS** (`data-tab="facet-gs"`, `.tab-sub` plus `vw-preview`, panel `#tab-facet-gs`). CSS in dataset.html: `.tab-group` draws the tab outline, `.tab-group:has(.tab-btn.active)` makes it the open tab, the active pill is filled. On phones the bar scrolls inside itself as before (`flex: none`).
- `#tab-facets` keeps the description: `#ds-facets` (heading, `ds-facets-about`, `#fx-unit-line`, `#fx-changed`, Analysed facets, Not analysed yet). `#tab-facet-gene` holds `#ds-facet-effects`: everything from `#facets-effects-head` on (fx_intro, effects blocks, `#fx-untested-extra`, `#fx-excluded`, `#fx-not-tested`) plus `fx_script()`, content unchanged. Both need `show_facets_tab`. With module scores but no facets the label is `.tab-empty` and opens `#ds-no-facets`; the Gene pill is not rendered. GS keeps its lazy load (`mv_ctx.lazy_tab`) and aliases.
- Hash routing: `#facets`, `#facet-gene`, `#facet-gs` (plus the Facet GS aliases above), `#ds-facets` and `#ds-facet-effects`; any other hash that is the id of an element inside a tab panel (for example `#facets-effects-head`, `#fx-...`) opens that panel and scrolls to it. Clicking a pill writes its hash.

### Facet > Gene matrix (2026-10-13)

- The Gene sub-tab (`#tab-facet-gene`, registry key `dataset-facet-gene`, not approved: the pill is `vw-preview` and the panel starts with
  `review_banner`) shows a facet x cell type matrix from `_facet_gene_matrix.html` (`fxg_matrix(matrix, by_facet)` markup,
  `fxg_script(db_id, browse_base, default_embedding)` once at the end of the panel so the markup carries no script). Data:
  `browser._facet_gene_matrix(summary)` (in `facet_tests.matrix`): columns are the unit strata ordered by cell type group like `V.GROUPS`
  on the gene page (`_FXG_GROUP_ORDER`, then `celltype_groups.groups()` order), rows the facets with a tested or descriptive unit in
  `_FXG_FACET_ORDER`; facets with no test anywhere go to `untested_rows` (one line under the matrix). Cells: `tested` (n at q < 0.05,
  `n_up` / `n_down` from API 2.45, colour step `l0`..`l4` by `_fxg_level`), `descriptive` (below the p-value floor), `nt` with
  `_fxg_short_reason` ('too few donors', 'one value only', 'no pathology data', ...), `none`.
- Clicking a cell (one at a time, `.sel`) opens `#fxg-genes` under the matrix: `/facet-tests/genes?facet&cell_type&celltype_source&q=0.05&limit=2000`,
  columns Gene (link) | log2 fold change (`antEffectBar.barHtml` with the CI, scale from `scaleKey(facet,'lfc')`) | q | donors | plot icons
  (`antPlotIcons.row`), top 25 then "show all", search box, CSV (`format=csv`) and volcano (`/facet-tests/volcano.png`) links.
- Per facet a hidden box `fxg-help-<facet>` (the (i) after the row label): age / App NL-G-F notes, then per unit the contrast and donors,
  `fx_model`, `fx_sex_control`, flag pills, lambda, `fx_unit_notes` and the gene set counts per method (temporary home until donor-level
  gene set results move to GS).
- The earlier tables (`_fx_effects_block`, `#fx-table-ant_*`, `#fx-untested-extra`) sit in the hidden box `#fxg-full`, opened by the
  "full effects table" toggle in the heading; `#fx-...` links open the Gene sub-tab (anchor fallback in `handleHash`) and the box (`openTarget`).

### Facet > GS matrix, plot links, list scale (2026-10-13)

- The GS sub-tab (`#tab-facet-gs`, still `dataset-facet-gs`, preview) now shows the donor-level gene set results in the Gene layout:
  `browser._facet_module_matrices(summary)` (in `facet_tests.module_matrices`) builds one `_facet_gene_matrix(summary, method, source)` per
  variant in `_FXG_MODULE_VARIANTS` order (pseudobulk | cell mean scanpy | cell mean UCell); the default is the first the dataset has. Cells
  count `modules[].n_q05` / `n_up` / `n_down` (API 2.45: q_param at >= 30 residual df, else q_perm, the `select_p` rule of
  `facet_module_results`). A segmented control (`.fxg-variants`) swaps the `.fxg-matrix-wrap[data-variant]` tables; "showing: ..." stays.
  Per facet boxes `fxs-help-<facet>` carry the module model, permutations, flags, lambda, notes and the per method counts (removed from the
  Gene boxes `fxg-help-<facet>`). Both kinds add the "grows with the number of donors" sentence.
- `_facet_gene_matrix.html` now has `fxg_styles()`, `fxg_matrix(matrix, prefix, kind, hidden)`, `fxg_help_boxes(rows, by_facet, kind)` and
  one list script `fxg_list_script(kind, root_id, list_id, db_id, browse_base, default_embedding, obs_columns, score_columns)` for both
  sub-tabs. The GS list reads `/facet-tests/modules?...&method&source&q=0.05&q_by=either&limit=2000` and keeps rows whose used q < 0.05;
  columns Gene set (link, muted catalog) | standardised effect (CI rescaled by std_effect / estimate) | q (title says model or permutation)
  | genes found / requested | donors | plots. `module_score_columns` (dataset_view) maps "Study/Experiment/module" to its per-cell score
  columns for the plot links.
- Plot links per row, for the row's facet and cell type: per donor first (`/api/facets/{facet}/donor-plot.png?...&db_id=` with `gene` or
  `module`+`method`+`source`, API 2.45 `db_id` filter), then per cell (descriptive) plots of the cells of that stratum (`subset=<celltype
  source column>:<cell type>`, none for `constant_all_cells`): violin (`x` facet column, `y` gene or score), ECDF and histogram coloured by the
  facet column, embedding coloured by the gene. Numeric facets: Braak uses `ant_braak_group` when present, otherwise a `rolling` trend and
  unsplit ECDF / histogram (the tooltip says so). Facet columns: `FACET_COLUMN` in the script.
- List bars are scaled to the rows shown (`listScale`: 95th percentile of |effect| and CI ends, rounded; longer bars end in the arrowhead):
  `antEffectBar` accepts a `{max, unit}` scale object for this. The header shows "(bar scale ±x)".
- The per-cell association explorer moved into the hidden box `#fxs-percell` ("per-cell associations (descriptive)" toggle in the GS
  heading): `mv_ctx.lazy_box` makes `_module_view.html` load on `anthive:help-toggled` (dispatched by base.html `setHelp`) for that box;
  `#facet-gs&mv=...` and the older aliases open the box in `handleHash`.
- The Facet tab group has a faint tint, token `--tab-group-tint` on `:root` in base.html (`#eef4f5`, dark value `#1d2a2e` under
  `prefers-color-scheme: dark` guarded by `:root:not([data-theme="light"])` and under `:root[data-theme="dark"]`); pills are white on it,
  the open group gains the full border and a 2px teal top line, the open pill stays filled.

### Other DE (author and custom) (2026-10-13)

- Stored DE studies (`__de_study` / `__de`) are shown under the facet matrices: gene-target studies at the end of the Facet > Gene panel,
  module-target studies in Facet > GS (before the per-cell box). Partial `_other_de.html`, macro
  `other_de_section(studies, kind, db_id, browse_base, default_embedding)` (reuses `fxg_styles`); registry key `dataset-other-de` (preview).
  Data: `browser._other_de_view(api_url, db_id, de_studies, obs)` (`other_de` in the dataset context), one
  `GET /databases/{id}/de/{study}/summary` per study (API 2.45: per (term, contrast) `n_sig` / `n_up` / `n_down` at padj < 0.05,
  `subset_filter`, `cluster_obs_column`). Rows are (term, contrast) labelled by `_de_row_label` ("3 vs all (cluster)", "K vs W
  (genotype)"), intercept rows dropped, rows after 20 behind "show all N contrasts"; one column for the cells the study covers
  (`_de_subset`: a single-key `subset_filter` on a categorical column becomes `subset=col:v1,v2`, else "study subset" with a note, or
  "all cells"). The term maps to a categorical obs column case-insensitively (else `cluster_obs_column` for cluster terms) for the per
  cell plots. Level from the method name (`_de_method_level`). The (i) per study: description, method, reference, covariates, subset,
  source, notes, why there is no per donor plot.
- A click opens the list under that study (`/de/{study}/terms/{term}/contrasts/{contrast}?padj_max=0.05&sort=padj&limit=2000`):
  gene (link; module studies plain) | effect (`effsize`, label log2 fold change or z by `efftype`, CI only when `estimate` equals
  `log2fc`) | adj. p | per cell plots (violin, ECDF, histogram by the term column, embedding; no per donor link). Header links: the full
  volcano and MA plot pages (`/plot/volcano|ma?study&term&contrast`). Bars use the same `listScale`.
- The Differential expression tab stays; it has a pointer line `#de-other-pointer` to `#ode-gene-head` / `#ode-module-head`.
- Gene page: `#vwg-ode` under the Facet DE tab ("Other DE (author and custom)", (?) panel, `review_banner('gene-other-de')`), filled
  from the same `/genes/{gene}/author-de` call as the Author DE tab (rows now carry `effsize`, `efftype`, `study_id`, `target`); hidden when
  the gene has no gene-target row. Gene set pages: not built, because no module-target study names its modules like a gene set (the
  stored module names are WGCNA eigengenes such as `MEred`).

### Per donor plot page (2026-10-13)

- `donor_plot_view` / `donor_plot.html`: breadcrumb and title row like the plot pages ("Per donor: PTPRG by Braak stage, microglial cell,
  L26/PSY"), the shared caveat button and panel (`_plot_caveats.html`, `plot_caveats_button` / `plot_caveats_panel`, also used by
  plot.html), an (i) box `dp-about`, a summary line from `/donor-values` (donors, cohort, estimate, q, counted), an "adjusted for
  covariates" checkbox (`adjusted=true`), PNG / SVG / PDF downloads and a link back to `#facet-gene` (`#facet-gs` for gene sets). The image
  is fetched as a blob so an API error shows as a sentence. The first plot icon of the Facet > Gene and GS lists points here.

### Consistency sweep, what changed (2026-10-13)

- Other DE: cell-level studies (`_de_method_level` == 'cell') are flat and descriptive, lists sort by effect, adj. p last; rows are
  grouped per term (`study.groups`, collapsed above 5 contrasts, `.ode-term-toggle`), technical terms (`_DE_TECHNICAL_TERM`: batch,
  interaction, per line or sample) sit in a hidden box per study; term labels through `_DE_TERM_LABELS`; the MA link only where the
  method stores a mean (`de_has_mean`), the heatmap link moved from the DE tab into the Other DE list header.
- Facet label panel: `_facet_groups` gives Tested, Present not tested (with `not_tested_reason`; `ant_pmi` is a covariate) and
  Structural columns (`_STRUCTURAL_FACETS`, author clusters) in the hidden box `#facets-structural`.
- Dataset page: Data card values wrap, gene search count only while searching, caveat chips without raw tokens ("note", "object"),
  bulk datasets (`is_bulk`) say samples and hide "cells expressing".
- Per donor plot page sized to the frame with a cleaned caption; plot pages "<kind> in <dataset>" without emoji.
- `/datasets` redirects to `/`; the collection breadcrumb ends in the collection name; the library shows 50 papers at a time; the
  gene set Module score tab has a progress line.

### Artefacts (2026-10-19, REST 2.47)

- Registry key `artefacts` (not approved): the dataset page's **Artefacts** tab (between Papers and Downloads,
  `#artefacts`, count badge, `.tab-empty` when none), the collection page's `#coll-artefacts` section (artefacts of
  the collection and of its datasets, "Belongs to" column), and the artefact page `/artefacts/{group_id}/{scope}/{id}`
  (`artefact.html`, `?version=N` for an older version, the tombstone for a purged one). Shared table macro in
  `_artefacts.html`. Downloads stays raw h5ad + static only; artefacts never appear there.
- Every fetch is `_api_get_as_user` (identity headers kept): the API decides visibility, redacts `made_from`
  ("made from a dataset you cannot see") and logins. Two-stage purge (2.47, design 4.4): the purge button sits on
  live versions other than the latest (`#art-purge-form`, POST `/api/artefacts/.../v{N}/purge` with a reason),
  purged versions are greyed (`tr.art-purged`, "purged by X on D: reason", still linked and downloadable) with an
  unpurge button (`.art-unpurge`, POST `.../unpurge`), and admins get "delete permanently" on purged and failed
  versions (`#art-delete-form`, POST `.../delete` with reason + typed ref). Withdrawal (2.47.1): `#art-withdrawn`
  mark, admin `#art-withdraw-form` / `#art-unwithdraw` (POST `/api/artefacts/{g}/{s}/{id}/withdraw|unwithdraw`), and on
  a withdrawn artefact purge and delete buttons also on the latest (delete on live versions for admins). Purge controls show to the artefact
  owner, the latest version's uploader and admins (`_may_purge`); the API is the authority. A shown purged
  version carries `#art-shown-purged`; a deleted one the tombstone line. Help box `art-purge-help`.
- **Depositor text is never rendered raw**: titles through `safe_markdown.plain`, descriptions and change notes
  through `safe_markdown.render` (`lib/safe_markdown.py`: markdown-it-py with raw HTML off, allowlist
  re-serialisation, http(s)/mailto/relative links only, no backslashes, `rel=nofollow noopener noreferrer`,
  images dropped, headings demoted). Store bodies use the same renderer (see "Plot thumbnails in markdown").
- File links point at the API download route with `download`; the API answers a 307 to a signed attachment link or
  an attachment with `CSP: sandbox`, so active types (html, svg, notebooks) are never opened in the page. Only
  `.webp` previews are shown inline (`/api/.../preview/...`).
- Analysis collections (no datasets, `collection_kind: analysis` from `GET /groups/{id}`) render `folder.html` with
  `analysis=True`: no dataset table or filter, a one-line "Analysis collection by ..." note, the artefact list. Any
  other collection without visible datasets stays a 404.
- Help: topic `artefacts` (`lib/help_content/topics/artefacts.yaml`, section `#artefacts` of help.html); the (i)
  boxes `art-ds-help`, `art-coll-help`, `art-help`. Tests: `tests/test_web_artefacts.py`, `tests/test_safe_markdown.py`.


### Categorical tab, high-cardinality columns (2026-10-20)

A categorical column with more than `CATEGORICAL_PLOT_MAX_DISTINCT` (50) values loses its plot icons and lists its
`CATEGORICAL_TOP_LIST_N` (15) most common values (value, cells, share of cells with a value) in a closed
`details.cat-many`, under the line "<n> categories; show the 15 most common" ("about" above the exact-count limit
of /obs_summary, 5,000). The list comes from the page's one `/obs_summary?top_n=15` call (a GROUP BY per view with a
per-column LIMIT, memoised server side); no new route. The renderer is `antCatManyCell` in dataset.html (between
marker comments, run in node by the tests). Donor handling: `_categorical_value_policy` marks ant_donor,
ant_donor_uid and the replicate column ("1,499 donors; values not listed") and columns whose name matches
`_DONOR_LIKE_COLUMN` (donor, patient, projid, sample, batch, hashtag, ...); the page also hides a column whose top
values contain a value of a donor column. This hides values in the UI only: `/obs_summary` still returns the top
values of every column, donor columns included, as it did before. Plottable columns are unchanged (top-3 chips).

### ui switches: facets, caveats, API, MCP, jupyter (public mirrors, 2026-10-21; jupyter 2.47.1)

`ui.caveats: serious` (2.47.1): `ui.caveats` stays true for the pages, and `browser._shown_caveats` filters every
caveat list a page shows through `metadata.caveats_for_mode(caveats, _caveats_mode())` (level high and the known
defect kinds only). Any new place that shows caveats must go through `_shown_caveats`.

A site can switch parts of the UI off (`ui:` in anthive.yaml, rendered from site.yaml by ant-stack;
`config.get_ui_settings`). `browser._ui()` reads it once (tests set `browser._ui_cfg`; both web test files have an
autouse fixture that switches everything on), the Jinja global `ui` gives `{% if ui.facets %}` and friends, and
`window.antUi` carries the same flags for page scripts. A part that is off disappears and its pages answer 404
through the route dependency `_require_ui('<part>')`.

- **facets**: no `facets` nav link, no Facet tab group (label, Gene, GS) or `#ds-facets-pointer` on the dataset
  page, no facet API calls in `dataset_view` (facets, facet-tests, Other DE), no replicate unit row, no "facet"
  pill on `ant_*` column names (`col_label`, `formatColLabel` in plot.html and _module_view.html), no Facet DE
  tab on gene and gene set pages (no `/facet-effects` fetch; the gene set Genes tab lists members without facet
  calls), no `fx_gene_panel` in the old atlas. 404: `/facets`, `/facets/{name}`, `/facets/{name}/effects-table`,
  `/browse/{g}/{d}/plot/donor`.
- **caveats**: `caveats` is emptied in `dataset_view`, `plot_view`, `donor_plot_view` and the collection listing
  (`caveats_summary`), and the Caveats tab and panel are not rendered (not even the empty one).
- **api**: no API entry in the user menu, the version pill is a plain span (no changelog link), no
  notebook buttons (dataset page, plot page; the plot script uses `?.addEventListener`), no REST/notebook links
  on /about, no MCP-free AI/programmatic sections in help. 404: `/api-guide`.
- **mcp**: no `#mcp-menu-link`, no MCP text on help, /about or the API page. 404: `/account/mcp`, `/admin/mcp-links`.

Help: help.html wraps its own sections in `{% if ui.<part> %}`; the shared text in `lib/help_content` marks
whole topics and glossary terms with `ui: <part>` and passages with `data-ui="<part>"`, removed by
`help_content.strip_ui` through `_help_topic_html` / `_help_glossary_html` (hidden parts from `_ui_hidden()`).
Tests: `tests/test_web_ui_switches.py` (each switch off, all off, defaults on, glossary links of the remaining
pages resolve).

### Front door and dataset reading view (2026-10-26, preview)

- `/` is the biologist front door (`front_door.html`, shared pieces in `_front_door.html`: `fd_styles`, `fd_search`,
  `fd_dataset_row`). Counts, browse lists and the search use the datasets `/databases` returns for the visitor
  (identity forwarded), so access filtering is the API's. Rules of the search and the browse counts live in
  `lib/catalog_search.py` (shared with ant-serve `GET /search`); `FRONT_DOOR_EXAMPLES` in browser.py holds the two
  example questions (checked on the dev catalogue). Nav: `home` (key `front-door`, approved) links `/home`, `datasets`
  links `/collections`.
- Dataset page tab bar in reading order: Overview, Data, Genes, Gene sets, Facets & DE (group `#tab-group-facet`:
  label `data-tab="facets-de"` opens its `data-default` sub-tab; pills Genes `facet-gene`, Gene sets `facet-gs`, DE
  studies `de`), Papers, Artefacts, Downloads, Caveats. With `ui.facets` off DE is a plain tab. Numerical, Categorical
  and the facet mapping (`#tab-facets`) are in `#ds-tech-bar` behind `#tech-toggle` ("Technical details", closed by
  default); `activateTab` opens it for a technical tab, `#technical` opens it alone, and open adds `body.ds-tech-names`,
  which shows the stored `ant_*` names (`.ann-raw`) next to the plain labels. All data-tab names are unchanged, so old
  hashes work. Data tab card `#ds-annotations` lists the `ant_*` columns with vocabulary labels (`annotation_label`
  Jinja global, from `lib/obscol_tags_vocab.yaml`), `ant_donor_uid` left out.

### Search results, smaller logo (2026-10-26, round 2)

- (Removed 2026-10-27, round 5: the top-bar search field and phone search icon, see below.)
- `/search` groups: genes, datasets, collections, gene sets, papers, artefacts, facets (only `ui.facets`), help; count
  per group, `_SEARCH_TOP_N` (5) rows, "show all N" opens `?kind=<group>` (API `limit=500`); empty groups hidden.
  Rows are built in `_search_rows` (one shape: title, href, meta, note, mark).
- Nav: the front-door link is now labelled `home` (`#nav-home`). Top bar: logo 22px, wordmark 14px, padding 6px.

### Minimal front page, configurable landing (2026-10-27, round 4)

- The number tiles, the recently updated list and "What is here" are gone (Mark: more minimal). `GET /api/stats`
  stays in the API (2.48); the web no longer calls it, and `_front_door_context`, `_front_door_tiles` and the
  per-access-level cache were removed. `front_door.html`: `#fd-logo` (the LARGE logo via `brand_logo`, 120x120, 96 on phones, as the
  h1 with alt "anthive"), `fd_search`, `#fd-browse` (one muted line: Browse by disease, cell type, dataset), then
  `#fd-examples`, `hidden` on load with `data-delay-ms` (`FRONT_DOOR_EXAMPLES_DELAY_MS`, 60000). Inline script:
  keydown, input, pointermove, pointerdown, scroll, wheel, touchstart (window, capture) and focus on the search box
  restart the timer; when it fires the paragraph is shown (class `fd-fade`, a CSS fade that
  `prefers-reduced-motion` turns off) and stays. Search with an empty query 302s to `/home`.
- `front-door` is in `APPROVED_VIEWS` (no banner, no nav badge). Search and the browse pages stay previews; the
  browse links on the front page keep `view_class` / `view_tip` of their target views (tooltip only).
- Landing: `_home_collection()` reads `config.get_web_home_collection` once (tests set `_home_collection_cfg`);
  `_home_collection_browse_id` matches the value against `group_id` or the folder name (`collection.group`),
  case ignored, among the datasets `/databases` returns for the visitor. No match (unknown, or not visible to this
  visitor): the front door and one printed warning per value (`_HOME_COLLECTION_WARNED`). `/home` never redirects
  and makes no API call. Help links to the front page use `/home`.

### No search in the top bar (2026-10-27, round 5)

- Mark: the front page is the search page, so `form#topbar-search`, the phone icon `#topbar-search-toggle`, their
  CSS, the open/close script and the `/` keyboard shortcut are gone from `base.html`; `/search` no longer passes
  `search_query`. The results page keeps its own `fd_search(q)` box for changing the words.
- Links: the brand (`#topbar-brand`, logo + wordmark) goes to `/`, the site's landing (`web_home_collection` or
  the front door); the nav `home` (`#nav-home`) always goes to `/home`, so search stays one click away on a site
  that lands on a collection. `/about`, formerly the brand's target, is `#about-menu-link` ("About anthive") in
  the user menu. On phones the menu button takes `margin-left: auto`.

### Search button, paper passages (2026-10-27, round 6)

- Mark: "add the search icon on any page but the home page, that pops up a modal search box next to the icon".
  `base.html` has `#topbar-search` (outside `#topbar-menu`, CSS order 3 on desktop, before the menu button on
  phones) with the button `#topbar-search-btn` (`aria-haspopup="dialog"`, `aria-expanded`, `aria-controls`) and
  the popover `#topbar-search-pop` (`role="dialog"`, `hidden`), which holds `fd_search` from `_front_door.html`
  (the front page's own form: GET /search, `q`). Desktop: a 380px popover under the button with an arrow;
  phones (<= 640px): a fixed sheet under the bar. Script: button toggles, opening focuses and selects the field
  and closes the phone menu; Escape and a second click return focus to the button; an outside click closes;
  "/" opens it unless focus is in a field or the page has `#cat-q` (the collection list keeps "/"); an empty
  submit is refused. Left out on the front door: `_render_front_door` passes `front_door: True` (also "/" when it
  renders the front door). Tests: `tests/test_web_front_door.py`.
- `/search` papers: `_search_rows` adds `note` ("found in title, full text", `_PAPER_MATCHED_WORDS`), up to 3
  `passages` (`_snippet_markup` escapes everything except the API's `<mark>` highlights, `_section_word`,
  `_page_range`) and `more_passages` ("N more matching passages in this paper"). There is no web literature
  search page, so there is no "show all passages" link. Styles `.fd-passages` in `fd_styles`.
- "show all N" (`?kind=`) now sends `kind=` to `GET /api/search`, so the API computes one group only.

### Dataset journal (2026-10-30, REST 2.49, preview)

- Registry keys `journal` (dataset page Journal tab, between Artefacts and Downloads) and `journal-open` (the
  `/journal/open` page, linked from the user menu as `#journal-open-menu-link`, hidden until
  `GET /api/journal/status` says enabled, notes and signed_in). `dataset_view` passes `journal` =
  `_journal_status(request)` (None when the journal is off, has no notes, or the API has no such route); no tab then.
- The tab holds the help box `jr-help`, the write form `#jr-new` (category, markdown body, typed links, optional refs:
  column with a datalist of the obs columns, value, gene or genes, cell type, evidence), `#jr-use` ("I used this
  dataset", POST `/journal/use` with `tool: anthive web`), category chips `#jr-filters` and kind and status selects.
  Entries load lazily on `anthive:tab-activated` from `/journal/list` (server-rendered with `_journal.html`:
  `journal_styles`, `journal_entry`; bodies through `safe_markdown.render`, links through `safe_href` and http(s)
  only, everything else autoescaped). Raw fields for the edit form travel as a `script.jr-data` JSON block; the page
  script only sets `.value` / `textContent`. Writes go straight to `/api` (POST note, replies, status, hide; PATCH
  edit) and reload the fragment. "older entries" pages with `before_id`.
- Rights only decide which buttons show; the API decides. Status controls when the list answer says
  `may_set_status` (admins, triage groups, the dataset's owner; an older API without the field falls back to
  `may_triage`, `is_admin` or the downloads route's `names_visible`); hide/show for admins;
  edit when the entry says `may_edit`. Fixing a data error or annotation concern needs the changelog line and a new
  version (checked in the form and by the API). An entry written about an older dataset version than the page's
  shows `jr-ver-old` (`_journal_version_older`).
- Tests: `tests/test_web_journal.py`. Local write checks against a scratch API need the rerouted request to drop
  `Origin` and `Sec-Fetch-*` (the API's cross-site guard refuses a POST whose Origin is the :8081 page).

### 2.52.2

- 2026-12-18: the front door (`/home`, and `/` when it shows the front door) has an animated logo, an ant marching
  over scrolling hex cells (`web/anthive_logo_animated.svg`, CSS animations only, no script). Shown as an `<img>` data
  URI inside `<picture id="fd-logo-animated">`, so no CSP change is needed (an SVG image never runs scripts and its
  styles are not page styles). With prefers-reduced-motion the `<source>` swaps in a still copy (every animation off),
  and the SVG has the same media rule itself. Same 120 px (96 px on phones) as the PNG, same position of the search
  box (checked headless at 1280 and 390 px wide). Alt text `Anthive`; the logo stays unlinked, as before. Every other
  page keeps the PNG logos. Tests in `tests/test_web_front_door.py`.

## ant-stack (from bin/ops/CLAUDE.md)

The release notes that had grown inside the `ant-stack` row of the bin/ops tool table, one paragraph per release.

- 2.44.0: `data.extra_mounts` (read-only same-path binds into api/web/mcp/ingest for symlinked stores; `_check_extra_mounts`, `_check_symlinks`), `library.index_pull` (rendered as `library_index_pull`, off without S3), `_check_uv`. Tests: `tests/test_library_site_modes.py`.

- 2.45.1: api/web/mcp get `ANTHIVE_CONFIG_SHA` (sha256 of their mounted config + secret files, `config_digest`, `CONFIG_HASHED_SERVICES`) so `up` recreates them when only the rendered config changed; `restart` takes several services; `check` always prints the internal dataset count (`internal_access_summary`) and the published host address; renders `log_stderr_level: info` (ant-serve INFO to stderr, default stays warning for the dev supervisor). Tests at the end of `tests/test_ant_stack_hardening.py`.

- 2.46.1: every render goes to `stack/staging/` (`staging_dir`, `staged_changes`, `promote`); only `init`, `render`, `up`, `passwd` apply it (`render(apply=True)`), `pull`/`check`/`ingest`/`logs`/`restart`/`publish-library` only stage, so old containers never read a new release's config; the staged compose digest is computed over the staged files (`config_digest(read_from=...)`). Renders are validated with `ANTHIVE_CONFIG_STRICT=1`; host tools are strict anyway, only ant-serve, ant-browse and ant-mcp call `config.set_unknown_keys_lenient()`, and `config.CRITICAL_KEYS` are strict everywhere. `up` stages, runs `check`, and promotes only when nothing blocks; `passwd` promotes only `caddy/auth.caddy`; render/promote hold an flock on `stack/.lock` and write temp + rename (`_atomic_write`). The watcher config is rendered only with deposits on (the live copy is removed by promote, not by a stage-only render). Caddy snippets are 0644 (`CADDY_FILE_MODE`: Caddy's root may be a remapped uid; `stack/` 0700 keeps them private), `_check_caddy_readable` warns otherwise; `up` holds the stack lock from stage to promote. Fourth config role `watcher` (`anthive-watcher.yaml`: host paths, real state_dir, full S3 keys, `api_url` = Caddy's tools listener `127.0.0.1:<ports.tools>`, `PORT_TOOLS` 8079, `render_caddy_tools`, imported through `ANTHIVE_HTTP_REDIRECT_SNIPPET`: identity headers dropped, `X-Anthive-Internal` required), `ant-stack watch` (`watcher_env`, `watcher_command`, printed by `check`). `check` counts datasets with `lib/h5adstore.catalog_dataset_mds` (the catalog scan's walker). `publish-library --s3-host-config PATH` runs `ant-sync library --no-git` on the host. Tests at the end of `tests/test_ant_stack_hardening.py`.

- 2.46.2: `load_site` keeps `site_key_findings(user, example)` in `_key_problems` / `_key_warnings` (unknown keys: PROBLEM in `STRICT_SECTIONS`, WARNING elsewhere, `EXTRA_SITE_KEYS` / `FREE_FORM` for keys the example only comments); `_validate_rendered_config` reports a ConfigError as one line and `check` prints render errors as PROBLEM; `watch` prints its command; container configs carry `mcp.mcp_url`. Tests: `tests/test_scratch_site_2462.py`.

- 2.46.5: `ui:` block (`facets`, `caveats`, `api`, `mcp`, booleans, strict section, `UI_SWITCHES`, `ui_settings`) rendered into every role as `ui`; `mcp_enabled(site)` = `services.mcp` and `ui.mcp` drives the mcp profile, `mcp.enabled`, the plan and `up`'s cleanup; `render_caddy_mcp` writes `stack/caddy/mcp.caddy` from `config/caddy-mcp.on|off` (the off snippet answers a JSON 404 on `/mcp`; rendered from the checkout so it does not depend on the image's Caddy config) and the caddy service gets `ANTHIVE_MCP_SNIPPET` pointing at it; `_check_ui` prints the parts that are off and warns about caveats. ant-supervisor skips `mcp` and sets the off snippet when `ui.mcp` is false. Tests: `tests/test_ant_stack_ui.py`.

- 2.47.0: site.yaml `artefacts:` block (`ARTEFACT_SITE_KEYS`, validated) rendered as `artefacts_*` to every role; `_watcher_enabled` (dataset deposits or artefacts) decides the watcher config, the tools listener and the presigning pair; the read-only pair `secrets/s3_artefacts_read_*` becomes the api's `artefacts_s3`; `_check_artefacts` (half pair, s3 off, how files are served, the Caddy `Location` log filter, the h5adstore `.gitignore`). Tests: `tests/test_ant_stack_artefacts.py`.

- 2.47.2: `_can_presign` (s3.enabled or a `datasets.central_watcher` site) decides `_deposit_enabled` / `_artefacts_enabled`, so a central site presigns with only the `s3_ingest_*` pair (`_central_s3_block`) and `s3.enabled` can stay false (`_check_s3` then asks for no read-write pair; `_check_artefacts` checks the ingest pair on a central site; `_artefacts_read_block` also works there when `s3.bucket` and the read pair exist); `image_space_warning` (`check` for missing images, `pull` for all; docker root from `docker_root_dir`, warning only) and `old_image_tags` (`pull` prints the `docker rmi` command, removes nothing). Tests: `tests/test_ant_stack_2472.py`, `tests/test_artefact_central_watcher.py`.

- 2.49.0: `check` problems may be `Problem` (a str with `id` and `scope`); `up`/`init` drop only scope `ingest_image` (`blocking_for_up`), never by text (GitLab #35). Only the image problems carry ids so far. Tests: `tests/test_ant_stack_problem_scope.py`.

- User admin (doc/DESIGN_user_admin.md): `auth.user_admin` (`USER_ADMIN_MODES`, default two_factor, YAML false = off), `user_admin_enabled(site)` = authelia and not off. Then `ensure_secrets` makes `secrets/accounts_secret` (api + accounts only) and `secrets/proxy_secret` (`PROXY_SECRET_FILE`: bound read-only into the api, handed to Caddy as `ANTHIVE_PROXY_SECRET` through `stack/.env`, which is then 0600 (`_env_file_mode`, listed in `secret_files`) because Caddy runs with capabilities dropped and cannot read the site uid's 0600 file; no other service gets it, and Caddy sends it only to the api: its browse proxies read `ANTHIVE_BROWSE_PROXY_SECRET`, which ant-stack never sets (it renders no `local_tools_trusted`), so web gets `unset`; the users routes need Caddy's voucher on every site), compose gets the `accounts` service (profile `accounts`, so an off site never starts it; serve config, the secret, `authelia/users/` and `accounts/` read-write, network `accounts` with `internal: true` shared with the api only), api and serve configs get `accounts_url`, serve gets `authelia_users_file`, every role of an authelia site gets `auth.user_admin` and `auth.reset_by_mail` (smtp set), and `render_authelia` adds the `two_factor` rule for `USER_ADMIN_RESOURCES` on `_hostnames(site)` (two_factor only) and `totp.issuer`. Basic, trusted-proxy and none render exactly as before. The users file lives in `authelia/users/` (`authelia_users_path`); `promote` (init, render, up) runs `migrate_authelia_users_file` first: under the stack lock and both users-file locks it renames the old `authelia/users_database.yml` and leaves a relative link, so an Authelia still on the old config reads the same file until `up` recreates it; two real files are a SiteError. `passwd` before the move writes the old file (`_authelia_users_file`). `check` (`_check_user_admin`, authelia only): pending move (scope `users_file_move`, in `NON_BLOCKING_FOR_UP`), two files, missing or unreadable accounts secret or proxy secret, a staged or live `configuration.yml` without the rule (`user_admin_rule_findings`), and where enrolment codes go without SMTP. Tests: `tests/test_ant_stack_user_admin.py`.

- 2.51.0, problem ids (GitLab #93): Since 2.51.0 every problem `check` returns (also `site_key_findings` and `user_admin_rule_findings`) is a `Problem` with a required id matching `PROBLEM_ID_RE` (GitLab #93); a test parses the source and fails on a plain `problems.append(...)`. Tests: `tests/test_ant_stack_problem_scope.py`.

- 2.51.0: `render` chmods `stack/caddy` and `stack/staging/caddy` to `CADDY_DIR_MODE` (0755; a 0700 folder under umask 077 crash-looped Caddy); `up` ends with `caddy_crash_reason` (state and restart count sampled `CADDY_SETTLE_SECONDS` apart; a docker error never blocks) unless `--no-wait`. Tests: `tests/test_ant_stack_caddy_up.py`.

- 2.51.0: `_write_secret` and `_atomic_write` go through `lib/durable_io` (unique temp name, fsync of file and folder, mode set explicitly; GitLab #85). Tests: `tests/test_ant_stack_durable_writes.py`. `load_site` refuses uid 0 or gid 0 (`refuse_root`, `runs_as_root`, GitLab #39) for every command; only `build` and `config-path` pass `allow_root=True`; check's `run_as_root` problem stays for a site loaded that way. Tests: `tests/test_compose_hardening.py`. `ensure_secrets` never prints the initial passwords (GitLab #78); `prune_initial_passwords` (called by `check` and `passwd`) drops a line of `secrets/initial-passwords.txt` once its password no longer works (Authelia's users file holds another hash than the seed in `secrets/users.yaml`, or the seed no longer verifies it after `passwd`; an account not yet in the users file keeps its line) and deletes the file when none is left. Tests: `tests/test_secret_handling.py`.

- 2.51.0, two sites on one bucket (2026-12-18): every key a site writes stays below its `s3.prefix`
  (doc/DEPLOY_CONTAINERS.md, "Two sites, one bucket"). Before, `catalog_manifest.DEFAULT_S3_KEY` put the manifest
  at the bucket root whatever the prefix, the incoming and catalog prefixes of hand-written configs defaulted to
  `__incoming/` and the root, deposit staging was `__deposits/<site>/` at the root, `ant-ingest prune
  --include-catalog-orphans` listed the whole bucket (a root site would have deleted another site's keys) and a
  root site's `ant-sync pull` downloaded `<other prefix>/<Group>/static/` files. Now `config.get_s3_prefix`,
  `get_catalog_prefix` and `deposit_staging_root` derive every default from `s3.prefix` (`ingest_watch.prefix`,
  `catalog_prefix` and `datasets_deposit_staging_prefix` default to null = follow it; a central-watcher site keeps
  `__deposits/` and `__incoming/`), `write_manifest` needs `prefix=`, ant-stack renders the staging prefix into
  every role (the api config has no s3 block when `s3.api_access: none`), and ant-sync / ant-ingest skip keys whose
  first folder the local store lacks and print them ("Left alone"). `shared_bucket_advice` adds non-blocking
  problems (scope `advice`, printed as `WARNING [id]`): `s3_prefix_empty`, `s3_incoming_outside_prefix`,
  `s3_catalog_outside_prefix`. mus still uploads to the root `__incoming/`; only a root site or one with
  `datasets.incoming_prefix: __incoming/` reads it. Checked on a scratch MinIO with two sites (prefixes
  `anthive`/`intern`, then root/`intern`): pushes, manifests, API dataset and artefact deposits, the watcher, a
  priority pull with eviction and a root-site pull left the other site's objects byte-identical (ETags). Tests:
  `tests/test_shared_bucket_prefix.py`.

- 2.52.0, shared datasets on one bucket (2026-12-18, doc/DESIGN_shared_bucket.md): one S3 delete gate
  (`lib/s3_gate.py`) for every delete in `lib/` and `bin/` (incoming clean-up, version purge, artefact and DE
  sidecar deletes, deposit staging, library sync, ant-ingest prune); it refuses `_shared/`, registered foreign
  prefixes and keys outside the site's roots, and a root site refuses everything while the registry
  `_shared/_sites/` is unreadable. Datasets can be published once into immutable, content-named folders
  `_shared/<Group>/<name>@<sha12>-<digest8>/` and named by `shared_folder` in each site's `.md`;
  `durable_io.break_hard_link` runs before every read-write duckdb open, the four pushers detach (copy the rest
  below the own prefix, drop the pointer) before they upload, ant-sync and ant-serve read a live shared dataset from
  its folder. Each site writes `P/_catalog/shared_refs.json` and its registry record with the manifest;
  `bin/ops/ant-shared` (`status`, `publish`, `adopt`, `gc`, `forget-site`) and `lib/shared_gc.py` (mark, 30 day
  grace, re-read before the sweep, fail closed on a missing or week-old list). ant-stack: `s3.shared` (enabled,
  gc_grace_days, refs_max_age_days) rendered into `shared_bucket`, `check` advice `shared_registry_unreadable`.
  Deviation from the brief: copy-on-write happens at the first push, not the first local write (reasons in the
  design doc). Tests: `tests/test_s3_gate.py`, `tests/test_shared_data.py`, `tests/test_shared_gc.py`, the
  `s3.shared` tests in `tests/test_shared_bucket_prefix.py`. Fake S3 only; not yet checked on a scratch MinIO.
- 2.52.0, review of the shared bucket build (2026-12-18): fourteen findings fixed, each with a regression
  test. The gate: every manifest write registers the site (sharing on or off); registry objects count by their
  prefix whatever their format or site id, and a root site refuses deletes while one names no usable prefix; a
  taken site id makes `ant write-manifest` exit 1 and `ant-stack check` fail `[shared_site_id_taken]`; the
  version purge no longer makes a key's own prefix a root; `ant ingest prune` deletes per batch and keeps the
  ledger entries it could not delete; `check` probes the registry on every S3 site; a failed registry read is
  cached for 60 s. Copy-on-write runs in two phases (copy before the push, pointer cleared after the verified
  push), the merge copies before it changes the `.md` and copies the layer files of a stale pointer
  (`copy_stale`), the pipeline counts only existing files as replaced, copies carry metadata with REPLACE.
  `publish` keeps the own copies; `ant shared drop-own-copy` removes them. ant-sync sees inactive shared
  datasets. The gc moves a mark to a site's latest `released` time and lists a folder again before the sweep.
  The manifest holds only content (names, sizes, sha256s); per-site data moved to `_publisher.<site_id>.json`.
- QA of the shared bucket after 2.52.2 (2026-12-19, released in 2.53.0): three sites (prefixes `a/`, `b/` and the
  root) on a local MinIO ran publish, adopt (hard links and download), drop-own-copy, an annotation on an adopted
  duckdb, the push that detaches, pull, evict, a gc through its grace period with a site adopting between mark
  and sweep, forget-site, an unreadable registry, a taken site id, `ant ingest prune --include-catalog-orphans`
  on a prefixed and a root site, `delete_consumed` with another site's incoming prefix, two sites publishing one
  folder at once through a client that drops `IfNoneMatch` (Hetzner), a publish failing at the manifest and at
  the reference list, a push killed in the middle of the detach and racing adopt / drop-own-copy / push / detach;
  after every step the other sites' objects were listed and compared (ETag, size, LastModified). The run is
  `tests/test_shared_bucket_minio.py` (skips without a MinIO binary, `ANTHIVE_MINIO_BIN`). Fixed, each with a
  regression test: the orphan scan of `ant ingest prune --include-catalog-orphans` counted every artefact file
  (S3 only) and the S3 files of catalogued datasets that are not local (evicted, never pulled in priority mode, a
  dangling overflow symlink) as orphans and deleted them, and with that flag the prune ledger was never cleared,
  so later prunes deleted newer uploads to the same incoming keys (`bin/ingest/ant-ingest`); the copy phase of
  the detach overwrote own files newer than the folder's with the folder's older ones (`prepare_detach` keeps an
  own object stored after the folder's); a catalog prefix equal to another site's prefix made that site's keys
  deletable (`S3Gate.own_prefixes`, registration refused, `check` problem `shared_catalog_prefix_taken`); the
  dataset pushers wrote below another site's prefix when a root site's store had a folder of that name
  (`S3Gate.check_write` in ant-sync push, the pipeline's catalog push and the h5ad merge); the gc sweep deleted
  a deeper shared folder below the swept one; `ant_s3` took `ANT_S3_PREFIX` or the credentials file's prefix
  for a root site; the watcher only printed a refused site registration (now an item warning,
  `write_manifest(strict_records=True)`). `tests/test_s3_gate.py` scans the syntax tree as well: the regex
  missed `delete_object(Key=..., Bucket=...)`, aliases, `getattr` and the resource API.

### 2.54.0: named buckets

- Phase 0 of `doc/DESIGN_multi_bucket.md` (2026-12-19, built on Mark's "build"): the `storage:` block in
  site.yaml and anthive.yaml (`config.get_storage`, `apply_storage` makes `s3` the default bucket's view;
  without `storage:` the `s3` block is the one bucket `home`), `lib/storage.py` (`locate`, `bucket_of`,
  `is_copy`, `may_write`, markers, `router`, `stamp_plan` / `stamp_apply`), the marker
  `<prefix>_anthive_bucket.json` and `bin/ops/ant-storage` (`status`, `check`, `init-bucket`, `stamp`), the
  N-bucket `s3_router.BucketRouter` (routes by longest prefix, `ReadOnlyBucket` before any request), new
  `s3_gate` rules (reason codes `read_only_bucket`, `marker_<verdict>`, `marker_key`, `site_level_not_default`,
  `no_collection`, `other_bucket`, `copied_dataset`, `outside`), and every reader and writer through `locate`.
  ant-stack renders `storage:` per role with per-bucket key files and checks markers, keys and unconfigured
  collection buckets.
- Shared folders retired in the same round (they were deprecated in 2.53.0, no dataset used them):
  `lib/shared_data.py`, `lib/shared_gc.py`, `bin/ops/ant-shared`, the overlay and detach code in ant-sync, the
  pipeline, the h5ad merge and ant-serve, the site registry in `s3_gate` and `catalog_manifest`. The object
  `_shared/_sites/dev-mark.json` stays in the dev bucket; nothing deletes it automatically.
- Deviations from the design: ant-serve still lists each named bucket at the scan (a dataset whose duckdb is
  missing from its bucket must stay out of the catalogue until phase 1 brings unavailable states); one physical
  bucket name per endpoint per site; `ant_s3`'s write commands are refused on a `storage:` site instead of
  becoming bucket-aware. Details in the design's "Deviations in phase 0".
- Tests: `tests/test_storage.py`, `tests/test_ant_storage_cli.py`, `tests/test_ant_stack_storage.py`,
  `tests/test_ingest_buckets.py`, the rewritten `tests/test_s3_gate.py`, and `tests/test_multi_bucket_minio.py`
  (replaces `tests/test_shared_bucket_minio.py`; two named buckets in one physical bucket plus a separate one,
  ingest into the default bucket, refusal on a read-only bucket with ETags unchanged, marker checks, a legacy
  site's keys unchanged).

### 2.54.1 (unreleased): keyless containers, one physical bucket per named bucket

- 2026-12-20, Mark: buckets are physically different buckets, always used from their root. `ant-stack` refuses a
  `storage:` bucket with a prefix (`bucket_prefix_not_allowed`) and two named buckets on one endpoint and
  physical bucket (`bucket_shared_physical`) when it loads site.yaml (`_one_physical_bucket_each`, on the raw
  block before lib/config parses it; lib/config still accepts prefixes). The advice `s3_prefix_empty` is
  removed, `bucket_collection_advice` returns nothing with `s3.enabled: false` (the call site already skipped it).
- Keyless sites (S3 off in the containers, keys in a host `anthive.yaml`): `ant sync pull --include-copies`
  pulls copies from the owner's bucket, checked against the `source:` block (HEAD first, then the streamed bytes
  with `If-Match`), temp file + rename, records in `<state_dir>/copy_pulls.json`; a mismatch places nothing and
  ends the run with exit 1. `ant share status --write-status` writes `<state_dir>/share_status.json`
  (`lib/share.write_status_file`, format `anthive.share_status/1`); an api with S3 off takes the copies'
  deviations from it (`source_check` in `data_location`), re-reading a changed file every 30 s at most.
  `_METADATA_CACHE_VERSION` unchanged (12). Tests: `tests/test_ant_sync_copies.py`,
  `tests/test_keyless_copies_minio.py`, additions to `tests/test_share.py`, `tests/test_ant_serve_copies.py`,
  `tests/test_ant_stack_storage.py`.
- Fixes from the scratch-site release check of the keyless flow (2026-12-20):
  - `ant share copy` crashed on every host with `ModuleNotFoundError: numpy`: `share._find_md` went through
    `dataset_deposit` (-> `ingest_pipeline` -> `ingest_md_fill`, numpy), and the ant-share header lists boto3
    and pyyaml. Containers have numpy, so no test saw it; the same class of fault as the 2.52.1 finding above.
    The rule moved to `ingest_versions.find_dataset_md`. `tests/test_script_import_closure.py` now runs the
    keyless host paths of ant-share, ant-sync, ant-storage and ant-stack's copied check in a child interpreter
    that refuses every package the tool's header leaves out (`tests/script_import_closure.py`), and fails on any
    refused import from repository code, also one a try/except swallows.
  - One revoked read key of an owner's bucket stopped the whole hourly pull with a traceback (`_listed`). In
    `pull` a bucket whose listing fails with a ClientError or BotoCoreError is skipped with one `[ERROR] bucket`
    line and exit 1; a read-only bucket no local collection names is not listed. Other commands still stop.
  - An owner change of a copy the reader already held was silent at pull time. A held file now gets one HEAD of
    the owner's object; a change prints `[CHANGED]` (advice, exit 0, `changed at the owner=N`), a HEAD error is
    an `[ERROR]` that keeps the file.
  - `bucket_prefix_not_allowed` and `bucket_shared_physical` named only the first entry. The rule is
    `storage.physical_bucket_findings`, shared by ant-stack (`SiteProblems`, every entry, exit 2) and
    `ant storage check` / `status` (a keyless site's buckets live only in the host config).
  - `ant-stack check` said nothing about copies on a keyless site; it reads `<state_dir>/share_status.json` now
    (`share_status_missing`, `share_status_stale`, `share_status_unreadable`, the deviations as advice).
  - The guide sent keyless admins to `ant-stack ingest -- ant share ...` (fails without buckets), listed an
    `api_url` for a tools listener a keyless site never has, and restarted the api from cron without `--site`
    and every hour. New `ant sync pull --placed-marker FILE`; the cron job restarts the api only when the file
    is there.
- Second round of the release check (2026-12-20):
  - Security: a host config without `api_url` made every host tool POST rescan, release and restore to
    `http://localhost:8080` with the site's internal secret, to whatever listens there on a keyless host. New
    `api_url: off` (also `none`, `no`, `false`, YAML's boolean off, and `ANTHIVE_API_URL=off`). The rule lives in
    lib/config.py: `api_url_off`, `get_api_url` returns `API_OFF_URL` (an `.invalid` host, so a forgotten caller
    resolves nothing), `internal_auth_headers` returns `{}`, and `api_call_allowed(url, what)` is the one check
    every POST helper calls (ant-sync `_admin_post`, `anthive_db._post_ant_serve` and so AnnotationWriter and
    DEWriter, `ingest_pipeline.ApiClient` (raises `ApiOff`), ant-drop-indexes, ant-migrate-to-parquet, ant-score
    `_run_rescan`, ant-de-fill-base-mean, both fleet scorers, ant-refresh-views). It prints
    `ant-serve: api_url is off, no rescan/release asked` once per process. `ant ingest` and `ant ingest-watch`
    refuse to start with the api off (publishing needs it). ant-share and ant-storage make no api call.
  - Decision on the implicit default: kept. With neither `api_url` nor `ANTHIVE_API_URL` the tools still call
    `http://localhost:<rest_api_port>` with the secret, because a shared dev host (`local_tools_trusted: false`,
    GitLab #97) needs the secret on loopback and `rest_api_port` always has a value from the defaults, so "no
    port configured" cannot be told apart. The default never leaves the machine. `api_call_allowed` warns once
    per process when it sends the secret to that implicit default; the guide's host config sets `api_url: off`.
  - ant-sync tells `skipped (ant-serve not reachable at <url>)` from a 401 or 403 (`WARNING: the api at <url>
    refused the internal secret`), flushes stdout before its `Error:` line and counts unlistable buckets and
    unplaced files apart in it (`_failure_line`).
  - `ant-stack check` on a keyless site: datasets without a local .duckdb point at the host cron
    (`missing_duckdb_advice`), not at `s3.api_access: read` or `ant-stack ingest -- ant sync pull`. The stale
    status message formats its age (`share.format_age`) and says it is judged on `checked_at`. A YAML syntax
    error in site.yaml is one line with file, line and column (`yaml_error_line`), exit 2.
- 2.55.0 (worked on as 2.54.2; that number went to the MCP SDK 2.x patch), a watcher for a site on another host (2026-12-21): the dev box gets a second watcher for
  anthive.bdslab.org, whose api runs keyless on gbw-s-cbd03 and learns about datasets only from its hourly git
  pull and `ant sync pull`. The 2.54.1 refusal of `api_url: off` stopped it. Rather than inferring the mode from
  `api_url`, it is the explicit key `ingest_watch.served_elsewhere`, which requires the api off at both levels
  (the post-step tools read the top-level key) and `store_git_push`. Served is recorded as NULL, not true; the
  delete gate is the catalog copy plus "every commit that changed the item's `.md`, `.h5ad.mus` and `index.md` is
  on `@{u}`" (`git ls-files --error-unmatch`, `git diff --quiet HEAD`, `git rev-list --count @{u}..HEAD -- paths`),
  so a person's later push also unlocks it. The DE-only route pushes the duckdb in this mode only (in the default
  mode it still pushes only the `.de.parquet`, so a keyless reader of the dev box's own bucket keeps an older
  duckdb after a DE-only deposit; not changed here).

### 2.55.0 (unreleased): one site, one bucket

Mark decided on 2026-12-23 to drop the multi-bucket setup of 2.54. Removed: `storage:` named buckets, collection
`bucket:` routing, read-only buckets, copies between sites (`lib/share.py`, `ant share`, `--include-copies`,
`copy_pulls.json`, `share_status.json`), `lib/storage_ops.py`, `lib/storage_holds.py` and the `ant storage` move
commands, about 8,600 lines with their tests. Kept: the marker (writer only), signed links, `served_elsewhere`, the
keyless host sync, `ca_bundle`. Migration ids `storage_block_deprecated`, `storage_multi_bucket_removed`,
`collection_bucket_not_supported`, `copy_not_supported`; new `ant storage unstamp`.

## ant-serve (from bin/api/CLAUDE.md)

Measured timings and release notes that explained a rule in bin/api/CLAUDE.md; the rules stay there.

- 2.52.1, scratch check of 2.52.0 (2026-12-18): two scratch sites on a local MinIO ran publish, adopt (hard links), drop-own-copy, an annotation on the adopted duckdb (hard link broken first) and the push that detaches (own copy below site-b/, shared folder unchanged), and the gate from a prefixed and a root site; it found two missing script dependencies (ant-stack: boto3; ant-shared drop-own-copy: numpy through dataset_deposit). tests/test_script_header_boto3.py now fails on a bin/ script that imports boto3 without declaring it.
- 2.52.2 (2026-12-18): `auth.smtp.subject` in ant-stack (requested by the management session: intern and anthive.bdslab.org share one Migadu mailbox, so their Authelia mails need different subjects).
- 2.53.0, dataset status (2026-12-18/19, doc/DESIGN_dataset_status.md): Mark asked that every dataset say clearly whether it is public or private, under which licence or agreement it is held and which lab owns it. Decisions: agreement and owner semi-controlled and extendable per site; "private" in visible text for `access: internal`; owner of external data is the lab that brought it in (else the senior author). The store was backfilled with `bin/meta/ant-status-backfill` from a reviewed table (`doc/2026_12_18_dataset_status_backfill.tsv`, h5adstore 3224c70); Y22/BBB and G23/MIC were closed pending review; the 25 older CellxGene datasets got `license: CC-BY-4.0` after a check of CellxGene's submission policy, five of them were opened and the Clarence2025 DOI fixed (`doc/2026_12_19_cellxgene_licence_fix.py`, h5adstore dbd1c87). `voet` joined the default owners for the Voet2025 data. The mus CLI still drops `agreement`, `agreement_ref`, `owner` and `license` when it re-stamps a sidecar until the mus vocabulary has them (requested from the mus session); do not run `mus h5ad check` on existing sidecars. Technology `10x_flex` added to the snapshot `lib/_mus_vocab.yaml` for Thackray2026, the first 10x Flex dataset.
- 2.54.0 (unreleased), access tier and PI (2026-12-19, doc/DESIGN_dataset_status.md "Access tier"): Mark approved the three-badge interface (Public, Internal, Private) with the PI chip next to it, for the release after 2.53.0. The tier is derived (`dataset_status.access_tier`), never stored: in-house agreements come from `dataset_internal_agreements` (default vib, kuleuven). The web UI never guesses Internal when an older API sends no `access_tier`; it reads public or private from `visibility`. Old `vis=` links on /collections map to the tier chips (public to Public, private to Internal and Private).
- 2.54.0 (unreleased), fixes from the 2.53.0 scratch-site check (2026-12-20): a dataset `.md` without
  `layers_include` converted with "(no layers to convert)" and exit 0, and the served dataset answered every
  expression query with a 500. `ant convert` now refuses it unless `--allow-no-layers` (refusing was safe: all 175
  catalogued store datasets list layers, `ingest_md_fill` always fills the key, and no test converted without it);
  `AnthiveDB._require_layer` / `require_expression` raise `NoExpressionLayersError` (409) or
  `LayerUnavailableError` (400) where no sidecar exists, and ant-serve maps them from the exception chain behind
  any wrapping `HTTPException`, so no route needed its own handler. The guide got a minimal collection
  (`doc/examples/MyStudy2026/`, converted and served by `tests/test_doc_example_dataset.py`). `ant-stack check`
  prints `[id]` on PROBLEM lines too (`problem_line`), and `ant-stack pull` no longer lists `:latest` or any tag
  of the current image as old.
- Facet result caches (2.44): with an LRU smaller than facets x scopes, each `/genes/{g}/facet-effects`
  recomputed everything, 25 s warm and 170 s cold. Hence `FAMILY_CACHE_ENTRIES`.
- Warm-up gate (2.46.1): the 503 `warming_up` answer of the cross-dataset facet routes was added because the
  first requests after a restart built the same tables on request threads.
- Module rank warm-up (2.46.4): the step paused `pause_seconds` after every dataset, so a restart with every table
  cached still took datasets x 0.5 s (77 s for 153 datasets on intern). Since then it pauses only after a table it
  built.
- Persistent facet cache, dev store with 153 datasets: facet and module phases took 94 s without the cache, 127 s
  on a cold start that also writes it, and 21 s warm, of which 6 s is the GENCODE parse that the containers do not
  have.
- Facet engine v2 is from 2026-10-05, v3 from 2026-10-06 (API 2.44.0).

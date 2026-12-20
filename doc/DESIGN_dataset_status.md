# Dataset status: visibility, agreement, owner

Agreed with Mark on 2026-12-18. Every dataset carries a clear status with
three parts: who may see it on this site, under which terms we hold it,
and which lab answers for it. A collection can mix values; the cascade
handles that (group `.env` for the common value, the `.h5ad.mus` sidecar
for the exceptions).

## Fields

All three live in the annotation (`.h5ad.mus` + `.env` cascade, resolved by
`lib/mus.resolve_annotation`), next to `license` and `contributor`. The
`.md` keeps catalogue fields only.

| Key | Values | Notes |
| --- | --- | --- |
| `access` | `internal`, `public` | Unchanged and still the only enforced switch (`lib/dataset_access.py`). Shown everywhere as **private** / **public**. The stored value stays `internal` (mus vocabulary, deposits, clients). |
| `agreement` | semi-controlled: `open`, `cellxgene`, `synapse`, `vib`, `kuleuven`, `mta` | The terms we hold the data under. Known values come from config; another value is a warning, never an error, so the list grows without a release. |
| `agreement_ref` | free text | Names the agreement for `mta` (partner, contract number) or the Synapse study id. Optional. |
| `owner` | semi-controlled lab id: `de_strooper`, `holstege`, `switch`, `verstreken`, `de_wit`, `voet` | The lab that answers for the data on this site. External data: the lab that brought it in; in case of doubt the senior author's last name, lower case, spaces and hyphens as `_` (e.g. `de_jager`). Another value than the known list is a warning. |

`contributor` stays the free-text authorship field. `data_use` (open /
controlled) stays for compatibility; a mismatch with the agreement class
is a warning.

### Agreement classes

Each known agreement value has a class, `open` or `restricted`:

```yaml
# anthive.default.yaml
dataset_agreements:
  open: open          # published under an open licence; license: holds the SPDX id
  cellxgene: open     # downloaded from CellxGene Discover (CC-BY-4.0 unless the collection says otherwise)
  synapse: restricted # Synapse / AD Knowledge Portal data use agreement (ROSMAP and anything joined from it)
  vib: restricted     # VIB owned in-house data
  mta: restricted     # another MTA or data sharing agreement; agreement_ref names it
  kuleuven: restricted # KU Leuven owned data (a KU Leuven lab outside VIB)
dataset_owners: [de_strooper, holstege, switch, verstreken, de_wit, voet]
```

A site extends the lists in `site.yaml` under `anthive:` (free-form
passthrough). The YAML lists replace the defaults, so a site lists the
full set. An unknown agreement value counts as `restricted` (fail closed).

### Access tier (since 2.54.0)

Agreed with Mark on 2026-12-19 ("go for the 3 badge interface"): the
interface must make plain what is public, internal and private, and name the
PI who owns the data. The tier is derived, with no new sidecar key, by
`lib/dataset_status.access_tier` (the one definition; ant-serve serves it as
`access_tier`, the web UI and ant-mcp only read that field):

| Tier | Rule | Meaning shown to users |
| --- | --- | --- |
| `public` | `access: public`, whatever the agreement | Open to anyone. |
| `internal` | private, and the agreement is in `dataset_internal_agreements` or its class is `open` | The lab's own or openly licensed data, kept to this site's users. Fine to discuss inside the lab; unpublished. |
| `private` | private, and the agreement is restricted and not in-house (`synapse`, `mta`, an unlisted value), or there is no agreement | Third-party data under an agreement (a Synapse DUA, an MTA) or of unknown terms. Do not share outside this site; check the agreement before showing results. |

```yaml
# anthive.default.yaml; env ANTHIVE_DATASET_INTERNAL_AGREEMENTS (comma separated)
dataset_internal_agreements: [vib, kuleuven]
```

A missing agreement reads Private on purpose: unknown terms get the careful
tier. A public dataset with a restricted agreement reads Public, because
that is what it is; the `public_restricted` error says it is wrong. The
tier is a label, never a gate: `access` still decides who sees a dataset.
Values are compared after `normalise`, and the list replaces the default
(`[]` = no in-house agreements). The PI is the `owner` lab
(`owner_label` in the web UI: "PI: De Strooper"); a dataset without an
owner shows "PI: unknown" as a warning.

Surfaces: `access_tier` on `/databases` rows and `/databases/{id}/info`,
`access_tiers` on collections, the filter `access_tier=` on `/databases`
and `/gene_stats_all` (422 for other values), counts in the admin
`/stats`, `search_datasets(access_tier=)` and the status line in ant-mcp
(tier and PI first). The web UI shows one badge component everywhere a
dataset or collection appears, and the `/collections` chips Public,
Internal and Private replace the visibility chips (old `vis=public` maps
to Public, `vis=private` to Internal and Private).

## Rules

These are curation checks, not access gates. Everyone with access to a
site sees all its data (agreements apply per server,
feedback of 2026-10-20).

| Finding | Level | Where |
| --- | --- | --- |
| `access: public` with a restricted or unknown agreement | error | deposit check (deposit refused at check, held if it gets through), store check, ant-serve startup log |
| `agreement` missing | warning (deposit: held as `agreement_unknown`) | deposit, store check |
| `agreement` not in `dataset_agreements` | warning | deposit, store check |
| `owner` missing | warning (deposit: held as `owner_unknown`) | deposit, store check |
| `owner` not in `dataset_owners` | warning | deposit, store check |
| open agreement without `license` | warning | deposit, store check |
| `data_use: open` with a restricted agreement | warning | deposit, store check |

### Restricted data on a public website

Mark: warn when Synapse (or any restricted) data is put on a public website.

* ant-serve logs a warning at startup and after a rescan when restricted
  datasets are visible to anonymous visitors: `auth.mode: none`, or
  `internal_requires_auth: false`, or a restricted dataset with
  `access: public` (the latter is the error above).
* `ant-stack check` gives the same as a problem
  (`restricted_data_anonymous`) for `internal_requires_auth: false` when the
  store holds restricted datasets, and as advice on `auth.mode: none` with
  private datasets hidden (decision of 2026-12-18: the data stay out of sight,
  but they sit on a public website) and on `auth.mode: basic` (shared logins:
  everyone who has the password sees the data, so the agreement must cover
  all of them). A `dataset_agreements` that is not a mapping or a
  `dataset_owners` that is not a list fails `check`
  (`dataset_status_config`); ant-serve logs it and reads the list as empty,
  so every agreement counts as restricted.
* `GET /databases` and `/databases/{id}/info` carry the fields; admins see
  the counts in `GET /stats` (`dataset_status`).

## Surfaces (AA)

* REST: `/databases` and `/databases/{id}/info` add `visibility`
  (`private`/`public`, derived from `access`), `agreement`,
  `agreement_class`, `agreement_ref`, `owner`. List filters `owner=`,
  `agreement=`, `visibility=` on `GET /databases` and `GET /gene_stats_all`
  (`none` matches a missing owner or agreement; visibility is never missing,
  so `visibility=none`, like any value but `private` or `public`, is a 422). Collection
  payloads add `owners`, `agreements`, `visibilities` (sorted sets).
  `_METADATA_CACHE_VERSION` bumps.
* Deposit vocabulary (`/datasets/deposit/vocab`) lists the known agreement
  and owner values and their forms, so `vark datasets init` can ask.
  `agreement`, `agreement_ref` and `owner` join `license`/`access` as
  guarded sidecar keys on update (`ingest_md_fill.GUARDED_SIDECAR_KEYS`).
* MCP: `get_dataset_info` and `search_datasets` show the status line and
  accept the filters.
* Web: one status line on the dataset page (private/public badge, agreement,
  owner), the same in the datasets list with filters; collection pages show
  the mix. Help page section.
* vark / pyvark: fields in the output, list filters, `datasets init`
  questions. Skills: anthive-dataset-deposit, mus-h5ad-deposit.
* mus: `agreement`, `agreement_ref`, `owner` can join the soft fields of
  the mus vocabulary (Mark's repo and push); anthive does not depend on it.

## Migration

`ant-status-backfill` (bin/meta) drafts a TSV from the store with the
evidence per row; Mark reviews it; the same tool then writes the sidecars
(each dataset's `.h5ad.mus`; it never writes a group `.env` or `index.md`), bumps each
`.md` PATCH version with a changelog entry and a caveat stating the status
decision and its evidence. Also fixes the off-vocabulary `source` values
(`public` and `CellxGene` become `external`) and the six Wachter2024
datasets without `access`.

Draft rules, never guessing an owner for in-house data:

* accession on CellxGene, or source CellxGene: `cellxgene`, license CC-BY-4.0
  only when the collection says so.
* `Synapse:` accession, or ROSMAP-joined (`feedback_rosmap_derived_internal`):
  `synapse`.
* GEO / SRA accession and access public: `open` (no SPDX licence; GEO states none).
* source internal: `vib` (or `kuleuven` for a KU Leuven lab outside VIB), owner from `data_project` / contributor, else asked.
* external: owner = senior author's last name from the group `index.md`
  (`last_author`).

### Applied 2026-12-18

`bin/meta/ant-status-backfill` wrote all 171 datasets (h5adstore commit
3224c70); the reviewed table with the evidence per dataset is
`doc/2026_12_18_dataset_status_backfill.tsv`. Mark's decisions: in-house
data the lab released publicly is `open`; Gabitto2024 and Prinz2026 are
`synapse`; Voet2025 is `kuleuven` with owner `voet`; external data is owned
by the lab that brought it in (`de_strooper`). Left open: the agreement of
Gazestani2023 (public, so the check reports it until it is set or closed)
and of Yang2022_BBB, closed to private on 2026-12-18 until the ROSMAP
crosswalk is checked; the owner of Sun2026.

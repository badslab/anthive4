# bin/ops/ — operations, sync, and infra utilities

Process supervision, S3 sync, build helpers, and developer wrappers.

| Tool | Role |
| --- | --- |
| `ant-stack` | **The deployment tool.** Renders `site.yaml` into a docker compose stack under `<state_dir>/stack/` and drives it (`init`, `check`, `render`, `up`, `down`, `logs`, `ps`, `pull`, `build`, `passwd`, `ingest -- ...`, `publish-library`). Renders three configs (`anthive.yaml` for web+mcp, `anthive-api.yaml`, `anthive-ingest.yaml`) so S3 keys only reach ingest unless `s3.api_access` says otherwise; api/mcp see only their own secret files. Tests: `tests/test_deploy_config.py`, `tests/test_ant_stack_hardening.py`, `tests/test_one_bucket_migration.py` (2.55.0: a deprecated `storage:` block, `storage_block_deprecated` advice, `storage_multi_bucket_removed`, `collection_bucket_not_supported`, `copy_not_supported`). See `doc/DEPLOY_CONTAINERS.md`. Invariants: renders go to `stack/staging/` and only `init`, `render`, `up` and `passwd` promote them (old containers never read a new release's config); renders are validated strict; render and promote hold the flock on `stack/.lock` and write temp + rename; S3 keys reach a role only when its config needs them; secrets are 0600 files bound only into the services that use them (`secret_files`); the CA certificates of S3 servers with their own CA (`s3.ca_bundle`, the one bucket of a deprecated `storage:` block, `datasets.central_watcher.ca_bundle`, host paths) follow the same rule: one read-only bind per distinct file at `/run/anthive/ca/<block>.crt` (`ca_bundle_container_paths`, `ca_mounts`) into exactly the services whose rendered config names it (`ca_paths_in_config`), the configs carry that container path and the host-side watcher the host path (`_ca_for`; host-side probes in `check` use `_host_storage_block`), and `check` reports `s3_ca_bundle_missing`, `s3_ca_bundle_unreadable` (problems) and `s3_ca_bundle_not_pem` (advice) (`_check_ca_bundles`; tests `tests/test_ant_stack_ca_bundle.py`); `check` advises 2.54 copies (`copied_dataset_check`, `copy_not_supported`: a `.md` with `source:` is not served) and blocks a collection `bucket:` naming another bucket (`collection_bucket_check`, `collection_bucket_not_supported`, only with `s3.enabled`); `check` problems carry an `id` and `scope` where `up` may skip them (`blocking_for_up`, never by text), and every problem is a `Problem` with an id matching `PROBLEM_ID_RE` (GitLab #93), printed as `PROBLEM  [id] text` or `WARNING  [id] text` through `problem_line`; every command refuses to run as uid or gid 0 (`refuse_root`, only `build` and `config-path` allow it, GitLab #39); secrets and rendered files are written through `lib/durable_io` (GitLab #85); initial passwords are never printed and `prune_initial_passwords` drops them once changed (GitLab #78); `stack/caddy` is 0755 and `up` fails when Caddy crash-loops (`caddy_crash_reason`). MCP OAuth (2.56.0, `doc/MCP_OAUTH.md`): `mcp.oauth` (`validate_mcp_oauth`, authelia only), `mcp_oauth_enabled` also needs the mcp service; `ensure_secrets` makes `authelia/secrets/oidc_hmac` and the RSA key `oidc_jwks_rsa.pem` (never rotated), `mcp-oauth-secret` stores only the PBKDF2 digest of the claude.ai client's secret; `authelia_oidc_block` renders the clients (the claude.ai one only with a digest), and the key enters `configuration.yml` only as the template line of `_with_oidc_key_template` (read it back with `parse_authelia_config`, never plain `yaml.safe_load`); every render writes `stack/caddy/wellknown.caddy` (`render_caddy_wellknown`) and with OAuth sets `ANTHIVE_MCP_UNGATED` for Caddy; `check` advice `mcp_oauth_*` (`_check_mcp_oauth`). Tests: `tests/test_ant_stack_mcp_oauth.py` (incl. the real Caddyfile). What each release added (2.44.0 to 2.49.0, the `ui:` and `artefacts:` blocks, the watcher role, user admin) is in `doc/DEV_HISTORY.md`, section ant-stack; read it before changing that part. |
| `ant-adduser`, `ant-edituser`, `ant-listusers` | the command-line account tools for Authelia's users file, thin parsers over `lib/authelia_users.py` (lock, re-check, audit line with source `cli`, reserved logins, e-mail rules, bcrypt in-process; no Authelia binary). File: `-f`, else `authelia_users_file` in the config (env `ANTHIVE_AUTHELIA_USERS_FILE`), else the legacy repo file with a note; container sites use `-f <state_dir>/authelia/users/users_database.yml`. `ant-edituser --disable/--enable`. Tests: `tests/test_account_tools.py` |
| `ant-cron-run` | POSIX sh wrapper for cron/systemd: adds `~/.local/bin` etc. to PATH, exits 127 with a clear message when uv is missing, then execs the command. Test: `tests/test_library_site_modes.py`. |
| `ant-supervisor` | Runs the full stack as host processes (dev boxes, the `all` single-container mode) (api+web+mcp+caddy+authelia, plus `accounts` = `bin/api/ant-accounts` when `accounts_url` and `authelia_users_file` are both set and the page is on: `accounts_service_args`), multiplexes their stdout/stderr with colored labels, auto-restarts crashed children. With `--caddy` it always hands Caddy `ANTHIVE_PROXY_SECRET` (`caddy_proxy_secret_env`, `config.get_proxy_secret`), whatever `local_tools_trusted` says, so the users page on a dev box gets the voucher ant-serve checks; Caddy sends it to ant-serve only (`anthive_api_upstream`). `ANTHIVE_BROWSE_PROXY_SECRET` (same value, read by `anthive_browse_upstream` on the ant-browse proxies) is set only with `local_tools_trusted: false`, where ant-browse checks the voucher (GitLab #97); elsewhere ant-browse gets `unset`. `restart <name>` / `status` / `stop` subcommands. |
| `ant-sync` | Push/pull `.h5ad` and `.duckdb` files to/from the site's one bucket (boto3, mtime-aware, `_`-folder-aware). Never uploads or edits `.md` files. Skips and refuses the files of a 2.54 copy (a `source:` block: `SKIP` on pull, `[REFUSED]` on push). `pull --include-copies` prints `INCLUDE_COPIES_REMOVED` and exits 2 (2.55.0). Also runs the two-way paper library sync (`ant sync library`: records via git, PDFs via S3, literature index) via `lib/library_sync.py`; `--no-library` / `--library-only`. |
| `ant-storage` | the site's one bucket and its writer marker (2.55.0): `check` (bucket, marker state, the deprecation of a `storage:` block, collections whose `bucket:` names another bucket; exit 1 on an error), `init-bucket [NAME] [--dry-run]` (writes the marker through `S3Gate.write_marker`, never overwrites one), `unstamp [NAME] [--dry-run] [--no-commit]` (removes `bucket: NAME`, default the site's bucket name, from every collection `index.md` with `md_edit`, one git commit by path; the step before rewriting `storage:` as `s3:`). `status`, `stamp`, `move`, `drop-old`, `drop-collection` print "removed in 2.55.0" and exit 2. Wraps `lib/storage.py`. On a container site: `ant-stack ingest -- ant storage ...`; on a keyless site on the host with `ANTHIVE_CONFIG` = the host config. Tests: `tests/test_storage.py`, `tests/test_one_bucket_migration.py`, `tests/test_script_import_closure.py` |
| `ant-share` | removed in 2.55.0: a stub that prints one line and exits 2, so an old cron line fails loudly. |
| `ant_s3` | Lower-level S3 toolkit (credentials, list, status) of the site's one bucket. Mostly invoked via `ant-sync`. |
| `ant-build-reports` | Pull static report sites from the git repos listed in the config (`reports:`) and build them into `<webapp_dir>/report/<slug>/` (repos cached in `<tmp_dir>/report-repos/`; both via `lib/config`, so `ANTHIVE_CONFIG` works). Served by Caddy at `/report/<slug>/`. Test: `tests/test_build_reports.py`. |
| `ant-inactive` | Mark/unmark a dataset as inactive (drops a `.inactive` sidecar; hides it from `ant-serve`). |
| `ant-db` | DuckDB inspection / one-off queries against an h5adstore database. |
| `dev-jupyter` | Start a local JupyterLab against `frontend/jupyter/jupyter` for developing the JupyterLite notebooks. |

The Streamlit dashboard was removed 2026-06-22 along with
`dev-serve` / `streamlit-serve` / `sync-to-stlite`. The interactive
plot UI now lives in `web/templates/plot.html` (`./web/ant-browse`).

## ant-supervisor — the bits that bite

- **Config errors stop it** (exit 2, message on stderr). Unknown top-level
  keys are only warnings (`config.set_unknown_keys_lenient()`, like the
  servers). It never falls back to built-in defaults. Test:
  `tests/test_supervisor_config.py`.
- **Hosts/ports come from `anthive.yaml`** (`rest_api_host`, `rest_api_port`,
  `browse_host`, `browse_port`). Default is `localhost`; flip to `0.0.0.0`
  if you need direct LAN access without Caddy.
- **`restart <name>`** SIGTERMs the child; waits 3s; SIGKILLs if it
  hasn't exited. Caddy in particular doesn't honour SIGTERM (eternal
  grace period); the SIGKILL fallback handles that case.
- **Respawn loop always brings daemons back**, regardless of exit code. To
  stop a service permanently, stop the whole supervisor (`make serve-stop`).
- **Caddy authentication** comes from the `ANTHIVE_AUTH_SNIPPET` the
  Caddyfile imports (`caddy-auth.dev` = Authelia, `caddy-auth.prod` =
  trust the upstream proxy, `caddy-auth.none`). Basic auth exists only in
  the container stack, rendered from `site.yaml` by `ant-stack`
  (`auth.mode: basic`, `doc/DEPLOY_CONTAINERS.md` "Login modes").
- **`--prod` / `ANTHIVE_PROD=1`**: switches Caddy to listen on
  `http://127.0.0.1:8500` (no TLS) so an upstream nginx can terminate
  TLS + Authelia gate. Sets the env vars `ANTHIVE_LISTEN`,
  `ANTHIVE_TLS_SNIPPET`, `ANTHIVE_AUTH_SNIPPET`, `ANTHIVE_HTTP_REDIRECT_SNIPPET`,
  and `ANTHIVE_CADDY_BIND=127.0.0.1` consumed by `config/Caddyfile`.
  Default (no flag) preserves dev behaviour byte-for-byte: TLS-internal
  on :8501, local Authelia forward_auth, :8500 → :8501 redirect block on.
  See `doc/DEPLOY.md` for the full prod recipe.

## ant-sync — what it pushes

`ant-sync push [glob]` — `.h5ad` + `.duckdb` only (never `.md`, never
`.h5ad.mus`). Uses S3 mtime metadata to detect drift on identically-sized
files. Every pushed `.h5ad` gets `x-amz-meta-sha256` (computed from the file), which the deposit API needs
to reuse a published h5ad for a metadata-only update.

`ant-sync stamp-sha256 [glob] [--dry-run]` backfills that metadata on objects pushed before it existed:
`stamp_plan` (stamp only when the local file has the object's size and ETag, `lib/s3_etag.py`, and agrees with
the sha256 in the `.md`/`.mus`), `stamp_apply` (in-place `copy_object` with `MetadataDirective: REPLACE` and
`CopySourceIfMatch`, managed copy above 5 GB, verified by a HEAD). Primary only, never deletes. Tests:
`tests/test_ant_sync_stamp.py`.

`ant-sync pull` — h5ad only by default (plus `_facet_tests/` results). `.duckdb` is treated as derived
data; rebuild it locally with `make build-stale`.

`--dry-run` is honoured on every path (2.46.1): pull (priority driver, `--only`, `--include-duckdb`, the
`duckdb`/`all` modes), push, evict, plan and the library; no download, upload, delete, mtime change, ant-serve
call or h5adstore `git pull` (`plan` is read-only too: it plans with the priorities of the current checkout). Under `sync_policy.mode: priority` the only
bypass is `--only`; `--include-duckdb` runs the priority driver. The driver (`_run_priority`) lists the whole
bucket once and splits it (`_split_priority_index`): datasets = `.duckdb` + sidecars (`BUNDLE_SUFFIXES`,
owner by longest stem, `_bundle_owner`; sizes count towards the budget; evicted together), always-mirrored
shared files (`_is_priority_global`: root files, `SYNC_PATH_PREFIXES`, `static/`), never `.h5ad`. Small
same-size files newer on S3 are re-pulled (`CHEAP_REPULL_BYTES`). Only an exact stem bundles a sidecar
(`_sidecar_stem`; `foo.sub.de.parquet` without `foo.sub.duckdb` is left alone). On a primary (`is_slave` false) the plan
(`_build_priority_plan(primary=True)`, `_global_plan(primary=True)`) turns every overwrite, mtime re-stamp and eviction
of a sidecar or shared file into KEEP (they may be unpushed work), leaves their bytes out of the budget, and keeps a
dataset with a KEEP sidecar whole in its local version (row status KEEP). A primary also keeps (KEEP, reported, never overwritten) a local `.duckdb` or `.h5ad` that is newer than its S3 copy or a duckdb with `__pending_cols` rows or one it cannot read (`_primary_keep_reason`, GitLab #36), in priority and in the generic pull, and never evicts such a duckdb when it falls below the budget cutoff (it stays in the budget). min_free is
checked against the real free space before every download, `--evict` or not. Downloads run in try/finally so a released duckdb is always restored
and the catalog rescanned, also after a failed download. A generic pull that overwrites a `.duckdb`
releases it first and rescans after. The ant-serve URL is `config.get_api_url` (`ANTHIVE_API_URL` / `api_url`);
a compose-only host such as `http://api:8080` used outside a container is warned about once. `_admin_post` asks
`config.api_call_allowed` first: with `api_url: off` it returns `API_OFF` (no request, no secret), and `_rescan`
says `skipped (api_url is off)`, `skipped (ant-serve not reachable at <url>)` or, for a 401 or 403, a WARNING that
the api refused the internal secret (`_rescan_outcome`). Tests:
`tests/test_ant_sync_dry_run.py` (recording fake S3 that allows only list/HEAD).

Artefacts (2.47.0): `push` never touches `<Group>/static/artefacts/`; `pull` runs `lib/artefact_sync.py` after
the normal pull (`_pull_artefacts`): inline files and previews of live versions, `--artefacts PATTERN` for the
large files of selected artefacts, purged versions deleted locally, every download verified against its sha256;
head records and manifests come with the h5adstore `git pull`, never from ant-sync. `--no-artefacts` skips it,
so does a FILTER without `--artefacts`. Tests: `tests/test_artefact_sync.py`.

2.46.5: only catalogued datasets are pulled on every path (`_catalogue`: `catalog_dataset_mds` stems, no
`.inactive`, no `_` folder; `_dataset_stem` maps h5ad/duckdb/sidecars to their stem, `_is_shared_file` exempts root
files, `SYNC_PATH_PREFIXES` and `static/`); the rest is printed by `_print_uncatalogued` ("on S3 but not catalogued
(retired?)") and never pulled or deleted. The priority driver honours the positional glob (`_run_priority` plans the
budget over all catalogued datasets, then acts only on rows whose duckdb or a sidecar matches, and on matching shared
files). Same size is checked by content before a download: `_file_status` returns (status, reason) and, for files up
to `CHEAP_REPULL_BYTES`, decides by the listing ETag (`_same_content`: `x-amz-meta-sha256` first, single-part MD5,
multipart for common part sizes; an unknown multipart part size cannot disprove identity); the generic slave path
accepts a local mtime equal to S3 LastModified or the original-mtime, else `_same_content`, and stamps LastModified
after each download. Every overwrite is listed with its reason. Tests: `tests/test_ant_sync_catalogue.py`.

`ant-sync library` runs the two-way paper library sync, also run by push and pull
unless `--no-library`: records via `git pull --rebase` (+ push with
`library_git_push`, never forced), PDFs against S3 through the manifest
state table in `lib/library_sync.py` (`plan_pdf_sync`, conflict copies,
deletes only with `--propagate-deletes`, `--prefer local|remote`,
`--dry-run`), then `ant lib-index --add` and the index publisher rule
(`library_index_publisher`). `library_index_pull: false` stops the download of the shared index; a library folder without its own `.git` never gets a git command (`git_sync` skips it). Read-only (slave) sites only download. Steps 1 and 2 hold the library lock the API upload holds
(`library_sync.sync_lock`, same flock as `library_upload.library_lock`; `publish-library` sets
`ANTHIVE_LIBRARY_LOCK_HELD=1` for its child). The manifest records its S3 location (`remote`); one
for another bucket/prefix is ignored. `--propagate-deletes` refuses more than 5 deletes that are also
more than 10% of the known PDFs unless `--force-deletes`. Tests:
`tests/test_library_upload.py` (fake S3), `tests/test_library_sync_guard.py`.

One bucket (2.55.0): every key is `<s3.prefix><rel>` through `_s3_key` / `_rel_from_s3_key`, one listing of the prefix (`_listed`), and a listing keeps only keys in the store's namespace (`_in_store_namespace`: root files, `SYNC_PATH_PREFIXES`, or a first folder the local store has); the rest is named in one "Left alone" line (`_print_foreign`). `pull` skips datasets with a `source:` block in every mode (`_copied_stems`, one `SKIP` line each with `storage.COPY_ADVICE`). `pull --placed-marker FILE` writes FILE when a rescan was wanted and ant-serve did not answer 200 (`_rescan`, `_RESCAN`; never in a dry run, never removed by ant-sync), for the keyless cron job that restarts the api. push checks every key with `s3_gate.check_write` and prints `[REFUSED]` for a refused one. Every S3 delete goes through `lib/s3_gate.py`. `ant-stack` reads a deprecated `storage:` block with one rw bucket as the site's bucket (`storage_settings`, advice `storage_block_deprecated` from `storage_block_advice`) and refuses anything more with one `storage_multi_bucket_removed` problem per entry (`SiteProblems`, exit 2). `check` checks the marker (`bucket_marker_*`, `MARKER_PROBE_CLIENT` for tests) and the key files (`bucket_key_missing`). Tests: `tests/test_bucket_prefix.py`, `tests/test_storage.py`, `tests/test_one_bucket_migration.py`.

S3 credentials come from `anthive.yaml`:
```yaml
s3:
  endpoint: null            # null = AWS S3; else MinIO/R2/etc URL
  region: us-east-1
  bucket: anthive
  access_key_id: ...
  secret_access_key: ...
```

## Dev helpers (`dev-jupyter`)

Convenience script for developing the JupyterLite notebooks. Not part
of the production runtime path — for that, use `ant-supervisor`.

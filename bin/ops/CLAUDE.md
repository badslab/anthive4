# bin/ops/ — operations, sync, and infra utilities

Process supervision, S3 sync, build helpers, and developer wrappers.

| Tool | Role |
| --- | --- |
| `ant-stack` | **The deployment tool.** Renders `site.yaml` into a docker compose stack under `<state_dir>/stack/` and drives it (`init`, `check`, `render`, `up`, `down`, `logs`, `ps`, `pull`, `build`, `passwd`, `ingest -- ...`, `publish-library`). Renders three configs (`anthive.yaml` for web+mcp, `anthive-api.yaml`, `anthive-ingest.yaml`) so S3 keys only reach ingest unless `s3.api_access` says otherwise; api/mcp see only their own secret files. Tests: `tests/test_deploy_config.py`, `tests/test_ant_stack_hardening.py`. See `doc/DEPLOY_CONTAINERS.md`. 2.44.0: `data.extra_mounts` (read-only same-path binds into api/web/mcp/ingest for symlinked stores; `_check_extra_mounts`, `_check_symlinks`), `library.index_pull` (rendered as `library_index_pull`, off without S3), `_check_uv`. Tests: `tests/test_library_site_modes.py`. 2.45.1: api/web/mcp get `ANTHIVE_CONFIG_SHA` (sha256 of their mounted config + secret files, `config_digest`, `CONFIG_HASHED_SERVICES`) so `up` recreates them when only the rendered config changed; `restart` takes several services; `check` always prints the internal dataset count (`internal_access_summary`) and the published host address; renders `log_stderr_level: info` (ant-serve INFO to stderr, default stays warning for the dev supervisor). Tests at the end of `tests/test_ant_stack_hardening.py`. 2.46.1: every render goes to `stack/staging/` (`staging_dir`, `staged_changes`, `promote`); only `init`, `render`, `up`, `passwd` apply it (`render(apply=True)`), `pull`/`check`/`ingest`/`logs`/`restart`/`publish-library` only stage, so old containers never read a new release's config; the staged compose digest is computed over the staged files (`config_digest(read_from=...)`). Renders are validated with `ANTHIVE_CONFIG_STRICT=1`; host tools are strict anyway, only ant-serve, ant-browse and ant-mcp call `config.set_unknown_keys_lenient()`, and `config.CRITICAL_KEYS` are strict everywhere. `up` stages, runs `check`, and promotes only when nothing blocks; `passwd` promotes only `caddy/auth.caddy`; render/promote hold an flock on `stack/.lock` and write temp + rename (`_atomic_write`). The watcher config is rendered only with deposits on (the live copy is removed by promote, not by a stage-only render). Caddy snippets are 0644 (`CADDY_FILE_MODE`: Caddy's root may be a remapped uid; `stack/` 0700 keeps them private), `_check_caddy_readable` warns otherwise; `up` holds the stack lock from stage to promote. Fourth config role `watcher` (`anthive-watcher.yaml`: host paths, real state_dir, full S3 keys, `api_url` = Caddy's tools listener `127.0.0.1:<ports.tools>`, `PORT_TOOLS` 8079, `render_caddy_tools`, imported through `ANTHIVE_HTTP_REDIRECT_SNIPPET`: identity headers dropped, `X-Anthive-Internal` required), `ant-stack watch` (`watcher_env`, `watcher_command`, printed by `check`). `check` counts datasets with `lib/h5adstore.catalog_dataset_mds` (the catalog scan's walker). `publish-library --s3-host-config PATH` runs `ant-sync library --no-git` on the host. Tests at the end of `tests/test_ant_stack_hardening.py`. 2.46.2: `load_site` keeps `site_key_findings(user, example)` in `_key_problems` / `_key_warnings` (unknown keys: PROBLEM in `STRICT_SECTIONS`, WARNING elsewhere, `EXTRA_SITE_KEYS` / `FREE_FORM` for keys the example only comments); `_validate_rendered_config` reports a ConfigError as one line and `check` prints render errors as PROBLEM; `watch` prints its command; container configs carry `mcp.mcp_url`. Tests: `tests/test_scratch_site_2462.py`. 2.46.5: `ui:` block (`facets`, `caveats`, `api`, `mcp`, booleans, strict section, `UI_SWITCHES`, `ui_settings`) rendered into every role as `ui`; `mcp_enabled(site)` = `services.mcp` and `ui.mcp` drives the mcp profile, `mcp.enabled`, the plan and `up`'s cleanup; `render_caddy_mcp` writes `stack/caddy/mcp.caddy` from `config/caddy-mcp.on|off` (the off snippet answers a JSON 404 on `/mcp`; rendered from the checkout so it does not depend on the image's Caddy config) and the caddy service gets `ANTHIVE_MCP_SNIPPET` pointing at it; `_check_ui` prints the parts that are off and warns about caveats. ant-supervisor skips `mcp` and sets the off snippet when `ui.mcp` is false. Tests: `tests/test_ant_stack_ui.py`. 2.47.0: site.yaml `artefacts:` block (`ARTEFACT_SITE_KEYS`, validated) rendered as `artefacts_*` to every role; `_watcher_enabled` (dataset deposits or artefacts) decides the watcher config, the tools listener and the presigning pair; the read-only pair `secrets/s3_artefacts_read_*` becomes the api's `artefacts_s3`; `_check_artefacts` (half pair, s3 off, how files are served, the Caddy `Location` log filter, the h5adstore `.gitignore`). Tests: `tests/test_ant_stack_artefacts.py`. 2.47.2: `_can_presign` (s3.enabled or a `datasets.central_watcher` site) decides `_deposit_enabled` / `_artefacts_enabled`, so a central site presigns with only the `s3_ingest_*` pair (`_central_s3_block`) and `s3.enabled` can stay false (`_check_s3` then asks for no read-write pair; `_check_artefacts` checks the ingest pair on a central site; `_artefacts_read_block` also works there when `s3.bucket` and the read pair exist); `image_space_warning` (`check` for missing images, `pull` for all; docker root from `docker_root_dir`, warning only) and `old_image_tags` (`pull` prints the `docker rmi` command, removes nothing). Tests: `tests/test_ant_stack_2472.py`, `tests/test_artefact_central_watcher.py`. 2.49.0: `check` problems may be `Problem` (a str with `id` and `scope`); `up`/`init` drop only scope `ingest_image` (`blocking_for_up`), never by text (GitLab #35). Since the next release every problem `check` returns (also `site_key_findings` and `user_admin_rule_findings`) is a `Problem` with a required id matching `PROBLEM_ID_RE` (GitLab #93); a test parses the source and fails on a plain `problems.append(...)`. Tests: `tests/test_ant_stack_problem_scope.py`. User admin (doc/DESIGN_user_admin.md): `auth.user_admin` (`USER_ADMIN_MODES`, default two_factor, YAML false = off), `user_admin_enabled(site)` = authelia and not off. Then `ensure_secrets` makes `secrets/accounts_secret` (api + accounts only) and `secrets/proxy_secret` (`PROXY_SECRET_FILE`: bound read-only into the api, handed to Caddy as `ANTHIVE_PROXY_SECRET` through `stack/.env`, which is then 0600 (`_env_file_mode`, listed in `secret_files`) because Caddy runs with capabilities dropped and cannot read the site uid's 0600 file; no other service gets it, and Caddy sends it only to the api: its browse proxies read `ANTHIVE_BROWSE_PROXY_SECRET`, which ant-stack never sets (it renders no `local_tools_trusted`), so web gets `unset`; the users routes need Caddy's voucher on every site), compose gets the `accounts` service (profile `accounts`, so an off site never starts it; serve config, the secret, `authelia/users/` and `accounts/` read-write, network `accounts` with `internal: true` shared with the api only), api and serve configs get `accounts_url`, serve gets `authelia_users_file`, every role of an authelia site gets `auth.user_admin` and `auth.reset_by_mail` (smtp set), and `render_authelia` adds the `two_factor` rule for `USER_ADMIN_RESOURCES` on `_hostnames(site)` (two_factor only) and `totp.issuer`. Basic, trusted-proxy and none render exactly as before. The users file lives in `authelia/users/` (`authelia_users_path`); `promote` (init, render, up) runs `migrate_authelia_users_file` first: under the stack lock and both users-file locks it renames the old `authelia/users_database.yml` and leaves a relative link, so an Authelia still on the old config reads the same file until `up` recreates it; two real files are a SiteError. `passwd` before the move writes the old file (`_authelia_users_file`). `check` (`_check_user_admin`, authelia only): pending move (scope `users_file_move`, in `NON_BLOCKING_FOR_UP`), two files, missing or unreadable accounts secret or proxy secret, a staged or live `configuration.yml` without the rule (`user_admin_rule_findings`), and where enrolment codes go without SMTP. Tests: `tests/test_ant_stack_user_admin.py`. 2.50.1: `render` chmods `stack/caddy` and `stack/staging/caddy` to `CADDY_DIR_MODE` (0755; a 0700 folder under umask 077 crash-looped Caddy); `up` ends with `caddy_crash_reason` (state and restart count sampled `CADDY_SETTLE_SECONDS` apart; a docker error never blocks) unless `--no-wait`. Tests: `tests/test_ant_stack_caddy_up.py`. Next release: `_write_secret` and `_atomic_write` go through `lib/durable_io` (unique temp name, fsync of file and folder, mode set explicitly; GitLab #85). Tests: `tests/test_ant_stack_durable_writes.py`. `load_site` refuses uid 0 or gid 0 (`refuse_root`, `runs_as_root`, GitLab #39) for every command; only `build` and `config-path` pass `allow_root=True`; check's `run_as_root` problem stays for a site loaded that way. Tests: `tests/test_compose_hardening.py`. `ensure_secrets` never prints the initial passwords (GitLab #78); `prune_initial_passwords` (called by `check` and `passwd`) drops a line of `secrets/initial-passwords.txt` once its password no longer works (Authelia's users file holds another hash than the seed in `secrets/users.yaml`, or the seed no longer verifies it after `passwd`; an account not yet in the users file keeps its line) and deletes the file when none is left. Tests: `tests/test_secret_handling.py`. |
| `ant-adduser`, `ant-edituser`, `ant-listusers` | the command-line account tools for Authelia's users file, thin parsers over `lib/authelia_users.py` (lock, re-check, audit line with source `cli`, reserved logins, e-mail rules, bcrypt in-process; no Authelia binary). File: `-f`, else `authelia_users_file` in the config (env `ANTHIVE_AUTHELIA_USERS_FILE`), else the legacy repo file with a note; container sites use `-f <state_dir>/authelia/users/users_database.yml`. `ant-edituser --disable/--enable`. Tests: `tests/test_account_tools.py` |
| `ant-cron-run` | POSIX sh wrapper for cron/systemd: adds `~/.local/bin` etc. to PATH, exits 127 with a clear message when uv is missing, then execs the command. Test: `tests/test_library_site_modes.py`. |
| `ant-supervisor` | Runs the full stack as host processes (dev boxes, the `all` single-container mode) (api+web+mcp+caddy+authelia, plus `accounts` = `bin/api/ant-accounts` when `accounts_url` and `authelia_users_file` are both set and the page is on: `accounts_service_args`), multiplexes their stdout/stderr with colored labels, auto-restarts crashed children. With `--caddy` it always hands Caddy `ANTHIVE_PROXY_SECRET` (`caddy_proxy_secret_env`, `config.get_proxy_secret`), whatever `local_tools_trusted` says, so the users page on a dev box gets the voucher ant-serve checks; Caddy sends it to ant-serve only (`anthive_api_upstream`). `ANTHIVE_BROWSE_PROXY_SECRET` (same value, read by `anthive_browse_upstream` on the ant-browse proxies) is set only with `local_tools_trusted: false`, where ant-browse checks the voucher (GitLab #97); elsewhere ant-browse gets `unset`. `restart <name>` / `status` / `stop` subcommands. |
| `ant-sync` | Push/pull `.h5ad` and `.duckdb` files to/from S3 (boto3, mtime-aware, `_`-folder-aware). Never touches `.md` files. Also runs the two-way paper library sync (`ant sync library`: records via git, PDFs via S3, literature index) via `lib/library_sync.py`; `--no-library` / `--library-only`. |
| `ant_s3` | Lower-level S3 toolkit (credentials, list, status). Mostly invoked via `ant-sync`. |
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
a compose-only host such as `http://api:8080` used outside a container is warned about once. Tests:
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

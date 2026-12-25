# Anthive4 architecture

How the parts fit together. The root `CLAUDE.md` is the short version; the
nested `CLAUDE.md` files hold the rules of each part.

## Data flow

```
.h5ad  --ant-convert-->  .duckdb  --ant-serve-->  REST API  -->  web UI / MCP / notebooks / vark, pyvark
```

- `.h5ad` (raw and log-normalised expression) is the long-term source of
  truth. `bin/ingest/ant-convert` builds the served `.duckdb` and its parquet
  sidecars (`doc/DATABASE_SCHEMA.md`, `doc/CONVERT_PROCESS.md`).
- Annotators (`bin/annot/`) write obs columns into the `.duckdb` first and
  record them in `__pending_cols`; they reach the `.h5ad` later
  (`doc/DESIGN_annotation_updates.md`).
- New datasets and artefacts arrive as deposits through S3 and the ingest
  watcher (`doc/DESIGN_dataset_ingestion.md`, `doc/DESIGN_artefacts.md`).
- The stores are separate git repos: `data/h5adstore/` (`.md` and
  `.h5ad.mus` tracked, `.h5ad` and `.duckdb` on S3 through `bin/ops/ant-sync`)
  and `data/genesetstore/`.

## Services

| Service | Source | Port (dev) | Compose service |
| --- | --- | --- | --- |
| REST API | `bin/api/ant-serve` (FastAPI, DuckDB) | 8080 | `api` |
| Web UI | `web/ant-browse` + `web/browser.py` (FastAPI, Jinja2) | 8081 | `web` |
| MCP server | `bin/api/ant-mcp` (mcp SDK 2.x MCPServer, calls the REST API only) | 8090 | `mcp` |
| Reverse proxy | `config/Caddyfile` | 8501 | `caddy` |
| JupyterLite | built from `frontend/jupyter/` (`make build-jupyter`) | served by Caddy | `static` copies it into a volume |
| Login (optional) | Authelia | | `authelia` |
| Ingest | `bin/ingest/`, `lib/ingest_*` | | `ingest` |

Caddy is the single source of path routing: `/api/*` to the REST API,
`/mcp*` to the MCP server, `/browse/*` and `/` to the web UI, and the
notebooks as static files. Sites run as one
docker compose stack driven by `bin/ops/ant-stack` and `site.yaml`
(`doc/DEPLOY_CONTAINERS.md`). On a development host `make serve-debug`
starts the same processes under `bin/ops/ant-supervisor`.

## Shared code

Every `bin/<domain>/ant-*` tool, `web/ant-browse` and the servers import
`lib/` through a `sys.path` shim; there is no package boundary
(`lib/CLAUDE.md`). Each script carries its own PEP-723 dependencies; the
images run all of them in one venv built from `docker/requirements-app.lock`
(`doc/DOCKER.md`).

## Clients

- vark (Go command line client) and pyvark (Python, `codeberg.org/mfiers/pyvark`,
  vendored into JupyterLite as `vark/`) live in their own repos.
- The MCP server exposes the API as tools for AI clients
  (`doc/MCP_CLIENTS.md`, `doc/MCP_LINKS.md`).

## Further reading

- `doc/REST_API_SPEC.md`, `doc/API_CHANGELOG.md`: the API and its history
- `doc/WEB_INTERFACE.md`: the web UI
- `doc/CONFIG.md`: `anthive.yaml`
- `doc/RELEASING.md`: tests, CI and releases

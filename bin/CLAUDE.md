# bin/ — CLI tools, organised by domain

Each script lives in a domain subfolder so a `cd` into any one of them
gives a Claude Code session a clean, narrow scope. Each subfolder has
its own `CLAUDE.md` with the bits that matter for that domain.

| Folder | What it owns | Detail |
| --- | --- | --- |
| `api/` | the running data + protocol servers (`ant-serve`, `ant-mcp`) | `bin/api/CLAUDE.md` |
| `ingest/` | h5ad → duckdb conversion + validation pipeline | `bin/ingest/CLAUDE.md` |
| `annot/` | scoring + obs-annotation tools | `bin/annot/CLAUDE.md` |
| `meta/` | catalog metadata (`.md` / `.mus`), validators, genesets, CellxGene import | `bin/meta/CLAUDE.md` |
| `ops/` | supervisor, S3 sync, dev helpers | `bin/ops/CLAUDE.md` |
| `ant` | dispatcher — walks every subfolder to find an `ant-<cmd>` script. Path stays `bin/ant`. |

The **web UI** lives outside `bin/` now: see `web/` at the repo root. It
is launched via `web/ant-browse` (NOT `ant browse`), supervised by
`bin/ops/ant-supervisor`, and proxied by Caddy/nginx.

## Shared conventions

- **uv-script shebangs**: every `ant-*` is `#!/usr/bin/env -S uv run --quiet --script`
  with PEP-723 deps in the header. Editing deps = editing that header,
  not a shared `pyproject.toml`. No shared venv.
- **Packages that write stored files are capped**: `"duckdb>=1.3,<1.6"` (duckdb 2.0 writes files 1.5 cannot
  read), `"anndata>=...,<0.13"` (h5ad encodings change between 0.x minors), `pandas<3.0` (default string dtype)
  and `h5py<4` (HDF5 2.x) in every header, numpy `<2.5` like the lock override, matching the image lock. Every
  header range must contain the version `docker/requirements-app.lock` pins (the starCAT tools, left out of
  the image, are exempt: scikit-learn==1.3.2 keeps them on numpy<2). `tests/test_dependency_caps.py` enforces
  this and `tests/test_h5ad_round_trip.py` reads and writes an h5ad across the test and the pinned versions;
  raise a cap only together with the lock (`docker/gen-lock`) and every host's script environments.
- **`sys.path` shim**: scripts add `lib/` to `sys.path` via
  `script_dir.parent.parent / 'lib'` (two levels up from `bin/<domain>/`).
- **Store walk**: list datasets with `h5adstore.iter_catalog_entries` (the datasets ant-serve serves;
  `include_inactive=True` only where a tool edits or names inactive ones on purpose), never
  `iter_h5adstore`, which also walked `_` folders and `static/` documents (GitLab #90;
  `tests/test_catalog_walk_callers.py` lists the callers that keep inactive datasets).
- **Coordination with ant-serve**: anything that writes a duckdb (ingest +
  annot) goes through `lib/anthive_db.AnnotationWriter`, which POSTs
  `/admin/release/{db_id}` to ant-serve before opening r/w and
  `/admin/restore/{db_id}` after.
- **`__pending_cols`** is the audit trail for incremental obs writes. See
  `bin/ingest/CLAUDE.md` for the full state machine.

## Tests

`make test` (= `PYTHONPATH=lib python -m pytest tests/`, newest versions inside the caps) or
`make test-ci` (the image's lock on Python 3.11, what GitLab CI runs; `doc/RELEASING.md`). The annotation-update
suite needs duckdb/pandas/h5py:
```
uv run --with pytest --with "duckdb>=1.3,<1.6" --with pandas --with numpy --with h5py \
    --no-project python -m pytest tests/test_annotation_writer.py
```

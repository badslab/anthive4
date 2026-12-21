# Deploy an anthive site

This is the one supported way to run anthive: a docker compose stack,
described by one file (`site.yaml`) and driven by one tool
(`bin/ops/ant-stack`). Follow the steps in order.

Every command below was run end to end on a fresh checkout for release 2.54.1.

Plan about an hour, plus the time it takes to download the data.

**What you end up with:** a web site at an address you choose, with a login
page, the dataset browser, the REST API that vark and pyvark use, and personal
MCP links for AI clients. The data stays on the server's disk; the software
comes as two published images.

---

## 1. Before you start

Tick every box. Most failed installs skip one of these.

**The server**

- [ ] Linux on x86_64 (amd64). The images are not built for ARM.
- [ ] Docker Engine with the compose plugin. `docker compose version` must
      print v2 or newer. Install guide: https://docs.docker.com/engine/install/
- [ ] Your user may run docker without sudo: `docker ps` works. If not:
      `sudo usermod -aG docker $USER`, then log out and back in.
- [ ] `git` is installed.
- [ ] `uv` is installed (`ant-stack` runs with it):
      `curl -LsSf https://astral.sh/uv/install.sh | sh`, then open a new shell
      and check `uv --version`.
- [ ] Enough memory, CPU and disk; see "Hardware" below.
- [ ] A free port for the web site (the example uses 8443), open in the
      firewall; see "Network" below.

**An address users will type**

- [ ] A host name that has a dot in it (`anthive.mylab.org`) or an IP
      address (`10.33.1.20`). **Plain `localhost` does not work** with the
      login portal; `ant-stack check` refuses it. For a trial on your own
      machine use `https://127.0.0.1:8443`.

**Access you need to ask for** (ask the anthive maintainers)

- [ ] Read access to the catalogue repo `h5adstore`
      (`gitlab.kuleuven.be/bdslab/anthive/h5adstore` or `github.com/badslab/h5adstore`).
      It holds the dataset descriptions (`.md`, `.h5ad.mus`), not the data.
- [ ] Read access to the gene-set repo
      (`gitlab.kuleuven.be/bdslab/genesetdbs/anthive-genesetdb`). Optional:
      without it the gene-set pages are empty.
- [ ] Read access to the paper library repo
      (`gitlab.kuleuven.be/bdslab/anthive/library_store`, private; it holds
      the paper records, the PDFs come from S3). Optional: without it the
      site has no papers, literature search or paper context for AI clients.
- [ ] S3 keys for the data bucket (an access key id and a secret). Without
      them you can still run a site, but only with data you convert yourself.
- [ ] For the three repos above: an SSH key of this server's user on your
      `gitlab.kuleuven.be` account (Preferences > SSH Keys; check with
      `ssh -T git@gitlab.kuleuven.be`), because step 3 clones over SSH. Without
      one, clone over HTTPS with a personal or project access token
      (`read_repository`) instead; step 3 shows both.

The software itself needs no access: the code and the images are public.

### Where the data comes from

There is no public download of the Anthive data. Everything a site serves
comes from the lab that maintains Anthive:

- the dataset descriptions (`h5adstore`), the gene sets (`anthive-genesetdb`)
  and the paper records (`library_store`) are private git repositories on
  `gitlab.kuleuven.be`;
- the data files (`.h5ad`, `.duckdb`, parquet) and the paper PDFs are in a
  private S3 bucket, reachable only with keys the maintainers hand out.

Ask the Anthive maintainers for access through the GitLab project
(https://gitlab.kuleuven.be/bdslab/anthive/anthive4, open an issue). Say
which collections you need; you get GitLab access to the repositories and
an S3 key pair, plus the endpoint, region and bucket name for step 4.

Datasets marked `access: public` are only public in the sense that a site
may show them to visitors who are not signed in (see "Internal datasets");
their files still come through the maintainers. `ant sync` has no
"public only" mode and always needs S3 keys.

**Without access.** You can install and start everything. From 2.46.0 the site
also comes up with a completely empty store (`/api/health` answers
`databases: 0, note: "empty catalog"`); release 2.45.1 did not: its api
reported itself unhealthy without any dataset, and `ant-stack up` stopped
with `container ...-api-1 is unhealthy` before the web site started. To try
the software with some data, put at least one dataset of your own in the store (an `.h5ad` with log-normalised `X` plus
its `.md` and the collection's `index.md`, converted with `ant convert`; see
"Convert your own .h5ad" under "Everyday tasks" for minimal examples of both
files, and `doc/DATASET_INGESTION.md`). Make the store a git repository (`git -C /srv/anthive/h5adstore init`; `ant storage stamp`,
`ant storage move` and `ant share copy` commit their edits there, `--no-commit` leaves the commit to you).
Keep `genesetstore`, `library` and
`library_index` at `null` and `s3.enabled: false`. The site then shows the
login page and your dataset, with empty gene set and paper pages.

### Hardware

Guidance, not measured limits. The numbers come from the settings and the
current catalogue; your load decides the rest.

| | Trial (one or two collections) | Full catalogue |
| --- | --- | --- |
| CPU | 4 cores | 16 cores or more |
| RAM | 16 GB | 64 GB or more |
| Disk for data | 20 to 50 GB | about 2 TB |
| Disk for images and scratch | 20 GB | 100 GB or more |

Where the numbers come from:

- **Memory.** Each dataset that is in use gets its own DuckDB instance.
  `resources.server_memory_limit: auto` lets one instance use up to 25% of
  the machine's RAM, capped at 16 GB, and up to `max_open_databases` (48)
  instances stay open. The cap is a ceiling, not a reservation: a few
  people browsing use far less. On top of that the facet caches of the api
  take above 1 GB each for signed-in and for anonymous visitors on a full
  store (see "Cache warm-up after a start"). On a small machine set
  `server_memory_limit` to a fixed value (for example `4GB`) and lower
  `max_open_databases` in `site.yaml` under `resources:`. User SQL
  (`/query/sql`, analytics) runs in separate worker processes in the api
  container: at most 4 at once (2 per user or anonymous address, 8 more
  waiting a few seconds for a slot), each with DuckDB's 2 GB
  memory limit, at most 6 GB of address space and 2 GB of spill under the
  tmp dir, plus one idle spare (about 150 MB). Analytics session files take
  at most 5 GB of the tmp dir. Environment variables of the api service
  tune them: `ANTHIVE_QUERY_CONCURRENCY`, `ANTHIVE_QUERY_PER_CALLER`,
  `ANTHIVE_QUERY_MEMORY_BUDGET_MB`, `ANTHIVE_QUERY_MAX_RESULT_MB`,
  `ANTHIVE_QUERY_MAX_BODY_MB`, `ANTHIVE_QUERY_SPARE_WORKERS`,
  `ANTHIVE_QUERY_MAX_WAITERS`, `ANTHIVE_ANALYTICS_TMP_BUDGET_MB`. Behind
  a proxy other than the bundled Caddy, the proxy must append the client
  address to `X-Forwarded-For`: anonymous callers are counted by its last
  entry.
- **CPU.** `resources.server_threads: 8` DuckDB threads per open dataset;
  plots and facet tests are CPU-bound. More cores mostly help with several
  users at once.
- **Data disk.** Per dataset, the files the server reads (`.duckdb` plus
  parquet) are typically 0.3 GB, 90% are under 5 GB and the largest is
  about 130 GB. The raw `.h5ad` that `ant sync pull` also brings is
  typically 0.7 GB, at most about 150 GB. The whole catalogue is about
  0.8 TB to serve plus 1.1 TB of `.h5ad`. Use local SSD: dataset pages read
  many small pieces of these files.
- **Images and scratch.** The images take about 6.5 GB (app 1.7 GB, ingest
  4.5 GB, Caddy and Authelia small), under `/var/lib/docker` by default.
  DuckDB spills large queries and `ant convert` stages its work on the
  scratch disk (`scratch_dir`, by default a docker volume, also under
  `/var/lib/docker`); a conversion needs room for about the size of the
  `.h5ad` it converts. The api's facet cache there takes about 1.5 GB per
  kind of visitor on a full store (see "Cache warm-up after a start"). `state_dir` stays small (users, links, caches).

### Network

**Ports to open** in the server's firewall and in any network firewall in
front of it, for the people who will use the site:

| `tls.mode` | Open | Why |
| --- | --- | --- |
| `internal` (default) | `ports.https` (8443 in the example), TCP | the only published port |
| `acme` | 80 and 443, TCP, from the internet | Let's Encrypt checks the name on port 80; users come in on 443 |
| `off` | nothing extra | the reverse proxy in front reaches `ports.http` on 127.0.0.1 |

`ports.bind` (default `0.0.0.0`) is the host address the port listens on.
Docker publishes ports through its own firewall rules, which **bypass ufw
and firewalld**: a port that docker publishes is reachable even when ufw
says it is closed. To keep the site inside a network, set `ports.bind` to
an internal address of the server, or filter in the `DOCKER-USER` iptables
chain, or rely on a firewall outside the server.

**Outgoing connections** the server needs: `registry.gitlab.kuleuven.be`
and Docker Hub (images, step 5), `gitlab.kuleuven.be` on port 22 (SSH) or
443 (HTTPS) for the repositories, the S3 endpoint on 443, and for
`tls.mode: acme` Let's Encrypt.

**The name.** Pick the name users will type and point it at the server:
an `A` record (IPv4, and `AAAA` for IPv6) in your DNS. For `tls.mode: acme`
the name must be in public DNS and reach this server from the internet. For
an intranet site an internal DNS name is fine; an IP address also works,
but then everyone types the number. Extra names or addresses go in
`site.hostnames`. `site.public_url` must use exactly the name and port
people type, or the login fails.

**AI clients.** Terminal agents on a user's computer (Claude Code, Codex,
Gemini CLI) reach the MCP link from that computer, so a site inside a
network works for them. Web-based clients that add MCP connectors in their
own cloud (for example claude.ai connectors) call the link from the
provider's servers, which only works when the site is reachable from the
internet.

---

## 2. Get the code

Pick a base folder; this guide uses `/srv/anthive`.

```sh
sudo mkdir -p /srv/anthive && sudo chown $USER /srv/anthive
cd /srv/anthive
git clone https://gitlab.kuleuven.be/bdslab/anthive/anthive4.git
cd anthive4
git checkout v2.54.1
```

Always check out a release tag, and use the same number as the image tag in
step 4. The checkout only provides `ant-stack` and its templates; the
programs themselves run from the images.

---

## 3. Get the catalogue, gene sets and paper library

This step needs the access from step 1. Without it, make an empty folder
instead (`mkdir -p /srv/anthive/h5adstore && git -C /srv/anthive/h5adstore init`; `ant storage stamp`, `ant storage move` and `ant share copy` commit their edits there) and skip the clones. Since
2.46.0 the site starts with an empty store; `check` then says "no datasets
yet". Add a dataset of your own later ("Without access" in step 1).

```sh
cd /srv/anthive
git clone git@gitlab.kuleuven.be:bdslab/anthive/h5adstore.git
git clone git@gitlab.kuleuven.be:bdslab/genesetdbs/anthive-genesetdb.git genesetstore
git clone git@gitlab.kuleuven.be:bdslab/anthive/library_store.git library          # optional, see step 1
mkdir -p library_index                                                            # only with the library
```

These SSH clones need the SSH key from step 1 (`ssh -T git@gitlab.kuleuven.be`
greets you by name when it works). Without a key, use HTTPS with an access
token; git asks for a user name (your GitLab user name) and a password (the token):

```sh
git clone https://gitlab.kuleuven.be/bdslab/anthive/h5adstore.git
git clone https://gitlab.kuleuven.be/bdslab/genesetdbs/anthive-genesetdb.git genesetstore
git clone https://gitlab.kuleuven.be/bdslab/anthive/library_store.git library    # optional
```

`h5adstore/` now contains one folder per collection with small text files.
`library/papers/` holds one `.md` record per paper (`doc/LIBRARY.md`).
The actual data (`.h5ad`, `.duckdb`, parquet), the paper PDFs and the
precomputed literature index are downloaded in step 5.

The library repository (`bdslab/anthive/library_store`) is private: ask the
maintainers for read access. It holds only the paper records (`.md`); the
PDFs come from S3 in step 5. Without access, skip the library clone and the
`mkdir library_index`, and keep `library: null` and `library_index: null` in
`site.yaml` in step 4: the site runs without papers.

---

## 4. Configure the site

```sh
cd /srv/anthive/anthive4
bin/ops/ant-stack init
```

The first `init` only writes `site.yaml` (a copy of `site.example.yaml`).
Open it and change these lines. Everything else can stay as it is.

```yaml
site:
  name: mylab-anthive                         # letters, digits, dashes
  public_url: https://anthive.mylab.org:8443  # what users type (see step 1)

data:
  h5adstore: /srv/anthive/h5adstore           # absolute paths
  genesetstore: /srv/anthive/genesetstore     # or null if you have no access
  library: /srv/anthive/library               # the paper library checkout, or null
  library_index: /srv/anthive/library_index   # literature index (filled in step 5), or null

state_dir: /srv/anthive/state                 # secrets, users, caches: back this up

auth:
  mode: authelia                              # login page; see "Login modes" below
  admins: [admin]
  users:
    - name: admin
      displayname: Administrator
      email: you@mylab.org
      groups: [admins]
    - name: jdoe                              # one entry per person
      displayname: Jane Doe
      email: jane@mylab.org
      groups: []

ports:
  https: 8443                                 # the port in public_url

images:
  registry: registry.gitlab.kuleuven.be/bdslab/anthive/anthive4
  tag: 2.54.1                                 # same number as the git tag (step 2)

s3:                                           # skip if you have no S3 keys
  enabled: true
  endpoint: s3.example.org                    # host name only, no https://
  region: example-region
  bucket: example-bucket
```

The S3 values above are placeholders. The real endpoint, region and bucket
of the lab's data come from the maintainers together with the keys (see
"Where the data comes from").

`images.tag` must be the release you checked out in step 2 (`git describe
--tags` prints it). `site.example.yaml` carries the number of its own release,
so a fresh `site.yaml` starts right; when you upgrade, change it by hand.

**Caddy and Authelia images.** `images.caddy` and `images.authelia` default to
a version pinned by digest (`caddy:2.11.7-alpine@sha256:24ec7b05bc532c7bb57f727030c5056e257ff7138b4b50460306819ff79362bd`). A bare tag such as `caddy:2.11-alpine`
moves: the next `ant-stack pull` would then fetch another build and report the
image as `updated` although you changed nothing. Leave the defaults unless you
mirror the images. To move to a newer Caddy or Authelia yourself:

```sh
docker buildx imagetools inspect caddy:2.11.8-alpine     # prints "Digest: sha256:..."
nano site.yaml      # images: caddy: caddy:2.11.8-alpine@sha256:<that digest>
bin/ops/ant-stack pull && bin/ops/ant-stack up
```

The same works for `authelia/authelia:<version>`. New releases of anthive
update the pinned defaults in `site.example.yaml`; copy them into your
`site.yaml` when you upgrade if you set these keys yourself.

Then run `init` a second time. It creates `state_dir`, all secrets and a
password for every user:

```sh
bin/ops/ant-stack init
```

The passwords are not printed. They are in
`/srv/anthive/state/secrets/initial-passwords.txt`, readable by you only;
read them with `cat` and hand them over. The file holds them in plain text
and the ingest container can read all of the state folder, so it does not
stay: once a person changes their password, the next `ant-stack check` (or
`up`, `init`, `passwd`) removes that line, and it deletes the file when no
line is left. You may also delete it yourself once the passwords are handed
over. `ant-stack check` warns while it is older than a week.

If you enabled S3, put the two keys in these files (one line each, nothing
else) and lock them down:

```sh
nano /srv/anthive/state/secrets/s3_access_key_id
nano /srv/anthive/state/secrets/s3_secret_access_key
chmod 600 /srv/anthive/state/secrets/s3_*
```

These keys only reach the ingest container (`ant-stack ingest`, used for
downloads in step 5) and `ant-stack publish-library`. The running site (api,
web, mcp) gets no S3 keys at all, so it serves only data that is on this
disk. If the site should also read datasets you have not downloaded, hand
out downloads and PDFs that are only on S3, give the api a read-only key
pair of its own:

```yaml
s3:
  api_access: read      # none (default) | read | write
```

```sh
nano /srv/anthive/state/secrets/s3_read_access_key_id
nano /srv/anthive/state/secrets/s3_read_secret_access_key
chmod 600 /srv/anthive/state/secrets/s3_read_*
```

Ask whoever runs the bucket for a key that can only list and read.
`write` hands the api the read-write keys and is only needed for
`library.s3_autopush`, which you can leave off (see "Let people add
papers").

Now let `check` look for mistakes:

```sh
bin/ops/ant-stack check
```

It prints the resolved plan and ends with `OK: ready for ant-stack up`, or it
lists each `PROBLEM` with the fix. Repeat until the only problems left are the
two `image ... not present locally` lines (on a host that never had the images;
step 5's `pull` fixes them). A `WARNING` about datasets without a local
`.duckdb` is expected at this point; step 5 fixes it too. Without access (S3
off) step 5 pulls nothing: `ant convert` builds them (see "Convert your own .h5ad").

`check` also compares the keys of `site.yaml` with `site.example.yaml`. A key it
does not know under `auth`, `tls`, `ports`, `s3`, `services`, `datasets` or
`data` is a `PROBLEM` (a misspelt `auth: mode` would otherwise be ignored and the
default used); anywhere else it is a `WARNING`. Both name the closest known key.

---

## 5. Download the images and the data

```sh
bin/ops/ant-stack pull
```

This fetches the app, ingest, Caddy and Authelia images (about 6.5 GB, of
which the ingest image is 4.5 GB) by the tag in `site.yaml` and ends with a
table of what it pulled and whether each image was new, updated or
unchanged. `--no-ingest` skips the ingest image, which you need for the
downloads below and for `publish-library`.

Download the data through the ingest container. Start with one collection to
see that everything works:

```sh
bin/ops/ant-stack ingest -- ant sync pull --include-duckdb 'Lloyd2024/*'
```

Then pull what you want to serve: more collections by name, or everything:

```sh
bin/ops/ant-stack ingest -- ant sync pull --include-duckdb 'Sierksma2025/*'
bin/ops/ant-stack ingest -- ant sync pull --include-duckdb     # the whole catalogue, ~1.7 TB
```

`--include-duckdb` matters: without it only the raw `.h5ad` files come down
and the site has nothing it can serve quickly.

**A site with `sync_policy.mode: priority`** (set in the `anthive:` block
of `site.yaml`, usually with `role: slave`, `max_local_gb` or
`min_free_space`, for a disk smaller than the catalogue) pulls with plain
`bin/ops/ant-stack ingest -- ant sync pull` (add `--evict` to drop
datasets below the cutoff). It keeps the highest-priority datasets, each
as its `.duckdb` with its layer, DE and score parquets (on a primary, local
sidecars and shared files that differ from S3 are kept, never overwritten), plus the shared
files every site needs (`gene_stats_index.parquet`,
`module_variability.parquet` and the other root indexes, `_facet_tests/`,
the `_*_cache/` folders, `static/`), and never a raw `.h5ad`. There
`--include-duckdb` has no effect (before 2.46.1 it switched the policy
off and pulled every `.h5ad`; do not use it on such a site with an older
release). Try any pull first with `--dry-run`: it lists what would be
downloaded or evicted and changes nothing. Only catalogued datasets come
down: those with a `.md` in your h5adstore checkout, without a `.inactive`
sidecar and not in a `_` folder (since 2.46.5). Objects on S3 without their
`.md` (retired datasets) are listed as "on S3 but not catalogued (retired?)"
with their sizes, never pulled and never deleted from S3. A glob such as
`'Francken2026/*'` limits the run to the datasets and shared files it
matches (the budget is still planned over the whole catalogue). A file
whose S3 ETag shows the same content is never downloaded again, only its
mtime is realigned; a file that does differ is listed with the reason
before it is overwritten. A dataset whose files are not
local is only listed with `s3.api_access: read` (step 4); it is then read
from S3 over the network, which is slow. Running the same pull again only
downloads what changed.

Every `ant sync pull` also brings the paper PDFs (into the library checkout)
and the literature index (`library_chunks.parquet`, about 10 MB). To fetch
only those, for example after the library gained papers:

```sh
bin/ops/ant-stack ingest -- ant sync pull --library-only
```

`--no-library` does the opposite (data only). The library part runs in
both directions (`ant sync library`): new records come from git, new and
changed PDFs go both ways, and nothing is deleted unless you add
`--propagate-deletes` (`doc/LIBRARY.md`).

Where the library lives:

| What | Where | Synced by |
| --- | --- | --- |
| paper records (`.md`) | the library git repo | `git` (pulled and pushed by `ant sync library`) |
| paper PDFs | S3, under `_library/papers/<folder>/` in the same bucket and prefix as the data | `ant sync` (both directions) |
| literature index (`library_chunks.parquet` + `.json`) | S3, under `_library_index/` | `ant sync` (downloaded by every site with S3 unless `library.index_pull: false`; uploaded only by the site with `library_index_publisher: true`) |

The leading `_` keeps these folders out of the dataset sync. A site that
adds papers updates its own index locally after each sync, so it does not
need the published copy to be current.

---

## 6. Start it

```sh
bin/ops/ant-stack up
```

The first start takes a few minutes: the API scans the catalogue before it
reports healthy, and `up` waits for that. It ends with
`up: https://anthive.mylab.org:8443`. On the way it prints
`container "..." exited with status code 0` once: that is the `static`
container, which copies files and stops. It is not an error.

Open that address. With the default `tls.mode: internal` the browser warns
about the certificate the first time, because the site signs its own; see
"Certificates" below to make the warning go away. Log in as `admin` with the
password from step 4, then change it:

```sh
bin/ops/ant-stack passwd admin
```

It asks for the new password twice (at least 10 characters). In a script,
where there is no terminal to ask on, pass it with `--password '...'` or in
the environment variable `ANTHIVE_NEW_PASSWORD`. With `auth.mode: authelia`
the new password works within seconds; with `auth.mode: basic` run
`bin/ops/ant-stack restart caddy` afterwards.

---

## 7. Check that it works

- [ ] `bin/ops/ant-stack ps` shows `api`, `web`, `mcp`, `authelia` and,
      in authelia mode with the Users page on (the default), `accounts` as
      `healthy`, `caddy` as up, and `static` as exited (it only copies files
      at start).
- [ ] The address shows the login page when you are logged out.
- [ ] After login, the dataset list shows the collections you pulled, and a
      dataset page opens with its plots.
- [ ] Your account menu has "Connect an MCP client" ("MCP links" once you
      have one); creating a link there works.
- [ ] In authelia mode, as `admin`: **Users** in the menu under your name
      asks for a second factor on the first visit (the identity check code
      is in `<state_dir>/authelia/notification.txt` when the site has no
      SMTP) and then lists the accounts.
- [ ] From another machine, the API answers with a login:
      `curl -u jdoe:PASSWORD https://anthive.mylab.org:8443/api/health`.
      With `tls.mode: internal` curl does not know the site's certificate
      authority: copy `anthive-root.crt` out as in "Certificates" and add
      `--cacert anthive-root.crt`, or use `-k` (skips the check) for a quick
      trial.

If one of these fails, see Troubleshooting at the end.

---

## 8. After the first login

- **Users of the site** connect their AI app and install the Anthive skills
  with the client install guide:
  https://gitlab.kuleuven.be/bdslab/anthive/skills/-/blob/main/INSTALL.md
  Send them that link together with the site address and their password.
  The site's own "Connect an MCP client" page walks each user through
  the same order: install the skills, then let the anthive-setup skill
  connect the app with the connection details shown there. The personal
  MCP link never goes into a chat.
- **Admins** can let an AI agent with a shell walk them through this guide
  and through everyday upkeep with the `anthive-server-setup` skill
  (install it as in the client guide above; it reads this guide live).
- Add the other people who will use the site; see "Users and groups".

---

## Everyday tasks

Run these from `/srv/anthive/anthive4`.

| I want to... | Do this |
| --- | --- |
| add a person | Authelia mode: **Users** in the menu under your name (`/admin/users`), "Add a user"; it shows a password and a ready e-mail once. Basic mode: add them under `auth.users` in `site.yaml`, run `bin/ops/ant-stack init` (it writes their password to `secrets/initial-passwords.txt` and prints nothing), then `restart caddy`. See "Users and groups". |
| reset a password | Authelia mode: **Users**, "New password" (or the user's own *Forgot password* when the site sends mail). Basic mode, or the users from `site.yaml`: `bin/ops/ant-stack passwd <name>` (basic mode: then `restart caddy`) |
| make someone admin, change groups | Authelia mode: **Users**, "Edit", tick `admins`. Basic mode: `auth.admins` in `site.yaml` |
| lock someone out | Authelia mode: **Users**, "Disable" (their MCP links are revoked at once). Basic mode: remove them from `auth.users`, `init`, `restart caddy` |
| get new datasets | `cd ../h5adstore && git pull && cd ../anthive4`, then `bin/ops/ant-stack ingest -- ant sync pull --include-duckdb 'Collection/*'` (a `sync_policy.mode: priority` site: `ant sync pull` without a filter or `--include-duckdb`); the pull asks the api to rescan, else `bin/ops/ant-stack restart api`; datasets copied from another site (`source:` in the `.md`) are skipped, they are read from the owner's bucket (a keyless site pulls them on the host with `--include-copies`, see "Keyless containers (host-side sync)") |
| see what runs | `bin/ops/ant-stack ps` |
| read logs | `bin/ops/ant-stack logs api` (or `web`, `mcp`, `caddy`, `authelia`, `accounts`) |
| restart one part | `bin/ops/ant-stack restart api` (several: `restart api web mcp`) |
| change a setting | edit `site.yaml`, then `bin/ops/ant-stack check` and `bin/ops/ant-stack up` (see "After editing site.yaml") |
| stop everything | `bin/ops/ant-stack down` (keeps data, users and settings) |
| start again | `bin/ops/ant-stack up` |
| convert my own .h5ad | put it in a collection folder with an `index.md` and its own `.md` (minimal examples in "Convert your own .h5ad" below), then `bin/ops/ant-stack ingest -- ant convert /srv/anthive/h5adstore/MyStudy2026/my_dataset.h5ad`, then `bin/ops/ant-stack restart api` (or, as an admin, `POST /api/admin/rescan`) so the api lists it |
| publish uploaded papers | `bin/ops/ant-stack publish-library` (better: from a timer, see "Let people add papers"; S3 keys only on the host: `--s3-host-config <path>`) |

### Convert your own .h5ad

The `.h5ad` must hold log-normalised expression in `X`, raw counts in
`layers['counts']`, gene symbols as the `var` index and at least one
embedding such as `obsm['X_umap']` (`doc/H5AD_INGESTION_SPEC.md`). Put it in
a collection folder of the store with two text files next to it:

```
/srv/anthive/h5adstore/MyStudy2026/
  index.md                 the collection
  my_dataset.h5ad          your data
  my_dataset.md            what to convert and serve (same basename as the .h5ad)
  my_dataset.h5ad.mus      optional: organism, tissue, ..., access
```

Copies of these files are in `doc/examples/MyStudy2026/` of the code; a test
converts and serves them, so the keys below are the ones the code reads.

`index.md`, one per collection folder:

```yaml
---
group: MyStudy2026               # the folder name, exactly
group_id: MS6                    # 3 characters, unique in the store; dataset ids are <group_id>/<id>
paper_title: Microglia states in my own study   # or doi:
year: 2026
authors:                         # or first_author:
  - Doe, Jane
default_dataset: my_dataset      # basename of the dataset the collection opens with
---

# MyStudy2026

Free text about the study, shown on the collection page.
```

`my_dataset.md`, one per dataset. The `*_include` lists name what
`ant convert` copies from the `.h5ad`; anything not listed is left out, so
list every obs column you want to see in the browser:

```yaml
---
id: MYD                          # short id, unique in the collection (the dataset id becomes MS6/MYD)
title: Microglia, my own study   # shown in the web UI
version: 1.0.0
default_layer: X                 # the layer expression plots and gene stats use
layers_include: [X, counts]      # matrices to convert: X (log-normalised), counts (raw); never empty
obsm_include: [X_umap]           # embeddings (obsm keys) to convert
obscat_include: [cell_type, donor_id, sample]   # categorical obs columns to serve
obsnum_include: [n_counts, pct_mito]            # numeric obs columns to serve
---

Free text about the dataset, shown on its page.
```

`my_dataset.h5ad.mus` (optional; `KEY=VALUE` lines with values from the mus
vocabulary). Without it the dataset still converts and is served, but has no
organism or tissue, and counts as internal:

```
# Experimental annotation of my_dataset.h5ad: KEY=VALUE, one per line,
# values from the mus vocabulary (lib/_mus_vocab.yaml). ant convert does not
# need this file; the api reads organism, tissue, ... and access from it.
organism=human
tissue=prefrontal cortex
cell_type=microglial cell
technology=10x_chromium_3p_v3
suspension_type=nucleus
source=internal
# internal: only signed-in users see the dataset. public: everyone.
access=internal
```

On `auth.mode: none` an internal dataset is hidden from everyone (with the
default `auth.internal_requires_auth: true`, see "Internal datasets"); write
`access=public` there. `agreement=` and `owner=`
go in the same file ("Dataset status: agreements and owners"). A
`disease_basis:` line in the `.md` is needed only when the `.md` also has an
`api:` section that publishes the `ant_disease` facet; a minimal dataset has
neither. `id` may be left out (a 3-character id is generated from the file
name), but then a renamed file gets a new id, and every link to it breaks.

Since 2.54.0 `ant convert` refuses an `.md` whose `layers_include` is
missing or empty while the `.h5ad` has `X` or layers (before, it built a
dataset without expression and every expression query on it failed with a
500). Add the list, or pass `--include-layer X` for one run; `--allow-no-layers`
builds a dataset without expression on purpose, and the api then answers its
expression queries with `409 no_expression_layers`.

`ant convert` does not write `bucket:` into `index.md`. On a site with a `storage:` block (named buckets), run
`bin/ops/ant-stack ingest -- ant storage stamp` once (it names the default bucket in the
collection's `index.md` and commits it); a site with only an `s3` block needs no stamp. On any site with S3, run
`bin/ops/ant-stack ingest -- ant sync push 'MyStudy2026/*'` to upload the files; the api
reads them from the bucket after the next rescan. On a site without S3 neither is needed.

### Users and groups

**Authelia mode: the Users page.** An admin manages the site's accounts in
the browser: **Users** in the menu under their name opens `/admin/users`.
It lists every account, adds one from an e-mail address (the login is made
from the address: `jane.doe@...` becomes `jd`, or `jdoe` when `jd` is taken;
the page shows it; the page makes a 20-character password, shows it once with a Copy button and a ready e-mail,
and keeps only its hash), changes groups with tick boxes, edits the name and
e-mail, makes a new password, and disables or enables an account. There is
no delete: a login owns deposits, artefacts, MCP links and journal entries.
You cannot remove `admins` from your own account or disable yourself, and
the last enabled admin stays. Every change is logged with the admin's name
in `<state_dir>/accounts/audit.log` (no passwords).

- **Disabling** stops password checks at once (also HTTP basic on `/api`),
  revokes the user's MCP links at once, and ends an open browser session at
  Authelia's next profile refresh (about five minutes). An admin who is
  disabled or loses `admins` cannot use the Users page from that moment:
  the accounts service checks every call against the users file, not
  against the groups of the session. Enabling does not bring the MCP links
  back; the user makes new ones.
- **A password from an admin stays valid until the user changes it**:
  Authelia cannot force a change at the next sign-in. The e-mail text asks
  the user to change it at once in their account settings
  (`/authelia/settings`). With `auth.smtp` a user who forgot their password
  can use *Forgot password* on the login page instead.
- **Second factor.** By default (`auth.user_admin: two_factor`) the Users
  page asks for a second factor: an authenticator app (TOTP) or a security
  key. On their first visit an admin registers one. Authelia first sends an
  identity check code through its notifier. With `auth.smtp` that code
  arrives by mail. Without SMTP Authelia writes it to
  `<state_dir>/authelia/notification.txt`: read the last message there
  (`tail -n 20 /srv/anthive/state/authelia/notification.txt`) and pass the
  code to the admin. After registering an app, wait for its next code
  before you sign in with it: Authelia refuses a code that was just used.
  HTTP basic on `/api` is one factor only, so scripts
  cannot reach `/api/admin/users`; everything else works as before.
  `auth.user_admin: one_factor` drops the second factor for the page,
  `off` removes the page and its service (see the site.yaml keys below).
- The page writes through a small `accounts` container, the only app
  container that sees the users file; the api reaches it on an internal
  network with its own secret, `<state_dir>/secrets/accounts_secret`
  (made by `ant-stack init` and `up`). `bin/ops/ant-stack logs accounts`
  shows its log.
- The api accepts account changes only from requests that carry Caddy's
  voucher, the `X-Anthive-Proxy` header with the secret in
  `<state_dir>/secrets/proxy_secret` (made by `init` and `up` on sites
  with the page). Without it any process that can reach the api on the
  compose network could claim to be an admin by sending the login headers
  itself; Caddy drops a copy sent by a browser. Caddy gets the secret
  through `<state_dir>/stack/.env`, which is then readable by the site
  user only, and sends it to the api only: the web container gets the
  placeholder `unset` instead. When the secret is missing the page answers 503 and `check`
  reports a PROBLEM.

The users file is `<state_dir>/authelia/users/users_database.yml` (since
the release that added the Users page; before, it was directly in
`authelia/`, and `ant-stack up` moves it once, leaving a link at the old
place). The command-line tools still work and use the same lock and audit
log as the page:

```sh
bin/ops/ant-adduser -f /srv/anthive/state/authelia/users/users_database.yml jane.doe@mylab.org
bin/ops/ant-edituser -f /srv/anthive/state/authelia/users/users_database.yml jdoe --add-group curators
bin/ops/ant-edituser -f /srv/anthive/state/authelia/users/users_database.yml jdoe --disable
bin/ops/ant-edituser -f /srv/anthive/state/authelia/users/users_database.yml --list
```

**The users of `site.yaml`.** People can also be listed under `auth.users`
in `site.yaml`; that is the only way in basic mode, and it is how the first
admin of an authelia site is made:

```yaml
auth:
  users:
    - name: jdoe                  # the login name; basic mode allows letters, digits, . _ @ -
      displayname: Jane Doe
      email: jane@mylab.org
      groups: [librarians]        # [] for an ordinary user
```

**Add a person.** Add an entry like the one above and run
`bin/ops/ant-stack init`. It creates a password for every user who has none
and appends it to `<state_dir>/secrets/initial-passwords.txt` (it names the
user but does not print the password). Hand the password over yourself; the
line goes away by itself once the password has been changed (by the user in
Authelia, on the Users page or with `ant-stack passwd`), at the next
`ant-stack check`, `up` or `init`. Change a password later with
`bin/ops/ant-stack passwd <name>`.

- `auth.mode: authelia`: `init` adds the new user, with the groups from
  `site.yaml`, to Authelia's user file `<state_dir>/authelia/users/users_database.yml`.
  Authelia reloads that file by itself; no restart.
- `auth.mode: basic`: run `bin/ops/ant-stack restart caddy` after `init`, so
  Caddy reads the new password list.

**Change the groups of someone who already exists** (authelia mode).
`init` writes a user to Authelia's file only once, when the user is new;
after that the file belongs to Authelia and the Users page, and editing
`groups:` in `site.yaml` for an existing user changes nothing. Use the Users
page or `ant-edituser`. Editing the file by hand still works, but it takes
no lock, so do not do it while someone uses the page:

```sh
nano /srv/anthive/state/authelia/users/users_database.yml
```

```yaml
users:
  jdoe:
    displayname: Jane Doe
    email: jane@mylab.org
    groups:
      - librarians
      - curators
    password: $2b$12$...          # leave as it is
    disabled: false
```

Authelia picks up the change within a few minutes, at the next login at
the latest. To lock someone out, use "Disable" on the Users page (it also
revokes their MCP links); `disabled: true` in the file locks the login but
leaves their MCP links working.

**The groups that mean something**:

| Group | Gives |
| --- | --- |
| `admins` | admin pages, rescans, everything; in basic mode also everyone in `auth.admins` |
| any group in `library.upload_groups` (for example `librarians`) | adding papers, when `services.paper_upload` is on (see "Let people add papers") |
| `curators` | with dataset deposits on (since 2.46.0), the default `datasets.upload_groups` is `[admins, curators]` (see "Let depositors add datasets"). |

Any other group name is accepted and has no effect.

**Basic mode has no groups.** Caddy only tells the api whether a user is an
admin: the users in `auth.admins` plus those with `admins` in `groups`. A
`librarians` or `curators` group does nothing there; use `auth.mode:
authelia` when you need groups.

### After editing site.yaml

Every change to `site.yaml` takes effect the same way:

```sh
bin/ops/ant-stack check     # validates the change and prints the plan
bin/ops/ant-stack up        # renders the config and recreates what changed
```

`up` recreates exactly the containers whose input changed. api, web and mcp
read their rendered config and secret files only at start, so the rendered
compose file carries a hash of those files for each of them
(`ANTHIVE_CONFIG_SHA`); when the hash changes, compose recreates that
container. Caddy, Authelia and the static copy are recreated on every `up`.
Authelia keeps sign-in sessions in memory, so after an `up` everyone signed in
with a browser has to sign in again. MCP links and HTTP basic on `/api` are not
affected.
Since 2.45.1 this covers changes that only touch the rendered config, such as
`auth.internal_requires_auth` or `auth.mode`; with 2.45.0 and older, run
`bin/ops/ant-stack restart api web mcp` after such a change (or the old
setting stays in force). `restart` alone is not enough after a change of
mounts, ports or images: use `up`.

### Let people add papers

Off by default. To let users add papers to the library through the API and
their MCP link (`doc/LIBRARY.md`, "Adding papers through the API"):

```yaml
services:
  paper_upload: true
library:
  upload_groups: [admins]      # Authelia groups allowed to upload; basic mode: auth.admins
  max_pdf_mb: 25
  git_push: false              # leave off: publish-library pushes
  s3_autopush: false           # leave off: publish-library syncs the PDFs
  deploy_key: /srv/anthive/keys/library_deploy   # see below
  index_publisher: false       # true on ONE site only (normally the main one)
```

Then `bin/ops/ant-stack check` and `bin/ops/ant-stack up`. With
`paper_upload` on, `data.library` and `data.library_index` are mounted
read-write into the api container (otherwise read-only). `data.library`
must be a git checkout of the library repo and writable by the site's uid;
`check` warns when it is not. Each upload becomes a commit there, with the
uploader as author and `library.git_committer` as committer.

**Librarians.** To let people who are not admins add papers, give them a
group of their own and allow that group to upload. They get the upload
features (API, MCP tools, the upload part of `/api-guide`) and nothing else
an admin can do:

```yaml
auth:
  users:
    - name: jdoe
      groups: [librarians]
library:
  upload_groups: [admins, librarians]
```

Then `bin/ops/ant-stack init` and `bin/ops/ant-stack up`. `init` writes
the group to Authelia's user file only for a user who is new; for someone who
already exists, add the group on the Users page or with `ant-edituser`
(see "Users and groups"). Authelia picks up the new group within a few
minutes, at the next login at the latest. In `auth.mode: basic` there are no
groups: only `auth.admins` can upload.

Getting those commits and PDFs out of the server is done on the host, not
in the api container, by `bin/ops/ant-stack publish-library`. It takes the
same lock the upload path holds (so no upload commits halfway), runs
`git pull --rebase` and `git push` in the library checkout with a deploy key
that can write to that one repository, and then syncs the PDFs and the
literature index with S3 through the ingest container
(`ant sync library --no-git`). The api container keeps no git credentials
and no S3 keys.

This is the recommended setup. Do it once:

1. Make a key without a passphrase, readable only by you:
   `mkdir -p /srv/anthive/keys && ssh-keygen -t ed25519 -N '' -C "$(hostname) anthive library" -f /srv/anthive/keys/library_deploy`
   and check `chmod 600 /srv/anthive/keys/library_deploy`.
2. Add `/srv/anthive/keys/library_deploy.pub` to the library repository as
   a deploy key with write access (GitLab: Settings > Repository > Deploy
   keys, "Grant write permissions"). Ask the maintainers if you cannot.
3. Make sure the checkout uses the SSH remote
   (`git -C /srv/anthive/library remote -v` shows `git@gitlab...`) and that
   the host key is known: `ssh-keyscan gitlab.kuleuven.be >> ~/.ssh/known_hosts`.
4. Set `library.deploy_key` in `site.yaml` (above), then try it by hand:
   `bin/ops/ant-stack publish-library --dry-run` contacts the remote with
   the key and says "remote: reachable with this key", or prints git's full
   error (a wrong key gives "Permission denied (publickey)", an unknown host
   "Host key verification failed"). Then run it without `--dry-run`.
5. Run it every 15 minutes. With systemd, fill in and install the two
   templates `config/examples/anthive-publish-library.{service,timer}.example`
   (instructions inside); with cron, use
   `config/examples/anthive-publish-library.cron.example`.

**S3 keys only on the host.** A site that keeps the S3 keys out of every
container (`s3.enabled: false` in `site.yaml`, the keys in an
`anthive.yaml` of the host's own) runs the PDF step on the host instead
of in the ingest container:
`bin/ops/ant-stack publish-library --s3-host-config /etc/anthive/anthive-host.yaml`.
It runs `bin/ops/ant-sync library --no-git` (needs `uv` on `PATH`) with
`ANTHIVE_CONFIG` set to that file, under the same lock, after the git
step. This replaces the older two steps (`publish-library --no-s3`
followed by a separate `ANTHIVE_CONFIG=... ant-sync library --no-git`).

Run it as the user that owns the library checkout (the `run_as` uid);
otherwise git refuses the checkout as "dubious ownership". The command exits
non-zero when the pull, the push or the S3 sync fails, so the timer shows up
as failed in `systemctl list-timers` / `journalctl`.

The older alternatives still work but put credentials in the container.
`git_push: true` makes the api container push after each upload; the
container has no SSH keys, so the remote must work without them, typically
an HTTPS remote with a project token that ends up in `.git/config` and is
readable by anyone who can read the checkout. `s3_autopush: true` pushes
each PDF at once and needs `s3.api_access: write`, which gives the api the
read-write S3 keys; `check` warns about both.

Other sites get the new papers with their next `ant sync pull` (or `ant sync
library`), which pulls the records from git and the PDFs from S3. See
`doc/LIBRARY.md` for conflicts and deletes.

### Let depositors add datasets (since 2.46.0)

Off by default. With it on, signed-in members of `datasets.upload_groups` deposit datasets without S3 keys of
their own: the api hands out presigned uploads into the incoming prefix of the S3 watcher, and the watcher
checks and publishes them (`doc/DATASET_INGESTION.md`, "Depositing through the API"; design section 22).

```yaml
services:
  dataset_deposit: true
datasets:
  upload_groups: [admins, curators]   # Authelia groups; basic mode: auth.admins
  max_gb: 200                         # largest deposit
  url_ttl_hours: 24
  max_open_per_user: 5
  max_pending_gb_per_user: 400
  update_policy: own                  # own | any: who may deposit a new version of a dataset
  site_id: null                       # staging folder __deposits/<site_id>/; default site.name
s3:
  enabled: true                       # required
```

1. Give the api a key pair to presign with:
   `<state_dir>/secrets/s3_incoming_access_key_id` and `s3_incoming_secret_access_key` (chmod 600). Limit it
   to `PutObject`, the multipart calls, `CopyObject`, `HeadObject`, `GetObject`, `DeleteObject` and listing on
   `<s3.prefix>/__deposits/*` (where uploads land) and `<s3.prefix>/__incoming/*` (where complete copies them)
   if your object store can scope keys (with an empty `s3.prefix` these are `__deposits/*` and `__incoming/*`).
   Every site needs its own `site.name` (or `datasets.site_id`) and a default bucket of its own, and only one
   watcher may read an incoming prefix; `check` reminds you (see "Buckets"). Without these files the api presigns with the read-write pair
   (`s3_access_key_id`), and `check` warns that the api container then holds the catalogue's write key.
2. Run the watcher on the host, as the uid the containers run as: `bin/ops/ant-stack watch` (since 2.46.1;
   systemd: fill in `config/examples/anthive-ingest-watch-stack.service.example`). It starts
   `bin/ingest/ant-ingest-watch` with the watcher config (`stack/anthive-watcher.yaml`, printed by
   `bin/ops/ant-stack config-path --role watcher`): host paths under `scratch_dir/watcher` (else
   `state_dir/watcher`) for `ANTHIVE_TMP_DIR`, `ANTHIVE_LOG_DIR`, `ANTHIVE_CONVERT_STAGING_DIR` and
   `ANTHIVE_INGEST_WORK_DIR`, the real `state_dir` (so the internal secret in `state_dir/secrets/internal_secret`
   is found), `ANTHIVE_INGEST_STATE_DIR=<state_dir>/ingest`, the S3 prefixes and
   `ANTHIVE_API_URL=http://127.0.0.1:<ports.tools>`. `check` prints the same command with every variable spelled
   out. The api is reached through Caddy's tools listener: `up` publishes it on `127.0.0.1:<ports.tools>`
   (default 8079) while deposits are on; it drops every identity header and refuses requests without the
   internal secret, which the api then checks, so it is no way in for other users of the host. Do not use the
   ingest role's config on the host (it has container paths and `http://api:8080`: the publication then fails
   at the rescan). The api keeps the deposits in `<state_dir>/ingest/deposits.sqlite`
   and reads the watcher's progress and reports from the same folder. The incoming prefix
   (`datasets.incoming_prefix`, default `<s3.prefix>/__incoming/`), the catalog prefix (`datasets.catalog_prefix`,
   default `s3.prefix`, where ant-sync keeps the catalogue) and the staging prefix (`<s3.prefix>/__deposits/`)
   are rendered into every config, so the api presigns
   into the folder the watcher reads and reuses published files from where the watcher pushes them. If the
   watcher has an `anthive.yaml` of its own, name it in `datasets.watcher_config`: `check` fails when its
   prefixes differ. See "The S3 ingest watcher" below for the rest of its setup.

   **Trying a deposit by hand.** The watcher publishes an upload only when two consecutive polls list it
   unchanged and its newest object is at least `ingest_watch.settle_seconds` (default 120 s) old, so
   `bin/ops/ant-stack watch -- --once` right after a deposit publishes nothing: that poll only records the
   listing. A running watcher polls every `ingest_watch.interval_seconds` (default 300 s), so a deposit goes
   live at its second poll, up to about ten minutes after the upload. For a test run by hand, poll twice with
   the settle time lowered for that run only: `bin/ops/ant-stack watch -- --once --settle-seconds 0`, then the
   same command again. Leave the setting
   alone on a real site: the settle time is what keeps a half-written upload from being taken.
3. `bin/ops/ant-stack check`, then `bin/ops/ant-stack up`. `check` prints
   `dataset deposits: on for admins, curators; presigning with the incoming key pair; run ant-ingest-watch ...`,
   or the problem (`s3.enabled` off, no key pair).
4. For e-mails to depositors (live, held, failed) set `ingest_watch.notify.smtp_host` in the watcher's config.
5. Give the bucket a lifecycle rule `AbortIncompleteMultipartUpload` (for example after 8 days, longer than
   `datasets.max_open_days`) on `<s3.prefix>/__deposits/` and `<s3.prefix>/__incoming/` (`__deposits/` and
   `__incoming/` with an empty `s3.prefix`; `check` prints the two). Expiry and withdraw abort the uploads they
   know; the rule catches the rest (a crashed server, an object store that lost an abort), which otherwise
   keep storage without showing in listings. With the AWS CLI against your endpoint:
   `aws s3api put-bucket-lifecycle-configuration --bucket <bucket> --endpoint-url https://<endpoint>
   --lifecycle-configuration '{"Rules": [{"ID": "abort-deposits", "Status": "Enabled", "Filter": {"Prefix":
   "__deposits/"}, "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 8}}]}'` (and a second rule for
   `__incoming/`). `ant-stack check` reminds you.
6. Datasets published before deposits existed have no owner, so only admins can deposit new versions of them.
   Name an owner with `ant-ingest-watch owner set <db_id> <user> --by <you>` on the watcher's host (or
   `POST /api/datasets/deposit/owners`); it adds a caveat to the dataset's `.md` and commits it (with
   `ingest_watch.store_git_commit`, the default; the command says when you have to commit by hand).
7. Once depositors use vark, set `ingest_watch.accept_unlinked: false` in the watcher's config so only
   deposits made with an Anthive login are published.

Depositors need the curators group (`auth.users[].groups`) and, once it exists, the vark client. Their MCP
link shows `my_deposits` and `deposit_status`; uploads never go through MCP.

### Let analysts deposit artefacts (since 2.47.0)

Artefacts are versioned analysis files (DE tables, figures, tables, notebooks, reports, models) that belong to a
dataset or to a collection. S3 holds them; the api checks who may see an artefact and answers a download with
a short-lived signed link (`doc/DESIGN_artefacts.md`). The read routes always serve what the store holds, so a
mirror sees the artefacts its h5adstore checkout brings. Deposits are off by default:

```yaml
artefacts:
  enabled: true                       # artefact and collection deposits (needs s3.enabled)
  upload_groups: [admins, analysts]   # who may deposit artefacts (Authelia groups; basic mode: auth.admins)
  collections_create_groups: [admins, analysts]   # who may create analysis collections
  max_file_gb: 100                    # largest file
  max_deposit_gb: 200                 # largest deposit
  max_stored_gb_per_user: 1000        # artefact storage per user, pending deposits included
  hold_public: true                   # an admin publishes every public artefact
s3:
  enabled: true
```

1. Artefact deposits use the dataset deposit machinery, so step 1 (the presigning key pair) and step 2 (the
   watcher on the host, `bin/ops/ant-stack watch`) of "Let depositors add datasets" apply as they are, also
   when `services.dataset_deposit` stays off: with `artefacts.enabled` the watcher config, the tools listener
   on `127.0.0.1:<ports.tools>` and the presigning pair are rendered too, and one watcher publishes datasets
   and artefacts. The lifecycle rule of step 5 covers artefact uploads (same prefixes).
2. Give the api a read-only key pair for artefact downloads: `<state_dir>/secrets/s3_artefacts_read_access_key_id`
   and `s3_artefacts_read_secret_access_key` (chmod 600; `HeadObject` and `GetObject` on the catalogue
   prefix are enough). The api HEADs each file against its manifest and signs a GET for that one key. Without
   the pair the api uses its own S3 keys (`s3.api_access: read`), and with neither only files with a local copy
   (figures and files up to 2 MB, which the watcher keeps in the store) can be downloaded; `check` says which.
3. Put the depositors in the `analysts` group (`auth.users[].groups` before `init`, or the Users page /
   `ant-edituser`). Basic mode has no groups: only `auth.admins` can deposit.
4. Make the h5adstore's `.gitignore` track manifests and ignore artefact files, and commit it. The watcher
   commits each head record and manifest by path with `git add -f`, so publishing works either way; the
   `.gitignore` matters for a hand `git add -A` and for anyone reading the store repository. The h5adstore's
   `.gitignore` is an allow-list (`*`, then `!` lines), which already ignores files and previews but also
   ignores `manifest.json`, so add the allow line:

   ```
   !**/static/artefacts/**/manifest.json
   ```

   A store whose `.gitignore` is not an allow-list needs the opposite, ignore lines for files and previews
   (with the leading `**/`; `static/artefacts/...` alone only matches at the store root):

   ```
   **/static/artefacts/**/files/
   **/static/artefacts/**/preview/
   ```

   `check` asks git which of these paths it ignores and says what is missing.
5. `bin/ops/ant-stack check`, then `bin/ops/ant-stack up`. `check` prints `artefact deposits: on for admins,
   analysts`, how artefact files are served, and fails for a half read key pair or `s3.enabled: false`.
   An artefact deposit settles like a dataset deposit before it is published: see "Trying a deposit by hand"
   in step 2 of "Let depositors add datasets".
6. Other sites: `ant sync pull` (`bin/ops/ant-stack ingest -- ant sync pull`) brings the inline files and
   previews of every live artefact version their checkout lists and deletes local copies of purged versions;
   `ant sync pull --artefacts 'S20/SIE/*'` also brings the large files of the artefacts the pattern names
   (`<group_id>/<scope>/<artefact_id>`, or `...@v<N>`). `ant sync push` never uploads artefacts. Head
   records and manifests come with `git pull` of the h5adstore.

Signed links never reach the access log: the Caddy log filter drops the query string of a redirect's
`Location` header (checked by `ant-stack check`).

### Archived dataset versions (since 2.47.0)

An update archives the previous version under `<Group>/_versions/` in the store and on S3. Since 2.47.0 a
version is patch (metadata), minor (additive) or major (data altered), decided by comparing the files. To free
disk space without losing anything:

```sh
bin/ops/ant-stack ingest -- ant ingest purge --all --local-only --verified --dry-run
bin/ops/ant-stack ingest -- ant ingest purge --all --superseded-minor --dry-run
```

The first removes local copies whose S3 copy is verified; the second removes predecessors of verified patch or
minor versions on S3 too. Run without `--dry-run` to apply (it asks for `yes`). Versions that artefacts or facet
results name stay unless you add `--force`. A watcher host short of disk can set `ingest_watch:
keep_local_versions: false` in its anthive.yaml (the local copy goes right after a verified S3 archive).

Obs columns added to served datasets (obs-columns deposits, scoring) are merged into the h5ad files by the
watcher between 01:00 and 06:00 host time while the host is quiet, each as a new archived version. Set
`ingest_watch.merge_window` (`HH:MM-HH:MM`, or empty to merge only with `ant ingest-watch merge-pending
--now`), `merge_max_load` (default 8) and `merge_min_free_gb` (default 40) in the watcher's anthive.yaml. A
merge needs free disk for one more copy of the largest h5ad next to it. Obs-columns deposits need
`services.dataset_deposit: true` like other dataset deposits; their limits are `obs_columns_max_file_gb`,
`obs_columns_max_columns` and `obs_columns_max_rows` in anthive.yaml. An obs-columns deposit settles like
any deposit before its columns are written (see "Trying a deposit by hand" above).

### Send deposits to a central watcher (since 2.47.0)

**Not yet: in 2.47.0 this ships off. Do not set `datasets.central_watcher` until the central watcher has passed a test against the real buckets** (the release notes of a later version will say so). The steps below are for that moment.

A site can accept dataset and artefact deposits from its own users while one watcher on another host (the
central watcher) ingests them into the store. The site then runs no watcher; its uploads, a signed record of
each deposit and the incoming copies go to a separate ingestion bucket, and the watcher answers with a signed
result that the site shows and e-mails to the depositor (design section 24).

1. **Ingestion bucket and keys.** Ask the administrator of the central watcher for the ingestion bucket and a
   key pair for this site. The site writes only its own folder `__deposits/<site_id>/` (uploads, records); the
   watcher verifies each upload there and copies it into `__incoming/` itself. Where the object store can
   scope keys, limit the pair to `__deposits/<site_id>/` (read and write): every holder of a key for the whole
   bucket can read the other sites' deposit records and results (logins, file keys and checksums, redacted
   reports). Write the pair to
   `<state_dir>/secrets/s3_ingest_access_key_id` and `<state_dir>/secrets/s3_ingest_secret_access_key`
   (mode 600). The main `s3` keys of the data bucket stay on the host (the api does not get them for deposits).
   Since 2.47.2 these two files are all a central site needs for dataset and artefact deposits: `s3.enabled`
   can stay `false` (keep it false when the data-bucket keys are host-only), and `check` does not ask for the
   read-write pair in `secrets/`. Two limits follow. A metadata-only update of a published dataset reuses the
   published h5ad from the data bucket, which the ingestion pair usually cannot read, so the depositor is told
   to deposit the h5ad again. Download links of artefact files are signed only when the api has a read key for
   the data bucket (`secrets/s3_artefacts_read_*` and `s3.bucket` in site.yaml); without one, only files with
   a local copy (figures, small files) can be downloaded.
2. **The watcher's public key.** The administrator runs `ant ingest-watch result-key` on the watcher host and
   sends the line `ed25519:...`.
3. **site.yaml:**

   ```yaml
   services:
     dataset_deposit: true
   datasets:
     site_id: intern                 # unique among the sites of the ingestion bucket
     central_watcher:
       ingestion_bucket: anthive-ingest
       watcher_public_keys: ['ed25519:...']
       key_id: k1
   ```

4. **The site secret.** `ant-stack up` (or `init`) creates `<state_dir>/secrets/deposit_site_secret` on the
   host and binds it read-only into the api container only (web, mcp and ingest never get it). Send it to the
   administrator over a safe channel; it goes to the watcher host as `<sites_dir>/<site_id>.keys` (mode 600,
   owned by the watcher's user, in a folder only that user can write) with the line `k1 <secret>`.
   `ant-stack check` prints the exact lines and reports a missing secret. A site's admins are ordinary
   depositors at the central store unless the watcher's administrator lists the site in
   `ingest_watch.trusted_admin_sites`.
5. `ant-stack check`; `ant-stack watch` refuses on such a site. Approve, reject and artefact purges happen on
   the central site.

To rotate the site secret: write a new secret to `deposit_site_secret`, set `key_id: k2`, and ask the
administrator to add the line `k2 <new secret>` next to the old one; the old line can go once older deposits
are processed.

A site with a central watcher cannot send a corrected sidecar for an h5ad that still waits: the depositor
sends the h5ad again with the corrected sidecar (vark does this).

A deposit the watcher refuses or stops (needs_decision) keeps its uploads in this site's staging folder for
`datasets.decision_days` after it was completed (default 0: twice `max_open_days`, so 14 days). Then the site
removes them, the deposit expires, the depositor gets an e-mail (with SMTP configured) and the watcher
removes its incoming copies. `ant-stack check` prints the number of days in effect.

**On the watcher host** (the central watcher, outside ant-stack): `datasets_deposit_s3` in its anthive.yaml
is the ingestion bucket (since 2.47.1 its only definition): `{endpoint, region, bucket}`, endpoint and region
only when they differ from the `s3` block. The watcher uses that block's key pair for the ingestion bucket, so
the data bucket's keys never touch it; keep the pair out of the config text by putting it in
`<ingest_state_dir>/secrets/incoming_s3_access_key_id` and `incoming_s3_secret_access_key` (mode 600; or the
env `ANTHIVE_INGEST_WATCH_INCOMING_S3_ACCESS_KEY_ID` / `_SECRET_ACCESS_KEY`), which win over the block.
`ingest_watch.incoming_s3` is only for a watcher config without `datasets_deposit_s3`; a different bucket in
the two is refused, and the 2.47.0 key `ingest_watch.incoming_bucket` is refused with a pointer to
`datasets_deposit_s3`. Copies between the
two buckets are then streamed through the watcher host and checked against their sha256
(`ingest_watch.copy_mode: auto`); scope that pair to `__deposits/` (read, write) and `__incoming/` (read, write,
delete) where the store can.

### Buckets

A site keeps its data in one or more **named buckets**. A named bucket is one physical bucket at one endpoint,
used from its root. Every named bucket has a physical bucket of its own: no prefixes, and no two names for one
physical bucket (decided 2026-12-20). `ant-stack check` and `up` refuse a bucket entry with a `prefix`
(`bucket_prefix_not_allowed`) and two entries that name the same endpoint and physical bucket
(`bucket_shared_physical`). The design is in `doc/DESIGN_multi_bucket.md`; this section covers what is built
(phases 0 to 2: buckets, sharing a dataset, moving and deleting). Giving another site a dataset is described in
"Sharing a dataset with another site" below.

**A site without `storage:` changes nothing.** Its `s3` block is one named bucket, `home`, read-write and the
default, with `s3.prefix` as its prefix. Every key stays `<s3.prefix><store path>`, as in earlier releases, and
a non-empty `s3.prefix` keeps working. Most sites need nothing else from this section until they read a second
bucket.

**Each collection says where its files are.** A collection's `index.md` may carry `bucket: <name>`; a
collection without that line is in the site's default bucket. Site-level files (`_catalog/`, `_library/`,
`_library_index/`, `_facet_tests/`, the caches, files at the store root) are always in the default bucket. Every
reader and writer (ant-serve, `ant sync`, the watcher, `ant ingest`, merge-pending, artefacts, DE sidecars, the
version archive, deposits) finds a file through its collection's bucket. A new collection made by ingest gets
`bucket: <default bucket>` in its `index.md`.

#### Configuring buckets

```yaml
# site.yaml
storage:
  default_bucket: lab
  buckets:
    lab:
      endpoint: fsn1.your-objectstorage.com
      region: fsn1
      bucket: anthive-lab       # a physical bucket of its own, used from its root
    partner:
      endpoint: fsn1.your-objectstorage.com
      region: fsn1
      bucket: anthive-partner
      mode: ro                  # read only on this site; another site writes it
```

- `mode` is `rw` (the default) or `ro`. The default bucket must be `rw`: ingest, deposits and the site-level
  folders are written there. `holds` (`any`, `open`, `restricted`, `public`) says what the bucket is meant to hold; `check` warns
  about a dataset that does not fit it (see "What a bucket holds").
- No `prefix`. A bucket entry with a prefix stops `check` and `up` (`bucket_prefix_not_allowed`), and so do two
  entries for one physical bucket at one endpoint (`bucket_shared_physical`). Create a physical bucket for each
  named bucket.
- With `storage:` set, leave the location out of the `s3` block. ant-stack fills `s3.bucket`, `s3.prefix` (empty)
  and `s3.endpoint` from the default bucket, so the deposit, incoming and catalog prefixes follow it. An
  `s3.bucket`, `s3.prefix` or `s3.endpoint` that says something else, or `s3.enabled: false`, stops `check` and
  `up` with `storage_conflicts_s3`. `s3.api_access` keeps its meaning. A site whose containers hold no S3 key
  at all leaves `storage:` out of site.yaml; see "Keyless containers (host-side sync)".
- Keys never go into site.yaml. Put each bucket's read-write pair in
  `<state_dir>/secrets/s3_<name>_access_key_id` and `s3_<name>_secret_access_key`, and a read pair in
  `s3_<name>_read_access_key_id` and `s3_<name>_read_secret_access_key`. The default bucket may keep using
  the site's `s3_access_key_id` and `s3_read_*` files. A read-only bucket needs only its read pair. ingest and
  the watcher get the read-write pairs, the api the pair `s3.api_access` names, web and mcp none. `check`
  reports a missing pair as `bucket_key_missing`.
- An `endpoint` is a host name (`https://` is assumed) or a full URL, so `http://127.0.0.1:9000` works for
  MinIO and similar. A bucket entry may set `use_path_style: true` (path-style addressing, which MinIO and
  most self-hosted stores need). Both are set per bucket.
- Bucket names are free; pick descriptive ones (`bds-public`, `bds-intern`) and use one name for one physical
  bucket in every site of the lab. A physical bucket name can be used at one endpoint only per site, because
  S3 calls name a bucket and never an endpoint.

A bucket on a server with its own CA (since 2.54.2). A lab's own S3 server (Garage, MinIO) often has a
certificate signed by the lab's CA, which no system trust store holds. Give that bucket entry
`ca_bundle: /absolute/host/path/ca.crt`, the CA certificate in PEM form:

```yaml
    foam:
      endpoint: https://s3.lab.example.org:3900
      bucket: anthive-foam
      use_path_style: true
      ca_bundle: /etc/anthive/lab-ca.crt
```

Only the clients of that bucket verify against this file; the other buckets keep the system trust store, so a
lab-CA bucket and a bucket at a public provider work side by side in one process. (A process-wide
`AWS_CA_BUNDLE` would replace the system store for every bucket and break the public ones; do not set it.)
ant-stack binds the file read-only at `/run/anthive/ca/bucket-<name>.crt` into the containers whose config
uses that bucket (ingest, and the api when `s3.api_access` is not `none`), and the host-side watcher reads the
host path. A site without `storage:` sets `s3.ca_bundle` instead (bound at `/run/anthive/ca/s3.crt`), and so
can `datasets.central_watcher` (by default it uses `s3.ca_bundle` when it names no endpoint of its own). `check`
stops on a missing file (`s3_ca_bundle_missing`) or one the site user cannot read (`s3_ca_bundle_unreadable`)
and warns about a file without a PEM certificate (`s3_ca_bundle_not_pem`). After you replace the certificate,
run `ant-stack up`: the services that read it are recreated. There is no setting that turns verification off.
The file covers the calls the site makes itself (boto3 and DuckDB reads of a remote `.duckdb`). A presigned
link (a deposit upload, an artefact or paper download) is opened by the user's browser or vark, which verifies
the server with its own trust store: on a lab-CA server those users need the lab's CA installed too. In a
hand-written `anthive.yaml` the key is the same, in `s3`, in every `storage.buckets.<name>`, in
`datasets_deposit_s3`, `artefacts_s3` and `ingest_watch.incoming_s3`; a path that does not exist stops the tool
when it makes the client, naming the block and the path.

A site whose `anthive.yaml` is written by hand puts the same `storage:` block there, with the keys in each
bucket entry (`access_key_id`, `secret_access_key`), and sets `datasets_deposit_site_id` (the site name the
marker checks). lib/config still reads a `prefix` there, and the tools work with it, but `ant storage check`
reports it (`bucket_prefix_not_allowed`, and `bucket_shared_physical` for two names of one physical bucket) and
exits 1. Leave it out in a hand-written file too.

#### The bucket marker: one writer per bucket

Each named bucket holds one small object at its root, `_anthive_bucket.json`, that names the bucket and the one
site that writes it. Write it once, on the writer site (keyless site: on the host, see "Keyless containers
(host-side sync)"):

```bash
bin/ops/ant-stack ingest -- ant storage init-bucket lab
```

It is never overwritten. A site writes or deletes in a bucket only when the marker names it as the writer;
everything else is refused before a request is sent. `ant storage status` lists the buckets (never the keys),
the collections in each and the marker state; `ant storage check` exits 1 when a marker contradicts the config.
`ant-stack check` and ant-serve's start-up log compare the markers as well:

| Problem id | Meaning | Blocks |
| --- | --- | --- |
| `bucket_marker_missing` | a writable bucket has no marker yet; writes are still allowed, with a warning | no (advice) |
| `bucket_marker_unreadable` | the marker could not be read (network, rights) | no (advice) |
| `bucket_marker_other_writer` | a writable bucket's marker names another site: every write there is refused | yes |
| `bucket_marker_wrong_name` | the marker names another bucket: two names for one place, or one name for two | yes |
| `bucket_marker_invalid` | the marker is not a usable marker | yes |
| `bucket_not_configured` | a collection's `bucket:` names a bucket site.yaml does not have; its datasets are not served or synced. Not checked with `s3.enabled: false` (keyless: the buckets live in the host's config) | no (advice) |

A read-only bucket whose marker names another site is the normal case and says nothing. A bucket without a
marker (every bucket of a site upgraded from an earlier release) keeps working with the warning until
`init-bucket` runs. A wrong marker is removed by an admin by hand, after checking which site writes there.

#### Who may write what

Every S3 write of the dataset pushers and every S3 delete of any Anthive tool passes one gate
(`lib/s3_gate.py`). A key is allowed when:

1. it is in the ingestion zone (the incoming prefix, the deposit staging root; deletes only in this site's own
   staging folder) of a bucket that is not read-only; or
2. it is in one of the site's named buckets, that bucket has `mode: rw`, and its marker names this site (or
   there is no marker yet), and
   - a site-level key is in the default bucket,
   - a dataset key belongs to a collection folder of this site's store whose `bucket:` is that bucket.

A site therefore writes only below its own collections. On an older layout where a site without `storage:`
shares a physical bucket with another site, a root site's store has no `intern` collection, so `intern/...` is
refused. The client every tool uses also refuses any write call on a read-only bucket before a request is sent,
as a second layer. A refused key is logged with the code `S3GateRefused` and stays; `ant sync push` prints
`[REFUSED]` and goes on, and skips the files of read-only collections with `[SKIP]`. The gate stops mistakes in
Anthive's own tools, not a person with the keys and the aws command.

#### Two sites

Each site writes its own physical bucket (or buckets) and is the writer named in their markers; a site names
another site's bucket with `mode: ro` where it reads it. Each site keeps its own `site.name`, `state_dir`,
secrets, h5adstore clone and ports. Run `init-bucket` once on each writer site.

1. **One checkout, one site file per site**, for example `/srv/anthive/sites/anthive.yaml` and
   `/srv/anthive/sites/intern.yaml`, named in every `ant-stack` command with `--site <file>` or
   `ANTHIVE_SITE=<file>`. `site.public_url`, `hostnames` and the ports must differ between the sites.
2. **One physical bucket per named bucket.** Two sites never write the same physical bucket, and neither does
   one site under two names. A site at the root of its bucket is the normal case and gets no warning.
3. **Deposits stay on their site.** Each site's watcher reads only its own incoming folder (`__incoming/` of its
   default bucket) and publishes into that bucket.
4. **Reading the other site's datasets.** A site serves a dataset of another site's bucket only as a copy of the
   metadata made with `ant share copy`; see "Sharing a dataset with another site". The reading site names the
   owner's bucket with `mode: ro` and holds a read key for it (in its secrets, or, keyless, in the host's
   config).

#### Naming the buckets of a running site

A site at the root of its bucket (`s3.prefix` empty) names its bucket without moving data: add a `storage:` block
whose default bucket has the site's current endpoint and physical bucket (every key stays the same), remove the
location from the `s3` block, put the keys in the per-bucket secret files, run `check` and `up`, then
`ant-stack ingest -- ant storage init-bucket <name>` and `ant-stack ingest -- ant storage stamp` (it adds
`bucket: <default>` to every collection without one, as a minimal one-line edit, and commits the changed
`index.md` files in the h5adstore; `--dry-run` lists them, `--no-commit` leaves the commit to you).

A site with a non-empty `s3.prefix` cannot take a `storage:` block as it is. It keeps working without one. To
name its buckets, copy its objects to the root of a new physical bucket first (for example
`aws s3 sync s3://<old bucket>/<prefix>/ s3://<new bucket>/`, then compare the object counts and sizes), point
the default bucket at the new one, and remove the old objects only after the site has run from the new bucket.

#### Shared folders are retired

The shared folders of 2.52 (`_shared/`, `s3.shared`, `ant shared`, `shared_folder:` in `.md` files) are gone.
ant-stack drops an `s3.shared` block from site.yaml with a warning. No code reads or writes below `_shared/`
any more, and none deletes there. Objects left over from that release, such as the site records
`_shared/_sites/<site>.json` and the lists `P/_catalog/shared_refs.json`, do nothing; an admin may remove them by
hand. On a container site, `ant_s3`'s write commands (`group create`, `group set`, `upload`) are refused when
`storage:` is set; use `ant sync push`.

#### Bucket versioning and lifecycle (recommended)

Versioning keeps a deleted or overwritten object for a while, so a mistake (a bad push, a wrong delete, a
person with the keys) can be undone. Turn it on once per physical bucket, then add the lifecycle rules that keep
it from growing without end:

```bash
aws s3api put-bucket-versioning --bucket <bucket> \
    --versioning-configuration Status=Enabled
```

`put-bucket-lifecycle-configuration` REPLACES every lifecycle rule the bucket has. Read the current rules
first (`aws s3api get-bucket-lifecycle-configuration --bucket <bucket>`), add the rules you need to keep to
the file below, and send them all in one call:

```bash
cat > lifecycle.json <<'EOF'
{
  "Rules": [
    {
      "ID": "anthive-undo-window",
      "Status": "Enabled",
      "Filter": {"Prefix": ""},
      "NoncurrentVersionExpiration": {"NoncurrentDays": 30},
      "Expiration": {"ExpiredObjectDeleteMarker": true},
      "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 8}
    }
  ]
}
EOF
aws s3api put-bucket-lifecycle-configuration --bucket <bucket> \
    --lifecycle-configuration file://lifecycle.json
```

Old versions are then kept 30 days, delete markers with no versions left behind are removed, and parts of
uploads that never finished go after 8 days (longer than `datasets.max_open_days`). Each push of a changed duckdb
leaves the old one as a noncurrent version for those 30 days, so count on extra storage while annotators are
busy. To restore an object, list its versions (`aws s3api list-object-versions --bucket <bucket> --prefix <key>`)
and copy the version you want back over the key. Object stores other than AWS differ in what they support (check
`aws s3api get-bucket-versioning --bucket <bucket>` after the first command); add `--endpoint-url` for them.

#### Moving a collection to another bucket

A collection can change bucket, for example to keep it in a bucket other sites do not hold keys for. The
command runs on the site that writes both buckets. Both need `mode: rw` in site.yaml and a marker that names this
site (`ant storage init-bucket <name>`), and the collection must have no copied dataset (`source:`).

```bash
bin/ops/ant-stack ingest -- ant storage move LabG --to bds-private            # a dry run: lists what would be copied
bin/ops/ant-stack ingest -- ant storage move LabG --to bds-private --apply
```

`move` copies every object below `LabG/` to the target bucket (a server-side copy when both buckets
share a key pair, a streamed copy through the host otherwise), compares size and sha256 of every copy with the
source (the `x-amz-meta-sha256` of the object, or the hash of its bytes when it has none), and only then changes
the `bucket:` line of `LabG/index.md` and commits that one file in the store repository (`--no-commit` leaves the
commit to you). Run it again after an interruption: objects already copied are skipped, and a finished move says
so and does nothing. An object that exists in the target with other content stops the move; `--overwrite-differing`
replaces it.

The old copy stays where it is, so every site that still reads it keeps working. `move` records it in
`<state_dir>/storage_moves.json` (old bucket, new bucket, date). While any dataset of the collection lists sites
in `share_with`, `move` warns that those sites read the data from the bucket it is in now and needs `--force`.
Those sites follow in this order: add the new bucket to their `storage:` block (`mode: ro`, its read pair in
`secrets/`, then `ant-stack check` and `up`), `git pull` the owner's checkout, then run `ant share copy --update`,
which takes the new `bucket:` from that checkout. Always `git pull` first: a stale checkout still names the old
bucket, `copy --update` then keeps it without complaint (the old objects are still there), and the copy turns
unavailable (`missing`) once the owner runs `drop-old`. Check the plan of `--dry-run`, which names the bucket.
Until the readers have followed they keep reading the old copy.
Once nobody reads the old copy any more, remove it:

```bash
bin/ops/ant-stack ingest -- ant storage drop-old LabG --approved-by "Your Name"            # a dry run
bin/ops/ant-stack ingest -- ant storage drop-old LabG --approved-by "Your Name" --apply
```

`drop-old` checks that every object of the old copy exists in the new bucket with the same size and sha256, lists
any that do not (nothing is deleted then), and deletes only keys below `LabG/` through the delete
gate. It needs `--force` while `share_with` is not empty, and clears the record afterwards. Every applied move and
deletion appends a JSON line (time, action, collection, buckets, counts, the `--approved-by` name, the OS user)
to `<state_dir>/storage_audit.jsonl`. A new move of the same collection waits until `drop-old` has run.

#### Deleting a collection's data

Deleting the objects of a collection is always explicit. Removing a collection from the store repository, or
running `ant ingest prune`, never deletes its files in the bucket; `prune` names such keys as belonging to a
folder this store does not have and leaves them. To delete them, remove the collection from the repository first
(`git rm -r LabG` and commit; git-ignored data files left in the folder do not matter), then run, on the site
that writes the bucket:

```bash
bin/ops/ant-stack ingest -- ant storage drop-collection LabG --bucket bds-private --approved-by "Your Name"
bin/ops/ant-stack ingest -- ant storage drop-collection LabG --bucket bds-private --approved-by "Your Name" --apply
```

The first form is a dry run that prints the number of objects and their total size. `--apply` deletes every key
below `LabG/` of that bucket through the delete gate and prints a summary. The bucket must be `mode: rw`
with a marker that names this site. The command refuses while the store still holds the collection's `index.md` or any of its dataset `.md` files
and `bucket:` names this bucket; the message says which it found. A folder with only data files in it
does not count. If the collection's `index.md` is there but names another bucket, the objects are a leftover copy
(for example after a move) and can be deleted. The `--approved-by` name goes into `storage_audit.jsonl` next to
the time, the bucket and the counts. Turn bucket versioning on (see above) if you want a window in which a
deletion can be undone.

#### What a bucket holds (`holds:`)

A bucket may say what it is meant to hold with `holds: open`, `restricted`, `public` or `any` (the default).
`ant-stack check` and `ant storage check` then warn about a dataset that does not fit its bucket: a restricted
agreement in a bucket marked `open` or `public`, a dataset with `access: public` in one marked `restricted`
(`bucket_holds_mismatch` in `check`). It is a warning only. The curator decides which bucket a collection is in.

#### Keyless containers (host-side sync)

A site can keep every S3 key out of its containers. The containers then serve local files only, and a cron job
on the host, with the keys in a folder only that user can read, pulls the data and checks the copied datasets.
This works with several named buckets and with datasets copied from other sites (since 2.54.1).

**site.yaml** has no `storage:` block and turns S3 off:

```yaml
s3:
  enabled: false
```

`check` then asks for no key files, and does not report collections whose `bucket:` site.yaml does not name
(`bucket_not_configured` is not checked): the buckets live in the host's config.

**The host's anthive.yaml**, in a folder of the run_as user with mode 0700 (here `/etc/anthive-host/`, so
`chmod 700 /etc/anthive-host` and `chmod 600 /etc/anthive-host/anthive.yaml`), names the site's store and
state folder and every bucket, one physical bucket per named bucket and no prefix:

```yaml
# /etc/anthive-host/anthive.yaml (mode 0600, folder mode 0700)
h5adstore: /srv/anthive/h5adstore          # the site's data.h5adstore
state_dir: /srv/anthive/state              # the site's state_dir (the api reads share_status.json there)
datasets_deposit_site_id: intern           # the site's site.name (the bucket markers name it)
api_url: off   # keyless: the host has no route to the api; never fall back to localhost:8080
storage:
  default_bucket: bds-intern
  buckets:
    bds-intern:                            # this site's own bucket
      endpoint: fsn1.your-objectstorage.com
      region: fsn1
      bucket: anthive4a
      mode: rw
      access_key_id: <read-write key id>
      secret_access_key: <read-write secret>
      # use_path_style: true               # MinIO and most self-hosted stores need path-style addressing
    bds-public:                            # another site's bucket, read only
      endpoint: fsn1.your-objectstorage.com
      region: fsn1
      bucket: <that site's physical bucket>
      mode: ro
      access_key_id: <read key id>
      secret_access_key: <read secret>
```

Name every bucket that a collection's `bucket:` or a copy's `source.bucket` names. A bucket the host only reads
needs only a read pair. The host config is not rendered by ant-stack and never enters a container.

It sets `api_url: off` because a keyless site has no listener the host could reach the api through (see "The
rescan" below). Without that line the tools fall back to `http://localhost:8080` (or `rest_api_port`) and send
the site's internal secret there with every rescan, release and restore they ask for, to whatever program
listens on that port of the host. With `api_url: off` (also `none`, or `ANTHIVE_API_URL=off`) no tool calls
the api and none sends the secret; each says once `ant-serve: api_url is off, no rescan/release asked`. The
pull still writes its `--placed-marker` file then, because no rescan was confirmed.

The host config names no library either, which is why the cron job passes `--no-library`. A site that
wants the paper library synced from the host adds `library` and `library_index` (the host paths of
`data.library` and `data.library_index` in site.yaml) and drops the flag.

The rule of one physical bucket per named bucket holds here too, and `ant-stack` cannot check it, because it
never reads this file. `ant storage check` (below) reports a bucket with a prefix
(`bucket_prefix_not_allowed`) and two names for one physical bucket at one endpoint (`bucket_shared_physical`)
as errors and exits 1; `ant storage status` shows them.

**Run every `ant storage` and `ant share` command on the host, with the host config.** On a keyless site,
`ant-stack ingest -- ant storage ...` and `ant-stack ingest -- ant share ...` fail (`bucket_not_configured`,
or "no bucket named ..."): the ingest container gets no bucket when S3 is off. Call the tools from the checkout
on the host instead, as the run_as user. Once, mark the site's own bucket:

```bash
ANTHIVE_CONFIG=/etc/anthive-host/anthive.yaml /srv/anthive/anthive4/bin/ant storage init-bucket bds-intern
ANTHIVE_CONFIG=/etc/anthive-host/anthive.yaml /srv/anthive/anthive4/bin/ant storage check
```

To copy a dataset from another site (see "Sharing a dataset with another site"), check out the owner's
h5adstore repo in any folder of the host (no mount is involved, the tool reads it directly), then:

```bash
export ANTHIVE_CONFIG=/etc/anthive-host/anthive.yaml
/srv/anthive/anthive4/bin/ant share copy GROUP_ID/FILE_ID --from /srv/owner-h5adstore --dry-run
/srv/anthive/anthive4/bin/ant share copy GROUP_ID/FILE_ID --from /srv/owner-h5adstore
/srv/anthive/anthive4/bin/ant share status
```

`copy` commits the copied files in the site's h5adstore repo; push that commit to the repo's remote, or the
cron's `git pull --ff-only` stops once the remote moves on. The copy is served once the next pull has placed its
files and the api has rescanned (see "The rescan").

**The cron job** runs as the run_as user, every hour, with `uv` on `PATH` (see "Run syncs from cron or a systemd
timer"):

```
PATH=<HOME>/.local/bin:/usr/local/bin:/usr/bin:/bin
ANTHIVE_CONFIG=/etc/anthive-host/anthive.yaml

17 * * * *  flock -n /tmp/anthive-sync.lock sh -c 'git -C /srv/anthive/h5adstore pull --ff-only -q; /srv/anthive/anthive4/bin/ops/ant-sync pull --no-library --include-duckdb --include-copies --placed-marker /srv/anthive/state/sync-placed; /srv/anthive/anthive4/bin/ops/ant-share status --write-status; if [ -e /srv/anthive/state/sync-placed ]; then /srv/anthive/anthive4/bin/ops/ant-stack --site /srv/anthive/site.yaml restart api && rm -f /srv/anthive/state/sync-placed; fi' >> /srv/anthive/logs/sync-pull.log 2>&1
```

- `ant sync pull --include-copies` also pulls the datasets copied from another site (a `source:` block in the
  `.md`): their `.duckdb`, `.h5ad` and sidecar parquets, from the owner's bucket named in `source.bucket`. Each
  duckdb is checked against `source.duckdb_sha256` or `source.duckdb_etag` and each h5ad against
  `source.sha256`, before the download and on the downloaded bytes. What happens to a file the owner changed
  since the copy depends on what this site holds. A site that holds the file the copy recorded keeps it, and the
  pull prints `[CHANGED] <file>: the owner changed it since the copy ...; the copy keeps its file; run ant share
  copy --update <db_id> --from <owner checkout>`. That is advice: the exit status stays 0, and the `Copies:`
  summary line counts it as `changed at the owner=N`. A site without the file (a new copy, or a file that was
  lost) does not get the changed one: the pull prints `[REFUSED] ... ant share copy --update ...`, places
  nothing of that dataset and exits 1, and the copy stays unavailable. After `ant share copy --update` the next
  pull replaces the file. Files are written to a temporary name and renamed into place, so a hard link of the old
  file elsewhere keeps its bytes. Nothing is ever written to the owner's bucket. Without the flag copies are
  skipped, as before. Leave out `--include-duckdb` on a `sync_policy.mode: priority` site. Copies are pulled
  whole, outside the priority budget.
- A bucket the pull cannot list (a revoked or wrong read key, an endpoint that does not answer) is skipped with
  one line, `[ERROR] bucket <name>: cannot list it, forbidden (SignatureDoesNotMatch); skipped`, and the run
  exits 1. The other buckets, the site's own data among them, are still pulled. A read-only bucket that no
  collection of the store names is not listed at all.
- `ant share status --write-status` probes the owner's buckets and writes the result to
  `<state_dir>/share_status.json` (key `share_status_file`, env `ANTHIVE_SHARE_STATUS_FILE`), atomically. The file
  holds per copy its store path, ids, the owner site and named bucket, the probe outcome (`ok`, `missing`,
  `forbidden`, `unreachable`), the deviations and the time of the check; never an endpoint, a physical bucket or a
  key. The api, which cannot probe, shows these deviations to admins in `data_location`, with
  `source_check: {"from": "host", "checked_at": ..., "probe": ...}`. It reads the file at each catalogue scan and
  takes a changed file within about 30 seconds without a rescan. A file whose `checked_at` is more than two days
  old (the time of the check written inside it, not the file's modification time), or one it cannot read, is
  ignored with one line in the api log. The command exits 1 when a copy has a problem (an access more
  open than the owner's), as `ant share status` does. `ant-stack check` reads the same file on a keyless site
  with copies and passes its deviations on as advice (`source_data_changed` and the others); it warns
  `share_status_missing` when there is no file or a copy is not in it, `share_status_stale` when its
  `checked_at` is more than two days old (copying or touching the file does not make it fresh) and
  `share_status_unreadable` when it cannot be parsed. None of these stops `check` or
  `up`.
- **The rescan.** The pull cannot ask the api to rescan on a keyless site, and it prints
  `ant-serve catalog refresh: skipped (api_url is off)` after it placed a `.duckdb`. An api that answers but
  refuses the internal secret shows as `WARNING: the api at <url> refused the internal secret (HTTP 401)`,
  which is a different problem from `skipped (ant-serve not reachable at <url>)`. The host could reach the api only through
  Caddy's tools listener, and a keyless site has none: `up` publishes it only for dataset deposits and
  artefacts, and both need S3 (`check` refuses them with S3 off, `deposits_need_s3` and `artefacts_need_s3`).
  New copies and updated files are served only after a catalogue scan; the deviations need none. So the job
  restarts the api, which scans at start, but only when the pull placed something: `--placed-marker FILE`
  makes `ant sync pull` write FILE when it placed, replaced or removed a served file and the api did not confirm
  a rescan. The job restarts the api when the file is there and removes it after a successful restart, so a
  failed restart is tried again next hour. Restarting every hour would also restart the api's cache warm-up
  every hour. `ant-stack` needs `--site` here (or `ANTHIVE_SITE=/srv/anthive/site.yaml` in the crontab), because
  cron starts in the home folder, and the run_as user needs access to Docker (membership of the `docker` group,
  or a rootless Docker of that user), like every `ant-stack` command. Instead of a restart an admin can ask for
  a catalogue scan by hand with `POST /api/admin/rescan` (signed in as an admin).

Until the first pull has placed a copy's duckdb, the api lists the copy as unavailable (`forbidden`).

### Sharing a dataset with another site

One site (the owner) holds a dataset's data in its bucket. Another site (the reader) can show the same dataset
without copying the data: it copies the dataset's `.md` and `.h5ad.mus` (and the collection's `index.md`) and
reads the DuckDB from the owner's bucket with a read key. The data stay the owner's. Nothing is refreshed
automatically, and the copy gets no caveat and no version bump on either side.

**On the owner site.** Name the sites that may copy a dataset in its `.md`, or in the collection's `index.md`
for all its datasets (the dataset's own list wins, also when empty):

```yaml
share_with: [intern]        # site names, the writer names in the bucket markers
```

The collection must say which bucket it is in (`ant storage stamp`), the bucket must have a marker, and the
reader's read key must be able to read it. `ant sync push` uploads the `.h5ad.mus` of every dataset with a
non-empty `share_with` whenever it differs from the copy in the bucket, so the bucket always holds the current
terms. Run it before the reader copies.

**On the reader site.** A keyless reader (S3 off in site.yaml) skips the secrets and `s3.api_access` steps of
this paragraph and runs `ant share` on the host with its host config; see "Keyless containers (host-side sync)".
Otherwise, name the owner's bucket in `storage:` with `mode: ro` and put its read pair in
`<state_dir>/secrets/s3_<name>_read_access_key_id` and `s3_<name>_read_secret_access_key`. The reader's api reads
the owner's bucket, so set `s3.api_access: read` (the api then gets the read pair of every bucket) and put a read
pair in the secrets for every bucket of the site, its own default bucket too; without them `check` stops with
`bucket_key_missing`. Without `s3.api_access: read` a copy is listed as unavailable (`forbidden`) and `check`
says so. Check out the owner's repo where the ingest container can see it: a folder listed in `data.extra_mounts`
(mounted at the same path, so `--from /srv/intern/h5adstore` if `extra_mounts: [/srv/intern/h5adstore]`), or a
folder below `state_dir`, which the container sees as `/var/lib/anthive/...` (a checkout in
`<state_dir>/owner-h5adstore` is `--from /var/lib/anthive/owner-h5adstore`). Then:

```bash
bin/ops/ant-stack ingest -- ant share copy GROUP_ID/FILE_ID --from /path/to/owner/h5adstore --dry-run
bin/ops/ant-stack ingest -- ant share copy GROUP_ID/FILE_ID --from /path/to/owner/h5adstore
bin/ops/ant-stack ingest -- ant share status
```

`copy` refuses when `share_with` does not name this site, when the bucket is not configured here, when the
owner's `.h5ad.mus` in the bucket is not the one in the checkout (ask the owner to push), or when the dataset or
the collection's group id clashes with one of this site's. It writes the files, adds a `source:` block to the
copied `.md` and commits them by path. `--no-commit` leaves the commit to you. The api lists the copy, an update
or a changed owner only after a catalogue scan: run `bin/ops/ant-stack restart api` (or, as an admin,
`POST /api/admin/rescan`). The `.md` gets these keys:

```yaml
source:
  site: anthive               # the owner site (the writer in the bucket marker, or --site)
  db_id: ABC/DEF              # the id at the owner
  bucket: bds-public          # the owner's bucket, as named on this site
  copied: 2026-12-20
  access: internal            # the owner's access when copied
  sha256: <h5ad sha256>
  duckdb_etag: <etag>         # of the duckdb in the bucket when copied
  md_sha256: <sha256>         # of the owner's .md and .h5ad.mus when copied
  mus_sha256: <sha256>
```

Terms and access that the owner sets in a folder `.env` are written into the copy's `.h5ad.mus`, so the copy is
self-contained. A copy never carries `share_with`.

**What the reader may and may not change.** The data are the owner's. Every tool that changes data refuses a
copy with "copied from site <x>; change it there", before it opens a file: `ant sync push`, ingest, merge-pending,
`ant score`, `score-ext`, `ucell`, `starcat`, `annotate`, obs-column and DE deposits, artefacts of dataset scope,
and the annotation and DE writers. ant-serve answers its write routes with 409 `copied_dataset`. `ant md` and the
metadata editor refuse the owner's fields (`agreement`, `agreement_ref`, `owner`, `license`) and `access`
unless it becomes stricter than `source.access`. Presentation (title, description, caveats, `api:`, top
categories, default layer) is the reader's own and stays when a copy is updated. The reader's `api:` facet
mapping does not rebuild views inside the owner's DuckDB.

**Never pull a copy.** The reader reads the owner's bucket and does not hold the owner's data. `ant sync pull`
leaves copied datasets alone (priority mode and `--include-duckdb` too) and prints `SKIP <collection/dataset>:
copied from another site` for each. A `.duckdb` placed in a copy's folder by hand does not make it an own
dataset: the `.md` `source:` block decides, so the copy keeps its `served_from`, its deviation checks and its
refusals (`POST /admin/refresh-views` answers 409 for it).

The one exception is a site whose containers hold no S3 key (see "Keyless containers (host-side sync)"). Its
api cannot read the owner's bucket, so the host's cron pulls the copy's files with `ant sync pull
--include-copies`, checked against the `source:` block, and never places a file the owner changed since the
copy. The copy stays a copy: same `source:` block, same refusals, nothing pushed back.

**Access.** A copy may be stricter than the owner's `access` and never more open. `ant md-check` reports a
more open copy as `copy_access_more_open` and `ant-stack check` stops on it.

**Deviations.** At each catalogue scan ant-serve compares a copy with the owner's objects in the bucket (a HEAD
of the duckdb and the h5ad, one small GET of the `.h5ad.mus` cached by its ETag). A difference is a warning,
shown to admins and in `ant share status` and `ant-stack check`:

| Id | Meaning | What to do |
| --- | --- | --- |
| `source_data_changed` | the duckdb or h5ad in the bucket is not the one copied | `ant share copy --update` when you want the new data's metadata |
| `source_terms_changed` | agreement, owner, license or access at the owner differ from the copy | `copy --update` (a stricter reader `access` is kept) |
| `source_annotation_differs` | the owner's annotation (organism, tissue and so on) differs | `copy --update` |

`ant share copy --update ID --from <checkout>` shows a diff, keeps the presentation fields unless `--replace` is
given, takes a new `bucket:` from the owner's `index.md` (siblings in the collection are listed) and keeps a
stricter `access`. `--dry-run` shows the plan only.

**A copy that cannot be read.** The dataset list comes from the `.md` files and their `locate` keys; nothing
lists the buckets. A copy whose object is missing, whose endpoint does not answer, or whose key is refused stays
in the list with `available: false` and `unavailable_reason` (`missing`, `unreachable`, `forbidden`; `forbidden` is also what a site without `s3.api_access: read` shows). Its data
routes answer 503 with `Retry-After`, and it comes back at the next catalogue scan once the object is
readable. An own dataset with no duckdb anywhere is still left out of the list, as before; one whose endpoint
is down is listed as unavailable.

**What users see.** `/databases` and `/databases/{id}/info` carry `served_from` (`{"site": "<owner>"}` for a copy,
absent otherwise), `available` and `unavailable_reason`. Admins also get `data_location`: `bucket`, `mode` and
`source_deviations` on a site whose api reads the buckets. On a keyless site the api knows no bucket, so
`bucket` and `mode` are absent and `data_location` holds `source_deviations` and `source_check` only (the
deviations come from the host's check; `source_check` says when it ran and what the probe found). No endpoint,
physical bucket or prefix is shown to anyone else. The MCP tools say
"data held by site <owner>" for a copy.

### A mirror with a hand-picked subset (symlinked stores and library)

A public mirror can serve a few curated datasets and papers that physically
live in another site's stores. Make the mirror's `h5adstore` and
`library/papers` folders of symlinks to the other site's files, and list
the folders the links point into under `data.extra_mounts`:

```yaml
data:
  h5adstore: /srv/mirror/h5adstore          # .md/.h5ad/.duckdb symlinks into /srv/intern/h5adstore
  library: /srv/mirror/library              # papers/<folder>/<citekey>.md + .pdf symlinks into /srv/intern/library
  library_index: /srv/mirror/library_index  # this site's OWN index, see below
  extra_mounts: [/srv/intern/h5adstore, /srv/intern/library]
  readonly: true
auth:
  mode: none
s3:
  enabled: false
```

Rules and limits:

- With `auth.mode: none` only `access: public` datasets are served (see
  "Internal datasets"); `ant-stack check` lists how many of the linked
  datasets are hidden. Link only public datasets into a public mirror anyway:
  the files are readable on the host.

- `extra_mounts` are absolute host paths, mounted **read-only at the same
  path** into api, web, mcp and ingest. `ant-stack check` fails when one does
  not exist or is inside (or contains) `state_dir`, and warns when it
  overlaps another mount or when a symlink in the stores or the library
  points outside every mounted path (it would dangle in the containers).
- A library that is not a git checkout works read-only. Leave
  `services.paper_upload` off (uploads answer 503) and do not set
  `library.deploy_key`. No git command is ever run in a folder without its own
  `.git`, not even when it sits inside another repository; `ant-stack
  publish-library` refuses it. The api notices added, removed or replaced
  record files within about 30 s (or on `POST /admin/rescan`), not only git
  commits. A record symlink whose target is gone is listed as an error in
  the admin `/library/status`; a PDF symlink that dangles counts as "no PDF".
- **The site builds its own literature index** from its own PDFs, never the
  shared one:

  ```sh
  bin/ops/ant-stack ingest -- ant lib-index --library /srv/mirror/library \
      --out /srv/mirror/library_index/library_chunks.parquet
  ```

  Nothing in `ant-stack` fetches the index: only `ant sync` does, and it
  needs an `s3:` block, which a site with `s3.enabled: false` does not get.
  On a site that does have S3 but selects its own papers, set
  `library.index_pull: false`. The api reads only `data.library_index`, and
  literature search answers only for papers that are in the site's own
  library, so passages of other papers could not appear even from a stray
  index.
- **Papers the site does not hold are invisible.** A `papers:` link on a
  dataset or collection to a citekey that is not in this site's library is
  dropped on every surface: dataset and collection pages, paper lists,
  `GET /databases/{id}/papers`, `/databases/{id}/context`, `related` lists,
  BibTeX and the MCP tools show nothing about it (no placeholder, citekey,
  title or metadata). Only admins see the list, in
  `GET /library/status` as `unresolved_references`; with `auth.mode: none`
  there are no admins, so nobody does. `ant lib-check` on the host still
  reports them.

### A public mirror: switch off facets, caveats, API pages, MCP and JupyterLite

A public read-only site (for example a data website with `auth.mode: none`)
can leave out parts of the web UI with the `ui:` block. Every switch is
`true` by default, so an existing site changes nothing:

```yaml
auth:
  mode: none
ui:
  facets: false      # Facet tabs, /facets pages, facet DE on gene and gene set pages, per donor plots, facet help
  caveats: false     # Caveats tab and caveat markers (see the warning below); serious: only the serious ones
  api: false         # API page, API links, code snippets and notebook buttons
  mcp: false         # MCP account page, MCP links and MCP help; no mcp service
  jupyter: false     # JupyterLite: no notebook buttons or links, /jupyter/ answers 404 (since 2.47.1)
services:
  mcp: false         # say so here too; ui.mcp: false wins anyway
```

What each switch does:

| Switch | Gone from the web UI | Closed on the server |
| --- | --- | --- |
| `ui.facets: false` | the `facets` menu entry, the Facet tab group (Facet, Gene, GS) of the dataset page, the Facet DE tab of gene and gene set pages, the "facet" label on `ant_*` column names, facet sections, topics and glossary terms on the help page | `/facets`, `/facets/<name>` and the per donor plot pages answer 404. The REST API keeps its facet endpoints (`/api/facets/...`, `/api/databases/<id>/facet-tests`) for vark and pyvark |
| `ui.caveats: false` | the Caveats tab of the dataset page, the caveat mark in collection lists, the caveat button of plot pages, the caveats topic on the help page | nothing: the REST API and MCP still return caveats (`/api/databases/<id>/info`, `get_dataset_context`) |
| `ui.caveats: serious` (since 2.47.1) | caveats of level low and medium that record no known defect (notes, small n, missing metadata, donor overlap, derived from); the Caveats tab, the markers and the plot button stay for caveats of level high and for known defects (contamination, ambient RNA, integration artifacts, wrong gene names) | nothing: the REST API and MCP still return every caveat |
| `ui.api: false` | the API entry in the user menu, the changelog link of the version button, the notebook buttons, the REST API and notebook links on the about page, the programmatic access section of the help page | `/api-guide` answers 404; `/api/docs` and `/api/redoc` answer 404 to visitors who are not signed in. The REST API itself, `/api/openapi.json` and `/api/version` stay: the web UI calls the API from the browser, and the notebooks, vark and pyvark need it. JupyterLite (`/jupyter/`) is still served unless `ui.jupyter: false`; nothing on the site links to it |
| `ui.mcp: false` | the "Connect an MCP client" menu entry and every mention of MCP on the help, about and API pages | `/account/mcp` answers 404, the API reports MCP links as disabled, the mcp container is not started (even with `services.mcp: true`) and `/mcp` answers a JSON 404 |
| `ui.jupyter: false` (since 2.47.1) | the notebook buttons of plot and dataset pages, the notebooks link of the about page, the JupyterLite passages of the help and API pages | Caddy answers `/jupyter` and `/jupyter/...` with 404 (`stack/caddy/jupyter.caddy` from `config/caddy-jupyter.off`): the JupyterLite build is not served at all. `/api/notebook/...` (the notebook files the API generates) stays |

> **Caveats carry data-quality warnings.** They record curation decisions and
> known defects of a dataset (for example a broken embedding or contaminated
> cells). With `ui.caveats: false` visitors of the site see the data without
> those warnings. `ant-stack check` prints a warning when the switch is off.
> `ui.caveats: serious` is the middle way for a public site: the warnings that
> change how data may be used stay visible, the curation notes do not.

`ant-stack check` lists the parts that are off (`ui: switched off: ...`) and
the plan shows them on the `ui off` line. After a change, `ant-stack up`
recreates the web, api and mcp containers with the new config.

### Open one collection at / (since 2.48.0)

A site built around one study can open that study's collection page, with
the text of its `index.md`, at `/` instead of the front page:

```yaml
site:
  home_collection: Sierksma2025   # a collection folder of the h5adstore, or its group_id
```

The front page stays reachable at `/home` (and through the search field in
the top bar), the collection list at `/collections`, and the `home` link of
the top bar goes to `/`. A visitor who may not see that collection (an
internal collection and a visitor who is not signed in) gets the front page;
so does everyone when the name is not in the catalogue, and the web log then
says so once. `ant-stack check` says what `/` opens and warns when the store
has no collection of that name. The setting reaches `anthive.yaml` as
`web_home_collection` (environment variable `ANTHIVE_WEB_HOME_COLLECTION`).
Without it nothing changes: a visitor who can see exactly one collection is
still taken straight into it.

### The dataset journal (since 2.49.0)

Every site keeps a journal per dataset, collection, gene set, facet and
artefact (`doc/DESIGN_dataset_journal.md`): notes people write, reports of
data errors, annotation concerns and data requests with a status, events
(new dataset versions, artefacts made from a dataset, use declared by vark or
pyvark) and a record of every download of an h5ad, static file or artefact.
It is on by default and needs nothing new: one SQLite file,
`<state_dir>/journal.sqlite`, written by the api. Notes need a login; with
`auth.mode: none` only anonymous download counts are kept.

Download records name the user who downloaded. Ordinary users only see
counts; admins and the dataset's depositor see the names. Say this in the
site's privacy notice, and set how long the records are kept:

```yaml
journal:
  enabled: true                  # false switches the journal off, download counts included
  download_retention_days: 730   # older download records are deleted once a day (0 keeps them)
  triage_groups: [admins, curators]   # may set a report's status; the dataset's depositor may too
```

`max_body_chars` (10000, the longest note in characters, at least 100) and
`writes_per_minute` (30) are the other keys.
`ant-stack check` and the plan print one journal line. The block reaches
`anthive.yaml` as `journal:` (environment variables `ANTHIVE_JOURNAL_ENABLED`,
`ANTHIVE_JOURNAL_DB`, `ANTHIVE_JOURNAL_DOWNLOAD_RETENTION_DAYS`). The journal is
per site: two sites serving the same dataset have separate journals.

### Run syncs from cron or a systemd timer

`ant-stack` and `ant-sync` start with `#!/usr/bin/env -S uv run ...`, so
`uv` must be on `PATH`. The installer puts it in `~/.local/bin`, which cron
(`PATH=/usr/bin:/bin`) and systemd services do not search; the job then fails
with `env: 'uv': No such file or directory` before any anthive code runs.
Set `PATH` in the crontab or the unit, as the templates do:

| Job | Templates in `config/examples/` |
| --- | --- |
| `git pull` of the h5adstore, then `ant-stack ingest -- ant sync pull` (metadata, data, library PDFs, `_facet_tests/`); **every hour** is the recommended interval, so datasets the ingest watcher publishes reach this site within the hour | `anthive-sync.cron.example`, `anthive-sync.service.example` (+ a timer like the next row) |
| `ant-stack publish-library` | `anthive-publish-library.{cron,service,timer}.example` |

`ant-stack check` prints where `uv` is and which directory cron needs on
`PATH`, and warns when `uv` is not found at all. Alternatively call uv by its
absolute path (`/home/you/.local/bin/uv run --script <repo>/bin/ops/ant-stack ...`), or prefix
the command with `bin/ops/ant-cron-run`, which adds the usual uv folders to
`PATH` and, when uv is still missing, prints that plainly and exits 127.

### The S3 ingest watcher (not in the compose stack yet)

`ant ingest-watch` (the S3 watch route of `doc/DATASET_INGESTION.md`) has no compose service and no
`site.yaml` key yet. With `services.dataset_deposit` on (since 2.46.0), start it with
`ANTHIVE_INGEST_STATE_DIR=<state_dir>/ingest` so the api and the watcher share the deposit state. It runs on the dev box as its own systemd unit
(`config/examples/anthive-ingest-watch.service.example`), off unless `ingest_watch.enabled: true` in that
host's `anthive.yaml`. Container sites receive what it publishes the usual way, through S3:
`ant-stack ingest -- ant sync pull --include-duckdb '<Group>/*'` and a rescan. All its paths already resolve
through `lib/config.py` (`ingest_state_dir`, `ingest_work_dir`, the store), so a later compose service only
needs the store mounted read-write, the state and tmp dirs, and the ingest S3 keys.

A watcher can also run on one host for a site whose api runs on another host (a keyless site the watcher host
cannot reach, since 2.54.2). Its own `anthive.yaml` sets `api_url: off`, `ingest_watch.served_elsewhere: true` and
`ingest_watch.store_git_push: true`, with its own state dir and a checkout of that site's h5adstore whose branch
has an upstream the site pulls from. The watcher then calls no api, records each dataset as not checked for
served, and deletes incoming objects only after the catalog copy is verified and the store commit is pushed; the
site picks the dataset up with the hourly `git pull`, `ant sync pull` and rescan of "Keyless containers (host-side
sync)". It refuses to start when an api is named or the push is off. Details in `doc/DATASET_INGESTION.md`, "A
watcher for a site on another host".

### Upgrade to a new release

```sh
cd /srv/anthive/anthive4
git fetch --tags
git checkout vX.Y.Z             # the new release
nano site.yaml                  # images: tag: X.Y.Z
bin/ops/ant-stack check         # flags new settings the release needs
bin/ops/ant-stack pull
bin/ops/ant-stack up            # right after pull
```

Run `up` right after `pull`. Since 2.46.1 `pull` and `check` only stage
the new config (`stack/staging/`) and `up` applies it together with the
new images. Before 2.46.1 `pull` and `check` wrote the new release's
config into the running stack at once, and an old api that restarted
before `up` stopped with "Unknown configuration parameters"; since 2.46.1
the api, web and mcp containers also only warn about keys they do not know
(except in `auth`, `s3`, `sync_policy` and the access settings, which are
always checked strictly). Users, passwords, MCP links and caches live in `state_dir` and carry
over. To go back, check out the old tag, put the old image tag back and run
the same two commands.

#### What changed in recent releases (read when upgrading an older site)

Read every entry between your current version (top-right of the site, or
`curl -sk https://<site>/api/health`) and the new one.

| Release | What it means for an existing site | Action |
| --- | --- | --- |
| **2.37.2** | Images are published only on the KU Leuven GitLab registry. Sites set up earlier may still point at `codeberg.org/mfiers`, which no longer has images. | in `site.yaml`: `images: registry: registry.gitlab.kuleuven.be/bdslab/anthive/anthive4` |
| **2.38.0** | Several named MCP links per user. Existing links keep working (migrated and named "default"). New "Report an issue" link in the user menu. | optional: `site.issue_tracker_url` (empty hides the link) |
| **2.39.0** | Paper library and literature search (REST, MCP tools, prompts). Without the library the site works as before. New front page. | optional: add the library, see below |
| **2.40.0** | Paper upload through the API and MCP, two-way library sync, version button in the top bar. Uploads are off by default. | optional: `services: paper_upload: true` (see "Let people add papers") |
| **2.40.1** | Paper PDFs moved from `*/static/` into the paper library (and deleted there on S3); new Papers tab, paper pages and Library page. | after `ant sync pull`, delete old local copies: `find <h5adstore> -path '*/static/*.pdf' -not -path '*/_*' -delete`; add the library if you have not (below) |
| **2.40.2** | Client setup guide for 22 AI clients on GitLab (`doc/MCP_CLIENTS.md`); the help page links to the GitLab docs. | optional: `site.docs_base_url` to point the help links at your own docs |
| **2.41.0** | Secrets reach only the containers that use them: S3 keys go to the ingest container alone, api and mcp no longer see `state_dir/secrets`. `library.s3_autopush` is off by default; papers are published from the host with `ant-stack publish-library`. Caddy believes `X-Forwarded-*` from private addresses when `tls.mode` is off, which fixes Authelia behind a TLS proxy. `ant-stack pull` now pulls the tag in `site.yaml`. In the library, the per-paper access and LLM fields (`anthive_access`, `anthive_llm`) are gone: everyone with site access sees the whole library, and snippets go to the AI providers of connected clients. Role defaults to `background`; document types; `papers/proposals/`; uploads answer 503 `disabled` when the library is read-only and are hidden from non-uploaders. Expression layers are read relative to each `.duckdb`, so stores that moved or were renamed work again. | read "Upgrading to 2.41.0" below; before upgrading, check that nothing in the library must stay hidden from people who can sign in (move it out of the library); `ant lib-check` warns about leftover fields |
| **2.42.0** | Hybrid literature search keeps paraphrase matches; upload index status lists the queue; help page quick start; one-paste setup prompt on the MCP page; MCP snippets use a per-site connection name. | none: set `images: tag: 2.42.0`, `ant-stack pull`, `ant-stack up` (from 2.40.x, first follow "Upgrading to 2.41.0") |
| **2.42.1** | A running server picks up records and a literature index that a sync changed on disk (within about 30 s). Needed on the site that publishes the index and on sites that download it. | none: set `images: tag: 2.42.1`, `ant-stack pull`, `ant-stack up` |
| **2.43.0** | Facet test engine v2: partial-conjunction replication, `apoe_carrier` renamed `apoe4_carrier` (the old name stays as an alias), dataset versions. | `git pull` the h5adstore, then `ant sync pull`; set `images: tag: 2.43.0`, `ant-stack pull`, `ant-stack up` |
| **2.44.0** | (1) **Facets**: `ant sync pull` now also brings `_facet_tests/` (the facet test results the API serves; logs and scripts stay out), and the h5adstore repo has many changed `.md` files (facet layer metadata, lineage fields). (2) **Mirror sites with symlinks**: new `data.extra_mounts` bind-mounts folders read-only at the same path into api, web, mcp and ingest, so symlinks from your stores into another site's stores resolve in the containers; `ant-stack check` validates them and warns about symlinks that would dangle. (3) **Hidden paper links**: on every site a `papers:` link to a citekey that is not in the site's own library is hidden everywhere (web, REST, MCP, BibTeX); `GET /library/status` shows `unresolved_references`, issue texts and paths to admins only (on `auth.mode: none` to nobody), non-admins get counts (`n_errors`, `n_warnings`). (4) **Library**: a plain, non-git library of symlinked records works read-only (no git is run in it); `file not found` warnings are computed from the disk on each call and no longer outlive the PDF's arrival; a symlinked record whose target is gone is an error entry, not a crash. (5) **Own literature index**: new `library.index_pull` (default true); `ant sync` never downloads the shared index when `s3.enabled` is false or `library.index_pull: false`. (6) **Facet engine v3 and help API**: facet scopes, new facets and exclusions, per-cell-type clusters, faster facet endpoints; `GET /api/help` and the MCP `explain` tool serve plain-language explanations; facet results are published by `ant sync push` and pulled by `ant sync pull`. (7) **Cron and systemd**: new `config/examples/anthive-sync.{cron,service}.example` set PATH for uv; `ant-stack check` says where uv is and warns when it is missing. | none required. `git pull` the h5adstore, then `ant-stack ingest -- ant sync pull` for `_facet_tests/`. Set `images: tag: 2.44.0`, `ant-stack pull`, `ant-stack up`. Optional: `data.extra_mounts`, `library.index_pull`; cron jobs: add `PATH=$HOME/.local/bin:...` (see "Run syncs from cron or a timer") |
| **2.45.0** | (1) **Internal datasets need a login**: datasets that are not `access: public` (also those without an `access` value) are hidden from callers without an identity: absent from every listing, 404 on their routes (new `auth.internal_requires_auth`, default true; see "Internal datasets"). Sites with a login see no change; on `auth.mode: none` internal datasets disappear, and a `trusted-proxy` site behind a vhost without a login must drop the `Remote-*` headers there. (2) `X-Remote-User` / `X-Remote-Groups` are ignored everywhere and dropped by the Caddy snippets. (3) Cache, index and rescan routes (`/admin/*-cache/*`, `/admin/*-index/*`, `/admin/api-config/*`, `POST /genesets/rescan`, `/module-variability/rescan`, `/catalogs/rescan`) need an admin, a host-local tool or the internal secret; other signed-in users get 403. (4) The web, mcp and api containers must run the same release (the web now forwards the visitor's identity to the api). (5) **Cache warm-up**: after a start the api fills the facet caches for signed-in and anonymous visitors, per-donor values and the gene set rank tables in the background (new `warmup` block of anthive.yaml, default on; see "Cache warm-up after a start"). The first start builds the rank tables (up to a minute per dataset with scores, one at a time). | `ant-stack check` (it prints how many datasets are internal and who sees them, and warns only for `internal_requires_auth: false` or `trusted-proxy`), set `images: tag: 2.45.0`, `ant-stack pull`, `ant-stack up`; then `ant-stack restart api web mcp` (2.45.0's `up` does not recreate them when only the config changed; fixed in 2.45.1). If your upstream proxy sends identity as `X-Remote-*` only, switch it to `Remote-User` / `Remote-Groups`. If you copied an nginx vhost from `config/examples/`, add the new `proxy_set_header ... ""` lines (the public vhost must drop `Remote-*`). Scripts that call the rescan routes need an admin account. |
| **2.45.1** | Fixes in `ant-stack`: `up` recreates api, web and mcp when their rendered config or secrets changed (before, a changed `auth.internal_requires_auth` or `auth.mode` did not take effect until a restart); `restart` takes several services; `passwd` without a terminal points to `--password`; `check` labels Caddy's in-container listener, prints the published host address and always prints the internal dataset count; `ant-stack logs api` shows the warm-up progress. | set `images: tag: 2.45.1`, `ant-stack pull`, `ant-stack up` |
| **2.46.0** | Dataset deposits through the API: signed-in members of `datasets.upload_groups` get presigned uploads into the S3 watcher's incoming prefix and follow their deposit in the API (and two read-only MCP tools). Off by default; nothing changes for a site that leaves it off. `ant sync push` now sets `x-amz-meta-sha256` on uploaded `.h5ad` objects. | optional: `services: dataset_deposit: true`, the `datasets:` block, a presigning key pair and the watcher on the host (see "Let depositors add datasets"); `ant-stack check`. The primary site, once, for metadata-only updates of datasets pushed before: `bin/ops/ant-stack ingest -- ant sync stamp-sha256 --dry-run`, then without `--dry-run` |
| **2.46.1** | Fixes. (1) `ant sync pull --dry-run` changes nothing on every path (before, with `--include-duckdb` or `--only` it downloaded and overwrote files); `ant sync push --dry-run` exists. (2) `sync_policy.mode: priority` pulls each kept dataset with its layer, DE and score parquets plus the shared indexes, caches, `_facet_tests/` and `static/`, never `.h5ad`; `--include-duckdb` no longer bypasses it. (3) `pull` and `check` stage the rendered config, `up` applies it; the api warns about unknown config keys instead of stopping. (4) `check` counts datasets like the api (store-root documents and `static/*.md` are not datasets) and says "no datasets yet" for an empty store. (5) Facet routes answer 503 `warming_up` with `Retry-After` while the start-up warm-up builds their caches, instead of blocking for a minute; the web says "warming up, try again in a minute". (6) `publish-library --s3-host-config <path>`; it says "records: up to date" when there was nothing to push. (7) Deposit watcher: `ant-stack watch`, a watcher config with host paths (`config-path --role watcher`), the api reachable through Caddy's tools listener on `127.0.0.1:<ports.tools>`, and the full command in `check`. (8) `POST /api/me/mcp/links` also accepts `{"name": ...}`. | `git checkout v2.46.1`, set `images: tag: 2.46.1`, `ant-stack check`, `ant-stack pull`, then `ant-stack up` at once. A priority site: replace any `ant sync pull --include-duckdb` in cron with `ant sync pull` (add `--evict` if wanted), try it with `--dry-run`. A deposit site: replace the watcher's `ANTHIVE_CONFIG=... --role ingest` setup with `ant-stack watch` (`config/examples/anthive-ingest-watch-stack.service.example`); `up` publishes `127.0.0.1:8079` (`ports.tools`). A site with S3 keys only on the host: replace the two-step library publishing with `publish-library --s3-host-config <path>`. |
| **2.46.2** | Security and scratch-site fixes. (1) The Caddy access log no longer writes the presigned query (signature) of a download redirect. (2) Validators refuse values with a trailing newline. (3) `check` refuses unknown keys in the `auth`, `tls`, `ports`, `s3`, `services`, `datasets` and `data` sections of `site.yaml` and warns about unknown keys elsewhere, with the closest known key. (4) An invalid rendered config is one `PROBLEM` line; `ant sync` with an unreachable S3 endpoint says so in one line. (5) The MCP instructions name `<public_url>/mcp`, not the container listener. (6) The deposit watcher gives up a listing of an unreachable endpoint within about a minute and logs every failed attempt; a second SIGTERM stops it at once. `ant-stack watch` prints the command it runs. | Fix every `site.yaml: unknown key` that `check` reports (typos there were silently ignored before), then `ant-stack pull` and `ant-stack up`. |
| **2.46.3** | JupyterLite works again. The `Getting_Started` notebook failed at its first cell (`No module named 'requests'`) and the bundled Python client was pyvark 0.9.0; it is now 0.11.0, and the dataset and plot notebooks no longer install an old pyvark from PyPI. No API or configuration change. | `ant-stack pull` and `ant-stack up`. Optionally run `make test-live-site URL=<public_url>` from a checkout of v2.46.3 to confirm JupyterLite after the login. |
| **2.46.4** | `ant-stack ingest`, `publish-library` and `watch` apply their own config before they run. In 2.46.1 to 2.46.3 S3 keys written after `init` stayed staged, and the first `ant-stack ingest -- ant sync pull` failed with `s3.access_key_id is not set`. No API change. | `ant-stack pull` and `ant-stack up`. (The workaround on older releases is `ant-stack render` after writing the key files.) |
| **2.46.5** | `ant sync pull` fixes, found on a priority slave. (1) Only catalogued datasets are pulled (a `.md` in the h5adstore checkout, no `.inactive`, not in a `_` folder), on every path; S3 objects without their `.md` are listed as "on S3 but not catalogued (retired?)" with sizes and left on S3. Before, a priority site planned to download every retired `.duckdb` (about 40 GB on the intern site). (2) The glob filter (`ant sync pull 'Francken2026/*'`) now holds under `sync_policy.mode: priority`; it was ignored. (3) Same-size files with the same content (S3 ETag, or `x-amz-meta-sha256`) are never downloaded again, only their mtime is realigned; before, a priority site re-downloaded small `_facet_tests/` and cache files whenever their S3 copy had been re-uploaded, and the generic slave pull re-downloaded every same-size file on every run. A file that does differ is listed with the reason before it is overwritten. No API change. Also new: New `ui:` block in `site.yaml` (`facets`, `caveats`, `api`, `mcp`, all `true` by default) to switch parts of the web UI off on a public mirror; each switch also closes the pages it hides. `ui.mcp: false` stops the mcp service and Caddy answers `/mcp` with a JSON 404 (also when `services.mcp` is false; before, `/mcp` gave a 502). See "A public mirror: switch off facets, caveats, API pages and MCP". Faster restarts: the facet results are cached on the scratch disk (parquet and JSON, no pickle) and module rank tables no longer pause after cache hits, so a restart with unchanged data finishes its warm-up in about 30 s instead of about 3 minutes; the first start after the upgrade rebuilds the caches once. | `git pull` the h5adstore, then `ant-stack pull` and `ant-stack up`. Try `ant-stack ingest -- ant sync pull --dry-run` and review the "not catalogued" list (restore a `.md` for anything that should still be served). A public mirror may add the `ui:` block. |
| **2.47.0** | (1) **Artefact store**: versioned analysis files of datasets and collections (DE tables, figures, tables, notebooks, reports, models), read routes under `/api/artefacts`, the Artefacts tab, MCP tools; artefact and collection deposits are OFF until `artefacts.enabled: true`; the 2.46 DE-only deposit becomes an alias of a `de_table` artefact until 2.48.0; versions are purged in two stages (soft purge, unpurge, admin delete). `ant sync push` never uploads `static/artefacts/`; `ant sync pull` brings inline files and previews. (2) **Obs-columns deposits**: dataset uploaders add obs columns to a published dataset from one TSV (needs `services.dataset_deposit: true`); the columns are served at once, and the watcher merges pending columns into a new h5ad version between 01:00 and 06:00 host time when the host is quiet. (3) **Version classes**: a new h5ad of a published dataset is a minor version when it only adds, else a major version; `ant ingest purge` gains `--verified`, `--superseded-minor` and `--force`, and `--local-only` removes a local copy only when its S3 copy is verified. (4) Caddy and Authelia images are pinned by digest. (5) **Central watcher**: support for sending a site's deposits to one watcher on another host (`datasets.central_watcher`). It SHIPS OFF and must NOT be enabled until it has passed a test against the real buckets; leave `datasets.central_watcher` unset. Nothing changes for a site that leaves the new keys unset. | `ant-stack pull`, `ant-stack up`, `ant-stack check`. All new keys are optional. **site.yaml**: the `artefacts:` block (`enabled`, `upload_groups`, `collections_create_groups`, `max_file_gb`, `max_deposit_gb`, `max_stored_gb_per_user`, `hold_public`, `max_files`, `max_versions`, `inline_max_mb`, `serve_local`, `url_ttl_seconds`; see "Let analysts deposit artefacts"); `datasets.central_watcher` (`ingestion_bucket`, `endpoint`, `region`, `use_path_style`, `key_id`, `watcher_public_keys`) and `datasets.decision_days` (central watcher only, keep unset for now); the pinned defaults of `images.caddy` and `images.authelia` (a site that sets its own keeps it). **Secrets**: `secrets/s3_artefacts_read_access_key_id` + `s3_artefacts_read_secret_access_key` (optional read-only pair for artefact downloads); central watcher only, not now: `secrets/s3_ingest_access_key_id` + `s3_ingest_secret_access_key` and `secrets/deposit_site_secret` (created by `ant-stack up`). **Watcher host** (`anthive.yaml`, all with defaults): `ingest_watch.merge_window`, `merge_max_load`, `merge_min_free_gb`, `keep_local_versions`, `copy_mode`, `incoming_bucket` (removed again in 2.47.1: the bucket is `datasets_deposit_s3`), `incoming_s3` (key pair in `<ingest_state_dir>/secrets/incoming_s3_*`), `sites_dir`, `trusted_admin_sites`; top level `obs_columns_max_file_gb`, `obs_columns_max_columns`, `obs_columns_max_rows`, `datasets_deposit_decision_days`. The h5ad merge needs free disk for one more copy of the largest h5ad. |
| **2.47.1** | (1) `ui.jupyter: false` switches JupyterLite off: no notebook buttons or links, Caddy answers `/jupyter/` with 404. (2) `ui.caveats: serious` shows visitors only caveats of level high and known defects (contamination, ambient RNA, integration artifacts, wrong gene names); true and false work as before. (3) Admins can withdraw a whole artefact (it stays downloadable, takes no new versions, and its versions, the latest too, may then be deleted; reversible) from the artefact page or `POST /api/artefacts/.../withdraw`. Nothing changes for a site that sets nothing. (4) Fixes from the 2.47.0 scratch-site check: artefact manifests are committed to the h5adstore although its allow-list `.gitignore` ignores them, and a failed store commit is a WARNING in the watcher log and `ingest-watch status`; `check` names the configured incoming prefix and says less on sites without artefacts; `init` on a live site applies a new config only when `check` accepts it; no `.duckdb.lock` files stay in the store; `owner set` keeps the db id's case and says when it committed. (5) One definition of the ingestion bucket in anthive.yaml: `datasets_deposit_s3`; the watcher derives its ingestion bucket and key pair from it, `ingest_watch.incoming_s3` is only an override and `ingest_watch.incoming_bucket` is removed (refused). | `ant-stack pull`, `ant-stack up`. A watcher host outside ant-stack with `ingest_watch.incoming_bucket`: move the bucket into `datasets_deposit_s3.bucket` (and drop `incoming_s3.bucket` or make it equal). In the h5adstore, add `!**/static/artefacts/**/manifest.json` to `.gitignore` and commit it (artefact section, step 4; `check` says when it is missing). Optional site.yaml keys: `ui.jupyter` (true/false), `ui.caveats` now also `serious`; `ant-stack check` says what is off. |
| **2.47.2** | (1) A site with `datasets.central_watcher` deposits datasets and artefacts with only the ingestion key pair (`secrets/s3_ingest_*`): `s3.enabled` can stay `false` and `check` no longer asks for the read-write data-bucket pair; artefact deposits on such a site are checked against the ingestion pair. (2) `ant sync pull` never fetches `artefact.md` or `v<N>/manifest.json` (the h5adstore repository tracks them; an untracked copy blocks `git pull --ff-only`). (3) `ant-stack check` and `ant-stack pull` warn when the docker root has less free space than twice the images to pull (about 6.3 GB per release); `pull` lists the old anthive image tags and prints the `docker rmi` command, and removes nothing. | `ant-stack pull`, `ant-stack up`. Nothing to change in site.yaml. On a host where an earlier `ant sync pull` left untracked `artefact.md` or `manifest.json` files in the h5adstore, remove them (the repository's status lists them) before `git pull --ff-only`. |
| **2.48.0** | New logo and favicons. New front page: one search box under the logo, with browse links and, after a minute without activity, two example questions; the collection list moved to `/collections`, the front page is also at `/home`. A search button in the top bar of every page except the front page. Search also finds papers by their full text and datasets by author names. New optional `site.home_collection` opens one collection's page at `/` instead of the front page (see "Open one collection at /"). | none required. Optional: `site.home_collection`, then `ant-stack check` and `ant-stack up` |
| **2.49.0** | Ops fixes. (1) `auth.smtp` with a `username` now really reaches Authelia: the password in `<state_dir>/authelia/secrets/smtp` is passed as `AUTHELIA_NOTIFIER_SMTP_PASSWORD_FILE` (before, password-reset mail failed to log in). (2) `ant-stack check` warns while `secrets/initial-passwords.txt` is older than a week; secrets and the Authelia user database are written to a temporary file and renamed into place. (3) The containers drop all Linux capabilities (Caddy keeps only `NET_BIND_SERVICE`) and run with `no-new-privileges`; `ant-stack check` refuses a site whose containers would run as root (uid 0, e.g. `sudo ant-stack up` without `run_as`). | with `auth.smtp.username` set: put the SMTP password in `<state_dir>/authelia/secrets/smtp`, `ant-stack check`, `ant-stack up`. Delete `secrets/initial-passwords.txt` once your users have logged in |
| **2.50.0** | The in-app chat assistant is removed; AI use goes through the MCP server and the personal MCP links. The `/api/chat*` routes answer 404 (they already did on every site, where the assistant was off). `services.chat` in `site.yaml` and a `chat:` block in `anthive.yaml` are ignored with one warning; `secrets/chat_api_key` is no longer read. **Users page** for local accounts (authelia mode): admins add users, change groups, disable accounts and make new passwords at `/admin/users` (see "Users and groups"). (1) `up` moves the users file from `<state_dir>/authelia/users_database.yml` to `<state_dir>/authelia/users/users_database.yml` once, leaves a link at the old place and restarts Authelia; `check` reports the move as pending until then. (2) A new `accounts` container (profile `accounts`) and `secrets/accounts_secret` (made by `up`). (3) By default the page needs a second factor; each admin registers an authenticator app or security key on the first visit, with a code from `notification.txt` when the site has no SMTP. Nothing else asks for a second factor. (4) `ant-adduser` and `ant-edituser` take a lock, write an audit line and no longer need the Authelia binary; `ant-edituser --disable/--enable`. (5) `secrets/proxy_secret` (made by `up`): the api takes account changes only with Caddy's voucher, and `stack/.env` becomes readable by the site user only. Basic, trusted-proxy and none sites render exactly as before. | `ant-stack check` (it says where enrolment codes go), `ant-stack pull`, `ant-stack up`. Tell your admins about the second factor, or set `auth.user_admin: one_factor` (or `off`) in `site.yaml` first. Scripts that wrote `authelia/users_database.yml` should use `ant-edituser -f <state_dir>/authelia/users/users_database.yml`. Also delete `services.chat` from `site.yaml`, and `secrets/chat_api_key` if you have one; `<state_dir>/chat_history.db` holds the old conversations, if any; delete it when you no longer need them |
| **2.51.0** | Fixes from the 2.50.0 scratch-site check. (1) `render` makes `stack/caddy` 0755 whatever the umask: under umask 077 it was 0700 and Caddy (root without capabilities) crash-looped. (2) `up` watches Caddy for a few seconds after starting it and fails with a hint when it does not stay up (Caddy has no healthcheck, so `--wait` counted a crash loop as started). (3) The sign-in redirect after an `/api/*` request keeps the port. (4) Every `ant-stack` command that renders or starts a container (`ingest`, `watch`, `publish-library`, `up`, `logs`, ...) stops when the containers would run as root, uid 0 or gid 0: before, only `check` refused it, so `sudo ant-stack ingest` without `run_as` ran the ingest container as root. Only `build` and `config-path` still run as root. (5) `init` no longer prints the initial passwords; it names the users and the file, `secrets/initial-passwords.txt`. `check` (and so `up` and `init`) and `passwd` remove each line whose password has been changed since, and delete the file when no line is left. (6) Two sites can share one bucket (see "Two sites, one bucket"): everything a site writes goes below its `s3.prefix`. The catalogue manifest is `<s3.prefix>/_catalog/manifest.json` (it was always written at the bucket root), the default incoming prefix is `<s3.prefix>/__incoming/` and deposits stage in `<s3.prefix>/__deposits/<site>/` (both were at the root whatever the prefix), the watcher and `ant-ingest` publish below `s3.prefix`, `ant-ingest prune --include-catalog-orphans` and `purge` look only below it, and `ant sync` leaves keys outside the store's own folders alone. A site without a prefix is unchanged; `check` now warns about the empty prefix (`[s3_prefix_empty]`, a warning, `check` still passes). | A site without an `s3.prefix`: none. A site with an `s3.prefix` and deposits on: let open deposits finish or withdraw them before the upgrade, because the new release stages and watches below the prefix. If such a site took mus uploads from `__incoming/` at the bucket root, set `datasets.incoming_prefix: __incoming/` to keep that place (`check` then warns that no other site may watch it). When a prefixed site shared the bucket with a root site, the prefixed site's old manifest writes replaced the root site's `_catalog/manifest.json`: run `ant-stack ingest -- ant write-manifest` on the root site once after the upgrade |
| **2.52.0** | Several sites on one bucket can share datasets safely (see "Two sites, one bucket", "Setting up several sites on one server and one bucket" and doc/DESIGN_shared_bucket.md). (1) Every S3 delete of every Anthive tool goes through one gate: it refuses keys below `_shared/`, below another registered site's prefix and outside the site's own prefix, incoming and staging folders; a site at the bucket root refuses every delete while it cannot read the registry `_shared/_sites/`. (2) Every catalogue manifest write registers the site in `_shared/_sites/<site_id>.json`, sharing on or off; a site id already registered with another prefix stops `ant write-manifest` and fails `check` (`[shared_site_id_taken]`). (3) New `ant shared` (`status`, `publish`, `adopt`, `drop-own-copy`, `gc`, `forget-site`): a dataset stored once below `_shared/` and named by `shared_folder:` in each site's `.md`; copy-on-write at push time; a two-phase gc with a grace period. (4) New `s3.shared` block in `site.yaml` (`enabled`, `gc_grace_days`, `refs_max_age_days`). (5) `ant ingest prune` deletes per batch and keeps the ledger entries of keys a failed batch left. (6) The guide recommends bucket versioning with a 30-day lifecycle rule. | Upgrade every site that uses the bucket to 2.52.0, then run `bin/ops/ant-stack ingest -- ant write-manifest` once on each, so each site is registered before the first delete: a root site cannot protect the keys of a prefixed site that has never registered. Give every site on one host its own `site.name` (or `datasets.site_id`); a hand-written `anthive.yaml` sets `datasets_deposit_site_id`, which otherwise defaults to the host name. A site whose credentials cannot list `_shared/_sites/` and that has an empty prefix refuses deletes; `check` says so. Sharing stays off until `s3.shared.enabled: true`. |
| **2.52.1** | Fixes from the 2.52.0 scratch check. (1) `ant-stack check` really probes the registry of sites: its script header lacked boto3, so on a host the probe never ran and `check` warned `[shared_registry_unreadable]` ("No module named 'boto3'") on every S3 site and could not see a taken site id. (2) `ant shared drop-own-copy` ran only inside the container: on a host it failed with "No module named 'numpy'"; it now reads the deposits database directly. | Same as 2.52.0. A site already on 2.52.0: check out v2.52.1, set `images.tag: 2.52.1`, `pull`, `check`, `up`. |
| **2.52.2** | (1) `auth.smtp.subject` sets the subject of every mail Authelia sends (default `[Anthive] {title}`), so sites that send from one mailbox can be told apart, for example `[Anthive intern] {title}`; `check` advises `[smtp_subject_no_title]` when `{title}` is missing. (2) The front door shows an animated ant logo (a still frame with reduced motion); every other page keeps the static logo. | None. To use the new subject: set `auth.smtp.subject` in `site.yaml`, `check`, `up` (Authelia reads it at start). |
| **2.53.0** | Dataset status (see "Dataset status: agreements and owners"): every dataset shows whether it is private or public, the agreement the data is held under and the lab that owns it, on its page, its collection and `/collections`, with filters in the API and the MCP server. (1) New optional keys `anthive.dataset_agreements` and `anthive.dataset_owners` in `site.yaml`; each replaces the default list. (2) `check` fails `[restricted_data_public]` when a dataset with a restricted agreement (Synapse, VIB, KU Leuven, MTA, or one the site does not list) is public, and `[restricted_data_anonymous]` when restricted datasets would be visible without a login (`internal_requires_auth: false`); a site without logins that hides its private datasets only gets advice. (3) Deposits without `agreement=` or `owner=` in the sidecar are held for an admin. (4) The technology vocabulary has `10x_flex`. (5) Shared bucket fixes from an end-to-end check of two prefixed sites and a root site: `ant ingest prune --include-catalog-orphans` no longer deletes artefact files or the S3 copies of catalogued datasets that are not local (priority mode, inactive datasets), and clears its ledger; `ant shared gc` never sweeps a deeper shared folder; a detach never replaces a newer own file with an older shared copy; uploads refuse keys below `_shared/` or another site's prefix; `check` fails `[shared_catalog_prefix_taken]` when `datasets.catalog_prefix` lies at or below another registered site's prefix. | `ant-stack check`: fix any `[restricted_data_public]` dataset (set `access: internal` or correct its agreement) before `up`. Add your own labs to `anthive.dataset_owners` if they are not in the default list. Then `ant-stack pull`, `ant-stack up`. |
| **2.54.0** | Access tier and PI (see "Dataset status: agreements and owners"): every dataset and collection shows one of three badges, Public, Internal or Private, with the PI (the owner lab) next to it, in the web UI, the API (`access_tier`, filter `access_tier=`) and the MCP server. Internal means private data under one of the site's in-house agreements or an open one; Private means private data under any other agreement or with no agreement. New optional key `anthive.dataset_internal_agreements` in `site.yaml` (default `[vib, kuleuven]`; it replaces the default list). The old `/collections?vis=` links still work. Also: `ant convert` refuses an `.md` without `layers_include` when the `.h5ad` has expression (`--allow-no-layers` to build one without on purpose), and expression queries on a dataset without layers answer 409 `no_expression_layers` instead of a 500; `ant-stack check` prints the id in brackets on PROBLEM lines as on WARNING lines; `ant-stack pull` no longer offers to remove `:latest` or other tags of the image the site uses. Named buckets (see "Buckets" and "Sharing a dataset with another site", doc/DESIGN_multi_bucket.md, phases 0, 1 and 2). (1) New optional `storage:` block: several named buckets (endpoint, physical bucket, prefix, `mode: rw|ro`), keys in `secrets/s3_<name>_*`; a collection's `index.md` says `bucket: <name>`. A site without `storage:` keeps one bucket `home` from its `s3` block and every key stays the same. (2) A marker object `<prefix>_anthive_bucket.json` names each bucket's one writer (`ant storage init-bucket`); writes and deletes need it (a missing marker warns). New `ant storage status`, `check`, `init-bucket`, `stamp`. Phase 2 adds `ant storage move`, `drop-old` and `drop-collection` (dry runs unless `--apply`, audit lines in `<state_dir>/storage_audit.jsonl`), a `holds:` warning in `check`, and `--force` for `ant ingest purge` and `ant-inactive mark` while `share_with` lists readers; `ant ingest prune` never deletes a removed collection's files. (3) The delete and write gate has new rules: a site writes only below its own collections in its writable buckets, site-level files only in the default bucket; the registry `_shared/_sites/` is no longer read or written. (4) Shared folders (2.52) are retired: `ant shared`, `s3.shared` and `shared_folder:` are gone; ant-stack drops `s3.shared` with a warning. (5) New `check` ids `bucket_marker_*`, `bucket_key_missing`, `bucket_not_configured`; `storage_conflicts_s3` stops `check` and `up`; `shared_site_id_taken`, `shared_catalog_prefix_taken` and `shared_registry_unreadable` are gone. (6) Phase 1: a dataset can be copied between sites with `share_with` (owner) and `ant share copy` (reader). A copy carries a `source:` block and is refused by every tool that changes data (`copied from site <x>; change it there`, 409 `copied_dataset` in ant-serve). ant-serve builds the dataset list from the `.md` files and lists a copy that cannot be read as `available: false` (503 on data routes); `/databases` adds `served_from`, `available`, `unavailable_reason` and, for admins, `data_location`. `ant sync push` keeps the `.h5ad.mus` of shared datasets current in the bucket. `ant sync pull` skips copied datasets; a copy on a site whose api has no S3 access is listed as unavailable (`forbidden`). New `check` ids `source_incomplete`, `copy_access_more_open` (blocking) and `source_data_changed`, `source_terms_changed`, `source_annotation_differs`, `copied_dataset_unavailable` (advice). | If a script of yours runs `ant convert` on an `.md` without `layers_include`, add the list (see "Convert your own .h5ad"). If your lab's own data uses an agreement other than `vib` or `kuleuven`, list your in-house agreements under `anthive.dataset_internal_agreements`; otherwise those datasets read Private. Then `ant-stack pull`, `ant-stack up`. Named buckets: A site without `storage:`: none; the tools that write log once that its bucket has no marker, which `ant-stack ingest -- ant storage init-bucket home` writes (optional). A site that used `ant shared`: before the upgrade give every dataset with `shared_folder:` its own copy again (push it, then remove the line) or it is served from its own prefix and may be missing there. Objects below `_shared/` and `P/_catalog/shared_refs.json` are left alone; an admin may remove them. To name buckets: "Buckets", "Naming the buckets of a running site". To share a dataset: "Sharing a dataset with another site". |
| **2.54.1** | Keyless containers with named buckets and copies (see "Keyless containers (host-side sync)"). (1) `ant sync pull --include-copies` pulls the datasets copied from another site from the owner's bucket named in `source.bucket`, checks the duckdb against `source.duckdb_sha256` or `source.duckdb_etag` and the h5ad against `source.sha256`, and never places a file the owner changed since the copy (`[REFUSED]`, exit 1); a file the site already holds stays, and an owner change of it is reported as `[CHANGED]` (advice, exit 0). Without the flag nothing changes. It keeps what it placed in `<state_dir>/copy_pulls.json`. New `--placed-marker FILE` writes FILE when the pull placed a served file and the api did not rescan, so a cron job restarts the api only then. A bucket the pull cannot list (a refused read key, an endpoint that does not answer) is skipped with one `[ERROR] bucket <name>` line and exit 1, and the other buckets are still pulled. (2) `ant share status --write-status [PATH]` writes the copies' probe outcome and deviations to `<state_dir>/share_status.json` (new key `share_status_file`, env `ANTHIVE_SHARE_STATUS_FILE`); an api with S3 off shows them to admins in `data_location`, with `source_check`. (3) One physical bucket per named bucket, used from its root (decided 2026-12-20): `check` and `up` refuse a `storage:` bucket with a `prefix` (`bucket_prefix_not_allowed`) and two named buckets on one endpoint and physical bucket (`bucket_shared_physical`). `check` names every offending entry in one refusal. `ant storage check` applies the same rule, with the same ids, to the config it reads (the host config of a keyless site) and exits 1; `ant storage status` shows it. A site without `storage:` keeps its `s3.prefix`. The advice `s3_prefix_empty` is gone, and `bucket_not_configured` is not checked with `s3.enabled: false`. (4) On a keyless site with copies, `ant-stack check` reads the host status file: advice `share_status_missing`, `share_status_stale`, `share_status_unreadable`, and the deviations under their usual ids. (5) `ant share copy` runs on a host again (it needed numpy, which its script header does not list). (6) New `api_url: off` (also `none`, or `ANTHIVE_API_URL=off`) for a host with no api: no tool calls ant-serve or sends the internal secret, each says so once, and `ant ingest` and `ant ingest-watch` refuse to start. Before, a host config without `api_url` sent the secret to http://localhost:8080. A tool that sends the secret to that default now warns once. `ant sync pull` tells an api that is not reachable from one that refused the secret (a WARNING), and counts unlistable buckets and unplaced files apart in its `Error:` line. (7) `check` on a keyless site points datasets without a local .duckdb at the host cron, judges `share_status_stale` on the file's `checked_at`, and reports a YAML syntax error in site.yaml as one line with file, line and column (exit 2). | A site with a `prefix` in a `storage:` bucket: move its objects to a physical bucket of its own first (see "Naming the buckets of a running site"); `check` names the entry. A keyless site that serves copies: write the host's `anthive.yaml` (with `api_url: off`) and the cron job of "Keyless containers (host-side sync)", run `ant storage` and `ant share` on the host, and run `ant storage check` there once. Then `ant-stack pull`, `ant-stack up`. |
| **2.54.2** | A bucket on a server with its own CA (see "Configuring buckets"). New optional key `ca_bundle` (absolute host path of the CA certificate, PEM) in `s3`, in every `storage.buckets.<name>` and in `datasets.central_watcher`. ant-stack binds each file read-only at `/run/anthive/ca/<block>.crt` into the containers whose config uses that block; only that block's S3 clients (boto3, and DuckDB for a remote `.duckdb`) verify against it, every other block keeps the system trust store. New `check` ids `s3_ca_bundle_missing`, `s3_ca_bundle_unreadable` (problems) and `s3_ca_bundle_not_pem` (warning). A hand-written `anthive.yaml` takes the same key in `s3`, `storage.buckets.<name>`, `datasets_deposit_s3`, `artefacts_s3` and `ingest_watch.incoming_s3`. Also: `check` on a site with `s3.enabled: false` now names `ant-stack ingest -- ant convert` for own datasets without a `.duckdb` (a site without any bucket builds them that way), next to the host cron line of a keyless site. Also: a deposit watcher for a site whose api runs on another host, new key `ingest_watch.served_elsewhere` in the watcher's `anthive.yaml` (default false, env `ANTHIVE_INGEST_WATCH_SERVED_ELSEWHERE`; it needs `api_url: off` and `store_git_push: true`). The watcher then calls no api and deletes incoming objects only once the catalog copy is verified and the store commit is on the repository's remote; `ant ingest-watch status` shows the mode (see "The S3 ingest watcher"). | None for a site whose buckets have a public CA. A bucket on a lab-CA server: add its `ca_bundle` (never `AWS_CA_BUNDLE`), run `ant-stack check`, then `ant-stack pull`, `ant-stack up`. Users who open presigned links to such a server need the lab's CA in their browser or system store. A watcher that publishes for a site on another host: set the three keys above in its own `anthive.yaml` and check that its store checkout has an upstream (`git -C <store> rev-parse @{u}`). |

#### Upgrading to 2.41.0

1. Check out the tag, set `images: tag: 2.41.0` and run
   `bin/ops/ant-stack pull`. Check that its table lists the app image with
   the new tag. If an older `pull` left you on the old image, this is the
   release that fixes it.
2. S3. If the site serves only local data (the usual case), nothing to do:
   the api simply stops getting the keys. If datasets or PDFs should still
   come from S3 on demand, add a read-only key pair and
   `s3: api_access: read` (step 4). Sites that set S3 keys in the `anthive:`
   block of `site.yaml` should move them to `state_dir/secrets`; `check`
   warns about it.
3. Paper uploads (only with `services.paper_upload: true`). Uploaded PDFs no
   longer go to S3 by themselves. Set up the deploy key and the timer from
   "Let people add papers", and remove `git_push: true` and any token from
   the library checkout's `.git/config`
   (`git -C /srv/anthive/library remote set-url origin git@gitlab.kuleuven.be:bdslab/anthive/library_store.git`).
   To keep the old behaviour instead, set `s3_autopush: true` and
   `s3: api_access: write`.
4. Behind a reverse proxy with `tls.mode: off`: Caddy now trusts
   `X-Forwarded-*` from private addresses (`tls.trusted_proxies`, default
   `private_ranges`). Keep `ports.bind: 127.0.0.1` when the proxy runs on the
   same host, and make the proxy send `X-Forwarded-Proto` (nginx:
   `proxy_set_header X-Forwarded-Proto $scheme;`). The workaround of
   `tls: internal` with `proxy_pass https://...` and `proxy_ssl_verify off`
   can go: switch to `tls.mode: off`, `ports.http`, and `proxy_pass http://127.0.0.1:<ports.http>`.
5. `bin/ops/ant-stack check`. It now also warns when a secret file, a
   rendered config or the deploy key is readable by group or others; fix
   each with the `chmod` it prints.
6. `bin/ops/ant-stack up`. The api, web and mcp containers are recreated
   with the new mounts.

#### Adding the paper library to an existing site

1. Clone the library next to your other data (step 3):
   `git clone git@gitlab.kuleuven.be:bdslab/anthive/library_store.git /srv/anthive/library && mkdir -p /srv/anthive/library_index`.
2. Add both paths to `site.yaml` under `data:`:
   `library: /srv/anthive/library` and `library_index: /srv/anthive/library_index`.
3. Fetch the PDFs and the index from S3:
   `bin/ops/ant-stack ingest -- ant sync pull --library-only`.
4. `bin/ops/ant-stack check`, then `bin/ops/ant-stack up`.
5. Check: `https://<site>/api/library/status` reports the number of papers
   and `"loaded": true` for the index.

The site needs the S3 settings and keys (step 4) for step 3.

### Back up

Back up `state_dir` (`/srv/anthive/state`). It holds everything that is not
in the images or the data: secrets, the user database, MCP links, the dataset
journal (`journal.sqlite`), caches. It
is small. Copy it while the stack is stopped (`ant-stack down`), or copy the
SQLite files inside it with `sqlite3 <file> ".backup <copy>"`.

The data itself is already backed up: the files come from S3 and the
catalogue from git.

---

## Troubleshooting

| What you see | Why | Fix |
| --- | --- | --- |
| `ant-stack: command not found` or `uv: No such file` | uv is missing or not on PATH | install uv (step 1), open a new shell |
| `permission denied ... docker.sock` | your user may not use docker | `sudo usermod -aG docker $USER`, log out and in |
| `check`: public_url host ... refused by Authelia | host without a dot, e.g. `localhost` | use a real host name or an IP address |
| `check`: s3.enabled ... missing or empty | S3 key files not filled | step 4, the two `nano` lines |
| `check`: port already in use | something else listens there | pick another `ports.https` and change `public_url` to match |
| any command: the containers would run as root (uid 0, or gid 0) | `ant-stack` ran under `sudo` (or as root, from a root crontab or a unit without `User=`) and `run_as` is not set | run it as the user that owns the stores, or set `run_as.uid` / `run_as.gid` in `site.yaml` |
| `up` says caddy is not staying up, or `check`: Caddy may not be able to read a file in `.../stack/caddy` | before 2.51.0 `ant-stack` under a strict umask (077) left `stack/caddy` 0700; Caddy runs as root without capabilities and cannot read it. Since 2.51.0 every command that renders (`check`, `render`, `up`, `pull`, `logs`, `restart`) sets the folder to 0755 again | `bin/ops/ant-stack render` (before 2.51.0: `chmod 755 <state_dir>/stack/caddy`), then `bin/ops/ant-stack restart caddy` |
| `check`: store not readable by uid | the data folder belongs to someone else | `sudo chown -R $USER /srv/anthive`, or set `run_as` |
| browser: "connection is not private" | the site signs its own certificate | continue once, or trust it (see Certificates), or use `tls.mode: acme` |
| `up` stops after a few minutes with `container ...-api-1 is unhealthy`, and `logs api` says `Found 0 databases` | release 2.45.1 with an empty store: its api never reports healthy without a dataset (fixed in 2.46.0) | upgrade, or clone the h5adstore and pull a collection, or add a dataset of your own (step 1, "Without access") |
| saving or purging in the browser says 403 `cross_site`, and `logs api` shows `cross-site request refused: ... Origin='https://host:8443' Host='host'` | a proxy in front of Caddy (nginx, a load balancer) drops the port from `Host` (since 2.47.0 the API compares the browser's `Origin` with `Host`, port included) | in nginx use `proxy_set_header Host $http_host;` (`config/examples/nginx-vhost.*`), or set `mcp.public_base_url` (the `anthive:` block) to the address users type, port included |
| a script's POST says 415 `unsupported_media_type` | since 2.47.0 request bodies must be JSON or a multipart upload | send `Content-Type: application/json` (vark, pyvark and the MCP server do) |
| `up` waits a long time, then "unhealthy" | the API is still scanning a large, mostly remote catalogue | pull the data you serve (step 5), run `up` again; `logs api` shows progress |
| `ps` shows api, web or mcp unhealthy or restarting about once a minute, and `logs api` shows a `FATAL:` line | a store folder or the rendered config is missing inside the container (an unmounted disk, a moved folder); the service waits a minute before each restart so it heals once the folder is back | fix what the `FATAL` line names; the service comes back by itself, or run `ant-stack up` |
| 502 right after `up --no-wait` | the API is still starting | wait a minute |
| logged in but admin pages say 403 | the user is not an admin | basic mode: add to `auth.admins`, `ant-stack init`, `restart caddy`; authelia mode: add `admins` to the user's groups (see "Users and groups") |
| a dataset is listed but its page is very slow | its files are not on this disk | pull that collection with `--include-duckdb` (priority site: `ant sync pull`) |
| `logs api` says "Unknown configuration parameters" and the api restarts over and over | before 2.46.1: `pull` or `check` of a newer release rewrote the config while the old images still ran | run `ant-stack up` (or go back to the old tag and run `ant-stack render`); from 2.46.1 the config is only staged until `up`, and unknown keys are a warning |
| a facet panel says "warming up, try again in a minute" | the api was just restarted and builds its facet caches in the background (a minute or two) | wait; `ant-stack logs api` shows "warm-up: facet caches ..." lines |
| the deposit watcher fails at the rescan, or with PermissionError on `/scratch/...` | it runs with the ingest role's config (container paths, `http://api:8080`) | use `bin/ops/ant-stack watch` (2.46.1) |
| `check`: library_chunks.parquet is missing | the literature index was not downloaded | `bin/ops/ant-stack ingest -- ant sync pull --library-only` |
| `check`: index built with another model | the index and the image use different embedding models | literature search still works by keyword; rebuild the index with `ant lib-index --full` or use the matching release |
| literature search finds nothing in one paper | its PDF has no text layer (a scan) | the index build lists these; rebuild that paper with `ant lib-index --parser docling` (OCR) on a machine with the ingest image |
| upload returns 403 | the user is not in `library.upload_groups` (basic mode: not in `auth.admins`) | add the group to `library.upload_groups` and `ant-stack up`, or give the user the group (see "Users and groups") |
| upload returns 503 with status `disabled` | `services.paper_upload` is off (library mounted read-only) or the checkout is not writable by the site uid | set `services.paper_upload: true` and fix ownership, `ant-stack check`, `ant-stack up` |
| `check` says "host port ... is already in use" on a running site | another program holds the port (`check` skips this test when the site's own containers are up) | find it with `ss -ltnp`, or run `ant-stack check --running` |
| `ant sync pull` says "s3.bucket is not set" | S3 is off for this site | set `s3.enabled: true` and put the keys in `<state_dir>/secrets` (see "S3"), or copy the data by hand |
| upload warns "not a git repository" | `data.library` is a plain folder | clone the library repo there; the uploaded files are kept |
| upload warns "git push failed" | no remote, or the container cannot authenticate | leave `library.git_push: false` and use `ant-stack publish-library` (see "Let people add papers") |
| Authelia log: "has an insecure scheme 'http'" | `tls.mode: off` behind a proxy, and Caddy did not believe the proxy's `X-Forwarded-Proto` | check `tls.trusted_proxies` (default `private_ranges`) and that the proxy sends `X-Forwarded-Proto https`; release 2.41.0 or newer |
| `check` says the app image is missing right after `pull` | before 2.41.0, `pull` used the image tag of the previous render | upgrade the checkout; `pull` now renders first and lists every image it pulled |
| cron or timer job fails with `env: 'uv': No such file or directory` | cron and systemd do not have `~/.local/bin` on PATH | set `PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin` in the crontab or unit (templates in `config/examples/`), or call uv by absolute path; `ant-stack check` shows where uv is |
| `check`: "symlink(s) ... will dangle in the containers" | a store or library symlink points outside every mounted folder | add the target folder to `data.extra_mounts` |
| `publish-library`: "dubious ownership" or permission denied | the command runs as another user than the one owning the library checkout | run it as the `run_as` user (the `User=` of the systemd unit) |
| `publish-library`: git push failed, "Permission denied (publickey)" | the deploy key is not added to the repository with write access, or the remote is HTTPS | add the `.pub` as a write deploy key; `git remote set-url origin git@...` |
| `ant sync library` says "refusing to delete N PDF(s)" | with `--propagate-deletes` the run would delete more than 5 PDFs and more than 10% of the known ones: usually a changed `s3.prefix`, an emptied bucket or a missing `papers/` folder | check those first; if the deletes are meant, run again with `--force-deletes` |
| `ant sync library` says the library lock "stayed locked" | a paper upload or `publish-library` held the library for 10 minutes | run it again later |
| `ant sync library` reports a conflict | the same PDF changed on this site and on S3 | keep one: `ant sync library --prefer local` or `--prefer remote`, then delete the `.conflict-*.pdf` copy |
| papers show but "PDF not available" | the PDFs were not pulled, or the library repo is not checked out at `data.library` | clone the library repo, then `ant sync pull --library-only` |
| anything else | | `bin/ops/ant-stack logs <service>`; the first error line usually names the problem |

---

## Reference

### Login modes (`auth.mode`)

| Mode | Use it when | How people log in |
| --- | --- | --- |
| `authelia` (default) | a normal site | a login page; scripts and vark/pyvark use the same name and password over HTTP basic on `/api` |
| `basic` | a data release site: one or a few shared logins (for example for reviewers or a consortium), no individual user accounts | the browser's own password popup; logging out means closing the browser |
| `trusted-proxy` | your institute's web server already does the login (e.g. university SSO in front) | the upstream proxy; the site must only listen on 127.0.0.1 (`check` enforces it) and use `tls.mode: off` |
| `none` | a public read-only mirror | nobody logs in; admin features are switched off and only `access: public` datasets are served |

Only the Authelia container (and, with the Users page on, the small
`accounts` container) is extra; they only start in `authelia` mode.
Personal MCP links work the same in every mode. The Users page exists only
in `authelia` mode: basic sites keep their logins in `site.yaml`,
`trusted-proxy` sites in the upstream login, and `none` sites have none.

Password-reset mail (`authelia` mode): without `auth.smtp` Authelia writes
the reset links to `<state_dir>/authelia/notification.txt`. With `auth.smtp`
and a `username`, put the SMTP password in
`<state_dir>/authelia/secrets/smtp` (one line, `chmod 600`, owned by the
`run_as` user); `ant-stack check` refuses to go on while that file is
missing or empty. Before 2.49.0 the container stack never passed this file
to Authelia, so mail failed to log in, and Authelia's
`disable_startup_check` hid it.

Every mail Authelia sends has the subject `[Anthive] {title}`, where `{title}`
is the kind of mail (identity check, password reset). When several sites send
from one mailbox, give each its own with `auth.smtp.subject`, for example
`subject: "[Anthive intern] {title}"` (since 2.52.2). It must be one line;
`check` advises (`[smtp_subject_no_title]`) when it has no `{title}`. Run
`ant-stack up` after a change: Authelia reads it at start.

### Internal datasets (`auth.internal_requires_auth`)

A dataset whose annotation (`.h5ad.mus` or the `.env` cascade) does not say
`access: public` counts as internal; that includes datasets with no `access`
value at all. With `auth.internal_requires_auth: true` (the default) the API
serves internal datasets only to callers with an identity:

- signed-in users (the `Remote-User` that Authelia, basic auth or the
  trusted upstream proxy sets; the web app and personal MCP links pass it on);
- maintenance tools on the api host or with the internal secret
  (`ant sync`, `ant-refresh-views`, the scoring tools).

Everyone else does not see them: they are missing from every listing
(`/databases`, gene sets `scored_in`, facet results, donor variability,
module variability, paper dataset links, ...) and their routes answer
`404 Database '<id>' not found`, the same as for a dataset the site does not
have. On `auth.mode: none` nobody has an identity, so internal datasets are
hidden from everyone even when they sit in `data.h5adstore`. On
`trusted-proxy` the upstream proxy decides: a vhost without a login must drop
`Remote-User`, `Remote-Groups`, `Remote-Email` and `Remote-Name` (see
`config/examples/nginx-vhost.public.conf.example`), or a visitor could send
them. `X-Remote-User` and `X-Remote-Groups` are never an identity.

`ant-stack check` always prints how many datasets in `data.h5adstore` are
internal and who sees them, in every login mode (for example "97 of 159
datasets are internal: visible only to signed-in users"), and warns when they
could reach people without a login (`internal_requires_auth: false`, or
`trusted-proxy`, where the upstream proxy decides). Set
`internal_requires_auth: false` only for a site whose whole store may be
public; the files themselves stay readable to anyone with shell access to the
host, so keep internal data off a public host.

### Dataset status: agreements and owners (since 2.53.0)

Every dataset says under which agreement its data are held (`agreement`) and
which lab answers for it (`owner`), next to `access` in its `.h5ad.mus` or the
group `.env` (`doc/DESIGN_dataset_status.md`). The known values come from the
config: agreements `open` and `cellxgene` (class open) and `synapse`, `vib`
(VIB owned in-house data), `kuleuven` (KU Leuven owned data) and `mta` (class restricted), owners `de_strooper`, `holstege`, `switch`,
`verstreken`, `de_wit` and `voet`. A value outside these lists is a curation warning,
and an agreement the site does not list counts as restricted. A site extends
the lists under `anthive:` in `site.yaml`. Each key replaces the default, so
list the full set:

```yaml
anthive:
  dataset_agreements:
    open: open
    cellxgene: open
    synapse: restricted
    vib: restricted
    kuleuven: restricted
    mta: restricted
    ukdri: restricted        # a site's own agreement
  dataset_owners: [de_strooper, holstege, switch, verstreken, de_wit, voet, smith_lab]
```

`ant-stack check` reads the store and fails (`restricted_data_anonymous`) when
it holds datasets under a restricted agreement on a site that serves internal
datasets without a login (`auth.internal_requires_auth: false`), and fails
(`restricted_data_public`) for any such dataset with `access: public`. On
`auth.mode: none` with internal datasets hidden, the same id is advice: the
data stay out of sight, but they sit on a public website. On `auth.mode: basic`
it warns (`restricted_data_shared_logins`): everyone with a shared password
sees the data, so the agreement must cover all of them. A `dataset_agreements`
that is not a mapping fails `check` (`dataset_status_config`), and so does a
`dataset_owners` that is neither a list nor a comma-separated string
(`dataset_owners: "de_strooper, smith_lab"` is read as two owners). `check`
prints the id in brackets on each line, for problems and warnings alike:
`PROBLEM  [restricted_data_public] ...`, `WARNING  [restricted_data_shared_logins] ...`
(since 2.54.0; before, only the WARNING lines showed it). At every start and rescan the api logs a warning
when restricted datasets sit on a site without login or with
`internal_requires_auth: false`, and an error for each restricted dataset with
`access: public`.

Since 2.54.0 the web UI, the API and the MCP server sort every dataset into
one of three access tiers, shown as a badge with the PI (the owner lab) next
to it. **Public** is `access: public`. **Internal** is a private dataset under
one of the site's in-house agreements (the lab's own data) or under an
agreement of class open. **Private** is a private dataset under any other
agreement (Synapse, an MTA, one the site does not list) or without one. The
in-house agreements are a list, `vib` and `kuleuven` by default; a site whose
own data uses another agreement names it (the list replaces the default, `[]`
means none):

```yaml
anthive:
  dataset_internal_agreements: [vib, kuleuven, ukdri]   # since 2.54.0
```

The tier changes nothing about who sees what: `access` stays the only switch,
so on a site with logins Internal and Private datasets are both shown to
every signed-in user, and visitors without a login only ever see Public ones.

### Cache warm-up after a start

After every start the api container fills its slowest caches in the
background, at low CPU priority: the facet tables (for signed-in visitors
and, when internal datasets are hidden from them, for anonymous visitors,
because each kind sees other datasets), the per-donor values of TREM2 for
every facet, and the gene set rank tables behind `/genesets/.../rank` and
`/databases/{id}/module-ranks`. `/health` answers at once; a request that
comes first builds what it needs itself. The first pass after a fresh install
builds the rank tables from the score sidecars (up to a minute per dataset,
one at a time) and keeps them in `tmp/module_rank` on the scratch disk
(`scratch_dir`, a docker volume by default), so later starts
only read them. Tune it in `site.yaml` through the `anthive:` escape hatch:

```yaml
anthive:
  warmup:
    module_ranks: priority                 # all (default) | priority | off
    module_rank_datasets: [L26/PSY, S25/V6A]
    donor_genes: [TREM2, APOE]             # [] skips the per-donor step
    anonymous: false                       # login-only site: skip the anonymous caches
```

The facet tables, replication families and dataset summaries are kept on
the scratch disk too, in `tmp/facet_cache` (`/scratch/tmp/facet_cache` in
the containers; the `tmp_dir` setting moves it). A restart whose inputs did
not change loads them in seconds instead of building them again (about
100 s on a full store). Each entry is stored with a key over everything it was
built from: the release (any change of the server code), the facet result
files under `_facet_tests/` (by size and modification time), the cohort table
and every dataset attribute the tables carry. After `ant sync pull` brings a
new result file, the next start rebuilds the tables and only the replication
families that file is part of (for a human post-mortem dataset most of them,
for a xenograft dataset only the xenograft ones); after an upgrade the first start rebuilds
everything once. On a full store the folder takes about 1.5 GB per kind of
visitor (signed-in, anonymous). Nothing needs to be done to keep it right. To
clear it, which only costs one slow start, delete the folder while the stack
runs and restart the api: `bin/ops/ant-stack ingest -- rm -rf
/scratch/tmp/facet_cache`, then `bin/ops/ant-stack restart api` (with
`scratch_dir` set you can also delete `<scratch_dir>/tmp/facet_cache` on the
host). `tmp/module_rank` is cleared the same way. The cache files are
parquet tables with a JSON header, never Python pickles, so a file planted on
the shared scratch volume cannot run code in the api. It can still change
what the facet views show, like any write to the result files, so keep the
scratch volume to the anthive containers.

The anonymous facet tables cost memory in the api container, about as much
as the signed-in ones (above 1 GB on a full store); a site that only serves
signed-in people can set `anonymous: false`. `warmup.enabled: false` (or env
`ANTHIVE_WARMUP=0`) turns the warm-up off. Every key is explained in
`anthive.default.yaml`.

To watch the progress, follow the api log:
`bin/ops/ant-stack logs -f api` prints a `warm-up:` line per step with its
duration (`facet caches for signed-in callers`, the per-donor value sets, `module rank tables
of N datasets ready`). The same lines, with every other ant-serve message, are
in `ant-serve.log` under `logs/` on the scratch disk (`scratch_dir`, or the
docker volume `<site.name>_scratch`). Before 2.45.1 they were only in that
file.

### Certificates (`tls.mode`)

- `internal` (default): the site creates its own certificate authority.
  Browsers warn until you trust it. To trust it, copy the root certificate
  out and install it on the computers that use the site:
  `docker cp <site.name>-caddy-1:/data/caddy/pki/authorities/local/root.crt anthive-root.crt`
- `acme`: a free Let's Encrypt certificate, no warnings. The host name must
  be reachable from the internet on ports 80 and 443, and you set
  `tls.acme_email`.
- `off`: plain HTTP on `ports.http`, only when another web server in front
  of anthive handles HTTPS. That proxy must send `X-Forwarded-Proto` and
  `X-Forwarded-For`; Caddy believes them from the addresses in
  `tls.trusted_proxies` (default with `off`: `private_ranges`, which covers
  a proxy on the same host reaching the container through docker). Keep
  `ports.bind: 127.0.0.1` then, or narrow `tls.trusted_proxies` to the
  proxy's address; `check` warns otherwise.

### Published images

| Image | Contents |
| --- | --- |
| `registry.gitlab.kuleuven.be/bdslab/anthive/anthive4/anthive-app` | every service (API, web, MCP) in one image, ~1.7 GB |
| `registry.gitlab.kuleuven.be/bdslab/anthive/anthive4/anthive-ingest` | the app plus the R/Seurat tools for converting data, ~4.5 GB |

Tags are release numbers (`2.42.1`) plus `latest`. Always pin a release
number in `site.yaml`; `latest` changes under you. The images are public
(no login needed to pull), linux/amd64 only, and contain no data,
configuration or secrets: each image is checked against the git tree at
build time (`docker/check-image`).

### What runs where

```
                 ┌──────────────── server ───────────────┐
 browser ──TLS──▶│ caddy ──┬── /api/*    ──▶ api   (ant-serve) ── h5adstore (read-write)
 AI client       │         ├── /mcp*     ──▶ mcp   (ant-mcp)
                 │         ├── /authelia ──▶ authelia (login, optional) ── state_dir
                 │         └── everything else ─▶ web (ant-browse)
                 │  api ── internal network ──▶ accounts (ant-accounts, Users page) ── authelia/users
                 │  ingest: one-off `ant-stack ingest -- ...` ── h5adstore, scratch
                 └────────────────────────────────────────┘
```

Each part is its own container that restarts on its own if it crashes.
The data folders are mounted at the same absolute path inside the containers
as on the server. Since 2.41.0 the expression layers are read relative to
each `.duckdb`, so a store that moved still works; the same-path mount is
still needed because symlinks in the stores and the library point to
absolute host paths, and `data.extra_mounts` relies on it to make them
resolve inside the containers.

### site.yaml keys

`site.example.yaml` documents every key. The main ones:

| Key | Decides |
| --- | --- |
| `site.public_url` | the address; used for cookies, redirects and MCP links |
| `site.hostnames` | extra names or IPs the site answers to |
| `site.issue_tracker_url` | where the "Report an issue" entry in the user menu points (empty hides it) |
| `site.docs_base_url` | folder the help pages link to for detailed docs such as MCP client setup (default: the anthive4 `doc/` folder on GitLab) |
| `site.home_collection` | optional (since 2.48.0): a collection folder name of the h5adstore (or its `group_id`) whose page, with its `index.md`, opens at `/` instead of the front door. Visitors who may not see that collection get the front door, which is always at `/home`; the collection list stays at `/collections`. Rendered as `web_home_collection` in `anthive.yaml` (env `ANTHIVE_WEB_HOME_COLLECTION`). `ant-stack check` warns when the store has no such collection. Empty or left out: the front door (a site where a visitor sees only one collection opens that one, as before) |
| `site.facets_visible` | the facets shown on the `/facets` pages and in the dataset page's facet card (default: `ant_sex`, `ant_disease`, `ant_apoe4_carrier`, `ant_braak`, `ant_age`, `ant_app_nlgf`, the six the replicate-level facet tests analyse; `[]` shows all). Other `ant_*` columns stay in the data and the API. Temporary, while the facet audit decisions are pending |
| `data.h5adstore`, `data.genesetstore` | the data folders (absolute paths) |
| `data.library`, `data.library_index` | the paper library checkout and the literature index folder (absolute paths; leave out to run without papers) |
| `data.readonly` | mount the data read-only (a mirror that never annotates) |
| `data.extra_mounts` | absolute host folders bind-mounted read-only at the same path into api, web, mcp and ingest: the targets of symlinks in your stores or library (see "A mirror with a hand-picked subset") |
| `state_dir` | secrets, users, caches and the rendered config |
| `scratch_dir` | disk for temporary DuckDB files and conversions (default: a docker volume) |
| `auth.smtp` | Authelia mode only: `address`, `username`, `sender` for password-reset mail, and optionally `subject` (default `[Anthive] {title}`; `{title}` is the kind of mail). Sites that send from one mailbox give each its own subject, such as `[Anthive intern] {title}`. With a `username` the password goes in `<state_dir>/authelia/secrets/smtp` (see "Login modes") |
| `auth.internal_requires_auth` | whether datasets that are not `access: public` need a signed-in caller (default `true`; see "Internal datasets") |
| `auth.user_admin` | Authelia mode only: the Users page for admins. `two_factor` (default: the page needs a second factor), `one_factor`, or `off` (no page, no `accounts` container; use `ant-adduser` / `ant-edituser`). See "Users and groups" |
| `auth.*`, `tls.*`, `ports.*` | see above |
| `run_as.uid`, `run_as.gid` | the user and group id the containers run as (default: the user and group running ant-stack); uid 0 and gid 0 are refused by every command but `build` and `config-path` |
| `data.starcatstore` | optional starCAT reference catalog folder, mounted read-only (null: none) |
| `images.*` | registry, image names, tag (the release number; change it at every upgrade) |
| `services.mcp` | personal MCP links for AI clients (on by default; the supported way to use AI with anthive) |
| `ui.facets`, `ui.caveats`, `ui.api`, `ui.mcp` | which parts of the web UI the site shows (all `true` by default; `ui.mcp: false` also stops the mcp service). Caveats carry data-quality warnings: switching them off hides those warnings from visitors. See "A public mirror: switch off facets, caveats, API pages and MCP" |
| `mcp.token_ttl_days`, `mcp.max_links_per_user` | how long a link lives (0 = forever) and how many links one user may hold (default 5) |
| `mcp.groups_max_age_hours` | a link acts with a copy of its owner's groups, refreshed whenever the owner uses the site signed in; an older copy than this gives public rights only (default 24, 0 = no limit) |
| `services.paper_upload` | let `library.upload_groups` add papers through the API and MCP (mounts the library read-write) |
| `services.dataset_deposit` | since 2.46.0: let `datasets.upload_groups` deposit datasets through presigned S3 uploads (needs `s3.enabled`; see "Let depositors add datasets") |
| `datasets.*` | since 2.46.0: who may deposit (`upload_groups`, default admins and curators), `max_gb`, `url_ttl_hours`, `max_open_days` (an open deposit not completed within this many days expires, default 7), `max_open_per_user`, `max_pending_gb_per_user`, `update_policy`, `site_id` (default `site.name`) |
| `ports.tools` | since 2.46.1: the `127.0.0.1` port of Caddy's listener for the host-side deposit watcher (default 8079; published only with `services.dataset_deposit` or `artefacts.enabled`; requires the internal secret) |
| `journal.*` | since 2.49.0: the dataset journal (`enabled`, default true), `download_retention_days` (730, 0 keeps download records), `triage_groups` (admins, curators), `max_body_chars` (10000, at least 100), `writes_per_minute` (30) (see "The dataset journal") |
| `artefacts.*` | since 2.47.0: artefact and collection deposits (`enabled`, needs `s3.enabled`), `upload_groups` and `collections_create_groups` (default admins and analysts), `max_file_gb`, `max_deposit_gb`, `max_files`, `max_versions`, `max_stored_gb_per_user`, `inline_max_mb`, `hold_public`, `serve_local` (`fallback` or `prefer`), `url_ttl_seconds` (see "Let analysts deposit artefacts") |
| `library.*` | upload groups, PDF size limit, git committer and push, S3 autopush, index publisher, `index_pull` (false: this site never downloads the shared literature index) |
| `library.deploy_key` | SSH key `ant-stack publish-library` pushes the library with (host path) |
| `s3.api_access` | what the api may do on S3: `none` (default), `read` (own read-only key pair) or `write` |
| `s3.ca_bundle`, `storage.buckets.<name>.ca_bundle`, `datasets.central_watcher.ca_bundle` | since 2.54.2: absolute host path of the CA certificate (PEM) of an S3 server with its own CA; only that block's clients verify against it (see "Configuring buckets") |
| `tls.trusted_proxies` | addresses whose `X-Forwarded-*` Caddy believes (default `private_ranges` with `tls.mode: off`) |
| `resources.*` | threads, memory, open-dataset limit, plot cache, catalogue scan |

`ant-stack render` (run by `up`) writes everything derived from `site.yaml`
to `<state_dir>/stack/`. Do not edit those files; they are rewritten on
every `up`. Since 2.46.1 every render goes to `<state_dir>/stack/staging/`
first; `init` and `render` put it in place, `up` does so only when `check`
finds nothing blocking (otherwise the running stack keeps its config), and
`passwd` applies only the login file. `ingest` and `publish-library` apply
only the ingest config, and `watch` only the watcher config: no running
service reads those, and before 2.46.4 S3 keys written after `init` stayed
staged, so the first `ant-stack ingest -- ant sync pull` of a new site failed.
`pull`, `check`, `logs`, `ps` and `restart` only stage, so containers of the
old release never read a config written for the new one.

Who sees which secret:

| Container | Config | From `state_dir` |
| --- | --- | --- |
| api | `stack/anthive-api.yaml` (S3 keys only as `s3.api_access` allows, the presigning pair with `services.dataset_deposit` or `artefacts.enabled`, the artefact read pair) | read-write, but `secrets/`, `authelia/` and `stack/` are hidden; only `internal_secret`, `mcp_token_secret` and (Users page on) `accounts_secret` and `proxy_secret` come back, read-only |
| caddy | its snippets in `stack/caddy/` | nothing; with the Users page on it gets the proxy secret as `ANTHIVE_PROXY_SECRET` from `stack/.env` (mode 0600 on those sites) |
| accounts | `stack/anthive.yaml` (no keys) | `authelia/users/` and `accounts/` read-write, `secrets/accounts_secret` read-only; nothing else |
| mcp | `stack/anthive.yaml` (no keys) | only `secrets/internal_secret`, read-only |
| web | `stack/anthive.yaml` (no keys) | nothing |
| authelia | its own `authelia/` folder (with `users/`) | nothing else |
| ingest | `stack/anthive-ingest.yaml` (full S3 keys) | all of it (it is the operator's tool) |

`bin/ops/ant-stack config-path --role ingest` prints the config with the
full S3 keys, for host-side scripts that need it.

For command-line ingest on a cluster, see [HPC.md](HPC.md). For building and
publishing releases, see [RELEASING.md](RELEASING.md). Image internals are in
[DOCKER.md](DOCKER.md).

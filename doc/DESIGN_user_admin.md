# Design: an admin page for local Authelia accounts

This is a plan; nothing is built yet. Written 2026-12-17.

This page lets an admin manage the site's local logins from the browser instead
of a shell. Today that takes `bin/ops/ant-adduser`, `bin/ops/ant-edituser`,
`bin/ops/ant-stack passwd` or a text editor on `users_database.yml`.

Three decisions are fixed and not discussed again here. Logins stay local
Authelia accounts in the file backend. Sites with `auth.mode: none` behave
exactly as now and need nothing new. The routes are for the admin web UI only
and never reach vark, pyvark or the MCP.

## 1. What exists today

Every claim below was checked in the code on 2026-12-17.

### The two CLI tools

`bin/ops/ant-adduser` creates a user from an e-mail address.

- The login comes from the e-mail's local part (`candidate_logins`,
  ant-adduser:83), with collisions resolved interactively (`confirm_login`,
  :102). Login and e-mail rules are `LOGIN_RE` and `EMAIL_RE` (:71-72);
  `RESERVED_LOGINS = frozenset({"migration"})` (:74).
- A random password comes from the Authelia binary as an argon2 digest
  (`generate_password_and_hash`, :171, binary at `envs/authelia/authelia`,
  :67). A chosen password via `--password-stdin` is hashed in-process with
  bcrypt cost 12 (:177-183).
- The write is a temp file plus `os.replace` (`write_users_atomic`, :155).
  There is no file lock.
- The default file is `config/authelia/users_database.yml` inside the repo
  (:68). That is the dev box layout, not the container one.
- `--force` resets the password of the account that owns the e-mail
  (:297-303). It prints the password once plus a ready-to-send e-mail
  (:349-391).

`bin/ops/ant-edituser` edits an existing user.

- It resolves a user by login or e-mail (`resolve_login`, :86), changes name,
  e-mail, groups (`--add-group`, `--remove-group`, `--set-groups`) and resets
  the password (:288-294, argon2 via the Authelia binary again).
- `--list` prints the table (`cmd_list`, :116); `bin/ops/ant-listusers` is a
  wrapper for it (:9).
- It repeats the atomic write inline (:296-307), again without a lock.
- It does not check `RESERVED_LOGINS`, does not validate a new e-mail
  (:261-264) and has no way to set `disabled`.

So the two tools already disagree on validation and both duplicate the
password and write code. Neither works inside the app image, because the
image has no Authelia binary (only `bcrypt==5.0.0` is in
`docker/requirements-app.lock:28`).

### ant-stack

- `AUTH_MODES = ('authelia', 'basic', 'trusted-proxy', 'none')`
  (ant-stack:88) and its own `RESERVED_LOGINS` (:90), checked against
  `auth.users` at load (:319-323). `tests/test_artefact_review2.py:464`
  asserts it equals `artefacts.SYSTEM_OWNERS` (lib/artefacts.py:174).
- `render_authelia` (:1105) renders the file backend at
  `/config/users_database.yml` with `watch: true` and argon2 as the algorithm
  for passwords Authelia hashes itself (:1132-1134), and
  `access_control: {default_policy: one_factor}` with no rules (:1135). No
  account can use two-factor login for anything today because nothing asks
  for it.
- The notifier is SMTP when `auth.smtp` is set, else the filesystem notifier
  writing `/config/notification.txt` (:1108-1115). Sessions last one hour,
  `remember_me` one month (:1136-1139); `regulation` bans after 5 failures
  (:1144).
- `seed_authelia_users` (:1152) writes `<state_dir>/authelia/users_database.yml`
  once, adding only users that are new; its docstring says "Authelia owns it
  afterwards". It writes `disabled: False` for each seeded user.
- `cmd_passwd` (:2936) is a third writer: it rewrites the users file with
  `yaml.safe_dump` (:2961-2967), which drops the formatting ruamel keeps in the
  CLI tools. Also no lock.
- `_hash_password` is bcrypt cost 12 (:533).

### Who can reach `<state_dir>/authelia/` in the container stack

From `render_compose_site` (ant-stack:1239) and `docker/compose.yaml`:

| Container | Access to `<state_dir>/authelia/` |
| --- | --- |
| authelia | read-write, the whole folder at `/config` (ant-stack:1295) |
| ingest | read-write, through the whole `state_dir` mount (ant-stack:1284). The operator runs it on demand. |
| api | none. It mounts `state_dir` but `_state_mounts` hides `secrets/`, `authelia/` and `stack/` behind empty tmpfs mounts (ant-stack:1189-1203, the list at :1199). |
| mcp | none (secrets only, `whole_state=False`) |
| web, caddy, static | none |

The folder holds more than the users file: `secrets/` (JWT secret for reset
links, session secret, storage encryption key, SMTP password), `db.sqlite3`
(TOTP and WebAuthn registrations, encrypted with the storage key) and
`notification.txt` (reset links and one-time codes when there is no SMTP).

### ant-serve and web guards

- `_require_admin` (bin/api/ant-serve:2410) never admits anyone in mode
  `none`, admits `admins` in `Remote-Groups` (case ignored) and, in basic
  mode, a `Remote-User` listed in `auth.admins`.
- `_require_admin_or_local` (:2585) also lets loopback tools and
  internal-secret callers through. The new routes must not use it: account
  changes always need a named human admin.
- `_InternalSecretGuard` (:2467) and `_CrossSiteGuard` (:2531). The latter
  refuses unsafe methods with a foreign `Origin` or `Sec-Fetch-Site`, and
  bodies that are not JSON or multipart.
- Caddy refuses `/api/admin/*` to anyone not in `admins`
  (config/Caddyfile:152-160) and refuses `/api/internal/*` outright (:165).
- The MCP link routes `GET/DELETE /admin/mcp-links[/{user}]`
  (ant-serve:2854-2880) use `McpLinkStore.revoke(user)` and the store has
  `update_groups` (lib/mcp_tokens.py:283, :291). `/internal/mcp/verify` (ant-serve:2885) hands out the link owner's
  groups as copied at the owner's last login, valid for
  `mcp.groups_max_age_hours` (24 h).
- `tests/test_api_access.py` holds `GUARDED_ROUTES` (:45) and the access
  matrix tests (:424-457).
- In the web UI `_is_admin` (web/browser.py:3039) mirrors `_require_admin`.
  `/admin/edit/...` (:3656, :4321) and `/account/mcp` with
  `Depends(_require_ui('mcp'))` (:4611, `_require_ui` at :308) are the
  patterns. The user menu is in `web/templates/base.html:722-745`. New views
  carry the preview marker (`view_class`, `view_approved`, browser.py:131-148).
- Group settings in `anthive.default.yaml`: `library_upload_groups` (:67),
  `datasets_upload_groups` (:107), `journal.triage_groups` (:196),
  `artefacts_upload_groups` (:211), `collections_create_groups` (:215),
  `auth.admins` (:448). ant-stack renders them into every role from
  `site.yaml` (e.g. ant-stack:854).

### What Authelia 4.39 already offers

The stack pins `authelia/authelia:4.39.28` (docker/compose.yaml:126); the dev
binary is v4.39.20.

- **Change own password.** The 4.39 binary knows
  `authentication_backend.password_change.disable` (found in the binary's
  strings; the template at `envs/authelia/config.template.yml:415` documents
  it, default `false`). I am about 90% sure every signed-in user already has a
  "change password" entry in Authelia's settings page on our sites. I am about
  65% sure that this flow first asks for an elevated session, which sends a
  one-time code through the notifier
  (`identity_validation.elevated_session`, template :338-355). On a site
  without SMTP that code lands in `notification.txt`, so users there cannot
  change their own password without the operator. The scratch-site test in
  step 8 settles both points.
- **Reset by mail.** "Forgot password" on the login page works on any site
  with `auth.smtp`. Without SMTP the link goes to `notification.txt`.
- **No admin API.** Authelia has no endpoint to create users, send a reset
  mail on someone's behalf or force a password change at next login. The
  page has to write the file.
- **Disabled users.** The file backend refuses a password check for
  `disabled: true`, so basic auth on `/api` stops at once (high confidence).
  An existing cookie session ends at the next profile refresh
  (`refresh_interval`, default 5 minutes, template :425-433). I am about 60%
  sure the refresh also applies to the file backend in 4.39 and logs a
  disabled user out. Step 8 checks it.

## 2. Features

All on one page, `/admin/users`, for admins in `auth.mode: authelia`.

1. **List.** Login, display name, e-mail, groups, disabled. Sorted by login,
   with a filter box. Never a hash, never a field that is not in this list.
2. **Add.** An admin enters an e-mail and may change the suggested login and
   display name. The suggestion uses the same derivation as ant-adduser. A
   login taken by another e-mail is reported with the next free suggestion; an
   e-mail that already has an account is refused with a link to that row.
   Default groups are `[users]`, plus any ticked known groups.
3. **One-time password.** On create and on "new password" the server generates
   20 alphanumeric characters, stores only the bcrypt hash and returns the
   plaintext in that one response. The page shows it in a dialog with a Copy
   button and the ready-to-send e-mail from ant-adduser, and drops it from the
   page when the dialog closes. Authelia cannot force a change at next login,
   so the password stays valid until the user changes it; the dialog and the
   e-mail text say so plainly and ask the user to change it.
4. **Change groups.** Tick boxes for the known groups (section 5). A group in
   the file that is not known is shown greyed and can be removed, not added.
5. **Disable and enable.** Sets `disabled: true` or `false`. There is no
   delete, in the page or the API: logins own deposits, artefacts, MCP links
   and journal entries, and a login that comes back later would inherit them.
   Disabling also revokes the user's MCP links (section 6.4).
6. **Display name and e-mail.** Edits as in ant-edituser. An e-mail change is
   audited like a group change, because the e-mail is where reset mail goes.
7. **Reset by mail instead of a password.** When `auth.smtp` is set the
   "new password" dialog first says that the user can use "Forgot password" on
   the login page, and offers the generated password only as the fallback.
   Without SMTP the generated password is the only path.
8. **Change own password.** Not built. Authelia's settings page does it (see
   above). The page and the help text link to `/authelia/settings`. If step 8
   shows that the flow is unusable without SMTP, that is a reason to configure
   SMTP, not to build a second password form.

Renaming a login (ant-edituser refuses it for good reasons), deleting, bulk
import and self-registration are out of scope.

## 3. Behaviour per auth mode

| `auth.mode` | Page and routes | Menu link |
| --- | --- | --- |
| `authelia` | present when the accounts service is configured (section 4), which `ant-stack` does by default | shown to admins |
| `basic` | absent (404) | never |
| `trusted-proxy` | absent (404) | never |
| `none` | absent (404) | never |
| `null` (legacy host install) | absent unless `accounts_url` is set in anthive.yaml | only then |

**Basic mode.** Absent (decided by Mark, 2026-12-17: basic sites are data
release sites with one or a few shared logins, not individual users). In basic mode the
users live in `site.yaml` and their hashes in `<state_dir>/secrets/users.yaml`,
which no app container sees. A read-only list would need a new rendered file
for the api, and the operator already has `site.yaml` open. Basic mode has no
groups either (only `auth.admins`), so the main reason for the page is
missing. The operator keeps using `site.yaml` plus `ant-stack init` and
`ant-stack passwd`.

**How the API refuses.** ant-serve registers the routes only when, at start,
`auth.mode` is `authelia` and `accounts_url` is set. In every other case the
routes do not exist, so they answer FastAPI's plain 404 and are not in
`/openapi.json` (they carry `include_in_schema=False` in any case, so vark and
pyvark codegen never sees them). A config change needs a restart, as for every
other setting read at start.

**How the web UI hides it.** ant-browse reads the same two settings once (the
`_auth_settings` pattern). Its `/admin/users` route depends on a
`_require_user_admin` check that answers 404 when the feature is off and 403
for a signed-in non-admin. The "Users" entry in the user menu
(`base.html:722-745`) is rendered server-side only for `_is_admin(request)`
with the feature on. It is a preview view (`view_class('user-admin')`) until
Mark approves it.

**What site.yaml needs.** Nothing new for any existing site. One optional key
is added in the `auth` block (section 7).

## 4. Where the write happens

### The options

**(a) The api container writes the file.** ant-serve gets a read-write mount
of the users file and writes it itself.

A single file cannot be bind-mounted, because the atomic rename replaces the
inode and the container would keep the old one. The mount has to be a folder.
Mounting `<state_dir>/authelia/` would hand the api Authelia's JWT secret (with
it anyone can mint a password-reset link for any user, including admins), the
session secret, the storage key and `notification.txt`. So (a) needs the users
file moved into its own folder first, `<state_dir>/authelia/users/`.

Even then the api, the process with by far the largest attack surface (user
SQL in DuckDB, h5ad and parquet readers, uploads, every public route), gains
the power to mint admin logins. An exploit in any of those turns into a
persistent admin account that survives an image rebuild.

**(b) A small accounts service.** A new container, `accounts`, is the only app
container that mounts `<state_dir>/authelia/users/` read-write. It has no
route in Caddy, no published port, and listens on a compose network that only
it and the api join. ant-serve calls it for every list and change.

The task text suggested ant-serve call it with the internal secret. I
recommend a dedicated secret instead. The mcp container holds
`internal_secret` (ant-stack:1269, `mcp_state`), so a compromised mcp could
then create admins. The new secret, `<state_dir>/secrets/accounts_secret`, is
bound read-only into api and accounts only.

### Recommendation: (b)

1. The Authelia folder and every password hash stay out of the api. The api
   sees the user list without hashes and nothing else.
2. The invariants (last admin, self-demotion, reserved names, known groups,
   rate limit) are enforced inside the accounts service, so a bug in an
   ant-serve handler cannot skip them.
3. The audit log is written by the accounts service in its own folder, which
   the api cannot rewrite. After a compromise the log still says what was
   done.
4. The accounts container runs a few hundred lines of code with JSON in and
   out, no DuckDB, no file parsers beyond the users file.

What (b) does not close. An attacker with code execution in the api holds
the accounts secret and can call the service as any admin name. The service
still enforces its rules and logs every call, but it cannot tell a forged
admin from a real one. The only way to take the api out of that path is to
route `/api/admin/users*` from Caddy straight to the accounts service. That
duplicates the admin gate, the cross-site guard and the rate limit in a
second public server. I do not recommend it now. It can follow later without
changing the file layout.

(b) costs about a day more than (a): one compose service, one secret, one
network, one entrypoint command and a supervisor entry for host installs.

### Two-factor login for the page

Authelia decides the factor per request, and Caddy asks Authelia on every
request (config/caddy-auth.dev). `render_authelia` gains one rule, placed
before the default policy:

```yaml
access_control:
  default_policy: one_factor
  rules:
    - domain: <public host>
      resources:
        - '^/admin/users([/?].*)?$'
        - '^/api/admin/users([/?].*)?$'
      policy: two_factor
```

The browser gate sends the path in `X-Forwarded-Uri`, the `/api` gate in
`X-Original-URL` (caddy-auth.dev), so both resources match. HTTP basic on
`/api` is one factor only and cannot satisfy the rule, so scripts cannot reach
these routes at all, which is what "admin UI only" asks for. The page's
`fetch` calls carry the cookie session, which by then is at two factors. A 401
on a write means the session dropped to one factor; the page then reloads
through `/authelia/?rd=...`.

ant-serve cannot see the factor, because Authelia sends no header for it. The
guarantee comes only from the rule, so `ant-stack check` verifies that the
rendered `configuration.yml` contains it whenever the page is on, and a unit
test checks `render_authelia`.

**Enrolment.** An admin who has no second factor is asked to register one
(TOTP app or a WebAuthn key) on first visit. Authelia first sends an identity
check code through the notifier.

- With `auth.smtp` the admin gets it by mail. Nothing else to do.
- Without SMTP the code is written to `<state_dir>/authelia/notification.txt`.
  The operator reads it on the host and passes it on. That is acceptable for
  the handful of admins a site has, and the deploy guide must say how.

`render_authelia` should also set `totp.issuer` to the public host, so the
entry in the authenticator app is recognisable (the default is
`authelia.com`).

**Two-factor for all admins?** Not now. A rule
`subject: group:admins, policy: two_factor` would also cover `/api`, where
admins use basic auth from vark, pyvark, `ant-sync` and scripts (deposit
approval, rescans). Those would all stop. A narrower rule (admins, browser
paths only) is possible and would protect the metadata editors too. It is
open question 2.

## 5. Guards

All enforced in the accounts service, checked again by ant-serve where it
is cheap, and covered by tests.

- **No self-lockout.** An admin cannot remove `admins` from their own login
  or disable themselves. The actor name comes from `Remote-User`, which Caddy
  sets from the Authelia session.
- **The last admin stays.** A change that would leave no enabled account in
  `admins` is refused with 409.
- **Known groups only.** The assignable set is `admins`, `users`, and the
  union of `library_upload_groups`, `datasets_upload_groups`,
  `artefacts_upload_groups`, `collections_create_groups` and
  `journal.triage_groups` from the service's config. Names are compared in
  lower case, the way `_require_admin` compares them. Unknown names get 422
  with the list of valid ones. Groups already in the file stay as they are.
- **Login rules in one place.** `LOGIN_RE` (plus a 32-character cap),
  `EMAIL_RE`, the derivation and `RESERVED_LOGINS` move to the shared module
  (section 6). `RESERVED_LOGINS` becomes `artefacts.SYSTEM_OWNERS` plus the
  actor labels the server already uses (`local`, `internal`, `unknown`,
  `anonymous`), so no person can show up in a log looking like a tool.
  ant-stack imports it. `test_reserved_logins_agree_everywhere` is adjusted to
  check the superset. Display names and e-mails reject control characters and
  are capped at 200 characters.
- **Passwords.** Generated with `secrets` (20 alphanumeric characters, about
  119 bits), hashed with bcrypt cost 12. Authelia verifies bcrypt digests
  regardless of its configured algorithm, which only applies to passwords it
  hashes itself. The plaintext is returned once in the create or reset
  response, with `Cache-Control: no-store`, and never logged, stored or
  returned again. List responses never carry the `password` field.
  ant-serve passes the body through without logging it. A test captures all
  log output during a reset and asserts the password is absent.
- **Audit log.** One JSON line per change in
  `<state_dir>/accounts/audit.log`: time, actor, source (`web`, `cli`,
  `ant-stack`), action, target login, fields changed with old and new values
  for groups, disabled, name and e-mail, and the word `password` for a reset.
  The CLI tools write the same line through the shared module. ant-serve logs
  one INFO line per call as well.
- **Rate limit.** Per actor in the accounts service: 30 changes a minute and
  10 password generations an hour, using `WriteLimiter` from
  lib/journal.py:390. Authelia's `regulation` already limits login guessing.
- **CSRF.** `_CrossSiteGuard` covers the routes as it covers every unsafe
  method. Bodies are JSON. The two-factor rule adds a second step an attacker
  would have to pass. No new mechanism.
- **Concurrency with the CLI and with Authelia.** Every writer of the file
  (accounts service, ant-adduser, ant-edituser, `ant-stack passwd`,
  `seed_authelia_users`) goes through the shared module.
  - It takes an exclusive `flock` on `users_database.yml.lock` in the same
    folder.
  - It reads the file and remembers inode, size, mtime and sha256.
  - It applies the change and writes a temp file with fsync.
  - It checks the remembered state again just before `os.replace`, still
    under the lock.

  Authelia writes the file itself when a user changes or resets a password,
  and does not take our lock. The re-check catches that case: the module
  reloads and re-applies the change, at most three times, then answers 409.
  A window of a few microseconds between check and rename remains. It cannot
  be closed from outside Authelia. A second, wider race is Authelia writing
  its in-memory copy before it has reloaded ours. After each write the
  service re-reads the file two seconds later and reports `verified: false`
  if the change is gone, so the admin sees it and repeats the change.

## 6. Code layout

### 6.1 `lib/authelia_users.py` (new, no FastAPI)

The one implementation used by both CLIs, ant-stack and the accounts service:

- `LOGIN_RE`, `EMAIL_RE`, `RESERVED_LOGINS`, `candidate_logins`,
  `display_name_from_email`, `known_groups(cfg)`
- `UsersFile(path)`: `read()` returns records without hashes; `change(fn,
  actor, source)` runs lock, read, apply, check and rename as in section 5
- operations as pure functions on the parsed mapping: `add_user`,
  `set_groups`, `set_disabled`, `set_profile`, `set_password_hash`, each
  raising `AccountError(status, word, message)` on a rule violation
  (last admin, self-demotion, unknown group, reserved login, taken e-mail)
- `generate_password()` and `hash_password(plaintext)` (bcrypt); the
  Authelia binary is no longer needed anywhere
- `audit(line)` appends to the audit log

ruamel.yaml is used for round-trip writes, as the CLIs do today, so a file
written by the page still diffs cleanly against one written by hand. The app
image lock already pins `ruamel-yaml==0.19.1`
(docker/requirements-app.lock:325), so no new dependency is needed.

The CLIs become thin argument parsers over this module and keep their
options. They gain `--disable` and `--enable` in ant-edituser, the lock, the
reserved-name check, e-mail validation, and a default path from the new
config helper instead of the repo path. `ant-stack passwd` and
`seed_authelia_users` call `UsersFile.change`. ant-stack is a uv script that
does not use the `lib/` shim today. It can import this one module through
the same `sys.path` insert the other tools use.

### 6.2 `bin/api/ant-accounts` (new daemon)

A uv script with a small Starlette or FastAPI app on port 8095.

- Every request needs `X-Anthive-Accounts: <accounts_secret>`, compared with
  `hmac.compare_digest`, and the actor in `X-Anthive-Actor`.
- It serves `GET /users`, `POST /users`, `PATCH /users/{login}` (groups,
  disabled, displayname, email), `POST /users/{login}/password` and
  `GET /groups`.
- It applies the guards and the rate limit, writes the audit log and returns
  JSON.
- `/health` without the secret for the compose health check.

### 6.3 ant-serve routes (registered only when enabled)

`GET /admin/users`, `GET /admin/users/groups`, `POST /admin/users`,
`PATCH /admin/users/{login}`, `POST /admin/users/{login}/password`.

Each refuses a request with `X-Anthive-Internal` (403), then requires
Caddy's voucher, a matching `X-Anthive-Proxy` compared in constant time
(`dataset_access.identity_is_vouched`), on every site, whatever
`local_tools_trusted` says. Without it the answer is 403 `not_vouched`;
when the api has no proxy secret at all it is 503 `accounts_unavailable`,
a fault of the site. The secret is read with `config.read_proxy_secret`,
which never creates one: a secret made inside the api container would
live in its tmpfs and never match Caddy's. Then each calls
`_require_admin` and requires `Remote-User`. It forwards to `accounts_url`
with the dedicated secret and the actor, and maps the service's errors to the
same status codes. All carry `include_in_schema=False` and the tag
`admin-users`, which `tests/test_api_access.py` and the vark/pyvark parity
check list as excluded, like the metadata editor routes.

### 6.4 Side effects in ant-serve

- On disable, ant-serve calls `McpLinkStore.revoke(login)` so MCP links die at
  once. Without this a disabled user keeps a working link that sees internal
  datasets, because `/internal/mcp/verify` does not ask Authelia. Enabling
  does not restore links; the user makes new ones.
- On a group change, ant-serve calls `update_groups(login, new_groups)`.
  Otherwise a removed `admins` stays on the user's MCP links for up to
  `mcp.groups_max_age_hours`.
- Deposits, artefacts and journal entries of a disabled login are untouched.

### 6.5 Web

- `web/browser.py`: route `/admin/users` plus the menu flag.
- `web/templates/admin_users.html`: the table, the add form, the dialogs.
  All data comes client-side from same-origin `/api/admin/users`, like
  `account_mcp.html`.
- Per the standing rule, the web part goes to a sub-agent that loads
  `web/CLAUDE.md` first.

### 6.6 Tests

- `tests/test_authelia_users.py`: derivation and collision rules (cases moved
  from the CLIs), every guard, reserved names, known groups, the lock
  (two processes), the re-check when the file changes between read and rename
  (simulated Authelia write), formatting preserved on round trip, no hash in
  `read()`, a reset never logs the plaintext.
- `tests/test_accounts_service.py`: secret required (missing, wrong,
  non-ASCII), actor required, rate limit, audit lines, errors as JSON.
- `tests/test_api_access.py`: new routes in a `USER_ADMIN_ROUTES` matrix.
  - anonymous gets 401 or 403; a signed-in non-admin gets 403
  - a forged `X-Remote-Groups: admins` gets 403
  - the internal secret without a user gets 403; loopback tools get 403
  - with `local_tools_trusted` true, admin headers without Caddy's voucher,
    with a wrong one, or with the voucher plus `X-Anthive-Internal` get 403;
    no proxy secret on the api gives 503
  - an admin with the voucher passes
  - the source test asserts the routes use `_require_admin`, not
    `_require_admin_or_local`
- `test_user_admin_absent_in_mode_none` and the same for `basic` and
  `trusted-proxy`: the routes answer 404 and are missing from `app.routes`
  and `/openapi.json`; the web route answers 404 and the menu has no entry.
- `tests/test_cross_site_guard.py`: a cross-site POST to `/admin/users` gets
  403.
- In the ant-stack tests, compose has the accounts service only in authelia mode
  with the page on; the api, not mcp or web, has the accounts secret; the
  users folder is mounted only into authelia and accounts; the two-factor
  rule is rendered; `check` finds a missing rule, a missing secret and an
  unmigrated file; mode `none` renders exactly what it renders today (golden
  compare of the compose and config files).
- `tests/test_web_browser.py`: page and menu for admin, non-admin, feature
  off.

## 7. Deployment work

### site.yaml

One optional key, `auth.user_admin`, with values `two_factor` (default),
`one_factor` and `off`. It only matters in authelia mode. It is ignored in the
other modes, so `none` sites need nothing. It is added to `site.example.yaml`
under `auth` with a comment, which also keeps `auth` a strict section without
warnings.

### ant-stack

- Moves `<state_dir>/authelia/users_database.yml` to
  `<state_dir>/authelia/users/users_database.yml` once, under the stack lock,
  at `init` or `up`. Authelia's `path` becomes
  `/config/users/users_database.yml`. Authelia must be recreated at the same
  `up`, which `up` already does for authelia. `check` reports a file in the
  old place as a PROBLEM with the fix.
- Creates `secrets/accounts_secret` in `ensure_secrets`.
- Creates `secrets/proxy_secret` (0600) in `ensure_secrets` where the page
  is on, binds it read-only into the api and hands it to Caddy as
  `ANTHIVE_PROXY_SECRET` through `stack/.env`, which is then written 0600.
  Caddy runs with every capability dropped and possibly as a remapped
  root, so it cannot read a 0600 file owned by the site user. web, mcp
  and accounts do not get it. Caddy sends it only to the api
  (`anthive_api_upstream` in config/Caddyfile); its ant-browse proxies use
  `anthive_browse_upstream`, which reads `ANTHIVE_BROWSE_PROXY_SECRET`.
  ant-supervisor sets that variable, to the same value, only on a shared
  host (`local_tools_trusted: false`), the only place ant-browse checks a
  voucher. ant-stack has no such switch and never sets it, so the web
  container receives `unset` and cannot learn the secret from request
  headers. The ingest container mounts all of
  `state_dir`, as it does for every other secret. `check` reports a
  missing or unreadable proxy secret as a PROBLEM.
- Renders the `accounts` service in compose with profile `authelia`. It
  mounts `<state_dir>/authelia/users/` read-write, `<state_dir>/accounts/`
  read-write, the `serve` config read-only and its secret read-only. It joins
  an `accounts` network that the api also joins.
- Renders `accounts_url: http://accounts:8095` into the api and serve
  configs (empty otherwise) and `user_admin` into the auth block.
- Renders the two-factor rule and `totp.issuer` in `render_authelia`, both
  only when `auth.user_admin` is not `off`.
- `check` additions, all in authelia mode only:
  - the rule is present when it should be
  - the accounts secret exists and is readable by the run_as uid
  - without SMTP, a note that second-factor enrolment codes go to
    `notification.txt`
- `docker/entrypoint.sh` gets an `accounts` command.
- `ant-supervisor` starts `ant-accounts` on host installs when `accounts_url`
  and the users file key are set.
- Two config keys are new, `accounts_url` (empty = off) and
  `authelia_users_file` (empty = not managed here), each with a `get_*` helper in lib/config.py and
  an env override, per the rule that runtime paths never default into the
  repo.

### Docs and help

- `doc/DEPLOY_CONTAINERS.md`
  - "Everyday tasks" and "Users and groups" now point to the page first and
    keep the CLI paths
  - the new file location
  - two-factor enrolment with and without SMTP, and what the operator does
    with `notification.txt`
  - what disable does (logins, sessions after `refresh_interval`, MCP links)
  - an upgrade row in the release table
- `site.example.yaml`: `auth.user_admin`.
- `bin/api/CLAUDE.md`, `bin/ops/CLAUDE.md`, `web/CLAUDE.md`, `lib/CLAUDE.md`:
  the new module, service, routes and page.
- `doc/REST_API_SPEC.md` gets one line saying the routes exist and are not
  public API; no `API_CHANGELOG` entry for clients.
- The "Accounts, privacy and getting help" section of `help.html`
  (template text, `id="account"`, line 422) gains two short items. One is for
  users: change your password in Authelia's settings, and what an admin can
  and cannot do with your account. The other is for admins, behind the admin
  check: the page and the two-factor step. No new `lib/help_content` topic is
  needed, since the API and MCP must not describe admin-only routes.

### Scratch-site test (doc/RELEASING.md)

Follow DEPLOY_CONTAINERS.md word for word on a fresh `state_dir` with
anonymous pulls, then:

1. On an authelia site upgraded from the previous release, confirm the file
   moved, Authelia still logs everyone in and `check` is clean.
2. Open `/admin/users` as an admin. Confirm the second-factor enrolment via
   `notification.txt`, then via SMTP on a site that has it.
3. Add a user and log in with the one-time password. Change it in Authelia's
   settings and record whether an elevation code was asked for (settles the
   65% above).
4. Change groups and confirm `Remote-Groups` changes within
   `refresh_interval`. Disable a user that has an open session and an MCP
   link. Record when the session ends (settles the 60% above) and confirm the
   MCP link fails at once and basic auth on `/api` fails at once.
5. Run `ant-stack passwd` while the page is open and change a group on the
   page. Both changes must survive.
6. Change one's own password in Authelia while an admin edits groups. The
   new password must still work.
7. Confirm the guards from the browser: self-demotion, last admin, unknown
   group.
8. On an `auth.mode: none` site, confirm `/admin/users` and
   `/api/admin/users` are 404, `check` asks for nothing new, and the compose
   file has no accounts service.
9. Run `ANTHIVE_LIVE_USER=... make test-live-site` as usual. The live user
   must not need two factors for anything it tests.

## 8. Steps, estimates, confidence

Estimates are working days for one developer who knows the codebase.

| # | Step | Days | Confidence |
| --- | --- | --- | --- |
| 1 | `lib/authelia_users.py` with lock, re-check, guards, audit; tests | 1.5 | high |
| 2 | Port ant-adduser, ant-edituser, ant-listusers, `ant-stack passwd` and `seed_authelia_users` to it; keep CLI options; `--disable`/`--enable` | 1 | high |
| 3 | `bin/api/ant-accounts` service, entrypoint command, tests | 1.5 | medium |
| 4 | ant-serve routes, conditional registration, MCP side effects, access-matrix and mode tests | 1 | high |
| 5 | ant-stack: file move, secret, service, network, rendered keys, Authelia rule and issuer, `check`, supervisor entry, tests | 1.5 | medium (the file move on live sites is the risk) |
| 6 | Web page, menu, help text, web tests (sub-agent) | 1.5 | medium |
| 7 | Docs: DEPLOY_CONTAINERS, site.example.yaml, the CLAUDE.md files, REST spec line | 0.5 | high |
| 8 | Scratch-site test as in section 7, fixes it turns up | 1 | low (Authelia behaviour around elevation and disabled sessions is the unknown) |

Total about 9.5 days. My confidence in that figure is moderate: I would not
be surprised by 7 or by 13. Option (a) would save about one day of steps 3
and 5.

Steps 1 and 2 are useful on their own (one validation, a lock, the reserved
names in the CLI tools) and can be released before the rest.

## 9. Open questions for Mark

1. ~~Basic mode: absent or a read-only list?~~ Decided 2026-12-17: absent.
   Basic sites are data release sites with shared logins, not user accounts.
2. ~~Two factors only for `/admin/users`, or for every admin browser
   session?~~ Decided 2026-12-17: only the users page (`/admin/users` and
   `/api/admin/users`). Admins' scripts keep using name and password.
3. ~~On by default for existing authelia sites?~~ Decided 2026-12-17: yes,
   `auth.user_admin: two_factor` is the default, with a `site.yaml` switch to
   turn it off.
4. ~~Moving the users file to `<state_dir>/authelia/users/`?~~ Decided
   2026-12-17: yes, a one-time migration in `ant-stack up`; the CLIs and the
   docs follow the new path.
5. ~~Trust identity headers on the users routes where `local_tools_trusted`
   is true?~~ Decided 2026-12-17 after the review: no. `/admin/users`
   requires Caddy's voucher on every site where the page is on, so a
   process on the compose network cannot pose as an admin by sending
   `Remote-User` and `Remote-Groups` itself. Other routes are unchanged;
   the wider switch (GitLab #97) is separate.

# MCP sign-in with OAuth (since 2.56.0)

An Anthive site with `auth.mode: authelia` can let Claude sign in to its MCP server with the site's own
login, next to the personal links of [MCP_LINKS.md](MCP_LINKS.md), which keep working unchanged. The
switch is `mcp.oauth.enabled` in `site.yaml`; it is off by default.

With OAuth on, the site's Authelia acts as the OAuth authorization server and ant-mcp as the resource
server. A client that reaches `https://<site>/mcp` without a credential gets a 401 that points at the
site's metadata; it then opens the site's login page in the browser, the user signs in and agrees, and the
client receives a one-hour access token for `https://<site>/mcp` that it sends as
`Authorization: Bearer <token>` and renews with a refresh token.

## Who can use it

| Client | How it signs in | What the user enters |
| --- | --- | --- |
| claude.ai, Claude Desktop, Claude mobile, Cowork | confidential client `anthive-claude` with a client secret, callback `https://claude.ai/api/mcp/auth_callback` | URL `https://<site>/mcp`; under Advanced settings the client id `anthive-claude` and the secret. On Claude Team and Enterprise an owner adds the connector once for the organisation; members then only press Connect. |
| Claude Code | public client `anthive-claude-code` (PKCE, no secret), loopback callback on a port the site fixes | `claude mcp add --transport http --scope user --client-id anthive-claude-code --callback-port 33418 anthive https://<site>/mcp`, then `/mcp`, Authenticate |
| everything else (Codex, Gemini CLI, Cursor, VS Code, ...) | not supported | a personal link, as before |

Why only these: Authelia 4.39 has no dynamic client registration and no client ID metadata documents, so
every client must be registered in the site's configuration beforehand (dynamic registration is on
Authelia's roadmap for a later release). Claude tries client ID metadata, then dynamic registration, unless
a client id is entered; with neither available the user must enter the client id. Claude Code with
`--client-id` and `--callback-port` uses a registered client and the redirect
`http://localhost:<port>/callback`. Authelia matches a `127.0.0.1` redirect on any port but a `localhost`
redirect only on the registered port, so the port is fixed per site (`mcp.oauth.claude_code_port`,
default 33418).

## Setting it up

1. In `site.yaml` (needs `auth.mode: authelia` and the mcp service):

   ```yaml
   mcp:
     oauth:
       enabled: true
       claude_code_port: 33418           # optional
       token_auth: client_secret_basic   # optional; how claude.ai sends its secret
   ```

2. `bin/ops/ant-stack mcp-oauth-secret` makes the claude.ai client's secret and prints it once with the
   client id, the MCP URL and the callback. Only Authelia's PBKDF2-SHA512 digest is stored
   (`<state_dir>/authelia/secrets/oidc_claude_client_digest`, mode 0600); the secret itself is kept
   nowhere, so note it now. `--rotate` makes a new one; the old one stops working at the next `up`.
   Without a secret only the Claude Code client is registered.
3. `bin/ops/ant-stack up`. `init` or `up` creates the HMAC secret (`authelia/secrets/oidc_hmac`) and the
   RSA signing key of the tokens (`authelia/secrets/oidc_jwks_rsa.pem`), both 0600 and mounted only into
   the authelia container. The key is never written into `configuration.yml`: the rendered file holds a
   template expression (`{{ secret "/config/secrets/oidc_jwks_rsa.pem" | mindent ... }}`) that Authelia
   expands at start (`X_AUTHELIA_CONFIG_FILTERS=template`, set by ant-stack).
4. `bin/ops/ant-stack check` reports `mcp_oauth_client_secret_missing` until step 2 is done,
   `mcp_oauth_key_missing` or `mcp_oauth_key_unreadable` for the key files, and `mcp_oauth_mcp_off` when the
   switch is on while the mcp service is off. All are warnings: the personal links work without OAuth.
5. claude.ai and Claude Desktop connect from Anthropic's servers: the site, including `/authelia/` and
   `/.well-known/`, must be reachable from the internet. Claude Code connects from the user's computer.

## What ant-stack renders

- Authelia `identity_providers.oidc`: the signing key (key id `anthive-oidc-1`, RS256), `enforce_pkce:
  always`, lifespans of one hour for access and ID tokens, one minute for authorization codes and one day
  for refresh tokens, and the claims policy `anthive_mcp` that puts `preferred_username` and `groups` into
  the access token. Both clients have the audience `https://<site>/mcp`, PKCE with S256, the grant types
  `authorization_code` and `refresh_token`, the scopes `openid profile groups offline_access`,
  `authorization_policy: one_factor` and RFC 9068 JWT access tokens
  (`access_token_signed_response_alg: RS256`). The claude.ai client remembers consent for a month
  (`consent_mode: auto`); the Claude Code client asks every time (`consent_mode: explicit`), because any
  program on the computer can listen on a loopback port.
- The serve config's `mcp.oauth` block for ant-mcp and the web UI (issuer, resource, `jwks_url:
  http://authelia:9091/authelia/jwks.json`, client ids, scopes, the Claude Code port, whether the claude.ai
  client is registered).
- Caddy: `/mcp` leaves Authelia's cookie gate (`ANTHIVE_MCP_UNGATED`), because an OAuth client must see
  ant-mcp's 401, not a redirect to the login page; ant-mcp refuses every request without a valid link or
  token. `/.well-known/oauth-protected-resource` and `/.well-known/oauth-protected-resource/mcp` go to
  ant-mcp, `/.well-known/oauth-authorization-server/authelia` and
  `/.well-known/openid-configuration/authelia` are rewritten to Authelia's own metadata (the issuer has the
  path `/authelia`, RFC 8414 section 3.1). Everything else under `/.well-known/` stays a JSON 404
  (`config/caddy-wellknown.oauth`, `config/caddy-wellknown.off`).

## What ant-mcp checks

`lib/mcp_oauth.py` verifies an access token locally against Authelia's JWKS (cached ten minutes; an unknown
key id fetches again at most once a minute, so a key rotation is picked up and a stream of forged key ids
cannot hammer Authelia; when the JWKS cannot be read, tokens are refused):

- the header: `alg` RS256 only (`none` and HMAC algorithms are refused), `typ` `at+jwt`, a known `kid`;
- the signature, then `iss` equal to the issuer, `aud` containing the MCP URL (tokens for any other
  audience are refused), `exp`, `nbf` and `iat` with 30 seconds of leeway, `sub` present;
- `client_id` one of the registered clients, `preferred_username` a plain user name, `groups` filtered to
  plain group names (a token without groups means a user without groups).

The token becomes the same identity a personal link gives (`user`, `groups`, `is_admin` by the site's admin
rule in `lib/auth_rules.py`), so tools, admin-only tools and the `Remote-User` / `Remote-Groups` forwarding
to ant-serve behave the same for both. A refused token gets 401 with
`WWW-Authenticate: Bearer error="invalid_token", resource_metadata="..."`; a request without any credential
gets the same header without `error`. Only the reason word (for example `expired`, `audience`,
`signature`) is logged, never a token. Bearer values that start with `amcp_` and the `/mcp/u/<token>` path
are personal links and go to ant-serve as before.

## Limits

- **Disabled users.** A token is verified locally and not looked up per request, so an access token stays
  valid until it expires: at most one hour after the account is disabled or the user signs out. In a test
  with Authelia 4.39.28, a refresh after the account was disabled (and Authelia restarted) was refused
  with a server error rather than `invalid_grant`, so no new token was issued; whether Authelia notices a
  disabled account without that restart was not tested. Claude's documentation asks for `invalid_grant`
  there, so Claude may show an error instead of a new sign-in for such a user. A personal link, by
  contrast, is revoked at once when the account is disabled from the Users page.
- **Groups.** The groups are those of the moment the token was issued; a group change takes effect at
  the next refresh, within the hour.
- **One factor.** The clients use `authorization_policy: one_factor`. Sign-in uses the Authelia session,
  so a user who is already signed in to the site in that browser only confirms.
- **Unverified with the real claude.ai.** Whether claude.ai sends the client secret in the
  `Authorization` header (`client_secret_basic`) or in the form (`client_secret_post`) is not documented;
  the default is `client_secret_basic`, switch with `mcp.oauth.token_auth` if the token request fails.

## Sources

- Claude connectors and authentication: <https://claude.com/docs/connectors/building/authentication.md>
- Claude Code MCP setup (`--client-id`, `--client-secret`, `--callback-port`):
  <https://code.claude.com/docs/en/mcp.md>
- Authelia OpenID Connect clients: <https://www.authelia.com/configuration/identity-providers/openid-connect/clients/>
- Authelia OpenID Connect roadmap: <https://www.authelia.com/roadmap/active/openid-connect-1.0-provider/>
- RFC 9728 (protected resource metadata), RFC 9068 (JWT access tokens), RFC 8707 (resource indicators),
  RFC 8414 (authorization server metadata), RFC 7636 (PKCE), RFC 8252 (loopback redirects).

"""OAuth access tokens for ant-mcp, next to the personal ``amcp_`` links (2.56.0, doc/MCP_OAUTH.md).

The site's own Authelia is the authorization server. It issues RFC 9068 JWT access tokens (``typ:
at+jwt``, RS256) whose ``aud`` is the site's public MCP URL and which carry ``preferred_username`` and
``groups`` (Authelia ``claims_policies``). ant-mcp is the resource server: it verifies such a token
locally against Authelia's JWKS and turns it into the same identity dict that ``/internal/mcp/verify``
returns for a personal link (``user``, ``groups``, ``groups_stale``, ``is_admin``), so every gate and
the ``Remote-User`` / ``Remote-Groups`` forwarding to ant-serve behave the same for both.

Inputs: the ``mcp.oauth`` block of the config ant-stack renders for the web and mcp roles::

    mcp:
      oauth:
        enabled: true
        issuer: https://host/authelia              # the iss of the tokens (public URL)
        resource: https://host/mcp                 # the aud the tokens must carry
        jwks_url: http://authelia:9091/authelia/jwks.json   # where ant-mcp reads the keys
        client_ids: [anthive-claude, anthive-claude-code]   # the clients whose tokens count
        scopes: [openid, profile, groups, offline_access]

Outputs: ``OAuthSettings``, ``verify_access_token`` (an identity or ``OAuthTokenError``), the RFC 9728
protected resource metadata and the ``WWW-Authenticate`` values of the 401 answers.
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional
from urllib.parse import urlsplit

import jwt
from jwt import PyJWK

#: Signing algorithms accepted for access tokens. A fixed list: ``none`` and the HMAC algorithms are never
#: accepted (an HS256 token "signed" with the public key is the classic confusion attack).
ACCEPTED_ALGORITHMS = ('RS256',)
#: RFC 9068 section 2.1: the typ of a JWT access token (also with the application/ prefix).
ACCESS_TOKEN_TYPES = frozenset({'at+jwt', 'application/at+jwt'})
#: Clock skew allowed on exp, nbf and iat (seconds).
LEEWAY_SECONDS = 30
#: How long fetched signing keys are used before they are fetched again (seconds).
JWKS_TTL_SECONDS = 600
#: A token with a key id the cache does not know triggers a fetch at most this often (seconds), so a
#: stream of forged key ids cannot make ant-mcp hammer Authelia.
JWKS_UNKNOWN_KID_INTERVAL = 60
#: A user name that may travel as Remote-User. Wider than lib/authelia_users.LOGIN_RE (which governs new
#: logins) so that older hand-written logins still work; a token whose preferred_username does not have
#: this form is refused rather than forwarded.
USERNAME_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._@-]{0,63}')
#: lib/authelia_users.GROUP_RE (not imported: that module pulls in the artefact store). Other group names
#: in a token are dropped, so a comma or a line break can never reach the Remote-Groups header.
GROUP_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}')
DEFAULT_SCOPES = ('openid', 'profile', 'groups', 'offline_access')
#: The two clients ant-stack registers in Authelia.
CLAUDE_CLIENT_ID = 'anthive-claude'
CLAUDE_CODE_CLIENT_ID = 'anthive-claude-code'
DEFAULT_CLIENT_IDS = (CLAUDE_CLIENT_ID, CLAUDE_CODE_CLIENT_ID)


class OAuthTokenError(Exception):
    """An access token that is not accepted. ``reason`` is a short word for the log (never the token)."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class OAuthConfigError(ValueError):
    """An ``mcp.oauth`` block that cannot work (missing or malformed URLs)."""


def _https_url(value: Any, key: str) -> str:
    text = str(value or '').strip().rstrip('/')
    parts = urlsplit(text)
    if parts.scheme != 'https' or not parts.hostname or parts.query or parts.fragment:
        raise OAuthConfigError(f"mcp.oauth.{key} must be an https URL without query or fragment (got {value!r})")
    return text


@dataclass(frozen=True)
class OAuthSettings:
    """The resource server's view of the OAuth setup (see the module docstring)."""

    issuer: str
    resource: str
    jwks_url: str
    client_ids: frozenset = frozenset(DEFAULT_CLIENT_IDS)
    scopes: tuple = DEFAULT_SCOPES

    @property
    def resource_metadata_url(self) -> str:
        """RFC 9728 section 3.1: the well-known URI with the resource's path appended."""
        parts = urlsplit(self.resource)
        path = parts.path.rstrip('/')
        return f"{parts.scheme}://{parts.netloc}/.well-known/oauth-protected-resource{path}"

    @property
    def jwks_request_headers(self) -> dict:
        """Headers of the JWKS request. Authelia answers 400 to a request that does not look like it came
        through the site's TLS proxy for the site's host (checked with 4.39.28: X-Forwarded-Proto https
        and X-Forwarded-Host of the public host are both needed), and ant-mcp reads the keys directly over
        the compose network; so the request names the issuer's scheme and host."""
        parts = urlsplit(self.issuer)
        return {'Accept': 'application/json', 'X-Forwarded-Proto': parts.scheme, 'X-Forwarded-Host': parts.netloc}

    @property
    def resource_path(self) -> str:
        return urlsplit(self.resource).path.rstrip('/') or '/'

    @property
    def metadata_paths(self) -> frozenset:
        """The paths ant-mcp answers with the metadata: the RFC 9728 path with the resource path appended,
        and the bare well-known path (clients probe both)."""
        suffix = self.resource_path if self.resource_path != '/' else ''
        return frozenset({'/.well-known/oauth-protected-resource' + suffix, '/.well-known/oauth-protected-resource'})


def settings_from_config(cfg: Optional[Mapping[str, Any]]) -> Optional[OAuthSettings]:
    """``OAuthSettings`` from the config's ``mcp.oauth`` block, or None when OAuth is off.

    Raises:
        OAuthConfigError: OAuth is on but a URL is missing or malformed.
    """
    block = ((cfg or {}).get('mcp') or {}).get('oauth') or {}
    if not isinstance(block, Mapping) or not block.get('enabled'):
        return None
    jwks_url = str(block.get('jwks_url') or '').strip()
    jwks_parts = urlsplit(jwks_url)
    if jwks_parts.scheme not in ('http', 'https') or not jwks_parts.hostname:
        raise OAuthConfigError(f"mcp.oauth.jwks_url must be an http(s) URL (got {jwks_url!r})")
    client_ids = block.get('client_ids') or list(DEFAULT_CLIENT_IDS)
    scopes = block.get('scopes') or list(DEFAULT_SCOPES)
    if not isinstance(client_ids, (list, tuple)) or not all(isinstance(c, str) and c for c in client_ids):
        raise OAuthConfigError('mcp.oauth.client_ids must be a list of client ids')
    if not isinstance(scopes, (list, tuple)) or not all(isinstance(s, str) and s for s in scopes):
        raise OAuthConfigError('mcp.oauth.scopes must be a list of scope names')
    return OAuthSettings(issuer=_https_url(block.get('issuer'), 'issuer'),
                         resource=_https_url(block.get('resource'), 'resource'),
                         jwks_url=jwks_url, client_ids=frozenset(client_ids), scopes=tuple(scopes))


def protected_resource_metadata(settings: OAuthSettings, resource_name: str = 'Anthive') -> dict:
    """RFC 9728 protected resource metadata. Claude uses only the first authorization server."""
    return {
        'resource': settings.resource,
        'authorization_servers': [settings.issuer],
        'scopes_supported': list(settings.scopes),
        'bearer_methods_supported': ['header'],
        'resource_name': resource_name,
    }


def www_authenticate(settings: OAuthSettings, error: Optional[str] = None) -> str:
    """The ``WWW-Authenticate`` value of a 401 on the MCP endpoint (RFC 6750 and RFC 9728 section 5.1).

    ``error`` is ``invalid_token`` for a token that was sent and refused, so the client refreshes or signs
    in again; without a token there is no error code."""
    parts = [f'resource_metadata="{settings.resource_metadata_url}"',
             f'scope="{" ".join(settings.scopes)}"']
    if error:
        parts.insert(0, f'error="{error}"')
    return 'Bearer ' + ', '.join(parts)


@dataclass
class JwksCache:
    """Authelia's signing keys, fetched over the compose network and kept ``JWKS_TTL_SECONDS``.

    ``fetch`` is an async callable returning the parsed JWKS document (dict); injected for tests. A key id
    the cache does not know refetches at most every ``JWKS_UNKNOWN_KID_INTERVAL`` seconds (key rotation)."""

    fetch: Callable[[], Any]
    clock: Callable[[], float] = time.monotonic
    _keys: dict = field(default_factory=dict)
    _fetched_at: float = float('-inf')
    _last_unknown_fetch: float = float('-inf')
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def _refresh(self) -> None:
        document = await self.fetch()
        keys = {}
        for entry in (document or {}).get('keys') or []:
            if not isinstance(entry, Mapping) or entry.get('use', 'sig') != 'sig':
                continue
            if entry.get('kty') != 'RSA' or entry.get('alg', 'RS256') not in ACCEPTED_ALGORITHMS:
                continue
            kid = entry.get('kid')
            if not isinstance(kid, str) or not kid:
                continue
            try:
                keys[kid] = PyJWK(dict(entry), algorithm='RS256')
            except jwt.PyJWTError:
                continue
        self._keys = keys
        # any fetch counts for the unknown-kid interval: a fresh document already answered "unknown"
        self._fetched_at = self._last_unknown_fetch = self.clock()

    async def key(self, kid: str) -> Optional[PyJWK]:
        """The signing key with this id, or None."""
        async with self._lock:
            now = self.clock()
            if now - self._fetched_at > JWKS_TTL_SECONDS:
                await self._refresh()
            elif kid not in self._keys and now - self._last_unknown_fetch > JWKS_UNKNOWN_KID_INTERVAL:
                self._last_unknown_fetch = now
                await self._refresh()
            return self._keys.get(kid)


def looks_like_jwt(token: str) -> bool:
    """Three base64url parts: the only form an OAuth access token from Authelia has here."""
    parts = token.split('.')
    return len(parts) == 3 and all(re.fullmatch(r'[A-Za-z0-9_-]+', part) for part in parts)


async def verify_access_token(token: str, settings: OAuthSettings, jwks: JwksCache, *,
                              is_admin: Callable[[str, list], bool]) -> dict:
    """Check an OAuth access token and return the caller's identity.

    Checks: JWT form, header ``alg`` in ``ACCEPTED_ALGORITHMS`` and ``typ`` an access token type, a
    known ``kid``, the signature, ``iss`` equal to the issuer, ``aud`` containing the resource, ``exp``,
    ``nbf`` and ``iat`` (with ``LEEWAY_SECONDS``), ``client_id`` one of ours, and a well-formed
    ``preferred_username``. A token without a ``groups`` claim acts with no groups (public rights).

    Args:
        token: The bearer token as sent.
        settings: The OAuth settings.
        jwks: The key cache.
        is_admin: ``auth_rules.identity_is_admin`` with this site's auth settings bound.

    Returns:
        ``{'user', 'groups', 'groups_stale': False, 'is_admin'}``, the shape of ``/internal/mcp/verify``.

    Raises:
        OAuthTokenError: The token is not accepted.
    """
    if not looks_like_jwt(token):
        raise OAuthTokenError('malformed', 'The access token is not a JWT.')
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as error:
        raise OAuthTokenError('malformed', 'The access token header does not parse.') from error
    if header.get('alg') not in ACCEPTED_ALGORITHMS:
        raise OAuthTokenError('algorithm', 'The access token is not signed with an accepted algorithm.')
    if str(header.get('typ') or '').lower() not in ACCESS_TOKEN_TYPES:
        raise OAuthTokenError('type', 'The token is not an OAuth access token (typ at+jwt).')
    kid = header.get('kid')
    if not isinstance(kid, str) or not kid:
        raise OAuthTokenError('kid', 'The access token names no signing key.')
    try:
        key = await jwks.key(kid)
    except Exception as error:  # noqa: BLE001 - Authelia unreachable or a broken document: fail closed
        raise OAuthTokenError('jwks_unavailable', 'The signing keys of the authorization server could not be read.') \
            from error
    if key is None:
        raise OAuthTokenError('kid', 'The access token is signed with an unknown key.')
    try:
        claims = jwt.decode(
            token, key=key, algorithms=list(ACCEPTED_ALGORITHMS), audience=settings.resource,
            issuer=settings.issuer, leeway=LEEWAY_SECONDS,
            options={'require': ['exp', 'iat', 'iss', 'aud', 'sub'], 'verify_signature': True,
                     'verify_exp': True, 'verify_nbf': True, 'verify_iat': True,
                     'verify_aud': True, 'verify_iss': True})
    except jwt.ExpiredSignatureError as error:
        raise OAuthTokenError('expired', 'The access token has expired.') from error
    except jwt.InvalidAudienceError as error:
        raise OAuthTokenError('audience', 'The access token is for another resource.') from error
    except jwt.InvalidIssuerError as error:
        raise OAuthTokenError('issuer', 'The access token comes from another issuer.') from error
    except jwt.ImmatureSignatureError as error:
        raise OAuthTokenError('not_yet_valid', 'The access token is not valid yet.') from error
    except jwt.InvalidSignatureError as error:
        raise OAuthTokenError('signature', 'The access token signature does not verify.') from error
    except jwt.PyJWTError as error:
        raise OAuthTokenError('invalid', 'The access token is not valid.') from error
    if claims.get('client_id') not in settings.client_ids:
        raise OAuthTokenError('client', 'The access token was issued to another client.')
    user = claims.get('preferred_username')
    if not isinstance(user, str) or not USERNAME_RE.fullmatch(user):
        raise OAuthTokenError('username', 'The access token carries no usable user name (scope profile).')
    raw_groups = claims.get('groups')
    groups = sorted({g for g in raw_groups if isinstance(g, str) and GROUP_RE.fullmatch(g)}) \
        if isinstance(raw_groups, list) else []
    return {'user': user, 'groups': groups, 'groups_stale': False, 'is_admin': bool(is_admin(user, groups))}

"""Who may see ``access: internal`` datasets.

A dataset is public only when its resolved annotation says ``access: public``.
Everything else (``internal``, a missing value, an unknown value) is internal.
When the site setting ``internal_requires_auth`` is on (the default, see
``config.get_internal_requires_auth``), ant-serve hides internal datasets from
callers without an authenticated identity: they vanish from every listing and
their routes answer 404, exactly as for a dataset the site does not have.

Who counts as authenticated (``caller_sees_internal``):

* a request with a non-empty ``Remote-User``. Only the proxy sets it (Caddy
  basic or Authelia, or nginx in trusted-proxy mode, all of which drop a
  client-sent copy); ant-browse and ant-mcp forward it on behalf of the
  signed-in user. On ``auth.mode: none`` nobody is authenticated, so
  ``Remote-User`` is ignored there.
* a local maintenance tool: loopback peer, no ``X-Forwarded-For``, no
  ``Remote-User`` (ant-sync, ant-refresh-views, ant-score, ...).
* a tool in another container that presents the internal secret without a
  user.

On a shared host (``local_tools_trusted: false``, GitLab #97) the identity
headers count only when someone with a secret vouches for them: Caddy adds
``X-Anthive-Proxy: <proxy_secret>`` to every request it forwards, ant-browse
does the same when it forwards a visitor's identity, and ant-mcp sends the
internal secret. ``identity_is_vouched`` is that check; ant-serve and
ant-browse refuse identity headers that fail it, so a local user cannot claim
``Remote-Groups: admins`` by calling port 8080 or 8081 directly.

ant-serve's account page (``/admin/users``) checks Caddy's voucher on every
site, whatever ``local_tools_trusted`` says. Caddy takes the voucher for
ant-serve from ``ANTHIVE_PROXY_SECRET`` and the one for ant-browse from
``ANTHIVE_BROWSE_PROXY_SECRET`` (config/Caddyfile, ``anthive_api_upstream`` and
``anthive_browse_upstream``). The second is set, to the same value, only on a
shared host, so elsewhere ant-browse receives ``unset`` and never learns the
secret that opens the account page.

A request that carries ``X-Anthive-Anonymous`` is anonymous whatever else it
says: ant-browse and ant-mcp send it when they act for a visitor who is not
signed in, so a proxied anonymous request never passes for a local tool. The
header can only lower a caller's rights, so a client may send it freely.

Pure functions; ant-serve wires them into a request middleware and the
registry (``bin/api/ant-serve``). Input: request headers, peer host, dataset
metadata. Output: booleans and frozensets of db_ids.
"""
from __future__ import annotations

import contextvars
import hmac
import os
from typing import Any, Collection, Iterable, List, Mapping, Optional

ANONYMOUS_HEADER = 'X-Anthive-Anonymous'

# Caddy (and ant-browse, when it forwards a visitor) vouch for the identity headers with this header,
# whose value is the proxy secret (config.get_proxy_secret). Checked only on a shared host.
PROXY_HEADER = 'X-Anthive-Proxy'
INTERNAL_HEADER = 'X-Anthive-Internal'

# Headers that say who the caller is. Their presence, even empty, needs a voucher on a shared host.
IDENTITY_HEADERS = ('remote-user', 'remote-groups', 'remote-name', 'remote-email')

# Query parameters that name one or more datasets (comma separated).
DATASET_QUERY_PARAMS = ('db_id', 'db_ids', 'dataset', 'datasets', 'db_x', 'db_y')

_LOOPBACK = ('127.0.0.1', '::1', 'localhost')

# The db_ids hidden from the request being served. Empty outside a request
# (startup, warm-up threads, CLI tools), so caches built there see everything.
HIDDEN_DB_IDS: contextvars.ContextVar = contextvars.ContextVar('anthive_hidden_db_ids', default=frozenset())


def current_hidden() -> frozenset:
    """The db_ids hidden from the current request (empty for authenticated callers)."""
    return HIDDEN_DB_IDS.get()


def visible(db_ids: Iterable[str]) -> List[str]:
    """``db_ids`` without the ones hidden from the current request (order kept)."""
    hidden = HIDDEN_DB_IDS.get()
    return [db_id for db_id in db_ids if db_id not in hidden]


def is_public(metadata: Optional[Mapping[str, Any]]) -> bool:
    """True only when the dataset's annotation says ``access: public``."""
    value = (metadata or {}).get('access')
    if isinstance(value, (list, tuple, set)):
        values = {str(item).strip().lower() for item in value}
        return values == {'public'}
    return str(value).strip().lower() == 'public' if value is not None else False


def hidden_db_ids(database_ids: Iterable[str],
                  metadata: Mapping[str, Mapping[str, Any]]) -> frozenset:
    """The served db_ids an anonymous caller must not see (every non-public one)."""
    return frozenset(db_id for db_id in database_ids if not is_public(metadata.get(db_id)))


def local_tools_trusted(cfg: Optional[Mapping[str, Any]] = None) -> bool:
    """``local_tools_trusted`` (env ``ANTHIVE_LOCAL_TOOLS_TRUSTED``, default true). False ends the loopback
    exemption on a shared host: local tools then need the internal secret, like tools in other containers
    (GitLab #97)."""
    value = os.environ.get('ANTHIVE_LOCAL_TOOLS_TRUSTED')
    if value is None:
        value = (cfg or {}).get('local_tools_trusted', True)
    return str(value).strip().lower() not in ('false', '0', 'no', 'off')


def identity_requires_proxy(cfg: Optional[Mapping[str, Any]] = None) -> bool:
    """Whether identity headers need a voucher (GitLab #97): on a shared host, where
    ``local_tools_trusted`` is false. One switch closes both holes: loopback callers stop being trusted
    tools, and they can no longer claim an identity either."""
    return not local_tools_trusted(cfg)


def carries_identity(headers: Mapping[str, str]) -> bool:
    """True when any identity header is present, even with an empty value. ``headers`` must be
    case-insensitive (Starlette's ``Headers``) or use lower-case keys."""
    return any(headers.get(name) is not None for name in IDENTITY_HEADERS)


def _secret_matches(presented: Optional[str], secret: Optional[str]) -> bool:
    if not presented or not secret:
        return False
    # bytes, not str: compare_digest raises TypeError on a non-ASCII str (GitLab #45)
    return hmac.compare_digest(presented.encode('latin-1', 'replace'), secret.encode())


def identity_is_vouched(headers: Mapping[str, str], *, proxy_secret: Optional[str],
                        internal_secret: Optional[str] = None) -> bool:
    """Whether the identity headers of a request come from someone holding a secret: the proxy
    (``X-Anthive-Proxy``) or, where ``internal_secret`` is given, ant-mcp (``X-Anthive-Internal``)."""
    return (_secret_matches(headers.get(PROXY_HEADER.lower()), proxy_secret)
            or _secret_matches(headers.get(INTERNAL_HEADER.lower()), internal_secret))


def is_local_tool(headers: Mapping[str, str], peer_host: str) -> bool:
    """A direct call from a tool on this host: loopback peer, no forwarding
    header, no user, and not marked as acting for an anonymous visitor."""
    return (peer_host in _LOOPBACK
            and not headers.get('x-forwarded-for')
            and not (headers.get('remote-user') or '').strip()
            and not headers.get(ANONYMOUS_HEADER.lower()))


def caller_sees_internal(headers: Mapping[str, str], peer_host: str, *, requires_auth: bool,
                         auth_mode: Optional[str], has_internal_secret: bool, local_trusted: bool = True) -> bool:
    """Whether this caller may see ``access: internal`` datasets.

    ``headers`` must be case-insensitive (Starlette's ``Headers``) or use
    lower-case keys.
    """
    if not requires_auth:
        return True
    if headers.get(ANONYMOUS_HEADER.lower()):
        return False
    user = (headers.get('remote-user') or '').strip()
    if user:
        return auth_mode != 'none'
    if local_trusted and is_local_tool(headers, peer_host):
        return True
    return has_internal_secret


def path_names_hidden(path: str, hidden: Collection[str]) -> Optional[str]:
    """The hidden db_id a ``/databases/{db_id}/...`` path names, else None."""
    prefix = '/databases/'
    if not hidden or not path.startswith(prefix):
        return None
    rest = path[len(prefix):]
    for db_id in hidden:
        if rest == db_id or rest.startswith(db_id + '/'):
            return db_id
    return None


def query_names_hidden(query: Mapping[str, Any], hidden: Collection[str]) -> Optional[str]:
    """The hidden db_id a dataset query parameter names, else None.

    ``query`` maps a parameter name to a value or a list of values
    (Starlette ``QueryParams.multi_items`` style is handled by the caller).
    """
    if not hidden:
        return None
    for name in DATASET_QUERY_PARAMS:
        raw = query.get(name)
        if raw is None:
            continue
        values = raw if isinstance(raw, (list, tuple)) else [raw]
        for value in values:
            for db_id in str(value).split(','):
                db_id = db_id.strip()
                if db_id in hidden:
                    return db_id
    return None

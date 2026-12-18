"""Who is an admin, who may add papers, and the internal secret: one definition for ant-serve,
ant-mcp and ant-browse (GitLab #95; the rules themselves come from #49 and #71).

The processes keep thin wrappers that supply their own inputs (request headers or a verified MCP
identity, the ``auth:`` block of the config) and their own way of saying no (ant-serve raises a 403,
ant-browse hides a page). The rule is here only.

Identity comes from the login proxy: ``Remote-User`` and ``Remote-Groups`` (comma separated). In
``auth.mode: basic`` the proxy sends no groups, so ``auth.admins`` names the admins.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Optional

ADMIN_GROUP = 'admins'


def group_set(groups: Iterable[Any]) -> set:
    """Group names stripped and folded to lower case, empty names dropped."""
    return {str(group).strip().lower() for group in groups if str(group).strip()}


def is_admin(user: str, groups: Iterable[Any], auth: Mapping[str, Any], *, groups_sent: bool) -> bool:
    """The admin rule.

    Never in ``auth.mode: none`` (no login means no identity to trust); a member of ``admins``
    (case ignored); in ``auth.mode: basic``, where the proxy sends no groups (``groups_sent`` false), a
    user named in ``auth.admins``.

    Args:
        user: The signed-in user, '' when there is none.
        groups: The user's groups.
        auth: ``config.get_auth_settings()`` (keys ``mode`` and ``admins``).
        groups_sent: Whether any group information came with the identity (a non-empty
            ``Remote-Groups`` header, or a non-empty group list).
    """
    mode = auth.get('mode')
    if mode == 'none':
        return False
    if ADMIN_GROUP in group_set(groups):
        return True
    return mode == 'basic' and not groups_sent and bool(user) and user in (auth.get('admins') or ())


def headers_are_admin(headers: Mapping[str, str], auth: Mapping[str, Any]) -> bool:
    """``is_admin`` for the identity in one request's proxy headers (ant-serve ``_require_admin``,
    ant-browse ``_is_admin``). ``X-Remote-*`` is never read: a client could forge it."""
    raw_groups = headers.get('Remote-Groups') or ''
    return is_admin(headers.get('Remote-User') or '', raw_groups.split(','), auth,
                    groups_sent=bool(raw_groups))


def identity_is_admin(user: str, groups: Iterable[Any], auth: Mapping[str, Any]) -> bool:
    """``is_admin`` for a user and groups that did not come in this request's headers (an MCP link's
    owner, GitLab #49). An identity without a user is never an admin."""
    groups = list(groups)
    return bool(user) and is_admin(user, groups, auth, groups_sent=bool(groups))


def verified_identity_is_admin(identity: Optional[Mapping[str, Any]]) -> bool:
    """ant-mcp's view of an identity that ant-serve's ``/internal/mcp/verify`` returned: its
    ``is_admin`` (the rule above, decided by ant-serve), or the ``admins`` group for an older ant-serve
    that does not send ``is_admin``."""
    if not identity:
        return False
    return bool(identity.get('is_admin')) or ADMIN_GROUP in group_set(identity.get('groups') or [])


def may_upload(user: str, groups: Iterable[Any], allowed: Iterable[str], auth: Mapping[str, Any], *,
               groups_sent: bool) -> bool:
    """Whether a signed-in user may add papers: a member of one of ``allowed``
    (``library_upload_groups``), or, when ``admins`` is one of them, an admin by the rule above (basic
    mode admins have no groups). Never without a user or in ``auth.mode: none``."""
    if auth.get('mode') == 'none' or not user:
        return False
    groups = list(groups)
    allowed = set(allowed)
    if group_set(groups) & allowed:
        return True
    return ADMIN_GROUP in allowed and is_admin(user, groups, auth, groups_sent=groups_sent)


def headers_may_upload(headers: Mapping[str, str], allowed: Iterable[str], auth: Mapping[str, Any]) -> bool:
    """``may_upload`` for the identity in one request's proxy headers."""
    raw_groups = headers.get('Remote-Groups') or ''
    return may_upload(headers.get('Remote-User') or '', raw_groups.split(','), allowed, auth,
                      groups_sent=bool(raw_groups))


def verified_identity_may_upload(identity: Optional[Mapping[str, Any]], allowed: Iterable[str]) -> bool:
    """``may_upload`` for an identity from ``/internal/mcp/verify`` (ant-mcp hides the upload tools
    from everyone else; ant-serve checks again)."""
    if not identity:
        return False
    allowed = set(allowed)
    if group_set(identity.get('groups') or []) & allowed:
        return True
    return ADMIN_GROUP in allowed and verified_identity_is_admin(identity)


def internal_secret(cfg: Mapping[str, Any]) -> str:
    """The secret ant-mcp and tools in other containers send as ``X-Anthive-Internal``: config key
    ``internal_secret``, else env ``ANTHIVE_INTERNAL_SECRET``, else a 0600 file
    ``<state_dir>/secrets/internal_secret`` created once (``config.get_or_create_secret``)."""
    from config import get_or_create_secret  # noqa: PLC0415 - config is the heavier import
    return get_or_create_secret('internal_secret', cfg.get('internal_secret'), 'ANTHIVE_INTERNAL_SECRET', cfg)

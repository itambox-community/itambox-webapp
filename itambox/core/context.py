"""Request-scoped runtime context: the contextvars every layer reads.

This module is the designated *leaf* of the request-context dependency graph.
It owns the ``ContextVar`` objects (and their accessors) that carry the active
tenant / tenant group / membership / scope flag, the acting user, and the
request id. Nothing here imports another first-party module, so any layer —
managers, middleware, auth backends, MFA policy, background tasks — can import
it at module scope without closing an import loop.

Why it exists (issue #87, phase D): the tenant scoping managers, the middleware
that populates the context, and the auth backends that read it all needed the
*same* contextvars, and each half used to import the other half's module. That
is a genuine cycle, and it was only being hidden by function-body imports. A
deferred import hides a cycle; it does not remove one. Owning the shared
constructs here removes it.

``core.managers`` and ``itambox.middleware`` re-export these names, so the
long-standing import sites (``from core.managers import set_current_tenant``,
``from itambox.middleware import get_current_user``) keep working unchanged.

Only pure-Python state belongs here. Anything that touches models, settings,
the cache, or the app registry belongs in the module that owns that concern —
adding such a dependency would re-create the cycle this module exists to break.
"""

import contextvars
import uuid
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from typing import Any, Optional

# typing: dynamic-identifier: leaf context module cannot import domain models (Tenant, TenantGroup, Membership, User)
_current_tenant: contextvars.ContextVar[Optional[Any]] = contextvars.ContextVar("current_tenant", default=None)
_current_tenant_group: contextvars.ContextVar[Optional[Any]] = contextvars.ContextVar(
    "current_tenant_group", default=None
)
# typing: dynamic-identifier: leaf context module cannot import Membership model
_current_membership: contextvars.ContextVar[Optional[Any]] = contextvars.ContextVar("current_membership", default=None)
# "All accessible tenants" scope for a non-superuser: no single tenant/group is
# active, yet the request is NOT global — it is scoped to exactly the tenants the
# canonical resolver authorizes. Distinct from the superuser global
# scope (all three None + is_superuser) so it can never widen into it.
_current_all_accessible: contextvars.ContextVar[bool] = contextvars.ContextVar("current_all_accessible", default=False)
_descendant_group_ids_cache: contextvars.ContextVar[Optional[dict[object, object]]] = contextvars.ContextVar(
    "descendant_group_ids_cache", default=None
)
# typing: dynamic-identifier: leaf context module cannot import User model
_current_user: contextvars.ContextVar[Optional[Any]] = contextvars.ContextVar("current_user", default=None)
_request_id: contextvars.ContextVar[Optional[uuid.UUID]] = contextvars.ContextVar("request_id", default=None)
_csp_nonce: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("csp_nonce", default=None)
_system_authorization_scope: contextvars.ContextVar[Optional[object]] = contextvars.ContextVar(
    "system_authorization_scope", default=None
)
_issued_system_authorizations: contextvars.ContextVar[tuple["SystemAuthorizationContext", ...]] = (
    contextvars.ContextVar("issued_system_authorizations", default=())
)


@dataclass(frozen=True, init=False)
class SystemAuthorizationContext:
    """Explicit authorization for actorless work inside one task scope.

    Instances are issued by ``TaskContext.authorize_system`` and bind one
    tenant, permission, operation, reason, and synthetic request ID. Consumers
    must compare every bound value with the active context; possession alone is
    never a cross-context capability.
    """

    tenant_id: int
    permission: str
    operation: str
    reason: str
    request_id: Optional[uuid.UUID]
    _issuer: object

    def is_valid_for(
        self,
        *,
        tenant_id: int,
        permission: str,
        operation: str,
        request_id: Optional[uuid.UUID],
    ) -> bool:
        active_scope = _system_authorization_scope.get()
        return (
            active_scope is not None
            and self._issuer is active_scope
            and any(self is issued for issued in _issued_system_authorizations.get())
            and self.tenant_id == tenant_id
            and self.permission == permission
            and self.operation == operation
            and bool(self.reason.strip())
            and self.request_id is not None
            and self.request_id == request_id
        )


def has_valid_system_authorization(*, tenant_id: int, permission: str, operation: str) -> bool:
    """Whether the active task scope has issued this exact authorization tuple."""
    current_request_id = _request_id.get()
    if _system_authorization_scope.get() is None or current_request_id is None:
        return False
    return any(
        isinstance(authorization, SystemAuthorizationContext)
        and authorization.is_valid_for(
            tenant_id=tenant_id,
            permission=permission,
            operation=operation,
            request_id=current_request_id,
        )
        for authorization in _issued_system_authorizations.get()
    )


def _issue_system_authorization(
    *,
    tenant_id: int,
    permission: str,
    operation: str,
    reason: str,
    request_id: Optional[uuid.UUID],
    issuer: object,
) -> SystemAuthorizationContext:
    if (
        issuer is None
        or issuer is not _system_authorization_scope.get()
        or request_id is None
        or request_id != _request_id.get()
        or tenant_id != getattr(_current_tenant.get(), "pk", None)
    ):
        raise PermissionError("System authorization must be issued by the active TaskContext")
    authorization = object.__new__(SystemAuthorizationContext)
    values = {
        "tenant_id": tenant_id,
        "permission": permission,
        "operation": operation,
        "reason": reason,
        "request_id": request_id,
        "_issuer": issuer,
    }
    for name, value in values.items():
        object.__setattr__(authorization, name, value)
    _issued_system_authorizations.set((*_issued_system_authorizations.get(), authorization))
    return authorization


# typing: dynamic-identifier: leaf context module cannot import domain models
def set_current_tenant(tenant: Optional[Any]) -> None:
    _current_tenant.set(tenant)
    _descendant_group_ids_cache.set(None)


# typing: dynamic-identifier: leaf context module cannot import domain models
def get_current_tenant() -> Optional[Any]:
    return _current_tenant.get()


def set_current_csp_nonce(nonce: Optional[str]) -> contextvars.Token[Optional[str]]:
    return _csp_nonce.set(nonce)


def get_current_csp_nonce() -> Optional[str]:
    return _csp_nonce.get()


def reset_current_csp_nonce(token: contextvars.Token[Optional[str]]) -> None:
    _csp_nonce.reset(token)


# typing: dynamic-identifier: leaf context module cannot import domain models
def set_current_tenant_group(group: Optional[Any]) -> None:
    _current_tenant_group.set(group)
    _descendant_group_ids_cache.set(None)


# typing: dynamic-identifier: leaf context module cannot import domain models
def get_current_tenant_group() -> Optional[Any]:
    return _current_tenant_group.get()


# typing: dynamic-identifier: leaf context module cannot import domain models
def set_current_membership(membership: Optional[Any]) -> None:
    _current_membership.set(membership)
    _descendant_group_ids_cache.set(None)


# typing: dynamic-identifier: leaf context module cannot import domain models
def get_current_membership() -> Optional[Any]:
    return _current_membership.get()


def set_current_all_accessible(flag: bool) -> None:
    _current_all_accessible.set(bool(flag))
    _descendant_group_ids_cache.set(None)


def get_current_all_accessible() -> bool:
    return _current_all_accessible.get()


# Public field name -> ContextVar for ``push_context``. The tree cache is not
# listed: it is derived state, reset implicitly whenever a scope field changes.
# typing: dynamic-identifier: heterogeneous registry of domain ContextVars
_CONTEXT_FIELDS: dict[str, contextvars.ContextVar[Any]] = {
    "request_id": _request_id,
    "user": _current_user,
    "tenant": _current_tenant,
    "tenant_group": _current_tenant_group,
    "membership": _current_membership,
    "all_accessible": _current_all_accessible,
    "system_authorization_scope": _system_authorization_scope,
    "issued_system_authorizations": _issued_system_authorizations,
}
_SCOPE_FIELDS = frozenset({"tenant", "tenant_group", "membership", "all_accessible"})


# typing: dynamic-identifier: token pair carries heterogeneous ContextVar value types
ContextToken = tuple[contextvars.ContextVar[Any], contextvars.Token[Any]]
ContextTokens = tuple[ContextToken, ...]


def clear_tenant_group_tree_cache() -> None:
    """Discard the per-context ``TenantGroup`` tree cache (e.g. after topology writes)."""
    _descendant_group_ids_cache.set(None)


# typing: dynamic-identifier: kwargs bind heterogeneous context fields dynamically
def push_context(**values: Any) -> ContextTokens:
    """Bind the named context fields and return the tokens that undo it.

    Every ``ContextVar.set`` yields a token, and ``restore_context`` resets them
    in reverse order, so the exact outer state returns even when the bound code
    set the variables again (or raised). Binding any scope field also starts a
    fresh ``TenantGroup`` tree cache, restored with the rest.
    """
    unknown = set(values) - set(_CONTEXT_FIELDS)
    if unknown:
        raise TypeError(f"unknown context fields: {sorted(unknown)}")
    tokens: list[ContextToken] = []
    for name, var in _CONTEXT_FIELDS.items():
        if name in values:
            tokens.append((var, var.set(values[name])))
    if values.keys() & _SCOPE_FIELDS:
        tokens.append((_descendant_group_ids_cache, _descendant_group_ids_cache.set(None)))
    return tuple(tokens)


def snapshot_scope() -> ContextTokens:
    """Token handle that restores the current tenant scope on ``restore_context``."""
    return push_context(
        tenant=_current_tenant.get(),
        tenant_group=_current_tenant_group.get(),
        membership=_current_membership.get(),
        all_accessible=_current_all_accessible.get(),
    )


def restore_context(tokens: ContextTokens) -> None:
    """Undo ``push_context`` in reverse order; every reset runs even if one fails."""
    error = None
    for var, token in reversed(tokens):
        try:
            var.reset(token)
        except (ValueError, RuntimeError) as exc:
            error = error or exc
    if error is not None:
        raise error


@contextmanager
# typing: dynamic-identifier: kwargs bind heterogeneous context fields dynamically
def scoped_context(**values: Any) -> Iterator[None]:
    """Context-manager form of ``push_context`` / ``restore_context``."""
    tokens = push_context(**values)
    try:
        yield
    finally:
        restore_context(tokens)


# typing: dynamic-identifier: leaf context module cannot import domain models
def override_current_tenant_scope(
    tenant: Optional[Any], membership: Optional[Any] = None
) -> AbstractContextManager[None]:
    """Temporarily bind one tenant scope and restore the exact outer state."""
    return scoped_context(tenant=tenant, tenant_group=None, membership=membership, all_accessible=False)


def get_current_request_id() -> Optional[uuid.UUID]:
    return _request_id.get()


# typing: dynamic-identifier: leaf context module cannot import User model
def get_current_user() -> Optional[Any]:
    return _current_user.get()


# typing: dynamic-identifier: leaf context module cannot import User model
def set_current_user(user: Optional[Any]) -> None:
    """Bind the current-user contextvar after the fact.

    DRF authentication runs inside a view's ``initial()`` — *after*
    ``CurrentUserMiddleware`` has already captured ``request.user`` (which is
    ``AnonymousUser`` for a token-authenticated request at that point). Token-auth
    views (e.g. SCIM) call this once authenticated so changelog rows are attributed
    to the acting principal instead of being recorded as ``user=None`` ('System').
    The middleware's response phase resets the contextvar via its entry token, so
    this set is correctly torn down at request end (no cross-request leak).
    """
    _current_user.set(user)


# typing: dynamic-identifier: leaf context module cannot import User model
def get_current_scope_conflict(user: Optional[Any]) -> bool:
    """True when more than one of tenant / group / all-accessible scope is
    active for an authenticated non-superuser.

    The session/middleware resolution, token authentication, and TaskContext
    each set at most one of these by construction, so a contradiction here
    means the contextvars were poked directly (a bug, or a background task
    inheriting stale ambient state from a wrapping request). Tenant-scoping
    consumers must fail closed to nothing in that case rather than silently
    prioritize one of the contradictory states — a superuser has no such
    ambiguity (they keep their own global/explicit-scope path regardless).
    """
    if user is None or not getattr(user, "is_authenticated", False) or getattr(user, "is_superuser", False):
        return False
    active_states = (
        get_current_tenant(),
        get_current_tenant_group(),
        get_current_all_accessible(),
    )
    return sum(bool(state) for state in active_states) > 1

"""Domain-blind tenant and authorization provider contracts.

Core/framework code calls these wrappers only. The organization application
registers the concrete tenant/RBAC functions from ``AppConfig.ready`` after the
Django model registry is ready; this module never imports a domain module.
"""

import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, cast

from django.apps import apps
from django.core.exceptions import FieldDoesNotExist
from django.db.models import Model

from core.context import _descendant_group_ids_cache
from core.tenant_access import PrincipalRef
from core.tenant_access import accessible_tenant_ids as _typed_accessible_tenant_ids

_provider_modules: dict[str, str] = {}


def register_tenant_scope_provider(**functions: Callable[..., object]) -> None:
    """Register the organization-owned tenant/RBAC implementation once apps load."""
    for name, function in functions.items():
        _provider_modules[name] = function.__module__


# typing: dynamic-identifier: provider indirection forwards arbitrary domain provider signatures
def _call(name: str, *args: object, **kwargs: object) -> Any:
    try:
        module_name = _provider_modules[name]
    except KeyError as exc:
        raise RuntimeError(f"tenant scope provider {name!r} is not registered") from exc
    # Resolve through the owning module on every call so ``mock.patch`` on the
    # domain module keeps working exactly as before the provider indirection.
    return getattr(sys.modules[module_name], name)(*args, **kwargs)


def tenant_group_model() -> type[Model]:
    return apps.get_model("organization", "TenantGroup")


def tenant_model() -> type[Model]:
    return apps.get_model("organization", "Tenant")


def _tree_cache() -> dict[object, object]:
    """The context-scoped ``TenantGroup`` tree cache (one shape, one owner).

    Keys: ``("parents", live_only)`` -> ``{pk: parent_id}`` (one query per
    context), ``("descendants" | "ancestors", pk, live_only)`` -> ``frozenset``.
    ``set_current_*`` and topology writes (``invalidate_authorization_topology``)
    reset it, so a mutated tree is never served stale.
    """
    cache = _descendant_group_ids_cache.get()
    if cache is None:
        cache = {}
        _descendant_group_ids_cache.set(cache)
    return cache


def _parent_map(live_only: bool) -> dict[int, int | None]:
    cache = _tree_cache()
    key = ("parents", live_only)
    parents = cast(dict[int, int | None] | None, cache.get(key))
    if parents is None:
        groups = tenant_group_model()._base_manager.all()
        if live_only:
            groups = groups.filter(deleted_at__isnull=True)
        parents = dict(groups.values_list("pk", "parent_id"))
        cache[key] = parents
    return parents


def _children_map(live_only: bool) -> dict[int, list[int]]:
    cache = _tree_cache()
    key = ("children", live_only)
    children = cast(dict[int, list[int]] | None, cache.get(key))
    if children is None:
        children = {}
        for pk, parent_id in _parent_map(live_only).items():
            if parent_id is not None:
                children.setdefault(parent_id, []).append(pk)
        cache[key] = children
    return children


def live_tenant_group_ids() -> frozenset[int]:
    """Every live ``TenantGroup`` id, from the cached parent map."""
    return frozenset(_parent_map(True))


def get_descendant_tenant_group_ids(group_id: int | None, live_only: bool = False) -> set[int]:
    if group_id is None:
        return set()
    cache = _tree_cache()
    cache_key = ("descendants", group_id, live_only)
    cached = cast(frozenset[int] | None, cache.get(cache_key))
    if cached is None:
        if live_only and group_id not in _parent_map(True):
            cached = frozenset()
        else:
            children = _children_map(live_only)
            ids = {group_id}
            frontier = [group_id]
            while frontier:
                node = frontier.pop()
                for child in children.get(node, ()):
                    if child not in ids:
                        ids.add(child)
                        frontier.append(child)
            cached = frozenset(ids)
        cache[cache_key] = cached
    return set(cached)


def get_ancestor_tenant_group_ids(group_id: int | None, live_only: bool = False) -> set[int]:
    if group_id is None:
        return set()
    cache = _tree_cache()
    cache_key = ("ancestors", group_id, live_only)
    cached = cast(frozenset[int] | None, cache.get(cache_key))
    if cached is None:
        parent_by_id = _parent_map(live_only)
        cached = frozenset()
        if group_id in parent_by_id:
            seen: set[int] = set()
            node: int | None = group_id
            while node is not None and node not in seen and node in parent_by_id:
                seen.add(node)
                node = parent_by_id[node]
            cached = frozenset(seen) if node is None else frozenset()
        cache[cache_key] = cached
    return set(cached)


def expand_to_tenant_group_ancestors(seed_ids: Iterable[int]) -> set[int]:
    """The seeds plus every live ancestor of a live seed (path to the root)."""
    visible = set(seed_ids)
    if not visible:
        return visible
    parents = _parent_map(True)
    frontier = set(visible)
    while frontier:
        next_ids = {parent_id for pk in frontier if (parent_id := parents.get(pk)) is not None}
        frontier = next_ids - visible
        visible |= frontier
    return visible


def accessible_tenant_ids(user: object) -> set[int]:
    return _typed_accessible_tenant_ids(cast(PrincipalRef | None, user))


# typing: dynamic-identifier: provider wrapper returns organization-owned expiry tuple
def accessible_tenant_ids_with_expiry(user: object) -> Any:
    return _call("accessible_tenant_ids_with_expiry", user)


def managed_accessible_tenant_ids(user: object) -> set[int]:
    return cast(set[int], _call("managed_accessible_tenant_ids", user))


# typing: dynamic-identifier: provider wrapper returns organization RoleGrant sequence
def applicable_grants(user: object) -> Any:
    return _call("applicable_grants", user)


# typing: dynamic-identifier: provider wrapper returns User queryset
def tenant_notification_recipients(tenant: object, user_ids: Iterable[int] | None = None) -> Any:
    """Active users with a live grant covering ``tenant`` (see organization.access)."""
    return _call("tenant_notification_recipients", tenant, user_ids)


def role_grant_covers_tenant(user: object, tenant: object) -> bool:
    """Return whether a live direct or group grant covers ``tenant``.

    ``accessible_tenant_ids`` deliberately includes active memberships for
    workspace navigation.  Actor-bound task execution needs the stronger RBAC
    proof: a membership left behind after its final grant is revoked must not
    keep authorizing queued work.
    """
    return any(grant.covers_tenant(tenant) for grant in applicable_grants(user))


# typing: dynamic-identifier: provider wrapper returns organization permission/expiry tuple
def resolve_effective_permissions_with_expiry(user: object, tenant: object) -> Any:
    return _call("resolve_effective_permissions_with_expiry", user, tenant)


# typing: dynamic-identifier: provider wrapper returns tenant->permissions mapping
def build_accessible_tenant_permissions_map(user: object, grants: object = None) -> Any:
    return _call("build_accessible_tenant_permissions_map", user, grants=grants)


# typing: dynamic-identifier: provider wrapper returns default workspace tuple
def resolve_default_workspace(user: object) -> Any:
    return _call("resolve_default_workspace", user)


@dataclass(frozen=True)
class TenantScopeDeclaration:
    """Introspectable per-model scoping declaration.

    ``strategy`` is ``SELF_TENANT`` / ``SELF_GROUP`` (the model is the tenant
    or tenant-group tree itself), ``FIELD`` (direct ``tenant`` field),
    ``LOOKUP`` (``tenant_lookup`` ORM path) or ``NONE`` (no tenant column).
    """

    strategy: str
    lookup: str | None = None
    allow_global: bool = False
    deny_global: bool = False
    has_tenant_group: bool = False
    has_filter_tenants: bool = False

    SELF_TENANT = "self_tenant"
    SELF_GROUP = "self_group"
    FIELD = "field"
    LOOKUP = "lookup"
    NONE = "none"


def _has_field(model: type[object], name: str) -> bool:
    meta = getattr(model, "_meta", None)
    if meta is None:
        return False
    try:
        meta.get_field(name)
    except FieldDoesNotExist:
        return False
    return True


def tenant_scope_declaration(model: type[object]) -> TenantScopeDeclaration:
    """The scoping declaration of ``model``.

    A model that IS the tenant or tenant-group tree states so with
    ``tenant_scope_self = "tenant" | "group"``; every other model is declared
    by its ``tenant`` field or its ``tenant_lookup`` path, with
    ``allow_global_tenant`` / ``deny_global_tenant`` as the global-row policy.
    """
    own = getattr(model, "tenant_scope_self", None)
    if own == "tenant":
        return TenantScopeDeclaration(TenantScopeDeclaration.SELF_TENANT)
    if own == "group":
        return TenantScopeDeclaration(TenantScopeDeclaration.SELF_GROUP)
    raw_lookup = getattr(model, "tenant_lookup", None)
    lookup = raw_lookup if isinstance(raw_lookup, str) and raw_lookup else None
    has_tenant = _has_field(model, "tenant")
    if has_tenant:
        strategy = TenantScopeDeclaration.FIELD
    elif lookup:
        strategy = TenantScopeDeclaration.LOOKUP
    else:
        strategy = TenantScopeDeclaration.NONE
    return TenantScopeDeclaration(
        strategy=strategy,
        lookup=None if has_tenant else lookup,
        allow_global=bool(getattr(model, "allow_global_tenant", False)),
        deny_global=bool(getattr(model, "deny_global_tenant", False)),
        has_tenant_group=_has_field(model, "tenant_group"),
        has_filter_tenants=has_tenant and _has_field(model, "filter_tenants"),
    )


# typing: dynamic-identifier: walks model-declared tenant_lookup attribute chain to owning Tenant
def instance_tenant(instance: object) -> Any:
    """Return the owning ``Tenant`` for ``instance`` via its scope declaration.

    Resolves a direct ``tenant`` field or walks the declared ``tenant_lookup``
    ORM path (for example ``asset__tenant``). Returns ``None`` when the row is
    tenantless/global or a hop in the path is missing; callers decide whether
    ``None`` is an allowed global row or must fail closed.
    """
    if instance is None:
        return None
    declaration = tenant_scope_declaration(type(instance))
    if declaration.strategy == TenantScopeDeclaration.FIELD:
        return getattr(instance, "tenant", None)
    if declaration.strategy == TenantScopeDeclaration.LOOKUP and declaration.lookup:
        value: Any = instance
        for part in declaration.lookup.split("__"):
            value = getattr(value, part, None)
            if value is None:
                return None
        return value
    return None

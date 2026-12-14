from datetime import datetime
from typing import Any

from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.db.models import Max, Q
from rest_framework import serializers

from organization.models import Membership
from users.models import GroupMembership

_UNSET = object()


def _batch_user_groups(user_ids: list[int], tenant: Any) -> dict[int, list[Any]]:
    groups_by_user: dict[int, list[Any]] = {uid: [] for uid in user_ids}
    if tenant is None or not user_ids:
        return groups_by_user
    seen: dict[int, set[int]] = {uid: set() for uid in user_ids}
    rows = GroupMembership.objects.filter(
        user_group__tenant=tenant,
        membership__tenant=tenant,
        membership__user_id__in=user_ids,
    ).select_related("user_group", "membership")
    for gm in rows:
        uid = gm.membership.user_id
        group = gm.user_group
        if group.pk not in seen[uid]:
            seen[uid].add(group.pk)
            groups_by_user[uid].append(group)
    return groups_by_user


def _resolve_change_owner(
    row: dict[str, Any],
    user_ct_id: int,
    membership_ct_id: int | None,
    membership_owner: dict[int, int],
) -> int | None:
    ct_id = row["changed_object_type_id"]
    obj_id = row["changed_object_id"]
    if ct_id == user_ct_id:
        return obj_id
    if membership_ct_id is not None and ct_id == membership_ct_id:
        return membership_owner.get(obj_id)
    return None


def _batch_user_last_modified(
    items: list[Any],
    memberships_by_user: dict[int, Any],
) -> dict[int, str | None]:
    # inline import: app-registry: avoid AppRegistryNotReady at module-load time
    from core.managers import Scope
    from core.models import ObjectChange

    if not items:
        return {}
    user_ct = ContentType.objects.get_for_model(items[0])
    user_ids = [item.pk for item in items]
    change_filter = Q(changed_object_type=user_ct, changed_object_id__in=user_ids)
    membership_owner = {m.pk: uid for uid, m in memberships_by_user.items() if m is not None}
    membership_ct_id: int | None = None
    if membership_owner:
        membership_ct = ContentType.objects.get_for_model(Membership)
        membership_ct_id = membership_ct.pk
        change_filter |= Q(changed_object_type=membership_ct, changed_object_id__in=list(membership_owner))

    latest_by_user: dict[int, datetime] = {}
    rows = (
        ObjectChange.objects.for_scope(Scope.current())
        .filter(change_filter)
        .values("changed_object_type_id", "changed_object_id")
        .annotate(latest=Max("time"))
    )
    for row in rows:
        ts = row["latest"]
        uid = _resolve_change_owner(row, user_ct.pk, membership_ct_id, membership_owner)
        if ts is not None and uid is not None and (uid not in latest_by_user or ts > latest_by_user[uid]):
            latest_by_user[uid] = ts

    return {uid: (latest_by_user[uid].isoformat() if uid in latest_by_user else None) for uid in user_ids}


def _batch_scim_memberships(items: list[Any], tenant: Any) -> dict[int, Any]:
    if tenant is None:
        return {}
    memberships_by_user: dict[int, Any] = {}
    missing_items: list[Any] = []
    for item in items:
        cached = getattr(item, "_scim_membership", _UNSET)
        if cached is not _UNSET:
            memberships_by_user[item.pk] = cached
        elif (prefetched := getattr(item, "_scim_memberships", None)) is not None:
            membership = prefetched[0] if prefetched else None
            item._scim_membership = membership
            memberships_by_user[item.pk] = membership
        else:
            missing_items.append(item)
    if missing_items:
        loaded = {
            m.user_id: m
            for m in Membership.objects.filter(tenant=tenant, user_id__in=[item.pk for item in missing_items])
        }
        for item in missing_items:
            membership = loaded.get(item.pk)
            item._scim_membership = membership
            memberships_by_user[item.pk] = membership
    return memberships_by_user


class SCIMUserListSerializer(serializers.ListSerializer):
    """Batch-load SCIM user groups and ObjectChange lastModified once per page."""

    def to_representation(self, data: Any) -> list[Any]:
        iterable = data.all() if isinstance(data, models.manager.BaseManager) else data
        items = list(iterable)
        if not items:
            return []
        tenant = self.context.get("tenant")
        user_ids = [item.pk for item in items]
        memberships_by_user = _batch_scim_memberships(items, tenant)
        groups_by_user = _batch_user_groups(user_ids, tenant)
        last_modified_by_user = _batch_user_last_modified(items, memberships_by_user)

        child_ctx = self.child.context
        prev_groups = child_ctx.get("_scim_groups_by_user_id", _UNSET)
        prev_last_mod = child_ctx.get("_scim_last_modified_by_user_id", _UNSET)
        child_ctx["_scim_groups_by_user_id"] = groups_by_user
        child_ctx["_scim_last_modified_by_user_id"] = last_modified_by_user
        try:
            return [self.child.to_representation(item) for item in items]
        finally:
            if prev_groups is _UNSET:
                child_ctx.pop("_scim_groups_by_user_id", None)
            else:
                child_ctx["_scim_groups_by_user_id"] = prev_groups
            if prev_last_mod is _UNSET:
                child_ctx.pop("_scim_last_modified_by_user_id", None)
            else:
                child_ctx["_scim_last_modified_by_user_id"] = prev_last_mod


class SCIMGroupListSerializer(serializers.ListSerializer):
    """Batch-load SCIM group memberships once per page."""

    def to_representation(self, data: Any) -> list[Any]:
        iterable = data.all() if isinstance(data, models.manager.BaseManager) else data
        items = list(iterable)
        if not items:
            return []
        group_ids = [item.pk for item in items]
        tenant_by_group = {item.pk: item.tenant_id for item in items}
        members_by_group: dict[int, list[Any]] = {gid: [] for gid in group_ids}
        rows = GroupMembership.objects.filter(user_group_id__in=group_ids).select_related("membership__user")
        for gm in rows:
            if gm.membership.tenant_id == tenant_by_group.get(gm.user_group_id):
                members_by_group[gm.user_group_id].append(gm)

        child_ctx = self.child.context
        prev_members = child_ctx.get("_scim_members_by_group_id", _UNSET)
        child_ctx["_scim_members_by_group_id"] = members_by_group
        try:
            return [self.child.to_representation(item) for item in items]
        finally:
            if prev_members is _UNSET:
                child_ctx.pop("_scim_members_by_group_id", None)
            else:
                child_ctx["_scim_members_by_group_id"] = prev_members

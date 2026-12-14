from datetime import datetime
from typing import Any

from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.db.models import F, Max, Q
from rest_framework import serializers

from organization.models import Membership
from users.models import GroupMembership

_UNSET = object()


def _batch_user_groups(user_ids: list[int], tenant: Any) -> dict[int, list[Any]]:
    groups_by_user: dict[int, list[Any]] = {uid: [] for uid in user_ids}
    if tenant is None:
        return groups_by_user
    rows = GroupMembership.objects.filter(
        user_group__tenant=tenant,
        membership__tenant=tenant,
        membership__user_id__in=user_ids,
    ).select_related("user_group", "membership")
    for gm in rows:
        groups_by_user[gm.membership.user_id].append(gm.user_group)
    return groups_by_user


def _batch_user_last_modified(
    items: list[Any],
    memberships_by_user: dict[int, Any],
) -> dict[int, str | None]:
    # inline import: app-registry: avoid AppRegistryNotReady at module-load time
    from core.managers import Scope
    from core.models import ObjectChange

    user_ct = ContentType.objects.get_for_model(items[0])
    user_ids = [item.pk for item in items]
    change_filter = Q(changed_object_type=user_ct, changed_object_id__in=user_ids)
    membership_owner = {m.pk: uid for uid, m in memberships_by_user.items() if m is not None}
    if membership_owner:
        membership_ct = ContentType.objects.get_for_model(Membership)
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
        uid = (
            row["changed_object_id"]
            if row["changed_object_type_id"] == user_ct.pk
            else membership_owner.get(row["changed_object_id"])
        )
        if ts is not None and uid is not None and (uid not in latest_by_user or ts > latest_by_user[uid]):
            latest_by_user[uid] = ts

    return {uid: (latest_by_user[uid].isoformat() if uid in latest_by_user else None) for uid in user_ids}


def _batch_scim_memberships(items: list[Any], tenant: Any) -> dict[int, Any]:
    if tenant is None:
        return {}
    memberships_by_user: dict[int, Any] = {}
    missing_items: list[Any] = []
    for item in items:
        prefetched = getattr(item, "_scim_memberships", _UNSET)
        if prefetched is not _UNSET:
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
        child_ctx["_scim_groups_by_user_id"] = groups_by_user
        child_ctx["_scim_last_modified_by_user_id"] = last_modified_by_user
        try:
            return [self.child.to_representation(item) for item in items]
        finally:
            child_ctx.pop("_scim_groups_by_user_id", None)
            child_ctx.pop("_scim_last_modified_by_user_id", None)


class SCIMGroupListSerializer(serializers.ListSerializer):
    """Batch-load SCIM group memberships once per page."""

    def to_representation(self, data: Any) -> list[Any]:
        iterable = data.all() if isinstance(data, models.manager.BaseManager) else data
        items = list(iterable)
        if not items:
            return []
        group_ids = [item.pk for item in items]
        members_by_group: dict[int, list[Any]] = {gid: [] for gid in group_ids}
        rows = GroupMembership.objects.filter(
            user_group_id__in=group_ids,
            membership__tenant_id=F("user_group__tenant_id"),
        ).select_related("membership__user")
        for gm in rows:
            members_by_group[gm.user_group_id].append(gm)

        child_ctx = self.child.context
        child_ctx["_scim_members_by_group_id"] = members_by_group
        try:
            return [self.child.to_representation(item) for item in items]
        finally:
            child_ctx.pop("_scim_members_by_group_id", None)

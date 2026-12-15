from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.db.models import Q
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field, extend_schema_serializer
from rest_framework import serializers

from organization.models import Membership
from users.api.scim.list_serializers import SCIMGroupListSerializer, SCIMUserListSerializer
from users.models import GroupMembership, UserGroup

_UNSET = object()

User = get_user_model()


@extend_schema_serializer(component_name="SCIMName")
class SCIMNameSerializer(serializers.Serializer[dict[str, object]]):
    givenName = serializers.CharField(required=False, allow_blank=True, max_length=150)
    familyName = serializers.CharField(required=False, allow_blank=True, max_length=150)
    formatted = serializers.CharField(required=False, allow_blank=True, max_length=301)


@extend_schema_serializer(component_name="SCIMEmail")
class SCIMEmailSerializer(serializers.Serializer[dict[str, object]]):
    value = serializers.EmailField(max_length=254)
    primary = serializers.BooleanField(required=False)
    type = serializers.CharField(required=False, allow_blank=True, max_length=50)


@extend_schema_serializer(component_name="SCIMGroupReference")
class SCIMGroupReferenceSerializer(serializers.Serializer[dict[str, object]]):
    value = serializers.CharField()
    display = serializers.CharField(required=False, allow_blank=True)
    ref = serializers.CharField(required=False, allow_blank=True)

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self.fields["$ref"] = self.fields.pop("ref")


@extend_schema_serializer(component_name="SCIMMeta")
class SCIMMetaSerializer(serializers.Serializer[dict[str, object]]):
    resourceType = serializers.CharField()
    created = serializers.CharField(required=False, allow_blank=True)
    lastModified = serializers.CharField(required=False, allow_blank=True)
    location = serializers.CharField(required=False, allow_blank=True, allow_null=True)


@extend_schema_serializer(component_name="SCIMError")
class SCIMErrorSerializer(serializers.Serializer):
    schemas = serializers.ListField(child=serializers.CharField(), min_length=1)
    status = serializers.CharField()
    detail = serializers.CharField()
    scimType = serializers.CharField(required=False, allow_blank=True)


@extend_schema_serializer(component_name="SCIMUserInput")
class SCIMUserRequestSerializer(serializers.Serializer):
    schemas = serializers.ListField(child=serializers.CharField(), required=False, min_length=1)
    externalId = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=255)
    userName = serializers.CharField(max_length=150)
    name = SCIMNameSerializer(required=False)
    emails = SCIMEmailSerializer(many=True, required=False)
    active = serializers.BooleanField(required=False, default=True)


@extend_schema_serializer(component_name="SCIMPatchOperation")
class SCIMPatchOperationSerializer(serializers.Serializer):
    op = serializers.ChoiceField(choices=["add", "replace", "remove"])
    path = serializers.CharField(required=False, allow_blank=True)
    value = serializers.JSONField(required=False)


@extend_schema_serializer(component_name="SCIMPatchInput")
class SCIMPatchRequestSerializer(serializers.Serializer):
    schemas = serializers.ListField(child=serializers.CharField(), required=False, min_length=1)
    Operations = SCIMPatchOperationSerializer(many=True)


@extend_schema_serializer(component_name="SCIMGroupInput")
class SCIMGroupRequestSerializer(serializers.Serializer):
    schemas = serializers.ListField(child=serializers.CharField(), required=False, min_length=1)
    externalId = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=255)
    displayName = serializers.CharField(max_length=255)
    members = SCIMGroupReferenceSerializer(many=True, required=False)


class SCIMServiceProviderFeatureSerializer(serializers.Serializer):
    supported = serializers.BooleanField()
    maxOperations = serializers.IntegerField(required=False, min_value=0)
    maxPayloadSize = serializers.IntegerField(required=False, min_value=0)
    maxResults = serializers.IntegerField(required=False, min_value=0)


class SCIMAuthenticationSchemeSerializer(serializers.Serializer):
    name = serializers.CharField()
    description = serializers.CharField()
    specUri = serializers.URLField()
    type = serializers.CharField()
    primary = serializers.BooleanField(required=False)


@extend_schema_serializer(component_name="SCIMServiceProviderConfig")
class SCIMServiceProviderConfigSerializer(serializers.Serializer):
    schemas = serializers.ListField(child=serializers.CharField(), min_length=1)
    patch = SCIMServiceProviderFeatureSerializer()
    bulk = SCIMServiceProviderFeatureSerializer()
    filter = SCIMServiceProviderFeatureSerializer()
    changePassword = SCIMServiceProviderFeatureSerializer()
    sort = SCIMServiceProviderFeatureSerializer()
    etag = SCIMServiceProviderFeatureSerializer()
    authenticationSchemes = SCIMAuthenticationSchemeSerializer(many=True)


class _SCIMUserResource(Protocol):
    pk: int
    scim_id: UUID
    username: str
    first_name: str
    last_name: str
    email: str
    is_active: bool
    date_joined: datetime | None


class _SCIMMembershipResource(Protocol):
    pk: int
    external_id: str | None
    is_active: bool


class _SCIMGroupResource(Protocol):
    pk: int
    tenant_id: int
    scim_id: UUID
    name: str
    created_at: datetime | None
    updated_at: datetime | None


def _scim_base_path(context: dict[str, Any]) -> str:
    tenant_slug = context.get("tenant_slug", "")
    return context.get("scim_base_path") or (f"/api/tenants/{tenant_slug}/scim/v2" if tenant_slug else "")


@extend_schema_serializer(component_name="SCIMUser")
class SCIMUserSerializer(serializers.ModelSerializer[models.Model]):
    schemas = serializers.SerializerMethodField(read_only=True)
    id = serializers.UUIDField(source="scim_id", read_only=True)
    userName = serializers.CharField(source="username")
    externalId = serializers.SerializerMethodField(allow_null=True)
    name = serializers.SerializerMethodField(required=False)
    emails = serializers.SerializerMethodField(required=False)
    active = serializers.SerializerMethodField()
    groups = serializers.SerializerMethodField(read_only=True)
    meta = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = User
        fields = ["schemas", "id", "externalId", "userName", "name", "emails", "active", "groups", "meta"]
        read_only_fields = ["id", "externalId", "schemas", "groups", "meta"]
        list_serializer_class = SCIMUserListSerializer

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_schemas(self, obj: _SCIMUserResource) -> list[str]:
        return ["urn:ietf:params:scim:schemas:core:2.0:User"]

    def _get_scim_membership(self, obj: _SCIMUserResource) -> _SCIMMembershipResource | None:
        cached = getattr(obj, "_scim_membership", _UNSET)
        if cached is not _UNSET:
            return cached
        prefetched = getattr(obj, "_scim_memberships", None)
        if prefetched is not None:
            membership = prefetched[0] if prefetched else None
        else:
            tenant = self.context.get("tenant")
            membership = Membership.objects.filter(user=obj, tenant=tenant).first() if tenant is not None else None
        obj._scim_membership = membership
        return membership

    @extend_schema_field(OpenApiTypes.STR)
    def get_externalId(self, obj: _SCIMUserResource) -> str | None:
        membership = self._get_scim_membership(obj)
        return membership.external_id if membership and membership.external_id else None

    def get_active(self, obj: _SCIMUserResource) -> bool:
        # SCIM is tenant-scoped: report the user's active state IN THIS TENANT, i.e. the
        # membership flag (so an IdP that de-provisioned this tenant via active=false sees
        # active=false), gated by the global flag (a globally disabled user is inactive
        # everywhere). Falls back to the global flag if no tenant context is present.
        if not obj.is_active:
            return False
        tenant = self.context.get("tenant")
        if tenant is None:
            return bool(obj.is_active)
        membership = self._get_scim_membership(obj)
        return bool(membership and membership.is_active)

    @extend_schema_field(SCIMNameSerializer)
    def get_name(self, obj: _SCIMUserResource) -> dict[str, str]:
        return {
            "givenName": obj.first_name or "",
            "familyName": obj.last_name or "",
            "formatted": f"{obj.first_name} {obj.last_name}".strip() or obj.username,
        }

    @extend_schema_field(SCIMEmailSerializer(many=True))
    def get_emails(self, obj: _SCIMUserResource) -> list[dict[str, str | bool]]:
        if obj.email:
            return [{"value": obj.email, "primary": True, "type": "work"}]
        return []

    @extend_schema_field(SCIMGroupReferenceSerializer(many=True))
    def get_groups(self, obj: _SCIMUserResource) -> list[dict[str, str]]:
        tenant = self.context.get("tenant")
        if not tenant:
            return []
        batched = self.context.get("_scim_groups_by_user_id")
        if batched is not None:
            user_groups = batched.get(obj.pk, ())
        else:
            # SCIM group discovery is ownership-scoped. Provider groups projected into
            # this tenant are authorization details, not directory groups owned by the
            # customer, and must not leak through its SCIM endpoint.
            user_groups = UserGroup.objects.filter(
                tenant=tenant,
                group_memberships__membership__user=obj,
                group_memberships__membership__tenant=tenant,
            ).distinct()
        base_path = _scim_base_path(self.context)
        return [
            {
                "value": str(g.scim_id),
                "display": g.name,
                **({"$ref": f"{base_path}/Groups/{g.scim_id}"} if base_path else {}),
            }
            for g in user_groups
        ]

    @extend_schema_field(SCIMMetaSerializer)
    def get_meta(self, obj: _SCIMUserResource) -> dict[str, str]:
        created_str = obj.date_joined.isoformat() if obj.date_joined else ""
        last_modified_str = self._get_last_modified(obj) or created_str
        base_path = _scim_base_path(self.context)
        return {
            "resourceType": "User",
            "created": created_str,
            "lastModified": last_modified_str,
            "location": f"{base_path}/Users/{obj.scim_id}" if base_path else "",
        }

    def _get_last_modified(self, obj: _SCIMUserResource) -> str | None:
        batched = self.context.get("_scim_last_modified_by_user_id")
        if batched is not None:
            return batched.get(obj.pk)
        # inline import: app-registry: avoid AppRegistryNotReady at module-load time
        from core.managers import Scope
        from core.models import ObjectChange

        user_ct = ContentType.objects.get_for_model(obj)
        change_filter = Q(changed_object_type=user_ct, changed_object_id=obj.pk)
        tenant = self.context.get("tenant")
        if tenant is not None:
            membership = self._get_scim_membership(obj)
            if membership is not None:
                membership_ct = ContentType.objects.get_for_model(Membership)
                change_filter |= Q(changed_object_type=membership_ct, changed_object_id=membership.pk)
        last_change = (
            ObjectChange.objects.for_scope(Scope.current())
            .filter(change_filter)
            .order_by("-time")
            .values_list("time", flat=True)
            .first()
        )
        return last_change.isoformat() if last_change else None


@extend_schema_serializer(component_name="SCIMGroup")
class SCIMGroupSerializer(serializers.ModelSerializer[models.Model]):
    schemas = serializers.SerializerMethodField(read_only=True)
    id = serializers.UUIDField(source="scim_id", read_only=True)
    displayName = serializers.CharField(source="name")
    externalId = serializers.CharField(source="external_id", read_only=True, allow_null=True)
    members = serializers.SerializerMethodField(required=False)
    meta = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = UserGroup
        fields = ["schemas", "id", "externalId", "displayName", "members", "meta"]
        read_only_fields = ["id", "externalId", "schemas", "meta"]
        list_serializer_class = SCIMGroupListSerializer

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_schemas(self, obj: _SCIMGroupResource) -> list[str]:
        return ["urn:ietf:params:scim:schemas:core:2.0:Group"]

    @extend_schema_field(SCIMGroupReferenceSerializer(many=True))
    def get_members(self, obj: _SCIMGroupResource) -> list[dict[str, str]]:
        # A group contains tenant Membership principals, never arbitrary global users.
        # The owner predicate is redundant for valid rows, but keeps serialization
        # fail-closed if pre-constraint data is ever imported.
        base_path = _scim_base_path(self.context)
        batched = self.context.get("_scim_members_by_group_id")
        if batched is not None:
            group_memberships = batched.get(obj.pk, ())
        else:
            group_memberships = GroupMembership.objects.filter(
                user_group=obj,
                membership__tenant=obj.tenant,
            ).select_related("membership__user")
        return [
            {
                "value": str(group_membership.membership.user.scim_id),
                "display": group_membership.membership.user.username,
                **({"$ref": f"{base_path}/Users/{group_membership.membership.user.scim_id}"} if base_path else {}),
            }
            for group_membership in group_memberships
        ]

    @extend_schema_field(SCIMMetaSerializer)
    def get_meta(self, obj: _SCIMGroupResource) -> dict[str, str]:
        created_str = obj.created_at.isoformat() if hasattr(obj, "created_at") and obj.created_at else ""
        updated_str = obj.updated_at.isoformat() if hasattr(obj, "updated_at") and obj.updated_at else created_str
        base_path = _scim_base_path(self.context)
        return {
            "resourceType": "Group",
            "created": created_str,
            "lastModified": updated_str,
            "location": f"{base_path}/Groups/{obj.scim_id}" if base_path else "",
        }


@extend_schema_serializer(component_name="SCIMUserListResponse")
class SCIMUserListResponseSerializer(serializers.Serializer):
    schemas = serializers.ListField(child=serializers.CharField(), min_length=1)
    totalResults = serializers.IntegerField(min_value=0)
    itemsPerPage = serializers.IntegerField(min_value=0)
    startIndex = serializers.IntegerField(min_value=1)
    Resources = SCIMUserSerializer(many=True)


@extend_schema_serializer(component_name="SCIMGroupListResponse")
class SCIMGroupListResponseSerializer(serializers.Serializer):
    schemas = serializers.ListField(child=serializers.CharField(), min_length=1)
    totalResults = serializers.IntegerField(min_value=0)
    itemsPerPage = serializers.IntegerField(min_value=0)
    startIndex = serializers.IntegerField(min_value=1)
    Resources = SCIMGroupSerializer(many=True)

"""REST transport for the tenant-scoped discovery upsert endpoint (#1260).

The view is intentionally thin: strict request serializers reject malformed
envelopes and unknown fields before any domain code runs, the active tenant is
resolved fail-closed from the bound token or single-tenant session scope, and
all matching, validation and writes run through
``assets.services.discovery_upsert.upsert_discovered_assets``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.utils.translation import gettext_lazy as _
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.settings import api_settings
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from assets.services.discovery_upsert import (
    MAX_BATCH_SIZE,
    MAX_INSTALLED_SOFTWARE,
    DiscoveryUpsertInputError,
    upsert_discovered_assets,
)
from core.managers import get_current_all_accessible, get_current_tenant, get_current_tenant_group
from organization.models import Tenant

_SOURCE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")


class StrictDiscoveryInputSerializer(serializers.Serializer):
    """Reject unknown request members while allowing empty nested item/patch objects."""

    def to_internal_value(self, data: object) -> object:
        if isinstance(data, Mapping):
            _reject_unknown_keys(data, self.fields)
        return super().to_internal_value(data)


class StrictBooleanField(serializers.BooleanField):
    """Accept JSON booleans only; never coerce strings or integers."""

    def to_internal_value(self, data: Any) -> bool:
        if type(data) is not bool:
            self.fail("invalid")
        return data


class StrictCharField(serializers.CharField):
    """Reject non-string values without trimming or coercing them."""

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("trim_whitespace", False)
        super().__init__(**kwargs)

    def to_internal_value(self, data: Any) -> str:
        if not isinstance(data, str):
            self.fail("invalid")
        return super().to_internal_value(data)


class DiscoverySpecificationPatchSerializer(StrictDiscoveryInputSerializer):
    set = serializers.JSONField(required=False, allow_null=True)
    clear = serializers.ListField(
        child=StrictCharField(allow_blank=True),
        required=False,
        allow_null=True,
        allow_empty=True,
    )


class DiscoveryInstalledSoftwareSerializer(StrictDiscoveryInputSerializer):
    name = StrictCharField(required=False, allow_null=True, allow_blank=True)
    publisher = StrictCharField(required=False, allow_null=True, allow_blank=True)
    version = StrictCharField(required=False, allow_null=True, allow_blank=True)
    install_date = StrictCharField(required=False, allow_null=True, allow_blank=True)
    last_seen_at = StrictCharField(required=False, allow_null=True, allow_blank=True)


def _reject_unknown_keys(data: Mapping[str, Any], allowed: Mapping[str, Any] | tuple[str, ...]) -> None:
    unknown = sorted(set(data) - set(allowed))
    if unknown:
        raise serializers.ValidationError({name: _("Unknown field.") for name in unknown})


_PATCH_KEYS = ("set", "clear")
_SOFTWARE_KEYS = ("name", "publisher", "version", "install_date", "last_seen_at")


class DiscoveryItemSerializer(StrictDiscoveryInputSerializer):
    """Schema-typed item serializer that delegates value validation to the service.

    Unknown keys are rejected here (400); malformed field values, dates, facts,
    patches and software entries pass through raw so the service reports them
    as structured per-item ``error`` results.
    """

    external_id = StrictCharField(required=False, allow_null=True, allow_blank=True)
    serial_number = StrictCharField(required=False, allow_null=True, allow_blank=True)
    asset_tag = StrictCharField(required=False, allow_null=True, allow_blank=True)
    name = StrictCharField(required=False, allow_null=True, allow_blank=True)
    manufacturer = StrictCharField(required=False, allow_null=True, allow_blank=True)
    model = StrictCharField(required=False, allow_null=True, allow_blank=True)
    category = StrictCharField(required=False, allow_null=True, allow_blank=True)
    asset_role = StrictCharField(required=False, allow_null=True, allow_blank=True)
    status = StrictCharField(required=False, allow_null=True, allow_blank=True)
    location = StrictCharField(required=False, allow_null=True, allow_blank=True)
    cost_center = StrictCharField(required=False, allow_null=True, allow_blank=True)
    primary_user_upn = StrictCharField(required=False, allow_null=True, allow_blank=True)
    last_seen_at = StrictCharField(required=False, allow_null=True, allow_blank=True)
    facts = serializers.JSONField(required=False, allow_null=True)
    specification_patch = DiscoverySpecificationPatchSerializer(required=False, allow_null=True)
    installed_software = DiscoveryInstalledSoftwareSerializer(
        many=True,
        required=False,
        allow_null=True,
        max_length=MAX_INSTALLED_SOFTWARE,
    )

    def to_internal_value(self, data: object) -> dict[str, Any]:
        if not isinstance(data, Mapping):
            raise serializers.ValidationError(_("Expected an object."))
        _reject_unknown_keys(data, self.fields)
        patch = data.get("specification_patch")
        if isinstance(patch, Mapping):
            _reject_unknown_keys(patch, _PATCH_KEYS)
        software = data.get("installed_software")
        if isinstance(software, list):
            for entry in software:
                if isinstance(entry, Mapping):
                    _reject_unknown_keys(entry, _SOFTWARE_KEYS)
        return dict(data)


def _max_batch_size() -> int:
    return max(1, int(getattr(settings, "ITAMBOX_DISCOVERY_MAX_BATCH_SIZE", MAX_BATCH_SIZE)))


class DiscoveryUpsertInputSerializer(StrictDiscoveryInputSerializer):
    source = StrictCharField(required=True, allow_blank=False, max_length=64)
    dry_run = StrictBooleanField(required=False, default=False)
    mode = serializers.ChoiceField(choices=("upsert", "update_only"), required=False, default="upsert")
    atomic = StrictBooleanField(required=False, default=False)
    software_sync_mode = serializers.ChoiceField(
        choices=("merge", "replace", "ignore"),
        required=False,
        default="merge",
    )
    create_missing_catalog = StrictBooleanField(required=False, default=False)
    default_status = StrictCharField(required=False, allow_null=True, allow_blank=True)
    items = DiscoveryItemSerializer(many=True, allow_empty=False)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields["items"].max_length = _max_batch_size()

    def validate_source(self, value: str) -> str:
        if not _SOURCE_PATTERN.fullmatch(value):
            raise serializers.ValidationError(_("source must match ^[a-z0-9][a-z0-9_-]{1,63}$."))
        return value


class DiscoveryConflictCandidateResponseSerializer(serializers.Serializer):
    asset_id = serializers.IntegerField()
    asset_tag = serializers.CharField(allow_null=True)
    matched_on = serializers.CharField()


class DiscoveryConflictResponseSerializer(serializers.Serializer):
    code = serializers.CharField()
    detail = serializers.CharField()
    candidates = DiscoveryConflictCandidateResponseSerializer(many=True)


class DiscoverySoftwareSummaryResponseSerializer(serializers.Serializer):
    created = serializers.IntegerField()
    updated = serializers.IntegerField()
    unchanged = serializers.IntegerField()
    removed = serializers.IntegerField()


class DiscoveryResultResponseSerializer(serializers.Serializer):
    index = serializers.IntegerField()
    external_id = serializers.CharField(allow_null=True)
    serial_number = serializers.CharField(allow_null=True)
    action = serializers.ChoiceField(choices=("create", "update", "unchanged", "skipped", "conflict", "error"))
    matched_by = serializers.CharField(allow_null=True)
    asset_id = serializers.IntegerField(allow_null=True)
    asset_tag = serializers.CharField(allow_null=True)
    changes = serializers.DictField()
    specification_changes = serializers.DictField()
    facts_updated = serializers.ListField(child=serializers.CharField())
    software = DiscoverySoftwareSummaryResponseSerializer(allow_null=True)
    warnings = serializers.ListField(child=serializers.CharField())
    conflict = DiscoveryConflictResponseSerializer(allow_null=True)
    errors = serializers.ListField(child=serializers.CharField(), allow_null=True)


class DiscoverySummaryResponseSerializer(serializers.Serializer):
    total = serializers.IntegerField()
    created = serializers.IntegerField()
    updated = serializers.IntegerField()
    unchanged = serializers.IntegerField()
    skipped = serializers.IntegerField()
    conflicts = serializers.IntegerField()
    errors = serializers.IntegerField()
    software_upserted = serializers.IntegerField()
    software_removed = serializers.IntegerField()


class DiscoveryTenantResponseSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    slug = serializers.CharField()


class DiscoveryUpsertResponseSerializer(serializers.Serializer):
    dry_run = serializers.BooleanField()
    source = serializers.CharField()
    tenant = DiscoveryTenantResponseSerializer()
    atomic = serializers.BooleanField()
    summary = DiscoverySummaryResponseSerializer()
    results = DiscoveryResultResponseSerializer(many=True)


class DiscoveryErrorResponseSerializer(serializers.Serializer):
    detail = serializers.CharField(required=False)
    errors = serializers.ListField(child=serializers.CharField(), required=False)


def _has_aggregate_scope(request: Any) -> bool:
    return (
        get_current_tenant_group() is not None
        or getattr(request, "active_tenant_group", None) is not None
        or bool(get_current_all_accessible())
        or bool(getattr(request, "active_all_accessible", False))
    )


def _token_bound_tenant(request: Any) -> Tenant | None:
    auth = getattr(request, "auth", None)
    token_tenant_id = getattr(auth, "tenant_id", None)
    if token_tenant_id is None:
        return None
    tenant = getattr(auth, "tenant", None)
    if tenant is None or getattr(tenant, "pk", None) != token_tenant_id:
        raise PermissionDenied(_("Discovery upsert requires a single active tenant."))
    return tenant


def _resolve_single_tenant(request: Any) -> Tenant:
    """Resolve the single active tenant, failing closed for aggregate/unbound scopes."""
    if _has_aggregate_scope(request):
        raise PermissionDenied(_("Discovery upsert requires a single active tenant."))
    token_tenant = _token_bound_tenant(request)
    current_tenant = get_current_tenant()
    request_tenant = getattr(request, "active_tenant", None)
    if token_tenant is not None:
        if current_tenant is not None and current_tenant.pk != token_tenant.pk:
            raise PermissionDenied(_("Discovery upsert requires a single active tenant."))
        if request_tenant is not None and request_tenant.pk != token_tenant.pk:
            raise PermissionDenied(_("Discovery upsert requires a single active tenant."))
        tenant: Tenant | None = token_tenant
    else:
        if current_tenant is None or request_tenant is None or current_tenant.pk != request_tenant.pk:
            raise PermissionDenied(_("Discovery upsert requires a single active tenant."))
        tenant = current_tenant
    if tenant is None or not tenant.pk or getattr(tenant, "deleted_at", None) is not None:
        raise PermissionDenied(_("Discovery upsert requires an active tenant."))
    return tenant


def _query_dry_run(request: Any) -> bool | None:
    raw = request.query_params.get("dry_run")
    if raw is None:
        return None
    normalized = raw.strip().lower()
    if normalized == "true":
        return True
    if normalized == "false":
        return False
    raise serializers.ValidationError({"dry_run": _("dry_run must be 'true' or 'false'.")})


def _resolve_dry_run(request: Any, *, body_has_value: bool, body_value: bool) -> bool:
    query_value = _query_dry_run(request)
    if query_value is None:
        return body_value
    if body_has_value and body_value != query_value:
        raise serializers.ValidationError(
            {"dry_run": _("Conflicting dry_run values in the query string and request body.")}
        )
    return query_value


def _input_error_response(exc: DiscoveryUpsertInputError) -> Response:
    errors = exc.errors or [str(exc)]
    return Response(
        {"detail": errors[0], "errors": errors},
        status=status.HTTP_400_BAD_REQUEST,
    )


def _report_response(report: Mapping[str, Any]) -> Response:
    summary = report.get("summary", {})
    if report.get("atomic") and summary.get("conflicts"):
        return Response(report, status=status.HTTP_409_CONFLICT)
    if report.get("atomic") and summary.get("errors"):
        return Response(report, status=status.HTTP_400_BAD_REQUEST)
    return Response(report, status=status.HTTP_200_OK)


class AssetDiscoveryUpsertView(APIView):
    """Idempotent, tenant-scoped discovery upsert endpoint (#1260)."""

    permission_classes = [IsAuthenticated]
    throttle_classes = [*api_settings.DEFAULT_THROTTLE_CLASSES, ScopedRateThrottle]
    throttle_scope = "discovery_upsert"

    @extend_schema(
        request=DiscoveryUpsertInputSerializer,
        responses={
            200: DiscoveryUpsertResponseSerializer,
            400: DiscoveryErrorResponseSerializer,
            401: DiscoveryErrorResponseSerializer,
            403: DiscoveryErrorResponseSerializer,
            409: DiscoveryUpsertResponseSerializer,
            429: DiscoveryErrorResponseSerializer,
        },
        parameters=[
            OpenApiParameter(
                name="dry_run",
                type=OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    "Preview matching, validation and planned diffs without writing. "
                    "When both the query parameter and the body `dry_run` are supplied "
                    "they must agree or the request fails with 400."
                ),
            )
        ],
        summary="Upsert discovered assets",
        description=(
            "Idempotently ingest a batch of externally discovered assets for one "
            "explicitly bound tenant. Matching resolves `(source, external_id)` and "
            "case-insensitive `serial_number`; conflicts are reported per item."
        ),
    )
    def post(self, request: Any) -> Response:
        raw_data = request.data
        serializer = DiscoveryUpsertInputSerializer(data=raw_data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        body_has_dry_run = isinstance(raw_data, Mapping) and "dry_run" in raw_data
        dry_run = _resolve_dry_run(
            request,
            body_has_value=body_has_dry_run,
            body_value=data["dry_run"],
        )
        tenant = _resolve_single_tenant(request)
        try:
            report = upsert_discovered_assets(
                tenant,
                request.user,
                data["source"],
                data["items"],
                dry_run=dry_run,
                mode=data["mode"],
                atomic=data["atomic"],
                software_sync_mode=data["software_sync_mode"],
                create_missing_catalog=data["create_missing_catalog"],
                default_status=data.get("default_status"),
            )
        except DiscoveryUpsertInputError as exc:
            return _input_error_response(exc)
        return _report_response(report)

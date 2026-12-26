"""Discovery upsert orchestration for externally discovered assets (#1260).

The service is deliberately independent of the REST layer: callers pass the
active tenant, the authenticated actor, the normalized discovery source and the
raw item mappings.  Planning is side-effect free (used directly by
``dry_run=True``) and live execution re-plans every item under row locks inside
a per-item savepoint.  All writes run through the canonical model and
specification services so audit, archive and validation rules stay intact.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from datetime import timezone as dt_timezone
from types import SimpleNamespace

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import F, Q
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from django.utils.text import slugify

from assets.choices import StatusTypeChoices
from assets.models import (
    Asset,
    AssetDiscoveryLink,
    AssetRole,
    AssetStateMachine,
    AssetTagSequence,
    AssetType,
    Category,
    Manufacturer,
    StatusLabel,
)
from assets.services.specifications._command_support import (
    json_values_equal,
    load_effective_definition,
    normalize_patch,
    resource_revision_for_owner,
    stored_values_for,
)
from assets.services.specifications.commands import update_asset_specifications
from assets.services.specifications.contracts import (
    AssetId,
    AssetTypeId,
    CommandRejectedDTO,
    DefinitionRevision,
    DestinationAssetTypeSelectionDTO,
    SpecificationPatchDTO,
)
from assets.services.specifications.messages import specification_message
from core.managers import Scope
from extras.services.custom_field_data import actor_change_context, write_custom_field_data
from extras.services.specifications.composition import SpecificationDefinitionError
from organization.access import authorize_tenant_operation
from organization.models import AssetHolder, CostCenter, Location, Tenant
from organization.services.access_scope import (
    AccessScopeResolutionRequestDTO,
    AccessScopeResolvedDTO,
    ActorContextDTO,
    ActorId,
    RequestedScopeSelectorDTO,
    ResolvedAccessAuthorizationDTO,
    TenantId,
    authentication_revision_for_actor,
    resolve_access_scope,
)
from software.models import InstalledSoftware, Software

MAX_BATCH_SIZE = 200
MAX_INSTALLED_SOFTWARE = 2000
MAX_FACTS_BYTES = 64 * 1024
MAX_FACTS_KEYS = 100

_SOURCE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")

_ALLOWED_ITEM_KEYS = frozenset(
    {
        "external_id",
        "serial_number",
        "asset_tag",
        "name",
        "manufacturer",
        "model",
        "category",
        "asset_role",
        "status",
        "location",
        "cost_center",
        "primary_user_upn",
        "last_seen_at",
        "facts",
        "specification_patch",
        "installed_software",
    }
)
_ALLOWED_SOFTWARE_KEYS = frozenset({"name", "publisher", "version", "install_date", "last_seen_at"})
_ALLOWED_PATCH_KEYS = frozenset({"set", "clear"})
_DEPLOYED_MESSAGE = "The deployed status is managed by checkout and check-in."


class DiscoveryUpsertInputError(ValueError):
    """Batch-level invalid input (API ``400 Bad Request``)."""

    def __init__(self, errors: str | Sequence[str]) -> None:
        if isinstance(errors, str):
            errors = [errors]
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


class _ItemError(Exception):
    """An item-level failure raised while applying a planned mutation."""

    def __init__(self, messages: Sequence[str]) -> None:
        self.messages = list(messages) or ["The item could not be processed."]
        super().__init__("; ".join(self.messages))


class _RollbackBatch(Exception):
    def __init__(self, results: list[dict]) -> None:
        self.results = results
        super().__init__("atomic batch rollback")


@dataclass
class _NormalizedSoftware:
    name: str
    publisher: str | None
    version: str
    install_date: date | None
    last_seen_at: datetime | None


@dataclass
class _NormalizedItem:
    index: int
    external_id: str | None
    serial_number: str | None
    asset_tag: str | None
    name: str | None
    manufacturer: str | None
    model: str | None
    category: str | None
    asset_role: str | None
    status: str | None
    location: str | None
    cost_center: str | None
    primary_user_upn: str | None
    last_seen_at: datetime | None
    last_seen_at_provided: bool
    facts: dict
    spec_set: dict
    spec_clear: tuple[str, ...]
    installed_software: tuple[_NormalizedSoftware, ...] | None
    errors: tuple[str, ...]


@dataclass
class _BatchInput:
    source: str
    items: tuple[_NormalizedItem, ...]
    dry_run: bool
    mode: str
    atomic: bool
    software_sync_mode: str
    create_missing_catalog: bool
    default_status: str | None


class _PermissionChecker:
    def __init__(self, actor: object, tenant: Tenant) -> None:
        self.actor = actor
        self.tenant = tenant
        self._cache: dict[str, bool] = {}

    def has(self, perm: str) -> bool:
        if perm not in self._cache:
            self._cache[perm] = bool(authorize_tenant_operation(self.actor, self.tenant, perm))
        return self._cache[perm]

    def require(self, perm: str) -> None:
        if not self.has(perm):
            raise PermissionDenied(f"Missing required permission: {perm}.")


@dataclass
class _Context:
    tenant: Tenant
    actor: object
    source: str
    mode: str
    dry_run: bool
    atomic: bool
    software_sync_mode: str
    create_missing_catalog: bool
    scope: Scope
    now: datetime
    default_status: StatusLabel | None
    perms: _PermissionChecker


@dataclass
class _MatchResult:
    outcome: str
    asset: Asset | None = None
    link: AssetDiscoveryLink | None = None
    matched_by: str | None = None
    link_create: bool = False
    link_external_id: str | None = None
    conflict_code: str | None = None
    conflict_detail: str = ""
    candidates: list[dict] = field(default_factory=list)


@dataclass
class _ManufacturerPlan:
    name: str
    instance: Manufacturer | None = None
    create: bool = False
    slug: str | None = None


@dataclass
class _AssetTypePlan:
    existing: AssetType | None
    manufacturer: _ManufacturerPlan | None
    model: str | None
    category: Category | None
    asset_role: AssetRole | None
    create: bool = False
    slug_preview: str | None = None

    @property
    def label(self) -> str | None:
        if self.existing is not None:
            return self.existing.slug
        return self.slug_preview


@dataclass
class _ResolvedRefs:
    status: StatusLabel | None = None
    asset_role: AssetRole | None = None
    location: Location | None = None
    cost_center: CostCenter | None = None
    category: Category | None = None
    asset_type: _AssetTypePlan | None = None
    errors: list[str] = field(default_factory=list)


@dataclass
class _SpecPlan:
    apply: bool
    type_changed: bool
    target_type: AssetType | None
    proposed_values: dict
    changes: dict
    patch_set: dict
    patch_clear: tuple[str, ...]
    errors: list[str] = field(default_factory=list)
    target_type_plan: _AssetTypePlan | None = None
    is_create: bool = False


@dataclass
class _PlannedSoftware:
    name: str
    instance: Software | None
    publisher_plan: _ManufacturerPlan | None
    create: bool
    key: tuple
    publisher_name: str = ""


@dataclass
class _SoftwareEntryPlan:
    entry: _NormalizedSoftware
    planned: _PlannedSoftware
    existing: InstalledSoftware | None
    action: str
    updates: dict = field(default_factory=dict)


@dataclass
class _SoftwarePlan:
    entries: list[_SoftwareEntryPlan] = field(default_factory=list)
    removed: list[InstalledSoftware] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def created(self) -> int:
        return sum(1 for entry in self.entries if entry.action == "create")

    @property
    def updated(self) -> int:
        return sum(1 for entry in self.entries if entry.action == "update")

    @property
    def unchanged(self) -> int:
        return sum(1 for entry in self.entries if entry.action == "unchanged")


@dataclass
class _LinkFactsPlan:
    facts: dict
    changed: tuple[str, ...]
    payload_hash: str
    error: str | None = None


@dataclass
class _ItemPlan:
    item: _NormalizedItem
    action: str
    matched_by: str | None = None
    asset: Asset | None = None
    link: AssetDiscoveryLink | None = None
    link_create: bool = False
    link_external_id: str | None = None
    link_facts: dict = field(default_factory=dict)
    link_payload_hash: str = ""
    link_last_seen: datetime | None = None
    changes: dict = field(default_factory=dict)
    asset_updates: dict = field(default_factory=dict)
    spec_plan: _SpecPlan | None = None
    software_plan: _SoftwarePlan | None = None
    facts_updated: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    conflict: dict | None = None
    errors: list[str] | None = None
    asset_type_plan: _AssetTypePlan | None = None
    role_obj: AssetRole | None = None
    status_obj: StatusLabel | None = None
    location_obj: Location | None = None
    cost_center_obj: CostCenter | None = None
    category_obj: Category | None = None
    planned_tag: str | None = None


# ── Input normalization ─────────────────────────────────────────────────────


def _parse_text(value: object, label: str, errors: list[str], *, max_length: int | None = None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        errors.append(f"{label} must be a string.")
        return None
    text = value.strip()
    if not text:
        return None
    if max_length is not None and len(text) > max_length:
        errors.append(f"{label} must not exceed {max_length} characters.")
        return text[:max_length]
    return text


def _normalize_json_value(value: object) -> object:
    if value is None or type(value) in (bool, int, str):
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("non-finite number")
        return value
    if isinstance(value, list):
        return [_normalize_json_value(item) for item in value]
    if isinstance(value, dict):
        result: dict[str, object] = {}
        for key, nested in value.items():
            if type(key) is not str:
                raise ValueError("non-string key")
            result[key] = _normalize_json_value(nested)
        return result
    raise ValueError("not a JSON value")


def _normalize_facts(raw: object, index: int) -> tuple[dict, str | None]:
    if not isinstance(raw, dict):
        return {}, "facts must be a JSON object."
    if len(raw) > MAX_FACTS_KEYS:
        raise DiscoveryUpsertInputError(
            f"items[{index}].facts must not contain more than {MAX_FACTS_KEYS} top-level keys."
        )
    try:
        facts = _normalize_json_value(raw)
    except ValueError:
        return {}, "facts must contain only finite JSON values with string keys."
    encoded = json.dumps(facts, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(encoded) > MAX_FACTS_BYTES:
        raise DiscoveryUpsertInputError(f"items[{index}].facts must not exceed {MAX_FACTS_BYTES} bytes of JSON.")
    return facts, None  # type: ignore[return-value]


def _parse_datetime(value: object, label: str, errors: list[str]) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        errors.append(f"{label} must be an ISO-8601 datetime string.")
        return None
    parsed = parse_datetime(value.strip())
    if parsed is None:
        errors.append(f"{label} must be an ISO-8601 datetime string.")
        return None
    if timezone.is_naive(parsed):
        parsed = parsed.replace(tzinfo=dt_timezone.utc)
    return parsed


def _parse_date(value: object, label: str, errors: list[str]) -> date | None:
    if value is None:
        return None
    if not isinstance(value, str):
        errors.append(f"{label} must be an ISO-8601 date string.")
        return None
    parsed = parse_date(value.strip())
    if parsed is None:
        errors.append(f"{label} must be an ISO-8601 date string.")
    return parsed


def _parse_patch_set(raw: object, errors: list[str]) -> dict:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        errors.append("specification_patch.set must be an object.")
        return {}
    set_values: dict = {}
    for key, value in raw.items():
        if type(key) is not str or not key.strip():
            errors.append("specification_patch.set keys must be non-empty strings.")
            continue
        try:
            set_values[key] = _normalize_json_value(value)
        except ValueError:
            errors.append(f"specification_patch.set['{key}'] must be a JSON value.")
    return set_values


def _parse_patch_clear(raw: object, errors: list[str]) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        errors.append("specification_patch.clear must be a list of field keys.")
        return ()
    clear_keys: list[str] = []
    for key in raw:
        if type(key) is not str or not key.strip():
            errors.append("specification_patch.clear keys must be non-empty strings.")
            continue
        clear_keys.append(key)
    return tuple(clear_keys)


def _parse_spec_patch(raw: object, index: int, errors: list[str]) -> tuple[dict, tuple[str, ...]]:
    if raw is None:
        return {}, ()
    if not isinstance(raw, dict):
        errors.append("specification_patch must be an object.")
        return {}, ()
    unknown = set(raw) - _ALLOWED_PATCH_KEYS
    if unknown:
        raise DiscoveryUpsertInputError(
            f"items[{index}].specification_patch has unknown field(s): {', '.join(sorted(map(str, unknown)))}."
        )
    return _parse_patch_set(raw.get("set"), errors), _parse_patch_clear(raw.get("clear"), errors)


def _parse_installed_software(
    raw: object, index: int, errors: list[str], fallback_last_seen: datetime | None
) -> tuple[_NormalizedSoftware, ...] | None:
    if raw is None:
        return None
    if not isinstance(raw, list):
        errors.append("installed_software must be a list.")
        return None
    if len(raw) > MAX_INSTALLED_SOFTWARE:
        raise DiscoveryUpsertInputError(
            f"items[{index}].installed_software must not contain more than {MAX_INSTALLED_SOFTWARE} entries."
        )
    entries: list[_NormalizedSoftware] = []
    seen: set[tuple[str, str]] = set()
    for position, raw_entry in enumerate(raw):
        label = f"installed_software[{position}]"
        if not isinstance(raw_entry, dict):
            errors.append(f"{label} must be an object.")
            continue
        unknown = set(raw_entry) - _ALLOWED_SOFTWARE_KEYS
        if unknown:
            raise DiscoveryUpsertInputError(
                f"items[{index}].{label} has unknown field(s): {', '.join(sorted(map(str, unknown)))}."
            )
        name = _parse_text(raw_entry.get("name"), f"{label}.name", errors, max_length=255)
        if not name:
            errors.append(f"{label}.name is required.")
            continue
        publisher = _parse_text(raw_entry.get("publisher"), f"{label}.publisher", errors, max_length=255)
        version = _parse_text(raw_entry.get("version"), f"{label}.version", errors, max_length=100) or ""
        install_date = _parse_date(raw_entry.get("install_date"), f"{label}.install_date", errors)
        last_seen = _parse_datetime(raw_entry.get("last_seen_at"), f"{label}.last_seen_at", errors)
        if last_seen is None:
            last_seen = fallback_last_seen
        duplicate_key = (name.casefold(), version)
        if duplicate_key in seen:
            errors.append(f"installed_software contains duplicate entry for '{name}' version '{version}'.")
            continue
        seen.add(duplicate_key)
        entries.append(
            _NormalizedSoftware(
                name=name,
                publisher=publisher,
                version=version,
                install_date=install_date,
                last_seen_at=last_seen,
            )
        )
    return tuple(entries)


def _normalize_item(index: int, raw: object) -> _NormalizedItem:
    if not isinstance(raw, dict):
        raise DiscoveryUpsertInputError(f"items[{index}] must be an object.")
    unknown = set(raw) - _ALLOWED_ITEM_KEYS
    if unknown:
        raise DiscoveryUpsertInputError(f"items[{index}] has unknown field(s): {', '.join(sorted(map(str, unknown)))}.")
    errors: list[str] = []
    external_id = _parse_text(raw.get("external_id"), "external_id", errors, max_length=255)
    serial_number = _parse_text(raw.get("serial_number"), "serial_number", errors, max_length=100)
    asset_tag = _parse_text(raw.get("asset_tag"), "asset_tag", errors, max_length=50)
    name = _parse_text(raw.get("name"), "name", errors, max_length=255)
    manufacturer = _parse_text(raw.get("manufacturer"), "manufacturer", errors, max_length=255)
    model = _parse_text(raw.get("model"), "model", errors, max_length=255)
    category = _parse_text(raw.get("category"), "category", errors, max_length=100)
    asset_role = _parse_text(raw.get("asset_role"), "asset_role", errors, max_length=100)
    status = _parse_text(raw.get("status"), "status", errors, max_length=100)
    location = _parse_text(raw.get("location"), "location", errors, max_length=100)
    cost_center = _parse_text(raw.get("cost_center"), "cost_center", errors, max_length=100)
    primary_user_upn = _parse_text(raw.get("primary_user_upn"), "primary_user_upn", errors, max_length=255)
    last_seen_at_provided = raw.get("last_seen_at") is not None
    last_seen_at = _parse_datetime(raw.get("last_seen_at"), "last_seen_at", errors)
    facts: dict = {}
    if raw.get("facts") is not None:
        facts, fact_error = _normalize_facts(raw.get("facts"), index)
        if fact_error:
            errors.append(fact_error)
    spec_set, spec_clear = _parse_spec_patch(raw.get("specification_patch"), index, errors)
    installed_software = _parse_installed_software(
        raw.get("installed_software"),
        index,
        errors,
        last_seen_at if last_seen_at_provided else None,
    )
    if not external_id and not serial_number:
        errors.append("at least one of external_id or serial_number is required.")
    return _NormalizedItem(
        index=index,
        external_id=external_id,
        serial_number=serial_number,
        asset_tag=asset_tag,
        name=name,
        manufacturer=manufacturer,
        model=model,
        category=category,
        asset_role=asset_role,
        status=status,
        location=location,
        cost_center=cost_center,
        primary_user_upn=primary_user_upn,
        last_seen_at=last_seen_at,
        last_seen_at_provided=last_seen_at_provided,
        facts=facts,
        spec_set=spec_set,
        spec_clear=spec_clear,
        installed_software=installed_software,
        errors=tuple(errors),
    )


def _validate_actor(actor: object) -> None:
    if not getattr(actor, "is_authenticated", False) or not getattr(actor, "pk", None):
        raise PermissionDenied("An authenticated actor is required for discovery upserts.")


def _normalize_source(source: object) -> str:
    if not isinstance(source, str) or not _SOURCE_RE.fullmatch(source):
        raise DiscoveryUpsertInputError("source must match ^[a-z0-9][a-z0-9_-]{1,63}$.")
    return source


def _validate_batch_controls(
    *,
    dry_run: bool,
    atomic: bool,
    create_missing_catalog: bool,
    mode: str,
    software_sync_mode: str,
    default_status: str | None,
) -> str | None:
    for flag_name, flag_value in (
        ("dry_run", dry_run),
        ("atomic", atomic),
        ("create_missing_catalog", create_missing_catalog),
    ):
        if type(flag_value) is not bool:
            raise DiscoveryUpsertInputError(f"{flag_name} must be a boolean.")
    if mode not in ("upsert", "update_only"):
        raise DiscoveryUpsertInputError("mode must be 'upsert' or 'update_only'.")
    if software_sync_mode not in ("merge", "replace", "ignore"):
        raise DiscoveryUpsertInputError("software_sync_mode must be 'merge', 'replace' or 'ignore'.")
    if default_status is None:
        return None
    if not isinstance(default_status, str):
        raise DiscoveryUpsertInputError("default_status must be a StatusLabel slug string.")
    return default_status.strip() or None


def _max_batch_size() -> int:
    return max(1, int(getattr(settings, "ITAMBOX_DISCOVERY_MAX_BATCH_SIZE", MAX_BATCH_SIZE)))


def _validated_items(items: object) -> tuple[_NormalizedItem, ...]:
    if not isinstance(items, (list, tuple)):
        raise DiscoveryUpsertInputError("items must be a list.")
    max_batch_size = _max_batch_size()
    if not 1 <= len(items) <= max_batch_size:
        raise DiscoveryUpsertInputError(f"items must contain between 1 and {max_batch_size} entries.")
    return tuple(_normalize_item(index, raw) for index, raw in enumerate(items))


def _prepare_batch(
    tenant: object,
    actor: object,
    source: object,
    items: object,
    *,
    dry_run: bool,
    mode: str,
    atomic: bool,
    software_sync_mode: str,
    create_missing_catalog: bool,
    default_status: str | None,
) -> _BatchInput:
    _validate_actor(actor)
    if tenant is None or not getattr(tenant, "pk", None):
        raise PermissionDenied("An active tenant is required for discovery upserts.")
    source_normalized = _normalize_source(source)
    default_status_value = _validate_batch_controls(
        dry_run=dry_run,
        atomic=atomic,
        create_missing_catalog=create_missing_catalog,
        mode=mode,
        software_sync_mode=software_sync_mode,
        default_status=default_status,
    )
    return _BatchInput(
        source=source_normalized,
        items=_validated_items(items),
        dry_run=dry_run,
        mode=mode,
        atomic=atomic,
        software_sync_mode=software_sync_mode,
        create_missing_catalog=create_missing_catalog,
        default_status=default_status_value,
    )


def _prepare_context(batch: _BatchInput, tenant: Tenant, actor: object) -> _Context:
    ctx = _Context(
        tenant=tenant,
        actor=actor,
        source=batch.source,
        mode=batch.mode,
        dry_run=batch.dry_run,
        atomic=batch.atomic,
        software_sync_mode=batch.software_sync_mode,
        create_missing_catalog=batch.create_missing_catalog,
        scope=Scope(kind=Scope.TENANT, tenant=tenant),
        now=timezone.now(),
        default_status=None,
        perms=_PermissionChecker(actor, tenant),
    )
    if not (ctx.perms.has("assets.add_asset") or ctx.perms.has("assets.change_asset")):
        raise PermissionDenied("You do not have permission to perform discovery upserts.")
    if batch.default_status is not None:
        status = StatusLabel.objects.filter(slug=batch.default_status).order_by("pk").first()
        if status is None:
            raise DiscoveryUpsertInputError(f"Unknown default_status '{batch.default_status}'.")
        ctx.default_status = status
    if batch.create_missing_catalog:
        ctx.perms.require("assets.add_manufacturer")
        ctx.perms.require("assets.add_assettype")
    return ctx


# ── Scoping and reference helpers ───────────────────────────────────────────


def _scoped(model, ctx: _Context):
    return model.objects.for_scope(ctx.scope)


def _all_rows(model, ctx: _Context):
    # unscoped: archived/deleted rows must be visible to refuse silent duplicate identity.
    return model.all_objects.for_scope(ctx.scope)


def _candidate(asset: Asset, matched_on: str) -> dict:
    return {"asset_id": asset.pk, "asset_tag": asset.asset_tag, "matched_on": matched_on}


def _conflict_plan(
    item: _NormalizedItem,
    code: str,
    detail: str,
    candidates: Sequence[dict] = (),
) -> _ItemPlan:
    return _ItemPlan(
        item=item,
        action="conflict",
        conflict={"code": code, "detail": detail, "candidates": list(candidates)},
    )


def _error_plan(item: _NormalizedItem, errors: Sequence[str], *, asset: Asset | None = None) -> _ItemPlan:
    return _ItemPlan(item=item, action="error", asset=asset, errors=list(errors))


def _preview_unique_slug(model_cls, source: str, *, max_length: int = 255) -> str:
    base = (slugify(source) or "auto-slug")[:max_length]
    current = base
    counter = 1
    # unscoped: slug uniqueness must include soft-deleted rows, matching generate_unique_slug.
    while model_cls._base_manager.filter(slug=current).exists():
        suffix = f"-{counter}"
        current = f"{base[: max_length - len(suffix)]}{suffix}"
        counter += 1
    return current


def _resolve_manufacturer_plan(name: str) -> _ManufacturerPlan:
    existing = Manufacturer.objects.filter(Q(name__iexact=name) | Q(slug__iexact=name)).order_by("pk").first()
    if existing is not None:
        return _ManufacturerPlan(name=existing.name, instance=existing, create=False)
    slug = _preview_unique_slug(Manufacturer, name)
    return _ManufacturerPlan(name=name, instance=None, create=True, slug=slug)


def _category_without_manufacturer_errors(item: _NormalizedItem, asset: Asset | None, refs: _ResolvedRefs) -> list[str]:
    if item.category is None or refs.category is None:
        return []
    if asset is None or asset.asset_type is None:
        return ["category requires manufacturer and model."]
    if asset.asset_type.category_id != refs.category.pk:
        return [f"category '{item.category}' does not match the Asset Type's category."]
    return []


def _find_existing_asset_type(model: str, manufacturer_plan: _ManufacturerPlan) -> AssetType | None:
    if manufacturer_plan.instance is None:
        return None
    return AssetType.objects.filter(manufacturer=manufacturer_plan.instance, model__iexact=model).order_by("pk").first()


def _existing_type_plan(
    existing_type: AssetType,
    manufacturer_plan: _ManufacturerPlan,
    category_slug: str | None,
    refs: _ResolvedRefs,
    errors: list[str],
) -> _AssetTypePlan:
    if refs.category is not None and existing_type.category_id != refs.category.pk:
        errors.append(f"category '{category_slug}' does not match the existing Asset Type's category.")
    return _AssetTypePlan(
        existing=existing_type,
        manufacturer=manufacturer_plan,
        model=existing_type.model,
        category=existing_type.category,
        asset_role=existing_type.asset_role,
    )


def _new_type_plan(
    item: _NormalizedItem,
    manufacturer_plan: _ManufacturerPlan,
    refs: _ResolvedRefs,
) -> _AssetTypePlan:
    slug_preview = _preview_unique_slug(AssetType, f"{manufacturer_plan.name}-{item.model}")
    return _AssetTypePlan(
        existing=None,
        manufacturer=manufacturer_plan,
        model=item.model,
        category=refs.category,
        asset_role=refs.asset_role,
        create=True,
        slug_preview=slug_preview,
    )


def _resolve_asset_type_plan(
    item: _NormalizedItem,
    asset: Asset | None,
    refs: _ResolvedRefs,
    ctx: _Context,
) -> tuple[_AssetTypePlan | None, list[str]]:
    errors: list[str] = []
    if (item.manufacturer is None) != (item.model is None):
        missing = "manufacturer" if item.manufacturer is None else "model"
        errors.append(f"{missing} is required when manufacturer/model is supplied.")
        return None, errors
    if item.manufacturer is None:
        errors.extend(_category_without_manufacturer_errors(item, asset, refs))
        return None, errors
    if item.category is not None and refs.category is None:
        return None, errors
    manufacturer_plan = _resolve_manufacturer_plan(item.manufacturer)
    if manufacturer_plan.create and not ctx.create_missing_catalog:
        errors.append(f"Unknown manufacturer '{item.manufacturer}'.")
        return None, errors
    existing_type = _find_existing_asset_type(item.model, manufacturer_plan)
    if existing_type is not None:
        return _existing_type_plan(existing_type, manufacturer_plan, item.category, refs, errors), errors
    if not ctx.create_missing_catalog:
        errors.append(f"Unknown Asset Type for manufacturer '{item.manufacturer}' and model '{item.model}'.")
        return None, errors
    return _new_type_plan(item, manufacturer_plan, refs), errors


def _resolve_status_ref(
    item: _NormalizedItem, ctx: _Context, *, is_create: bool
) -> tuple[StatusLabel | None, list[str]]:
    if item.status is not None:
        status = StatusLabel.objects.filter(slug=item.status).order_by("pk").first()
        if status is None:
            return None, [f"Unknown status '{item.status}'."]
        return status, []
    if is_create and ctx.default_status is not None:
        return ctx.default_status, []
    return None, []


def _resolve_slug_ref(value: str | None, queryset, label: str) -> tuple[object | None, list[str]]:
    if value is None:
        return None, []
    obj = queryset.filter(slug=value).order_by("pk").first()
    if obj is None:
        return None, [f"Unknown {label} '{value}'."]
    return obj, []


def _resolve_item_references(
    item: _NormalizedItem,
    asset: Asset | None,
    ctx: _Context,
    *,
    is_create: bool,
) -> _ResolvedRefs:
    refs = _ResolvedRefs()
    refs.status, status_errors = _resolve_status_ref(item, ctx, is_create=is_create)
    refs.asset_role, role_errors = _resolve_slug_ref(item.asset_role, AssetRole.objects.all(), "asset_role")
    refs.location, location_errors = _resolve_slug_ref(
        item.location,
        _scoped(Location, ctx).filter(tenant_id=ctx.tenant.pk),
        "location",
    )
    refs.cost_center, cost_center_errors = _resolve_slug_ref(
        item.cost_center,
        _scoped(CostCenter, ctx).filter(tenant_id=ctx.tenant.pk),
        "cost_center",
    )
    refs.category, category_errors = _resolve_slug_ref(item.category, Category.objects.all(), "category")
    refs.errors.extend(status_errors + role_errors + location_errors + cost_center_errors + category_errors)
    asset_type_plan, type_errors = _resolve_asset_type_plan(item, asset, refs, ctx)
    refs.asset_type = asset_type_plan
    refs.errors.extend(type_errors)
    return refs


@dataclass
class _TagPreviewReservations:
    """Track previewed tags per sequence so one batch reports distinct values."""

    next_values: dict[int | None, int] = field(default_factory=dict)


def _preview_next_asset_tag(
    category: Category | None,
    ctx: _Context,
    reservations: _TagPreviewReservations | None = None,
) -> str:
    prospective = SimpleNamespace(tenant_id=ctx.tenant.pk, category=category)
    if reservations is None:
        return AssetTagSequence.preview_next_tag_for_asset(prospective)
    sequence = AssetTagSequence.find_sequence_for_asset(prospective)
    if sequence is None:
        # Live allocation creates the global default sequence on first use.
        next_value = reservations.next_values.get(None, 1)
        reservations.next_values[None] = next_value + 1
        return f"ASSET-{next_value:06d}"
    next_value = reservations.next_values.get(sequence.pk, sequence.next_value)
    reservations.next_values[sequence.pk] = next_value + 1
    return f"{sequence.prefix}{next_value:0{sequence.zero_padding}d}"


def _validation_error_messages(error: ValidationError) -> list[str]:
    if hasattr(error, "message_dict"):
        messages: list[str] = []
        for field_name, field_messages in error.message_dict.items():
            for message in field_messages:
                messages.append(f"{field_name}: {message}")
        return messages
    return [str(message) for message in error.messages] or ["The value could not be validated."]


def _json_friendly(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(key): _json_friendly(nested) for key, nested in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_friendly(item) for item in value]
    if value is None or type(value) in (bool, int, str):
        return value
    if type(value) is float:
        return value if math.isfinite(value) else str(value)
    return str(value)


def _payload_hash(facts: dict) -> str:
    encoded = json.dumps(facts, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


# ── Matching ────────────────────────────────────────────────────────────────


def _lookup_active_link_for_external_id(item: _NormalizedItem, ctx: _Context) -> AssetDiscoveryLink | None:
    if not item.external_id:
        return None
    return (
        _scoped(AssetDiscoveryLink, ctx)
        .filter(tenant_id=ctx.tenant.pk, source=ctx.source, external_id=item.external_id)
        .order_by("pk")
        .first()
    )


def _lookup_serial_asset(item: _NormalizedItem, ctx: _Context) -> Asset | None:
    if not item.serial_number:
        return None
    return (
        _scoped(Asset, ctx)
        .filter(tenant_id=ctx.tenant.pk, serial_number__iexact=item.serial_number)
        .order_by("pk")
        .first()
    )


def _identity_collision(asset_by_ext: Asset, asset_by_serial: Asset) -> _MatchResult:
    return _MatchResult(
        "conflict",
        conflict_code="IDENTITY_COLLISION",
        conflict_detail=(
            f"external_id matches Asset #{asset_by_ext.pk} while serial_number matches Asset #{asset_by_serial.pk}."
        ),
        candidates=[_candidate(asset_by_ext, "external_id"), _candidate(asset_by_serial, "serial_number")],
    )


def _lock_asset_children(item: _NormalizedItem, ctx: _Context, asset: Asset) -> None:
    """Lock child rows in the same order as the asset archive aggregate.

    Archive holds the Asset row lock first, then archives installed software
    before discovery links. Taking the locks in that order after the asset lock
    keeps concurrent upserts and archives serialized on the asset without a
    lock-order cycle.
    """
    if item.installed_software is not None and ctx.software_sync_mode != "ignore":
        list(_scoped(InstalledSoftware, ctx).filter(asset_id=asset.pk).select_for_update().order_by("pk"))
    list(
        _scoped(AssetDiscoveryLink, ctx)
        .filter(tenant_id=ctx.tenant.pk, asset_id=asset.pk)
        .select_for_update()
        .order_by("pk")
    )


def _match_locked_asset(item: _NormalizedItem, ctx: _Context, asset: Asset) -> _MatchResult | None:
    """Re-resolve identity against rows read after acquiring the asset lock."""
    external_link = None
    if item.external_id:
        external_link = _lookup_active_link_for_external_id(item, ctx)
        if external_link is not None and external_link.asset_id != asset.pk:
            return None
    if item.serial_number:
        serial_asset = _lookup_serial_asset(item, ctx)
        if serial_asset is not None and serial_asset.pk != asset.pk:
            return None
    if external_link is not None:
        return _match_external_only(item, asset, external_link)
    if item.serial_number:
        return _match_serial_only(item, asset, None, ctx, lock=True)
    return None


def _match_item_locked(item: _NormalizedItem, ctx: _Context) -> _MatchResult:
    """Match under row locks with the matched Asset always acquired first."""
    for _attempt in range(3):
        link = _lookup_active_link_for_external_id(item, ctx)
        asset_by_ext = link.asset if link is not None else None
        asset_by_serial = _lookup_serial_asset(item, ctx)
        if asset_by_ext is not None and asset_by_serial is not None and asset_by_ext.pk != asset_by_serial.pk:
            return _identity_collision(asset_by_ext, asset_by_serial)
        target = asset_by_ext if asset_by_ext is not None else asset_by_serial
        if target is None:
            return _match_unmatched(item, ctx)
        locked_asset = _scoped(Asset, ctx).select_for_update().filter(pk=target.pk, tenant_id=ctx.tenant.pk).first()
        if locked_asset is None:
            # The target was archived or deleted while this request waited on
            # the lock; re-resolve from scratch so the archived/soft-deleted
            # state surfaces as the matching conflict.
            continue
        _lock_asset_children(item, ctx, locked_asset)
        matched = _match_locked_asset(item, ctx, locked_asset)
        if matched is not None:
            return matched
        return _MatchResult(
            "conflict",
            conflict_code="CONCURRENT_WRITE",
            conflict_detail="The asset identity changed concurrently; retry the request.",
        )
    return _MatchResult(
        "conflict",
        conflict_code="CONCURRENT_WRITE",
        conflict_detail="The asset could not be locked consistently; retry the request.",
    )


def _match_item(item: _NormalizedItem, ctx: _Context, *, lock: bool) -> _MatchResult:
    if lock:
        return _match_item_locked(item, ctx)
    link = _lookup_active_link_for_external_id(item, ctx)
    asset_by_ext = link.asset if link is not None else None
    asset_by_serial = _lookup_serial_asset(item, ctx)
    if asset_by_ext is not None and asset_by_serial is not None:
        if asset_by_ext.pk == asset_by_serial.pk:
            return _MatchResult("matched", asset=asset_by_ext, link=link, matched_by="external_id")
        return _identity_collision(asset_by_ext, asset_by_serial)
    if asset_by_ext is not None:
        return _match_external_only(item, asset_by_ext, link)
    if asset_by_serial is not None:
        return _match_serial_only(item, asset_by_serial, link, ctx, lock=lock)
    return _match_unmatched(item, ctx)


def _match_external_only(item: _NormalizedItem, asset: Asset, link: AssetDiscoveryLink | None) -> _MatchResult:
    if item.serial_number and (asset.serial_number or "").strip():
        if asset.serial_number.casefold() != item.serial_number.casefold():
            return _MatchResult(
                "conflict",
                conflict_code="SERIAL_MISMATCH",
                conflict_detail=(
                    f"external_id matches Asset #{asset.pk}, but serial_number does not match "
                    "its recorded serial number."
                ),
                candidates=[_candidate(asset, "external_id")],
            )
    return _MatchResult("matched", asset=asset, link=link, matched_by="external_id")


def _existing_link_for_asset(ctx: _Context, asset: Asset, *, lock: bool) -> AssetDiscoveryLink | None:
    queryset = _scoped(AssetDiscoveryLink, ctx).filter(tenant_id=ctx.tenant.pk, asset_id=asset.pk, source=ctx.source)
    if lock:
        queryset = queryset.select_for_update()
    return queryset.order_by("pk").first()


def _match_serial_only(
    item: _NormalizedItem,
    asset: Asset,
    link: AssetDiscoveryLink | None,
    ctx: _Context,
    *,
    lock: bool,
) -> _MatchResult:
    existing_link = _existing_link_for_asset(ctx, asset, lock=lock)
    if item.external_id:
        if existing_link is not None and existing_link.external_id != item.external_id:
            return _MatchResult(
                "conflict",
                conflict_code="EXTERNAL_ID_MISMATCH",
                conflict_detail=(
                    f"serial_number matches Asset #{asset.pk}, but it already has a different external_id "
                    f"'{existing_link.external_id}' for source '{ctx.source}'."
                ),
                candidates=[_candidate(asset, "serial_number")],
            )
        if existing_link is not None:
            return _MatchResult("matched", asset=asset, link=existing_link, matched_by="serial_number")
        return _MatchResult(
            "matched",
            asset=asset,
            link=link,
            matched_by="serial_number",
            link_create=True,
            link_external_id=item.external_id,
        )
    if existing_link is not None:
        return _MatchResult("matched", asset=asset, link=existing_link, matched_by="serial_number")
    return _MatchResult(
        "matched",
        asset=asset,
        link=link,
        matched_by="serial_number",
        link_create=True,
        link_external_id=item.serial_number,
    )


def _match_unmatched(item: _NormalizedItem, ctx: _Context) -> _MatchResult:
    if item.serial_number:
        deleted_asset = (
            _all_rows(Asset, ctx)
            .filter(tenant_id=ctx.tenant.pk, serial_number__iexact=item.serial_number)
            .exclude(deleted_at__isnull=True)
            .order_by("pk")
            .first()
        )
        if deleted_asset is not None:
            return _MatchResult(
                "conflict",
                conflict_code="SOFT_DELETED_MATCH",
                conflict_detail=f"serial_number matches archived or deleted Asset #{deleted_asset.pk}.",
                candidates=[_candidate(deleted_asset, "serial_number")],
            )
    if item.external_id:
        deleted_link = (
            _all_rows(AssetDiscoveryLink, ctx)
            .filter(tenant_id=ctx.tenant.pk, source=ctx.source, external_id=item.external_id)
            .exclude(deleted_at__isnull=True)
            .select_related("asset")
            .order_by("pk")
            .first()
        )
        if deleted_link is not None and deleted_link.asset.deleted_at is not None:
            return _MatchResult(
                "conflict",
                conflict_code="SOFT_DELETED_MATCH",
                conflict_detail=f"external_id matches archived or deleted Asset #{deleted_link.asset_id}.",
                candidates=[_candidate(deleted_link.asset, "external_id")],
            )
    if item.asset_tag:
        tag_row = _all_rows(Asset, ctx).filter(tenant_id=ctx.tenant.pk, asset_tag=item.asset_tag).order_by("pk").first()
        if tag_row is not None:
            return _MatchResult(
                "conflict",
                conflict_code="ASSET_TAG_COLLISION",
                conflict_detail=f"asset_tag '{item.asset_tag}' is already in use in this tenant.",
            )
    if ctx.mode == "update_only":
        return _MatchResult("skipped")
    return _MatchResult("create")


# ── Specification planning ──────────────────────────────────────────────────


def _prospective_asset(
    asset: Asset | None,
    target_type: AssetType | None,
    category: Category | None,
    ctx: _Context,
    *,
    is_create: bool,
) -> Asset:
    if asset is not None:
        prospective = copy.copy(asset)
    else:
        prospective = Asset(tenant=ctx.tenant)
    if target_type is not None:
        prospective.asset_type = target_type
    elif is_create or prospective.asset_type_id is not None:
        prospective.asset_type = AssetType(pk=None, category=category)
    return prospective


def _spec_value_changes(old: Mapping, new: Mapping) -> dict:
    changes: dict = {}
    for key in sorted(set(old) | set(new)):
        old_present = key in old
        new_present = key in new
        if old_present and new_present and json_values_equal(old[key], new[key]):
            continue
        changes[key] = {
            "from": _json_friendly(old.get(key)) if old_present else None,
            "to": _json_friendly(new.get(key)) if new_present else None,
        }
    return changes


def _specification_target(
    asset: Asset | None,
    type_plan: _AssetTypePlan | None,
    *,
    is_create: bool,
) -> tuple[AssetType | None, bool]:
    if is_create:
        return (type_plan.existing if type_plan is not None else None), False
    if type_plan is None:
        return (asset.asset_type if asset is not None else None), False
    if type_plan.existing is not None:
        return type_plan.existing, asset is not None and type_plan.existing.pk != asset.asset_type_id
    return None, True


def _spec_plan_error(
    *,
    type_changed: bool,
    target_existing: AssetType | None,
    type_plan: _AssetTypePlan | None,
    is_create: bool,
    errors: Sequence[str],
    proposed: Mapping | None = None,
) -> _SpecPlan:
    return _SpecPlan(
        apply=False,
        type_changed=type_changed,
        target_type=target_existing,
        proposed_values=dict(proposed or {}),
        changes={},
        patch_set={},
        patch_clear=(),
        errors=list(errors),
        target_type_plan=type_plan,
        is_create=is_create,
    )


def _spec_issue_messages(issues) -> list[str]:
    messages: list[str] = []
    for issue in issues:
        message = specification_message(issue.message_key)
        messages.append(f"{issue.field_key}: {message}" if issue.field_key else message)
    return messages


def _prospective_validation_errors(
    asset: Asset | None,
    target_existing: AssetType | None,
    category: Category | None,
    ctx: _Context,
    is_create: bool,
    proposed: Mapping,
) -> list[str]:
    prospective = _prospective_asset(asset, target_existing, category, ctx, is_create=is_create)
    try:
        write_custom_field_data(prospective, proposed, commit=False)  # type: ignore[arg-type]
    except ValidationError as error:
        return _validation_error_messages(error)
    return []


def _plan_specification(
    item: _NormalizedItem,
    asset: Asset | None,
    type_plan: _AssetTypePlan | None,
    category: Category | None,
    ctx: _Context,
    *,
    is_create: bool,
) -> _SpecPlan:
    target_existing, type_changed = _specification_target(asset, type_plan, is_create=is_create)
    stored = stored_values_for(asset) if asset is not None else {}
    if not is_create and not type_changed and not item.spec_set and not item.spec_clear:
        return _SpecPlan(
            apply=False,
            type_changed=False,
            target_type=target_existing,
            proposed_values=dict(stored),
            changes={},
            patch_set={},
            patch_clear=(),
            target_type_plan=type_plan,
            is_create=False,
        )
    try:
        definition, definitions = load_effective_definition(
            target_existing.pk if target_existing is not None else None,
            "asset",
            tuple(stored),
        )
    except (SpecificationDefinitionError, ValueError):
        return _spec_plan_error(
            type_changed=type_changed,
            target_existing=target_existing,
            type_plan=type_plan,
            is_create=is_create,
            errors=["Specification structure could not be resolved."],
        )
    operation = "create" if is_create else ("asset_type_switch" if type_changed else "value_edit")
    patch = SpecificationPatchDTO(set_values=dict(item.spec_set), clear_keys=tuple(item.spec_clear))
    normalized = normalize_patch(patch, definitions, stored, operation=operation)
    if isinstance(normalized, tuple):
        return _spec_plan_error(
            type_changed=type_changed,
            target_existing=target_existing,
            type_plan=type_plan,
            is_create=is_create,
            errors=_spec_issue_messages(normalized),
        )
    proposed = _json_friendly({str(key): value for key, value in normalized.stored_values.items()})
    validation_errors = _prospective_validation_errors(
        asset,
        target_existing,
        category,
        ctx,
        is_create,
        proposed,  # type: ignore[arg-type]
    )
    if validation_errors:
        return _spec_plan_error(
            type_changed=type_changed,
            target_existing=target_existing,
            type_plan=type_plan,
            is_create=is_create,
            errors=validation_errors,
            proposed=proposed,  # type: ignore[arg-type]
        )
    changes = _spec_value_changes(stored, proposed)  # type: ignore[arg-type]
    return _SpecPlan(
        apply=True if is_create else bool(type_changed or changes),
        type_changed=type_changed,
        target_type=target_existing,
        proposed_values=proposed,  # type: ignore[arg-type]
        changes=changes,
        patch_set=dict(item.spec_set),
        patch_clear=tuple(item.spec_clear),
        target_type_plan=type_plan,
        is_create=is_create,
    )


# ── Software planning ───────────────────────────────────────────────────────


def _lookup_software(name: str, ctx: _Context) -> Software | None:
    return (
        _scoped(Software, ctx)
        .filter(Q(tenant_id=ctx.tenant.pk) | Q(tenant_id__isnull=True), name__iexact=name)
        .order_by(F("tenant_id").asc(nulls_last=True), "pk")
        .first()
    )


def _resolve_planned_software(
    entry: _NormalizedSoftware,
    planned_by_key: dict[tuple, _PlannedSoftware],
    ctx: _Context,
    perms: _PermissionChecker,
    errors: list[str],
) -> _PlannedSoftware | None:
    existing = _lookup_software(entry.name, ctx)
    if existing is not None:
        key = ("existing", existing.pk)
        planned = planned_by_key.get(key)
        if planned is None:
            planned = _PlannedSoftware(
                name=existing.name,
                instance=existing,
                publisher_plan=None,
                create=False,
                key=key,
                publisher_name=existing.manufacturer.name,
            )
            planned_by_key[key] = planned
        return planned
    publisher_name = entry.publisher or "Unknown"
    manufacturer_plan = _resolve_manufacturer_plan(publisher_name)
    if manufacturer_plan.create and not ctx.create_missing_catalog:
        errors.append(f"Unknown software publisher '{publisher_name}' for software '{entry.name}'.")
        return None
    if manufacturer_plan.create:
        perms.require("assets.add_manufacturer")
    perms.require("software.add_software")
    key = ("new", entry.name.casefold(), manufacturer_plan.name.casefold())
    if key in planned_by_key:
        return planned_by_key[key]
    for other in planned_by_key.values():
        if (
            other.create
            and other.name.casefold() == entry.name.casefold()
            and other.publisher_name.casefold() != manufacturer_plan.name.casefold()
        ):
            errors.append(f"Conflicting software publishers for '{entry.name}' within the request.")
            return None
    planned = _PlannedSoftware(
        name=entry.name,
        instance=None,
        publisher_plan=manufacturer_plan,
        create=True,
        key=key,
        publisher_name=manufacturer_plan.name,
    )
    planned_by_key[key] = planned
    return planned


def _software_updates(existing: InstalledSoftware, entry: _NormalizedSoftware) -> dict:
    # Never adopt a manually recorded row (blank origin) as source-owned: keeping
    # the blank origin means a later ``replace`` sync never removes it.
    updates: dict = {}
    if entry.install_date is not None and existing.install_date != entry.install_date:
        updates["install_date"] = entry.install_date
    if entry.last_seen_at is not None and existing.last_seen_date != entry.last_seen_at:
        updates["last_seen_date"] = entry.last_seen_at
    return updates


def _existing_installed_rows(asset: Asset | None, ctx: _Context, *, lock: bool) -> list[InstalledSoftware]:
    if asset is None or not asset.pk:
        return []
    queryset = _scoped(InstalledSoftware, ctx).filter(asset_id=asset.pk)
    if lock:
        queryset = queryset.select_for_update()
    return list(queryset.order_by("pk"))


def _plan_software_entry(
    entry: _NormalizedSoftware,
    existing_by_key: Mapping[tuple[int, str], InstalledSoftware],
    planned: _PlannedSoftware,
    plan: _SoftwarePlan,
) -> tuple[int, str] | None:
    if planned.create:
        plan.entries.append(_SoftwareEntryPlan(entry=entry, planned=planned, existing=None, action="create"))
        return None
    key = (planned.instance.pk, entry.version)
    existing = existing_by_key.get(key)
    if existing is None:
        plan.entries.append(_SoftwareEntryPlan(entry=entry, planned=planned, existing=None, action="create"))
        return key
    updates = _software_updates(existing, entry)
    plan.entries.append(
        _SoftwareEntryPlan(
            entry=entry,
            planned=planned,
            existing=existing,
            action="update" if updates else "unchanged",
            updates=updates,
        )
    )
    return key


def _plan_software_removals(
    plan: _SoftwarePlan,
    existing_rows: Sequence[InstalledSoftware],
    reported_keys: set[tuple[int, str]],
    ctx: _Context,
) -> None:
    for row in existing_rows:
        key = (row.software_id, row.version_detected)
        if row.discovered_by_agent == ctx.source and key not in reported_keys:
            plan.removed.append(row)


def _plan_software(item: _NormalizedItem, asset: Asset | None, ctx: _Context, *, lock: bool) -> _SoftwarePlan | None:
    if item.installed_software is None or ctx.software_sync_mode == "ignore":
        return None
    ctx.perms.require("software.add_installedsoftware")
    ctx.perms.require("software.change_installedsoftware")
    if ctx.software_sync_mode == "replace":
        ctx.perms.require("software.delete_installedsoftware")
    plan = _SoftwarePlan()
    existing_rows = _existing_installed_rows(asset, ctx, lock=lock)
    existing_by_key = {(row.software_id, row.version_detected): row for row in existing_rows}
    planned_by_key: dict[tuple, _PlannedSoftware] = {}
    reported_keys: set[tuple[int, str]] = set()
    for entry in item.installed_software:
        planned = _resolve_planned_software(entry, planned_by_key, ctx, ctx.perms, plan.errors)
        if planned is None:
            continue
        key = _plan_software_entry(entry, existing_by_key, planned, plan)
        if key is not None:
            reported_keys.add(key)
    if ctx.software_sync_mode == "replace":
        _plan_software_removals(plan, existing_rows, reported_keys, ctx)
    return plan


# ── Link fact planning ──────────────────────────────────────────────────────


def _plan_link_facts(item: _NormalizedItem, old_facts: Mapping, ctx: _Context) -> _LinkFactsPlan:
    facts = _json_friendly(old_facts)
    if not isinstance(facts, dict):
        facts = {}
    if item.primary_user_upn is not None:
        matched = _scoped(AssetHolder, ctx).filter(tenant_id=ctx.tenant.pk, upn__iexact=item.primary_user_upn).exists()
        facts["primary_user_upn"] = item.primary_user_upn
        facts["primary_user_matched"] = matched
    for key, value in item.facts.items():
        facts[key] = _json_friendly(value)
    if len(facts) > MAX_FACTS_KEYS:
        return _LinkFactsPlan(
            facts=facts,
            changed=(),
            payload_hash="",
            error=f"facts must not contain more than {MAX_FACTS_KEYS} top-level keys.",
        )
    encoded = json.dumps(facts, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(encoded) > MAX_FACTS_BYTES:
        return _LinkFactsPlan(
            facts=facts,
            changed=(),
            payload_hash="",
            error=f"facts must not exceed {MAX_FACTS_BYTES} bytes of JSON.",
        )
    changed: list[str] = []
    for key in sorted(set(facts) | set(old_facts)):
        if key not in old_facts or key not in facts or not json_values_equal(old_facts[key], facts[key]):
            changed.append(key)
    return _LinkFactsPlan(facts=facts, changed=tuple(changed), payload_hash=_payload_hash(facts))


# ── Item planning ───────────────────────────────────────────────────────────


def _planned_type_changed(asset: Asset, type_plan: _AssetTypePlan | None) -> bool:
    if type_plan is None:
        return False
    if type_plan.existing is None:
        return True
    return type_plan.existing.pk != asset.asset_type_id


def _prospective_asset_validation_conflict(
    asset: Asset,
    updates: Mapping,
    *,
    asset_type_changed: bool,
    spec_saved: bool = False,
) -> str | None:
    """Validate the asset state a matched update will save before mutating.

    Live saves run ``Asset.clean()`` via the pre-save validator signal, so an
    already-invalid stored state (for example a deployed status without an
    active assignment) fails even when the payload only changes the name.
    Running the same checks against a copy during planning keeps dry-run and
    live results identical and reports a structured conflict.
    """
    if not updates and not asset_type_changed and not spec_saved:
        return None
    prospective = copy.copy(asset)
    for attribute, value in updates.items():
        setattr(prospective, attribute, value)
    try:
        prospective._validate_assignment_status()
        prospective._validate_status_transition()
    except ValidationError as error:
        return " ".join(str(message) for message in error.messages)
    return None


def _status_transition_conflict(asset: Asset, new_status: StatusLabel) -> str | None:
    new_type = new_status.type
    if new_type == StatusTypeChoices.DEPLOYED:
        return _DEPLOYED_MESSAGE
    if asset.has_active_assignment and new_type != StatusTypeChoices.DEPLOYED:
        return "An active assignment requires the asset to have deployed status."
    old_type = asset.status.type if asset.status_id else None
    if old_type and old_type != new_type:
        try:
            AssetStateMachine.validate_transition(old_type, new_type, False)
        except ValidationError as error:
            return " ".join(str(message) for message in error.messages)
    return None


def _plan_name_and_serial(
    item: _NormalizedItem,
    asset: Asset,
    changes: dict,
    updates: dict,
) -> tuple[str, str] | None:
    if item.name is not None and item.name != asset.name:
        changes["name"] = {"from": asset.name, "to": item.name}
        updates["name"] = item.name
    if item.serial_number is None:
        return None
    if not (asset.serial_number or "").strip():
        changes["serial_number"] = {"from": asset.serial_number, "to": item.serial_number}
        updates["serial_number"] = item.serial_number
        return None
    if asset.serial_number.casefold() != item.serial_number.casefold():
        return ("SERIAL_MISMATCH", f"serial_number does not match Asset #{asset.pk}.")
    return None


def _plan_asset_tag(
    item: _NormalizedItem,
    asset: Asset,
    ctx: _Context,
    changes: dict,
    updates: dict,
) -> tuple[str, str] | None:
    if item.asset_tag is None or item.asset_tag == asset.asset_tag:
        return None
    changes["asset_tag"] = {"from": asset.asset_tag, "to": item.asset_tag}
    collision = (
        _all_rows(Asset, ctx).filter(tenant_id=ctx.tenant.pk, asset_tag=item.asset_tag).exclude(pk=asset.pk).exists()
    )
    if collision:
        return (
            "ASSET_TAG_COLLISION",
            f"asset_tag '{item.asset_tag}' is already in use in this tenant.",
        )
    updates["asset_tag"] = item.asset_tag
    return None


def _plan_status_ref(
    asset: Asset,
    refs: _ResolvedRefs,
    changes: dict,
    updates: dict,
) -> tuple[str, str] | None:
    if refs.status is None or refs.status.pk == asset.status_id:
        return None
    changes["status"] = {
        "from": asset.status.slug if asset.status_id else None,
        "to": refs.status.slug,
    }
    updates["status"] = refs.status
    detail = _status_transition_conflict(asset, refs.status)
    if detail:
        return ("INVALID_STATUS_TRANSITION", detail)
    return None


def _plan_simple_ref(
    field_name: str,
    ref_obj,
    current_id: int | None,
    current_obj,
    changes: dict,
    updates: dict,
) -> None:
    if ref_obj is None or ref_obj.pk == current_id:
        return
    changes[field_name] = {
        "from": current_obj.slug if current_id else None,
        "to": ref_obj.slug,
    }
    updates[field_name] = ref_obj


def _plan_asset_fields(
    item: _NormalizedItem,
    asset: Asset,
    refs: _ResolvedRefs,
    ctx: _Context,
) -> tuple[dict, dict, list[str], tuple[str, str] | None]:
    changes: dict = {}
    updates: dict = {}
    errors: list[str] = []
    conflict = _plan_name_and_serial(item, asset, changes, updates)
    tag_conflict = _plan_asset_tag(item, asset, ctx, changes, updates)
    if tag_conflict is not None:
        conflict = tag_conflict
    status_conflict = _plan_status_ref(asset, refs, changes, updates)
    if status_conflict is not None and conflict is None:
        conflict = status_conflict
    _plan_simple_ref("asset_role", refs.asset_role, asset.asset_role_id, asset.asset_role, changes, updates)
    _plan_simple_ref("location", refs.location, asset.location_id, asset.location, changes, updates)
    _plan_simple_ref("cost_center", refs.cost_center, asset.cost_center_id, asset.cost_center, changes, updates)
    return changes, updates, errors, conflict


def _create_changes(
    item: _NormalizedItem,
    refs: _ResolvedRefs,
    preview_tag: str,
    spec_plan: _SpecPlan,
) -> dict:
    changes: dict = {}
    if item.name is not None:
        changes["name"] = {"from": None, "to": item.name}
    if item.serial_number is not None:
        changes["serial_number"] = {"from": None, "to": item.serial_number}
    changes["asset_tag"] = {"from": None, "to": preview_tag}
    if refs.asset_type is not None:
        target_label = refs.asset_type.label
        if target_label is not None:
            changes["asset_type"] = {"from": None, "to": target_label}
    if refs.category is not None:
        changes["category"] = {"from": None, "to": refs.category.slug}
    if refs.asset_role is not None:
        changes["asset_role"] = {"from": None, "to": refs.asset_role.slug}
    if refs.status is not None:
        changes["status"] = {"from": None, "to": refs.status.slug}
    if refs.location is not None:
        changes["location"] = {"from": None, "to": refs.location.slug}
    if refs.cost_center is not None:
        changes["cost_center"] = {"from": None, "to": refs.cost_center.slug}
    return changes


def _plan_create(
    item: _NormalizedItem,
    ctx: _Context,
    *,
    lock: bool,
    tag_reservations: _TagPreviewReservations | None = None,
) -> _ItemPlan:
    ctx.perms.require("assets.add_asset")
    refs = _resolve_item_references(item, None, ctx, is_create=True)
    errors = list(refs.errors)
    if item.name is None:
        errors.append("name is required when creating an asset.")
    if errors:
        return _error_plan(item, errors)
    if refs.status is not None and refs.status.type == StatusTypeChoices.DEPLOYED:
        return _conflict_plan(item, "INVALID_STATUS_TRANSITION", _DEPLOYED_MESSAGE)
    spec_plan = _plan_specification(item, None, refs.asset_type, refs.category, ctx, is_create=True)
    if spec_plan.errors:
        return _error_plan(item, spec_plan.errors)
    software_plan = _plan_software(item, None, ctx, lock=lock)
    if software_plan is not None and software_plan.errors:
        return _error_plan(item, software_plan.errors)
    facts_plan = _plan_link_facts(item, {}, ctx)
    if facts_plan.error is not None:
        return _error_plan(item, [facts_plan.error])
    type_category = refs.asset_type.existing.category if refs.asset_type and refs.asset_type.existing else refs.category
    preview_tag = item.asset_tag or _preview_next_asset_tag(type_category, ctx, tag_reservations)
    return _ItemPlan(
        item=item,
        action="create",
        link_create=True,
        link_external_id=item.external_id or item.serial_number,
        link_facts=facts_plan.facts,
        link_payload_hash=facts_plan.payload_hash,
        link_last_seen=item.last_seen_at or ctx.now,
        changes=_create_changes(item, refs, preview_tag, spec_plan),
        spec_plan=spec_plan,
        software_plan=software_plan,
        facts_updated=list(facts_plan.changed),
        asset_type_plan=refs.asset_type,
        role_obj=refs.asset_role,
        status_obj=refs.status,
        location_obj=refs.location,
        cost_center_obj=refs.cost_center,
        category_obj=refs.category,
        planned_tag=preview_tag,
    )


def _matched_link_materiality(
    item: _NormalizedItem,
    match: _MatchResult,
    link: AssetDiscoveryLink | None,
    facts_plan: _LinkFactsPlan,
) -> tuple[bool, str | None, str, bool]:
    link_create = link is None
    if link_create:
        link_external_id = match.link_external_id or item.external_id or item.serial_number
    else:
        link_external_id = None
    new_hash = facts_plan.payload_hash
    hash_changed = link is not None and link.last_payload_hash != new_hash
    link_material = link_create or bool(facts_plan.changed) or hash_changed
    return link_create, link_external_id, new_hash, link_material


def _disposed_asset_conflict(
    item: _NormalizedItem,
    match: _MatchResult,
    asset: Asset,
    *,
    substantive: bool,
) -> _ItemPlan | None:
    if not substantive:
        return None
    matched_field = "external_id" if match.matched_by == "external_id" else "serial_number"
    return _conflict_plan(
        item,
        "DISPOSED_ASSET_IMMUTABLE",
        f"Asset #{asset.pk} is disposed and cannot be modified.",
        [_candidate(asset, matched_field)],
    )


def _matched_conflict_check(
    item: _NormalizedItem,
    asset: Asset,
    *,
    updates: Mapping,
    type_changed: bool,
    spec_plan: _SpecPlan,
    field_conflict: tuple[str, str] | None,
) -> _ItemPlan | None:
    if field_conflict is not None:
        return _conflict_plan(item, field_conflict[0], field_conflict[1])
    prospective_conflict = _prospective_asset_validation_conflict(
        asset,
        updates,
        asset_type_changed=type_changed,
        spec_saved=spec_plan.apply,
    )
    if prospective_conflict is not None:
        return _conflict_plan(item, "INVALID_STATUS_TRANSITION", prospective_conflict)
    return None


def _plan_matched(item: _NormalizedItem, match: _MatchResult, ctx: _Context, *, lock: bool) -> _ItemPlan:
    ctx.perms.require("assets.change_asset")
    asset = match.asset
    link = match.link
    refs = _resolve_item_references(item, asset, ctx, is_create=False)
    if refs.errors:
        return _error_plan(item, refs.errors, asset=asset)
    changes, updates, field_errors, field_conflict = _plan_asset_fields(item, asset, refs, ctx)
    if field_errors:
        return _error_plan(item, field_errors, asset=asset)
    type_changed = _planned_type_changed(asset, refs.asset_type)
    spec_plan = _plan_specification(item, asset, refs.asset_type, refs.category, ctx, is_create=False)
    if spec_plan.errors:
        return _error_plan(item, spec_plan.errors, asset=asset)
    if type_changed and refs.asset_type is not None:
        changes["asset_type"] = {
            "from": asset.asset_type.slug if asset.asset_type_id else None,
            "to": refs.asset_type.label,
        }
    software_plan = _plan_software(item, asset, ctx, lock=lock)
    if software_plan is not None and software_plan.errors:
        return _error_plan(item, software_plan.errors, asset=asset)
    facts_plan = _plan_link_facts(item, dict(link.facts) if link is not None else {}, ctx)
    if facts_plan.error is not None:
        return _error_plan(item, [facts_plan.error], asset=asset)
    link_create, link_external_id, new_hash, link_material = _matched_link_materiality(item, match, link, facts_plan)
    software_mutation = software_plan is not None and (
        software_plan.created or software_plan.updated or software_plan.removed
    )
    substantive = bool(changes or spec_plan.apply or software_mutation)
    warnings: list[str] = []
    if asset.is_disposed:
        warnings.append("matched_disposed_asset")
        disposal_conflict = _disposed_asset_conflict(item, match, asset, substantive=substantive)
        if disposal_conflict is not None:
            return disposal_conflict
    conflict_check = _matched_conflict_check(
        item,
        asset,
        updates=updates,
        type_changed=type_changed,
        spec_plan=spec_plan,
        field_conflict=field_conflict,
    )
    if conflict_check is not None:
        return conflict_check
    material = bool(changes or spec_plan.apply or link_material or software_mutation)
    return _ItemPlan(
        item=item,
        action="update" if material else "unchanged",
        matched_by=match.matched_by,
        asset=asset,
        link=link,
        link_create=link_create,
        link_external_id=link_external_id,
        link_facts=facts_plan.facts,
        link_payload_hash=new_hash,
        link_last_seen=item.last_seen_at or ctx.now,
        changes=changes,
        asset_updates=updates,
        spec_plan=spec_plan,
        software_plan=software_plan,
        facts_updated=list(facts_plan.changed),
        warnings=warnings,
        asset_type_plan=refs.asset_type,
        category_obj=refs.category,
    )


def _build_plan(
    item: _NormalizedItem,
    ctx: _Context,
    *,
    lock: bool,
    duplicate_reasons: Sequence[str] | None = None,
    tag_reservations: _TagPreviewReservations | None = None,
) -> _ItemPlan:
    if item.errors:
        return _error_plan(item, list(item.errors))
    if duplicate_reasons:
        return _conflict_plan(item, "DUPLICATE_IN_BATCH", "; ".join(duplicate_reasons))
    match = _match_item(item, ctx, lock=lock)
    if match.outcome == "conflict":
        return _conflict_plan(item, match.conflict_code or "CONFLICT", match.conflict_detail, match.candidates)
    if match.outcome == "skipped":
        return _ItemPlan(item=item, action="skipped")
    if match.outcome == "create":
        return _plan_create(item, ctx, lock=lock, tag_reservations=tag_reservations)
    return _plan_matched(item, match, ctx, lock=lock)


def _duplicate_reasons(items: Sequence[_NormalizedItem]) -> dict[int, list[str]]:
    reasons: dict[int, list[str]] = {}
    external: dict[str, list[tuple[int, str]]] = {}
    serials: dict[str, list[tuple[int, str]]] = {}
    tags: dict[str, list[tuple[int, str]]] = {}
    for item in items:
        if item.external_id:
            external.setdefault(item.external_id, []).append((item.index, item.external_id))
        if item.serial_number:
            serials.setdefault(item.serial_number.casefold(), []).append((item.index, item.serial_number))
        if item.asset_tag:
            tags.setdefault(item.asset_tag, []).append((item.index, item.asset_tag))
    for label, buckets in (("external_id", external), ("serial_number", serials), ("asset_tag", tags)):
        for entries in buckets.values():
            if len(entries) < 2:
                continue
            display = entries[0][1]
            message = f"{label} '{display}' appears in more than one item."
            for index, _value in entries:
                reasons.setdefault(index, []).append(message)
    return reasons


def _plan_batch(items: Sequence[_NormalizedItem], ctx: _Context) -> list[_ItemPlan]:
    duplicates = _duplicate_reasons(items)
    reservations = _TagPreviewReservations()
    return [
        _build_plan(item, ctx, lock=False, duplicate_reasons=duplicates.get(item.index), tag_reservations=reservations)
        for item in items
    ]


# ── Persistence helpers ─────────────────────────────────────────────────────


def _materialize_manufacturer(plan: _ManufacturerPlan, ctx: _Context) -> Manufacturer:
    if plan.instance is not None:
        return plan.instance
    existing = (
        Manufacturer.objects.filter(Q(name__iexact=plan.name) | Q(slug__iexact=plan.slug or "")).order_by("pk").first()
    )
    if existing is not None:
        plan.instance = existing
        return existing
    slug = plan.slug or _preview_unique_slug(Manufacturer, plan.name)
    manufacturer = Manufacturer(name=plan.name, slug=slug)
    manufacturer.save()
    plan.instance = manufacturer
    return manufacturer


def _materialize_asset_type(plan: _AssetTypePlan | None, ctx: _Context) -> AssetType | None:
    if plan is None:
        return None
    if plan.existing is not None:
        return plan.existing
    manufacturer = _materialize_manufacturer(plan.manufacturer, ctx)  # type: ignore[arg-type]
    existing = AssetType.objects.filter(manufacturer=manufacturer, model__iexact=plan.model).order_by("pk").first()
    if existing is not None:
        plan.existing = existing
        return existing
    asset_type = AssetType(
        manufacturer=manufacturer,
        model=plan.model,
        category=plan.category,
        asset_role=plan.asset_role,
    )
    asset_type.save()
    plan.existing = asset_type
    return asset_type


def _materialize_software(planned: _PlannedSoftware, ctx: _Context) -> Software:
    if planned.instance is not None:
        return planned.instance
    existing = _lookup_software(planned.name, ctx)
    if existing is not None:
        planned.instance = existing
        return existing
    publisher = _materialize_manufacturer(planned.publisher_plan, ctx)  # type: ignore[arg-type]
    software = Software(tenant=ctx.tenant, name=planned.name, manufacturer=publisher, version="")
    software.save()
    planned.instance = software
    return software


def _specification_authorization(ctx: _Context) -> ResolvedAccessAuthorizationDTO:
    actor = ActorContextDTO(
        actor_id=ActorId(int(ctx.actor.pk)),
        authentication_revision=authentication_revision_for_actor(ctx.actor),
    )
    request = AccessScopeResolutionRequestDTO(
        actor=actor,
        selector=RequestedScopeSelectorDTO(
            mode="tenant",
            tenant_id=TenantId(int(ctx.tenant.pk)),
            tenant_group_id=None,
        ),
        operation="update_asset_specifications",
        required_permission="assets.change_asset",
    )
    resolved = resolve_access_scope(request)
    if not isinstance(resolved, AccessScopeResolvedDTO):
        raise PermissionDenied("The actor is not authorized for this Asset tenant.")
    return ResolvedAccessAuthorizationDTO(actor=actor, request=request, initial_scope=resolved.access_scope)


def _apply_specification(plan: _ItemPlan, type_obj: AssetType | None, ctx: _Context) -> None:
    spec_plan = plan.spec_plan
    asset = plan.asset
    if spec_plan is None or asset is None:
        return
    if spec_plan.type_changed:
        if type_obj is None or type_obj.pk is None:
            raise _ItemError(["The target Asset Type is unavailable."])
        target_id = type_obj.pk
    else:
        target_id = asset.asset_type_id
    try:
        definition, _definitions = load_effective_definition(target_id, "asset", tuple(stored_values_for(asset)))
    except (SpecificationDefinitionError, ValueError) as error:
        raise _ItemError(["Specification structure could not be resolved."]) from error
    destination = (
        DestinationAssetTypeSelectionDTO("replace", AssetTypeId(int(target_id)))
        if spec_plan.type_changed
        else DestinationAssetTypeSelectionDTO("keep_current", None)
    )
    try:
        result = update_asset_specifications(
            authorization=_specification_authorization(ctx),
            asset_id=AssetId(int(asset.pk)),
            destination=destination,
            expected_resource_revision=resource_revision_for_owner(asset),
            expected_definition_revision=DefinitionRevision(definition.revision),
            patch=SpecificationPatchDTO(set_values=dict(spec_plan.patch_set), clear_keys=spec_plan.patch_clear),
        )
    except ValidationError as error:
        raise _ItemError(_validation_error_messages(error)) from error
    if isinstance(result, CommandRejectedDTO):
        messages = [specification_message(issue.message_key) for issue in result.issues]
        raise _ItemError(messages or ["The specification command was rejected."])
    asset.refresh_from_db()


def _apply_asset_updates(plan: _ItemPlan, ctx: _Context) -> None:
    asset = plan.asset
    if asset is None or not plan.asset_updates:
        return
    for attribute, value in plan.asset_updates.items():
        setattr(asset, attribute, value)
    update_fields = list(plan.asset_updates)
    if "status" in plan.asset_updates:
        for disposal_field in ("disposed_at", "disposal_value"):
            if disposal_field not in update_fields:
                update_fields.append(disposal_field)
    if "updated_at" not in update_fields:
        update_fields.append("updated_at")
    asset.save(update_fields=update_fields)


def _apply_link(plan: _ItemPlan, ctx: _Context, asset: Asset) -> None:
    if plan.link_create:
        link = AssetDiscoveryLink(
            tenant=ctx.tenant,
            asset=asset,
            source=ctx.source,
            external_id=plan.link_external_id or plan.item.external_id or plan.item.serial_number or "",
            facts=plan.link_facts,
            last_seen_at=plan.link_last_seen,
            last_payload_hash=plan.link_payload_hash,
        )
        link.save()
        plan.link = link
        return
    link = plan.link
    if link is None:
        return
    update_fields: list[str] = []
    if link.last_payload_hash != plan.link_payload_hash or link.facts != plan.link_facts:
        link.facts = plan.link_facts
        link.last_payload_hash = plan.link_payload_hash
        update_fields.extend(["facts", "last_payload_hash"])
    if plan.link_last_seen is not None and link.last_seen_at != plan.link_last_seen:
        link.last_seen_at = plan.link_last_seen
        update_fields.append("last_seen_at")
    if update_fields:
        link.save(update_fields=update_fields)


def _apply_software(plan: _ItemPlan, ctx: _Context, asset: Asset) -> None:
    software_plan = plan.software_plan
    if software_plan is None:
        return
    for entry_plan in software_plan.entries:
        if entry_plan.action == "create":
            software = _materialize_software(entry_plan.planned, ctx)
            installed = InstalledSoftware(
                asset=asset,
                software=software,
                version_detected=entry_plan.entry.version,
                install_date=entry_plan.entry.install_date,
                discovered_by_agent=ctx.source,
                last_seen_date=entry_plan.entry.last_seen_at,
            )
            installed.save()
        elif entry_plan.action == "update" and entry_plan.existing is not None:
            installed = entry_plan.existing
            for attribute, value in entry_plan.updates.items():
                setattr(installed, attribute, value)
            update_fields = list(entry_plan.updates)
            update_fields.append("updated_at")
            installed.save(update_fields=update_fields)
    for row in software_plan.removed:
        row.delete()


def _apply_create_plan(plan: _ItemPlan, ctx: _Context) -> None:
    item = plan.item
    type_obj = _materialize_asset_type(plan.asset_type_plan, ctx)
    asset = Asset(
        tenant=ctx.tenant,
        name=item.name or "",
        serial_number=item.serial_number or "",
        asset_tag=item.asset_tag or "",
        asset_type=type_obj,
        asset_role=plan.role_obj,
        status=plan.status_obj,
        location=plan.location_obj,
        cost_center=plan.cost_center_obj,
    )
    proposed = plan.spec_plan.proposed_values if plan.spec_plan is not None else {}
    write_custom_field_data(asset, proposed, commit=False)
    asset.save()
    plan.asset = asset
    if "asset_tag" in plan.changes:
        plan.changes["asset_tag"]["to"] = asset.asset_tag
    plan.planned_tag = asset.asset_tag
    _apply_link(plan, ctx, asset)
    _apply_software(plan, ctx, asset)


def _apply_update_plan(plan: _ItemPlan, ctx: _Context) -> None:
    asset = plan.asset
    if asset is None:
        raise _ItemError(["The matched Asset is unavailable."])
    type_obj = None
    if plan.spec_plan is not None and plan.spec_plan.target_type_plan is not None:
        type_obj = _materialize_asset_type(plan.spec_plan.target_type_plan, ctx)
    _apply_asset_updates(plan, ctx)
    if plan.spec_plan is not None and plan.spec_plan.apply:
        _apply_specification(plan, type_obj, ctx)
    _apply_link(plan, ctx, asset)
    _apply_software(plan, ctx, asset)


# ── Result shaping and execution ────────────────────────────────────────────


def _software_summary(software_plan: _SoftwarePlan | None) -> dict | None:
    if software_plan is None:
        return None
    return {
        "created": software_plan.created,
        "updated": software_plan.updated,
        "unchanged": software_plan.unchanged,
        "removed": len(software_plan.removed),
    }


def _plan_to_result(plan: _ItemPlan) -> dict:
    item = plan.item
    action = plan.action
    asset = plan.asset
    if action == "conflict":
        asset_id = None
        asset_tag = None
        matched_by = None
    else:
        asset_id = asset.pk if asset is not None and asset.pk else None
        if asset is not None and asset.pk:
            asset_tag = asset.asset_tag
        else:
            asset_tag = plan.planned_tag
        matched_by = plan.matched_by if action in ("update", "unchanged") else None
    if action == "conflict":
        changes: dict = {}
        spec_changes: dict = {}
        facts_updated: list[str] = []
        software = None
    else:
        changes = plan.changes if action in ("create", "update", "unchanged") else {}
        spec_changes = (
            plan.spec_plan.changes if plan.spec_plan is not None and action in ("create", "update", "unchanged") else {}
        )
        facts_updated = list(plan.facts_updated) if action in ("create", "update", "unchanged") else []
        software = _software_summary(plan.software_plan) if action in ("create", "update", "unchanged") else None
    errors = None
    if action == "error":
        errors = list(plan.errors or ["The item could not be processed."])
    conflict = plan.conflict if action == "conflict" else None
    return {
        "index": item.index,
        "external_id": item.external_id,
        "serial_number": item.serial_number,
        "action": action,
        "matched_by": matched_by,
        "asset_id": asset_id,
        "asset_tag": asset_tag,
        "changes": changes,
        "specification_changes": spec_changes,
        "facts_updated": facts_updated,
        "software": software,
        "warnings": list(plan.warnings),
        "conflict": conflict,
        "errors": errors,
    }


def _minimal_result(item: _NormalizedItem, action: str) -> dict:
    return {
        "index": item.index,
        "external_id": item.external_id,
        "serial_number": item.serial_number,
        "action": action,
        "matched_by": None,
        "asset_id": None,
        "asset_tag": None,
        "changes": {},
        "specification_changes": {},
        "facts_updated": [],
        "software": None,
        "warnings": [],
        "conflict": None,
        "errors": None,
    }


def _error_result(item: _NormalizedItem, messages: Sequence[str]) -> dict:
    result = _minimal_result(item, "error")
    result["errors"] = list(messages) or ["The item could not be processed."]
    return result


def _conflict_result(item: _NormalizedItem, code: str, detail: str) -> dict:
    result = _minimal_result(item, "conflict")
    result["conflict"] = {"code": code, "detail": detail, "candidates": []}
    return result


_CONCURRENCY_SQLSTATES = frozenset({"40001", "40P01", "55P03"})


def _is_concurrency_operational_error(error: OperationalError) -> bool:
    cause = getattr(error, "__cause__", None)
    sqlstate = getattr(cause, "sqlstate", None) or getattr(cause, "pgcode", None)
    if sqlstate in _CONCURRENCY_SQLSTATES:
        return True
    message = str(error).lower()
    return any(
        token in message for token in ("deadlock detected", "could not serialize access", "could not obtain lock")
    )


def _execute_one(
    item: _NormalizedItem,
    ctx: _Context,
    duplicate_reasons: Sequence[str] | None = None,
) -> dict:
    try:
        with transaction.atomic():
            plan = _build_plan(item, ctx, lock=True, duplicate_reasons=duplicate_reasons)
            if plan.action in ("conflict", "error", "skipped"):
                return _plan_to_result(plan)
            if plan.action == "create":
                _apply_create_plan(plan, ctx)
            else:
                _apply_update_plan(plan, ctx)
            return _plan_to_result(plan)
    except _ItemError as error:
        return _error_result(item, error.messages)
    except ValidationError as error:
        return _error_result(item, _validation_error_messages(error))
    except IntegrityError:
        return _conflict_result(
            item,
            "CONCURRENT_WRITE",
            "The asset was modified concurrently; retry the request.",
        )
    except OperationalError as error:
        if not _is_concurrency_operational_error(error):
            raise
        return _conflict_result(
            item,
            "CONCURRENT_WRITE",
            "The asset was modified concurrently; retry the request.",
        )


def _execute_plans_sequential(
    items: Sequence[_NormalizedItem],
    ctx: _Context,
    duplicates: Mapping[int, list[str]],
) -> list[dict]:
    results: list[dict] = []
    with actor_change_context(ctx.actor):
        for item in items:
            results.append(_execute_one(item, ctx, duplicates.get(item.index)))
    return results


def _execute_plans_atomic(
    items: Sequence[_NormalizedItem],
    ctx: _Context,
    duplicates: Mapping[int, list[str]],
) -> list[dict]:
    results: list[dict] = []
    failed_at: int | None = None
    try:
        with transaction.atomic():
            with actor_change_context(ctx.actor):
                for index, item in enumerate(items):
                    result = _execute_one(item, ctx, duplicates.get(item.index))
                    results.append(result)
                    if result["action"] in ("conflict", "error"):
                        failed_at = index
                        raise _RollbackBatch(results)
    except _RollbackBatch:
        if failed_at is not None:
            reservations = _TagPreviewReservations()
            for item in items[failed_at + 1 :]:
                plan = _build_plan(
                    item,
                    ctx,
                    lock=False,
                    duplicate_reasons=duplicates.get(item.index),
                    tag_reservations=reservations,
                )
                results.append(_plan_to_result(plan))
        return results
    return results


def _envelope(ctx: _Context, results: Sequence[dict]) -> dict:
    summary = {
        "total": len(results),
        "created": sum(1 for result in results if result["action"] == "create"),
        "updated": sum(1 for result in results if result["action"] == "update"),
        "unchanged": sum(1 for result in results if result["action"] == "unchanged"),
        "skipped": sum(1 for result in results if result["action"] == "skipped"),
        "conflicts": sum(1 for result in results if result["action"] == "conflict"),
        "errors": sum(1 for result in results if result["action"] == "error"),
        "software_upserted": sum(
            (result["software"]["created"] + result["software"]["updated"]) for result in results if result["software"]
        ),
        "software_removed": sum(result["software"]["removed"] for result in results if result["software"]),
    }
    return {
        "dry_run": ctx.dry_run,
        "source": ctx.source,
        "tenant": {"id": ctx.tenant.pk, "slug": ctx.tenant.slug},
        "atomic": ctx.atomic,
        "summary": summary,
        "results": list(results),
    }


def upsert_discovered_assets(
    tenant: Tenant,
    actor: object,
    source: object,
    items: object,
    *,
    dry_run: bool = False,
    mode: str = "upsert",
    atomic: bool = False,
    software_sync_mode: str = "merge",
    create_missing_catalog: bool = False,
    default_status: str | None = None,
) -> dict:
    """Match, validate and upsert a batch of externally discovered assets.

    The caller passes the already-resolved active ``tenant`` and authenticated
    ``actor``; the service never resolves a scope from a request and never reads
    or writes another tenant's rows.  ``dry_run=True`` executes the identical
    planning and validation path without any write (including no
    ``AssetTagSequence`` allocation).  With ``atomic=True`` any conflict or
    item error rolls the whole batch back and the returned report still covers
    every item.
    """
    batch = _prepare_batch(
        tenant,
        actor,
        source,
        items,
        dry_run=dry_run,
        mode=mode,
        atomic=atomic,
        software_sync_mode=software_sync_mode,
        create_missing_catalog=create_missing_catalog,
        default_status=default_status,
    )
    ctx = _prepare_context(batch, tenant, actor)
    duplicates = _duplicate_reasons(batch.items)
    initial_plans = _plan_batch(batch.items, ctx)
    if dry_run:
        return _envelope(ctx, [_plan_to_result(plan) for plan in initial_plans])
    if atomic:
        if any(plan.action in ("conflict", "error") for plan in initial_plans):
            return _envelope(ctx, [_plan_to_result(plan) for plan in initial_plans])
        results = _execute_plans_atomic(batch.items, ctx, duplicates)
        return _envelope(ctx, results)
    results = _execute_plans_sequential(batch.items, ctx, duplicates)
    return _envelope(ctx, results)


#: Convenience aliases for callers that prefer a batch-oriented name.
upsert_discovery_batch = upsert_discovered_assets
discovery_upsert = upsert_discovered_assets

__all__ = [
    "DiscoveryUpsertInputError",
    "MAX_BATCH_SIZE",
    "MAX_FACTS_BYTES",
    "MAX_FACTS_KEYS",
    "MAX_INSTALLED_SOFTWARE",
    "discovery_upsert",
    "upsert_discovered_assets",
    "upsert_discovery_batch",
]

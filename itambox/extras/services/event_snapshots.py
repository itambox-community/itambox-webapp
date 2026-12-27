"""Curated, allowlisted object snapshots for opt-in webhook payload profiles.

Snapshots are captured once, inside the business transaction that emits the
``Event``, so retries, worker lag, later edits, and deletes can never change
what a delivery reports. Each supported model has an explicit projector below:
only the fields named there are read. Domain serializers (``serialize_object``),
custom fields, secrets, ciphertext, and ``_change_logging_excluded_fields`` are
never consulted.

Profiles:

* ``metadata`` — no snapshot; the exact 1.x metadata-only ``data`` block.
* ``summary`` — curated identity, key operational fields, ``changes``, and
  ``object_url``.
* ``detailed`` — the summary plus secondary operational metadata.

The serialized snapshot is capped at :data:`MAX_SNAPSHOT_BYTES`; fields are
dropped deterministically from the end of the projector's optional field order
until the snapshot fits, and a ``truncated`` marker records that it happened.
"""

from __future__ import annotations

import datetime as _datetime
import decimal
import json
import math
import uuid
from typing import Any, Callable
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.urls import NoReverseMatch

from core.chat_adapters import validate_deep_link
from extras.models import WebhookEndpoint

PAYLOAD_PROFILE_METADATA = WebhookEndpoint.PAYLOAD_PROFILE_METADATA
PAYLOAD_PROFILE_SUMMARY = WebhookEndpoint.PAYLOAD_PROFILE_SUMMARY
PAYLOAD_PROFILE_DETAILED = WebhookEndpoint.PAYLOAD_PROFILE_DETAILED
SNAPSHOT_PROFILES = frozenset({PAYLOAD_PROFILE_SUMMARY, PAYLOAD_PROFILE_DETAILED})
VALID_PAYLOAD_PROFILES = frozenset({PAYLOAD_PROFILE_METADATA, PAYLOAD_PROFILE_SUMMARY, PAYLOAD_PROFILE_DETAILED})

PAYLOAD_FORMAT_AUTO = WebhookEndpoint.PAYLOAD_FORMAT_AUTO
PAYLOAD_FORMAT_STANDARD = WebhookEndpoint.PAYLOAD_FORMAT_STANDARD
PAYLOAD_FORMAT_SLACK = WebhookEndpoint.PAYLOAD_FORMAT_SLACK
PAYLOAD_FORMAT_TEAMS = WebhookEndpoint.PAYLOAD_FORMAT_TEAMS
VALID_PAYLOAD_FORMATS = frozenset(
    {PAYLOAD_FORMAT_AUTO, PAYLOAD_FORMAT_STANDARD, PAYLOAD_FORMAT_SLACK, PAYLOAD_FORMAT_TEAMS}
)
CHAT_PAYLOAD_FORMATS = frozenset({PAYLOAD_FORMAT_SLACK, PAYLOAD_FORMAT_TEAMS})

MAX_SNAPSHOT_BYTES = 16 * 1024
MAX_SNAPSHOT_STRING = 512
MAX_SNAPSHOT_LIST = 50
MAX_SNAPSHOT_DEPTH = 4

_ESSENTIAL_FIELDS = ("id", "display")

# Defence in depth: a projector that ever named one of these keys would still
# never publish it. They cover secrets, ciphertext, credentials, and free-text
# fields that could carry sensitive content.
_FORBIDDEN_SNAPSHOT_FIELDS = frozenset(
    {
        "secret",
        "secrets",
        "headers",
        "header",
        "password",
        "token",
        "api_key",
        "private_key",
        "access_token",
        "refresh_token",
        "product_key",
        "license_key",
        "config",
        "custom_field_data",
        "notes",
        "signature_data",
        "signature_hash",
        "verification_hash",
        "signature_canvas",
        "evidence_snapshot",
        "provider_config",
        "provider_evidence",
        "ip_address",
        "user_agent",
        "terms",
        "sla_terms",
    }
)


def _safe_get(obj: Any, attr: str, default: Any = None) -> Any:
    if obj is None:
        return default
    try:
        return getattr(obj, attr)
    except (AttributeError, ObjectDoesNotExist, ValueError):
        return default


def _safe_text(value: Any) -> str | None:
    if value is None:
        return None
    try:
        text = str(value)
    except (AttributeError, ObjectDoesNotExist, ValueError, TypeError, KeyError):
        return None
    text = text.strip()
    return text or None


def _safe_display(instance: Any) -> str:
    display = _safe_text(instance)
    if display:
        return display[:MAX_SNAPSHOT_STRING]
    meta = getattr(instance, "_meta", None)
    label = getattr(meta, "model_name", "object")
    return f"{label} {getattr(instance, 'pk', '')}".strip()


def _asset_display(instance: Any) -> str:
    tag = _safe_text(_safe_get(instance, "asset_tag"))
    name = _safe_text(_safe_get(instance, "name"))
    if tag and name:
        return f"{tag} — {name}"[:MAX_SNAPSHOT_STRING]
    return _safe_display(instance)


def _entity_ref(obj: Any) -> dict[str, Any] | None:
    """Compact identity reference for a related row: id, slug, name/display."""
    if obj is None:
        return None
    ref: dict[str, Any] = {}
    pk = _safe_get(obj, "pk")
    if pk is not None:
        ref["id"] = pk
    slug = _safe_text(_safe_get(obj, "slug"))
    if slug:
        ref["slug"] = slug
    name = _safe_text(_safe_get(obj, "name"))
    if not name:
        name = _safe_text(obj)
    if name:
        ref["name"] = name
    return ref or None


def _slug_ref(obj: Any) -> dict[str, Any] | None:
    """Curated ``{slug, name}`` reference for catalog rows (status, type, category)."""
    if obj is None:
        return None
    ref: dict[str, Any] = {}
    slug = _safe_text(_safe_get(obj, "slug"))
    if slug:
        ref["slug"] = slug
    name = _safe_text(_safe_get(obj, "name")) or _safe_text(obj)
    if name:
        ref["name"] = name
    if not ref:
        return _entity_ref(obj)
    return ref


def _tenant_ref(tenant_obj: Any) -> dict[str, Any] | None:
    if tenant_obj is None:
        return None
    ref: dict[str, Any] = {}
    pk = _safe_get(tenant_obj, "pk")
    if pk is not None:
        ref["id"] = pk
    slug = _safe_text(_safe_get(tenant_obj, "slug"))
    if slug:
        ref["slug"] = slug
    name = _safe_text(_safe_get(tenant_obj, "name"))
    if name:
        ref["name"] = name
    return ref or None


def _resolve_tenant_object(instance: Any) -> Any:
    tenant = _safe_get(instance, "tenant")
    if tenant is not None:
        return tenant
    lookup = _safe_get(type(instance), "tenant_lookup") or _safe_get(type(instance), "changelog_tenant_lookup")
    if lookup:
        value: Any = instance
        for part in str(lookup).split("__"):
            value = _safe_get(value, part)
            if value is None:
                return None
        return value
    return None


def _tenant_of(instance: Any) -> dict[str, Any] | None:
    return _tenant_ref(_resolve_tenant_object(instance))


def _attr(path: str) -> Callable[[Any], Any]:
    parts = path.split("__")

    def extract(instance: Any) -> Any:
        value: Any = instance
        for part in parts:
            value = _safe_get(value, part)
            if value is None:
                return None
        return value

    return extract


def _rel(path: str) -> Callable[[Any], Any]:
    parts = path.split("__")

    def extract(instance: Any) -> Any:
        value: Any = instance
        for part in parts:
            value = _safe_get(value, part)
            if value is None:
                return None
        return _entity_ref(value)

    return extract


def _slug_rel(path: str) -> Callable[[Any], Any]:
    parts = path.split("__")

    def extract(instance: Any) -> Any:
        value: Any = instance
        for part in parts:
            value = _safe_get(value, part)
            if value is None:
                return None
        return _slug_ref(value)

    return extract


def _tag_slugs(instance: Any) -> list[str] | None:
    tags = _safe_get(instance, "tags")
    if tags is None:
        return None
    try:
        return sorted(str(slug) for slug in tags.values_list("slug", flat=True))
    except (AttributeError, ValueError, ObjectDoesNotExist, TypeError):
        return None


class _SnapshotSpec:
    __slots__ = ("summary", "detailed", "display")

    def __init__(
        self,
        *,
        summary: tuple[tuple[str, Callable[[Any], Any]], ...],
        detailed: tuple[tuple[str, Callable[[Any], Any]], ...] = (),
        display: Callable[[Any], str] | None = None,
    ) -> None:
        self.summary = summary
        self.detailed = detailed
        self.display = display


_REL = _rel
_SLUG = _slug_rel
_A = _attr
_TENANT = _tenant_of
_TAGS = _tag_slugs

_INVENTORY_DETAILED = (
    ("supplier", _REL("supplier")),
    ("ean", _A("ean")),
    ("min_qty", _A("min_qty")),
    ("allow_overallocate", _A("allow_overallocate")),
    ("tags", _TAGS),
)

_SNAPSHOT_SPECS: dict[str, _SnapshotSpec] = {
    "assets.asset": _SnapshotSpec(
        display=_asset_display,
        summary=(
            ("asset_tag", _A("asset_tag")),
            ("name", _A("name")),
            ("serial", _A("serial_number")),
            ("status", _SLUG("status")),
            ("asset_type", _SLUG("asset_type")),
            ("category", _SLUG("category")),
            ("tenant", _TENANT),
        ),
        detailed=(
            ("location", _REL("location")),
            ("manufacturer", _REL("asset_type__manufacturer")),
            ("model", _A("asset_type__model")),
            ("supplier", _REL("supplier")),
            ("purchase_date", _A("purchase_date")),
            ("in_service_date", _A("in_service_date")),
            ("tags", _TAGS),
        ),
    ),
    "assets.assetassignment": _SnapshotSpec(
        summary=(
            ("is_active", _A("is_active")),
            ("asset", _REL("asset")),
            ("assigned_user", _REL("assigned_user")),
            ("assigned_location", _REL("assigned_location")),
            ("checked_out_at", _A("checked_out_at")),
            ("expected_checkin_date", _A("expected_checkin_date")),
            ("tenant", _TENANT),
        ),
        detailed=(
            ("is_loan", _A("is_loan")),
            ("due_date", _A("due_date")),
            ("returned_at", _A("returned_at")),
            ("checked_in_at", _A("checked_in_at")),
            ("checked_out_by", _REL("checked_out_by")),
            ("assigned_asset", _REL("assigned_asset")),
            ("pre_checkout_status", _SLUG("pre_checkout_status")),
            ("tags", _TAGS),
        ),
    ),
    "assets.assetrequest": _SnapshotSpec(
        summary=(
            ("status", _A("status")),
            ("asset_type", _SLUG("asset_type")),
            ("qty", _A("qty")),
            ("requester", _REL("requester")),
            ("request_date", _A("request_date")),
            ("tenant", _TENANT),
        ),
        detailed=(
            ("asset", _REL("asset")),
            ("assigned_user", _REL("assigned_user")),
            ("assigned_location", _REL("assigned_location")),
            ("source_location", _REL("source_location")),
            ("response_date", _A("response_date")),
            ("is_group", _A("is_group")),
            ("tags", _TAGS),
        ),
    ),
    "assets.assetmaintenance": _SnapshotSpec(
        summary=(
            ("maintenance_type", _A("maintenance_type")),
            ("status", _A("status")),
            ("asset", _REL("asset")),
            ("start_date", _A("start_date")),
            ("completion_date", _A("completion_date")),
            ("tenant", _TENANT),
        ),
        detailed=(
            ("supplier", _REL("supplier")),
            ("performed_by", _A("performed_by")),
            ("tags", _TAGS),
        ),
    ),
    "assets.warranty": _SnapshotSpec(
        summary=(
            ("warranty_type", _A("warranty_type")),
            ("asset", _REL("asset")),
            ("start_date", _A("start_date")),
            ("end_date", _A("end_date")),
            ("tenant", _TENANT),
        ),
        detailed=(
            ("supplier", _REL("supplier")),
            ("reference", _A("reference")),
        ),
    ),
    "procurement.purchaseorder": _SnapshotSpec(
        summary=(
            ("status", _A("status")),
            ("order_number", _A("order_number")),
            ("supplier", _REL("supplier")),
            ("order_date", _A("order_date")),
            ("expected_delivery_date", _A("expected_delivery_date")),
            ("tenant", _TENANT),
        ),
        detailed=(
            ("destination_location", _REL("destination_location")),
            ("currency", _A("currency")),
            ("created_by", _REL("created_by")),
        ),
    ),
    "procurement.contract": _SnapshotSpec(
        summary=(
            ("name", _A("name")),
            ("contract_number", _A("contract_number")),
            ("contract_type", _A("contract_type")),
            ("status", _A("status")),
            ("auto_renew", _A("auto_renew")),
            ("supplier", _REL("supplier")),
            ("start_date", _A("start_date")),
            ("end_date", _A("end_date")),
            ("tenant", _TENANT),
        ),
        detailed=(
            ("renewal_date", _A("renewal_date")),
            ("billing_cycle", _A("billing_cycle")),
            ("currency", _A("currency")),
            ("cost_center", _REL("cost_center")),
            ("coverage_hours", _A("coverage_hours")),
            ("sla_response_time", _A("sla_response_time")),
            ("sla_resolution_time", _A("sla_resolution_time")),
        ),
    ),
    "licenses.license": _SnapshotSpec(
        summary=(
            ("name", _A("name")),
            ("license_type", _A("license_type")),
            ("software", _REL("software")),
            ("seats", _A("seats")),
            ("expiration_date", _A("expiration_date")),
            ("tenant", _TENANT),
        ),
        detailed=(
            ("supplier", _REL("supplier")),
            ("version", _A("version")),
            ("purchase_date", _A("purchase_date")),
            ("order_number", _A("order_number")),
            ("tags", _TAGS),
        ),
    ),
    "subscriptions.subscription": _SnapshotSpec(
        summary=(
            ("name", _A("name")),
            ("slug", _A("slug")),
            ("status", _A("status")),
            ("type", _A("type")),
            ("billing_cycle", _A("billing_cycle")),
            ("supplier", _REL("supplier")),
            ("start_date", _A("start_date")),
            ("renewal_date", _A("renewal_date")),
            ("tenant", _TENANT),
        ),
        detailed=(
            ("term_months", _A("term_months")),
            ("licensed_quantity", _A("licensed_quantity")),
            ("vendor_contract_auto_renews", _A("vendor_contract_auto_renews")),
            ("linked_contract", _REL("linked_contract")),
            ("cancellation_date", _A("cancellation_date")),
            ("cost_center", _REL("cost_center")),
            ("owner", _REL("owner")),
            ("tags", _TAGS),
        ),
    ),
    "inventory.accessory": _SnapshotSpec(
        summary=(
            ("name", _A("name")),
            ("slug", _A("slug")),
            ("part_number", _A("part_number")),
            ("manufacturer", _REL("manufacturer")),
            ("category", _REL("category")),
            ("tenant", _TENANT),
        ),
        detailed=_INVENTORY_DETAILED,
    ),
    "inventory.consumable": _SnapshotSpec(
        summary=(
            ("name", _A("name")),
            ("slug", _A("slug")),
            ("part_number", _A("part_number")),
            ("manufacturer", _REL("manufacturer")),
            ("category", _REL("category")),
            ("tenant", _TENANT),
        ),
        detailed=_INVENTORY_DETAILED,
    ),
    "inventory.component": _SnapshotSpec(
        summary=(
            ("name", _A("name")),
            ("slug", _A("slug")),
            ("part_number", _A("part_number")),
            ("manufacturer", _REL("manufacturer")),
            ("category", _REL("category")),
            ("tenant", _TENANT),
        ),
        detailed=_INVENTORY_DETAILED,
    ),
    "compliance.custodyreceipt": _SnapshotSpec(
        summary=(
            ("acceptance_status", _A("acceptance_status")),
            ("asset", _REL("asset")),
            ("holder", _REL("holder")),
            ("accepted_date", _A("accepted_date")),
            ("signed_at", _A("signed_at")),
            ("qms_reference", _A("qms_reference")),
            ("tenant", _TENANT),
        ),
        detailed=(
            ("acceptance_method", _A("acceptance_method")),
            ("eula_version", _A("eula_version")),
            ("signature_provider", _A("signature_provider")),
            ("provider_reference", _A("provider_reference")),
            ("created_date", _A("created_date")),
        ),
    ),
}


def model_snapshot_label(model: Any) -> str | None:
    """Return ``app_label.model_name`` for a ContentType-like or model object."""
    if model is None:
        return None
    app_label = getattr(model, "app_label", None)
    model_name = getattr(model, "model", None)
    if isinstance(app_label, str) and isinstance(model_name, str):
        return f"{app_label}.{model_name}"
    meta = getattr(model, "_meta", None)
    if meta is not None:
        return f"{meta.app_label}.{meta.model_name}"
    return None


def summary_field_names(model_label: str | None) -> tuple[str, ...]:
    spec = _SNAPSHOT_SPECS.get(model_label or "")
    if spec is None:
        return _ESSENTIAL_FIELDS
    return ("id", "display", *(name for name, _ in spec.summary))


# -- Payload profile helpers -------------------------------------------------


def normalize_payload_profile(value: Any) -> str | None:
    """Return ``value`` when it names a known profile, else ``None``."""
    return value if value in VALID_PAYLOAD_PROFILES else None


def normalize_payload_format(value: Any) -> str | None:
    """Return ``value`` when it names a known payload format, else ``None``."""
    return value if value in VALID_PAYLOAD_FORMATS else None


def endpoint_payload_profile(endpoint: Any) -> str:
    value = getattr(endpoint, "payload_profile", PAYLOAD_PROFILE_METADATA)
    return value if value in VALID_PAYLOAD_PROFILES else PAYLOAD_PROFILE_METADATA


def endpoint_payload_format(endpoint: Any) -> str:
    value = getattr(endpoint, "payload_format", PAYLOAD_FORMAT_AUTO)
    return value if value in VALID_PAYLOAD_FORMATS else PAYLOAD_FORMAT_AUTO


def endpoint_requires_snapshot(endpoint: Any) -> bool:
    """Whether an event targeted at ``endpoint`` needs a curated object snapshot.

    Non-metadata payload profiles always do. Chat adapters render structured
    cards instead of the metadata-only envelope and therefore need one as
    well — both for an explicit chat ``payload_format`` and for ``auto``
    endpoints whose URL host detection resolves to a chat target, so the
    emission-time capture matches the send-time format resolution.
    """
    if endpoint is None:
        return False
    if endpoint_payload_profile(endpoint) != PAYLOAD_PROFILE_METADATA:
        return True
    payload_format = endpoint_payload_format(endpoint)
    if payload_format in CHAT_PAYLOAD_FORMATS:
        return True
    if payload_format != PAYLOAD_FORMAT_AUTO:
        return False
    url = getattr(endpoint, "url", None)
    if not isinstance(url, str) or not url:
        return False
    # inline import: heavy-import: core.http pulls in requests; keep the
    # event-emission import path (signals -> services) light.
    from core.http import webhook_target_kind

    return webhook_target_kind(url) in CHAT_PAYLOAD_FORMATS


# -- Value cleaning ----------------------------------------------------------


def _clean_string(value: str) -> str | None:
    if not value or value.startswith("enc$"):
        return None
    return value[:MAX_SNAPSHOT_STRING]


def _clean_sequence(values: Any, depth: int) -> list[Any] | None:
    if depth >= MAX_SNAPSHOT_DEPTH:
        return None
    items = [_clean_scalar(item, depth + 1) for item in values[:MAX_SNAPSHOT_LIST]]
    filtered = [item for item in items if item is not None]
    return filtered or None


def _clean_mapping(value: dict[Any, Any], depth: int) -> dict[str, Any] | None:
    if depth >= MAX_SNAPSHOT_DEPTH:
        return None
    cleaned: dict[str, Any] = {}
    for key, item in value.items():
        if not isinstance(key, str) or key in _FORBIDDEN_SNAPSHOT_FIELDS:
            continue
        cleaned_item = _clean_scalar(item, depth + 1)
        if cleaned_item is not None:
            cleaned[key] = cleaned_item
    return cleaned or None


def _clean_leaf(value: Any) -> tuple[bool, Any]:
    """Return ``(handled, cleaned)`` for scalar leaves that need no recursion."""
    if value is None:
        return True, None
    if type(value) in (bool, int):
        return True, value
    if type(value) is float:
        return True, value if math.isfinite(value) else None
    if isinstance(value, (decimal.Decimal, uuid.UUID)):
        return True, str(value)
    if isinstance(value, (_datetime.datetime, _datetime.date, _datetime.time)):
        return True, value.isoformat()
    if isinstance(value, (bytes, bytearray, memoryview)):
        return True, None
    return False, None


def _clean_scalar(value: Any, depth: int = 0) -> Any:
    """Convert one allowlisted value to bounded JSON-safe data.

    Returns ``None`` for absent/unusable values. Strings that look like
    ``enc$`` ciphertext are dropped so no encrypted value can reach a payload.
    """
    handled, result = _clean_leaf(value)
    if handled:
        return result
    if isinstance(value, str):
        return _clean_string(value)
    if isinstance(value, (list, tuple)):
        return _clean_sequence(value, depth)
    if isinstance(value, dict):
        return _clean_mapping(value, depth)
    return _safe_text(value)


def _change_scalar(value: Any) -> Any:
    """JSON-safe change value that preserves ``None`` (field was unset)."""
    if value is None:
        return None
    cleaned = _clean_scalar(value)
    return cleaned if cleaned is not None else None


def _normalize_changes(changes: Any, excluded: frozenset[str]) -> dict[str, Any]:
    if not isinstance(changes, dict):
        return {}
    out: dict[str, Any] = {}
    for field_name, change in changes.items():
        if not isinstance(field_name, str):
            continue
        if field_name in excluded or field_name in _FORBIDDEN_SNAPSHOT_FIELDS:
            continue
        if not isinstance(change, dict) or "from" not in change or "to" not in change:
            continue
        old = _change_scalar(change.get("from"))
        new = _change_scalar(change.get("to"))
        if json.dumps(old, sort_keys=True) == json.dumps(new, sort_keys=True):
            continue
        out[field_name] = {"from": old, "to": new}
    return out


def _encoded_size(value: Any) -> int:
    return len(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8"))


# -- URL helpers -------------------------------------------------------------


def _base_url() -> str | None:
    base = (getattr(settings, "ITAMBOX_BASE_URL", "") or "").strip().rstrip("/")
    if not base:
        return None
    parsed = urlsplit(base)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return base


def object_url_for(instance: Any) -> str | None:
    """Build the deep link from ``ITAMBOX_BASE_URL`` and ``get_absolute_url()``."""
    base = _base_url()
    if base is None:
        return None
    getter = _safe_get(instance, "get_absolute_url")
    if not callable(getter):
        return None
    try:
        path = str(getter())
    except (NoReverseMatch, AttributeError, ValueError, TypeError):
        return None
    if not path.startswith("/") or path.startswith("//"):
        return None
    url = f"{base}{path}"
    return url if len(url) <= 2000 else None


# -- Snapshot construction ---------------------------------------------------


def build_event_snapshot(instance: Any, *, changes: Any = None, object_id: Any = None) -> dict[str, Any]:
    """Build the capped curated snapshot for ``instance`` at emission time."""
    meta = getattr(instance, "_meta", None)
    model_label = f"{meta.app_label}.{meta.model_name}" if meta is not None else ""
    spec = _SNAPSHOT_SPECS.get(model_label)
    excluded = frozenset(getattr(type(instance), "_change_logging_excluded_fields", ()) or ())

    pk = _safe_get(instance, "pk")
    if pk is None and object_id is not None:
        pk = object_id
    if spec is None:
        obj: dict[str, Any] = (
            {"id": pk, "display": _safe_display(instance)} if pk is not None else {"display": _safe_display(instance)}
        )
    else:
        display_value = spec.display(instance) if spec.display is not None else _safe_display(instance)
        obj = {"id": pk, "display": display_value}
        for name, extractor in (*spec.summary, *spec.detailed):
            if name in excluded or name in _FORBIDDEN_SNAPSHOT_FIELDS:
                continue
            try:
                raw = extractor(instance)
            except (AttributeError, ObjectDoesNotExist, ValueError, TypeError):
                raw = None
            cleaned = _clean_scalar(raw)
            if cleaned is not None:
                obj[name] = cleaned

    snapshot: dict[str, Any] = {
        "object": obj,
        "changes": _normalize_changes(changes, excluded),
    }
    object_url = object_url_for(instance)
    if object_url:
        snapshot["object_url"] = object_url
    return enforce_snapshot_cap(snapshot)


def sanitize_snapshot(snapshot: Any) -> dict[str, Any]:
    """Return a bounded, allowlisted copy of a stored snapshot structure."""
    if not isinstance(snapshot, dict):
        return {}
    raw_object = snapshot.get("object")
    obj: dict[str, Any] = {}
    if isinstance(raw_object, dict):
        for key, value in raw_object.items():
            if not isinstance(key, str) or key in _FORBIDDEN_SNAPSHOT_FIELDS:
                continue
            cleaned = _clean_scalar(value)
            if cleaned is not None:
                obj[key] = cleaned
    changes = _normalize_changes(snapshot.get("changes"), frozenset())
    clean: dict[str, Any] = {"object": obj, "changes": changes}
    if isinstance(snapshot.get("object_url"), str) and snapshot["object_url"].startswith(("http://", "https://")):
        clean["object_url"] = snapshot["object_url"][:2000]
    if snapshot.get("truncated") is True:
        clean["truncated"] = True
    return clean


def _drop_object_tail(snapshot: dict[str, Any], limit: int) -> dict[str, Any]:
    obj = snapshot.get("object")
    if not isinstance(obj, dict):
        return snapshot
    droppable = [key for key in obj if key not in _ESSENTIAL_FIELDS]
    while droppable and _encoded_size(snapshot) > limit:
        obj.pop(droppable.pop(), None)
    return snapshot


def _drop_object_url(snapshot: dict[str, Any], limit: int) -> dict[str, Any]:
    snapshot.pop("object_url", None)
    return snapshot


def _drop_change_tail(snapshot: dict[str, Any], limit: int) -> dict[str, Any]:
    changes = snapshot.get("changes")
    if not isinstance(changes, dict):
        return snapshot
    keys = list(changes)
    while keys and _encoded_size(snapshot) > limit:
        changes.pop(keys.pop(), None)
    return snapshot


def _trim_display(snapshot: dict[str, Any], limit: int) -> dict[str, Any]:
    obj = snapshot.get("object")
    if not isinstance(obj, dict) or not isinstance(obj.get("display"), str):
        return snapshot
    display = obj["display"]
    while len(display) > 16 and _encoded_size(snapshot) > limit:
        display = display[: max(16, len(display) // 2)]
    obj["display"] = display
    return snapshot


def _reduce_to_essentials(snapshot: dict[str, Any], limit: int) -> dict[str, Any]:
    obj = snapshot.get("object") if isinstance(snapshot.get("object"), dict) else {}
    essential: dict[str, Any] = {key: obj[key] for key in ("id",) if key in obj}
    if isinstance(obj.get("display"), str):
        essential["display"] = obj["display"][:64]
    return {"object": essential, "changes": {}, "truncated": True}


def _minimal_snapshot(snapshot: dict[str, Any], limit: int) -> dict[str, Any]:
    return {"object": {}, "changes": {}, "truncated": True}


def enforce_snapshot_cap(snapshot: dict[str, Any], *, limit: int = MAX_SNAPSHOT_BYTES) -> dict[str, Any]:
    """Deterministically shrink ``snapshot`` so its encoded size never exceeds ``limit``."""
    snapshot = sanitize_snapshot(snapshot)
    if _encoded_size(snapshot) <= limit:
        return snapshot
    snapshot["truncated"] = True
    shrinkers = (
        _drop_object_tail,
        _drop_object_url,
        _drop_change_tail,
        _trim_display,
        _reduce_to_essentials,
        _minimal_snapshot,
    )
    for shrinker in shrinkers:
        if _encoded_size(snapshot) <= limit:
            break
        snapshot = shrinker(snapshot, limit)
    return snapshot


def snapshot_payload_data(
    event_data: Any,
    snapshot: Any,
    *,
    model_label: str | None,
    profile: str,
    fallback_object_id: Any = None,
) -> dict[str, Any]:
    """Build the ``data`` block for a delivery at ``profile`` from an immutable snapshot."""
    base = dict(event_data) if isinstance(event_data, dict) else {}
    if profile not in SNAPSHOT_PROFILES:
        return base

    clean_snapshot = enforce_snapshot_cap(sanitize_snapshot(snapshot))
    raw_object = clean_snapshot.get("object")
    obj = dict(raw_object) if isinstance(raw_object, dict) else {}
    if profile == PAYLOAD_PROFILE_SUMMARY:
        allowed = set(summary_field_names(model_label))
        obj = {key: value for key, value in obj.items() if key in allowed}
    if not obj and fallback_object_id is not None:
        obj = {"id": fallback_object_id}

    data = dict(base)
    data["snapshot_profile"] = profile
    if clean_snapshot.get("object_url"):
        data["object_url"] = clean_snapshot["object_url"]
    data["object"] = obj
    data["changes"] = clean_snapshot.get("changes") or {}
    if clean_snapshot.get("truncated"):
        data["truncated"] = True
    return _enforce_data_cap(data)


def _enforce_data_cap(data: dict[str, Any], *, limit: int = MAX_SNAPSHOT_BYTES) -> dict[str, Any]:
    if _encoded_size(data) <= limit:
        return data
    data["truncated"] = True
    obj = data.get("object")
    if isinstance(obj, dict):
        droppable = [key for key in obj if key not in _ESSENTIAL_FIELDS]
        while droppable and _encoded_size(data) > limit:
            obj.pop(droppable.pop(), None)
    if _encoded_size(data) > limit:
        data.pop("object_url", None)
    if _encoded_size(data) > limit:
        obj = data.get("object") if isinstance(data.get("object"), dict) else {}
        data["object"] = {key: value for key, value in obj.items() if key in _ESSENTIAL_FIELDS}
        data["changes"] = {}
    return data


# -- Synthetic test-send sample ---------------------------------------------

_SAMPLE_OBJECT_SUMMARY: dict[str, Any] = {
    "id": 0,
    "display": "ITAMbox webhook sample object",
    "name": "ITAMbox webhook sample object",
    "status": {"slug": "active", "name": "Active"},
}
_SAMPLE_OBJECT_DETAILED: dict[str, Any] = {
    "serial": "SAMPLE-0001",
    "location": {"id": 0, "name": "Sample Location"},
    "tags": ["sample"],
}
_SAMPLE_CHANGES: dict[str, Any] = {"status": {"from": "pending", "to": "active"}}


def test_payload_data(profile: str) -> dict[str, Any]:
    """Synthetic ``data`` block for a webhook test send (no real tenant data)."""
    base: dict[str, Any] = {"app_label": "extras", "model_name": "webhookendpoint"}
    if profile not in SNAPSHOT_PROFILES:
        return base
    obj = dict(_SAMPLE_OBJECT_SUMMARY)
    if profile == PAYLOAD_PROFILE_DETAILED:
        obj.update(_SAMPLE_OBJECT_DETAILED)
    return {
        **base,
        "snapshot_profile": profile,
        "object": obj,
        "changes": dict(_SAMPLE_CHANGES),
    }


# -- Chat card projection ------------------------------------------------------

CHAT_FACTS_LIMIT = 20


def _chat_label(key: str) -> str:
    """Humanize a snapshot field name for display on a chat card."""
    return key.replace("_", " ").capitalize()


def _chat_value(value: Any) -> str | None:
    """Flatten one snapshot value into a single-line display string."""
    if value is None:
        return None
    if isinstance(value, dict):
        # Curated references carry {"slug", "name"} or {"id", "name"} shapes.
        for preferred in ("name", "slug", "display"):
            text = value.get(preferred)
            if isinstance(text, str) and text:
                return text
        return None
    if isinstance(value, (list, tuple)):
        parts = [str(item) for item in value if item is not None]
        return ", ".join(parts) if parts else None
    if isinstance(value, bool):
        return "yes" if value else "no"
    text = str(value)
    return text or None


def _chat_change_facts(changes: Any, facts: list[tuple[str, str]], limit: int) -> None:
    """Append ``from → to`` change facts (the point of an update notification)."""
    if not isinstance(changes, dict):
        return
    for key, change in changes.items():
        if not isinstance(key, str) or not isinstance(change, dict):
            continue
        old = _chat_value(change.get("from"))
        new = _chat_value(change.get("to"))
        if old is not None and new is not None and old != new:
            facts.append((_chat_label(key), f"{old} → {new}"))
        elif new is not None:
            facts.append((_chat_label(key), new))
        if len(facts) >= limit:
            return


def _chat_object_facts(obj: Any, facts: list[tuple[str, str]], limit: int) -> None:
    """Append object field facts in stored (JSONB key) order."""
    if not isinstance(obj, dict):
        return
    for key, value in obj.items():
        if not isinstance(key, str) or key in _ESSENTIAL_FIELDS:
            continue
        text = _chat_value(value)
        if text:
            facts.append((_chat_label(key), text))
        if len(facts) >= limit:
            return


def chat_facts_from_snapshot(snapshot: Any, *, limit: int = CHAT_FACTS_LIMIT) -> list[tuple[str, str]]:
    """Flatten a stored (already sanitized) snapshot into chat card facts.

    Changes render first, followed by the object fields in stored order.
    Note the stored order is the JSONB key order, not the projector order;
    the chat builders cap the fact count as a second line of defence. The
    object identity (``id``/``display``) is skipped — the card title and
    summary already name the object.
    """
    if not isinstance(snapshot, dict):
        return []
    facts: list[tuple[str, str]] = []
    _chat_change_facts(snapshot.get("changes"), facts, limit)
    _chat_object_facts(snapshot.get("object"), facts, limit)
    return facts[:limit]


def chat_deep_link_from_snapshot(snapshot: Any) -> str | None:
    """Return the snapshot's object deep link when it is an http(s) URL."""
    if not isinstance(snapshot, dict):
        return None
    return validate_deep_link(snapshot.get("object_url"))

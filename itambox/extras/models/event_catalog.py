"""Closed field catalog and validation for structured EventRule conditions.

The catalog is the single authority for which model fields may be inspected by
an EventRule condition. It is deny-by-default: a field not declared here (or
the generic tenant anchor for tenant-scoped models) is rejected at write time
and fails closed at evaluation time. Extractors return compact JSON-safe
values; relation fields carry the relation's id and slug so either identifier
works as a predicate value.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from django.apps import apps
from django.core.exceptions import ObjectDoesNotExist

CONDITION_VERSION = 1
MAX_PREDICATES = 10
MAX_STRING_LENGTH = 200
MAX_LIST_ITEMS = 50
MATCH_MODES = frozenset({"all", "any"})
VALUE_OPERATORS = frozenset({"eq", "neq", "in", "not_in", "exists", "contains"})
TRANSITION_OPERATORS = frozenset({"changed", "changed_to", "changed_from"})
ALL_OPERATORS = VALUE_OPERATORS | TRANSITION_OPERATORS
TRANSITION_EVENTS = frozenset({"update", "checkin"})
# Only AssetAssignment emits a checkin event; every other model can carry
# transition records exclusively on update events.
MODEL_TRANSITION_EVENTS: dict[str, frozenset[str]] = {
    "assets.assetassignment": frozenset({"update", "checkin"}),
}
DEFAULT_TRANSITION_EVENTS = frozenset({"update"})

FIELD_KINDS = frozenset({"slug", "slug_or_id", "bool", "tags"})
_KIND_OPERATORS = {
    "slug": frozenset({"eq", "neq", "in", "not_in", "exists", "contains", "changed", "changed_to", "changed_from"}),
    "slug_or_id": frozenset(
        {"eq", "neq", "in", "not_in", "exists", "contains", "changed", "changed_to", "changed_from"}
    ),
    "bool": frozenset({"eq", "neq", "in", "not_in", "exists", "changed", "changed_to", "changed_from"}),
    "tags": frozenset({"contains", "exists"}),
}
_BOOL_VALUE_OPERATORS = frozenset({"exists", "changed"})
_LIST_VALUE_OPERATORS = frozenset({"in", "not_in"})

LEGACY_WITHDRAWN_ERROR = (
    "Event rule conditions use the withdrawn legacy format. "
    "Migrate them to a version 1 condition document or clear them."
)
TENANT_BOUNDARY_ERROR = (
    "A tenant-scoped rule cannot use a tenant predicate targeting another tenant (cross-tenant tenant predicate)."
)


@dataclass(frozen=True)
class FieldSpec:
    kind: str
    extractor: Callable[[Any], Any]


def _safe_get(obj: Any, attr: str) -> Any:
    if obj is None:
        return None
    try:
        return getattr(obj, attr)
    except (AttributeError, ObjectDoesNotExist):
        return None


def _relation_ref(obj: Any) -> Any:
    if obj is None:
        return None
    pk = _safe_get(obj, "pk")
    slug = _safe_get(obj, "slug")
    ref: dict[str, Any] = {}
    if pk is not None:
        ref["id"] = pk
    if slug not in (None, ""):
        ref["slug"] = str(slug)
    return ref or None


def _relation_fk(instance: Any, *path: str) -> Any:
    value: Any = instance
    for part in path:
        value = _safe_get(value, part)
        if value is None:
            return None
    return _relation_ref(value)


def _status_slug(instance: Any) -> Any:
    status = _safe_get(instance, "status")
    if status is None:
        return None
    slug = _safe_get(status, "slug")
    return str(slug) if slug is not None else None


def _status_type(instance: Any) -> Any:
    status = _safe_get(instance, "status")
    value = _safe_get(status, "type")
    return str(value) if value is not None else None


def _assigned_to_present(instance: Any) -> bool:
    return bool(_safe_get(instance, "has_active_assignment"))


def _tag_slugs(instance: Any) -> list[str]:
    tags = _safe_get(instance, "tags")
    if tags is None:
        return []
    try:
        return sorted(str(slug) for slug in tags.values_list("slug", flat=True))
    except (AttributeError, ValueError, ObjectDoesNotExist):
        return []


def _acceptance_status(instance: Any) -> Any:
    value = _safe_get(instance, "acceptance_status")
    if value is None:
        value = _safe_get(instance, "status")
    return str(value) if value is not None else None


def _resolve_tenant_id(instance: Any) -> int | None:
    tenant_id = _safe_get(instance, "tenant_id")
    if tenant_id is not None:
        return tenant_id
    lookup = _safe_get(type(instance), "tenant_lookup") or _safe_get(type(instance), "changelog_tenant_lookup")
    if lookup:
        value: Any = instance
        for part in str(lookup).split("__"):
            value = _safe_get(value, part)
            if value is None:
                return None
        return _safe_get(value, "pk")
    tenant = _safe_get(instance, "tenant")
    return _safe_get(tenant, "pk")


def _tenant_ref(instance: Any) -> Any:
    tenant = _safe_get(instance, "tenant")
    if tenant is not None:
        return _relation_ref(tenant)
    tenant_id = _resolve_tenant_id(instance)
    if tenant_id is None:
        return None
    ref: dict[str, Any] = {"id": tenant_id}
    try:
        tenant_model = apps.get_model("organization", "Tenant")
        slug = tenant_model._base_manager.filter(pk=tenant_id).values_list("slug", flat=True).first()
    except (
        Exception
    ):  # broad except: availability-tradeoff: optional tenant slug lookup only enriches the fact reference
        slug = None
    if slug:
        ref["slug"] = str(slug)
    return ref


def _slug_field(field_name: str) -> Callable[[Any], Any]:
    def extract(instance: Any) -> Any:
        value = _safe_get(instance, field_name)
        return str(value) if value is not None else None

    return extract


def _bool_field(field_name: str) -> Callable[[Any], Any]:
    def extract(instance: Any) -> Any:
        value = _safe_get(instance, field_name)
        return bool(value) if value is not None else None

    return extract


def _related_field(*path: str) -> Callable[[Any], Any]:
    def extract(instance: Any) -> Any:
        return _relation_fk(instance, *path)

    return extract


def _spec(kind: str, extractor: Callable[[Any], Any]) -> FieldSpec:
    return FieldSpec(kind=kind, extractor=extractor)


MODEL_FIELD_CATALOG: dict[str, dict[str, FieldSpec]] = {
    "assets.asset": {
        "status": _spec("slug", _status_slug),
        "status_type": _spec("slug", _status_type),
        "asset_type": _spec("slug_or_id", _related_field("asset_type")),
        "category": _spec("slug_or_id", _related_field("asset_type", "category")),
        "location": _spec("slug_or_id", _related_field("location")),
        "manufacturer": _spec("slug_or_id", _related_field("asset_type", "manufacturer")),
        "assigned_to_present": _spec("bool", _assigned_to_present),
        "tags": _spec("tags", _tag_slugs),
        "tenant": _spec("slug_or_id", _tenant_ref),
    },
    "assets.assetassignment": {
        "is_active": _spec("bool", _bool_field("is_active")),
        "asset_status": _spec("slug", _related_field("asset", "status")),
        "asset_type": _spec("slug_or_id", _related_field("asset", "asset_type")),
        "tenant": _spec("slug_or_id", _tenant_ref),
    },
    "assets.assetrequest": {
        "status": _spec("slug", _slug_field("status")),
        "priority": _spec("slug", _slug_field("priority")),
        "asset_type": _spec("slug_or_id", _related_field("asset_type")),
        "tenant": _spec("slug_or_id", _tenant_ref),
    },
    "assets.assetmaintenance": {
        "maintenance_type": _spec("slug", _slug_field("maintenance_type")),
        "status": _spec("slug", _slug_field("status")),
        "tenant": _spec("slug_or_id", _tenant_ref),
    },
    "assets.warranty": {
        "warranty_type": _spec("slug", _slug_field("warranty_type")),
        "tenant": _spec("slug_or_id", _tenant_ref),
    },
    "procurement.purchaseorder": {
        "status": _spec("slug", _slug_field("status")),
        "supplier": _spec("slug_or_id", _related_field("supplier")),
        "tenant": _spec("slug_or_id", _tenant_ref),
    },
    "procurement.contract": {
        "status": _spec("slug", _slug_field("status")),
        "contract_type": _spec("slug", _slug_field("contract_type")),
        "auto_renew": _spec("bool", _bool_field("auto_renew")),
        "tenant": _spec("slug_or_id", _tenant_ref),
    },
    "licenses.license": {
        "license_type": _spec("slug", _slug_field("license_type")),
        "tenant": _spec("slug_or_id", _tenant_ref),
    },
    "subscriptions.subscription": {
        "status": _spec("slug", _slug_field("status")),
        "billing_cycle": _spec("slug", _slug_field("billing_cycle")),
        "tenant": _spec("slug_or_id", _tenant_ref),
    },
    "inventory.accessory": {
        "category": _spec("slug_or_id", _related_field("category")),
        "manufacturer": _spec("slug_or_id", _related_field("manufacturer")),
        "tenant": _spec("slug_or_id", _tenant_ref),
    },
    "inventory.consumable": {
        "category": _spec("slug_or_id", _related_field("category")),
        "manufacturer": _spec("slug_or_id", _related_field("manufacturer")),
        "tenant": _spec("slug_or_id", _tenant_ref),
    },
    "inventory.component": {
        "category": _spec("slug_or_id", _related_field("category")),
        "manufacturer": _spec("slug_or_id", _related_field("manufacturer")),
        "tenant": _spec("slug_or_id", _tenant_ref),
    },
    "compliance.custodyreceipt": {
        "status": _spec("slug", _acceptance_status),
        "tenant": _spec("slug_or_id", _tenant_ref),
    },
}


def _model_is_tenant_anchored(model_class: Any) -> bool:
    if model_class is None:
        return False
    field_names = {field.name for field in model_class._meta.get_fields()}
    if "tenant" in field_names:
        return True
    return bool(getattr(model_class, "tenant_lookup", None) or getattr(model_class, "changelog_tenant_lookup", None))


def resolve_model_class(model: Any) -> Any:
    """Return a Django model class from a model class, ContentType, or label."""
    if model is None:
        return None
    if isinstance(model, str):
        try:
            return apps.get_model(model)
        except (LookupError, ValueError):
            return None
    if hasattr(model, "model_class"):
        try:
            return model.model_class()
        except (AttributeError, LookupError, ValueError):
            return None
    if isinstance(model, type):
        return model
    return None


def model_label_for(model: Any) -> str | None:
    model_class = resolve_model_class(model)
    if model_class is not None:
        return f"{model_class._meta.app_label}.{model_class._meta.model_name}"
    if isinstance(model, str):
        return model.lower()
    if model is not None and hasattr(model, "app_label") and hasattr(model, "model"):
        return f"{model.app_label}.{model.model}"
    return None


def transition_events_for(model: Any) -> frozenset[str]:
    """Return the events that can carry transition records for ``model``."""
    label = model_label_for(model) if model is not None else None
    return MODEL_TRANSITION_EVENTS.get(label, DEFAULT_TRANSITION_EVENTS)


def field_specs(model: Any) -> dict[str, FieldSpec]:
    """Return the closed field catalog for ``model`` (class, ContentType, or label)."""
    model_class = resolve_model_class(model)
    label = model_label_for(model)
    if label in MODEL_FIELD_CATALOG:
        return MODEL_FIELD_CATALOG[label]
    if model_class is not None and _model_is_tenant_anchored(model_class):
        return {"tenant": _spec("slug_or_id", _tenant_ref)}
    return {}


def _union_field_specs() -> dict[str, FieldSpec]:
    merged: dict[str, FieldSpec] = {}
    for specs in MODEL_FIELD_CATALOG.values():
        for name, spec in specs.items():
            merged.setdefault(name, spec)
    return merged


def _validation_catalog(model: Any) -> tuple[str | None, dict[str, FieldSpec]]:
    if model is None:
        # Callers without model context (unit-level evaluation) still enforce
        # the closed union of catalog fields; unknown names remain rejected.
        return None, _union_field_specs()
    return model_label_for(model), field_specs(model)


def allowed_fields(model: Any) -> tuple[str, ...]:
    return tuple(field_specs(model))


def extract_predicate_values(instance: Any) -> dict[str, Any]:
    """Extract compact allowlisted predicate values from ``instance``."""
    label = f"{type(instance)._meta.app_label}.{type(instance)._meta.model_name}"
    return {name: spec.extractor(instance) for name, spec in field_specs(label).items()}


def is_versioned_conditions(conditions: Any) -> bool:
    return (
        isinstance(conditions, dict)
        and type(conditions.get("version")) is int
        and conditions.get("version") == CONDITION_VERSION
    )


def is_empty_conditions(conditions: Any) -> bool:
    """Whether conditions are unconditional (including historical empty rules)."""
    if conditions is None or conditions == {}:
        return True
    if not isinstance(conditions, dict):
        return False
    if "version" in conditions:
        return False
    # Historical empty forms are unconditional; preserve their 1.x behaviour.
    if "rules" in conditions and isinstance(conditions.get("rules"), list) and not conditions["rules"]:
        return set(conditions) <= {"rules", "type"}
    return False


def has_authored_conditions(conditions: Any) -> bool:
    """True for legacy/withdrawn conditions that must fail closed."""
    if is_empty_conditions(conditions):
        return False
    return not is_versioned_conditions(conditions)


def needs_fact_capture(conditions: Any) -> bool:
    """Whether an active version 1 condition document needs event facts."""
    return is_versioned_conditions(conditions) and not is_empty_conditions(conditions)


def _is_scalar(value: Any) -> bool:
    if value is None:
        return True
    if type(value) is bool:
        return True
    if type(value) is int:
        return True
    if type(value) is str:
        return len(value) <= MAX_STRING_LENGTH
    return False


def _scalar_matches_kind(kind: str, value: Any) -> bool:
    if kind == "bool":
        return type(value) is bool
    if value is None:
        return True
    if kind == "slug":
        return type(value) is str and len(value) <= MAX_STRING_LENGTH
    if kind == "slug_or_id":
        if type(value) is str:
            return len(value) <= MAX_STRING_LENGTH
        return type(value) is int
    return False


def _validate_list_value(field_name: str, spec: FieldSpec, op: str, value: Any, path: str) -> list[str]:
    if not isinstance(value, list):
        return [f"{path}: operator '{op}' requires a flat list of values."]
    errors: list[str] = []
    if len(value) > MAX_LIST_ITEMS:
        errors.append(f"{path}: value list must not contain more than {MAX_LIST_ITEMS} items.")
    for index, item in enumerate(value):
        if not _is_scalar(item):
            errors.append(f"{path}: value[{index}] must be a bounded string, integer, boolean, or null.")
        elif not _scalar_matches_kind(spec.kind, item):
            errors.append(f"{path}: value[{index}] is not a valid value for field '{field_name}'.")
    return errors


def _validate_value(field_name: str, spec: FieldSpec, op: str, value: Any, path: str) -> list[str]:
    if op in _BOOL_VALUE_OPERATORS:
        if type(value) is not bool:
            return [f"{path}: operator '{op}' requires a boolean value."]
        return []
    if op in _LIST_VALUE_OPERATORS:
        return _validate_list_value(field_name, spec, op, value, path)
    if op == "contains":
        if type(value) is not str or len(value) > MAX_STRING_LENGTH:
            return [f"{path}: operator 'contains' requires a string of at most {MAX_STRING_LENGTH} characters."]
        return []
    if not _is_scalar(value):
        return [f"{path}: value must be a bounded string, integer, boolean, or null."]
    if not _scalar_matches_kind(spec.kind, value):
        return [f"{path}: value is not valid for field '{field_name}' (expected {spec.kind})."]
    return []


def _validate_predicate(
    predicate: Any,
    index: int,
    specs: dict[str, FieldSpec],
    model_label: str | None,
) -> tuple[list[str], dict[str, Any] | None]:
    path = f"predicates[{index}]"
    if not isinstance(predicate, dict):
        return [f"{path}: predicate must be a JSON object."], None
    unknown = set(predicate) - {"field", "op", "value"}
    if unknown:
        return [f"{path}: unknown predicate member(s): {', '.join(sorted(unknown))}."], None
    missing = [key for key in ("field", "op", "value") if key not in predicate]
    if missing:
        return [f"{path}: missing required member(s): {', '.join(missing)}."], None
    field_name = predicate.get("field")
    op = predicate.get("op")
    value = predicate.get("value")
    if type(field_name) is not str:
        return [f"{path}: field must be a string."], None
    if not isinstance(specs, dict) or field_name not in specs:
        return [f"{path}: field '{field_name}' is not allowed for model '{model_label}'."], None
    spec = specs[field_name]
    if type(op) is not str or op not in ALL_OPERATORS:
        return [f"{path}: operator '{op}' is not supported."], None
    if field_name == "tenant" and op == "contains":
        return [f"{path}: operator 'contains' is not supported for field 'tenant'."], None
    if op not in _KIND_OPERATORS.get(spec.kind, frozenset()):
        return [f"{path}: operator '{op}' is not supported for field '{field_name}'."], None
    errors = _validate_value(field_name, spec, op, value, path)
    return errors, predicate


def tenant_target_is_allowed(predicate: dict[str, Any], tenant_id: int, tenant_slug: str | None) -> bool:
    if predicate.get("field") != "tenant":
        return True
    op = predicate.get("op")
    if op in _BOOL_VALUE_OPERATORS:
        return True
    value = predicate.get("value")
    allowed = {tenant_id, str(tenant_id)}
    if tenant_slug:
        allowed.add(str(tenant_slug))
    values = value if op in _LIST_VALUE_OPERATORS and isinstance(value, list) else [value]
    for item in values:
        if item is None or type(item) is bool:
            return False
        if type(item) is int:
            if item not in allowed and str(item) not in allowed:
                return False
        elif type(item) is str:
            if item not in allowed:
                return False
        else:
            return False
    return True


def _validate_document_members(conditions: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if not is_versioned_conditions(conditions):
        errors.append("version: conditions must declare the integer version 1.")
    unknown = set(conditions) - {"version", "match", "predicates"}
    if unknown:
        errors.append(f"unknown condition member(s): {', '.join(sorted(unknown))}.")
    if "match" not in conditions:
        errors.append("match: required member 'match' is missing.")
    else:
        match = conditions.get("match")
        if type(match) is not str or match not in MATCH_MODES:
            errors.append("match: match must be 'all' or 'any'.")
    return errors


def _validate_predicate_list(
    predicates: Any,
    model: Any,
    tenant_id: int | None,
    tenant_slug: str | None,
) -> list[str]:
    if not isinstance(predicates, list):
        return ["predicates: predicates must be a list of 1 to 10 predicate objects."]
    if not 1 <= len(predicates) <= MAX_PREDICATES:
        return [f"predicates: conditions require between 1 and {MAX_PREDICATES} predicates."]
    model_label, specs = _validation_catalog(model)
    errors: list[str] = []
    for index, predicate in enumerate(predicates):
        predicate_errors, parsed = _validate_predicate(predicate, index, specs, model_label)
        errors.extend(predicate_errors)
        if parsed is not None and tenant_id is not None:
            if not tenant_target_is_allowed(parsed, tenant_id, tenant_slug):
                errors.append(f"predicates[{index}]: {TENANT_BOUNDARY_ERROR}")
    return errors


def validate_version1_conditions(
    conditions: Any,
    model: Any = None,
    *,
    tenant_id: int | None = None,
    tenant_slug: str | None = None,
) -> list[str]:
    """Validate a version 1 condition document; return a list of error strings."""
    if not isinstance(conditions, dict):
        return ["conditions must be a JSON object."]
    errors = _validate_document_members(conditions)
    return errors + _validate_predicate_list(conditions.get("predicates"), model, tenant_id, tenant_slug)


def _transition_event_errors(conditions: Any, events: Any, model: Any = None) -> list[str]:
    if not isinstance(events, (list, tuple, set, frozenset)):
        return []
    subscribed = {event for event in events if type(event) is str}
    transition_events = transition_events_for(model)
    if subscribed & transition_events:
        return []
    predicates = conditions.get("predicates") if isinstance(conditions, dict) else None
    if not isinstance(predicates, list):
        return []
    joined = "/".join(sorted(transition_events))
    errors: list[str] = []
    for index, predicate in enumerate(predicates):
        if isinstance(predicate, dict) and predicate.get("op") in TRANSITION_OPERATORS:
            errors.append(
                f"predicates[{index}]: transition operator '{predicate.get('op')}' requires at least one "
                f"subscribed '{joined}' event."
            )
    return errors


def validate_rule_conditions(
    conditions: Any,
    model: Any = None,
    *,
    events: Any = None,
    tenant_id: int | None = None,
    tenant_slug: str | None = None,
    existing_conditions: Any = None,
    has_existing: bool = False,
) -> list[str]:
    """Write-time validation used by model, form, and API serializer."""
    if is_empty_conditions(conditions):
        return []
    if not is_versioned_conditions(conditions):
        if has_existing and conditions == existing_conditions:
            return []
        return [LEGACY_WITHDRAWN_ERROR]
    errors = validate_version1_conditions(conditions, model, tenant_id=tenant_id, tenant_slug=tenant_slug)
    errors.extend(_transition_event_errors(conditions, events, model))
    return errors


def version1_document_is_valid(conditions: Any, model: Any = None) -> bool:
    return is_versioned_conditions(conditions) and not validate_version1_conditions(conditions, model)


def _fact_candidates(value: Any) -> list[Any]:
    if isinstance(value, dict) and ("id" in value or "slug" in value):
        return [value.get("slug"), value.get("id")]
    return [value]


def _strict_equal(left: Any, right: Any) -> bool:
    if type(left) is bool or type(right) is bool:
        return type(left) is type(right) and left == right
    if type(left) is not type(right):
        return False
    return left == right


def fact_equals(fact_value: Any, expected: Any) -> bool:
    """Compare a recorded fact value with one configured predicate value."""
    if isinstance(fact_value, list):
        return False if expected is None else any(_strict_equal(item, expected) for item in fact_value)
    if expected is None:
        return fact_value is None
    return any(_strict_equal(candidate, expected) for candidate in _fact_candidates(fact_value))


def _fact_is_empty(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value == ""
    if isinstance(value, (list, tuple, dict)):
        return len(value) == 0
    return False


def _fact_text(value: Any) -> str:
    candidates = _fact_candidates(value)
    for candidate in candidates:
        if candidate is not None:
            return str(candidate)
    return ""


def _eval_value_predicate(predicate: dict[str, Any], values: dict[str, Any], specs: dict[str, FieldSpec]) -> bool:
    field_name = predicate["field"]
    if field_name not in values:
        return False
    fact = values[field_name]
    op = predicate["op"]
    expected = predicate.get("value")
    spec = specs.get(field_name)
    if op == "exists":
        return (not _fact_is_empty(fact)) is expected
    if op == "eq":
        return fact_equals(fact, expected)
    if op == "neq":
        return not fact_equals(fact, expected)
    if op == "in":
        return any(fact_equals(fact, item) for item in expected)
    if op == "not_in":
        return not any(fact_equals(fact, item) for item in expected)
    if op == "contains":
        needle = str(expected).casefold()
        if spec is not None and spec.kind == "tags":
            return any(str(item).casefold() == needle for item in (fact or []))
        return needle in _fact_text(fact).casefold()
    return False


def _eval_transition_predicate(predicate: dict[str, Any], values: dict[str, Any], changes: dict[str, Any]) -> bool:
    field_name = predicate["field"]
    change = changes.get(field_name)
    if not isinstance(change, dict) or "from" not in change or "to" not in change:
        return False
    old, new = change["from"], change["to"]
    op = predicate["op"]
    expected = predicate.get("value")
    if op == "changed":
        return (not _strict_equal(old, new)) is expected
    if op == "changed_to":
        return fact_equals(new, expected) and not fact_equals(old, expected)
    if op == "changed_from":
        return fact_equals(old, expected) and not fact_equals(new, expected)
    return False


def evaluate_document(
    conditions: dict[str, Any],
    facts: Any,
    *,
    model: Any = None,
    tenant_id: int | None = None,
    tenant_slug: str | None = None,
) -> bool:
    """Pure in-memory evaluation of a version 1 document over recorded facts."""
    if validate_version1_conditions(conditions, model, tenant_id=tenant_id, tenant_slug=tenant_slug):
        return False
    if not isinstance(facts, dict):
        return False
    values = facts.get("values")
    changes = facts.get("changes")
    if not isinstance(values, dict):
        return False
    if not isinstance(changes, dict):
        changes = {}
    _label, specs = _validation_catalog(model)
    results: list[bool] = []
    for predicate in conditions.get("predicates", []):
        op = predicate["op"]
        if op in TRANSITION_OPERATORS:
            results.append(_eval_transition_predicate(predicate, values, changes))
        else:
            results.append(_eval_value_predicate(predicate, values, specs))
    if conditions.get("match") == "any":
        return any(results)
    return all(results)


# Intuitive aliases for callers and service-layer consumers.
EVENT_RULE_FIELD_CATALOG = MODEL_FIELD_CATALOG
allowed_fields_for_model = allowed_fields
extract_values = extract_predicate_values
validate_conditions = validate_rule_conditions

from contextlib import contextmanager

from django.core.exceptions import FieldDoesNotExist
from django.db.models import Q

from core.context import override_current_tenant_scope
from core.managers import Scope
from core.tenant_access import accessible_tenant_ids, active_membership
from organization.models import Tenant

_TARGET_SCOPE_ATTR = "_dashboard_target_scope"
_MISSING = object()


def dashboard_target_tenants(user):
    """Return every live tenant the user may target from a dashboard."""
    if user is None or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        return Tenant._base_manager.none()
    if getattr(user, "is_superuser", False):
        return Tenant._base_manager.filter(deleted_at__isnull=True).order_by("name", "pk")
    return Tenant._base_manager.filter(
        pk__in=accessible_tenant_ids(user),
        deleted_at__isnull=True,
    ).order_by("name", "pk")


def _coerce_target_tenant_id(raw_tenant_id):
    if raw_tenant_id is None or raw_tenant_id == "" or isinstance(raw_tenant_id, bool):
        return None
    if isinstance(raw_tenant_id, int):
        return raw_tenant_id
    if isinstance(raw_tenant_id, str) and raw_tenant_id.isdecimal():
        return int(raw_tenant_id)
    return None


def resolve_dashboard_target_tenant(user, raw_tenant_id):
    """Return one authorized live target, or ``None`` without disclosing it."""
    tenant_id = _coerce_target_tenant_id(raw_tenant_id)
    if tenant_id is None:
        return None
    return dashboard_target_tenants(user).filter(pk=tenant_id).first()


def _target_tenant_value(config):
    if not isinstance(config, dict):
        return False, None
    nested_config = config.get("config")
    if isinstance(nested_config, dict) and "tenant_id" in nested_config:
        raw_tenant_id = nested_config["tenant_id"]
    elif "tenant_id" in config:
        raw_tenant_id = config["tenant_id"]
    else:
        return False, None
    return raw_tenant_id not in (None, ""), raw_tenant_id


def _resolve_target_tenant(config, user=None):
    """Resolve a configured target using the canonical dashboard access policy."""
    requested, raw_tenant_id = _target_tenant_value(config)
    if not requested:
        return None
    return resolve_dashboard_target_tenant(user, raw_tenant_id)


def _request_target_scope(request, config):
    requested, raw_tenant_id = _target_tenant_value(config)
    if not requested:
        return False, None
    marker = getattr(request, _TARGET_SCOPE_ATTR, _MISSING)
    if marker is not _MISSING:
        return True, marker[0]
    return True, resolve_dashboard_target_tenant(getattr(request, "user", None), raw_tenant_id)


@contextmanager
def _dashboard_render_scope(request, target):
    """Overlay target tenant state for one widget render and restore it exactly."""
    attr_names = ("active_tenant", "active_tenant_group", "active_membership", "active_all_accessible")
    previous_attrs = {
        name: (True, getattr(request, name)) if hasattr(request, name) else (False, None) for name in attr_names
    }
    previous_marker = (
        (True, getattr(request, _TARGET_SCOPE_ATTR)) if hasattr(request, _TARGET_SCOPE_ATTR) else (False, None)
    )
    membership = active_membership(request.user, target.pk)
    with override_current_tenant_scope(target, membership):
        try:
            request.active_tenant = target
            request.active_tenant_group = None
            request.active_membership = membership
            request.active_all_accessible = False
            setattr(request, _TARGET_SCOPE_ATTR, (target, membership))
            yield
        finally:
            if previous_marker[0]:
                setattr(request, _TARGET_SCOPE_ATTR, previous_marker[1])
            else:
                delattr(request, _TARGET_SCOPE_ATTR)
            for name, (present, value) in previous_attrs.items():
                if present:
                    setattr(request, name, value)
                else:
                    delattr(request, name)


def _scoped_all(model_class):
    """Return ``objects.all()``, bound to the explicit ``Scope`` for explicit-scope managers."""
    qs = model_class.objects.all()
    if hasattr(qs, "for_scope"):
        return qs.for_scope(Scope.current())
    return qs


def get_scoped_queryset(model_class, request, config=None):
    """Return rows under the request scope and an authorized explicit target."""
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        return model_class.objects.none()

    requested, target = _request_target_scope(request, config)
    if not requested:
        return _scoped_all(model_class)
    if target is None:
        return model_class.objects.none()

    marker = getattr(request, _TARGET_SCOPE_ATTR, _MISSING)
    if marker is not _MISSING and marker[0] is target:
        qs = _scoped_all(model_class)
        return _narrow_queryset_to_tenant(qs, model_class, target.pk)

    with override_current_tenant_scope(target, active_membership(user, target.pk)):
        qs = _scoped_all(model_class)
        return _narrow_queryset_to_tenant(qs, model_class, target.pk)


def _narrow_queryset_to_tenant(qs, model_class, tenant_id):
    """Intersect a canonical queryset with one authorized tenant."""
    try:
        model_class._meta.get_field("tenant")
    except FieldDoesNotExist:
        tenant_lookup = getattr(model_class, "tenant_lookup", None)
        if tenant_lookup:
            return qs.filter(**{f"{tenant_lookup}_id": tenant_id})
        return qs
    return qs.filter(tenant_id=tenant_id)


def internal_change_noise_q():
    """Return the condition selecting change-log rows the dashboard can hide.

    The changelog widget records the objects that were changed, so the entries
    that drown human activity are background-job bookkeeping (``core.job``),
    changes with no acting user (system-generated: alert engine, expiry sweeps),
    and the legacy ``extras.event`` exclusion kept for compatibility.

    Returning one composable ``Q`` keeps the widget's optional action and
    object-type filters composing with the exclusion instead of replacing it.
    """
    return (
        Q(changed_object_type__app_label="extras", changed_object_type__model="event")
        | Q(changed_object_type__app_label="core", changed_object_type__model="job")
        | Q(user__isnull=True)
    )

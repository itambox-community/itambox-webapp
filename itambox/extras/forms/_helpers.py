from django import forms
from django.contrib.contenttypes.models import ContentType
from django.utils.translation import gettext_lazy as _

from core.data_transfer import policy_for
from core.managers import get_current_tenant
from core.models import ChangeLoggingMixin
from extras.signals import _SIGNAL_SKIP_MODELS
from itambox.labels import label_registry


def logged_content_types():
    """ContentTypes whose model actually emits Events (ChangeLoggingMixin, not skipped).

    An EventRule pointed at any other model would never fire — constraining the dropdown
    to these keeps users out of that silent dead-end.
    """

    ids = []
    for ct in ContentType.objects.all():
        model = ct.model_class()
        if model is None:
            continue
        if issubclass(model, ChangeLoggingMixin) and model.__name__ not in _SIGNAL_SKIP_MODELS:
            ids.append(ct.id)
    return ContentType.objects.filter(id__in=ids).order_by("app_label", "model")


def exportable_content_types():
    """ContentTypes whose model is declared exportable (``core.data_transfer``).

    An ExportTemplate pointed at a generated-log / UI-only model could never be
    reached from a list view's export menu, so constraining the dropdown to real
    domain models keeps authors out of that dead-end — and keeps the picker free
    of the hundreds of internal ContentTypes (sessions, permissions, tokens, …)
    that a bare ``content_type`` field would otherwise list.
    """
    ids = []
    for ct in ContentType.objects.all():
        model = ct.model_class()
        if model is None:
            continue
        if policy_for(model).export:
            ids.append(ct.id)
    return ContentType.objects.filter(id__in=ids).order_by("app_label", "model")


def labelled_content_types():
    """ContentTypes of the models that carry a label (``itambox.labels``)."""
    ids = [ContentType.objects.get_for_model(model).pk for model in label_registry.models()]
    return ContentType.objects.filter(id__in=ids).order_by("app_label", "model")


def _resolve_nonadmin_write_tenant(form, user):
    """Tenant to bind for a non-admin write to a tenant-scoped Extras record.

    Canonical write scopes are single tenant, tenant group, and All accessible
    tenants; AssetHolder is a domain profile, never an authorization source, so
    it is never consulted here (issue #134). Behaviour:

    * Admins (superuser / staff) choose the tenant explicitly through the
      exposed field — including a deliberate global ``tenant=None`` — so this
      never overrides them (returns ``None``).
    * Editing an existing record retains its current tenant: a non-admin has no
      tenant field to retarget it with (returns ``None``).
    * Creating requires one explicit live tenant — the active single-tenant
      scope. A multi-tenant scope (tenant group / All accessible) has no
      unambiguous tenant, so it fails validation instead of silently picking the
      first (or any) AssetHolder/membership tenant.

    Returns the tenant to assign on a non-admin create, or ``None`` to leave the
    instance's tenant untouched. Raises ``ValidationError`` when a non-admin
    create has no single active tenant.
    """
    if user is None or user.is_superuser or getattr(user, "is_staff", False):
        return None
    if form.instance.pk:
        return None
    tenant = get_current_tenant()
    if tenant is None:
        raise forms.ValidationError(
            _(
                "This record must belong to one tenant. Switch to a specific tenant before saving because the "
                "active scope contains multiple tenants."
            )
        )
    return tenant

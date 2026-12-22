"""Share a stock pool with another tenant (TenantResourceGrant, ADR-0001 4b).

The pool (and therefore the owning tenant) is bound by the view from the URL
— the form only chooses WHO receives access, at what level, and why.
"""

from crispy_forms.helper import FormHelper
from crispy_forms.layout import Layout
from django import forms
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from core.forms import TenantScopedFormMixin
from core.managers import Scope
from organization.access import (
    accessible_tenant_ids,
    get_ancestor_tenant_group_ids,
)
from organization.models import Tenant, TenantGroup, TenantResourceGrant


class TenantResourceGrantForm(TenantScopedFormMixin, forms.ModelForm):
    # Candidate grantees are other tenants, taken from the unscoped base manager.
    tenant_scoped_choice_exclusions = ("grantee_tenant",)

    class Meta:
        model = TenantResourceGrant
        fields = ["grantee_tenant", "grantee_tenant_group", "access_level", "reason", "valid_until"]
        widgets = {
            "reason": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, owner_tenant=None, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["grantee_tenant"].required = False
        self.fields["grantee_tenant_group"].required = False

        if owner_tenant is not None:
            # Candidate grantees: tenants the owner manages, tenants sharing
            # the owner's group tree, and tenants the acting user can access —
            # never the owner itself. _base_manager: the candidates are by
            # definition OTHER tenants, which the scoped manager (and the
            # ModelChoiceField monkey-patch) would hide.
            # unscoped-objects: candidate grantees are other tenants managed by owner_tenant
            candidate_ids = set(
                Tenant.objects.filter(
                    managed_by=owner_tenant,
                    deleted_at__isnull=True,
                ).values_list("pk", flat=True)
            )
            if user is not None:
                candidate_ids |= accessible_tenant_ids(user)
            if owner_tenant.group_id:
                root_ids = get_ancestor_tenant_group_ids(
                    owner_tenant.group_id,
                    live_only=True,
                )
                # unscoped-objects: candidate grantees include sibling/ancestor-group tenants in owner's group tree
                candidate_ids |= set(
                    Tenant.objects.filter(
                        group_id__in=root_ids,
                        deleted_at__isnull=True,
                    ).values_list("pk", flat=True)
                )
            candidate_ids.discard(owner_tenant.pk)
            # unscoped-objects: restricted to explicitly computed candidate_ids above
            self.fields["grantee_tenant"].queryset = Tenant.objects.filter(
                pk__in=candidate_ids,
                deleted_at__isnull=True,
            ).order_by("name")
        self.fields["grantee_tenant_group"].queryset = TenantGroup.objects.for_scope(Scope.current()).order_by("name")

        self.helper = FormHelper()
        self.helper.form_tag = False
        self.helper.layout = Layout(
            "grantee_tenant",
            "grantee_tenant_group",
            "access_level",
            "reason",
            "valid_until",
        )

    def clean(self):
        cleaned = super().clean()
        tenant = cleaned.get("grantee_tenant")
        group = cleaned.get("grantee_tenant_group")
        if bool(tenant) == bool(group):
            raise ValidationError(_("Select exactly one grantee: a tenant OR a tenant group."))
        valid_until = cleaned.get("valid_until")
        if valid_until is not None:
            if timezone.is_naive(valid_until) or valid_until <= timezone.now():
                self.add_error("valid_until", _("The deadline must be strictly in the future."))
        return cleaned

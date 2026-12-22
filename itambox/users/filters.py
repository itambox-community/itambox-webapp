import django_filters
from crispy_forms.helper import FormHelper
from crispy_forms.layout import HTML, Layout, Submit
from django import forms
from django.contrib.auth import get_user_model
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from core.context import get_current_user
from core.filters import scope_user_choice_filters
from core.forms.scoping import TenantScopedFilterSetMixin
from core.tenant_access import accessible_tenant_ids
from core.tenant_scope import get_ancestor_tenant_group_ids
from organization.models import Role, RoleGrantScope, Tenant

from .models import UserGroup

User = get_user_model()


class UserFilterSet(TenantScopedFilterSetMixin, django_filters.FilterSet):
    q = django_filters.CharFilter(
        method="search", label=_("Search"), widget=forms.TextInput(attrs={"placeholder": _("Search...")})
    )
    is_active = django_filters.BooleanFilter(
        widget=forms.Select(
            choices=(
                ("", _("All")),
                ("true", _("Active")),
                ("false", _("Inactive")),
            ),
            attrs={"class": "form-select"},
        )
    )
    is_staff = django_filters.BooleanFilter(
        widget=forms.Select(
            choices=(
                ("", _("All")),
                ("true", _("Staff")),
                ("false", _("Non-Staff")),
            ),
            attrs={"class": "form-select"},
        )
    )
    can_login = django_filters.BooleanFilter(
        widget=forms.Select(
            choices=(
                ("", _("All")),
                ("true", _("Can log in")),
                ("false", _("Cannot log in")),
            ),
            attrs={"class": "form-select"},
        )
    )

    class Meta:
        model = User
        fields = ["username", "email", "is_active", "is_staff", "can_login"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.form.helper = FormHelper()
        self.form.helper.form_method = "get"
        self.form.helper.form_tag = False
        self.form.helper.layout = Layout(
            "q",
            "is_active",
            "can_login",
            "is_staff",
            HTML('<div class="mt-3">'),
            Submit("submit", _("Apply Filter"), css_class="btn btn-primary"),
            HTML('<a href="{{ request.path }}" class="btn btn-secondary ms-2">%s</a>' % _("Clear Filters")),
            HTML("</div>"),
        )

    def search(self, queryset, name, value):
        if not value.strip():
            return queryset
        return queryset.filter(
            Q(username__icontains=value)
            | Q(first_name__icontains=value)
            | Q(last_name__icontains=value)
            | Q(email__icontains=value)
        ).distinct()


class UserGroupFilterSet(TenantScopedFilterSetMixin, django_filters.FilterSet):
    # Canonical joins flow through RoleGrant/RoleGrantScope and GroupMembership.
    q = django_filters.CharFilter(
        method="search", label=_("Search"), widget=forms.TextInput(attrs={"placeholder": _("Search...")})
    )
    # unscoped: UserGroupFilterSet.__init__ narrows roles to accessible_tenant_ids for non-superusers
    roles = django_filters.ModelMultipleChoiceFilter(
        field_name="role_grants__role",
        queryset=Role._base_manager.all(),
        label=_("Roles"),
        widget=forms.SelectMultiple(attrs={"class": "form-select"}),
    )
    # unscoped: UserGroupFilterSet.__init__ narrows grants_tenant to accessible_tenant_ids for non-superusers
    grants_tenant = django_filters.ModelChoiceFilter(
        method="filter_grants_tenant",
        queryset=Tenant._base_manager.filter(deleted_at__isnull=True),
        label=_("Grants access to tenant"),
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    members = django_filters.ModelChoiceFilter(
        field_name="group_memberships__membership__user",
        queryset=User.objects.all().order_by("username"),
        label=_("Member"),
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    is_active = django_filters.BooleanFilter(
        widget=forms.Select(
            choices=[("", _("Any")), ("true", _("Yes")), ("false", _("No"))],
            attrs={"class": "form-select"},
        ),
    )

    class Meta:
        model = UserGroup
        fields = ["roles", "grants_tenant", "members", "is_active"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        scope_user_choice_filters(self.filters)
        # Keep grants_tenant and roles complete for global superusers, but narrow
        # them to accessible tenants for non-superuser group admins so the filter
        # dropdowns never enumerate foreign tenants or roles.
        user = get_current_user()
        if user is not None and getattr(user, "is_authenticated", False) and not getattr(user, "is_superuser", False):
            accessible = accessible_tenant_ids(user)
            grants_qs = self.filters["grants_tenant"].extra["queryset"].filter(pk__in=accessible)
            self.filters["grants_tenant"].queryset = grants_qs
            self.filters["grants_tenant"].extra["queryset"] = grants_qs
            roles_qs = self.filters["roles"].extra["queryset"].filter(tenant_id__in=accessible)
            self.filters["roles"].queryset = roles_qs
            self.filters["roles"].extra["queryset"] = roles_qs
        self.form.helper = FormHelper()
        self.form.helper.form_method = "get"
        self.form.helper.form_tag = False
        self.form.helper.layout = Layout(
            "q",
            "roles",
            "grants_tenant",
            "members",
            "is_active",
            HTML('<div class="mt-3">'),
            Submit("submit", _("Apply Filter"), css_class="btn btn-primary"),
            HTML('<a href="{{ request.path }}" class="btn btn-secondary ms-2">%s</a>' % _("Clear Filters")),
            HTML("</div>"),
        )

    def search(self, queryset, name, value):
        if not value.strip():
            return queryset
        return queryset.filter(Q(name__icontains=value) | Q(description__icontains=value)).distinct()

    def filter_grants_tenant(self, queryset, name, tenant):
        coverage = Q(
            tenant=tenant,
            role_grants__scopes__scope_type=RoleGrantScope.SCOPE_OWN,
        ) | Q(
            role_grants__scopes__scope_type=RoleGrantScope.SCOPE_TENANT,
            role_grants__scopes__tenant=tenant,
        )
        if tenant.managed_by_id:
            coverage |= Q(
                tenant_id=tenant.managed_by_id,
                role_grants__scopes__scope_type=RoleGrantScope.SCOPE_ALL_MANAGED,
            )
            ancestor_ids = get_ancestor_tenant_group_ids(
                tenant.group_id,
                live_only=True,
            )
            if ancestor_ids:
                coverage |= Q(
                    tenant_id=tenant.managed_by_id,
                    role_grants__scopes__scope_type=RoleGrantScope.SCOPE_TENANT_GROUP,
                    role_grants__scopes__tenant_group_id__in=ancestor_ids,
                )
        return queryset.filter(coverage).distinct()

from django import forms
from django.template.loader import render_to_string
from django.utils.safestring import mark_safe
from django.utils.translation import gettext as _

from core.forms import TenantScopedFormMixin
from extras.dashboard.widgets.scoping import _dashboard_render_scope, _request_target_scope, dashboard_target_tenants


class WidgetConfigForm(TenantScopedFormMixin, forms.Form):
    pass


class DashboardWidget:
    widget_id = None  # Unique string ID (set in subclasses)
    title = ""  # Default display title
    description = ""  # Short description shown in add-widget modal
    template_name = None  # Template for widget body content
    icon = "view-grid-outline"  # MDI icon name (without 'mdi-' prefix) for the header chip
    admin_only = False  # Restricted to global administrators
    required_target_permissions = ()

    def __init__(self, config=None):
        self.config = config or {}

    class ConfigForm(WidgetConfigForm):
        pass

    def get_config_value(self, key, default=None):
        cfg = self.config.get("config", {}) if isinstance(self.config, dict) else {}
        return cfg.get(key, default)

    def get_config_form(self, data=None, request=None):
        cls = type(self).ConfigForm
        initial = self.config.get("config", {}) if isinstance(self.config, dict) else {}
        form = cls(data=data, initial=initial or {})

        # If request is provided and user is staff/superuser, dynamically inject a 'tenant_id' field
        if request and (request.user.is_superuser or (hasattr(request.user, "is_staff") and request.user.is_staff)):
            if self.widget_id != "tenant-spend":  # exclude tenant-spend widget which is global
                tenants = dashboard_target_tenants(request.user)
                choices = [("", _("All Tenants"))] + [(str(t.id), t.name) for t in tenants]
                form.fields["tenant_id"] = forms.ChoiceField(
                    label=_("Target Tenant Context"),
                    choices=choices,
                    required=False,
                    initial=initial.get("tenant_id", ""),
                    widget=forms.Select(attrs={"class": "form-select"}),
                    help_text=_("Scope this widget to a specific tenant."),
                )
        return form

    def has_permission(self, request):
        if self.admin_only:
            user = request.user
            return user.is_superuser or (hasattr(user, "is_staff") and user.is_staff)
        return True

    def get_required_target_permissions(self):
        return tuple(self.required_target_permissions)

    def has_target_permissions(self, request, target):
        return all(
            request.user.has_perm(permission, obj=target) for permission in self.get_required_target_permissions()
        )

    @property
    def display_title(self):
        return self.config.get("title") or self.title

    def get_template_name(self):
        return self.template_name

    def get_context(self, request):
        """Return a dict of context to render the widget template. Override in subclasses."""
        return {}

    def render(self, request):
        """Render the widget body HTML under any authorized explicit target."""
        if not self.has_permission(request):
            return mark_safe(
                f'<div class="text-danger text-center py-4">{_("Restricted to Global Administrators.")}</div>'
            )

        requested, target = _request_target_scope(request, self.config)
        if requested and target is None:
            return ""
        if requested and not self.has_target_permissions(request, target):
            return ""

        def render_body():
            ctx = self.get_context(request)
            ctx["widget"] = self
            return render_to_string(self.get_template_name(), ctx, request=request)

        if requested:
            with _dashboard_render_scope(request, target):
                return render_body()
        return render_body()

    def get_footer_links(self, request):
        """Return a list of dictionaries with 'url' and 'label' for card footer buttons."""
        return []

from django import forms
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy

from extras.dashboard.widgets.base import DashboardWidget, WidgetConfigForm
from extras.dashboard.widgets.scoping import get_scoped_queryset
from licenses.models import License


class LicenseWidget(DashboardWidget):
    widget_id = "license-utilization"
    required_target_permissions = ("licenses.view_license",)
    icon = "certificate-outline"
    title = _lazy("Software License Seats")
    description = _lazy("Top 5 licenses by seat utilization percentage")
    template_name = "extras/dashboard/widgets/licenses.html"

    class ConfigForm(WidgetConfigForm):
        limit = forms.IntegerField(
            label=_("Limit to Top N"),
            initial=5,
            widget=forms.NumberInput(attrs={"class": "form-control"}),
            required=False,
        )
        warning_threshold = forms.DecimalField(
            label=_("Warning Threshold (%)"),
            initial=85.0,
            widget=forms.NumberInput(attrs={"class": "form-control"}),
            required=False,
            help_text=_("Threshold percentage to flag high utilization."),
        )

    def get_context(self, request):
        stats = []
        licenses = get_scoped_queryset(License, request, config=self.config.get("config", {}))
        for lic in licenses.with_counts():
            total = lic.seats
            allocated = lic.assigned_count
            pct = round((allocated / total) * 100) if total > 0 else 0
            stats.append({"license": lic, "total": total, "allocated": allocated, "util_pct": pct})
        stats.sort(key=lambda x: x["util_pct"], reverse=True)

        limit = self.get_config_value("limit", 5)
        warning_threshold = float(self.get_config_value("warning_threshold", 85.0))

        return {
            "license_stats": stats[:limit],
            "warning_threshold": warning_threshold,
        }

    def get_footer_links(self, request):
        return [{"url": reverse("licenses:license_list"), "label": _("View All Licenses")}]

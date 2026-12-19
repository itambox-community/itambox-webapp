import json
from datetime import date, timedelta

from django import forms
from django.db.models import Count, Q
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy

from assets.models import Asset, AssetMaintenance, AssetType, StatusLabel
from extras.dashboard.widgets.base import DashboardWidget, WidgetConfigForm
from extras.dashboard.widgets.scoping import get_scoped_queryset


class StatusLabelsWidget(DashboardWidget):
    widget_id = "status-labels"
    required_target_permissions = ("assets.view_asset",)
    icon = "label-multiple-outline"
    title = _lazy("Asset Status Labels")
    description = _lazy("Donut chart showing asset distribution by status label")
    template_name = "extras/dashboard/widgets/status_labels.html"

    class ConfigForm(WidgetConfigForm):
        chart_type = forms.ChoiceField(
            label=_("Chart Type"),
            choices=[
                ("doughnut", _lazy("Doughnut")),
                ("pie", _lazy("Pie")),
                ("bar", _lazy("Bar")),
                ("list", _lazy("Simple List")),
            ],
            initial="doughnut",
            widget=forms.Select(attrs={"class": "form-select"}),
            required=False,
        )

    def get_context(self, request):
        # Count exactly the assets visible under the canonical scope (single
        # tenant / group / all-accessible / superuser-global), narrowed by any
        # per-widget or tenant-bound-dashboard target. StatusLabel is a global
        # catalogue table, so the scoping rides entirely on the Asset subquery
        # rather than a second, divergent active-tenant/AssetHolder resolution.
        scoped_assets = get_scoped_queryset(Asset, request, config=self.config.get("config", {}))
        statuses = StatusLabel.objects.annotate(
            asset_count=Count("assets", filter=Q(assets__in=scoped_assets))
        ).order_by("-asset_count")
        total_assets = scoped_assets.count()

        chart_data = []
        for status in statuses:
            if status.asset_count > 0:
                chart_data.append(
                    {
                        "name": status.name,
                        "count": status.asset_count,
                        "color": f"#{status.color}" if status.color else "#626976",
                    }
                )

        return {
            "total_assets": total_assets,
            "status_stats": statuses,
            "chart_type": self.get_config_value("chart_type", "doughnut"),
            "chart_data_json": json.dumps(chart_data),
        }

    def get_footer_links(self, request):
        return [{"url": reverse("assets:asset_list"), "label": _("View All Assets")}]


class MaintenanceWidget(DashboardWidget):
    widget_id = "active-maintenances"
    required_target_permissions = ("assets.view_assetmaintenance", "assets.view_asset")
    icon = "wrench-outline"
    title = _lazy("Active Repairs & Maintenances")
    description = _lazy("Ongoing repairs and maintenance tasks with associated costs")
    template_name = "extras/dashboard/widgets/maintenances.html"

    class ConfigForm(WidgetConfigForm):
        limit = forms.IntegerField(
            label=_("Limit to Top N"),
            initial=10,
            widget=forms.NumberInput(attrs={"class": "form-control"}),
            required=False,
        )
        highlight_overdue = forms.BooleanField(
            label=_("Highlight Long-Running Repairs"),
            initial=True,
            widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
            required=False,
            help_text=_("Flag repairs running longer than the threshold below."),
        )
        overdue_days = forms.IntegerField(
            label=_("Long-Running Threshold (days)"),
            initial=30,
            min_value=1,
            widget=forms.NumberInput(attrs={"class": "form-control"}),
            required=False,
        )

    def get_context(self, request):
        limit = self.get_config_value("limit", 10)
        highlight_overdue = self.get_config_value("highlight_overdue", True)
        overdue_days = int(self.get_config_value("overdue_days") or 30)
        today = date.today()

        maintenances = (
            get_scoped_queryset(AssetMaintenance, request, config=self.config.get("config", {}))
            .filter(completion_date__isnull=True)
            .select_related("asset")
            .order_by("-start_date")
        )

        items = list(maintenances[:limit])
        for maint in items:
            maint.days_running = (today - maint.start_date).days if maint.start_date else 0
            maint.is_overdue = highlight_overdue and maint.days_running > overdue_days

        return {
            "active_maintenances": items,
            "active_maintenance_count": maintenances.count(),
            "highlight_overdue": highlight_overdue,
            "overdue_days": overdue_days,
        }

    def get_footer_links(self, request):
        return [{"url": reverse("assets:assetmaintenance_list"), "label": _("View All Repairs")}]


class EOLAlertsWidget(DashboardWidget):
    widget_id = "eol-alerts"
    required_target_permissions = ("assets.view_asset", "assets.view_assettype")
    icon = "calendar-alert"
    title = _lazy("EOL Planning Alerts")
    description = _lazy("Hardware expiring within 90 days or already past EOL")
    template_name = "extras/dashboard/widgets/eol_alerts.html"

    class ConfigForm(WidgetConfigForm):
        days_horizon = forms.ChoiceField(
            label=_("Planning Horizon"),
            choices=[
                ("30", _lazy("30 Days")),
                ("90", _lazy("90 Days (Default)")),
                ("180", _lazy("180 Days")),
                ("365", _lazy("365 Days")),
            ],
            initial="90",
            widget=forms.Select(attrs={"class": "form-select"}),
            required=False,
        )

    def get_context(self, request):
        today = date.today()
        days_horizon = int(self.get_config_value("days_horizon", 90))
        alerts = []

        # 1. Resolve distinct EOL months in the catalog

        eol_month_values = list(
            AssetType.objects.filter(eol_months__isnull=False).values_list("eol_months", flat=True).distinct()
        )

        if not eol_month_values:
            return {"eol_alerts": [], "days_horizon": days_horizon}

        # 2. Build pre-filtering query to filter only assets approaching EOL in the database
        q_filter = Q()
        for M in eol_month_values:
            # purchase_date + M months <= today + days_horizon
            cutoff_date = today + timedelta(days=days_horizon) - timedelta(days=int(M * 30.44))
            q_filter |= Q(asset_type__eol_months=M, purchase_date__lte=cutoff_date)

        queryset = (
            get_scoped_queryset(Asset, request, config=self.config.get("config", {}))
            .filter(purchase_date__isnull=False, asset_type__eol_months__isnull=False)
            .filter(q_filter)
            .select_related("asset_type", "asset_type__manufacturer")
        )

        for asset in queryset:
            eol = asset.eol_date
            if eol is None:
                continue
            days_left = (eol - today).days
            if days_left > days_horizon:
                continue
            alerts.append({"asset": asset, "days_left": days_left, "eol_date": eol})

        return {
            "eol_alerts": sorted(alerts, key=lambda a: a["days_left"]),
            "days_horizon": days_horizon,
        }

    def get_footer_links(self, request):
        return [{"url": reverse("assets:asset_list"), "label": _("View All Assets")}]


class AssetAgeWidget(DashboardWidget):
    widget_id = "asset-age"
    required_target_permissions = ("assets.view_asset",)
    icon = "chart-bar"
    title = _lazy("Asset Age Distribution")
    description = _lazy("Breakdown of assets by age bucket and average age")
    template_name = "extras/dashboard/widgets/asset_age.html"

    class ConfigForm(WidgetConfigForm):
        chart_format = forms.ChoiceField(
            label=_("Chart Format"),
            choices=[
                ("bar", _lazy("Bar Chart")),
                ("pie", _lazy("Pie Chart")),
                ("list", _lazy("List Format")),
            ],
            initial="bar",
            widget=forms.Select(attrs={"class": "form-select"}),
            required=False,
        )

    def get_context(self, request):
        today = date.today()
        assets = get_scoped_queryset(Asset, request, config=self.config.get("config", {})).filter(
            purchase_date__isnull=False
        )
        total_age = 0
        count = 0
        buckets = {"lt1y": 0, "1_3y": 0, "3_5y": 0, "5_7y": 0, "gt7y": 0}

        # Bypasses heavy Django model object creation completely
        purchase_dates = list(assets.values_list("purchase_date", flat=True))

        for p_date in purchase_dates:
            age_years = (today - p_date).days / 365.25
            total_age += age_years
            count += 1
            if age_years < 1:
                buckets["lt1y"] += 1
            elif age_years < 3:
                buckets["1_3y"] += 1
            elif age_years < 5:
                buckets["3_5y"] += 1
            elif age_years < 7:
                buckets["5_7y"] += 1
            else:
                buckets["gt7y"] += 1

        avg_age = round(total_age / count, 1) if count > 0 else 0
        chart_data = [
            {"name": "< 1 Year", "count": buckets["lt1y"], "color": "#2fb344"},
            {"name": "1 - 3 Years", "count": buckets["1_3y"], "color": "#206bc4"},
            {"name": "3 - 5 Years", "count": buckets["3_5y"], "color": "#f59f00"},
            {"name": "5 - 7 Years", "count": buckets["5_7y"], "color": "#fd7e14"},
            {"name": "7+ Years", "count": buckets["gt7y"], "color": "#d63939"},
        ]
        return {
            "age_buckets": buckets,
            "avg_asset_age_years": avg_age,
            "chart_format": self.get_config_value("chart_format", "bar"),
            "chart_data_json": json.dumps(chart_data),
        }

    def get_footer_links(self, request):
        return [{"url": reverse("assets:asset_list"), "label": _("View All Assets")}]

from types import SimpleNamespace

from django import forms
from django.conf import settings
from django.db.models import Count, Q, Sum
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy

from assets.models import Asset, AssetMaintenance
from core.managers import Scope
from extras.dashboard.widgets.base import DashboardWidget, WidgetConfigForm
from extras.dashboard.widgets.scoping import get_scoped_queryset
from organization.models import Tenant


class FinancialWidget(DashboardWidget):
    widget_id = "financial-overview"
    required_target_permissions = ("assets.view_asset", "assets.view_assetmaintenance")
    icon = "wallet-outline"
    title = _lazy("Financial Overview")
    description = _lazy("Total cost of ownership, purchase costs, maintenance, and salvage values")
    template_name = "extras/dashboard/widgets/financial.html"

    METRIC_CHOICES = [
        ("purchase", _lazy("Original Purchase Cost")),
        ("maintenance", _lazy("Maintenance Expenditures")),
        ("salvage", _lazy("Total Salvage Book Value")),
        ("asset_count", _lazy("Costed Asset Count")),
    ]

    # NOTE: the former per-widget 'currency' symbol option was dropped —
    # formatting now goes through the `money` template filter, which derives
    # currency (symbol, placement, separators) from the tenant /
    # ITAMBOX_DEFAULT_CURRENCY. Stale saved values are ignored.
    class ConfigForm(WidgetConfigForm):
        budget_limit = forms.DecimalField(
            label=_("Budget Limit"),
            max_digits=12,
            decimal_places=2,
            widget=forms.NumberInput(attrs={"class": "form-control"}),
            required=False,
            help_text=_("If set, a budget utilization bar compares TCO against this limit."),
        )
        metrics = forms.MultipleChoiceField(
            label=_("Metrics to Display"),
            choices=[
                ("purchase", _lazy("Original Purchase Cost")),
                ("maintenance", _lazy("Maintenance Expenditures")),
                ("salvage", _lazy("Total Salvage Book Value")),
                ("asset_count", _lazy("Costed Asset Count")),
            ],
            widget=forms.CheckboxSelectMultiple(attrs={"class": "form-check-input"}),
            required=False,
            help_text=_("Rows shown below the TCO headline. If none selected, all are shown."),
        )

    def get_context(self, request):
        assets = get_scoped_queryset(Asset, request, config=self.config.get("config", {}))
        maintenances = get_scoped_queryset(AssetMaintenance, request, config=self.config.get("config", {}))

        # Resolve the scoped tenant (mirrors RenewalsWidget). Used both as the
        # currency fallback for blank-currency records and to pick the budget
        # bucket below.
        tenant = None
        tenant_id = self.get_config_value("tenant_id") or self.config.get("tenant_id")
        if tenant_id:
            tenant = Tenant.objects.for_scope(Scope.current()).filter(id=tenant_id).first()
        if tenant is None:
            tenant = getattr(request, "active_tenant", None)

        # The concrete ISO code blank-currency records fall back to (tenant
        # currency, else ITAMBOX_DEFAULT_CURRENCY) — matches the `money` filter's
        # resolution. Records sharing this fallback code are folded into one
        # bucket so a single-currency install shows exactly one figure.
        default_code = (
            (getattr(tenant, "currency", None) or "") or getattr(settings, "ITAMBOX_DEFAULT_CURRENCY", "EUR") or "EUR"
        ).upper()

        def _bucket_key(raw_currency):
            return (raw_currency or "").upper() or default_code

        # Per-currency asset sums: purchase_cost + salvage_value carry the
        # asset's single `currency` field. Maintenance cost carries its own.
        # Costs are NOT summed across currencies (no FX source); group by code.
        purchase_by_cur = {}  # code -> float purchase total
        salvage_by_cur = {}  # code -> float salvage total
        costed_count = 0
        for row in assets.values("currency").annotate(
            purchase_total=Sum("purchase_cost"),
            salvage_total=Sum("salvage_value"),
            row_costed=Count("pk", filter=Q(purchase_cost__isnull=False)),
        ):
            code = _bucket_key(row["currency"])
            purchase_by_cur[code] = purchase_by_cur.get(code, 0.0) + float(row["purchase_total"] or 0.0)
            salvage_by_cur[code] = salvage_by_cur.get(code, 0.0) + float(row["salvage_total"] or 0.0)
            costed_count += row["row_costed"] or 0

        maintenance_by_cur = {}  # code -> float maintenance total
        for row in maintenances.values("currency").annotate(total=Sum("cost")):
            code = _bucket_key(row["currency"])
            maintenance_by_cur[code] = maintenance_by_cur.get(code, 0.0) + float(row["total"] or 0.0)

        # TCO per currency = purchase + maintenance (salvage is informational,
        # shown as its own metric row, never folded into TCO — matches the
        # previous single-total behaviour: total_tco = purchase + maintenance).
        all_codes = set(purchase_by_cur) | set(salvage_by_cur) | set(maintenance_by_cur)
        currency_breakdown = []
        for code in all_codes:
            purchase = purchase_by_cur.get(code, 0.0)
            maintenance = maintenance_by_cur.get(code, 0.0)
            salvage = salvage_by_cur.get(code, 0.0)
            # Per-bucket currency context for the `money` filter: an explicit
            # ISO code (never blank — blanks were folded into default_code).
            currency_obj = SimpleNamespace(currency=code, tenant=tenant)
            currency_breakdown.append(
                {
                    "currency_code": code,
                    "currency_obj": currency_obj,
                    "total_tco": purchase + maintenance,
                    "total_purchase_cost": purchase,
                    "total_maintenance_cost": maintenance,
                    "total_salvage_value": salvage,
                }
            )
        currency_breakdown.sort(key=lambda b: b["total_tco"], reverse=True)

        # Budget bar: budget_limit is single-currency. Compare ONLY the TCO
        # bucket whose currency matches the budget's currency (the tenant /
        # config currency, == default_code). Other-currency TCO figures are
        # listed separately. If the budget currency is ambiguous we fall back to
        # the tenant currency (default_code) and flag it for the template.
        budget_limit = self.get_config_value("budget_limit")
        budget_pct = None
        budget_exceeded = False
        budget_currency_obj = SimpleNamespace(currency=default_code, tenant=tenant)
        budget_tco = next(
            (b["total_tco"] for b in currency_breakdown if b["currency_code"] == default_code),
            0.0,
        )
        # Buckets in any other currency than the budget's.
        other_currency_breakdown = [b for b in currency_breakdown if b["currency_code"] != default_code]
        if budget_limit:
            budget_limit = float(budget_limit)
            budget_pct = min(100, round(budget_tco / budget_limit * 100)) if budget_limit > 0 else 100
            budget_exceeded = budget_tco > budget_limit

        metrics = self.get_config_value("metrics") or [k for k, _label in self.METRIC_CHOICES]

        return {
            "currency_breakdown": currency_breakdown,
            "other_currency_breakdown": other_currency_breakdown,
            "costed_asset_count": costed_count,
            "budget_limit": budget_limit,
            "budget_pct": budget_pct,
            "budget_exceeded": budget_exceeded,
            "budget_tco": budget_tco,
            "budget_currency_code": default_code,
            "budget_currency_obj": budget_currency_obj,
            # True when more than one currency exists, so the budget bar only
            # reflects one of them (the template can note this).
            "budget_currency_ambiguous": bool(other_currency_breakdown),
            "metrics": metrics,
        }

    def get_footer_links(self, request):
        return [{"url": reverse("assets:asset_list"), "label": _("View Cost Details")}]


class TenantSpendWidget(DashboardWidget):
    widget_id = "tenant-spend"
    required_target_permissions = ("assets.view_asset",)
    icon = "cash-multiple"
    title = _lazy("Tenant Spend")
    description = _lazy("Purchase cost grouped by tenant (top 8)")
    template_name = "extras/dashboard/widgets/tenant_spend.html"
    # Not admin-only: a standard user sees spend grouped across exactly the
    # tenants they are authorized to access. The scope is enforced
    # by the canonical manager in get_context, never a permission gate here.

    # NOTE: the former 'chart_type' and 'currency' symbol options were dropped.
    # Assets carry a per-record currency, so each tenant bucket can mix
    # currencies; a single-symbol bar chart cannot represent (tenant x currency)
    # without summing across currencies (no FX source). Spend is now rendered as
    # a per-(tenant, currency) list formatted via the `money` filter. Stale
    # saved values for those keys are ignored.
    class ConfigForm(WidgetConfigForm):
        limit = forms.IntegerField(
            label=_("Max Tenants to Show"),
            initial=8,
            widget=forms.NumberInput(attrs={"class": "form-control"}),
            required=False,
        )
        exclude_unassigned = forms.BooleanField(
            label=_("Exclude Unassigned Assets"),
            initial=False,
            widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
            required=False,
            help_text=_("Do not display spending for assets with no tenant."),
        )

    def get_context(self, request):
        limit = self.get_config_value("limit", 8)
        exclude_unassigned = self.get_config_value("exclude_unassigned", False)

        default_code = (getattr(settings, "ITAMBOX_DEFAULT_CURRENCY", "EUR") or "EUR").upper()

        # Group spend across EXACTLY the active authorized scope. The canonical
        # manager resolves it from the request/contextvars: a superuser with no
        # narrower scope gets the global cross-tenant comparison; an explicit
        # tenant / group / tenant-bound-dashboard scope, or a member's
        # "all accessible tenants" aggregate, narrows it to exactly those
        # tenants. This replaces the former Asset._base_manager global read,
        # which bypassed the scope and disclosed every tenant to any viewer.
        qs = get_scoped_queryset(Asset, request, config=self.config.get("config", {}))
        # Never surface a soft-deleted tenant in the comparison. A member's
        # accessible set already excludes them; this guard also covers the
        # superuser global view, whose unscoped rows can still reference one.
        qs = qs.filter(Q(tenant__isnull=True) | Q(tenant__deleted_at__isnull=True))
        if exclude_unassigned:
            qs = qs.filter(tenant__isnull=False)

        # Assets carry a per-record `currency`, so each tenant can mix
        # currencies. Purchase cost must NOT be summed across currencies (no FX
        # source) — group by (tenant, currency) and emit one figure per pair.
        # A single bar chart with a single hardcoded symbol cannot represent
        # (tenant x currency) without either mislabelling or summing mixed
        # currencies, so this is rendered as a per-(tenant, currency) table.
        rows = (
            qs.values("tenant__id", "tenant__name", "tenant__currency", "currency")
            .annotate(total=Sum("purchase_cost"))
            .order_by("-total")
        )

        # Aggregate per tenant; rank tenants by their largest single-currency
        # bucket (the previous ordering was by Sum(purchase_cost) desc — with
        # one currency this preserves the same top-N tenant ordering).
        tenants = {}  # tenant key -> {'name', 'currency_spend': [...], 'max_total'}
        for r in rows:
            if r["total"] is None:
                continue
            t_id = r["tenant__id"]
            name = r["tenant__name"] or _("Unassigned")
            tenant_currency = r["tenant__currency"] or ""
            code = (r["currency"] or "").upper() or (tenant_currency.upper() or default_code)
            total = float(r["total"] or 0.0)
            entry = tenants.setdefault(t_id, {"name": name, "buckets": {}, "max_total": 0.0})
            # Fold rows that resolve to the same code (e.g. blank + explicit
            # tenant-currency) into one bucket.
            entry["buckets"][code] = entry["buckets"].get(code, 0.0) + total
            entry["max_total"] = max(entry["max_total"], entry["buckets"][code])

        tenant_spend = []
        for _t_id, entry in tenants.items():
            currency_spend = []
            for code, total in sorted(entry["buckets"].items(), key=lambda kv: kv[1], reverse=True):
                currency_spend.append(
                    {
                        "currency_code": code,
                        "total": total,
                        # Explicit ISO code (never blank) for the `money` filter.
                        "currency_obj": SimpleNamespace(currency=code, tenant=None),
                    }
                )
            tenant_spend.append(
                {
                    "name": entry["name"],
                    "currency_spend": currency_spend,
                    "max_total": entry["max_total"],
                }
            )
        tenant_spend.sort(key=lambda t: t["max_total"], reverse=True)
        tenant_spend = tenant_spend[:limit]

        return {
            "tenant_spend": tenant_spend,
        }

    def get_footer_links(self, request):
        return [{"url": reverse("organization:tenant_list"), "label": _("View All Tenants")}]

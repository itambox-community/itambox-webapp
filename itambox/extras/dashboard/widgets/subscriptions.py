from datetime import date, timedelta
from types import SimpleNamespace

from django import forms
from django.db.models import Sum
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy

from core.managers import Scope
from extras.dashboard.widgets.base import DashboardWidget, WidgetConfigForm
from extras.dashboard.widgets.scoping import get_scoped_queryset
from organization.models import Tenant
from subscriptions.models import Subscription


class RenewalsWidget(DashboardWidget):
    widget_id = "upcoming-renewals"
    required_target_permissions = ("subscriptions.view_subscription",)
    icon = "autorenew"
    title = _lazy("Upcoming Renewals")
    description = _lazy("Active subscriptions renewing within 90 days")
    template_name = "extras/dashboard/widgets/renewals.html"

    class ConfigForm(WidgetConfigForm):
        days_horizon = forms.ChoiceField(
            label=_("Planning Horizon"),
            choices=[
                ("30", _lazy("30 Days")),
                ("60", _lazy("60 Days")),
                ("90", _lazy("90 Days (Default)")),
                ("180", _lazy("180 Days")),
            ],
            initial="90",
            widget=forms.Select(attrs={"class": "form-select"}),
            required=False,
        )
        limit = forms.IntegerField(
            label=_("Max Items to Display"),
            initial=10,
            widget=forms.NumberInput(attrs={"class": "form-control"}),
            required=False,
        )

    def get_context(self, request):
        today = date.today()
        days_horizon = int(self.get_config_value("days_horizon", 90))
        limit = self.get_config_value("limit", 10)
        cutoff = today + timedelta(days=days_horizon)

        # Resolve the scoped tenant for currency fallback (mirrors FinancialWidget).
        tenant = None
        tenant_id = self.get_config_value("tenant_id") or self.config.get("tenant_id")
        if tenant_id:
            tenant = Tenant.objects.for_scope(Scope.current()).filter(id=tenant_id).first()
        if tenant is None:
            tenant = getattr(request, "active_tenant", None)

        scoped_subs = get_scoped_queryset(Subscription, request, config=self.config.get("config", {}))
        subs = (
            scoped_subs.filter(
                status="active",
                renewal_date__isnull=False,
                renewal_date__lte=cutoff,
                renewal_date__gte=today,
            )
            .select_related("supplier", "tenant")
            .order_by("renewal_date")[:limit]
        )

        result = []
        for sub in subs:
            result.append(
                {
                    "pk": sub.pk,
                    "name": sub.name,
                    "supplier": sub.supplier,
                    "days_until_renewal": (sub.renewal_date - today).days,
                    "renewal_cost": sub.renewal_cost,
                    "currency": sub.currency,
                    # Per-row currency context for the `money` filter: the row's own
                    # currency (blank => the subscription's tenant => default).
                    "currency_obj": SimpleNamespace(currency=sub.currency or "", tenant=sub.tenant),
                }
            )

        # Active-subscription spend must NOT be summed across currencies — there
        # is no FX source. Group by the per-record currency (blank => the
        # scoped tenant's currency at display time) and emit one total per
        # currency; the template formats each via the `money` filter.
        spend_rows = (
            scoped_subs.filter(status="active")
            .values("currency")
            .annotate(total=Sum("renewal_cost"))
            .order_by("-total")
        )
        currency_spend = []
        for r in spend_rows:
            if r["total"] is None:
                continue
            # Wrap the row's currency so `{{ total|money:currency_obj }}` resolves
            # it (blank currency_obj.currency falls back to the tenant currency).
            currency_obj = SimpleNamespace(currency=r["currency"] or "", tenant=tenant)
            currency_spend.append({"total": r["total"], "currency_obj": currency_obj})

        return {
            "upcoming_renewals": result,
            "currency_spend": currency_spend,
            "days_horizon": days_horizon,
        }

    def get_footer_links(self, request):
        return [{"url": reverse("subscriptions:subscription_list"), "label": _("View All Subscriptions")}]

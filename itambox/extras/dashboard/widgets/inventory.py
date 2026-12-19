from django import forms
from django.db.models import OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy

from core.managers import Scope
from extras.dashboard.widgets.base import DashboardWidget, WidgetConfigForm
from extras.dashboard.widgets.scoping import _request_target_scope, get_scoped_queryset
from inventory.models import (
    Accessory,
    AccessoryAssignment,
    AccessoryStock,
    Component,
    ComponentAllocation,
    ComponentStock,
    Consumable,
    ConsumableAssignment,
    ConsumableStock,
)


class ScopedAccessoryWrapper:
    """Wraps an Accessory model instance, exposing the scoped available quantity."""

    def __init__(self, accessory, available):
        self.accessory = accessory
        self._available = available

    def __getattr__(self, name):
        return getattr(self.accessory, name)

    @property
    def available(self):
        return self._available


class ScopedConsumableWrapper:
    """Wraps a Consumable model instance, exposing the scoped available quantity."""

    def __init__(self, consumable, available):
        self.consumable = consumable
        self._available = available

    def __getattr__(self, name):
        return getattr(self.consumable, name)

    @property
    def available(self):
        return self._available


class LowStockWidget(DashboardWidget):
    widget_id = "low-stock"
    icon = "package-variant-closed"
    title = _lazy("Low Stock Alerts")
    description = _lazy("Accessories, consumables, and components below minimum quantity")
    template_name = "extras/dashboard/widgets/low_stock.html"

    class ConfigForm(WidgetConfigForm):
        include_accessories = forms.BooleanField(
            label=_("Include Accessories"),
            initial=True,
            widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
            required=False,
        )
        include_consumables = forms.BooleanField(
            label=_("Include Consumables"),
            initial=True,
            widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
            required=False,
        )
        include_components = forms.BooleanField(
            label=_("Include Components"),
            initial=True,
            widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
            required=False,
        )

    def get_required_target_permissions(self):
        permissions = []
        for key, permission in (
            ("include_accessories", "inventory.view_accessory"),
            ("include_consumables", "inventory.view_consumable"),
            ("include_components", "inventory.view_component"),
        ):
            if self.get_config_value(key, True):
                permissions.append(permission)
        return tuple(permissions)

    def get_context(self, request):
        # Item querysets are scoped by the canonical manager (get_scoped_queryset
        # for accessories/consumables; Component.objects for components). The
        # correlated stock/assignment/allocation subqueries each carry their OWN
        # tenant column, so they are scoped the same way via each model's
        # tenant-scoping manager (`.objects`). An explicit per-widget /
        # tenant-bound-dashboard target additionally narrows both sides to that
        # one tenant; there is no active-tenant or AssetHolder fallback.
        # The per-item-type work lives in helpers so this stays simple.
        requested, target = _request_target_scope(request, self.config)
        if requested and target is None:
            return {
                "low_stock_accessories": [],
                "low_stock_consumables": [],
                "low_stock_components": [],
                "low_stock_accessory_count": 0,
                "low_stock_consumable_count": 0,
                "low_stock_component_count": 0,
            }
        target_id = target.pk if target is not None else None

        low_accessories = (
            self._low_stock_accessories(request, target_id)
            if self.get_config_value("include_accessories", True)
            else []
        )
        low_consumables = (
            self._low_stock_consumables(request, target_id)
            if self.get_config_value("include_consumables", True)
            else []
        )
        low_components = (
            self._low_stock_components(request, target_id) if self.get_config_value("include_components", True) else []
        )

        return {
            "low_stock_accessories": low_accessories,
            "low_stock_consumables": low_consumables,
            "low_stock_components": low_components,
            "low_stock_accessory_count": len(low_accessories),
            "low_stock_consumable_count": len(low_consumables),
            "low_stock_component_count": len(low_components),
        }

    def _low_stock_accessories(self, request, target_id):
        acc_qs = get_scoped_queryset(Accessory, request, config=self.config.get("config", {})).filter(min_qty__gt=0)

        # Scoped total stock subquery
        stock_sub = AccessoryStock.objects.for_scope(Scope.current()).filter(accessory=OuterRef("pk"))
        if target_id:
            stock_sub = stock_sub.filter(location__tenant_id=target_id)
        stock_sub = stock_sub.values("accessory").annotate(sum_qty=Sum("qty")).values("sum_qty")

        # Scoped checked out subquery
        # Stock-backed checkouts (from_location set) already decremented Stock.qty;
        # only target-only assignments still need to be deducted from the stock total.
        assignment_sub = AccessoryAssignment.objects.for_scope(Scope.current()).filter(
            accessory=OuterRef("pk"), deleted_at__isnull=True, from_location__isnull=True
        )
        if target_id:
            assignment_sub = assignment_sub.filter(
                Q(assigned_location__tenant_id=target_id)
                | Q(assigned_holder__tenant_id=target_id)
                | Q(assigned_asset__tenant_id=target_id)
            )
        assignment_sub = assignment_sub.values("accessory").annotate(sum_qty=Sum("qty")).values("sum_qty")

        acc_qs = acc_qs.annotate(
            _total_stock_annotated=Coalesce(Subquery(stock_sub), 0),
            _checked_out_annotated=Coalesce(Subquery(assignment_sub), 0),
        )

        low_accessories = []
        for acc in acc_qs:
            available = max(0, acc._total_stock_annotated - acc._checked_out_annotated)
            if available < acc.min_qty:
                low_accessories.append(ScopedAccessoryWrapper(acc, available))
        return low_accessories

    def _low_stock_consumables(self, request, target_id):
        con_qs = get_scoped_queryset(Consumable, request, config=self.config.get("config", {})).filter(min_qty__gt=0)

        # Scoped total stock subquery
        stock_sub = ConsumableStock.objects.for_scope(Scope.current()).filter(consumable=OuterRef("pk"))
        if target_id:
            stock_sub = stock_sub.filter(location__tenant_id=target_id)
        stock_sub = stock_sub.values("consumable").annotate(sum_qty=Sum("qty")).values("sum_qty")

        # Scoped consumed subquery
        # Only target-only consumptions are deducted; stock-backed ones already reduced Stock.qty.
        consumption_sub = ConsumableAssignment.objects.for_scope(Scope.current()).filter(
            consumable=OuterRef("pk"), deleted_at__isnull=True, from_location__isnull=True
        )
        if target_id:
            consumption_sub = consumption_sub.filter(
                Q(assigned_location__tenant_id=target_id)
                | Q(assigned_holder__tenant_id=target_id)
                | Q(assigned_asset__tenant_id=target_id)
            )
        consumption_sub = consumption_sub.values("consumable").annotate(sum_qty=Sum("qty")).values("sum_qty")

        con_qs = con_qs.annotate(
            _total_stock_annotated=Coalesce(Subquery(stock_sub), 0),
            _consumed_annotated=Coalesce(Subquery(consumption_sub), 0),
        )

        low_consumables = []
        for con in con_qs:
            available = max(0, con._total_stock_annotated - con._consumed_annotated)
            if available < con.min_qty:
                low_consumables.append(ScopedConsumableWrapper(con, available))
        return low_consumables

    def _low_stock_components(self, request, target_id):
        comp_qs = Component.objects.for_scope(Scope.current()).filter(min_qty__gt=0).order_by("name")

        # Scoped total stock subquery
        stock_sub = ComponentStock.objects.for_scope(Scope.current()).filter(component=OuterRef("pk"))
        if target_id:
            stock_sub = stock_sub.filter(location__tenant_id=target_id)
        stock_sub = stock_sub.values("component").annotate(sum_qty=Sum("qty")).values("sum_qty")

        # Scoped allocated subquery
        allocation_sub = ComponentAllocation.objects.for_scope(Scope.current()).filter(
            component=OuterRef("pk"), deleted_at__isnull=True
        )
        if target_id:
            allocation_sub = allocation_sub.filter(assigned_asset__tenant_id=target_id)
        target_only_allocation_sub = allocation_sub.filter(from_location__isnull=True)
        allocation_sub = allocation_sub.values("component").annotate(sum_qty=Sum("qty")).values("sum_qty")
        target_only_allocation_sub = (
            target_only_allocation_sub.values("component").annotate(sum_qty=Sum("qty")).values("sum_qty")
        )

        comp_qs = comp_qs.annotate(
            _total_stock_annotated=Coalesce(Subquery(stock_sub), 0),
            _total_allocated_annotated=Coalesce(Subquery(allocation_sub), 0),
            _target_only_allocated_annotated=Coalesce(Subquery(target_only_allocation_sub), 0),
        )

        low_components = []
        for comp in comp_qs:
            available = comp._total_stock_annotated - comp._target_only_allocated_annotated
            if available < comp.min_qty:
                low_components.append(
                    {
                        "component": comp,
                        "available_stock": available,
                        "total_stock": comp._total_stock_annotated,
                        "total_allocated": comp._total_allocated_annotated,
                        "min_qty": comp.min_qty,
                    }
                )
        return low_components

    def get_footer_links(self, request):
        return [
            {"url": reverse("inventory:component_list"), "label": _("Components")},
            {"url": reverse("inventory:accessory_list"), "label": _("Accessories")},
            {"url": reverse("inventory:consumable_list"), "label": _("Consumables")},
        ]

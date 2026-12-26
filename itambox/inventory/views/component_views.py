from dataclasses import replace

from django.core.exceptions import ValidationError
from django.shortcuts import redirect
from django.urls import reverse_lazy
from django.utils.translation import get_language
from django.utils.translation import gettext_lazy as _

from extras.services.vocabulary_translations import VocabularyTranslator
from inventory.services import (
    checkin_component,
    create_component_allocation,
    update_component_allocation,
)
from inventory.spec_display import build_component_spec_panel
from itambox.panels import Panel
from itambox.quick_add import QuickAddMixin
from itambox.views.generic import (
    ObjectCloneView,
    ObjectDeleteView,
    ObjectEditView,
)

from .. import filters, forms, tables
from ..models import Component, ComponentAllocation, ComponentStock
from .base_views import (
    InventoryAssignmentListView,
    InventoryCheckinView,
    InventoryCheckoutView,
    InventoryItemDetailView,
    InventoryItemListView,
    InventoryStockListView,
)
from .stock_actions import StockAdjustView, StockCreateModalView


class ComponentListView(InventoryItemListView):
    queryset = Component.objects.select_related("manufacturer", "category").prefetch_related("tags")
    filterset = filters.ComponentFilterSet
    filterset_form = forms.ComponentFilterForm
    table = tables.ComponentTable
    page_title = _("Components")


class ComponentDetailView(InventoryItemDetailView):
    queryset = Component.objects.select_related("manufacturer", "category").prefetch_related("tags", "allocations")
    template_name = "inventory/components/component_detail.html"
    stock_model = ComponentStock
    stock_table_class = tables.ComponentStockTable
    assignment_model = ComponentAllocation
    assignment_item_field = "component"
    assignment_table_class = tables.ComponentAllocationTable
    assignments_context_name = "allocations_table"

    layout = (
        ((Panel("metrics", _("Metrics Overview")),),),
        ((Panel("info", _("Component Details")),),),
        ((Panel("specs", _("Technical Specifications")),),),
    )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        translator = VocabularyTranslator(active_locale=get_language())
        spec_panel = build_component_spec_panel(context["object"].specs, translator=translator)
        context["spec_panel"] = spec_panel
        context["layout"] = self._specs_layout(spec_panel)
        return context

    def _specs_layout(self, spec_panel):
        """Hide an empty specifications panel and carry its count/icon in the header."""
        rows = []
        for row in self.layout:
            columns = []
            for column in row:
                panels = []
                for panel in column:
                    if panel.name != "specs":
                        panels.append(panel)
                    elif spec_panel:
                        panels.append(replace(panel, badge=str(spec_panel.count), icon="mdi-chip"))
                columns.append(tuple(panels))
            rows.append(tuple(columns))
        return tuple(rows)


class ComponentEditView(ObjectEditView):
    queryset = Component.objects.all()
    model = Component
    model_form = forms.ComponentForm
    template_name = "generic/object_edit.html"
    default_return_url = "inventory:component_list"


class ComponentDeleteView(ObjectDeleteView):
    queryset = Component.objects.all()
    model = Component
    template_name = "generic/object_confirm_delete.html"
    success_url = reverse_lazy("inventory:component_list")


class ComponentCloneView(ObjectCloneView):
    model = Component
    model_form = forms.ComponentForm
    template_name = "generic/object_edit.html"
    default_return_url = "inventory:component_list"


class ComponentStockListView(InventoryStockListView):
    queryset = ComponentStock.objects.select_related("component", "location")
    stock_model = ComponentStock
    item_field_name = "component"
    filterset = filters.ComponentStockFilterSet
    filterset_form = forms.ComponentStockFilterForm
    table = tables.ComponentStockTable
    page_title = _("Component Stocks")
    parent_list_url_name = "inventory:component_list"
    parent_list_label = _("Components")


class ComponentStockEditView(ObjectEditView):
    queryset = ComponentStock.objects.all()
    model = ComponentStock
    model_form = forms.ComponentStockForm
    template_name = "generic/object_edit.html"
    default_return_url = "inventory:component_list"


class ComponentStockDeleteView(ObjectDeleteView):
    queryset = ComponentStock.objects.all()
    model = ComponentStock
    template_name = "generic/object_confirm_delete.html"
    success_url = reverse_lazy("inventory:component_list")


class ComponentAllocationListView(InventoryAssignmentListView):
    queryset = ComponentAllocation.objects.select_related(
        "component", "assigned_holder", "assigned_location", "assigned_asset"
    ).prefetch_related("tags")
    assignment_model = ComponentAllocation
    item_field_name = "component"
    filterset = filters.ComponentAllocationFilterSet
    filterset_form = forms.ComponentAllocationFilterForm
    table = tables.ComponentAllocationTable
    action_buttons = ("add",)
    page_title = _("Component Allocations")
    parent_list_url_name = "inventory:component_list"
    parent_list_label = _("Components")
    section_label = _("Allocations")


class ComponentAllocationEditView(QuickAddMixin, ObjectEditView):
    queryset = ComponentAllocation.objects.all()
    model = ComponentAllocation
    model_form = forms.ComponentAllocationForm
    template_name = "generic/object_edit.html"
    default_return_url = "inventory:component_list"
    quick_add_reload = True

    def form_valid(self, form):
        try:
            if self.object is not None and self.object.pk is not None:
                cleaned = form.cleaned_data
                self.object = update_component_allocation(
                    self.object.pk,
                    cleaned["component"],
                    cleaned["qty"],
                    holder=cleaned.get("assigned_holder"),
                    location=cleaned.get("assigned_location"),
                    asset=cleaned.get("assigned_asset"),
                    source_location=cleaned.get("from_location"),
                    user=self.request.user,
                    notes=cleaned.get("notes", ""),
                )
            else:
                cleaned = form.cleaned_data
                self.object = create_component_allocation(
                    cleaned["component"],
                    cleaned["qty"],
                    holder=cleaned.get("assigned_holder"),
                    location=cleaned.get("assigned_location"),
                    asset=cleaned.get("assigned_asset"),
                    user=self.request.user,
                    notes=cleaned.get("notes", ""),
                )
        except ValidationError as exc:
            for message in exc.messages:
                form.add_error(None, message)
            return self.form_invalid(form)

        if self.is_quick_add():
            return self.get_quick_add_success_response()
        return redirect(self.get_success_url())

    def get_initial(self):
        initial = super().get_initial()
        asset_id = self.request.GET.get("asset")
        if asset_id:
            initial["assigned_asset"] = asset_id
        return initial

    def get_quick_add_redirect_url(self):
        # ComponentAllocation targets assigned_asset (not `asset`); reload back to
        # that asset's detail after a quick-add from its Components tab.
        asset = getattr(self.object, "assigned_asset", None)
        if asset is not None:
            return asset.get_absolute_url()
        return super().get_quick_add_redirect_url()


class ComponentAllocationDeleteView(ObjectDeleteView):
    queryset = ComponentAllocation.objects.all()
    model = ComponentAllocation
    template_name = "generic/object_confirm_delete.html"
    success_url = reverse_lazy("inventory:component_list")

    def form_valid(self, form):
        checkin_component(self.object.pk, user=self.request.user)
        return redirect(self.get_success_url())


class ComponentStockAdjustView(StockAdjustView):
    permission_required = "inventory.change_componentstock"
    # Adjustments are owner-only; shared pools remain read/consume-only.
    queryset = ComponentStock.objects.all()


class ComponentStockCreateModalView(StockCreateModalView):
    permission_required = "inventory.add_componentstock"
    queryset = Component.objects.all()
    modal_form = forms.ComponentStockModalForm


class ComponentCheckoutView(InventoryCheckoutView):
    permission_required = ("inventory.add_componentallocation",)
    queryset = Component.objects.all()
    model_form = forms.ComponentCheckoutForm
    stock_model = ComponentStock
    context_object_name = "component"
    template_name = "inventory/includes/component_checkout_modal.html"
    error_partial = "inventory/includes/component_checkout_modal.html#checkout-modal-form"
    success_message = _("Component checked out successfully.")


class ComponentCheckinView(InventoryCheckinView):
    permission_required = ("inventory.change_component",)
    queryset = ComponentAllocation.objects.all()
    assignment_model = ComponentAllocation
    checkin_callable = staticmethod(checkin_component)
    checkin_message_template = _("Checked in %(qty)sx '%(component)s' from %(recipient)s.")
    checkin_item_key = "component"

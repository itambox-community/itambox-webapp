from django.urls import reverse_lazy
from django.utils.translation import gettext_lazy as _

from itambox.panels import Panel
from itambox.views.generic import (
    ObjectBulkDeleteView,
    ObjectBulkEditView,
    ObjectCloneView,
    ObjectDeleteView,
    ObjectEditView,
)

from .. import filters, forms, tables
from ..models import Consumable, ConsumableAssignment, ConsumableStock
from .base_views import (
    InventoryAssignmentListView,
    InventoryCheckoutView,
    InventoryGuardedDeleteView,
    InventoryItemDetailView,
    InventoryItemListView,
    InventoryStockListView,
)
from .stock_actions import StockAdjustView, StockCreateModalView


class ConsumableListView(InventoryItemListView):
    queryset = Consumable.objects.select_related("tenant", "manufacturer", "category").prefetch_related("tags")
    filterset = filters.ConsumableFilterSet
    filterset_form = forms.ConsumableFilterForm
    table = tables.ConsumableTable
    page_title = _("Consumables")


class ConsumableDetailView(InventoryItemDetailView):
    queryset = Consumable.objects.select_related("manufacturer").prefetch_related(
        "tags", "consumptions__assigned_holder", "consumptions__assigned_location"
    )
    template_name = "assets/consumables/consumable_detail.html"
    stock_model = ConsumableStock
    stock_table_class = tables.ConsumableStockTable
    assignment_model = ConsumableAssignment
    assignment_item_field = "consumable"
    assignment_table_class = tables.ConsumableAssignmentTable
    assignments_context_name = "consumptions_table"
    kits_item_filter_field = "consumable"

    layout = (
        ((Panel("metrics", _("Metrics Overview")),),),
        ((Panel("info", _("Consumable Details")),),),
    )


class ConsumableEditView(ObjectEditView):
    queryset = Consumable.objects.all()
    model = Consumable
    model_form = forms.ConsumableForm
    template_name = "generic/object_edit.html"
    default_return_url = "inventory:consumable_list"


class ConsumableDeleteView(InventoryGuardedDeleteView):
    queryset = Consumable.objects.all()
    model = Consumable
    success_url = reverse_lazy("inventory:consumable_list")
    assignment_model = ConsumableAssignment
    assignment_item_field = "consumable"
    blocked_delete_message = _(
        "Cannot delete consumable '%(consumable)s': It has %(count)s historical consumption records."
    )
    blocked_delete_item_key = "consumable"


class ConsumableCloneView(ObjectCloneView):
    model = Consumable
    model_form = forms.ConsumableForm
    template_name = "generic/object_edit.html"
    default_return_url = "inventory:consumable_list"


class ConsumableCheckoutView(InventoryCheckoutView):
    permission_required = ("inventory.add_consumableassignment",)
    queryset = Consumable.objects.all()
    model_form = forms.ConsumableCheckoutForm
    stock_model = ConsumableStock
    context_object_name = "consumable"
    template_name = "inventory/includes/consumable_checkout_modal.html"
    error_partial = "inventory/includes/consumable_checkout_modal.html#checkout-modal-form"
    success_message = _("Consumable consumed successfully.")


class ConsumableBulkEditView(ObjectBulkEditView):
    queryset = Consumable.objects.all()


class ConsumableBulkDeleteView(ObjectBulkDeleteView):
    queryset = Consumable.objects.all()


class ConsumableStockListView(InventoryStockListView):
    queryset = ConsumableStock.objects.select_related("consumable", "location").all()
    stock_model = ConsumableStock
    item_field_name = "consumable"
    table = tables.ConsumableStockTable
    filterset = filters.ConsumableStockFilterSet
    filterset_form = forms.ConsumableStockFilterForm
    page_title = _("Consumable Stocks")
    parent_list_url_name = "inventory:consumable_list"
    parent_list_label = _("Consumables")


class ConsumableStockEditView(ObjectEditView):
    queryset = ConsumableStock.objects.all()
    model = ConsumableStock
    model_form = forms.ConsumableStockForm
    template_name = "generic/object_edit.html"
    default_return_url = "inventory:consumable_list"


class ConsumableStockDeleteView(ObjectDeleteView):
    queryset = ConsumableStock.objects.all()
    model = ConsumableStock
    template_name = "generic/object_confirm_delete.html"
    success_url = reverse_lazy("inventory:consumable_list")


class ConsumableAssignmentListView(InventoryAssignmentListView):
    queryset = ConsumableAssignment.objects.select_related(
        "consumable", "assigned_holder", "assigned_location", "assigned_asset"
    ).all()
    assignment_model = ConsumableAssignment
    item_field_name = "consumable"
    table = tables.ConsumableAssignmentTable
    filterset = filters.ConsumableAssignmentFilterSet
    filterset_form = forms.ConsumableAssignmentFilterForm
    page_title = _("Consumable Consumptions")
    parent_list_url_name = "inventory:consumable_list"
    parent_list_label = _("Consumables")
    section_label = _("Consumptions")


class ConsumableStockAdjustView(StockAdjustView):
    permission_required = "inventory.change_consumablestock"
    # Adjustments are owner-only; shared pools remain read/consume-only.
    queryset = ConsumableStock.objects.all()


class ConsumableStockCreateModalView(StockCreateModalView):
    permission_required = "inventory.add_consumablestock"
    queryset = Consumable.objects.all()
    modal_form = forms.ConsumableStockModalForm

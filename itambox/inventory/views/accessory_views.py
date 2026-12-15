from django.urls import reverse_lazy
from django.utils.translation import gettext_lazy as _

from inventory.services import checkin_accessory
from itambox.panels import Panel
from itambox.views.generic import (
    ObjectBulkDeleteView,
    ObjectBulkEditView,
    ObjectCloneView,
    ObjectDeleteView,
    ObjectEditView,
)

from .. import filters, forms, tables
from ..models import Accessory, AccessoryAssignment, AccessoryStock
from .base_views import (
    InventoryAssignmentListView,
    InventoryCheckinView,
    InventoryCheckoutView,
    InventoryGuardedDeleteView,
    InventoryItemDetailView,
    InventoryItemListView,
    InventoryStockListView,
)
from .stock_actions import StockAdjustView, StockCreateModalView


class AccessoryListView(InventoryItemListView):
    queryset = Accessory.objects.select_related("tenant", "manufacturer", "category").prefetch_related("tags")
    filterset = filters.AccessoryFilterSet
    filterset_form = forms.AccessoryFilterForm
    table = tables.AccessoryTable
    page_title = _("Accessories")


class AccessoryDetailView(InventoryItemDetailView):
    queryset = Accessory.objects.select_related("manufacturer").prefetch_related(
        "tags", "assignments__assigned_holder", "assignments__assigned_location"
    )
    template_name = "assets/accessories/accessory_detail.html"
    stock_model = AccessoryStock
    stock_table_class = tables.AccessoryStockTable
    assignment_model = AccessoryAssignment
    assignment_item_field = "accessory"
    assignment_table_class = tables.AccessoryAssignmentTable
    assignments_context_name = "assignments_table"
    kits_item_filter_field = "accessory"

    layout = (
        ((Panel("metrics", _("Metrics Overview")),),),
        ((Panel("info", _("Accessory Details")),),),
    )


class AccessoryEditView(ObjectEditView):
    queryset = Accessory.objects.all()
    model = Accessory
    model_form = forms.AccessoryForm
    template_name = "generic/object_edit.html"
    default_return_url = "inventory:accessory_list"


class AccessoryDeleteView(InventoryGuardedDeleteView):
    queryset = Accessory.objects.all()
    model = Accessory
    success_url = reverse_lazy("inventory:accessory_list")
    assignment_model = AccessoryAssignment
    assignment_item_field = "accessory"
    blocked_delete_message = _("Cannot delete accessory '%(accessory)s': It has %(count)s active assignments.")
    blocked_delete_item_key = "accessory"


class AccessoryCloneView(ObjectCloneView):
    model = Accessory
    model_form = forms.AccessoryForm
    template_name = "generic/object_edit.html"
    default_return_url = "inventory:accessory_list"


class AccessoryCheckoutView(InventoryCheckoutView):
    permission_required = ("inventory.add_accessoryassignment",)
    queryset = Accessory.objects.all()
    model_form = forms.AccessoryCheckoutForm
    stock_model = AccessoryStock
    context_object_name = "accessory"
    template_name = "inventory/includes/accessory_checkout_modal.html"
    error_partial = "inventory/includes/accessory_checkout_modal.html#checkout-modal-form"
    success_message = _("Accessory checked out successfully.")


class AccessoryCheckinView(InventoryCheckinView):
    permission_required = ("inventory.change_accessory",)
    queryset = AccessoryAssignment.objects.all()
    assignment_model = AccessoryAssignment
    checkin_callable = staticmethod(checkin_accessory)
    checkin_message_template = _("Checked in %(qty)sx '%(accessory)s' from %(recipient)s.")
    checkin_item_key = "accessory"


class AccessoryBulkEditView(ObjectBulkEditView):
    queryset = Accessory.objects.all()


class AccessoryBulkDeleteView(ObjectBulkDeleteView):
    queryset = Accessory.objects.all()


class AccessoryStockListView(InventoryStockListView):
    queryset = AccessoryStock.objects.select_related("accessory", "location").all()
    stock_model = AccessoryStock
    item_field_name = "accessory"
    table = tables.AccessoryStockTable
    filterset = filters.AccessoryStockFilterSet
    filterset_form = forms.AccessoryStockFilterForm
    page_title = _("Accessory Stocks")
    parent_list_url_name = "inventory:accessory_list"
    parent_list_label = _("Accessories")


class AccessoryStockEditView(ObjectEditView):
    queryset = AccessoryStock.objects.all()
    model = AccessoryStock
    model_form = forms.AccessoryStockForm
    template_name = "generic/object_edit.html"
    default_return_url = "inventory:accessory_list"


class AccessoryStockDeleteView(ObjectDeleteView):
    queryset = AccessoryStock.objects.all()
    model = AccessoryStock
    template_name = "generic/object_confirm_delete.html"
    success_url = reverse_lazy("inventory:accessory_list")


class AccessoryAssignmentListView(InventoryAssignmentListView):
    queryset = AccessoryAssignment.objects.select_related(
        "accessory", "assigned_holder", "assigned_location", "assigned_asset"
    ).all()
    assignment_model = AccessoryAssignment
    item_field_name = "accessory"
    table = tables.AccessoryAssignmentTable
    filterset = filters.AccessoryAssignmentFilterSet
    filterset_form = forms.AccessoryAssignmentFilterForm
    page_title = _("Accessory Assignments")
    parent_list_url_name = "inventory:accessory_list"
    parent_list_label = _("Accessories")
    section_label = _("Assignments")


class AccessoryStockAdjustView(StockAdjustView):
    permission_required = "inventory.change_accessorystock"
    # Adjustments are owner-only: scope authorization at the pool, never a
    # shared catalogue item or the grantee-widened stock-list queryset.
    queryset = AccessoryStock.objects.all()


class AccessoryStockCreateModalView(StockCreateModalView):
    permission_required = "inventory.add_accessorystock"
    queryset = Accessory.objects.all()
    modal_form = forms.AccessoryStockModalForm

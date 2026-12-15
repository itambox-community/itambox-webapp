import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import HttpResponseBadRequest, HttpResponseForbidden, HttpResponseNotAllowed, HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from django.views.generic import View

from assets.models import Asset
from core.managers import Scope, get_current_tenant
from inventory.services import (
    checkout_inventory_item,
    item_assignments_for_scope,
    item_stock_prefetch,
    recipient_assignment_union,
    shared_stock_union,
)
from itambox.views.generic import ObjectDeleteView, ObjectDetailView, ObjectListView
from itambox.views.generic.service_views import GenericTransactionView, SimplePostView
from itambox.views.generic.utils import safe_return_url
from organization.access import resolved_shared_stock_ids
from organization.models import AssetHolder, Location, TenantResourceGrant

from .. import tables
from ..models import Accessory, AccessoryStock, Component, ComponentStock, Consumable, ConsumableStock, Kit


class InventoryBulkCheckoutContextMixin:
    """Populate scoped target dropdowns for the bulk-checkout modal on full page loads."""

    def _add_bulk_checkout_context(self, context):
        if not (self.is_htmx_partial() and self.content_partial_name):
            context["asset_holders"] = AssetHolder.objects.for_scope(Scope.current()).order_by(
                "last_name", "first_name"
            )
            context["locations"] = Location.objects.for_scope(Scope.current()).order_by("name")
            context["assets"] = Asset.objects.for_scope(Scope.current()).all().order_by("asset_tag")


class InventoryItemListView(InventoryBulkCheckoutContextMixin, ObjectListView):
    """Shared list view for inventory catalog families (accessories, components, consumables)."""

    template_name = "inventory/inventory_list.html"
    action_buttons = ("add",)
    page_title = ""

    def get_queryset(self):
        # Scope-aware annotations must be built per request; a class-level
        # with_counts() would freeze SYSTEM at import time.
        return super().get_queryset().with_counts()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = self.page_title
        context["breadcrumbs"] = [
            (reverse("dashboard"), _("Dashboard")),
            (None, _("Inventory & Stock")),
            (None, self.page_title),
        ]
        self._add_bulk_checkout_context(context)
        return context


class InventoryItemDetailView(ObjectDetailView):
    """Shared detail view for inventory catalog items with stock, assignment, and optional kit tables."""

    stock_model = None
    stock_table_class = None
    assignment_model = None
    assignment_item_field = ""
    assignment_table_class = None
    assignments_context_name = "assignments_table"
    kits_item_filter_field = None

    def get_queryset(self):
        # Stock pools belong to their location's tenant, not to the catalogue
        # item.  Build the scoped annotations and prefetch per request; a
        # class-level scope would freeze SYSTEM at import time.
        return super().get_queryset().with_counts().prefetch_related(item_stock_prefetch(self.stock_model))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        item = self.get_object()

        assignments_table = self.assignment_table_class(
            item_assignments_for_scope(self.assignment_model, self.assignment_item_field, item).select_related(
                "assigned_holder", "assigned_location", "assigned_asset"
            ),
            request=self.request,
        )
        assignments_table.configure(self.request)
        context[self.assignments_context_name] = assignments_table

        stocks_table = self.stock_table_class(item.stocks.all(), request=self.request)
        stocks_table.configure(self.request)
        context["stocks_table"] = stocks_table

        if self.kits_item_filter_field:
            kits_qs = (
                Kit.objects.for_scope(Scope.current())
                .filter(**{f"items__{self.kits_item_filter_field}": item, "items__deleted_at__isnull": True})
                .distinct()
            )
            kits_table = tables.KitTable(kits_qs, request=self.request)
            kits_table.configure(self.request)
            context["kits_table"] = kits_table

        return context


class InventoryGuardedDeleteView(ObjectDeleteView):
    """Delete view that blocks removal while active or historical assignments exist."""

    template_name = "generic/object_confirm_delete.html"
    assignment_model = None
    assignment_item_field = ""
    blocked_delete_message = ""
    blocked_delete_item_key = ""

    def post(self, request, *args, **kwargs):
        item = self.get_object()
        assignment_count = self.assignment_model.all_objects.filter(
            **{self.assignment_item_field: item}
        ).count()  # unscoped: delete guards must block on references outside the visible scope
        if assignment_count > 0:
            visible_count = item_assignments_for_scope(self.assignment_model, self.assignment_item_field, item).count()
            if visible_count == assignment_count:
                message = self.blocked_delete_message % {
                    self.blocked_delete_item_key: item,
                    "count": assignment_count,
                }
            else:
                message = _("Cannot delete %(object)s: It is referenced outside your scope.") % {"object": item}
            messages.error(request, message)
            return redirect(item.get_absolute_url())
        return super().post(request, *args, **kwargs)


class InventoryCheckoutView(GenericTransactionView):
    """Shared modal checkout view supporting own and resource-grant shared stock pools."""

    service_callable = checkout_inventory_item
    stock_model = None
    form_field_map = {
        "assigned_holder": "holder",
        "assigned_location": "location",
        "assigned_asset": "asset",
        "from_location": "source_location",
    }

    def get_queryset(self):
        queryset = super().get_queryset()
        active_tenant = get_current_tenant()
        if active_tenant is None:
            return queryset.none()
        shared_stock_ids = resolved_shared_stock_ids(
            self.stock_model,
            active_tenant,
            self.request.user,
            TenantResourceGrant.ACCESS_USE,
            self.permission_required[0],
        )
        # ADR-0001 4b: shared stock grants intentionally widen lookup to stock-owning tenants.
        return (queryset | queryset.model.objects.filter(stocks__pk__in=shared_stock_ids)).distinct()

    def has_permission(self):
        active_tenant = get_current_tenant()
        return active_tenant is not None and self.request.user.has_perms(
            self.get_permission_required(),
            obj=active_tenant,
        )

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        del kwargs["instance"]
        kwargs[self.context_object_name] = self.get_object()
        kwargs["user"] = self.request.user
        kwargs.setdefault("initial", {}).update(self.request.GET.dict())
        return kwargs


class InventoryCheckinView(SimplePostView):
    """Shared POST checkin view supporting both owner and recipient-tenant returns."""

    assignment_model = None
    checkin_callable = None
    checkin_message_template = ""
    checkin_item_key = ""

    def get_queryset(self):
        # ADR-0001 4b: the recipient tenant may run the return workflow.
        return recipient_assignment_union(super().get_queryset(), self.assignment_model)

    def has_permission(self):
        perms = self.get_permission_required()
        obj = self.get_object()
        if self.request.user.has_perms(perms, obj=obj):
            return True
        # Recipient side: the same permission, held in the TARGET tenant
        # (a Tenant instance is its own permission context).
        target = obj.target_tenant
        return target is not None and self.request.user.has_perms(perms, obj=target)

    def perform_action(self, assignment, request):
        item, qty, recipient = self.checkin_callable(assignment.pk, user=request.user)
        return {
            "message": str(
                self.checkin_message_template % {"qty": qty, self.checkin_item_key: item, "recipient": recipient}
            ),
            "redirect": item.get_absolute_url(),
        }

    def get_success_redirect(self, obj, result):
        return redirect(result.get("redirect") or "/")


class InventoryStockListView(InventoryBulkCheckoutContextMixin, ObjectListView):
    """Shared stock-pool list view including pools shared to the active tenant."""

    template_name = "inventory/inventory_list.html"
    action_buttons = ("add",)
    stock_model = None
    item_field_name = ""
    page_title = ""
    parent_list_url_name = ""
    parent_list_label = ""

    def get_queryset(self):
        # ADR-0001 4b: include pools shared TO the active tenant (read-only).
        return shared_stock_union(super().get_queryset(), self.stock_model).select_related(
            self.item_field_name, "location"
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = self.page_title
        context["breadcrumbs"] = [
            (reverse("dashboard"), _("Dashboard")),
            (reverse(self.parent_list_url_name), self.parent_list_label),
            (None, _("Stocks")),
        ]
        self._add_bulk_checkout_context(context)
        return context


class InventoryAssignmentListView(ObjectListView):
    """Shared assignment/allocation/consumption list view including recipient-targeted rows."""

    template_name = "inventory/inventory_list.html"
    action_buttons = ()
    assignment_model = None
    item_field_name = ""
    page_title = ""
    parent_list_url_name = ""
    parent_list_label = ""
    section_label = ""

    def get_queryset(self):
        # ADR-0001 4b: recipients see rows targeting their tenant.
        return recipient_assignment_union(
            super().get_queryset(),
            self.assignment_model,
        ).select_related(self.item_field_name, "assigned_holder", "assigned_location", "assigned_asset")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = self.page_title
        context["breadcrumbs"] = [
            (reverse("dashboard"), _("Dashboard")),
            (reverse(self.parent_list_url_name), self.parent_list_label),
            (None, self.section_label),
        ]
        return context


class InventoryListView(LoginRequiredMixin, View):
    def get(self, request, *args, **kwargs):

        target_type = request.GET.get("type")
        if target_type == "accessories" and request.user.has_perm("inventory.view_accessory"):
            return redirect("inventory:accessory_list")
        elif target_type == "consumables" and request.user.has_perm("inventory.view_consumable"):
            return redirect("inventory:consumable_list")
        elif target_type == "components" and request.user.has_perm("inventory.view_component"):
            return redirect("inventory:component_list")

        accessible_url = None
        if request.user.has_perm("inventory.view_component"):
            accessible_url = reverse("inventory:component_list")
        elif request.user.has_perm("inventory.view_accessory"):
            accessible_url = reverse("inventory:accessory_list")
        elif request.user.has_perm("inventory.view_consumable"):
            accessible_url = reverse("inventory:consumable_list")

        if not accessible_url:
            raise PermissionDenied(_("You do not have permission to view inventory."))

        return redirect(accessible_url)


@login_required
def bulk_checkout_inventory(request):
    logger = logging.getLogger(__name__)

    model_name_str = request.POST.get("model_name")
    # Resolve correct permission code
    if model_name_str in ("inventory.accessory", "inventory.accessorystock"):
        perm = "inventory.change_accessory"
    elif model_name_str in ("inventory.consumable", "inventory.consumablestock"):
        perm = "inventory.change_consumable"
    elif model_name_str in ("inventory.component", "inventory.componentstock"):
        perm = "inventory.change_component"
    else:
        return HttpResponseBadRequest(_("Invalid model specified."))

    if not request.user.has_perm(perm):
        return HttpResponseForbidden(_("Permission denied."))
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    object_pks = request.POST.getlist("pk")
    qty_str = request.POST.get("qty", "1")
    notes = request.POST.get("notes", "")

    try:
        qty = int(qty_str)
        if qty <= 0:
            raise ValueError()
    except ValueError:
        messages.error(request, _("Invalid checkout quantity specified."))
        return HttpResponseRedirect(safe_return_url(request, request.META.get("HTTP_REFERER"), "/"))

    if not object_pks:
        messages.error(request, _("No items selected."))
        return HttpResponseRedirect(safe_return_url(request, request.META.get("HTTP_REFERER"), "/"))

    holder_id = request.POST.get("assigned_holder")
    location_id = request.POST.get("assigned_location")
    asset_id = request.POST.get("assigned_asset")

    filled = [t for t in [holder_id, location_id, asset_id] if t]
    if len(filled) == 0:
        messages.error(request, _("You must select either an Asset Holder, a Location, or an Asset."))
        return HttpResponseRedirect(safe_return_url(request, request.META.get("HTTP_REFERER"), "/"))
    if len(filled) > 1:
        messages.error(request, _("Please select only one target (Asset Holder, Location, or Asset)."))
        return HttpResponseRedirect(safe_return_url(request, request.META.get("HTTP_REFERER"), "/"))

    holder = None
    location = None
    asset = None

    if holder_id:
        holder = get_object_or_404(AssetHolder.objects.for_scope(Scope.current()), pk=holder_id)
    elif location_id:
        location = get_object_or_404(Location.objects.for_scope(Scope.current()), pk=location_id)
    elif asset_id:
        asset = get_object_or_404(Asset.objects.for_scope(Scope.current()), pk=asset_id)

    success_count = 0
    failure_count = 0

    if model_name_str in ("inventory.accessory", "inventory.accessorystock"):
        item_model = Accessory
        stock_model = AccessoryStock
    elif model_name_str in ("inventory.consumable", "inventory.consumablestock"):
        item_model = Consumable
        stock_model = ConsumableStock
    else:
        item_model = Component
        stock_model = ComponentStock

    with transaction.atomic():
        if model_name_str in ("inventory.accessory", "inventory.consumable", "inventory.component"):
            # Catalog page checkouts: requires from_location
            from_location_id = request.POST.get("from_location")
            if not from_location_id:
                messages.error(request, _("No source location specified."))
                return HttpResponseRedirect(safe_return_url(request, request.META.get("HTTP_REFERER"), "/"))
            from_location = get_object_or_404(Location.objects.for_scope(Scope.current()), pk=from_location_id)

            for pk in object_pks:
                try:
                    # Per-item savepoint: a database error confined to one item must not
                    # poison the outer PostgreSQL transaction for the remaining items.
                    with transaction.atomic():
                        item = item_model.objects.for_scope(Scope.current()).get(pk=pk)
                        checkout_inventory_item(
                            item=item,
                            qty=qty,
                            holder=holder,
                            location=location,
                            asset=asset,
                            user=request.user,
                            notes=notes,
                            source_location=from_location,
                        )
                    success_count += 1
                # broad except: task-isolation: one failed item must not abort the reviewed batch
                except Exception as ex:
                    failure_count += 1
                    logger.error(
                        "Bulk checkout failed for model=%s pk=%s tenant_id=%s actor_id=%s exception_type=%s",
                        item_model.__name__,
                        pk,
                        getattr(holder, "tenant_id", None),
                        request.user.pk,
                        type(ex).__name__,
                    )
                    messages.error(request, _("Failed to check out item %(pk)s.") % {"pk": pk})

        elif model_name_str in ("inventory.accessorystock", "inventory.consumablestock", "inventory.componentstock"):
            # Stocks page checkouts: from_location determined per stock record
            for pk in object_pks:
                try:
                    with transaction.atomic():
                        stock = stock_model.objects.for_scope(Scope.current()).get(pk=pk)
                        item = getattr(stock, item_model.__name__.lower())
                        checkout_inventory_item(
                            item=item,
                            qty=qty,
                            holder=holder,
                            location=location,
                            asset=asset,
                            user=request.user,
                            notes=notes,
                            source_location=stock.location,
                        )
                    success_count += 1
                # broad except: task-isolation: one failed stock row must not abort the reviewed batch
                except Exception as ex:
                    failure_count += 1
                    logger.error(
                        "Bulk checkout failed for model=%s pk=%s tenant_id=%s actor_id=%s exception_type=%s",
                        stock_model.__name__,
                        pk,
                        getattr(holder, "tenant_id", None),
                        request.user.pk,
                        type(ex).__name__,
                    )
                    messages.error(request, _("Failed to check out stock item."))

    if success_count > 0:
        messages.success(
            request,
            ngettext(
                "Successfully checked out %(count)s item.",
                "Successfully checked out %(count)s items.",
                success_count,
            )
            % {"count": success_count},
        )

    redirect_url = reverse("inventory:inventory_list")
    if model_name_str in ("inventory.accessory", "inventory.accessorystock"):
        redirect_url = reverse("inventory:accessory_list")
    elif model_name_str in ("inventory.consumable", "inventory.consumablestock"):
        redirect_url = reverse("inventory:consumable_list")
    elif model_name_str in ("inventory.component", "inventory.componentstock"):
        redirect_url = reverse("inventory:component_list")

    return HttpResponseRedirect(safe_return_url(request, request.META.get("HTTP_REFERER"), redirect_url))

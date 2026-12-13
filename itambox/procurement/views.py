import json
import logging
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.mixins import PermissionRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.forms import formset_factory
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views import View

from assets.models import Asset, AssetRequest, AssetTagSequence
from core.managers import Scope
from itambox.views.generic import ObjectDeleteView, ObjectDetailView, ObjectEditView, ObjectListView
from itambox.views.generic.authorization import SecuredObjectActionMixin
from itambox.views.generic.service_views import SimplePostView
from procurement.models import FulfillmentLink

from .filters import ContractFilterSet, PurchaseOrderFilterSet
from .forms import (
    AssetProvisionForm,
    BaseAssetProvisionFormSet,
    ContractFilterForm,
    ContractForm,
    PurchaseOrderFilterForm,
    PurchaseOrderForm,
    PurchaseOrderLineForm,
    ReceiveLineFormSet,
)
from .models import Contract, PurchaseOrder, PurchaseOrderLine
from .services import (
    approve_purchase_order,
    cancel_purchase_order,
    link_asset_request_to_purchase_order,
    order_purchase_order,
    receive_purchase_order,
    reopen_purchase_order,
)
from .tables import ContractTable, PurchaseOrderTable

logger = logging.getLogger(__name__)


class PurchaseOrderListView(ObjectListView):
    queryset = PurchaseOrder.objects.select_related("supplier", "destination_location")
    filterset = PurchaseOrderFilterSet
    filterset_form = PurchaseOrderFilterForm
    table = PurchaseOrderTable
    template_name = "procurement/purchaseorder_list.html"
    permission_required = "procurement.view_purchaseorder"


class PurchaseOrderDetailView(ObjectDetailView):
    queryset = PurchaseOrder.objects.all()
    template_name = "procurement/purchaseorder_detail.html"
    permission_required = "procurement.view_purchaseorder"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        lines = self.object.lines.all()
        context["lines"] = lines
        context["line_form"] = PurchaseOrderLineForm()

        # Calculate total value of the PO
        total_value = Decimal("0.00")
        for line in lines:
            if line.unit_price and line.qty_ordered:
                total_value += line.unit_price * line.qty_ordered
        context["total_value"] = total_value

        # Fetch linked fulfillment links

        context["fulfillment_links"] = (
            FulfillmentLink.objects.for_scope(Scope.current())
            .filter(purchase_order_line__purchase_order=self.object)
            .select_related("asset_request", "purchase_order_line")
        )

        return context


class PurchaseOrderEditView(ObjectEditView):
    queryset = PurchaseOrder.objects.all()
    model_form = PurchaseOrderForm
    permission_required = "procurement.change_purchaseorder"

    def get_initial(self):
        initial = super().get_initial()
        if "from_request" in self.request.GET:
            try:
                from_request_id = int(self.request.GET.get("from_request"))
            except (TypeError, ValueError) as exc:
                raise Http404(_("Invalid Asset Request identifier.")) from exc

            asset_request = AssetRequest.objects.for_scope(Scope.current()).filter(pk=from_request_id).first()
            if asset_request is not None:
                if not self.request.user.has_perm("assets.fulfill_assetrequest", asset_request):
                    raise PermissionDenied(_("You do not have permission to fulfill this Asset Request."))
                loc = asset_request.assigned_location or asset_request.source_location
                if loc:
                    initial["destination_location"] = loc.pk
        return initial

    def add_success_message(self, message):
        if getattr(self, "_defer_success_message", False):
            self._deferred_success_message = message
            return
        super().add_success_message(message)

    def form_valid(self, form):
        is_creating = self.get_object() is None
        self._defer_success_message = is_creating and "from_request" in self.request.GET
        self._deferred_success_message = None
        linked_request_id = None
        if is_creating:
            form.instance.created_by = self.request.user
        try:
            with transaction.atomic():
                response = super().form_valid(form)
                if is_creating and "from_request" in self.request.GET:
                    from_request_id = self.request.GET.get("from_request")
                    link_asset_request_to_purchase_order(
                        self.object,
                        from_request_id,
                        user=self.request.user,
                    )
                    linked_request_id = int(from_request_id)
        except ValidationError as exc:
            form.add_error(None, exc)
            return self.form_invalid(form)
        if self._deferred_success_message is not None:
            super().add_success_message(self._deferred_success_message)
        if linked_request_id is not None:
            messages.success(
                self.request,
                _(
                    "Linked Purchase Order to Asset Request #%(pk)s and transitioned request status "
                    "to Awaiting Procurement."
                )
                % {"pk": linked_request_id},
            )
        return response


class PurchaseOrderDeleteView(ObjectDeleteView):
    queryset = PurchaseOrder.objects.all()
    permission_required = "procurement.delete_purchaseorder"
    default_return_url = "procurement:purchaseorder_list"


_PO_CHANGE_PERMISSION = "procurement.change_purchaseorder"


def _writable_purchase_orders():
    """Purchase orders in the active scope whose tenant grants ``change_purchaseorder``.

    Aggregate scopes (tenant group, all accessible tenants) reach tenants where the
    caller may hold only a read role, so the ambient permission gate is not enough.
    """
    return PurchaseOrder.objects.for_scope(Scope.current(), required_permission=_PO_CHANGE_PERMISSION)


def _lock_draft_purchase_order(po_pk):
    """Lock the writable PO row; return ``(po, is_draft)`` with the status read under the lock.

    Must run inside ``transaction.atomic()``: the lock serialises line writes against
    the approve/order/cancel transitions, which re-read the status under the same lock.
    """
    po = get_object_or_404(_writable_purchase_orders().select_for_update(of=("self",)), pk=po_pk)
    if po.status != PurchaseOrder.STATUS_DRAFT:
        return po, False
    return po, True


class PurchaseOrderLineAddView(SecuredObjectActionMixin, PermissionRequiredMixin, View):
    permission_required = _PO_CHANGE_PERMISSION
    queryset = PurchaseOrder.objects.all()

    def get_object(self):
        # The permission is anchored at the owning PO's tenant, so aggregate scopes
        # cannot borrow a change role held in a different tenant.
        if getattr(self, "_cached_object", None) is None:
            self._cached_object = get_object_or_404(self.get_queryset(), pk=self.kwargs.get("po_pk"))
        return self._cached_object

    def get(self, request, *args, **kwargs):
        po = get_object_or_404(_writable_purchase_orders(), pk=kwargs.get("po_pk"))
        context = {
            "object": po,
            "lines": po.lines.all(),
            "line_form": PurchaseOrderLineForm(),
        }
        return render(request, "procurement/includes/purchaseorder_lines_container.html", context)

    def post(self, request, *args, **kwargs):
        form = PurchaseOrderLineForm(request.POST)
        with transaction.atomic():
            po, is_draft = _lock_draft_purchase_order(kwargs.get("po_pk"))
            if not is_draft:
                messages.error(request, _("Line items can only be added while the purchase order is in Draft status."))
                return redirect(po.get_absolute_url())
            if form.is_valid():
                line = form.save(commit=False)
                line.purchase_order = po
                # Handle tenant scoping if applicable
                if po.tenant:
                    line.tenant = po.tenant
                line.save()
        if form.is_valid():
            messages.success(request, _("Line item added successfully."))
            form = PurchaseOrderLineForm()
        else:
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, f"{field}: {error}")

        if request.headers.get("HX-Request"):
            context = {
                "object": po,
                "lines": po.lines.all(),
                "line_form": form,
            }
            return render(request, "procurement/includes/purchaseorder_lines_container.html", context)
        return redirect(po.get_absolute_url())


class PurchaseOrderLineDeleteView(ObjectDeleteView):
    queryset = PurchaseOrderLine.objects.all()
    permission_required = "procurement.change_purchaseorder"

    def get_permission_required(self):
        return (self.permission_required,)

    def get_return_url(self, request, obj):
        return obj.purchase_order.get_absolute_url()

    def post(self, request, *args, **kwargs):
        if request.headers.get("HX-Request"):
            obj = self.get_object()
            po = obj.purchase_order
            if po.status != PurchaseOrder.STATUS_DRAFT:
                messages.error(
                    request, _("Line items can only be removed while the purchase order is in Draft status.")
                )
                context = {
                    "object": po,
                    "lines": po.lines.all(),
                    "line_form": PurchaseOrderLineForm(),
                }
                return render(request, "procurement/includes/purchaseorder_lines_container.html", context)
            obj.delete()
            messages.success(request, _("Line item deleted successfully."))
            context = {
                "object": po,
                "lines": po.lines.all(),
                "line_form": PurchaseOrderLineForm(),
            }
            return render(request, "procurement/includes/purchaseorder_lines_container.html", context)
        return super().post(request, *args, **kwargs)


def _parse_line_values(data):
    """Return ``(qty_ordered, unit_price)`` from a line edit submission, or ``None`` when invalid.

    A blank price means "no price". Decimal accepts NaN and Infinity, which no price can be.
    """
    try:
        qty_ordered = int(data.get("qty_ordered", 1))
        raw_price = (data.get("unit_price") or "").strip()
        unit_price = Decimal(raw_price) if raw_price else None
    except (ValueError, InvalidOperation):
        return None
    if qty_ordered < 1:
        return None
    if unit_price is not None and (not unit_price.is_finite() or unit_price < 0):
        return None
    return qty_ordered, unit_price


def _writable_purchase_order_line(pk):
    """A live line whose parent PO sits in a tenant granting ``change_purchaseorder``."""
    line = get_object_or_404(PurchaseOrderLine.objects.for_scope(Scope.current()), pk=pk)
    get_object_or_404(_writable_purchase_orders(), pk=line.purchase_order_id)
    return line


class PurchaseOrderLineEditView(SecuredObjectActionMixin, PermissionRequiredMixin, View):
    permission_required = _PO_CHANGE_PERMISSION
    queryset = PurchaseOrder.objects.all()

    def get_object(self):
        if getattr(self, "_cached_object", None) is None:
            line = get_object_or_404(PurchaseOrderLine.objects.for_scope(Scope.current()), pk=self.kwargs.get("pk"))
            self._cached_object = get_object_or_404(self.get_queryset(), pk=line.purchase_order_id)
        return self._cached_object

    def get(self, request, *args, **kwargs):
        line = _writable_purchase_order_line(kwargs.get("pk"))
        po = line.purchase_order
        context = {
            "object": po,
            "lines": po.lines.all(),
            "line_form": PurchaseOrderLineForm(),
            "editing_line_id": line.pk,
        }
        return render(request, "procurement/includes/purchaseorder_lines_container.html", context)

    def post(self, request, *args, **kwargs):
        line = _writable_purchase_order_line(kwargs.get("pk"))
        values = _parse_line_values(request.POST)
        with transaction.atomic():
            po, is_draft = _lock_draft_purchase_order(line.purchase_order_id)
            if is_draft and values is not None:
                line.qty_ordered, line.unit_price = values
                line.save()
        return self._render_post_result(request, po, is_draft, values)

    def _render_post_result(self, request, po, is_draft, values):
        if not is_draft:
            messages.error(request, _("Line items can only be edited while the purchase order is in Draft status."))
            context = {
                "object": po,
                "lines": po.lines.all(),
                "line_form": PurchaseOrderLineForm(),
            }
            return render(request, "procurement/includes/purchaseorder_lines_container.html", context)

        if values is None:
            messages.error(request, _("Enter a whole quantity of at least 1 and a unit price that is not negative."))
        else:
            messages.success(request, _("Line item updated successfully."))

        context = {
            "object": po,
            "lines": po.lines.all(),
            "line_form": PurchaseOrderLineForm(),
        }
        return render(request, "procurement/includes/purchaseorder_lines_container.html", context)


class PurchaseOrderReceiveView(SimplePostView):
    queryset = PurchaseOrder.objects.all()
    permission_required = "procurement.receive_purchaseorder"

    def perform_action(self, obj, request):
        return {"url": reverse("procurement:purchaseorder_receive_form", kwargs={"pk": obj.pk})}

    def _htmx_success_response(self, obj, result):
        response = HttpResponse(status=204)
        response["HX-Redirect"] = result["url"]
        return response

    def get_success_redirect(self, obj, result):
        if result and "url" in result:
            return redirect(result["url"])
        return super().get_success_redirect(obj, result)


class PurchaseOrderTransitionView(SimplePostView):
    def _htmx_success_response(self, obj, result):
        response = HttpResponse(status=204)
        response["HX-Redirect"] = obj.get_absolute_url()
        messages.success(self.request, result.get("message", _("Action completed successfully.")))
        return response


class PurchaseOrderApproveView(PurchaseOrderTransitionView):
    queryset = PurchaseOrder.objects.all()
    permission_required = "procurement.approve_purchaseorder"

    def perform_action(self, obj, request):
        return approve_purchase_order(obj, user=request.user, request=request)


class PurchaseOrderOrderView(PurchaseOrderTransitionView):
    queryset = PurchaseOrder.objects.all()
    permission_required = "procurement.change_purchaseorder"

    def perform_action(self, obj, request):
        return order_purchase_order(obj, user=request.user, request=request)


class PurchaseOrderCancelView(PurchaseOrderTransitionView):
    queryset = PurchaseOrder.objects.all()
    permission_required = "procurement.change_purchaseorder"

    def perform_action(self, obj, request):
        return cancel_purchase_order(obj, user=request.user, request=request)


class PurchaseOrderReopenView(PurchaseOrderTransitionView):
    queryset = PurchaseOrder.objects.all()
    permission_required = "procurement.change_purchaseorder"

    def perform_action(self, obj, request):
        return reopen_purchase_order(obj, user=request.user, request=request)


class PurchaseOrderReceiveFormView(ObjectDetailView):
    queryset = PurchaseOrder.objects.all()
    template_name = "procurement/purchaseorder_receive.html"
    permission_required = "procurement.receive_purchaseorder"

    def get_permission_required(self):
        return (self.permission_required,)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        po = self.get_object()

        # Bind the receipt-state snapshot into this rendered form: each submission carries its
        # own copy of the state it was prepared against, and processing never regenerates it
        # (a second render would otherwise silently revalidate an older, replayed submission).
        context["expected_received_json"] = json.dumps({str(line.pk): line.qty_received for line in po.lines.all()})

        # Prepare initial data for Step 1 formset
        initial_data = []
        outstanding_lines = []
        for line in po.lines.all():
            if line.qty_outstanding > 0:
                initial_data.append({"line_id": line.pk, "qty_to_receive": line.qty_outstanding})
                outstanding_lines.append(line)

        formset = ReceiveLineFormSet(initial=initial_data)

        context["formset"] = formset
        context["lines_and_forms"] = list(zip(outstanding_lines, formset, strict=False))
        context["step"] = "1"
        return context

    def post(self, request, *args, **kwargs):
        po = self.get_object()
        self.object = po
        if request.POST.get("step", "1") == "2":
            return self._post_provisioning_step(request, po)
        return self._post_quantities_step(request, po)

    @staticmethod
    def _line_or_none(po, form):
        """The order line a submitted form row points at, or None when the row names no valid line."""
        try:
            line_id = form["line_id"].value()
            if line_id:
                return po.lines.get(pk=int(line_id))
            return None
        except (ValueError, PurchaseOrderLine.DoesNotExist):
            return None

    @staticmethod
    def _provision_formset_class(extra):
        return formset_factory(AssetProvisionForm, formset=BaseAssetProvisionFormSet, extra=extra)

    @staticmethod
    def _snapshot_json(expected_received):
        return json.dumps({str(pk): qty for pk, qty in expected_received.items()})

    def _post_provisioning_step(self, request, po):
        """Step 2 (asset provisioning): book the receipt, or re-render the form with errors."""
        line_quantities = request.session.get("receive_po_quantities", {})
        line_quantities = {int(k): int(v) for k, v in line_quantities.items()}
        # The snapshot travels with this form submission; the service refuses the
        # submission if any line moved on since it was prepared (replay protection).
        expected_received = self._parse_expected_received(request)

        # Count the total number of physical assets being received to initialize the formset correctly
        total_assets = 0
        for lid, qty in line_quantities.items():
            line = po.lines.get(pk=lid)
            if line.asset_type:
                total_assets += qty

        formset = self._provision_formset_class(total_assets)(request.POST)
        if formset.is_valid():
            return self._receive_and_redirect(
                request,
                po,
                line_quantities,
                formset.cleaned_data,
                expected_received,
                _("Stock received and assets provisioned successfully."),
                clear_session=True,
            )

        # Render step 2 again with errors
        lines_info = [self._line_or_none(po, form) for form in formset]
        context = self.get_context_data(object=po)
        context["formset"] = formset
        context["lines_info"] = list(zip(lines_info, formset, strict=False))
        context["step"] = "2"
        # Keep this operation's submitted snapshot: a corrected submission stays bound
        # to the state it was prepared against and is refused if that state moved on.
        context["expected_received_json"] = self._snapshot_json(expected_received)
        return render(request, "procurement/purchaseorder_receive_step2.html", context)

    def _post_quantities_step(self, request, po):
        """Step 1 (quantities): receive stock directly, hand over to step 2, or show errors."""
        formset = ReceiveLineFormSet(request.POST)
        if not formset.is_valid():
            # Step 1 invalid, render again with errors
            outstanding_lines = [self._line_or_none(po, form) for form in formset]
            context = self.get_context_data(object=po)
            context["formset"] = formset
            context["lines_and_forms"] = list(zip(outstanding_lines, formset, strict=False))
            context["step"] = "1"
            return render(request, "procurement/purchaseorder_receive.html", context)

        line_quantities = {}
        for form in formset:
            line_quantities[form.cleaned_data["line_id"]] = form.cleaned_data["qty_to_receive"]

        # The snapshot travels with this form submission; processing never regenerates
        # it from the database, so a replayed submission is refused.
        line_expected = self._parse_expected_received(request)

        # Check if any asset lines are being received
        step2_initial = self._asset_tag_previews(po, line_quantities)
        if not step2_initial:
            # Call receiving service directly (only non-asset inventory items)
            return self._receive_and_redirect(
                request, po, line_quantities, None, line_expected, _("Stock received successfully.")
            )

        # Save quantities for step 2; the receipt-state snapshot travels with each
        # form submission instead of a shared session slot.
        request.session["receive_po_quantities"] = line_quantities

        step2_formset = self._provision_formset_class(len(step2_initial))(initial=step2_initial)
        lines_info = [po.lines.get(pk=init_data["line_id"]) for init_data in step2_initial]

        context = self.get_context_data(object=po)
        context["formset"] = step2_formset
        context["lines_info"] = list(zip(lines_info, step2_formset, strict=False))
        context["step"] = "2"
        # Carry this operation's snapshot into the step-2 form so its own submission
        # stays bound to the same prepared state.
        context["expected_received_json"] = self._snapshot_json(line_expected)
        return render(request, "procurement/purchaseorder_receive_step2.html", context)

    @staticmethod
    def _asset_tag_previews(po, line_quantities):
        """Initial step-2 rows (one per physical asset, with a tag preview); empty without asset lines."""
        step2_initial = []
        for lid, qty in line_quantities.items():
            if qty > 0:
                line = po.lines.get(pk=lid)
                if line.asset_type:
                    # Generate asset tag previews
                    dummy_asset = Asset(tenant=po.tenant, asset_type=line.asset_type)
                    seq = AssetTagSequence.resolve_sequence_for_asset(dummy_asset)
                    for i in range(qty):
                        tag_preview = f"{seq.prefix}{seq.next_value + i:0{seq.zero_padding}d}"
                        step2_initial.append(
                            {"line_id": line.pk, "asset_tag": tag_preview, "name": str(line.asset_type)}
                        )
        return step2_initial

    def _receive_and_redirect(
        self, request, po, line_quantities, asset_details, expected_received, success_message, *, clear_session=False
    ):
        """Book the receipt and report the outcome. Unexpected errors propagate and are logged by Django."""
        try:
            receive_purchase_order(po, line_quantities, asset_details, expected_received=expected_received)
        except ValidationError as exc:
            # The service's own refusals (stale snapshot, over-receipt, wrong status) are written for users.
            messages.error(request, _("Error receiving purchase order: %(error)s") % {"error": " ".join(exc.messages)})
        except IntegrityError:
            # The step-2 form checks active assets only, but asset tags stay reserved by deleted
            # ones, and a concurrent receipt can claim a tag or serial between validation and save.
            # The database is the last line; the receipt has rolled back.
            logger.warning("Receipt for purchase order %s refused by a database constraint", po.pk, exc_info=True)
            messages.error(
                request,
                _(
                    "Nothing was received: an asset tag or serial number is already in use. Asset tags stay "
                    "reserved by deleted assets. Change the values and submit again."
                ),
            )
        else:
            if clear_session:
                request.session.pop("receive_po_quantities", None)
            messages.success(request, success_message)
        return redirect(po.get_absolute_url())

    def _parse_expected_received(self, request):
        """The receipt-state snapshot a receipt submission itself carries.

        The snapshot is bound into every rendered form, so a submission always carries the
        state it was prepared against: a later render, another tab, or another order can
        never revalidate an older, replayed submission, and processing never regenerates
        the snapshot from the database.
        """
        try:
            raw = request.POST.get("expected_received", "")
            state = json.loads(raw) if raw else {}
            return {int(key): int(value) for key, value in state.items()}
        except (AttributeError, TypeError, ValueError):
            return {}


# ---------------------------------------------------------------------------
# Contract views
# ---------------------------------------------------------------------------


class ContractListView(ObjectListView):
    queryset = Contract.objects.select_related("supplier")
    filterset = ContractFilterSet
    filterset_form = ContractFilterForm
    table = ContractTable
    template_name = "procurement/contract_list.html"
    permission_required = "procurement.view_contract"


class ContractDetailView(ObjectDetailView):
    queryset = Contract.objects.all()
    template_name = "procurement/contract_detail.html"
    permission_required = "procurement.view_contract"

    def get_object_display(self, obj):
        return f"{obj.contract_number}: {obj.name}"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        contract = self.object
        context["covered_assets"] = contract.assets.select_related("asset_type", "tenant")
        return context


class ContractEditView(ObjectEditView):
    queryset = Contract.objects.all()
    model_form = ContractForm
    permission_required = "procurement.change_contract"


class ContractDeleteView(ObjectDeleteView):
    queryset = Contract.objects.all()
    permission_required = "procurement.delete_contract"
    default_return_url = "procurement:contract_list"

    def get_object_display(self):
        return f"{self.object.contract_number}: {self.object.name}"

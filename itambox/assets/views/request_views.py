from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.shortcuts import redirect, render
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from django.views import View

from assets import filters, tables
from assets.choices import RequestStatusChoices
from assets.forms.request_forms import (
    AssetReceiveFormSet,
    AssetRequestActionForm,
    AssetRequestForm,
    AssetRequestManualCompletionForm,
)
from assets.models import Asset, AssetRequest, AssetTagSequence, StatusLabel
from assets.services.request_authorization import can_asset_request_action, is_self_service_claim
from assets.services.request_fulfillment import (
    get_request_fulfillment_evidence,
    manually_complete_request,
    request_fulfillment_labels,
)
from assets.services.requests import (
    approve_asset_request,
    bulk_receive_asset_requests,
    cancel_asset_request,
    claim_asset_request,
    deny_asset_request,
    resolve_requests_for_bulk_receipt,
)
from core.managers import Scope
from itambox.panels import Panel
from itambox.views.generic import (
    ObjectDetailView,
    ObjectEditView,
    ObjectListView,
)
from itambox.views.generic.service_views import GenericTransactionView, SimplePostView
from organization.rbac import build_accessible_tenant_permissions_map
from procurement.models import FulfillmentLink, PurchaseOrderLine


def _request_action_tenant_ids(user):
    """Return tenants where the user may approve or fulfill asset requests."""
    if not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        return set()

    permission_map = build_accessible_tenant_permissions_map(user)
    request_permissions = {"assets.approve_assetrequest", "assets.fulfill_assetrequest"}
    return {
        tenant_id
        for tenant_id, (permissions, _valid_until) in permission_map.items()
        if request_permissions.intersection(permissions)
    }


# --- Asset Request Views ---


class RequestListView(ObjectListView):
    # select_related the FKs the table renderers touch (render_item reads
    # component/accessory/consumable; render_requested_for reads assigned_target =
    # assigned_user/assigned_location/assigned_asset) to avoid an N+1 per row.
    queryset = AssetRequest.objects.select_related(
        "requester",
        "asset_type",
        "asset",
        "responded_by",
        "component",
        "accessory",
        "consumable",
        "assigned_user",
        "assigned_location",
        "assigned_asset",
    )
    filterset = filters.AssetRequestFilterSet
    filterset_form = None
    table = tables.AssetRequestTable
    template_name = "assets/requests/assetrequest_list.html"
    action_buttons = ("add",)

    def has_permission(self):
        self._has_model_view_permission = super().has_permission()
        return self._has_model_view_permission or bool(_request_action_tenant_ids(self.request.user))

    def get_scope_permissions(self, model):
        # Approvers and fulfillers reach this list without the model view
        # permission, so their tenants must survive the scope intersection.
        return (
            f"{model._meta.app_label}.view_{model._meta.model_name}",
            "assets.approve_assetrequest",
            "assets.fulfill_assetrequest",
        )

    def get_queryset(self):
        qs = super().get_queryset().filter(parent__isnull=True)
        user = self.request.user
        if user.is_staff and getattr(self, "_has_model_view_permission", False):
            return qs
        return qs.filter(Q(requester_id=user.pk) | Q(tenant_id__in=_request_action_tenant_ids(user)))

    def get_table(self):
        table = super().get_table()
        table.fulfillment_labels = request_fulfillment_labels([row.record for row in table.paginated_rows])
        return table

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        page_requests = [row.record for row in context["table"].paginated_rows]
        context["asset_request_bulk_receive_available"] = self._bulk_receive_available(page_requests)
        return context

    def _bulk_receive_available(self, page_requests):
        """Toolbar availability from the per-target decision only.

        An objectless ``has_perm("assets.fulfill_assetrequest")`` fails closed in
        the All-accessible scope, where the aggregate scope rejects ambient
        transaction permissions, even though the endpoint accepts the target.
        Approved groups stay selectable because the endpoint expands them into
        their approved request units.
        """
        candidates = [req for req in page_requests if req.status == RequestStatusChoices.APPROVED]
        group_ids = [req.pk for req in candidates if req.is_group]
        group_units = {}
        if group_ids:
            units = AssetRequest.objects.for_scope(Scope.current()).filter(
                parent_id__in=group_ids,
                status=RequestStatusChoices.APPROVED,
                is_group=False,
                deleted_at__isnull=True,
            )
            for unit in units:
                group_units.setdefault(unit.parent_id, []).append(unit)
        for req in candidates:
            if not can_asset_request_action(self.request.user, req, "bulk_receive"):
                continue
            if not req.is_group:
                if req.asset_id is None:
                    return True
                continue
            if any(
                can_asset_request_action(self.request.user, unit, "bulk_receive")
                for unit in group_units.get(req.pk, [])
            ):
                return True
        return False


class RequestDetailView(ObjectDetailView):
    queryset = AssetRequest.objects.select_related("requester", "asset_type", "asset", "responded_by")
    template_name = "assets/requests/assetrequest_detail.html"
    panels = [
        Panel("Asset Request Details", ["requester", "asset_type", "asset", "status", "request_date"]),
        Panel("Decision & Response Details", ["responded_by", "response_date", "response_notes"]),
        Panel("Requester Notes", ["notes"], position="right"),
    ]

    def has_permission(self):
        if super().has_permission():
            return True
        request_obj = self.get_object()
        return can_asset_request_action(self.request.user, request_obj, "approve") or can_asset_request_action(
            self.request.user, request_obj, "fulfill"
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["claim_is_self_service"] = is_self_service_claim(self.request.user, self.object)
        if self.object.is_group:
            scope = Scope.current()
            children = list(
                AssetRequest.objects.for_scope(scope)
                .filter(parent=self.object)
                .select_related("requester", "asset_type", "asset", "responded_by")
            )
            visible_lines = PurchaseOrderLine.objects.for_scope(scope)
            links_by_request = {child.pk: [] for child in children}
            # unscoped-objects: constrained to already-scoped children and visible_lines
            for link in FulfillmentLink.objects.filter(
                asset_request__in=children, purchase_order_line__in=visible_lines
            ).select_related("purchase_order_line__purchase_order"):
                links_by_request[link.asset_request_id].append(link)
            for child in children:
                child.visible_fulfillment_links = links_by_request[child.pk]
            context["asset_request_children"] = children
            context["asset_request_fulfillment_links"] = [
                link for child in children for link in child.visible_fulfillment_links
            ]
            labels = request_fulfillment_labels([self.object, *children])
        else:
            context["asset_request_children"] = []
            context["asset_request_fulfillment_links"] = list(
                self.object.fulfillment_links.select_related("purchase_order_line__purchase_order")
            )
            labels = request_fulfillment_labels([self.object])
        context["fulfillment_label"] = labels[self.object.pk]
        context["asset_request_fulfillment_labels"] = labels
        evidence = get_request_fulfillment_evidence(self.object)
        context["fulfillment_evidence"] = evidence
        context["fulfillment_method"] = evidence.get("method") if evidence else None
        return context

    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        if user.is_staff:
            return qs
        return qs.filter(Q(requester_id=user.pk) | Q(tenant_id__in=_request_action_tenant_ids(user)))


class RequestCreateView(ObjectEditView):
    queryset = AssetRequest.objects.all()
    model_form = AssetRequestForm
    template_name = "assets/requests/assetrequest_form.html"
    default_return_url = "assets:request_list"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["request"] = self.request
        return kwargs

    def form_valid(self, form):
        form.instance.requester = self.request.user
        qty = form.cleaned_data.get("qty") or 1
        asset_type = form.instance.asset_type
        if asset_type and qty > 1:
            with transaction.atomic():
                # Create the parent group request
                form.instance.qty = qty
                form.instance.is_group = True
                response = super().form_valid(form)

                # Create the individual child requests
                for _i in range(qty):
                    req = AssetRequest(
                        tenant=form.instance.tenant,
                        requester=self.request.user,
                        asset_type=asset_type,
                        qty=1,
                        parent=form.instance,
                        assigned_user=form.instance.assigned_user,
                        assigned_location=form.instance.assigned_location,
                        assigned_asset=form.instance.assigned_asset,
                        notes=form.instance.notes,
                    )
                    req._skip_duplicate_check = True
                    req.save()
            return response
        else:
            return super().form_valid(form)

    def alter_obj(self, obj, request, url_args, url_kwargs):
        obj.requester = request.user
        return obj


class RequestApproveView(GenericTransactionView):
    permission_required = "assets.approve_assetrequest"
    queryset = AssetRequest.objects.filter(status=RequestStatusChoices.PENDING)
    model_form = AssetRequestActionForm
    template_name = "assets/requests/assetrequest_approve.html"
    service_callable = approve_asset_request
    success_message = "Asset request approved successfully."

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["request_instance"] = self.get_object()
        return kwargs

    def get_service_kwargs(self, form):
        return {
            "allocated_asset": form.cleaned_data.get("allocated_asset"),
            "allocated_location": form.cleaned_data.get("allocated_location"),
            "qty": form.cleaned_data.get("qty"),
            "response_notes": form.cleaned_data.get("response_notes"),
        }


class RequestDenyView(GenericTransactionView):
    permission_required = "assets.approve_assetrequest"
    queryset = AssetRequest.objects.filter(status=RequestStatusChoices.PENDING)
    model_form = AssetRequestActionForm
    template_name = "assets/requests/assetrequest_deny.html"
    service_callable = deny_asset_request
    success_message = "Asset request denied."

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["request_instance"] = self.get_object()
        return kwargs

    def get_service_kwargs(self, form):
        return {"response_notes": form.cleaned_data.get("response_notes")}


class RequestCancelView(SimplePostView):
    # Self-authorizing: the requester may cancel their own request; everyone else
    # needs staff/approve_assetrequest. The per-object ownership check lives in
    # perform_action, so opt out of the static permission gate (fail-closed base).
    permission_required = ()
    queryset = AssetRequest.objects.all()

    def perform_action(self, obj, request):
        cancel_asset_request(obj, request.user)
        return {"message": _("Asset request cancelled successfully.")}


class RequestClaimView(SimplePostView):
    # Self-authorizing: the requester / assigned user may claim; everyone else
    # needs staff/fulfill_assetrequest. Ownership check is in perform_action, so
    # opt out of the static permission gate (fail-closed base).
    permission_required = ()
    queryset = AssetRequest.objects.all()

    def perform_action(self, obj, request):
        count = claim_asset_request(obj, request.user, request=request)
        return {
            "message": ngettext(
                "Claimed %(count)d item.",
                "Claimed %(count)d items.",
                count,
            )
            % {"count": count}
        }


class RequestMarkFulfilledView(GenericTransactionView):
    # Self-authorizing: requires staff/fulfill_assetrequest, checked in
    # perform_action. Opt out of the static permission gate (fail-closed base).
    permission_required = ()
    queryset = AssetRequest.objects.all()
    model_form = AssetRequestManualCompletionForm
    template_name = "assets/requests/assetrequest_mark_fulfilled.html"
    service_callable = manually_complete_request
    success_message = _("Request manually completed: no handover booked.")
    hx_redirect_on_success = True

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs.pop("instance", None)
        return kwargs

    def get_service_kwargs(self, form):
        return {
            "reason": form.cleaned_data["reason"],
            "confirmed_no_handover": form.cleaned_data["confirmed_no_handover"],
        }

    def dispatch(self, request, *args, **kwargs):
        request_obj = self.get_object()
        if not can_asset_request_action(request.user, request_obj, "mark_fulfilled"):
            raise PermissionDenied(_("You do not have permission to mark this request as fulfilled."))
        return super().dispatch(request, *args, **kwargs)


class RequestBulkReceiveView(LoginRequiredMixin, View):
    # No ambient ``assets.fulfill_assetrequest`` guard: an objectless transaction
    # permission is rejected in the All-accessible scope, which made this endpoint
    # unreachable there. Authorization now rests on the per-target
    # ``bulk_receive`` decision (fail-closed) for every selected request and every
    # expanded child, matching the cancel/claim/mark-fulfilled views.
    def get(self, request, *args, **kwargs):
        return redirect("assets:request_list")

    def _render_formset(self, request, formset, requests_data):
        context = {
            "title": _("Bulk Stock Receipt & Allocation"),
            "formset": formset,
            "requests_data": requests_data,
        }
        return render(request, "assets/requests/bulk_receive.html", context)

    def _render_formset_errors(self, request, formset):
        requests_data = []
        for form in formset:
            try:
                request_id = int(form["request_id"].value())
                req = (
                    AssetRequest.objects.for_scope(Scope.current())
                    .filter(pk=request_id, deleted_at__isnull=True)
                    .first()
                )
            except (TypeError, ValueError):
                req = None
            requests_data.append((req, form))
        return self._render_formset(request, formset, requests_data)

    def _render_initial_formset(self, request, requests_qs):
        initial_data = []
        type_tag_seqs = {}
        # Sequence resolution walks a multi-tier fallback chain per call; memoize it
        # per (tenant, category) — the only inputs the chain looks at — so a batch
        # costs one resolution per distinct key instead of per row (#1322).
        sequence_cache = {}
        # One deployable status lookup for the whole batch instead of one per row.
        deployable_status = StatusLabel.objects.filter(type="deployable").first()
        for req in requests_qs:
            if not req.asset_type:
                continue
            cache_key = (req.tenant_id, req.asset_type.category_id)
            if cache_key not in sequence_cache:
                dummy_asset = Asset(tenant=req.tenant, asset_type=req.asset_type)
                sequence_cache[cache_key] = AssetTagSequence.resolve_sequence_for_asset(dummy_asset)
            seq = sequence_cache[cache_key]
            next_tag = ""
            if seq:
                if seq.pk not in type_tag_seqs:
                    type_tag_seqs[seq.pk] = (seq, seq.next_value)
                seq_obj, current_val = type_tag_seqs[seq.pk]
                next_tag = f"{seq_obj.prefix}{current_val:0{seq_obj.zero_padding}d}"
                type_tag_seqs[seq.pk] = (seq_obj, current_val + 1)

            initial_data.append(
                {
                    "request_id": req.pk,
                    "asset_tag": next_tag,
                    "name": str(req.asset_type),
                    "status": deployable_status.pk if deployable_status else None,
                    "location": req.assigned_location.pk
                    if req.assigned_location
                    else (req.source_location.pk if req.source_location else None),
                }
            )

        formset = AssetReceiveFormSet(initial=initial_data)
        # strict=False: a request without an asset type intentionally produces no
        # formset row, so the two sequences may legitimately differ in length.
        return self._render_formset(request, formset, list(zip(requests_qs, formset, strict=False)))

    def _process_valid_formset(self, request, formset):
        try:
            bulk_receive_asset_requests([form.cleaned_data for form in formset], request.user)
            messages.success(request, _("Stock received and allocated; awaiting handover."))
            return redirect("assets:request_list")
        except PermissionDenied:
            raise
        # broad except: render-degrade: report a failed receipt batch instead of failing the page
        except Exception as error:
            messages.error(request, _("Error processing bulk receipt: %(error)s") % {"error": error})
            return self._render_formset_errors(request, formset)

    def post(self, request, *args, **kwargs):
        if "form-TOTAL_FORMS" in request.POST:
            formset = AssetReceiveFormSet(request.POST)
            if formset.is_valid():
                return self._process_valid_formset(request, formset)
            return self._render_formset_errors(request, formset)

        request_ids = request.POST.getlist("pk") or request.GET.getlist("pk")
        if not request_ids:
            messages.warning(request, _("No requests selected for bulk receipt."))
            return redirect("assets:request_list")

        try:
            requests_qs = resolve_requests_for_bulk_receipt(request_ids, request.user)
        except ValidationError as error:
            messages.error(request, "; ".join(str(message) for message in error.messages))
            return redirect("assets:request_list")
        if not requests_qs:
            messages.warning(request, _("None of the selected requests are in Approved status."))
            return redirect("assets:request_list")
        return self._render_initial_formset(request, requests_qs)

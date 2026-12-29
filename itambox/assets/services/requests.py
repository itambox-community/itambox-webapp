"""Asset request workflow services: approve, deny, cancel, claim, and bulk receive."""

from __future__ import annotations

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from assets.choices import RequestStatusChoices
from assets.models import Asset, AssetAssignment, AssetRequest
from assets.services import checkout_asset
from assets.services.request_authorization import can_asset_request_action, is_self_service_claim
from assets.services.request_fulfillment import (
    checkout_transaction_reference,
    claim_fulfillment_scope,
    complete_request_from_checkout,
)
from core.managers import Scope
from inventory.services import checkout_inventory_item
from procurement.services import lock_unit_fulfillment_links, release_fulfillment_links


def _claim_handover_note(actor, req) -> str:
    """Audit note for a recorded claim handover.

    A self-service actor claims their own request; a scoped fulfilment actor
    records the handover on the target's behalf.
    """
    if is_self_service_claim(actor, req):
        return f"Self-service claim for approved Request #{req.pk}"
    return f"Fulfillment handover for approved Request #{req.pk}"


def _apply_approval_allocations(request_instance, kwargs):
    asset = kwargs.get("allocated_asset")
    if asset:
        if not asset.is_requestable:
            raise ValidationError(_("Allocated asset '%(name)s' is not marked as requestable.") % {"name": asset.name})
        if not asset.is_issuable:
            raise ValidationError(_("The selected asset is not available for issuance."))
        if request_instance.asset_type and asset.asset_type != request_instance.asset_type:
            raise ValidationError(_("Allocated asset does not match the requested asset type."))
        request_instance.asset = asset

    qty = kwargs.get("qty")
    if (request_instance.component or request_instance.accessory or request_instance.consumable) and qty is not None:
        if qty <= 0:
            raise ValidationError(_("Quantity must be greater than zero."))
        if qty > request_instance.qty:
            raise ValidationError(_("Quantity cannot exceed requested quantity."))
        request_instance.qty = qty

    allocated_location = kwargs.get("allocated_location")
    if allocated_location:
        request_instance.source_location = allocated_location
    return allocated_location


@transaction.atomic
def approve_asset_request(request_instance, user, request=None, **kwargs):
    request_instance = AssetRequest.objects.for_scope(Scope.current()).select_for_update().get(pk=request_instance.pk)
    if request_instance.status != RequestStatusChoices.PENDING:
        raise ValidationError(_("Only pending requests can be approved."))

    allocated_location = _apply_approval_allocations(request_instance, kwargs)

    request_instance.status = RequestStatusChoices.APPROVED
    request_instance.responded_by = user
    request_instance.response_date = timezone.now()
    request_instance.response_notes = kwargs.get("response_notes", "")
    request_instance.save()

    if request_instance.is_group:
        for child in request_instance.sub_requests.filter(status=RequestStatusChoices.PENDING):
            child.status = RequestStatusChoices.APPROVED
            child.responded_by = user
            child.response_date = timezone.now()
            child.response_notes = request_instance.response_notes
            if allocated_location:
                child.source_location = allocated_location
            child.save()

    return request_instance


@transaction.atomic
def deny_asset_request(request_instance, user, request=None, **kwargs):
    request_instance = AssetRequest.objects.for_scope(Scope.current()).select_for_update().get(pk=request_instance.pk)
    if request_instance.status != RequestStatusChoices.PENDING:
        raise ValidationError(_("Only pending requests can be denied."))

    request_instance.status = RequestStatusChoices.DENIED
    request_instance.responded_by = user
    request_instance.response_date = timezone.now()
    request_instance.response_notes = kwargs.get("response_notes", "")
    request_instance.save()

    if request_instance.is_group:
        for child in request_instance.sub_requests.filter(status=RequestStatusChoices.PENDING):
            child.status = RequestStatusChoices.DENIED
            child.responded_by = user
            child.response_date = timezone.now()
            child.response_notes = request_instance.response_notes
            child.save()

    return request_instance


def cancel_asset_request(request_instance, user):
    """Cancel a pending/approved/procurement request and release unconsumed procurement links."""
    if not can_asset_request_action(user, request_instance, "cancel"):
        raise PermissionDenied(_("You do not have permission to cancel this request."))

    with transaction.atomic():
        # Deterministic global lock order: the unit's fulfilment links first, then the
        # request rows (the same relative order as the receipt path), so a concurrent
        # cancellation and receiving cannot deadlock.
        candidate_unit_ids = [request_instance.pk]
        if request_instance.is_group:
            candidate_unit_ids.extend(
                request_instance.sub_requests.exclude(
                    status__in=[RequestStatusChoices.CANCELLED, RequestStatusChoices.FULFILLED]
                ).values_list("pk", flat=True)
            )
        lock_unit_fulfillment_links(candidate_unit_ids)

        obj = AssetRequest.objects.for_scope(Scope.current()).select_for_update().get(pk=request_instance.pk)
        if obj.status not in [
            RequestStatusChoices.PENDING,
            RequestStatusChoices.APPROVED,
            RequestStatusChoices.PROCUREMENT,
        ]:
            raise ValidationError(_("Only pending, approved, or procurement requests can be cancelled."))

        if (
            obj.status == RequestStatusChoices.APPROVED
            and obj.asset
            and obj.asset.assignments.filter(is_active=True).exists()
        ):
            raise ValidationError(_("Cannot cancel a request that has already initiated active physical checkout."))

        obj.status = RequestStatusChoices.CANCELLED
        obj.save()

        cancelled_units = [obj]
        if obj.is_group:
            for child in (
                obj.sub_requests.select_for_update()
                .exclude(status__in=[RequestStatusChoices.CANCELLED, RequestStatusChoices.FULFILLED])
                .order_by("request_date", "pk")
            ):
                child.status = RequestStatusChoices.CANCELLED
                child.save()
                cancelled_units.append(child)

        # Unconsumed procurement links close with the cancelled units; received-quantity
        # attribution stays recorded on the soft-deleted rows and the PO line is untouched.
        release_fulfillment_links(cancelled_units)

    return obj


def _claim_units(obj):
    if obj.is_group:
        all_children = list(
            AssetRequest.objects.for_scope(Scope.current())
            .select_for_update()
            .filter(
                parent_id=obj.pk,
                tenant_id=obj.tenant_id,
                deleted_at__isnull=True,
            )
            .order_by("pk")
        )
        open_children = [
            child
            for child in all_children
            if child.status
            not in {
                RequestStatusChoices.FULFILLED,
                RequestStatusChoices.DENIED,
                RequestStatusChoices.CANCELLED,
            }
        ]
        if any(child.status != RequestStatusChoices.APPROVED for child in open_children):
            raise ValidationError(_("Every open request unit must be approved before claiming."))
        requests_to_claim = [child for child in open_children if child.status == RequestStatusChoices.APPROVED]
        if not requests_to_claim:
            raise ValidationError(_("No open request unit is available to claim."))
        return requests_to_claim
    return [obj]


def _checkout_asset_unit(req, user, request, holder, location, asset_target):
    existing_assignment_ids = set(
        AssetAssignment.objects.for_scope(Scope.current())
        .filter(
            asset_id=req.asset_id,
            is_active=True,
        )
        .values_list("pk", flat=True)
    )
    checkout_result = checkout_asset(
        asset=req.asset,
        holder=holder,
        location=location,
        asset_target=asset_target,
        user=user,
        request=request,
        notes=_claim_handover_note(user, req),
    )
    if checkout_result is None:
        raise ValidationError(_("Checkout did not return a recorded handover."))
    assignments = (
        AssetAssignment.objects.for_scope(Scope.current())
        .filter(
            asset_id=req.asset_id,
            is_active=True,
            checked_out_by_id=user.pk,
        )
        .exclude(pk__in=existing_assignment_ids)
    )
    if holder is not None:
        assignments = assignments.filter(assigned_user_id=holder.pk)
    if location is not None:
        assignments = assignments.filter(assigned_location_id=location.pk)
    if asset_target is not None:
        assignments = assignments.filter(assigned_asset_id=asset_target.pk)
    if assignments.count() != 1:
        raise ValidationError(_("Checkout did not return a unique recorded handover."))
    assignment = assignments.get()
    return checkout_transaction_reference(assignment)


def _checkout_unit(req, user, request):
    holder = req.assigned_user
    location = req.assigned_location
    asset_target = req.assigned_asset

    if not holder and not location and not asset_target:
        holder = req.requester.asset_holder_profiles.filter(tenant=req.tenant).first()
        if not holder:
            raise ValidationError(_("Requester does not have an active Asset Holder profile to assign the asset to."))

    inventory_item = req.component or req.accessory or req.consumable
    with claim_fulfillment_scope(req.pk):
        if inventory_item:
            checkout_result = checkout_inventory_item(
                inventory_item,
                req.qty,
                holder=holder,
                location=location,
                asset=asset_target,
                source_location=req.source_location,
                user=user,
                request=request,
                notes=_claim_handover_note(user, req),
            )
            transaction_ref = checkout_transaction_reference(
                checkout_result,
                quantity=req.qty,
                expected_item=inventory_item,
            )
            completed_asset = None
        else:
            transaction_ref = _checkout_asset_unit(req, user, request, holder, location, asset_target)
            completed_asset = req.asset

        complete_request_from_checkout(
            req,
            actor=user,
            transactions=[transaction_ref],
            request=request,
            asset=completed_asset,
        )


def claim_asset_request(request_instance, user, request=None) -> int:
    """Claim an approved request (or approved group units) and return claimed item count."""
    if not can_asset_request_action(user, request_instance, "claim"):
        raise PermissionDenied(_("You do not have permission to claim this asset."))

    with transaction.atomic():
        obj = (
            AssetRequest.objects.for_scope(Scope.current())
            .select_for_update()
            .get(
                pk=request_instance.pk,
                tenant_id=request_instance.tenant_id,
                deleted_at__isnull=True,
            )
        )

        if obj.status != RequestStatusChoices.APPROVED:
            raise ValidationError(_("Only approved requests can be claimed."))

        requests_to_claim = _claim_units(obj)

        # First validate all units before creating any checkout side effect.
        for req in requests_to_claim:
            is_inventory = req.component or req.accessory or req.consumable
            if not is_inventory and not req.asset:
                raise ValidationError(_("No asset has been allocated to this request."))

        for req in requests_to_claim:
            _checkout_unit(req, user, request)

        if (
            obj.is_group
            and not obj.sub_requests.filter(
                deleted_at__isnull=True,
            )
            .exclude(
                status__in=[
                    RequestStatusChoices.FULFILLED,
                    RequestStatusChoices.DENIED,
                    RequestStatusChoices.CANCELLED,
                ]
            )
            .exists()
        ):
            obj.status = RequestStatusChoices.FULFILLED
            obj.response_date = timezone.now()
            obj.responded_by = user
            obj.response_notes = (
                f"{(obj.response_notes or '').strip()}\nGroup fulfilled from request-unit handovers.".strip()
            )
            obj.save(update_fields=["status", "response_date", "responded_by", "response_notes"])

    return len(requests_to_claim)


def _require_bulk_receive_permission(user, requests):
    for req in requests:
        if not can_asset_request_action(user, req, "bulk_receive"):
            raise PermissionDenied(_("You do not have permission to receive stock for one or more selected requests."))


def _validated_request_ids(request_ids):
    # Malformed or repeated selections are input errors, not authorization
    # failures: they surface as a visible message instead of a 403 page.
    try:
        ids = [int(request_id) for request_id in request_ids]
    except (TypeError, ValueError):
        raise ValidationError(_("One or more selected requests are invalid.")) from None
    if len(set(ids)) != len(ids):
        raise ValidationError(_("A request can appear only once in a bulk receipt."))
    return ids


def get_authorized_requests_for_bulk_receive(request_ids, user, *, lock=False):
    ids = _validated_request_ids(request_ids)
    # unscoped-objects: per-target can_asset_request_action enforces fail-closed tenant boundaries (403 vs 404)
    queryset = AssetRequest.objects.filter(pk__in=ids, deleted_at__isnull=True)
    if lock:
        # No select_related() here: the nullable FKs would turn into outer joins,
        # and PostgreSQL rejects FOR UPDATE over the nullable side of an outer
        # join. Related rows are loaded on access inside the transaction.
        requests = list(queryset.select_for_update())
    else:
        requests = list(
            queryset.select_related(
                "asset_type",
                "asset_type__category",
                "asset_type__manufacturer",
                "requester",
                "asset",
                "assigned_location",
                "source_location",
                "tenant",
            )
        )
    if len(requests) != len(ids):
        raise PermissionDenied(_("You do not have access to one or more selected requests."))
    requests_by_id = {req.pk: req for req in requests}
    ordered_requests = [requests_by_id[request_id] for request_id in ids]
    _require_bulk_receive_permission(user, ordered_requests)
    return ordered_requests


def resolve_requests_for_bulk_receipt(request_ids, user):
    selected_requests = get_authorized_requests_for_bulk_receive(request_ids, user)
    approved_requests = [req for req in selected_requests if req.status == RequestStatusChoices.APPROVED]
    selected_ids = {req.pk for req in selected_requests}
    group_ids = [req.pk for req in approved_requests if req.is_group]
    child_requests = list(
        AssetRequest.objects.for_scope(Scope.current())
        .filter(parent_id__in=group_ids, deleted_at__isnull=True)
        .select_related(
            "asset_type",
            "asset_type__category",
            "asset_type__manufacturer",
            "requester",
            "asset",
            "assigned_location",
            "source_location",
            "tenant",
        )
    )
    _require_bulk_receive_permission(user, child_requests)
    return [req for req in approved_requests if not req.is_group] + [
        req
        for req in child_requests
        if req.status == RequestStatusChoices.APPROVED and not req.is_group and req.pk not in selected_ids
    ]


def _validate_receipt_item(req, cleaned_data):
    if req.status != RequestStatusChoices.APPROVED:
        raise ValidationError(_("Only approved requests can be received."))
    if req.is_group:
        raise ValidationError(_("Receive each group request unit separately; a group is not an allocatable asset."))
    if req.asset_id:
        raise ValidationError(_("This request already has an allocated asset."))
    location = cleaned_data["location"]
    supplier = cleaned_data["supplier"]
    if location and location.tenant_id != req.tenant_id:
        raise ValidationError(_("The selected location belongs to another tenant."))
    supplier_tenant_id = getattr(supplier, "tenant_id", None)
    if supplier_tenant_id is not None and supplier_tenant_id != req.tenant_id:
        raise ValidationError(_("The selected supplier belongs to another tenant."))


def _allocate_receipt_asset(req, cleaned_data, user):
    asset = Asset.objects.create(
        name=cleaned_data["name"].strip(),
        asset_type=req.asset_type,
        asset_role=req.asset_type.asset_role if req.asset_type else None,
        serial_number=cleaned_data["serial_number"].strip() or "",
        asset_tag=cleaned_data["asset_tag"].strip() or "",
        status=cleaned_data["status"],
        location=cleaned_data["location"],
        supplier=cleaned_data["supplier"],
        order_number=cleaned_data["order_number"].strip() or "",
        purchase_cost=cleaned_data["purchase_cost"],
        purchase_date=cleaned_data["purchase_date"] or timezone.now().date(),
        tenant=req.tenant,
    )
    req.asset = asset
    req.status = RequestStatusChoices.APPROVED
    req.responded_by = user
    req.response_date = timezone.now()
    req.save()
    return asset


@transaction.atomic
def bulk_receive_asset_requests(cleaned_items, user):
    """Validate, create, and allocate received stock assets for approved requests atomically."""
    request_ids = [item["request_id"] for item in cleaned_items]
    receipt_requests = get_authorized_requests_for_bulk_receive(request_ids, user, lock=True)
    for req, cleaned_data in zip(receipt_requests, cleaned_items, strict=True):
        _validate_receipt_item(req, cleaned_data)
    return [
        _allocate_receipt_asset(req, cleaned_data, user)
        for req, cleaned_data in zip(receipt_requests, cleaned_items, strict=True)
    ]

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from core.managers import Scope

if TYPE_CHECKING:
    pass


from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.translation import gettext_lazy as _

from core.context import (
    get_current_request_id,
)
from inventory.services import checkout_inventory_item, validate_checkout_targets
from licenses.models import LicenseSeatAssignment
from licenses.services import checkout_license

from ..choices import StatusTypeChoices
from ..models import Asset, StatusLabel
from .assignments import checkout_asset


def _kit_hardware_selection(kit_items, selected_assets):
    """Validate the operator's explicit device selection per hardware row.

    ``selected_assets`` maps ``KitItem.pk`` to ``Asset.pk`` and must cover
    every hardware row of this kit exactly once; stock-only kits pass an empty
    or omitted mapping. Returns a normalized ``{item_pk: asset_pk}`` mapping.
    Malformed payloads (non-mapping, or keys/values that are not plain ints)
    are rejected.
    """
    if selected_assets is None:
        selected_assets = {}
    if not isinstance(selected_assets, Mapping):
        raise ValidationError(_("The kit hardware selection is invalid."))

    selections = {}
    for key, value in selected_assets.items():
        if isinstance(key, bool) or isinstance(value, bool):
            raise ValidationError(_("The kit hardware selection is invalid."))
        if not isinstance(key, int) or not isinstance(value, int):
            raise ValidationError(_("The kit hardware selection is invalid."))
        selections[key] = value

    hardware_pks = {item.pk for item in kit_items if item.asset_type}
    if set(selections) - hardware_pks:
        raise ValidationError(_("The kit hardware selection contains entries that are not hardware rows."))
    for item in kit_items:
        if item.asset_type and item.pk not in selections:
            raise ValidationError(_("Select an asset for hardware item '%(item)s'.") % {"item": item})
    if len(set(selections.values())) != len(selections):
        raise ValidationError(_("Each hardware item must use a different device."))
    return selections


def _check_kit_hardware_eligibility(asset, item, target_tenant_id):
    """Reject a selected device that no longer matches the operator's pick."""
    if asset.asset_type_id != item.asset_type_id:
        raise ValidationError(_("The selected asset does not match hardware item '%(item)s'.") % {"item": item})
    if target_tenant_id is not None and asset.tenant_id != target_tenant_id:
        raise ValidationError(_("The selected asset belongs to another tenant than the checkout target."))
    if not asset.is_issuable:
        raise ValidationError(_("The selected asset is not available for issuance."))


def _lock_kit_hardware(kit_items, selections, target_tenant_id):
    """Lock every selected device and revalidate it under the row locks.

    Locks are taken in a deterministic pk order. A device that went away, was
    retargeted, reassigned or left the deployable state between form render and
    submit is rejected here — never silently substituted, and never silently
    auto-checked-in from its current assignment.
    """
    locked = {}
    for asset_pk in sorted(set(selections.values())):
        try:
            locked[asset_pk] = Asset.objects.for_scope(Scope.current()).select_for_update().get(pk=asset_pk)
        except Asset.DoesNotExist:
            raise ValidationError(_("The selected asset is no longer available.")) from None

    resolved = {}
    for item in kit_items:
        if item.asset_type:
            asset = locked[selections[item.pk]]
            _check_kit_hardware_eligibility(asset, item, target_tenant_id)
            resolved[item.pk] = asset
    return resolved


def _lock_kit_license_pools(kit_items):
    """Lock each kit license pool once in deterministic pk order and confirm a seat is free.

    Repeated license rows of one kit resolve to the same seat target (the
    holder or the first selected device), and a target holds at most one seat
    per license (unique-target constraint) — so the kit's demand per pool is
    exactly one seat. Checking each row against the pool in isolation treated
    repeated rows as separate demand, which overallocated a single-seat pool
    and drove one duplicate seat insert per repeated row into the constraint.
    """
    license_model = next((item.license.__class__ for item in kit_items if item.license_id), None)
    if license_model is None:
        return
    for license_id in sorted({item.license_id for item in kit_items if item.license_id}):
        try:
            lic = license_model.objects.for_scope(Scope.current()).select_for_update().get(pk=license_id)
        except license_model.DoesNotExist:
            raise ValidationError(_("The selected software license is no longer available.")) from None
        if lic.available_seats < 1:
            raise ValidationError(_("No available seats for software license '%(lic)s'.") % {"lic": lic})


def _assign_kit_license_once(item, holder, first_asset, notes, assigned, *, user=None, request=None):
    """Assign one seat per license pool, however often the kit lists it."""
    if item.license_id in assigned:
        return
    assigned.add(item.license_id)
    _assign_kit_license_seat(item, holder, first_asset, notes, user=user, request=request)


def _assign_kit_license_seat(item, holder, first_asset, notes, *, user=None, request=None):
    """Assign one kit license seat via the canonical checkout_license service."""
    if not holder and not first_asset:
        raise ValidationError(
            _("License seat for '%(name)s' must be assigned to either a Holder or an Asset.")
            % {"name": item.license.name}
        )
    if get_current_request_id():
        if holder:
            checkout_license(item.license, assigned_holder=holder, notes=notes, user=user, request=request)
        else:
            checkout_license(item.license, asset=first_asset, notes=notes, user=user, request=request)
        return

    # Context-free test callers have no request/TaskContext for direct _log_change();
    # keep the same duplicate-seat validation without raising on missing audit context.
    duplicate = LicenseSeatAssignment.objects.for_scope(Scope.current()).filter(license=item.license)
    duplicate = duplicate.filter(assigned_holder=holder) if holder else duplicate.filter(asset=first_asset)
    if duplicate.exists():
        raise ValidationError(_("%(target)s already holds a seat on this license.") % {"target": holder or first_asset})
    if holder:
        LicenseSeatAssignment.objects.create(license=item.license, assigned_holder=holder, notes=notes)
    else:
        LicenseSeatAssignment.objects.create(license=item.license, asset=first_asset, notes=notes)


def checkout_kit(
    kit,
    holder=None,
    location=None,
    user=None,
    notes="",
    source_location=None,
    request=None,
    system_authorizations=None,
    selected_assets=None,
    expected_checkin=None,
    checkout_date=None,
    status=None,
    is_loan=False,
    due_date=None,
    **kwargs,
):
    """Check out a whole kit, composing the individual fulfilment operations.

    Hardware rows are fulfilled by ``checkout_asset`` for the explicitly
    selected device (``selected_assets`` maps ``KitItem.pk`` to ``Asset.pk``,
    one distinct device per hardware row); stock families keep using the
    inventory services. Everything runs in one transaction: any component
    failure rolls back assignments, stock, license seats, custody receipts and
    audit rows together, and the scheduled custody notifications are discarded.
    """
    if not holder and not location:
        raise ValidationError(_("Either holder or location must be specified."))
    holder, location, _asset_target = validate_checkout_targets(holder, location, None)
    system_authorizations = system_authorizations or {}

    if is_loan and not due_date:
        raise ValidationError(_("A loan assignment requires a due date."))
    if status is not None and status.type != StatusTypeChoices.DEPLOYED:
        raise ValidationError(_("Status '%(status)s' is not a deployed status label.") % {"status": status})

    in_use_status = status or StatusLabel.objects.filter(type=StatusTypeChoices.DEPLOYED).first()
    if not in_use_status:
        raise ValidationError(_("No 'Deployed' Status Label exists. Configure one first."))

    target_tenant_id = (holder or location).tenant_id

    with transaction.atomic():
        # Materialize the kit's items exactly once, under a row lock, and reuse that
        # snapshot for both selection validation and the allocation pass. Re-reading
        # kit.items for the allocation pass reopened the very TOCTOU window the
        # locking pass exists to close: a kit item added, retargeted or removed by a
        # concurrent transaction between the two SELECTs was allocated without ever
        # being planned (an unplanned asset_type item raised KeyError; an unplanned
        # license item consumed an unchecked seat). of=("self",) locks the kit item
        # rows only: every target FK is nullable, and PostgreSQL rejects FOR UPDATE
        # against the nullable side of an outer join.
        kit_items = list(
            kit.items.select_related(
                "asset_type",
                "accessory",
                "license",
                "consumable",
                "component",
            )
            .select_for_update(of=("self",))
            .order_by("pk")
        )

        # 1. Lock all resources first to prevent race conditions (TOCTOU): the
        # selected devices (revalidated under their row locks) and every license
        # pool the kit consumes.
        selections = _kit_hardware_selection(kit_items, selected_assets)
        selected_hardware = _lock_kit_hardware(kit_items, selections, target_tenant_id)
        _lock_kit_license_pools(kit_items)

        # 2. Perform allocations safely under active locks
        kit_notes = f"Checked out via Kit {kit.name!r}. {notes}"
        first_selected_asset = next(iter(selected_hardware.values()), None)
        license_seats_assigned = set()

        for item in kit_items:
            if item.asset_type:
                # The individual-asset operation owns custody, reservations,
                # lifecycle and loan semantics; the kit only decides which
                # device is allocated.
                checkout_asset(
                    selected_hardware[item.pk],
                    holder=holder,
                    location=location,
                    user=user,
                    request=request,
                    expected_checkin=expected_checkin,
                    notes=kit_notes,
                    checkout_date=checkout_date,
                    status=in_use_status,
                    is_loan=is_loan,
                    due_date=due_date,
                )

            elif item.accessory or item.consumable or item.component:
                stock_item = item.accessory or item.consumable or item.component
                permission = {
                    "Accessory": "inventory.add_accessoryassignment",
                    "Consumable": "inventory.add_consumableassignment",
                    "Component": "inventory.add_componentallocation",
                }[stock_item.__class__.__name__]
                checkout_inventory_item(
                    stock_item,
                    item.qty,
                    holder=holder,
                    location=location,
                    source_location=source_location,
                    user=user,
                    notes=kit_notes,
                    system_authorization=system_authorizations.get(permission),
                )
            elif item.license:
                _assign_kit_license_once(
                    item,
                    holder,
                    first_selected_asset,
                    kit_notes,
                    license_seats_assigned,
                    user=user,
                    request=request,
                )

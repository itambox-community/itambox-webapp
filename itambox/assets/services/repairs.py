from __future__ import annotations

import datetime
from typing import TYPE_CHECKING

from core.managers import Scope

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractBaseUser
    from django.http import HttpRequest


from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.translation import gettext_lazy as _

from core.choices import ObjectChangeActionChoices

from ..models import Asset, AssetAssignment, AssetMaintenance
from .assignments import active_assignment_of, checkin_asset, checkout_asset
from .disposals import dispose_asset

# ─────────────────────────────────────────────────────────────────────────────
# Repair workflow (#644): the repair maintenance anchors the story and issues
# the loaner. There is no separate grouping object.
# ─────────────────────────────────────────────────────────────────────────────

#: The deliberate outcomes an operator may choose when a repair is completed.
REPAIR_ACTION_NONE = "none"
REPAIR_ACTION_RETURN = "return"
REPAIR_ACTION_REPLACE = "replace"
REPAIR_ACTION_CHOICES = (
    (REPAIR_ACTION_NONE, _("Do nothing")),
    (REPAIR_ACTION_RETURN, _("Returned - check the loaner in and hand the asset back")),
    (REPAIR_ACTION_REPLACE, _("Replace permanently - the loaner stays with the holder")),
)


def repair_holder(asset: Asset):
    """The person holding ``asset`` right now, or ``None`` when nobody does (#644).

    A loaner is issued *to somebody*: a unit in the deployable pool or deployed to a
    location has no person to lend to, so the caller fails closed instead of
    inventing a target.
    """
    assignment = asset.active_assignment
    if assignment is None or assignment.assigned_user is None:
        return None
    return assignment.assigned_user


def active_repair_loan(maintenance: "AssetMaintenance", *, lock: bool = False) -> "AssetAssignment | None":
    """The open loaner of a repair maintenance, or ``None`` when none was issued (#644).

    ``lock=True`` re-reads the loan ``FOR UPDATE`` (the loan row only); call it inside
    a transaction that already holds the maintenance lock.
    """
    queryset = AssetAssignment.objects.for_scope(Scope.current()).filter(
        maintenance=maintenance, is_loan=True, is_active=True
    )
    if lock:
        queryset = queryset.select_for_update(of=("self",))
    return queryset.select_related("asset", "assigned_user").first()


def _lock_repair_maintenance(maintenance: "AssetMaintenance") -> "AssetMaintenance":
    """Serialize repair loan operations on one maintenance row (#727).

    The maintenance is the anchor of the repair story, so issuing a loaner and
    completing the repair all take this lock first and re-read their eligibility
    after acquiring it.
    """
    # unscoped: repair flow locks the maintenance row by pk; re-reads eligibility under the lock
    return AssetMaintenance._base_manager.select_for_update().get(pk=maintenance.pk)


def issue_repair_loaner(
    maintenance: "AssetMaintenance",
    loaner: Asset,
    user: AbstractBaseUser | None = None,
    *,
    due_date: datetime.date | None = None,
    notes: str = "",
    request: HttpRequest | None = None,
) -> "AssetAssignment":
    """Check ``loaner`` out to the failed asset's current holder as the loan of this repair (#644).

    The loan is written through ``checkout_asset`` in the same transaction as the
    maintenance it belongs to, so status handling, custody and the audit trail are
    identical to any other checkout; only the link to the repair maintenance is new.

    Fails closed, writing nothing, when the failed asset has no holder to lend to,
    when the loaner belongs to another tenant, when the loaner is the unit under
    repair, or when the loaner is not issuable (already assigned, disposed of, or
    not in a deployable status) - ``checkout_asset`` performs the availability check.
    """
    if maintenance.maintenance_type != AssetMaintenance.MAINTENANCE_TYPE_REPAIR:
        raise ValidationError(_("A loaner can only be issued for a repair maintenance."))
    if maintenance.asset_id == loaner.pk:
        raise ValidationError(_("The unit under repair cannot be issued to itself as a loaner."))
    holder = repair_holder(maintenance.asset)
    if holder is None:
        raise ValidationError(_("The asset has no holder, so no loaner can be issued."))
    if loaner.tenant_id != maintenance.asset.tenant_id:
        raise ValidationError(_("The loaner must belong to the same tenant as the asset."))

    # The expected completion is the loan's default return date: a stand-in is needed
    # until the repair is done.
    resolved_due_date = due_date or maintenance.completion_date
    with transaction.atomic():
        maintenance = _lock_repair_maintenance(maintenance)
        if active_repair_loan(maintenance, lock=True) is not None:
            raise ValidationError(_("This repair already has an open loaner."))
        checkout_asset(
            loaner,
            holder=holder,
            user=user,
            request=request,
            notes=notes or _("Loaner issued for repair maintenance %(maintenance)s") % {"maintenance": maintenance.pk},
            is_loan=True,
            due_date=resolved_due_date,
            maintenance=maintenance,
        )
        return active_repair_loan(maintenance)


def complete_repair(
    maintenance: "AssetMaintenance",
    action: str,
    user=None,
    *,
    request: HttpRequest | None = None,
    disposal_method: str = "",
    disposal_date: datetime.date | None = None,
) -> "AssetAssignment | None":
    """Close the story of a completed repair maintenance (#644).

    Three deliberate outcomes, all reusing the existing lifecycle services:

    * ``return`` - the loaner is checked back in and the repaired unit is checked out
      to the same holder, so responsibility returns to where it was;
    * ``replace`` - the loan is converted into a regular assignment (``is_loan`` and
      ``due_date`` cleared) and, when a ``disposal_method`` is given, the disposal of
      the unit that was under repair is started, linked to the maintenance;
    * ``none`` - nothing is changed; both units stay exactly as they are.

    Nothing is written when the maintenance is not a repair, when it has no open
    loaner, or when any of the reused services refuses (permission and availability
    stay with those services).
    """
    action = action or REPAIR_ACTION_NONE
    if maintenance.maintenance_type != AssetMaintenance.MAINTENANCE_TYPE_REPAIR:
        raise ValidationError(_("Only a repair maintenance can close a repair."))
    if action == REPAIR_ACTION_NONE:
        return None
    if action not in (REPAIR_ACTION_RETURN, REPAIR_ACTION_REPLACE):
        raise ValidationError(_("Unknown repair completion action."))
    with transaction.atomic():
        # Lock first, then read the loan: a competing completion that already
        # closed or converted it leaves nothing open for this caller.
        maintenance = _lock_repair_maintenance(maintenance)
        loan = active_repair_loan(maintenance, lock=True)
        if loan is None:
            raise ValidationError(_("This repair has no open loaner."))
        if action == REPAIR_ACTION_RETURN:
            return _return_repair(maintenance, loan, user=user, request=request)
        return _replace_repair(
            maintenance, loan, user=user, disposal_method=disposal_method, disposal_date=disposal_date
        )


def _return_repair(maintenance, loan, *, user, request) -> "AssetAssignment":
    """Check the loaner in and hand the repaired unit back to the same holder (#644)."""
    holder = loan.assigned_user
    with transaction.atomic():
        checkin_asset(
            loan.asset,
            user=user,
            notes=_("Returned after repair maintenance %(maintenance)s completed.") % {"maintenance": maintenance.pk},
            request=request,
        )
        # The repaired unit may still be recorded as held by that person; close that
        # stale assignment first, so the hand-back is a clean, auditable checkout.
        checkin_asset(
            maintenance.asset,
            user=user,
            notes=_("Returned from repair maintenance %(maintenance)s.") % {"maintenance": maintenance.pk},
            request=request,
        )
        checkout_asset(
            maintenance.asset,
            holder=holder,
            user=user,
            request=request,
            notes=_("Handed back to the holder after repair maintenance %(maintenance)s.")
            % {"maintenance": maintenance.pk},
        )
        return active_assignment_of(maintenance.asset)


def _replace_repair(maintenance, loan, *, user, disposal_method, disposal_date) -> "AssetAssignment":
    """Keep the loaner with the holder and optionally dispose of the repaired unit (#644)."""
    with transaction.atomic():
        loan.snapshot()
        loan.is_loan = False
        loan.due_date = None
        loan._changelog_action = ObjectChangeActionChoices.ACTION_UPDATE
        loan._changelog_message = "Loan converted into a regular assignment (repair replaced permanently)"
        loan.save(update_fields=["is_loan", "due_date", "updated_at"])
        if disposal_method:
            # The disposal service owns the disposal lifecycle: the record, the
            # archived status and the check-in are one atomic operation there.
            dispose_asset(
                maintenance.asset,
                disposal_method=disposal_method,
                disposal_date=disposal_date or datetime.date.today(),
                maintenance=maintenance,
                user=user,
            )
        return loan

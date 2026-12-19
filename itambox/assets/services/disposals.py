from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING

from core.managers import Scope

if TYPE_CHECKING:
    from django.http import HttpRequest


from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from core.choices import ObjectChangeActionChoices

from ..choices import StatusTypeChoices
from ..depreciation import compute_book_value
from ..models import Asset, AssetDisposal, AssetMaintenance, StatusLabel
from ._disposal_guards import _active_disposal_error
from .assignments import checkin_asset

logger = logging.getLogger(__name__)


#: Editable metadata of a disposal record. ``asset`` is deliberately absent: a
#: record's asset identity is immutable.
DISPOSAL_METADATA_FIELDS = (
    "disposal_method",
    "disposal_date",
    "data_sanitization_method",
    "sanitization_certificate",
    "sanitized_by",
    "recipient",
    "proceeds",
    "currency",
    "weee_compliant",
    "maintenance",
    "notes",
)


def disposal_service_payload(data: Mapping) -> dict:
    """Map submitted record values onto the disposal service's keyword arguments.

    One shared mapping keeps the dedicated action, the quick-add/edit form, the
    REST API and the admin from each inventing their own defaults (#496).
    """
    return {
        "disposal_method": data["disposal_method"],
        "disposal_date": data["disposal_date"],
        "data_sanitization_method": data.get("data_sanitization_method") or "none",
        "sanitization_certificate": data.get("sanitization_certificate") or "",
        "sanitized_by": data.get("sanitized_by") or "",
        "recipient": data.get("recipient") or "",
        "proceeds": data.get("proceeds"),
        "currency": data.get("currency") or "",
        "weee_compliant": data.get("weee_compliant") or False,
        "maintenance": data.get("maintenance"),
        "notes": data.get("notes") or "",
    }


def _validate_disposal_proceeds(asset: Asset, proceeds, currency: str) -> None:
    """Proceeds must be non-negative and in the asset's own currency.

    There is no FX source, so a foreign-currency or negative proceeds would
    corrupt the frozen sign-off value / TCO it flows into.
    """
    if proceeds is not None and proceeds < 0:
        raise ValidationError(_("Disposal proceeds cannot be negative."))
    if proceeds is not None and currency and getattr(asset, "currency", None) and currency != asset.currency:
        raise ValidationError(
            _("Disposal proceeds currency must match the asset's currency (no conversion is applied).")
        )


def _disposal_snapshot_value(asset: Asset, disposal: "AssetDisposal"):
    """The asset-side sign-off value of an ACTIVE disposal record (#496).

    Existing semantics, deliberately unchanged (book-value computation stays out
    of scope for #496): recorded proceeds win, otherwise the depreciated residual
    at the disposal date is frozen. Callers must clear ``disposed_at`` /
    ``disposal_value`` first, because compute_book_value() short-circuits to an
    already-frozen value.
    """
    if disposal.proceeds is not None:
        return disposal.proceeds
    return compute_book_value(asset, on_date=disposal.disposal_date) or Decimal("0.00")


def update_asset_disposal(
    disposal: "AssetDisposal",
    user,
    data: Mapping,
    request: HttpRequest | None = None,
) -> "AssetDisposal":
    """Amend the metadata of a disposal record through the one controlled path (#496).

    The asset identity is immutable, cancellation state is never writable here
    (that is ``cancel_asset_disposal``), and the audit trail is retained: the
    record keeps its pk, its evidence and its history.

    While the record is ACTIVE the asset-side snapshot is re-applied with the same
    rule a fresh disposal uses, so the asset cannot silently drift away from its
    own evidence. A cancelled record is history and never touches the asset.
    """
    changes = {name: data[name] for name in DISPOSAL_METADATA_FIELDS if name in data}
    if not changes:
        raise ValidationError(_("No disposal fields were submitted."))

    with transaction.atomic():
        # unscoped: command locks and re-reads the row regardless of soft-delete state; the service authorizes
        # scope itself
        asset = Asset._base_manager.select_for_update().get(pk=disposal.asset_id)
        # unscoped: disposal and reservation evidence includes cancelled and soft-deleted rows; asset scope narrows
        # visibility
        locked = AssetDisposal.all_objects.select_for_update().get(pk=disposal.pk)

        previous_stamp = asset.disposed_at
        locked.snapshot()
        for name, value in changes.items():
            setattr(locked, name, value)
        _validate_disposal_proceeds(asset, locked.proceeds, locked.currency)
        locked.full_clean()
        locked._changelog_action = ObjectChangeActionChoices.ACTION_UPDATE
        locked._changelog_message = "Disposal metadata amended"
        locked.save(update_fields=[*changes, "updated_at"])

        if locked.is_active:
            asset.disposed_at = None
            asset.disposal_value = None
            asset.disposal_value = _disposal_snapshot_value(asset, locked)
            asset.disposed_at = previous_stamp or timezone.now()
            asset._changelog_action = ObjectChangeActionChoices.ACTION_UPDATE
            asset._changelog_message = f"Disposal metadata amended (record {locked.pk})"
            asset.save(update_fields=["disposal_value", "disposed_at", "updated_at"])

    return locked


def dispose_asset(
    asset: Asset,
    disposal_method: str,
    disposal_date,
    data_sanitization_method: str = "none",
    sanitization_certificate: str = "",
    sanitized_by: str = "",
    recipient: str = "",
    proceeds=None,
    currency: str = "",
    weee_compliant: bool = False,
    maintenance: "AssetMaintenance | None" = None,
    notes: str = "",
    user=None,
) -> "AssetDisposal":
    """Record the end-of-life disposal of an asset.

    Creates the ``AssetDisposal`` record, stamps ``disposed_at`` and
    ``disposal_value`` on the ``Asset``, and transitions the asset to an
    *archived* ``StatusLabel``. The archived transition is required: when no
    archived label is configured the call raises a translated ``ValidationError``
    **before** any mutation (no record, no stamp, no auto check-in) - the status
    is never silently left unchanged and no label is created automatically.

    An asset that already owns an ACTIVE disposal record is rejected (#496): a
    record is evidence and is never replaced. Correcting a mistake is an
    explicit cancellation (``cancel_asset_disposal``).

    The whole operation is wrapped in a database transaction; either
    everything succeeds or nothing is written.
    """
    with transaction.atomic():
        # Lock the asset row to prevent concurrent mutations
        # unscoped: command locks and re-reads the row regardless of soft-delete state;
        # tenant visibility is enforced explicitly through for_scope(Scope.current()).
        asset = Asset.all_objects.for_scope(Scope.current()).select_for_update().get(pk=asset.pk)

        # Reject a second disposal while an ACTIVE record exists BEFORE any
        # side effect: the predecessor implementation hard-deleted that record and
        # replaced it, which silently destroyed GDPR/WEEE/SOC2 evidence. Cancelled
        # records are history and do not block a new disposal.
        duplicate_error = _active_disposal_error(asset)
        if duplicate_error is not None:
            raise duplicate_error

        # The archived transition is REQUIRED, not optional: abort
        # atomically before the auto check-in, the record and the asset stamp when the
        # estate has no archived status. Status labels are never created automatically.
        archived_label = StatusLabel.objects.filter(type=StatusTypeChoices.ARCHIVED).first()
        if archived_label is None:
            raise ValidationError(_("No archived status is configured, so the disposal cannot be recorded."))

        # Auto-checkin any active assignment before disposal
        if asset.active_assignment:
            checkin_asset(asset, user=user, notes="Auto-checkin for disposal")
            asset.refresh_from_db()

        disposal = AssetDisposal(
            asset=asset,
            disposal_method=disposal_method,
            disposal_date=disposal_date,
            data_sanitization_method=data_sanitization_method,
            sanitization_certificate=sanitization_certificate,
            sanitized_by=sanitized_by,
            recipient=recipient,
            proceeds=proceeds,
            currency=currency,
            weee_compliant=weee_compliant,
            maintenance=maintenance,
            notes=notes,
        )
        disposal.full_clean()
        try:
            # Nested savepoint: PostgreSQL aborts the enclosing transaction on an
            # IntegrityError, so querying _active_disposal_error() below would raise
            # TransactionManagementError without a savepoint isolating the INSERT.
            with transaction.atomic():
                disposal.save()
        except IntegrityError as exc:
            # A concurrent disposal can win the race between the existence check
            # above and this insert. The conditional unique constraint is the
            # authority for "one active record per asset", so a lost race becomes
            # the same clean rejection — never a database error surfaced to the
            # operator and never a replaced record.
            error = _active_disposal_error(asset)
            if error is None:
                # Some other integrity failure: keep it visible as such.
                raise
            raise error from exc

        # Clear any prior ARCHIVE freeze before recomputing: an asset may still
        # carry the freeze stamped by an earlier archive transition (or by a
        # cancelled disposal), and compute_book_value() short-circuits to that
        # stale frozen value while disposed_at is non-null. Reset both so the
        # residual is recomputed fresh for this disposal date.
        asset.disposed_at = None
        asset.disposal_value = None

        # Proceeds must be non-negative and in the asset's own currency: there is no FX
        _validate_disposal_proceeds(asset, proceeds, currency)

        # Update the asset: stamp disposal fields and transition status. The
        # snapshot rule lives in exactly one place (``_disposal_snapshot_value``)
        # so an amended record cannot drift away from a fresh disposal.
        # Ordering matters: the residual must be computed BEFORE disposed_at is
        # set, because compute_book_value() short-circuits once it is.
        asset.disposal_value = _disposal_snapshot_value(asset, disposal)
        asset.disposed_at = timezone.now()

        if archived_label:
            asset.status = archived_label

        asset._changelog_action = "dispose"
        asset._changelog_message = f"Disposed via {disposal.get_disposal_method_display()} on {disposal_date}"
        asset.save(update_fields=["disposed_at", "disposal_value", "status"])

    return disposal


def cancel_asset_disposal(
    disposal: "AssetDisposal",
    user,
    reason: str,
    request: HttpRequest | None = None,
) -> "AssetDisposal":
    """Cancel an erroneous disposal while preserving its evidence (#496).

    The record keeps its identity, its data-sanitization evidence and its place
    in the disposal history; it gains who cancelled it, when, and why. Nothing is
    hard- or soft-deleted, so the audit trail keeps both the original disposal and
    the correction.

    The asset returns to a *pending* status with the disposal/archival freeze
    cleared, so depreciation re-evaluates through the existing semantics. It is
    never auto-deployed, and no prior assignment or requestability is restored —
    that takes a deliberate follow-up workflow.

    Lock order is asset first, then the disposal row, matching ``dispose_asset``
    so a cancellation and a concurrent disposal serialize instead of racing.
    """
    reason = (reason or "").strip()
    if not reason:
        raise ValidationError(_("A cancellation reason is required."))
    if user is None:
        raise ValidationError(_("A cancellation must record who cancelled it."))

    with transaction.atomic():
        # unscoped: command locks and re-reads the row regardless of soft-delete state; the service authorizes
        # scope itself
        asset = Asset._base_manager.select_for_update().get(pk=disposal.asset_id)
        # unscoped: disposal and reservation evidence includes cancelled and soft-deleted rows; asset scope narrows
        # visibility
        locked = AssetDisposal.all_objects.select_for_update().get(pk=disposal.pk)

        if locked.asset_id != asset.pk:
            # Never mutate a record through the wrong asset's lifecycle.
            raise ValidationError(_("The disposal record does not belong to this asset."))
        if locked.cancelled_at is not None:
            raise ValidationError(_("This disposal has already been cancelled."))

        # Leaving the archived state needs the pending label: abort
        # before the record, the asset and the audit trail are touched. Never create it.
        pending_label = StatusLabel.objects.filter(type=StatusTypeChoices.PENDING).first()
        if pending_label is None:
            raise ValidationError(_("No pending status is configured, so the disposal cannot be cancelled."))

        locked.snapshot()
        locked.cancelled_at = timezone.now()
        locked.cancelled_by = user
        locked.cancellation_reason = reason
        locked._changelog_action = ObjectChangeActionChoices.ACTION_UPDATE
        locked._changelog_message = f"Disposal cancelled: {reason}"
        locked.save(update_fields=["cancelled_at", "cancelled_by", "cancellation_reason", "updated_at"])

        # Order matters: the record is cancelled FIRST, because Asset.clean()
        # refuses to move an asset out of `archived` while an active record exists
        # The cancellation order preserves this invariant.
        asset.disposed_at = None
        asset.disposal_value = None
        update_fields = ["disposed_at", "disposal_value", "updated_at"]
        if pending_label is not None and asset.status_id != pending_label.pk:
            # Existing semantics: archiving is left through archived -> pending
            # only. Never jump straight back to a deployable status.
            asset.status = pending_label
            update_fields.append("status")
        asset._changelog_action = ObjectChangeActionChoices.ACTION_UPDATE
        asset._changelog_message = f"Disposal cancelled (record {locked.pk}): {reason}"
        asset.save(update_fields=update_fields)

    return locked

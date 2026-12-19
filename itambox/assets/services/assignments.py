from __future__ import annotations

import datetime
import logging
from contextlib import contextmanager
from functools import partial
from typing import TYPE_CHECKING

from core.managers import Scope

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractBaseUser
    from django.http import HttpRequest

    from organization.models import AssetHolder, Location


from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from assets.models import AssetReservation, ReservationStatusChoices
from compliance.models import CustodyReceipt, CustodyTemplate
from compliance.registry import signature_providers
from compliance.services import build_custody_sign_url, supersede_pending_receipts
from core.context import (
    get_current_membership,
    get_current_tenant,
    override_current_tenant_scope,
)
from core.models import EmailSettings

from ..choices import StatusTypeChoices
from ..models import Asset, AssetAssignment, AssetMaintenance, StatusLabel
from ._disposal_guards import _assert_no_active_disposal

logger = logging.getLogger(__name__)


@contextmanager
def _asset_status_operation(asset, operation):
    sentinel = object()
    original = getattr(asset, "_asset_status_transition", sentinel)
    asset._asset_status_transition = operation
    try:
        yield
    finally:
        if original is sentinel:
            del asset._asset_status_transition
        else:
            asset._asset_status_transition = original


def _save_asset_status_transition(asset, operation, update_fields):
    """Mark status writes that are owned by checkout or check-in services."""
    with _asset_status_operation(asset, operation):
        asset.save(update_fields=update_fields)


def checkout_asset(
    asset: Asset,
    holder: AssetHolder | None = None,
    location: Location | None = None,
    asset_target: Asset | None = None,
    user: AbstractBaseUser | None = None,
    request: HttpRequest | None = None,
    expected_checkin: datetime.date | None = None,
    notes: str = "",
    checkout_date: datetime.datetime | None = None,
    status: StatusLabel | None = None,
    is_loan: bool = False,
    due_date: datetime.date | None = None,
    maintenance: "AssetMaintenance | None" = None,
    _suppress_custody_receipt: bool = False,
) -> AssetHolder | Location | Asset:
    target = holder or location or asset_target
    if not target:
        raise ValidationError(_("Either holder, location, or asset must be specified."))

    with transaction.atomic():
        # Lock the asset row to prevent concurrent overallocation or state issues
        asset = Asset.objects.for_scope(Scope.current()).select_for_update().get(pk=asset.pk)
        _assert_checkout_target_tenant(asset, holder, location, asset_target)
        _assert_asset_issuable(asset)

        original_status = asset.status
        resolved_status = _resolve_checkout_status(status)
        _assert_no_blocking_reservation(asset, holder)
        update_fields = _apply_checkout_location(asset, holder, location, asset_target)

        assignment_kwargs = {
            "asset": asset,
            "checked_out_by": user,
            "expected_checkin_date": expected_checkin,
            "notes": notes,
            "pre_checkout_status": original_status,
            "is_loan": is_loan,
            "due_date": due_date,
            "maintenance": maintenance,
        }
        assignment_kwargs.update(_assignment_target_kwargs(holder, location, asset_target))

        if checkout_date:
            assignment_kwargs["checked_out_at"] = _normalized_checkout_datetime(checkout_date)

        asset.status = resolved_status
        asset._changelog_action = "checkout"
        asset._changelog_message = f"Checked out to {target}"
        with _asset_status_operation(asset, "checkout"):
            asset.save(update_fields=update_fields)
            assignment = AssetAssignment.objects.create(**assignment_kwargs)

        category = asset.asset_type.category if asset.asset_type else None
        if holder and not _suppress_custody_receipt:
            _issue_custody_receipt(asset, holder, assignment, category, request)

    return target


def _assert_checkout_target_tenant(
    asset: Asset,
    holder: AssetHolder | None,
    location: Location | None,
    asset_target: Asset | None,
) -> None:
    """Refuse a checkout whose winning target belongs to a different tenant than the asset."""
    target = holder or location or asset_target
    if target is not None and hasattr(target, "tenant_id") and target.tenant_id != asset.tenant_id:
        raise ValidationError(_("Assignment target must belong to the same tenant as the asset."))


def _assert_asset_issuable(asset: Asset) -> None:
    """Reject a locked asset that cannot be checked out right now."""
    if not asset.is_issuable:
        # Disposal owns the lifecycle independently of the visible status,
        # including a soft-deleted, uncancelled disposal record.
        _assert_no_active_disposal(asset)
        raise ValidationError(
            _("Cannot check out an asset that is %(status)s.") % {"status": asset.get_status_display()}
        )


def _resolve_checkout_status(status: StatusLabel | None) -> StatusLabel:
    """The status the asset takes on checkout: the explicit one, else the first deployed label."""
    resolved_status = status or StatusLabel.objects.filter(type=StatusTypeChoices.DEPLOYED).first()
    if not resolved_status:
        raise ValidationError(_("No 'Deployed' Status Label exists. Configure one first."))
    return resolved_status


def _assert_no_blocking_reservation(asset: Asset, holder: AssetHolder | None) -> None:
    """Refuse a checkout that an open reservation of another holder blocks.

    While another holder's reservation window is open, the asset may only go to
    the reserved holder; location and asset targets are refused outright, so
    the guard applies to every target type (holder, location, asset). The
    matching reservation rows are locked for the rest of the checkout.
    """
    today = datetime.date.today()
    # unscoped: preserve the reservation row lock for this asset; only live rows block checkout.
    blocking_qs = AssetReservation.all_objects.select_for_update().filter(
        asset=asset,
        deleted_at__isnull=True,
        status__in=[
            ReservationStatusChoices.ACTIVE,
            ReservationStatusChoices.PENDING,
        ],
        start_date__lte=today,
        end_date__gte=today,
    )
    if holder:
        # The reserved holder is the only target allowed through the
        # window; a reservation without a holder has no one to honour, so
        # it blocks every target.
        blocking_qs = blocking_qs.exclude(reserved_for=holder)
    blocking = blocking_qs.first()
    if blocking:
        raise ValidationError(
            _("Asset is reserved for %(holder)s until %(date)s and cannot be checked out to a different holder.")
            % {"holder": blocking.reserved_for, "date": blocking.end_date}
        )


def _apply_checkout_location(
    asset: Asset,
    holder: AssetHolder | None,
    location: Location | None,
    asset_target: Asset | None,
) -> list[str]:
    """Move the asset to its checkout target's location; return the fields to save.

    Exactly one of the targets is acted on, holder first; the caller has
    already refused a checkout without any target.
    """
    if holder:
        # A person assignment changes responsibility, not the base location.
        return ["status"]
    if location:
        asset.location = location
    else:
        asset.location = asset_target.location
    return ["status", "location"]


def _assignment_target_kwargs(
    holder: AssetHolder | None,
    location: Location | None,
    asset_target: Asset | None,
) -> dict:
    """The assignment's single target field, holder first, then location, then asset."""
    if holder:
        return {"assigned_user": holder}
    if location:
        return {"assigned_location": location}
    return {"assigned_asset": asset_target}


def _issue_custody_receipt(asset, holder, assignment, category, request) -> None:
    """Create the custody receipt a holder checkout requires, and request its signature."""
    resolved_template = _resolve_custody_template(holder, category)
    if not (resolved_template and resolved_template.require_acceptance):
        return

    receipt_kwargs = {
        "asset": asset,
        "holder": holder,
        "assignment": assignment,
        "custody_template": resolved_template,
        "signature_provider": resolved_template.signature_provider,
        "eula_text": resolved_template.eula_text,
        "disclaimer": resolved_template.disclaimer,
        "qms_reference": resolved_template.qms_reference,
    }
    receipt = CustodyReceipt.objects.create(**receipt_kwargs)

    if resolved_template.email_signature_request and request:
        _schedule_custody_signature_request(asset, holder, receipt, request)


def _schedule_custody_signature_request(asset, holder, receipt, request) -> None:
    """Send the email signature request link if configured.

    The provider hand-off and the outgoing mail are external side effects: they
    are scheduled for the OUTERMOST commit, so a checkout that later rolls back
    (any failing sibling in a kit) never sends. A mandatory holder address still
    rejects the checkout itself and stays inside the transaction.
    """
    try:
        email_config = EmailSettings.load()
        if email_config and email_config.enabled and email_config.from_address:
            recipient = holder.email
            if not recipient:
                raise ValidationError(_("The holder has no e-mail address."))

            if signature_providers.get(receipt.signature_provider or "local") is None:
                raise LookupError(f"unregistered signature provider {receipt.signature_provider!r}")
            transaction.on_commit(
                partial(
                    _run_scoped_custody_notification,
                    get_current_tenant(),
                    get_current_membership(),
                    asset,
                    receipt,
                    recipient,
                    email_config.from_address,
                    request,
                )
            )
    except ValidationError:
        raise
    # broad except: boundary-isolation: custody notification failure must not roll back assignment
    except Exception as exc:
        logger.error(
            "Custody notification failed for asset_id=%s receipt_id=%s tenant_id=%s actor_id=%s exception_type=%s",
            asset.pk,
            receipt.pk,
            asset.tenant_id,
            getattr(getattr(request, "user", None), "pk", None),
            type(exc).__name__,
        )


def _normalized_checkout_datetime(value):
    """Bind an operator-supplied date to an aware midnight (check-in convention).

    The UI posts ``<input type="date">`` values; ``checked_out_at`` is a
    ``DateTimeField``. Reuse the exact convention ``checkin_asset`` applies to
    its ``checkin_date`` so both directions persist the same instant shape.
    """
    if isinstance(value, datetime.datetime):
        return value
    return timezone.make_aware(datetime.datetime.combine(value, datetime.time.min))


def _resolve_custody_template(holder, category):
    """Pick the custody template for a checkout to ``holder``.

    A template bound to the asset's category always wins over a category-less
    one; within each pass the holder's tenant beats its tenant group, which
    beats a global template (only when global templates are allowed). A
    category-less template is therefore the default for its scope.
    """
    scopes = []
    if holder.tenant:
        scopes.append({"tenant": holder.tenant})
        if holder.tenant.group:
            scopes.append({"tenant_group": holder.tenant.group})
    if getattr(settings, "ALLOW_GLOBAL_CUSTODY_TEMPLATES", True):
        scopes.append({"tenant__isnull": True, "tenant_group__isnull": True})

    category_filters = ([{"category": category}] if category is not None else []) + [{"category__isnull": True}]
    for category_filter in category_filters:
        for scope in scopes:
            # unscoped-objects: template lookup is bounded by the holder's tenant/group scopes built above
            template = (
                CustodyTemplate.objects.filter(is_active=True, **scope, **category_filter)
                .order_by("name", "pk")
                .first()
            )
            if template is not None:
                return template
    return None


def _run_scoped_custody_notification(tenant, membership, asset, receipt, recipient, from_address, request):
    """Run a scheduled custody notification under the scope it was scheduled in.

    ``transaction.on_commit`` callbacks can run after the caller restored its
    request context (in tests, after the capturing context exits), so the tenant
    scope active when the checkout was registered is re-entered around the
    callback — the notification must never observe a different tenant (or none).
    """
    with override_current_tenant_scope(tenant, membership):
        _send_custody_signature_request(asset, receipt, recipient, from_address, request)


def _send_custody_signature_request(asset, receipt, recipient, from_address, request):
    """Send one custody signature request; runs only after the outermost commit.

    Kept as a module-level seam so single-asset and kit checkouts share the
    exact same notification path. The boundary is inform-and-log: once the
    assignment is durable, a notification failure must never surface as a
    checkout failure, no matter which caller committed it.
    """
    try:
        # Always ITAMbox's own signing page: it verifies the holder before any
        # provider is involved, and the provider starts only when they open it.
        sign_url = build_custody_sign_url(request, receipt)
        send_mail(
            subject=_("Asset Acceptance Required: %(name)s (%(tag)s)")
            % {
                "name": asset.name,
                "tag": asset.asset_tag,
            },
            message=_(
                "Custody has been assigned to you:\n\n"
                "  Asset: %(name)s\n"
                "  Asset Tag: %(tag)s\n"
                "  Serial: %(serial)s\n\n"
                "Accept custody using this link:\n%(url)s\n\n"
                "This link expires in 7 days."
            )
            % {
                "name": asset.name,
                "tag": asset.asset_tag,
                "serial": asset.serial_number or "N/A",
                "url": sign_url,
            },
            from_email=from_address,
            recipient_list=[recipient],
            fail_silently=False,
        )
    # broad except: boundary-isolation: custody notification failure must not surface after commit
    except Exception as exc:
        logger.error(
            "Custody notification failed for asset_id=%s receipt_id=%s tenant_id=%s actor_id=%s exception_type=%s",
            asset.pk,
            receipt.pk,
            asset.tenant_id,
            getattr(getattr(request, "user", None), "pk", None),
            type(exc).__name__,
        )


def _assert_checkin_location_tenant(asset: Asset, location: Location | None) -> None:
    """Refuse a check-in destination belonging to a different tenant than the asset."""
    if (
        location is not None
        and asset.tenant_id is not None
        and location.tenant_id is not None
        and location.tenant_id != asset.tenant_id
    ):
        raise ValidationError(_("Check-in location must belong to the same tenant as the asset."))


def _close_active_assignment(active, user, notes, checkin_date) -> None:
    """End ``active`` at check-in: stamp the return, attribute it and persist."""
    active.is_active = False

    today = checkin_date or datetime.date.today()

    if checkin_date:
        dt = datetime.datetime.combine(checkin_date, datetime.time.min)
        active.checked_in_at = timezone.make_aware(dt)
    else:
        active.checked_in_at = timezone.now()

    # Stamp returned_at for loan assignments so is_overdue resolves correctly.
    if active.is_loan and active.returned_at is None:
        active.returned_at = today

    active.checked_in_by = user
    if notes:
        active.notes = (active.notes + "\n" + notes).strip()
    active.save()


def checkin_asset(
    asset: Asset,
    user: AbstractBaseUser | None = None,
    notes: str = "",
    status: StatusLabel | None = None,
    location: Location | None = None,
    checkin_date: datetime.date | None = None,
    request: HttpRequest | None = None,
) -> str | None:
    with transaction.atomic():
        asset = Asset.objects.for_scope(Scope.current()).select_for_update().get(pk=asset.pk)
        _assert_checkin_location_tenant(asset, location)
        active = (
            AssetAssignment.objects.for_scope(Scope.current())
            .select_for_update()
            .filter(asset=asset, is_active=True)
            .first()
        )
        if active:
            target = active.assigned_target
            _close_active_assignment(active, user, notes, checkin_date)

            supersede_pending_receipts(active)

            revert_status = status
            if not revert_status:
                revert_status = active.pre_checkout_status
            if not revert_status:
                revert_status = StatusLabel.objects.filter(type=StatusTypeChoices.DEPLOYABLE).first()

            if revert_status:
                asset.status = revert_status
            # Only overwrite location when a destination was provided; a blank
            # location preserves the recorded base/storage location rather than clearing it.
            if location is not None:
                asset.location = location
            asset._changelog_action = "checkin"
            asset._changelog_message = f"Checked in from {target}"
            _save_asset_status_transition(asset, "checkin", ["status", "location"])

            return f"Checked in from: {target}"
        if asset.location:
            checked_in_from = asset.location
            revert_status = status
            if not revert_status:
                revert_status = StatusLabel.objects.filter(type=StatusTypeChoices.DEPLOYABLE).first()
            if revert_status:
                asset.status = revert_status
            if location is not None:
                asset.location = location
            asset._changelog_action = "checkin"
            asset._changelog_message = f"Checked in from Location: {checked_in_from}"
            _save_asset_status_transition(asset, "checkin", ["status", "location"])
            return f"Checked in from Location: {checked_in_from}"
        return None


def active_assignment_of(asset: Asset, *, is_loan: bool | None = None) -> "AssetAssignment | None":
    """The asset's active assignment, optionally narrowed to loans or non-loans (#644).

    Helper for the repair workflow, which has to name the assignment it just wrote
    through ``checkout_asset`` (that service returns its target, not the row).
    """
    # unscoped-objects: helper filters by an asset the caller already scope-resolved
    queryset = AssetAssignment.objects.filter(asset=asset, is_active=True)
    if is_loan is not None:
        queryset = queryset.filter(is_loan=is_loan)
    return queryset.order_by("-checked_out_at").first()

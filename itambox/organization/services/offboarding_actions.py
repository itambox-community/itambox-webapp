"""Actionable offboarding mutations for one departing AssetHolder (issue #1255).

Every public function validates the submitted primary keys against the current
tenant scope and the holder *inside one atomic transaction* before delegating
each row to the owning domain service. A mismatched, inactive, foreign-holder
or out-of-scope id rejects the whole batch without any partial writes.
"""

from __future__ import annotations

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from assets.models import AssetAssignment
from assets.services import assignments as asset_assignment_services
from compliance import services as compliance_services
from compliance.models import CustodyReceipt
from compliance.services import scope_custody_receipts
from core.managers import Scope
from licenses import services as license_services
from licenses.models import LicenseSeatAssignment
from subscriptions import services as subscription_services
from subscriptions.models import SubscriptionAssignment

from ..models import AssetHolder

CUSTODY_ACTION_CLOSE = "close"
CUSTODY_ACTION_FLAG = "flag"
_CUSTODY_ACTIONS = frozenset({CUSTODY_ACTION_CLOSE, CUSTODY_ACTION_FLAG})


def checkin_asset(*args, **kwargs):
    """Delegate through the source module (keeps delegation patch points stable)."""
    return asset_assignment_services.checkin_asset(*args, **kwargs)


def checkin_license_seat(*args, **kwargs):
    """Delegate through the source module (keeps delegation patch points stable)."""
    return license_services.checkin_license_seat(*args, **kwargs)


def reclaim_subscription_assignment(*args, **kwargs):
    """Delegate through the source module (keeps delegation patch points stable)."""
    return subscription_services.reclaim_subscription_assignment(*args, **kwargs)


def close_pending_custody_receipt(*args, **kwargs):
    """Delegate through the source module (keeps delegation patch points stable)."""
    return compliance_services.close_pending_custody_receipt(*args, **kwargs)


def flag_custody_receipt(*args, **kwargs):
    """Delegate through the source module (keeps delegation patch points stable)."""
    return compliance_services.flag_custody_receipt(*args, **kwargs)


def _normalize_ids(raw_ids, *, field_name: str) -> list[int]:
    """Coerce submitted ids to ints, failing closed on empty or invalid input."""
    if raw_ids is None:
        raw_ids = ()
    if isinstance(raw_ids, (str, int)):
        raw_ids = (raw_ids,)
    normalized: list[int] = []
    for value in raw_ids:
        if value is None or value == "":
            continue
        try:
            pk = int(value)
        except (TypeError, ValueError):
            raise ValidationError(_("Invalid selection in %(field)s.") % {"field": field_name}) from None
        if pk <= 0:
            raise ValidationError(_("Invalid selection in %(field)s.") % {"field": field_name})
        normalized.append(pk)
    if not normalized:
        raise ValidationError(_("No items were selected."))
    return normalized


def _require_exact_match(submitted: list[int], found: list[int], *, message: str) -> None:
    if set(submitted) != set(found):
        raise ValidationError(message)


def bulk_checkin_holder_assets(
    holder: AssetHolder,
    assignment_ids,
    *,
    actor,
    status=None,
    location=None,
    checkin_date=None,
    notes: str = "",
    request=None,
) -> dict[str, object]:
    """Check in a batch of this holder's active asset assignments."""
    submitted_ids = _normalize_ids(assignment_ids, field_name="asset assignments")
    with transaction.atomic():
        rows = list(
            AssetAssignment.objects.for_scope(Scope.current())
            .select_for_update()
            .filter(pk__in=submitted_ids, assigned_user=holder, is_active=True)
            .select_related("asset")
            .order_by("asset_id")
        )
        _require_exact_match(
            submitted_ids,
            [row.pk for row in rows],
            message=_(
                "One or more selected asset assignments are not active assignments for this holder in the active scope."
            ),
        )
        results = []
        for assignment in rows:
            results.append(
                checkin_asset(
                    asset=assignment.asset,
                    user=actor,
                    notes=notes,
                    status=status,
                    location=location,
                    checkin_date=checkin_date,
                    request=request,
                )
            )
    count = len(rows)
    message = ngettext(
        "Checked in %(count)d asset.",
        "Checked in %(count)d assets.",
        count,
    ) % {"count": count}
    return {"checked_in": count, "count": count, "message": message, "results": results}


def bulk_reclaim_holder_seats(
    holder: AssetHolder,
    *,
    license_seat_ids=(),
    subscription_assignment_ids=(),
    actor,
    reason: str = "",
    request=None,
) -> dict[str, object]:
    """Reclaim a batch of license seats and SaaS subscription assignments."""
    license_ids = _normalize_ids(license_seat_ids, field_name="license seats") if license_seat_ids else []
    subscription_ids = (
        _normalize_ids(subscription_assignment_ids, field_name="subscription assignments")
        if subscription_assignment_ids
        else []
    )
    if not license_ids and not subscription_ids:
        raise ValidationError(_("No license seats or subscription assignments were selected."))

    with transaction.atomic():
        license_rows = []
        if license_ids:
            license_rows = list(
                LicenseSeatAssignment.objects.for_scope(Scope.current())
                .select_for_update()
                .filter(pk__in=license_ids, assigned_holder=holder)
                .select_related("license")
                .order_by("pk")
            )
            _require_exact_match(
                license_ids,
                [row.pk for row in license_rows],
                message=_("One or more selected license seats do not belong to this holder in the active scope."),
            )

        subscription_rows = []
        if subscription_ids:
            holder_ct = ContentType.objects.get_for_model(AssetHolder)
            subscription_rows = list(
                SubscriptionAssignment.objects.for_scope(Scope.current())
                .select_for_update()
                .filter(
                    pk__in=subscription_ids,
                    content_type=holder_ct,
                    object_id=holder.pk,
                )
                .select_related("subscription", "content_type")
                .order_by("pk")
            )
            _require_exact_match(
                subscription_ids,
                [row.pk for row in subscription_rows],
                message=_(
                    "One or more selected subscription assignments do not belong to this holder in the active scope."
                ),
            )

        license_kwargs = {"user": actor}
        if request is not None:
            license_kwargs["request"] = request
        for assignment in license_rows:
            checkin_license_seat(assignment, **license_kwargs)
        for assignment in subscription_rows:
            reclaim_subscription_assignment(assignment, user=actor, reason=reason)

    count = len(license_rows) + len(subscription_rows)
    message = ngettext(
        "Reclaimed %(count)d seat or subscription assignment.",
        "Reclaimed %(count)d seats and subscription assignments.",
        count,
    ) % {"count": count}
    return {
        "reclaimed": count,
        "count": count,
        "license_seats": len(license_rows),
        "subscription_assignments": len(subscription_rows),
        "message": message,
    }


def bulk_close_or_flag_holder_custody_receipts(
    holder: AssetHolder,
    receipt_ids,
    *,
    action: str,
    actor,
    reason: str = "",
    request=None,
) -> dict[str, object]:
    """Close (supersede) or flag a batch of this holder's pending custody receipts."""
    if action not in _CUSTODY_ACTIONS:
        raise ValidationError(_("Invalid custody action."))
    submitted_ids = _normalize_ids(receipt_ids, field_name="custody receipts")
    with transaction.atomic():
        queryset = (
            CustodyReceipt.objects.select_for_update(of=("self",))
            .filter(
                pk__in=submitted_ids,
                holder=holder,
                asset__tenant_id=holder.tenant_id,
            )
            .select_related("asset", "holder")
            .order_by("pk")
        )
        if actor is not None:
            queryset = scope_custody_receipts(queryset, user=actor)
        rows = list(queryset)
        _require_exact_match(
            submitted_ids,
            [row.pk for row in rows],
            message=_("One or more selected custody receipts do not belong to this holder in the active scope."),
        )
        for receipt in rows:
            if action == CUSTODY_ACTION_CLOSE:
                close_pending_custody_receipt(receipt, actor=actor, reason=reason)
            else:
                flag_custody_receipt(receipt, actor=actor, note=reason)

    count = len(rows)
    if action == CUSTODY_ACTION_CLOSE:
        message = ngettext(
            "Closed %(count)d pending custody receipt.",
            "Closed %(count)d pending custody receipts.",
            count,
        ) % {"count": count}
    else:
        message = ngettext(
            "Flagged %(count)d pending custody receipt.",
            "Flagged %(count)d pending custody receipts.",
            count,
        ) % {"count": count}
    return {"action": action, "count": count, "message": message, "receipt_ids": [row.pk for row in rows]}

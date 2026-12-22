"""Offboarding readiness: compose a departing person's outstanding obligations.

ITAMbox already tracks every signal that says whether a departing person is
"clear", but it is spread across six apps. This service composes those existing
capabilities into a single, **read-only** report:

- active :class:`~assets.models.AssetAssignment` rows,
- accessory / component / consumable checkouts,
- license seats,
- unaccepted custody receipts and custody signing sessions that are still open,
- open :class:`~assets.models.AssetRequest` rows (requester **and** assigned_user),
- active :class:`~assets.models.AssetReservation` rows,
- subscription assignments,
- active :class:`~organization.models.Membership` rows,
- the person's own login state (:class:`User.is_active`).

The report *lists*; it never mutates. It does not deactivate a user, revoke a
grant, or check anything in — those are the operator's actions, taken from the
links the report provides. Readiness is therefore a truthful "is there
anything left to deal with?" answer, not a claim that offboarding has happened.

This module is a domain service: it imports other apps' *models* (read-only),
which the architecture matrix permits for the domain-service layer. It owns no
presentation.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from datetime import timezone as dt_timezone
from typing import Any, Optional

from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from django.utils import timezone

from assets.choices import RequestStatusChoices
from assets.models import (
    AssetAssignment,
    AssetRequest,
    AssetReservation,
)
from assets.models.choices import ReservationStatusChoices
from compliance.models import CustodyReceipt, CustodySigningSession
from core.managers import Scope
from extras.models import JournalEntry
from inventory.models import (
    AccessoryAssignment,
    ComponentAllocation,
    ConsumableAssignment,
)
from licenses.models import LicenseSeatAssignment
from subscriptions.models import SubscriptionAssignment

from ..models import AssetHolder, Membership

# Open asset-request statuses: in-flight work that has not been fulfilled,
# denied, or cancelled. (FULFILLED / DENIED / CANCELLED are terminal.)
_OPEN_REQUEST_STATUSES = [
    RequestStatusChoices.PENDING,
    RequestStatusChoices.APPROVED,
    RequestStatusChoices.PROCUREMENT,
]

# Open reservation statuses: the exclusion-constraint treats only ACTIVE/PENDING
# rows as occupying the asset, and a reservation is "still active" while its
# window has not fully passed (end_date >= today).
_OPEN_RESERVATION_STATUSES = [
    ReservationStatusChoices.PENDING,
    ReservationStatusChoices.ACTIVE,
]


@dataclass(frozen=True)
class ObligationItem:
    """One outstanding obligation for a departing person.

    :param kind: stable machine slug (e.g. ``"asset_assignment"``).
    :param label: human label for the obligation class.
    :param description: a short, truthful description of this specific item.
    :param url: link to the underlying detail record.
    :param object_pk: the primary key of the underlying record.
    :param model_label: dotted ``"app.Model"`` of the underlying record.
    """

    kind: str
    label: str
    description: str
    url: str
    object_pk: int
    model_label: str


@dataclass
class OffboardingReport:
    """Aggregate, read-only view of a person's outstanding obligations.

    :param holder: the :class:`~organization.models.AssetHolder` in question.
    :param items: the outstanding obligations (may be empty).
    :param user_is_active: the person's login state, or ``None`` when the holder
        has no linked :class:`~users.models.User`. Informational — the report
        does not flip it.
    """

    holder: AssetHolder
    items: list[ObligationItem] = field(default_factory=list)
    user_is_active: Optional[bool] = None

    @property
    def is_clear(self) -> bool:
        """True when there is no outstanding obligation to deal with."""
        return not self.items

    def for_kind(self, kind: str) -> list[ObligationItem]:
        """Return the items of one obligation class."""
        return [item for item in self.items if item.kind == kind]

    def counts(self) -> dict[str, int]:
        """Return ``{kind: count}`` for the non-empty classes."""
        result: dict[str, int] = {}
        for item in self.items:
            result[item.kind] = result.get(item.kind, 0) + 1
        return result


def _holder_user(holder: AssetHolder):
    """The :class:`User` linked to the holder, or ``None``."""
    return holder.user


def _asset_assignment_items(holder: AssetHolder) -> list[ObligationItem]:
    """Active asset assignments handed to this holder."""
    items: list[ObligationItem] = []
    for assignment in (
        AssetAssignment.objects.for_scope(Scope.current())
        .filter(assigned_user=holder, is_active=True)
        .select_related(
            "asset",
        )
    ):
        items.append(
            ObligationItem(
                kind="asset_assignment",
                label="Asset assignment",
                description=f"Assigned asset: {assignment.asset}",
                url=assignment.get_absolute_url(),
                object_pk=assignment.pk,
                model_label="assets.AssetAssignment",
            )
        )
    return items


def _accessory_items(holder: AssetHolder) -> list[ObligationItem]:
    """Accessory checkouts in this holder's name."""
    return [
        ObligationItem(
            kind="accessory_assignment",
            label="Accessory checkout",
            description=f"Checked-out accessory: {item.accessory}",
            url=item.accessory.get_absolute_url(),
            object_pk=item.pk,
            model_label="inventory.AccessoryAssignment",
        )
        for item in AccessoryAssignment.objects.for_scope(Scope.current())
        .filter(assigned_holder=holder)
        .select_related("accessory")
    ]


def _component_items(holder: AssetHolder) -> list[ObligationItem]:
    """Component allocations in this holder's name."""
    return [
        ObligationItem(
            kind="component_allocation",
            label="Component allocation",
            description=f"Allocated component: {item.component}",
            url=item.component.get_absolute_url(),
            object_pk=item.pk,
            model_label="inventory.ComponentAllocation",
        )
        for item in ComponentAllocation.objects.for_scope(Scope.current())
        .filter(assigned_holder=holder)
        .select_related("component")
    ]


def _consumable_items(holder: AssetHolder) -> list[ObligationItem]:
    """Consumable checkouts in this holder's name."""
    return [
        ObligationItem(
            kind="consumable_assignment",
            label="Consumable checkout",
            description=f"Checked-out consumable: {item.consumable}",
            url=item.consumable.get_absolute_url(),
            object_pk=item.pk,
            model_label="inventory.ConsumableAssignment",
        )
        for item in ConsumableAssignment.objects.for_scope(Scope.current())
        .filter(assigned_holder=holder)
        .select_related("consumable")
    ]


def _license_items(holder: AssetHolder) -> list[ObligationItem]:
    """License seats assigned to this holder."""
    return [
        ObligationItem(
            kind="license_seat",
            label="License seat",
            description=f"License seat: {item.license}",
            url=item.get_absolute_url(),
            object_pk=item.pk,
            model_label="licenses.LicenseSeatAssignment",
        )
        for item in LicenseSeatAssignment.objects.for_scope(Scope.current())
        .filter(assigned_holder=holder)
        .select_related("license")
    ]


def _custody_items(holder: AssetHolder) -> list[ObligationItem]:
    """Custody receipts for this holder that have not been accepted yet.

    ``CustodyReceipt`` keeps an intentionally *unscoped* default manager (its
    public bearer-token sign route must resolve a receipt by secret token
    regardless of tenant context). The holder belongs to one tenant, so scope
    on ``asset__tenant`` exactly as the holder detail view does.
    """
    receipts = CustodyReceipt.objects.filter(
        holder=holder,
        asset__tenant=holder.tenant,
        acceptance_status=CustodyReceipt.STATUS_PENDING,
    ).select_related("asset")
    return [
        ObligationItem(
            kind="custody_receipt",
            label="Custody receipt",
            description=f"Unaccepted custody receipt for: {receipt.asset}",
            url=receipt.get_absolute_url(),
            object_pk=receipt.pk,
            model_label="compliance.CustodyReceipt",
        )
        for receipt in receipts
    ]


def _signing_session_items(holder: AssetHolder) -> list[ObligationItem]:
    """Custody signing sessions prepared for this holder that are still open.

    A session is open until it is consumed, canceled, or expired. It is a real
    outstanding item: the operator prepared a handoff for this person and the
    bearer token can still be redeemed. The queryset filter mirrors the model's
    ``is_active`` property in indexable form.
    """
    sessions = (
        CustodySigningSession.objects.for_scope(Scope.current())
        .filter(
            intended_holder=holder,
            consumed_at__isnull=True,
            canceled_at__isnull=True,
            expires_at__gt=timezone.now(),
        )
        .select_related("receipt__asset")
    )
    return [
        ObligationItem(
            kind="custody_signing_session",
            label="Custody signing session",
            description=f"Open signing session for: {session.receipt.asset}",
            url=session.receipt.get_absolute_url(),
            object_pk=session.pk,
            model_label="compliance.CustodySigningSession",
        )
        for session in sessions
    ]


def _request_items(holder: AssetHolder) -> list[ObligationItem]:
    """Open asset requests where this person is the requester *or* the assignee."""
    user = _holder_user(holder)
    qs = AssetRequest.objects.for_scope(Scope.current()).filter(status__in=_OPEN_REQUEST_STATUSES)
    if user is not None:
        qs = qs.filter(Q(requester=user) | Q(assigned_user=holder))
    else:
        qs = qs.filter(assigned_user=holder)
    items: list[ObligationItem] = []
    for request in qs.select_related("asset"):
        role = "requester" if (user is not None and request.requester_id == user.pk) else "assigned user"
        items.append(
            ObligationItem(
                kind="asset_request",
                label="Asset request",
                description=f"Open asset request ({role}): {request}",
                url=request.get_absolute_url(),
                object_pk=request.pk,
                model_label="assets.AssetRequest",
            )
        )
    return items


def _reservation_items(holder: AssetHolder) -> list[ObligationItem]:
    """Reservations of an asset that are still inside their window."""
    today = date.today()
    qs = (
        AssetReservation.objects.for_scope(Scope.current())
        .filter(
            reserved_for=holder,
            status__in=_OPEN_RESERVATION_STATUSES,
            end_date__gte=today,
        )
        .select_related("asset")
    )
    return [
        ObligationItem(
            kind="asset_reservation",
            label="Asset reservation",
            description=f"Reservation of {reservation.asset} until {reservation.end_date}",
            url=reservation.get_absolute_url(),
            object_pk=reservation.pk,
            model_label="assets.AssetReservation",
        )
        for reservation in qs
    ]


def _subscription_items(holder: AssetHolder) -> list[ObligationItem]:
    """Subscription assignments that cover this holder (GenericRelation target)."""
    holder_ct = ContentType.objects.get(app_label="organization", model="assetholder")
    return [
        ObligationItem(
            kind="subscription",
            label="Subscription",
            description=f"Subscription covering this holder: {assignment.subscription}",
            url=assignment.get_absolute_url(),
            object_pk=assignment.pk,
            model_label="subscriptions.SubscriptionAssignment",
        )
        for assignment in SubscriptionAssignment.objects.for_scope(Scope.current())
        .filter(
            content_type=holder_ct,
            object_id=holder.pk,
        )
        .select_related("subscription")
    ]


def _membership_items(holder: AssetHolder) -> list[ObligationItem]:
    """Active memberships binding this person's user to the holder's tenant."""
    user = _holder_user(holder)
    if user is None or holder.tenant_id is None:
        return []
    return [
        ObligationItem(
            kind="membership",
            label="Tenant membership",
            description=f"Active membership in {membership.tenant}",
            url=membership.get_absolute_url(),
            object_pk=membership.pk,
            model_label="organization.Membership",
        )
        for membership in Membership.objects.filter(user=user, tenant=holder.tenant, is_active=True)
    ]


def get_offboarding_report(holder: AssetHolder, *, include_custody: bool = True) -> OffboardingReport:
    """Compose the outstanding-obligations report for ``holder``.

    Read-only: no writes, no side effects. Tenant scoping is inherited from the
    current tenant context (the same contextvar the active view already set),
    so each class is limited to the active tenant exactly as the surrounding
    list/detail views are.

    :param include_custody: whether unaccepted custody receipts are part of the
        report. Callers pass the viewer's ``compliance.view_custodyreceipt``
        result: ``False`` hides the items exactly like the custody surfaces on
        the same page do, and the default keeps the full report for
        management/CLI use.
    """
    items: list[ObligationItem] = []
    items += _asset_assignment_items(holder)
    items += _accessory_items(holder)
    items += _component_items(holder)
    items += _consumable_items(holder)
    items += _license_items(holder)
    if include_custody:
        items += _custody_items(holder)
        items += _signing_session_items(holder)
    items += _request_items(holder)
    items += _reservation_items(holder)
    items += _subscription_items(holder)
    items += _membership_items(holder)

    user = _holder_user(holder)
    user_is_active = user.is_active if user is not None else None
    return OffboardingReport(holder=holder, items=items, user_is_active=user_is_active)


# ── Actionable export payload (issue #1255) ────────────────────────────────

CUSTODY_OMITTED_MESSAGE = "Custody receipts omitted (insufficient permission)"
_RECENT_ACTIVITY_DAYS = 30


def _utc_iso(value: datetime) -> str:
    return value.astimezone(dt_timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _canonical_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")


def _holder_full_name(holder: AssetHolder) -> str:
    name = " ".join(part for part in (holder.first_name, holder.last_name) if part).strip()
    return name or str(holder)


def _actor_identity(actor) -> tuple[str, str]:
    if actor is None:
        return "System", "System"
    username = actor.get_username() if hasattr(actor, "get_username") else str(actor)
    full_name = actor.get_full_name() if hasattr(actor, "get_full_name") else ""
    return username, (full_name.strip() or username)


def _custody_flag_notes(receipt_ids: list[int]) -> dict[int, list[str]]:
    """Journal-entry flag notes attached to the given custody receipts."""
    if not receipt_ids:
        return {}
    receipt_ct = ContentType.objects.get_for_model(CustodyReceipt)
    notes: dict[int, list[str]] = {}
    entries = (
        JournalEntry.objects.for_scope(Scope.current())
        .filter(model=receipt_ct, object_id__in=receipt_ids)
        .order_by("created", "pk")
    )
    for entry in entries:
        notes.setdefault(entry.object_id, []).append(entry.comment)
    return notes


def get_custody_flag_notes(receipt_ids: list[int]) -> dict[int, list[str]]:
    """Public read-only helper: compliance flag notes keyed by receipt pk."""
    return _custody_flag_notes(receipt_ids)


def _recent_offboarding_activity(holder: AssetHolder, *, now: datetime) -> list[dict[str, Any]]:
    cutoff = now - timedelta(days=_RECENT_ACTIVITY_DAYS)
    assignments = (
        AssetAssignment.objects.for_scope(Scope.current())
        .filter(
            assigned_user=holder,
            is_active=False,
            checked_in_at__isnull=False,
            checked_in_at__gte=cutoff,
        )
        .select_related("asset", "checked_in_by")
        .order_by("-checked_in_at", "-pk")
    )
    activity: list[dict[str, Any]] = []
    for assignment in assignments:
        asset = assignment.asset
        checked_in_by = assignment.checked_in_by
        actor_name = (checked_in_by.get_full_name().strip() or checked_in_by.get_username()) if checked_in_by else ""
        activity.append(
            {
                "kind": "asset_checkin",
                "assignment_id": assignment.pk,
                "asset_id": asset.pk,
                "asset": str(asset),
                "asset_tag": asset.asset_tag or "",
                "description": f"Checked in {asset}",
                "checked_in_at": _utc_iso(assignment.checked_in_at),
                "checked_in_by": actor_name,
                "notes": assignment.notes or "",
            }
        )
    return activity


@dataclass(frozen=True)
class OffboardingExportData:
    """Structured, read-only offboarding export payload (issue #1255)."""

    header: dict[str, Any]
    obligations: list[dict[str, Any]]
    recent_activity: list[dict[str, Any]]
    digest: str
    omissions: list[str] = field(default_factory=list)

    @property
    def outstanding_obligations(self) -> list[dict[str, Any]]:
        return self.obligations

    @property
    def content_digest(self) -> str:
        return self.digest

    @property
    def content_sha256(self) -> str:
        return self.digest

    @property
    def obligations_by_class(self) -> dict[str, list[dict[str, Any]]]:
        return {group["kind"]: group["items"] for group in self.obligations}

    @property
    def section_1_obligations(self) -> list[dict[str, Any]]:
        return self.obligations

    @property
    def section_2_recent_activity(self) -> list[dict[str, Any]]:
        return self.recent_activity

    @property
    def sections(self) -> dict[str, Any]:
        return {"outstanding_obligations": self.obligations, "recent_activity": self.recent_activity}

    @property
    def tenant_name(self):
        return self.header.get("tenant_name", "")

    @property
    def holder_name(self):
        return self.header.get("holder_name", "")

    @property
    def readiness(self):
        return self.header.get("readiness", "")

    @property
    def generated_at(self):
        return self.header.get("generated_at", "")

    @property
    def generated_by(self):
        return self.header.get("generated_by", {})

    @property
    def request_id(self):
        return self.header.get("request_id", "")

    def canonical_payload(self) -> dict[str, Any]:
        header_body = {
            key: value
            for key, value in self.header.items()
            if not key.startswith("content_") and key not in {"digest", "sha256"}
        }
        return {
            "header": header_body,
            "obligations": self.obligations,
            "omissions": self.omissions,
            "recent_activity": self.recent_activity,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "header": self.header,
            "obligations": self.obligations,
            "omissions": self.omissions,
            "recent_activity": self.recent_activity,
            "digest": self.digest,
        }

    def __getitem__(self, key: str) -> Any:
        aliases = {
            "header": self.header,
            "obligations": self.obligations,
            "outstanding_obligations": self.obligations,
            "obligations_by_class": self.obligations_by_class,
            "recent_activity": self.recent_activity,
            "omissions": self.omissions,
            "digest": self.digest,
            "content_sha256": self.digest,
            "sections": self.sections,
            "section_1": self.obligations,
            "section_2": self.recent_activity,
        }
        if key in aliases:
            return aliases[key]
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def keys(self):
        return self.to_dict().keys()

    def items(self):
        return self.to_dict().items()


def build_offboarding_export_data(
    holder: AssetHolder,
    *,
    actor,
    include_custody: bool,
    request_id: str = "",
) -> OffboardingExportData:
    """Build the read-only offboarding export payload for ``holder``.

    The service never mutates any record. It composes the same outstanding
    obligations as :func:`get_offboarding_report`, groups them by obligation
    class, annotates pending custody receipts with any compliance flag notes,
    and adds the last 30 days of closed asset-assignment check-ins.
    """
    now = timezone.now()
    report = get_offboarding_report(holder, include_custody=include_custody)

    custody_receipt_ids = [item.object_pk for item in report.items if item.kind == "custody_receipt"]
    flag_notes = _custody_flag_notes(custody_receipt_ids)

    groups: dict[str, dict[str, Any]] = {}
    for item in report.items:
        item_notes = flag_notes.get(item.object_pk, []) if item.kind == "custody_receipt" else []
        description = item.description
        if item_notes:
            description = f"{description} — Flagged: {'; '.join(item_notes)}"
        entry = {
            "kind": item.kind,
            "class": item.kind,
            "label": item.label,
            "description": description,
            "url": item.url,
            "object_pk": item.object_pk,
            "model_label": item.model_label,
            "flag_notes": list(item_notes),
        }
        group = groups.setdefault(
            item.kind,
            {"kind": item.kind, "class": item.kind, "label": item.label, "items": []},
        )
        group["items"].append(entry)

    obligations = list(groups.values())
    omissions: list[str] = []
    if not include_custody:
        omissions.append(CUSTODY_OMITTED_MESSAGE)

    recent_activity = _recent_offboarding_activity(holder, now=now)

    tenant = holder.tenant
    tenant_name = tenant.name if tenant is not None else ""
    full_name = _holder_full_name(holder)
    username, actor_full_name = _actor_identity(actor)
    outstanding_count = len(report.items)
    verdict = "CLEAR" if report.is_clear else f"INCOMPLETE — {outstanding_count} outstanding obligations"

    header_body: dict[str, Any] = {
        "tenant_name": tenant_name,
        "tenant": tenant_name,
        "holder_id": holder.pk,
        "holder": {
            "id": holder.pk,
            "full_name": full_name,
            "name": full_name,
            "upn": holder.upn or "",
            "email": holder.email or "",
        },
        "holder_name": full_name,
        "holder_upn": holder.upn or "",
        "holder_email": holder.email or "",
        "readiness": verdict,
        "readiness_verdict": verdict,
        "is_clear": report.is_clear,
        "outstanding_count": outstanding_count,
        "generated_at": _utc_iso(now),
        "generated_by": {"username": username, "full_name": actor_full_name},
        "generated_by_username": username,
        "generated_by_name": actor_full_name,
        "request_id": str(request_id or ""),
    }

    canonical_payload = {
        "header": header_body,
        "obligations": obligations,
        "omissions": omissions,
        "recent_activity": recent_activity,
    }
    digest = hashlib.sha256(_canonical_bytes(canonical_payload)).hexdigest()
    header = {
        **header_body,
        "content_sha256": digest,
        "content_digest": digest,
        "digest": digest,
        "sha256": digest,
    }

    return OffboardingExportData(
        header=header,
        obligations=obligations,
        recent_activity=recent_activity,
        digest=digest,
        omissions=omissions,
    )

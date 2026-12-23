"""Subscription lifecycle service: one row lock, one save, one audit entry per transition."""

from __future__ import annotations

import datetime
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from django.db import router, transaction
from django.db.models import QuerySet

from core.managers import Scope
from extras.models import JournalEntry
from users.models import User

from .models import Subscription, SubscriptionAssignment

Precondition = Callable[[Subscription], None]
CommentSource = str | Callable[[Subscription], str]


@dataclass(frozen=True)
class LifecycleResult:
    subscription: Subscription
    changed: bool


def _lock(subscription: Subscription, queryset: QuerySet[Subscription] | None = None) -> Subscription:
    base = queryset if queryset is not None else Subscription.objects.for_scope(Scope.current())
    return base.select_for_update(of=("self",)).get(pk=subscription.pk)


def _journal(subscription: Subscription, user: User, comment: str) -> None:
    # Pass content_object directly so JournalEntry.save() derives tenant from
    # the already-locked Subscription instance without an extra GFK SELECT.
    JournalEntry.objects.create(
        content_object=subscription,
        user=user,
        comment=comment,
    )


def _transition(
    subscription: Subscription,
    apply_name: str,
    comment: CommentSource,
    *,
    user: User | None,
    queryset: QuerySet[Subscription] | None,
    precondition: Precondition | None,
    args: tuple[object, ...] = (),
    kwargs: dict[str, object] | None = None,
) -> LifecycleResult:
    """Lock the row once, apply the transition, and journal it in the same transaction."""
    with transaction.atomic(using=router.db_for_write(Subscription)):
        locked = _lock(subscription, queryset)
        if precondition is not None:
            precondition(locked)
        locked.snapshot()
        locked._row_locked = True
        try:
            changed = bool(getattr(locked, apply_name)(*args, **(kwargs or {})))
        finally:
            locked._row_locked = False
        if changed and user is not None:
            _journal(locked, user, comment(locked) if callable(comment) else comment)
    return LifecycleResult(locked, changed)


def renew(
    subscription: Subscription,
    renewal_date: datetime.date,
    cost: Decimal | None = None,
    *,
    user: User | None = None,
    queryset: QuerySet[Subscription] | None = None,
    precondition: Precondition | None = None,
) -> LifecycleResult:
    def comment(sub: Subscription) -> str:
        return "Renewed subscription. Next renewal date: %(renewal_date)s. Cost: %(renewal_cost)s %(currency)s." % {
            "renewal_date": renewal_date,
            "renewal_cost": cost if cost is not None else "Not set",
            "currency": sub.currency,
        }

    return _transition(
        subscription,
        "_apply_renew",
        comment,
        user=user,
        queryset=queryset,
        precondition=precondition,
        args=(renewal_date, cost),
    )


def cancel(
    subscription: Subscription,
    cancellation_date: datetime.date | None = None,
    reason: str = "",
    *,
    user: User | None = None,
    queryset: QuerySet[Subscription] | None = None,
    precondition: Precondition | None = None,
) -> LifecycleResult:
    def comment(sub: Subscription) -> str:
        text = f"Cancelled subscription. Cancellation Date: {sub.cancellation_date}."
        return f"{text} Reason: {reason}" if reason else text

    return _transition(
        subscription,
        "_apply_cancel",
        comment,
        user=user,
        queryset=queryset,
        precondition=precondition,
        args=(cancellation_date, reason),
    )


def suspend(
    subscription: Subscription,
    *,
    user: User | None = None,
    queryset: QuerySet[Subscription] | None = None,
    precondition: Precondition | None = None,
) -> LifecycleResult:
    return _transition(
        subscription,
        "_apply_suspend",
        "Suspended subscription.",
        user=user,
        queryset=queryset,
        precondition=precondition,
    )


def resume(
    subscription: Subscription,
    *,
    user: User | None = None,
    queryset: QuerySet[Subscription] | None = None,
    precondition: Precondition | None = None,
) -> LifecycleResult:
    return _transition(
        subscription,
        "_apply_resume",
        "Resumed subscription.",
        user=user,
        queryset=queryset,
        precondition=precondition,
    )


def expire(
    subscription: Subscription,
    *,
    user: User | None = None,
    queryset: QuerySet[Subscription] | None = None,
    precondition: Precondition | None = None,
) -> LifecycleResult:
    return _transition(
        subscription,
        "_apply_expire",
        "Expired subscription.",
        user=user,
        queryset=queryset,
        precondition=precondition,
    )


def reclaim_subscription_assignment(
    assignment: SubscriptionAssignment,
    *,
    user: User | None = None,
    reason: str = "",
) -> dict[str, object]:
    """Reclaim one subscription assignment for a departing holder.

    Soft-deletes the assignment row (audited delete) and records the reclaim on
    the parent subscription via ``_log_change()`` because the parent row itself
    did not change and a no-op save would be short-circuited by
    :class:`ChangeLoggingMixin`.
    """
    with transaction.atomic(using=router.db_for_write(SubscriptionAssignment)):
        locked = (
            SubscriptionAssignment.objects.for_scope(Scope.current())
            .select_for_update()
            .select_related("subscription")
            .get(pk=assignment.pk)
        )
        subscription = locked.subscription
        target = locked.tenant_safe_assigned_object or f"assignment #{locked.pk}"
        message = f"Reclaimed subscription assignment for {target}."
        if reason:
            message = f"{message} Reason: {reason}"
        locked._changelog_message = message
        locked.delete()
        subscription._log_change(
            action="update",
            message=message,
            user=user,
        )
        return {"message": message, "subscription": subscription, "assignment_id": locked.pk}

"""Subscription lifecycle service: one row lock, one save, one audit entry per transition."""

from collections.abc import Callable
from dataclasses import dataclass

from django.db import router, transaction

from core.managers import Scope
from extras.models import JournalEntry

from .models import Subscription


@dataclass(frozen=True)
class LifecycleResult:
    subscription: Subscription
    changed: bool


def _lock(subscription, queryset=None):
    base = queryset if queryset is not None else Subscription.objects.for_scope(Scope.current())
    return base.select_for_update(of=("self",)).get(pk=subscription.pk)


def _journal(subscription, user, comment):
    # Pass content_object directly so JournalEntry.save() derives tenant from
    # the already-locked Subscription instance without an extra GFK SELECT.
    JournalEntry.objects.create(
        content_object=subscription,
        user=user,
        comment=comment,
    )


def _transition(subscription, apply_name, comment, *, user, queryset, precondition, args=(), kwargs=None):
    """Lock the row once, apply the transition, and journal it in the same transaction."""
    with transaction.atomic(using=router.db_for_write(Subscription)):
        locked = _lock(subscription, queryset)
        if precondition is not None:
            precondition(locked)
        locked.snapshot()
        locked._row_locked = True
        try:
            changed = getattr(locked, apply_name)(*args, **(kwargs or {}))
        finally:
            locked._row_locked = False
        if changed and user is not None:
            _journal(locked, user, comment(locked) if callable(comment) else comment)
    return LifecycleResult(locked, changed)


def renew(subscription, renewal_date, cost=None, *, user=None, queryset=None, precondition: Callable | None = None):
    def comment(sub):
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


def cancel(subscription, cancellation_date=None, reason="", *, user=None, queryset=None, precondition=None):
    def comment(sub):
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


def suspend(subscription, *, user=None, queryset=None, precondition=None):
    return _transition(
        subscription,
        "_apply_suspend",
        "Suspended subscription.",
        user=user,
        queryset=queryset,
        precondition=precondition,
    )


def resume(subscription, *, user=None, queryset=None, precondition=None):
    return _transition(
        subscription,
        "_apply_resume",
        "Resumed subscription.",
        user=user,
        queryset=queryset,
        precondition=precondition,
    )


def expire(subscription, *, user=None, queryset=None, precondition=None):
    return _transition(
        subscription,
        "_apply_expire",
        "Expired subscription.",
        user=user,
        queryset=queryset,
        precondition=precondition,
    )

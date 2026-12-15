"""Background task: scanner-driven bulk checkout of hardware assets.

Wraps the run in ``TaskContext`` so change-log entries are attributed, locks
each asset row with ``select_for_update``, and delegates the per-asset state
change to the canonical ``checkout_asset`` service so single and bulk checkout
stay behaviourally identical. The job lifecycle lives in ``bulk_runner``.
"""

import datetime
import logging
from collections.abc import Sequence

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext

from assets import services
from assets.models import Asset, StatusLabel
from assets.tasks import bulk_runner
from core.managers import Scope
from core.tasks.utils import TaskResult

logger = logging.getLogger(__name__)

_TARGET_KWARG = {
    "assetholder": "holder",
    "asset": "asset_target",
    "location": "location",
}

SPEC = bulk_runner.BulkTaskSpec(
    code="checkout",
    action="checkout",
    operation="assets.bulk_checkout",
    permission="assets.change_asset",
    logger=logger,
    result_key="checked_out",
    all_failed_job_message="All asset checkouts failed.",
    all_failed_subject=_("Bulk Checkout Failed"),
    all_failed_message=_("All hardware checkouts failed. View logs for error tracebacks."),
    complete_subject=_("Bulk Checkout Complete"),
    complete_message=lambda count: (
        ngettext(
            "Successfully checked out %(count)s asset.",
            "Successfully checked out %(count)s assets.",
            count,
        )
        % {"count": count}
    ),
    error_subject=_("Bulk Checkout Error"),
    error_message=_("The bulk checkout could not be completed. Check the job details for more information."),
    success_log=" - Asset PK {pk} checked out successfully.",
)


def _parse_date(value: str | datetime.date | None) -> datetime.date | None:
    return bulk_runner.parse_date(value)


def _checkout_item(pk, ctx, target, target_kwarg, status, resolved_checkin, resolved_checkout, notes) -> str:
    """Run one asset checkout under a per-item transaction."""
    with transaction.atomic():
        asset = Asset.objects.for_scope(Scope.current()).select_for_update().get(pk=pk)
        services.checkout_asset(
            asset=asset,
            **{target_kwarg: target},
            user=ctx.user,
            notes=notes,
            status=status,
            expected_checkin=resolved_checkin,
            checkout_date=resolved_checkout,
        )
    return bulk_runner.OUTCOME_SUCCESS


def _resolve_checkout_target(target_type_str, target_pk):
    """Resolve the checkout target model instance from the type string."""
    _CT_MAP = {
        "assetholder": ("organization", "assetholder"),
        "asset": ("assets", "asset"),
        "location": ("organization", "location"),
    }
    app_label, model_name = _CT_MAP.get(target_type_str, ("organization", target_type_str))
    target_model = ContentType.objects.get(
        app_label=app_label,
        model=model_name,
    ).model_class()
    if target_model is None:
        raise ContentType.DoesNotExist(f"Checkout target model {app_label}.{model_name} is unavailable.")
    return target_model.objects.for_scope(Scope.current()).get(pk=target_pk)


def bulk_checkout_task(
    job_id: int,
    asset_pks: Sequence[int | str],
    target_type_str: str,
    target_pk: int | str,
    user_id: int | None,
    notes: str,
    expected_checkin_date: str | datetime.date | None = None,
    tenant_id: int | None = None,
    status_id: int | str | None = None,
    checkout_date: str | datetime.date | None = None,
) -> TaskResult:
    """
    Asynchronously executes bulk checkout operations on selected hardware Assets
    utilizing select_for_update row-level locking to prevent race anomalies.
    """

    def run(job, ctx, log_extra) -> TaskResult:
        target = _resolve_checkout_target(target_type_str, target_pk)
        job.append_log("Checkout target resolved.")
        target_kwarg = _TARGET_KWARG.get(target_type_str, "location")
        status = StatusLabel.objects.filter(pk=status_id).first() if status_id else None
        resolved_checkin = _parse_date(expected_checkin_date)
        resolved_checkout = _parse_date(checkout_date)

        success, skipped, failed = bulk_runner.process_items(
            SPEC,
            job,
            asset_pks,
            log_extra,
            lambda pk: _checkout_item(
                pk, ctx, target, target_kwarg, status, resolved_checkin, resolved_checkout, notes
            ),
        )
        job.append_log(f"Bulk checkout execution finished. Successes: {success} | Failures: {failed}")
        return bulk_runner.finish_job(
            SPEC, job, ctx, success=success, skipped=skipped, failed=failed, total=len(asset_pks)
        )

    return bulk_runner.run_bulk_job(
        SPEC,
        job_id=job_id,
        tenant_id=tenant_id,
        user_id=user_id,
        item_count=len(asset_pks),
        run=run,
    )

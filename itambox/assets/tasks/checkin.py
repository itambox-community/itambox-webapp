"""Background task: scanner-driven bulk check-in of hardware assets.

Mirrors ``bulk_checkout_task`` — wraps the run in ``TaskContext`` so change-log
entries are attributed, locks each asset row with ``select_for_update``, and
delegates the per-asset state change to the canonical ``checkin_asset`` service
so single and bulk check-in stay behaviourally identical. The job lifecycle
lives in ``bulk_runner``.
"""

import datetime
import logging
from collections.abc import Sequence

from django.db import transaction
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext

from assets import services
from assets.models import Asset, StatusLabel
from assets.tasks import bulk_runner
from core.managers import Scope
from core.tasks.utils import TaskResult, TaskStatus
from organization.models import Location

logger = logging.getLogger(__name__)

SPEC = bulk_runner.BulkTaskSpec(
    code="checkin",
    action="check-in",
    operation="assets.bulk_checkin",
    permission="assets.change_asset",
    logger=logger,
    result_key="checked_in",
    all_failed_job_message="All asset check-ins failed.",
    all_failed_subject=_("Bulk Check-in Failed"),
    all_failed_message=_("All hardware check-ins failed. View logs for details."),
    complete_subject=_("Bulk Check-in Complete"),
    complete_message=lambda count: (
        ngettext("Checked in %(count)s asset.", "Checked in %(count)s assets.", count) % {"count": count}
    ),
    error_subject=_("Bulk Check-in Error"),
    error_message=_("The bulk check-in could not be completed. Code: checkin.boundary_failed"),
    success_log=" - Asset PK {pk} checked in successfully.",
    skipped_log=" - Asset PK {pk} skipped (not checked out).",
    all_failed_counts_with_total=True,
    all_failed_result_message="All asset check-ins failed.",
)


def _parse_date(value: str | datetime.date | None) -> datetime.date | None:
    return bulk_runner.parse_date(value)


def _checkin_item(pk, ctx, status, location, resolved_date, notes) -> str:
    """Run one asset check-in under a per-item transaction; ``skipped`` when not checked out."""
    with transaction.atomic():
        asset = Asset.objects.for_scope(Scope.current()).select_for_update().get(pk=pk)
        # location=None -> checkin_asset() preserves the asset's current location.
        result = services.checkin_asset(
            asset,
            user=ctx.user,
            status=status,
            location=location,
            checkin_date=resolved_date,
            notes=notes,
        )
    return bulk_runner.OUTCOME_SKIPPED if result is None else bulk_runner.OUTCOME_SUCCESS


def bulk_checkin_task(
    job_id: int,
    asset_pks: Sequence[int | str],
    user_id: int | None,
    tenant_id: int | None = None,
    status_id: int | str | None = None,
    location_id: int | str | None = None,
    checkin_date: str | datetime.date | None = None,
    notes: str = "",
) -> TaskResult:
    """Asynchronously check in selected hardware assets.

    Assets with no active assignment (and no location) are a no-op in
    ``checkin_asset`` — they are counted as *skipped* rather than failed.
    """

    def run(job, ctx, log_extra) -> TaskResult:
        status = StatusLabel.objects.filter(pk=status_id).first() if status_id else None
        location = None
        if location_id:
            location = Location.objects.for_scope(Scope.current()).filter(pk=location_id).first()
            if location is None:
                message = "Selected check-in location is not available in tenant scope."
                job.mark_failed(message)
                return TaskResult(
                    TaskStatus.TERMINAL, "checkin.location_not_found", {"location_id": location_id}, message, True
                )
        resolved_date = _parse_date(checkin_date)

        success, skipped, failed = bulk_runner.process_items(
            SPEC,
            job,
            asset_pks,
            log_extra,
            lambda pk: _checkin_item(pk, ctx, status, location, resolved_date, notes),
        )
        job.append_log(f"Bulk check-in finished. Checked in: {success} | Skipped: {skipped} | Failures: {failed}")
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

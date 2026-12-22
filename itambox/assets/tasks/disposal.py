"""Background task: scanner-driven bulk disposal of hardware assets.

Each asset is disposed via the canonical ``dispose_asset`` service (which
auto-checks-in, records an ``AssetDisposal``, freezes book value and archives
the asset). Already-disposed assets are skipped so a re-run never overwrites an
existing disposal record. ``proceeds`` is per-asset (``proceeds_map``); when
absent the service freezes the depreciated book value. The job lifecycle lives
in ``bulk_runner``.
"""

import datetime
import logging
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation

from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext

from assets import services
from assets.models import Asset, AssetDisposal
from assets.tasks import bulk_runner
from core.managers import Scope
from core.tasks.utils import TaskResult

logger = logging.getLogger(__name__)

SPEC = bulk_runner.BulkTaskSpec(
    code="disposal",
    action="disposal",
    operation="assets.bulk_disposal",
    permission="assets.add_assetdisposal",
    logger=logger,
    result_key="disposed",
    all_failed_job_message="All asset disposals failed.",
    all_failed_subject=_("Bulk Disposal Failed"),
    all_failed_message=_("All hardware disposals failed. View logs for details."),
    complete_subject=_("Bulk Disposal Complete"),
    complete_message=lambda count: (
        ngettext("Disposed %(count)s asset.", "Disposed %(count)s assets.", count) % {"count": count}
    ),
    error_subject=_("Bulk Disposal Error"),
    error_message=_("The bulk disposal could not be completed. Code: disposal.boundary_failed"),
    success_log=" - Asset PK {pk} disposed.",
    skipped_log=" - Asset PK {pk} skipped (already disposed).",
)


def _parse_date(value: object) -> datetime.date | None:
    return bulk_runner.parse_date(value)


def _parse_proceeds(value: object) -> Decimal | None:
    if value is None:
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    # Negative proceeds are invalid (would push book value negative) — drop them.
    return parsed if parsed >= 0 else None


def _dispose_item(pk, ctx, shared, proceeds_map) -> str:
    """Dispose one asset; ``skipped`` when it already carries an active disposal."""
    asset = Asset.objects.for_scope(Scope.current()).get(pk=pk)

    # An ACTIVE record is what makes an asset disposed; an archived asset
    # without a record is not (its stamp is the archival freeze) and stays eligible.
    # unscoped: check active disposals across soft-deleted records for this already-scoped asset
    if AssetDisposal.all_objects.filter(asset=asset, cancelled_at__isnull=True).exists():
        return bulk_runner.OUTCOME_SKIPPED

    proceeds = _parse_proceeds(proceeds_map.get(str(pk)))
    services.dispose_asset(asset=asset, user=ctx.user, proceeds=proceeds, **shared)
    return bulk_runner.OUTCOME_SUCCESS


def bulk_dispose_task(
    job_id: int,
    asset_pks: Sequence[int | str],
    user_id: int | None,
    tenant_id: int | None = None,
    disposal_kwargs: Mapping[str, object] | None = None,
    proceeds_map: Mapping[str, object] | None = None,
) -> TaskResult:
    """Asynchronously dispose selected hardware assets."""
    disposal_kwargs = disposal_kwargs or {}
    proceeds_map = proceeds_map or {}

    def run(job, ctx, log_extra) -> TaskResult:
        disposal_date = _parse_date(disposal_kwargs.get("disposal_date"))
        if disposal_date is None:
            disposal_date = datetime.date.today()

        shared = {
            "disposal_method": disposal_kwargs.get("disposal_method", "destruction"),
            "disposal_date": disposal_date,
            "data_sanitization_method": disposal_kwargs.get("data_sanitization_method", "none"),
            "sanitization_certificate": disposal_kwargs.get("sanitization_certificate", ""),
            "sanitized_by": disposal_kwargs.get("sanitized_by", ""),
            "recipient": disposal_kwargs.get("recipient", ""),
            "currency": disposal_kwargs.get("currency", ""),
            "weee_compliant": disposal_kwargs.get("weee_compliant", False),
            "notes": disposal_kwargs.get("notes", ""),
        }
        success, skipped, failed = bulk_runner.process_items(
            SPEC, job, asset_pks, log_extra, lambda pk: _dispose_item(pk, ctx, shared, proceeds_map)
        )
        job.append_log(f"Bulk disposal finished. Disposed: {success} | Skipped: {skipped} | Failures: {failed}")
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

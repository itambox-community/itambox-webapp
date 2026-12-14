"""Shared lifecycle for the scanner-driven bulk asset background tasks.

Bulk checkout, check-in and disposal share one job lifecycle: claim the pending
``Job``, wrap the run in ``TaskContext`` (change-log attribution and explicit
tenant scope), re-check the permission at execution time, aggregate per-item
outcomes and record completion or failure. Each task module supplies a
``BulkTaskSpec`` and a ``run`` callable holding only the domain-specific work.
"""

from __future__ import annotations

import datetime
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from django.core.exceptions import PermissionDenied

from core.models import Job, Notification
from core.tasks.context import TaskContext
from core.tasks.utils import TaskResult, TaskStatus, classify_task_error, reverse_job_detail

if TYPE_CHECKING:
    from django.db.models import Model

    from users.models import User

OUTCOME_SUCCESS = "success"
OUTCOME_SKIPPED = "skipped"
OUTCOME_FAILED = "failed"


@dataclass(frozen=True)
class BulkTaskSpec:
    """Static description of one bulk task: codes, permission and user-facing copy."""

    code: str  # result-code prefix, e.g. "checkout"
    action: str  # lower-case noun used in log lines, e.g. "check-in"
    operation: str  # TaskContext operation name
    permission: str  # permission re-checked against the tenant at execution time
    logger: logging.Logger
    result_key: str  # job-result / counts key for successes, e.g. "checked_out"
    all_failed_job_message: str
    all_failed_subject: object
    all_failed_message: object
    complete_subject: object
    complete_message: Callable[[int], object]
    error_subject: object
    error_message: object
    success_log: str  # " - Asset PK {pk} ..." template with a {pk} field
    skipped_log: str | None = None  # None: the task has no "skipped" outcome
    all_failed_counts_with_total: bool = False
    all_failed_result_message: str = ""

    @property
    def title(self) -> str:
        return f"Bulk {self.action}"


def parse_date(value: object) -> datetime.date | None:
    """Parse an ISO date (or pass a date through); anything unparsable is ``None``."""
    if not value:
        return None
    if isinstance(value, datetime.date):
        return value
    try:
        return datetime.date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def deny_permission(spec: BulkTaskSpec, job: Job, *, tenant_id: int | None, user_id: int | None) -> TaskResult:
    code = f"{spec.code}.permission_revoked"
    spec.logger.warning(
        "%s denied [%s] tenant_id=%s actor_id=%s job_id=%s",
        spec.title,
        code,
        tenant_id,
        user_id,
        job.pk,
        extra={"tenant_id": tenant_id, "actor_id": user_id, "job_id": job.pk, "code": code},
    )
    job.mark_failed(f"[terminal] {code}")
    return TaskResult(TaskStatus.TERMINAL, code)


def claim_job(
    spec: BulkTaskSpec,
    job_id: int,
    tenant_id: int | None,
    user_id: int | None,
    item_count: int,
) -> tuple[Job | None, TaskResult | None]:
    """Claim the pending job; returns ``(job, None)`` or ``(None, terminal result)``."""
    log_extra = {"tenant_id": tenant_id, "actor_id": user_id, "job_id": job_id}
    try:
        # typing: django-plugin-limit: nullable FK tenant_id lookup accepts None at runtime
        job = Job.objects.get(pk=job_id, tenant_id=tenant_id)  # type: ignore[misc]
    except Job.DoesNotExist:
        spec.logger.error("%s job not found", spec.title, extra=log_extra)
        return None, TaskResult(TaskStatus.TERMINAL, f"{spec.code}.job_not_found")
    # broad except: task-isolation: no Job can be persisted when the claim lookup itself fails
    except Exception as exc:
        spec.logger.error("%s entry failed", spec.title, extra={**log_extra, "exception_type": type(exc).__name__})
        return None, TaskResult(classify_task_error(exc), f"{spec.code}.entry_failed")
    if not job.mark_running():
        spec.logger.info("Job %s is no longer pending (cancelled?); skipping %s.", job_id, spec.action)
        return None, TaskResult(TaskStatus.SKIPPED, f"{spec.code}.job_not_pending")
    job.append_log(f"Initializing asynchronous bulk {spec.action} pipeline...")
    job.append_log(f"Assets to process: {item_count}")
    return job, None


def run_item(spec: BulkTaskSpec, log_extra: dict[str, object], pk: int | str, handler: Callable[[], str]) -> str:
    """Run one item's handler; one item's failure never aborts the batch."""
    try:
        return handler()
    # broad except: boundary-isolation: one asset failure must not abort the requested batch
    except Exception as ex:
        spec.logger.warning(
            "%s item failed",
            spec.title,
            extra={**log_extra, "object_id": pk, "exception_type": type(ex).__name__},
        )
        return OUTCOME_FAILED


def process_items(
    spec: BulkTaskSpec,
    job: Job,
    pks: Sequence[int | str],
    log_extra: dict[str, object],
    handler: Callable[[int | str], str],
) -> tuple[int, int, int]:
    """Run ``handler`` for every pk and return ``(success, skipped, failed)`` counts."""
    success = skipped = failed = 0
    for pk in pks:

        def _invoke(target_pk: int | str = pk) -> str:
            return handler(target_pk)

        outcome = run_item(spec, log_extra, pk, _invoke)
        if outcome == OUTCOME_SUCCESS:
            success += 1
            job.append_log(spec.success_log.format(pk=pk))
        elif outcome == OUTCOME_SKIPPED and spec.skipped_log is not None:
            skipped += 1
            job.append_log(spec.skipped_log.format(pk=pk))
        else:
            failed += 1
            job.append_log(f" - Asset PK {pk} failed [{spec.code}.item_failed].")
    return success, skipped, failed


def finish_job(
    spec: BulkTaskSpec,
    job: Job,
    ctx: TaskContext,
    *,
    success: int,
    skipped: int,
    failed: int,
    total: int,
) -> TaskResult:
    """Finalize a bulk job: the all-failed vs completed result plus the notification."""
    has_skipped = spec.skipped_log is not None
    if success == 0 and skipped == 0:
        job.mark_failed(spec.all_failed_job_message)
        Notification.objects.create(
            user=cast("User | None", ctx.user),
            kind=Notification.KIND_PERSONAL,
            subject=str(spec.all_failed_subject),
            message=str(spec.all_failed_message),
            level=Notification.LEVEL_DANGER,
            target_url=reverse_job_detail(job.pk),
        )
        counts = {"failed": failed, "total": total} if spec.all_failed_counts_with_total else {"failed": failed}
        if spec.all_failed_result_message:
            return TaskResult(
                TaskStatus.TERMINAL,
                f"{spec.code}.all_failed",
                counts,
                spec.all_failed_result_message,
                True,
            )
        return TaskResult(TaskStatus.TERMINAL, f"{spec.code}.all_failed", counts, user_visible=True)
    result = {spec.result_key: success}
    counts = {spec.result_key: success}
    if has_skipped:
        result["skipped"] = skipped
        counts["skipped"] = skipped
    result["failed"] = failed
    counts["failed"] = failed
    result["total"] = total
    job.mark_completed(result=result)
    Notification.objects.create(
        user=cast("User | None", ctx.user),
        kind=Notification.KIND_PERSONAL,
        subject=str(spec.complete_subject),
        message=str(spec.complete_message(success)),
        level=Notification.LEVEL_SUCCESS,
        target_url=reverse_job_detail(job.pk),
    )
    return TaskResult(
        TaskStatus.PARTIAL if failed else TaskStatus.SUCCESS,
        f"{spec.code}.partial" if failed else f"{spec.code}.completed",
        counts,
        user_visible=True,
    )


def run_bulk_job(
    spec: BulkTaskSpec,
    *,
    job_id: int,
    tenant_id: int | None,
    user_id: int | None,
    item_count: int,
    run: Callable[[Job, TaskContext, dict[str, object]], TaskResult],
) -> TaskResult:
    """Claim the job, run ``run`` under ``TaskContext`` and record any boundary failure.

    ``run(job, ctx, log_extra)`` performs the domain-specific work and returns the
    final ``TaskResult``. The permission is re-checked against the tenant before
    ``run`` executes: a permission revoked between submission and execution fails
    closed before any state is resolved or mutated, and creates no Notification.
    """
    job, claim_result = claim_job(spec, job_id, tenant_id, user_id, item_count)
    if claim_result is not None:
        return claim_result
    assert job is not None
    entry_log_extra = {"tenant_id": tenant_id, "actor_id": user_id, "job_id": job_id}

    try:
        with TaskContext(tenant_id=tenant_id, user_id=user_id, operation=spec.operation) as ctx:
            log_extra = {**ctx.log_context, "job_id": job_id}
            actor = cast("User | None", ctx.user)
            if (
                actor is None
                or ctx.tenant is None
                or not actor.has_perm(spec.permission, obj=cast("Model", ctx.tenant))
            ):
                return deny_permission(spec, job, tenant_id=tenant_id, user_id=user_id)

            try:
                return run(job, ctx, log_extra)
            # broad except: task-isolation: record a safe typed task-boundary failure
            except Exception as e:
                status = classify_task_error(e)
                spec.logger.error("%s task failed", spec.title, extra={**log_extra, "exception_type": type(e).__name__})
                job.mark_failed(f"[{status.value}] {spec.code}.boundary_failed")
                Notification.objects.create(
                    user=cast("User | None", ctx.user),
                    kind=Notification.KIND_PERSONAL,
                    subject=str(spec.error_subject),
                    message=str(spec.error_message),
                    level=Notification.LEVEL_DANGER,
                    target_url=reverse_job_detail(job.pk),
                )
                return TaskResult(status, f"{spec.code}.boundary_failed", user_visible=True)
    except PermissionDenied:
        return deny_permission(spec, job, tenant_id=tenant_id, user_id=user_id)
    # broad except: task-isolation: persist failures after the Job claim
    except Exception as exc:
        status = classify_task_error(exc)
        spec.logger.error(
            "%s entry failed", spec.title, extra={**entry_log_extra, "exception_type": type(exc).__name__}
        )
        job.mark_failed(f"[{status.value}] {spec.code}.entry_failed")
        return TaskResult(status, f"{spec.code}.entry_failed")

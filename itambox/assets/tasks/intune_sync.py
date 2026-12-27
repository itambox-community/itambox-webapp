"""
Intune discovery sync task.

Matches Graph API managed devices to Assets by serial number, stamps
discovery facts into custom_field_data, optionally creates new assets,
and upserts InstalledSoftware records.

Discovery proposes, humans dispose: a matched userPrincipalName is recorded
in custom_field_data as intune_primary_user rather than triggering an
automatic checkout, because assignment carries compliance side-effects.
"""

from __future__ import annotations

import logging
import re
import zlib
from collections.abc import Mapping
from contextlib import contextmanager
from typing import Any, Protocol, TypedDict

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.utils import timezone

from assets.models import Asset, AssetType, Manufacturer, StatusLabel
from assets.services.specification_writers import merge_generic_asset_data
from core import config_store
from core.context import get_current_request_id
from core.errors import (
    IntegrationAuthenticationError,
    IntegrationConfigurationError,
    IntegrationContext,
    IntegrationError,
    IntegrationUnexpectedError,
    IntegrationUntrustedNextLinkError,
)
from core.integrations.intune import IntuneClient
from core.models import Job
from core.schedules import register_schedule, remove_schedule, valid_cron_expression
from core.tasks.context import TaskContext
from organization.models import AssetHolder, Tenant
from software.models import InstalledSoftware, Software

logger = logging.getLogger(__name__)

User = get_user_model()


def _record_integration_failure(job: Job, error: IntegrationError) -> None:
    context = error.context
    job.append_log(
        "Integration failure: "
        f"code={error.code}; disposition={error.disposition.value}; "
        f"provider={context.provider}; operation={context.operation}; "
        f"tenant_id={context.tenant_id}; actor_id={context.actor_id}; request_id={context.request_id}; "
        f"status_code={error.status_code}"
    )


class _IntuneTenant(Protocol):
    slug: str


class _IntuneAsset(Protocol):
    pk: int
    custom_field_data: dict[str, object] | None

    def save(self, *, update_fields: list[str]) -> None:
        pass


class IntuneDevicePayload(TypedDict, total=False):
    """Selected string fields returned by the Graph managed-device endpoint."""

    id: str
    deviceName: str
    serialNumber: str
    manufacturer: str
    model: str
    osVersion: str
    userPrincipalName: str
    lastSyncDateTime: str


class IntuneAppPayload(TypedDict, total=False):
    """Selected string fields returned by the Graph detected-app endpoint."""

    displayName: str
    publisher: str
    version: str


class IntuneSyncResult(TypedDict):
    """Counts persisted as the result of one Intune discovery run."""

    devices_total: int
    matched: int
    updated: int
    created: int
    skipped: int
    apps_upserted: int
    software_degraded: int


_INTUNE_GENERIC_ASSET_KEYS = frozenset(
    {
        "intune_device_id",
        "intune_last_sync",
        "os_version",
        "intune_primary_user",
        "intune_primary_user_matched",
    }
)


def sync_tenant_intune(
    tenant_id: int,
    user_id: int,
    job_id: int,
    dry_run: bool = False,
) -> None:
    """Enqueued entry-point for the nightly Intune sync."""
    with TaskContext(tenant_id=tenant_id, user_id=user_id) as ctx:
        try:
            job = Job.objects.get(pk=job_id)
        except Job.DoesNotExist:
            logger.error("Intune sync job %s not found.", job_id)
            return

        if not job.mark_running():
            logger.info("Job %s is no longer pending (cancelled?); skipping Intune sync.", job_id)
            return
        if dry_run:
            job.append_log("[dry-run] No writes will be performed.")

        try:
            request_id = get_current_request_id()
            integration_context = IntegrationContext(
                provider="microsoft-graph",
                operation="sync",
                tenant_id=tenant_id,
                actor_id=user_id,
                request_id=str(request_id) if request_id else None,
            )
            counts = _run_sync(ctx.tenant, dry_run, job, integration_context, actor=ctx.user)
            job.mark_completed(result=counts)
        except IntegrationError as exc:
            log_extra = exc.log_extra(cause_type=type(exc.__cause__).__name__ if exc.__cause__ else None)
            logger.error(
                "Intune sync failed at an external integration boundary integration=%s",
                log_extra["integration"],
                extra=log_extra,
            )
            _record_integration_failure(job, exc)
            job.mark_failed(exc.display_message())
        # broad except: task-isolation: unknown task failures must leave a safe recorded failure
        except Exception as exc:
            request_id = get_current_request_id()
            unexpected = IntegrationUnexpectedError(
                context=IntegrationContext(
                    provider="microsoft-graph",
                    operation="sync",
                    tenant_id=tenant_id,
                    actor_id=user_id,
                    request_id=str(request_id) if request_id else None,
                )
            )
            traceback = exc.__traceback__
            while traceback and traceback.tb_next:
                traceback = traceback.tb_next
            extra = unexpected.log_extra(
                exception_type=type(exc).__name__,
                source_file=traceback.tb_frame.f_code.co_filename if traceback else None,
                source_line=traceback.tb_lineno if traceback else None,
            )
            logger.error(
                "Intune sync failed unexpectedly at the task boundary integration=%s",
                extra["integration"],
                extra=extra,
            )
            _record_integration_failure(job, unexpected)
            job.mark_failed(unexpected.display_message())


#: Task path the django-q2 schedule rows point at. Registration, removal and
#: the env reconciliation all key off this one path so a rename cannot leave
#: one caller pointing at a stale task.
INTUNE_SYNC_TASK_PATH = "assets.tasks.intune_sync.run_scheduled_intune_sync"

#: Job name prefix shared by every Intune sync run (scheduled, dry-run and
#: management-command runs); the overlap guard matches on it.
INTUNE_JOB_NAME_PREFIX = "intune-sync:"

#: Deterministic django-q2 schedule name prefix, suffixed with the tenant pk.
INTUNE_SCHEDULE_NAME_PREFIX = "intune-sync-tenant-"

#: Default nightly cron applied when a config enables scheduling without an
#: explicit expression.
DEFAULT_INTUNE_SCHEDULE_CRON = "0 3 * * *"

#: Config payload key naming the user a scheduled run acts as. Optional; the
#: active-superuser fallback applies when absent.
INTUNE_ACTOR_CONFIG_KEY = "actor_user_id"


def intune_schedule_name(tenant_pk: int) -> str:
    """The deterministic django-q2 schedule name for one tenant."""
    return f"{INTUNE_SCHEDULE_NAME_PREFIX}{tenant_pk}"


def intune_schedule_row(tenant_pk: int, *, using=DEFAULT_DB_ALIAS):
    """The tenant's registered django-q2 schedule row, or ``None``."""
    # inline import: app-registry: django_q models load after the app registry is ready
    from django_q.models import Schedule

    return (
        Schedule.objects.using(using).filter(func=INTUNE_SYNC_TASK_PATH, name=intune_schedule_name(tenant_pk)).first()
    )


def active_intune_job(tenant_id: int) -> Job | None:
    """The oldest still-active Intune sync job for a tenant, or ``None``."""
    return (
        Job.objects.filter(
            tenant_id=tenant_id,
            name__startswith=INTUNE_JOB_NAME_PREFIX,
            status__in=(Job.STATUS_PENDING, Job.STATUS_RUNNING),
        )
        .order_by("pk")
        .first()
    )


def _intune_run_lock_key(tenant_id: int) -> int:
    """Deterministic signed 64-bit advisory-lock key for one tenant's sync runs.

    Namespaced apart from the schedule-identity keys ``core.schedules`` uses
    so the two lock domains never collide.
    """
    lock_key = zlib.crc32(f"intune-sync-run\x00{tenant_id}".encode()) & 0xFFFFFFFF
    if lock_key > 0x7FFFFFFF:
        lock_key -= 0x100000000
    return lock_key


@contextmanager
def intune_sync_run_guard(tenant_id: int, *, using=DEFAULT_DB_ALIAS):
    """Serialize Intune sync starts per tenant and report overlap.

    Acquires a PostgreSQL transaction-level advisory lock and yields ``True``
    when no active (pending/running) Intune sync job exists for the tenant.
    A caller that starts a run must create its ``Job`` row inside the yielded
    block so a concurrent starter sees it and stands down; the lock releases
    when the surrounding transaction commits. Yields ``False`` when an active
    job already exists — the caller must not create another one.
    """
    with transaction.atomic(using=using):
        with connections[using].cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [_intune_run_lock_key(tenant_id)])
        yield active_intune_job(tenant_id) is None


def _resolve_scheduled_actor(resolved, tenant):
    """The actor a scheduled run acts as, or ``None`` when the run must fail closed.

    A configured ``actor_user_id`` wins: the user must still exist and be
    active, otherwise the run is refused instead of silently falling back.
    Without a configured actor the first active superuser is the system
    fallback, mirroring the ``sync_intune`` management command. Authorization
    itself is verified by the caller through :class:`TaskContext`, which
    fail-closes on revoked tenant access.
    """
    data = resolved.data if isinstance(resolved.data, dict) else {}
    configured = data.get(INTUNE_ACTOR_CONFIG_KEY)
    if configured is not None:
        try:
            actor_id = int(configured)
        except (TypeError, ValueError):
            logger.warning(
                "Scheduled Intune sync for tenant %s fails closed: configured actor %r is not a user id.",
                tenant.slug,
                configured,
            )
            return None
        actor = User.objects.filter(pk=actor_id, is_active=True).first()
        if actor is None:
            logger.warning(
                "Scheduled Intune sync for tenant %s fails closed: configured actor user %s is missing or inactive.",
                tenant.slug,
                actor_id,
            )
            return None
        return actor
    return User.objects.filter(is_superuser=True, is_active=True).order_by("pk").first()


def run_scheduled_intune_sync(tenant_id: int) -> None:
    """django-q2 schedule entry point for the recurring Intune sync (#1258 WP4).

    Runs inside the worker that fired the schedule. The run is overlap-safe
    (per-tenant advisory lock plus active-job guard), fail-closed on every
    precondition — live tenant, enabled effective config, existing active
    actor with unchanged authorization — and creates a fresh ``Job`` row per
    actual run before invoking :func:`sync_tenant_intune` inline with
    ``dry_run=False``.
    """
    with intune_sync_run_guard(tenant_id) as may_start:
        if not may_start:
            logger.info("Scheduled Intune sync for tenant %s skipped: an active Intune sync job exists.", tenant_id)
            return
        # unscoped: the scheduled task bootstraps its target tenant by pk outside any request scope
        tenant = Tenant._base_manager.filter(pk=tenant_id, deleted_at__isnull=True).first()
        if tenant is None:
            logger.warning("Scheduled Intune sync for tenant %s skipped: the tenant is not live.", tenant_id)
            return
        resolved = config_store.resolve(tenant.slug, config_store.CONFIG_INTUNE)
        if not resolved.configured or not resolved.enabled:
            logger.info(
                "Scheduled Intune sync for tenant %s skipped: no enabled Intune configuration resolves.",
                tenant.slug,
            )
            return
        actor = _resolve_scheduled_actor(resolved, tenant)
        if actor is None:
            return
        try:
            with TaskContext(tenant_id=tenant.pk, user_id=actor.pk, operation="intune.scheduled_sync"):
                job = Job.objects.create(
                    name=f"{INTUNE_JOB_NAME_PREFIX}{tenant.slug}",
                    tenant=tenant,
                    data={"tenant_slug": tenant.slug, "dry_run": False, "scheduled": True},
                )
        except (PermissionDenied, Tenant.DoesNotExist):
            logger.warning(
                "Scheduled Intune sync for tenant %s fails closed: actor user %s lost authorization.",
                tenant.slug,
                actor.pk,
            )
            return
    sync_tenant_intune(tenant_id=tenant.pk, user_id=actor.pk, job_id=job.pk, dry_run=False)


def _intune_schedule_defaults(tenant, cron):
    # inline import: app-registry: django_q models load after the app registry is ready
    from django_q.models import Schedule

    return {
        "args": str(tenant.pk),
        "schedule_type": Schedule.CRON,
        "cron": cron,
        "repeats": -1,
    }


def reconcile_intune_schedule(tenant, row, *, using=DEFAULT_DB_ALIAS) -> None:
    """Align the django-q2 schedule with a UI-managed Intune config row.

    Called by the Admin Config UI on transaction commit after the row was
    saved: an enabled row with ``schedule_enabled`` and a valid five-field
    cron registers/updates the tenant's schedule; any other state (disabled
    row, scheduling off, invalid cron, soft-deleted row) removes it.
    Registration is race-safe and idempotent through ``core.schedules``.
    """
    settings_data = row.settings_data if isinstance(row.settings_data, dict) else {}
    cron = settings_data.get("schedule_cron") or DEFAULT_INTUNE_SCHEDULE_CRON
    wants_schedule = (
        row.enabled
        and row.deleted_at is None
        and bool(settings_data.get("schedule_enabled"))
        and valid_cron_expression(cron)
    )
    name = intune_schedule_name(tenant.pk)
    if wants_schedule:
        register_schedule(
            INTUNE_SYNC_TASK_PATH,
            name=name,
            defaults=_intune_schedule_defaults(tenant, cron),
            using=using,
        )
    else:
        remove_schedule(INTUNE_SYNC_TASK_PATH, name=name, using=using)


def remove_intune_schedule_for_tenant(tenant_pk: int, *, using=DEFAULT_DB_ALIAS) -> None:
    """Remove the tenant's Intune sync schedule (config delete, tenant tombstone)."""
    remove_schedule(INTUNE_SYNC_TASK_PATH, name=intune_schedule_name(tenant_pk), using=using)


def _schedule_tenant_pk(name) -> int | None:
    """The tenant pk encoded in a schedule name, or ``None`` for foreign names."""
    if not isinstance(name, str) or not name.startswith(INTUNE_SCHEDULE_NAME_PREFIX):
        return None
    try:
        return int(name[len(INTUNE_SCHEDULE_NAME_PREFIX) :])
    except ValueError:
        return None


def reconcile_env_intune_schedules(*, using=DEFAULT_DB_ALIAS) -> None:
    """Idempotently align django-q2 schedules with env-managed Intune configs.

    Runs from the assets ``post_migrate`` handler so GitOps-style environment
    entries keep their schedules without any UI interaction: every env-pinned
    entry with a valid ``schedule_cron`` registers/updates its tenant's
    schedule, env-pinned entries without one lose it, and schedule rows whose
    tenant is gone or soft-deleted are removed. Schedules of UI-managed
    tenants are never touched here — the Admin Config UI owns those.
    """
    # inline import: app-registry: django_q models load after the app registry is ready
    from django_q.models import Schedule

    env_map = config_store.env_mapping(config_store.CONFIG_INTUNE)
    env_slugs = {slug for slug, entry in env_map.items() if isinstance(entry, dict)}

    for slug in sorted(env_slugs):
        entry = env_map[slug]
        # unscoped: env reconciliation resolves tenants across all tenants, independent of any request scope
        tenant = Tenant._base_manager.filter(slug=slug, deleted_at__isnull=True).first()
        if tenant is None:
            continue
        enabled = entry.get("enabled", True) is not False
        cron = entry.get("schedule_cron")
        name = intune_schedule_name(tenant.pk)
        if enabled and valid_cron_expression(cron):
            register_schedule(
                INTUNE_SYNC_TASK_PATH,
                name=name,
                defaults=_intune_schedule_defaults(tenant, cron),
                using=using,
            )
        else:
            remove_schedule(INTUNE_SYNC_TASK_PATH, name=name, using=using)

    for schedule in Schedule.objects.using(using).filter(func=INTUNE_SYNC_TASK_PATH):
        tenant_pk = _schedule_tenant_pk(schedule.name)
        if tenant_pk is None:
            continue
        # unscoped: env reconciliation inspects every tenant a schedule row names, including tombstoned ones
        tenant = Tenant._base_manager.filter(pk=tenant_pk).first()
        if tenant is None or tenant.deleted_at is not None:
            remove_schedule(INTUNE_SYNC_TASK_PATH, name=schedule.name, using=using)
        # Env-pinned tenants were handled above; UI-managed tenants are left alone.


def _read_intune_config(
    config: Mapping[str, Any], *, context: IntegrationContext
) -> tuple[str, str, str, bool, str, bool]:
    try:
        azure_tenant_id = config["azure_tenant_id"]
        client_id = config["client_id"]
        client_secret = config["client_secret"]
        create_missing = bool(config.get("create_missing", False))
        default_status_slug = config.get("default_status", "deployable")
        sync_software = bool(config.get("sync_software", True))
    except (AttributeError, KeyError, TypeError) as exc:
        raise IntegrationConfigurationError(context=context) from exc
    if any(not isinstance(value, str) or not value.strip() for value in (azure_tenant_id, client_id, client_secret)):
        raise IntegrationConfigurationError(context=context) from None
    if not isinstance(default_status_slug, str) or not default_status_slug.strip():
        raise IntegrationConfigurationError(context=context) from None
    return azure_tenant_id, client_id, client_secret, create_missing, default_status_slug, sync_software


def _run_sync(
    tenant: _IntuneTenant,
    dry_run: bool,
    job: Job,
    integration_context: IntegrationContext | None = None,
    *,
    actor: object | None = None,
) -> IntuneSyncResult:

    integration_context = integration_context or IntegrationContext(
        provider="microsoft-graph",
        operation="sync",
        tenant_id=getattr(tenant, "pk", None),
    )
    resolved = config_store.resolve(tenant.slug, config_store.CONFIG_INTUNE)
    config = resolved.data if resolved.configured else None
    if not config:
        raise IntegrationConfigurationError(context=integration_context) from None

    (
        azure_tenant_id,
        client_id,
        client_secret,
        create_missing,
        default_status_slug,
        sync_software,
    ) = _read_intune_config(config, context=integration_context)
    if not dry_run and actor is None:
        raise PermissionDenied("Intune writes require the task actor.")

    client = IntuneClient(
        azure_tenant_id,
        client_id,
        client_secret,
        context=integration_context,
    )

    job.append_log("Fetching managed devices from Graph API…")
    devices: list[IntuneDevicePayload] = client.get_managed_devices()
    job.append_log(f"Retrieved {len(devices)} managed device(s).")

    counts: IntuneSyncResult = {
        "devices_total": len(devices),
        "matched": 0,
        "updated": 0,
        "created": 0,
        "skipped": 0,
        "apps_upserted": 0,
        "software_degraded": 0,
    }

    for device in devices:
        serial = (device.get("serialNumber") or "").strip()

        if not serial:
            counts["skipped"] += 1
            continue

        # unscoped-objects: Intune sync explicitly filters assets by sync tenant
        asset = (
            Asset.objects.filter(tenant=tenant, serial_number__iexact=serial)
            .select_related("asset_type__manufacturer")
            .first()
        )

        if asset:
            counts["matched"] += 1
            _stamp_discovery_facts(asset, device, tenant, dry_run, user=actor)
            counts["updated"] += 1
        elif create_missing:
            asset = _create_asset(device, tenant, default_status_slug, dry_run, user=actor)
            if asset:
                counts["created"] += 1
            else:
                counts["skipped"] += 1
        else:
            counts["skipped"] += 1
            continue

        if asset and sync_software:
            n, degraded = _sync_device_software(client, device, asset, dry_run)
            counts["apps_upserted"] += n
            counts["software_degraded"] += int(degraded)

    job.append_log(
        f"Done. matched={counts['matched']} updated={counts['updated']} "
        f"created={counts['created']} skipped={counts['skipped']} "
        f"apps={counts['apps_upserted']} software_degraded={counts['software_degraded']}"
    )
    return counts


def _stamp_discovery_facts(
    asset: _IntuneAsset,
    device: IntuneDevicePayload,
    tenant: _IntuneTenant,
    dry_run: bool,
    *,
    user: object | None,
) -> None:
    """Write Intune discovery metadata into custom_field_data."""

    facts = {
        "intune_device_id": device.get("id", ""),
        "intune_last_sync": device.get("lastSyncDateTime", ""),
        "os_version": device.get("osVersion", ""),
    }

    upn = (device.get("userPrincipalName") or "").strip()
    if upn:
        # unscoped-objects: Intune sync explicitly filters holder by sync tenant
        holder = AssetHolder.objects.filter(tenant=tenant, upn__iexact=upn).first()
        facts["intune_primary_user"] = upn
        facts["intune_primary_user_matched"] = holder is not None

    if not dry_run:
        if user is None:
            raise PermissionDenied("Intune writes require the task actor.")
        merge_generic_asset_data(
            asset_id=asset.pk,
            user=user,
            updates=facts,
            allowed_keys=_INTUNE_GENERIC_ASSET_KEYS,
        )


def _create_asset(
    device: IntuneDevicePayload,
    tenant: _IntuneTenant,
    default_status_slug: str,
    dry_run: bool,
    *,
    user: object | None,
) -> _IntuneAsset | None:
    """Create a Manufacturer, AssetType (get_or_create), and Asset for a new device."""

    serial = (device.get("serialNumber") or "").strip()
    device_name = (device.get("deviceName") or serial or "Unknown").strip()
    manufacturer_name = (device.get("manufacturer") or "Unknown").strip()
    model_name = (device.get("model") or "Unknown").strip()

    if dry_run:
        return None
    if user is None:
        raise PermissionDenied("Intune writes require the task actor.")

    manufacturer, _ = Manufacturer.objects.get_or_create(
        name=manufacturer_name,
        defaults={"slug": _slugify(manufacturer_name)},
    )
    asset_type, _ = AssetType.objects.get_or_create(
        manufacturer=manufacturer,
        model=model_name,
    )

    status = StatusLabel.objects.filter(slug=default_status_slug).first()

    discovery_facts = {
        "intune_device_id": device.get("id", ""),
        "intune_last_sync": device.get("lastSyncDateTime", ""),
        "os_version": device.get("osVersion", ""),
    }
    upn = (device.get("userPrincipalName") or "").strip()
    if upn:
        discovery_facts["intune_primary_user"] = upn

    asset = Asset.objects.create(
        name=device_name,
        serial_number=serial,
        asset_type=asset_type,
        status=status,
        tenant=tenant,
        custom_field_data={},
    )
    merge_generic_asset_data(
        asset_id=asset.pk,
        user=user,
        updates=discovery_facts,
        allowed_keys=_INTUNE_GENERIC_ASSET_KEYS,
    )
    return asset


def _get_detected_apps_or_degrade(client: IntuneClient, device_id: str) -> tuple[list[IntuneAppPayload] | None, bool]:
    try:
        return client.get_detected_apps(device_id), False
    except (
        IntegrationAuthenticationError,
        IntegrationConfigurationError,
        IntegrationUntrustedNextLinkError,
    ):
        raise
    except IntegrationError as exc:
        extra = exc.log_extra(object_id=device_id)
        logger.warning(
            "Optional detected-app integration degraded integration=%s",
            extra["integration"],
            extra=extra,
        )
        return None, True
    # broad except: boundary-isolation: optional detected-app discovery may fail without invalidating asset sync
    except Exception as exc:
        client_context = getattr(client, "context", None)
        base_context = (
            client_context
            if isinstance(client_context, IntegrationContext)
            else IntegrationContext(
                provider="microsoft-graph",
                operation="device_apps.list",
            )
        )
        optional_context = IntegrationContext(
            provider=base_context.provider,
            operation="device_apps.list",
            tenant_id=base_context.tenant_id,
            actor_id=base_context.actor_id,
            request_id=base_context.request_id,
        )
        unexpected = IntegrationUnexpectedError(context=optional_context)
        extra = unexpected.log_extra(object_id=device_id, exception_type=type(exc).__name__)
        logger.warning(
            "Optional detected-app integration degraded unexpectedly integration=%s",
            extra["integration"],
            extra=extra,
        )
        return None, True


def _log_software_persistence_failure(client: IntuneClient, device_id: str, exc: Exception) -> None:
    client_context = getattr(client, "context", None)
    base_context = (
        client_context
        if isinstance(client_context, IntegrationContext)
        else IntegrationContext(provider="microsoft-graph", operation="device_apps.persist")
    )
    context = IntegrationContext(
        provider=base_context.provider,
        operation="device_apps.persist",
        tenant_id=base_context.tenant_id,
        actor_id=base_context.actor_id,
        request_id=base_context.request_id,
    )
    unexpected = IntegrationUnexpectedError(context=context, cause_type=type(exc).__name__)
    extra = unexpected.log_extra(object_id=device_id)
    logger.warning(
        "Optional detected-app persistence degraded integration=%s",
        extra["integration"],
        extra=extra,
    )


def _sync_device_software(
    client: IntuneClient,
    device: IntuneDevicePayload,
    asset: _IntuneAsset,
    dry_run: bool,
) -> tuple[int, bool]:
    """Upsert InstalledSoftware records for all detected apps on a device."""

    device_id = device.get("id")
    if not device_id:
        return 0, False

    apps, degraded = _get_detected_apps_or_degrade(client, device_id)
    if apps is None:
        return 0, degraded

    count = 0
    now = timezone.now()

    for app in apps:
        app_name = (app.get("displayName") or "").strip()
        publisher = (app.get("publisher") or "").strip()
        version = (app.get("version") or "").strip()

        if not app_name:
            continue

        if dry_run:
            count += 1
            continue

        manufacturer = None
        if publisher:
            manufacturer, _ = Manufacturer.objects.get_or_create(
                name=publisher,
                defaults={"slug": _slugify(publisher)},
            )

        if manufacturer:
            # unscoped-objects: Software catalogue lookup/upsert for Intune sync
            software, _ = Software.objects.get_or_create(
                name=app_name,
                manufacturer=manufacturer,
            )
        else:
            # Without a publisher we can't satisfy the Software.manufacturer FK;
            # use/create an "Unknown" placeholder manufacturer.
            unknown_mfr, _ = Manufacturer.objects.get_or_create(
                name="Unknown",
                defaults={"slug": "unknown"},
            )
            # unscoped-objects: Software catalogue lookup/upsert for Intune sync
            software, _ = Software.objects.get_or_create(
                name=app_name,
                manufacturer=unknown_mfr,
            )

        try:
            # unscoped-objects: InstalledSoftware upsert anchored to already-scoped sync asset
            installed, created = InstalledSoftware.objects.update_or_create(
                asset=asset,
                software=software,
                version_detected=version,
                defaults={
                    "discovered_by_agent": "Intune",
                    "last_seen_date": now,
                },
            )
            count += 1
        # broad except: boundary-isolation: optional software persistence may degrade without invalidating asset sync
        except Exception as exc:
            _log_software_persistence_failure(client, device_id, exc)
            degraded = True

    return count, degraded


def _slugify(value: str) -> str:
    """Minimal slug generation matching Django's default slugify output."""
    value = value.lower().strip()
    value = re.sub(r"[^\w\s-]", "", value)
    value = re.sub(r"[\s_-]+", "-", value)
    value = value.strip("-")
    return value or "unknown"

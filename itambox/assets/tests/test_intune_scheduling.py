"""Tests for the #1258 WP4 Intune django-q2 schedule management.

Covers the scheduled entry point ``run_scheduled_intune_sync`` (overlap
guard, fail-closed precondition checks, fresh Job per run), the UI-managed
schedule lifecycle (``reconcile_intune_schedule``), the env-managed
reconciliation (``reconcile_env_intune_schedules``), the tenant-tombstone
cleanup signal and the five-field cron validator.
"""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django_q.models import Schedule

from assets.tasks import intune_sync
from assets.tasks.intune_sync import (
    DEFAULT_INTUNE_SCHEDULE_CRON,
    INTUNE_SYNC_TASK_PATH,
    active_intune_job,
    intune_schedule_name,
    intune_schedule_row,
    reconcile_env_intune_schedules,
    reconcile_intune_schedule,
    remove_intune_schedule_for_tenant,
    run_scheduled_intune_sync,
)
from core.models import Job, TenantIntegrationConfig
from core.schedules import valid_cron_expression
from core.tests.mixins import TenantTestMixin, grant
from organization.models import Role, Tenant
from organization.services.tenant_archive import archive_tenant

User = get_user_model()

INTUNE_ENV_ENTRY = {
    "azure_tenant_id": "azure-tenant",
    "client_id": "client-id",
    "client_secret": "client-secret",
}


def make_intune_row(tenant, *, enabled=True, settings_data=None):
    row = TenantIntegrationConfig.objects.create(
        tenant=tenant,
        config_type="intune",
        enabled=enabled,
        settings_data=settings_data or {},
    )
    row.set_secrets({"client_secret": "stored-secret"})
    row.save()
    return row


class ValidCronExpressionTests(TestCase):
    def test_accepts_five_field_expressions(self):
        self.assertTrue(valid_cron_expression("0 3 * * *"))
        self.assertTrue(valid_cron_expression("*/15 9-17 * * 1-5"))

    def test_rejects_non_five_field_and_malformed_expressions(self):
        self.assertFalse(valid_cron_expression("0 3 * * * *"))  # six fields (seconds)
        self.assertFalse(valid_cron_expression("0 3 * *"))  # four fields
        self.assertFalse(valid_cron_expression("not a cron"))
        self.assertFalse(valid_cron_expression("61 3 * * *"))
        self.assertFalse(valid_cron_expression(""))
        self.assertFalse(valid_cron_expression(None))
        self.assertFalse(valid_cron_expression(53))


class ScheduledIntuneSyncTests(TenantTestMixin, TestCase):
    """``run_scheduled_intune_sync`` precondition and overlap behavior."""

    def setUp(self):
        self.setup_tenant_context(name="Alpha", slug="alpha")

    def run_scheduled(self, tenant_id=None):
        with patch.object(intune_sync, "sync_tenant_intune") as mock_sync:
            run_scheduled_intune_sync(tenant_id if tenant_id is not None else self.tenant.pk)
        return mock_sync

    @override_settings(ITAMBOX_TENANT_INTUNE_CONFIGS={"alpha": INTUNE_ENV_ENTRY})
    def test_happy_path_creates_fresh_job_and_invokes_sync(self):
        mock_sync = self.run_scheduled()

        job = Job.objects.get(tenant=self.tenant, name="intune-sync:alpha")
        self.assertEqual(job.status, Job.STATUS_PENDING)
        self.assertEqual(job.data["scheduled"], True)
        self.assertEqual(job.data["dry_run"], False)
        # No configured actor: the first active superuser is the system
        # fallback (setup_tenant_context creates tenant_admin first).
        mock_sync.assert_called_once_with(
            tenant_id=self.tenant.pk,
            user_id=self.tenant_admin.pk,
            job_id=job.pk,
            dry_run=False,
        )

    @override_settings(ITAMBOX_TENANT_INTUNE_CONFIGS={"alpha": INTUNE_ENV_ENTRY})
    def test_overlap_guard_skips_when_a_job_is_pending(self):
        existing = Job.objects.create(name="intune-sync:alpha", tenant=self.tenant, status=Job.STATUS_PENDING)

        mock_sync = self.run_scheduled()

        self.assertEqual(Job.objects.filter(tenant=self.tenant).count(), 1)
        mock_sync.assert_not_called()
        self.assertEqual(active_intune_job(self.tenant.pk).pk, existing.pk)

    @override_settings(ITAMBOX_TENANT_INTUNE_CONFIGS={"alpha": INTUNE_ENV_ENTRY})
    def test_overlap_guard_skips_when_a_job_is_running(self):
        Job.objects.create(name="intune-sync:alpha", tenant=self.tenant, status=Job.STATUS_RUNNING)

        mock_sync = self.run_scheduled()

        self.assertEqual(Job.objects.filter(tenant=self.tenant).count(), 1)
        mock_sync.assert_not_called()

    @override_settings(ITAMBOX_TENANT_INTUNE_CONFIGS={"alpha": INTUNE_ENV_ENTRY})
    def test_completed_jobs_do_not_block_a_new_run(self):
        Job.objects.create(name="intune-sync:alpha", tenant=self.tenant, status=Job.STATUS_COMPLETED)

        mock_sync = self.run_scheduled()

        self.assertEqual(Job.objects.filter(tenant=self.tenant).count(), 2)
        mock_sync.assert_called_once()

    @override_settings(ITAMBOX_TENANT_INTUNE_CONFIGS={"alpha": INTUNE_ENV_ENTRY})
    def test_no_duplicate_jobs_across_repeated_fires(self):
        # The sync is mocked, so the first job stays PENDING: a second fire of
        # the schedule must stand down instead of stacking a duplicate job.
        first = self.run_scheduled()
        second = self.run_scheduled()

        self.assertEqual(first.call_count, 1)
        second.assert_not_called()
        self.assertEqual(Job.objects.filter(tenant=self.tenant, name="intune-sync:alpha").count(), 1)

    @override_settings(ITAMBOX_TENANT_INTUNE_CONFIGS={"alpha": INTUNE_ENV_ENTRY})
    def test_soft_deleted_tenant_fails_closed(self):
        self.tenant.delete()

        mock_sync = self.run_scheduled()

        mock_sync.assert_not_called()
        self.assertFalse(Job.objects.filter(tenant=self.tenant).exists())

    @override_settings(ITAMBOX_TENANT_INTUNE_CONFIGS={})
    def test_unconfigured_tenant_is_skipped(self):
        mock_sync = self.run_scheduled()

        mock_sync.assert_not_called()
        self.assertFalse(Job.objects.filter(tenant=self.tenant).exists())

    @override_settings(ITAMBOX_TENANT_INTUNE_CONFIGS={"alpha": {**INTUNE_ENV_ENTRY, "enabled": False}})
    def test_disabled_env_config_is_skipped(self):
        mock_sync = self.run_scheduled()

        mock_sync.assert_not_called()
        self.assertFalse(Job.objects.filter(tenant=self.tenant).exists())

    def test_disabled_db_config_is_skipped(self):
        make_intune_row(self.tenant, enabled=False)

        mock_sync = self.run_scheduled()

        mock_sync.assert_not_called()
        self.assertFalse(Job.objects.filter(tenant=self.tenant).exists())

    def test_db_backed_config_runs(self):
        make_intune_row(self.tenant)

        mock_sync = self.run_scheduled()

        mock_sync.assert_called_once()
        self.assertTrue(Job.objects.filter(tenant=self.tenant, name="intune-sync:alpha").exists())

    @override_settings(ITAMBOX_TENANT_INTUNE_CONFIGS={"alpha": {**INTUNE_ENV_ENTRY, "actor_user_id": 999999}})
    def test_missing_configured_actor_fails_closed(self):
        mock_sync = self.run_scheduled()

        mock_sync.assert_not_called()
        self.assertFalse(Job.objects.filter(tenant=self.tenant).exists())

    def test_inactive_configured_actor_fails_closed(self):
        actor = User.objects.create_user(username="actor", email="actor@example.com", password="password")
        actor.is_active = False
        actor.save()
        with override_settings(
            ITAMBOX_TENANT_INTUNE_CONFIGS={"alpha": {**INTUNE_ENV_ENTRY, "actor_user_id": actor.pk}}
        ):
            mock_sync = self.run_scheduled()

        mock_sync.assert_not_called()
        self.assertFalse(Job.objects.filter(tenant=self.tenant).exists())

    def test_configured_actor_without_tenant_access_fails_closed(self):
        # Active user, but no membership/grant on the tenant: TaskContext
        # refuse the actor-bound context, so no job may be created.
        actor = User.objects.create_user(username="stranger", email="stranger@example.com", password="password")
        with override_settings(
            ITAMBOX_TENANT_INTUNE_CONFIGS={"alpha": {**INTUNE_ENV_ENTRY, "actor_user_id": actor.pk}}
        ):
            mock_sync = self.run_scheduled()

        mock_sync.assert_not_called()
        self.assertFalse(Job.objects.filter(tenant=self.tenant).exists())

    def test_revoked_configured_actor_fails_closed(self):
        actor = User.objects.create_user(username="revoked", email="revoked@example.com", password="password")
        role = Role.objects.create(tenant=self.tenant, name="Revoked Role", permissions=[])
        grant(actor, self.tenant, role)
        with override_settings(
            ITAMBOX_TENANT_INTUNE_CONFIGS={"alpha": {**INTUNE_ENV_ENTRY, "actor_user_id": actor.pk}}
        ):
            # Access works while the grant is live…
            granted = self.run_scheduled()
            self.assertEqual(granted.call_count, 1)
            Job.objects.all().delete()

            # …and fails closed once the grant is revoked.
            actor.memberships.all().delete()
            revoked = self.run_scheduled()

        revoked.assert_not_called()
        self.assertFalse(Job.objects.filter(tenant=self.tenant).exists())

    def test_configured_active_member_acts_as_actor(self):
        actor = User.objects.create_user(username="member", email="member@example.com", password="password")
        role = Role.objects.create(tenant=self.tenant, name="Member Role", permissions=[])
        grant(actor, self.tenant, role)
        with override_settings(
            ITAMBOX_TENANT_INTUNE_CONFIGS={"alpha": {**INTUNE_ENV_ENTRY, "actor_user_id": actor.pk}}
        ):
            mock_sync = self.run_scheduled()

        job = Job.objects.get(tenant=self.tenant, name="intune-sync:alpha")
        mock_sync.assert_called_once_with(
            tenant_id=self.tenant.pk,
            user_id=actor.pk,
            job_id=job.pk,
            dry_run=False,
        )


class IntuneScheduleLifecycleTests(TenantTestMixin, TestCase):
    """UI-managed schedule registration/update/removal via reconcile_intune_schedule."""

    def setUp(self):
        self.setup_tenant_context(name="Alpha", slug="alpha")

    def schedules(self):
        return Schedule.objects.filter(func=INTUNE_SYNC_TASK_PATH, name=intune_schedule_name(self.tenant.pk))

    def test_enabled_row_with_cron_registers_schedule(self):
        row = make_intune_row(
            self.tenant,
            settings_data={"schedule_enabled": True, "schedule_cron": "0 3 * * *"},
        )

        reconcile_intune_schedule(self.tenant, row)

        schedule = self.schedules().get()
        self.assertEqual(schedule.cron, "0 3 * * *")
        self.assertEqual(schedule.schedule_type, Schedule.CRON)
        self.assertEqual(schedule.args, str(self.tenant.pk))
        self.assertEqual(schedule.repeats, -1)
        self.assertEqual(intune_schedule_row(self.tenant.pk).pk, schedule.pk)

    def test_missing_cron_falls_back_to_default(self):
        row = make_intune_row(self.tenant, settings_data={"schedule_enabled": True})

        reconcile_intune_schedule(self.tenant, row)

        self.assertEqual(self.schedules().get().cron, DEFAULT_INTUNE_SCHEDULE_CRON)

    def test_cron_update_refreshes_existing_schedule(self):
        row = make_intune_row(
            self.tenant,
            settings_data={"schedule_enabled": True, "schedule_cron": "0 3 * * *"},
        )
        reconcile_intune_schedule(self.tenant, row)
        row.settings_data["schedule_cron"] = "30 4 * * *"
        row.save()

        reconcile_intune_schedule(self.tenant, row)

        self.assertEqual(self.schedules().count(), 1)
        self.assertEqual(self.schedules().get().cron, "30 4 * * *")

    def test_repeated_reconcile_keeps_exactly_one_row(self):
        row = make_intune_row(
            self.tenant,
            settings_data={"schedule_enabled": True, "schedule_cron": "0 3 * * *"},
        )

        reconcile_intune_schedule(self.tenant, row)
        reconcile_intune_schedule(self.tenant, row)

        self.assertEqual(self.schedules().count(), 1)

    def test_scheduling_disabled_removes_schedule(self):
        row = make_intune_row(
            self.tenant,
            settings_data={"schedule_enabled": True, "schedule_cron": "0 3 * * *"},
        )
        reconcile_intune_schedule(self.tenant, row)
        row.settings_data["schedule_enabled"] = False
        row.save()

        reconcile_intune_schedule(self.tenant, row)

        self.assertFalse(self.schedules().exists())

    def test_invalid_cron_removes_schedule(self):
        row = make_intune_row(
            self.tenant,
            settings_data={"schedule_enabled": True, "schedule_cron": "0 3 * * *"},
        )
        reconcile_intune_schedule(self.tenant, row)
        row.settings_data["schedule_cron"] = "not-a-cron"
        row.save()

        reconcile_intune_schedule(self.tenant, row)

        self.assertFalse(self.schedules().exists())

    def test_disabled_row_removes_schedule(self):
        row = make_intune_row(
            self.tenant,
            settings_data={"schedule_enabled": True, "schedule_cron": "0 3 * * *"},
        )
        reconcile_intune_schedule(self.tenant, row)
        row.enabled = False
        row.save()

        reconcile_intune_schedule(self.tenant, row)

        self.assertFalse(self.schedules().exists())

    def test_soft_deleted_row_removes_schedule(self):
        row = make_intune_row(
            self.tenant,
            settings_data={"schedule_enabled": True, "schedule_cron": "0 3 * * *"},
        )
        reconcile_intune_schedule(self.tenant, row)
        row.delete()

        reconcile_intune_schedule(self.tenant, row)

        self.assertFalse(self.schedules().exists())

    def test_remove_intune_schedule_for_tenant(self):
        row = make_intune_row(
            self.tenant,
            settings_data={"schedule_enabled": True, "schedule_cron": "0 3 * * *"},
        )
        reconcile_intune_schedule(self.tenant, row)

        remove_intune_schedule_for_tenant(self.tenant.pk)

        self.assertFalse(self.schedules().exists())

    def test_tenant_tombstone_removes_schedule(self):
        row = make_intune_row(
            self.tenant,
            settings_data={"schedule_enabled": True, "schedule_cron": "0 3 * * *"},
        )
        reconcile_intune_schedule(self.tenant, row)
        self.assertTrue(self.schedules().exists())

        # The canonical archival flow tombstones the tenant (integration
        # configs are KEEP relations and stay as inert rows); the post_save
        # tombstone receiver removes the django-q2 schedule.
        archive_tenant(self.tenant)

        self.assertFalse(self.schedules().exists())


class EnvIntuneScheduleReconciliationTests(TenantTestMixin, TestCase):
    """Env-managed schedule_cron reconciliation (GitOps parity)."""

    def setUp(self):
        self.setup_tenant_context(name="Alpha", slug="alpha")
        self.beta = Tenant.objects.create(name="Beta", slug="beta")

    def schedules(self, tenant):
        return Schedule.objects.filter(func=INTUNE_SYNC_TASK_PATH, name=intune_schedule_name(tenant.pk))

    @override_settings(ITAMBOX_TENANT_INTUNE_CONFIGS={"alpha": {**INTUNE_ENV_ENTRY, "schedule_cron": "0 3 * * *"}})
    def test_env_entry_with_cron_registers_schedule(self):
        reconcile_env_intune_schedules()

        schedule = self.schedules(self.tenant).get()
        self.assertEqual(schedule.cron, "0 3 * * *")
        self.assertEqual(schedule.args, str(self.tenant.pk))

    @override_settings(ITAMBOX_TENANT_INTUNE_CONFIGS={"alpha": {**INTUNE_ENV_ENTRY, "schedule_cron": "0 3 * * *"}})
    def test_reconciliation_is_idempotent(self):
        reconcile_env_intune_schedules()
        reconcile_env_intune_schedules()

        self.assertEqual(self.schedules(self.tenant).count(), 1)

    @override_settings(ITAMBOX_TENANT_INTUNE_CONFIGS={"alpha": INTUNE_ENV_ENTRY})
    def test_env_entry_without_cron_removes_schedule(self):
        row = make_intune_row(
            self.tenant,
            settings_data={"schedule_enabled": True, "schedule_cron": "0 3 * * *"},
        )
        reconcile_intune_schedule(self.tenant, row)
        self.assertTrue(self.schedules(self.tenant).exists())

        reconcile_env_intune_schedules()

        self.assertFalse(self.schedules(self.tenant).exists())

    @override_settings(ITAMBOX_TENANT_INTUNE_CONFIGS={"alpha": {**INTUNE_ENV_ENTRY, "schedule_cron": "0 3 * * *"}})
    def test_disabled_env_entry_removes_schedule(self):
        reconcile_env_intune_schedules()
        self.assertTrue(self.schedules(self.tenant).exists())

        with override_settings(
            ITAMBOX_TENANT_INTUNE_CONFIGS={
                "alpha": {**INTUNE_ENV_ENTRY, "schedule_cron": "0 3 * * *", "enabled": False}
            }
        ):
            reconcile_env_intune_schedules()

        self.assertFalse(self.schedules(self.tenant).exists())

    @override_settings(ITAMBOX_TENANT_INTUNE_CONFIGS={"alpha": {**INTUNE_ENV_ENTRY, "schedule_cron": "0 3 * * *"}})
    def test_tombstoned_tenant_schedule_is_removed(self):
        reconcile_env_intune_schedules()
        self.assertTrue(self.schedules(self.tenant).exists())
        self.tenant.delete()
        # The tombstone signal already removed the row; the reconciliation is
        # the safety net for rows left behind by older runs.
        Schedule.objects.create(
            func=INTUNE_SYNC_TASK_PATH,
            name=intune_schedule_name(self.tenant.pk),
            args=str(self.tenant.pk),
            schedule_type=Schedule.CRON,
            cron="0 3 * * *",
        )

        reconcile_env_intune_schedules()

        self.assertFalse(self.schedules(self.tenant).exists())

    @override_settings(ITAMBOX_TENANT_INTUNE_CONFIGS={"alpha": {**INTUNE_ENV_ENTRY, "schedule_cron": "0 3 * * *"}})
    def test_ui_managed_tenant_schedule_is_left_untouched(self):
        # Beta has no env entry: its UI-managed schedule must survive an
        # env reconciliation for other tenants.
        row = make_intune_row(
            self.beta,
            settings_data={"schedule_enabled": True, "schedule_cron": "15 2 * * *"},
        )
        reconcile_intune_schedule(self.beta, row)

        reconcile_env_intune_schedules()

        self.assertEqual(self.schedules(self.beta).get().cron, "15 2 * * *")
        self.assertEqual(self.schedules(self.tenant).get().cron, "0 3 * * *")

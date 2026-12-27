"""UI tests for the #1258 WP4 Intune schedule and dry-run sync controls.

Covers the Intune config form's schedule fields (five-field cron
validation), the schedule registration/removal wired to the config
save/delete views on transaction commit, and the POST-only "Run Dry-Run
Sync" action (enqueue contract, tenant-anchored permissions, overlap
guard, env-managed configs).
"""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django_q.models import Schedule

from assets.tasks.intune_sync import INTUNE_SYNC_TASK_PATH, intune_schedule_name
from core.models import Job, TenantIntegrationConfig
from core.tests.mixins import TenantTestMixin
from organization.forms.integration_config_forms import IntuneConfigForm
from organization.models import Tenant

User = get_user_model()

VIEW_PERM = "core.view_tenantintegrationconfig"
CHANGE_PERM = "core.change_tenantintegrationconfig"
DELETE_PERM = "core.delete_tenantintegrationconfig"
ALL_PERMS = [VIEW_PERM, CHANGE_PERM, DELETE_PERM, "organization.view_tenant"]

INTUNE_POST = {
    "enabled": "on",
    "azure_tenant_id": "azure-tenant",
    "client_id": "client-id",
    "client_secret": "super-secret-value",
    "default_status": "deployable",
    "sync_software": "on",
    "schedule_enabled": "on",
    "schedule_cron": "0 3 * * *",
}

ENV_INTUNE_ENTRY = {
    "azure_tenant_id": "env-azure-tenant",
    "client_id": "env-client-id",
    "client_secret": "env-client-secret",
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


class IntuneConfigFormScheduleTests(TestCase):
    """Five-field cron validation on the Intune config form."""

    def build_form(self, **overrides):
        data = {**INTUNE_POST, **overrides}
        return IntuneConfigForm(data=data, tenant=None, row=None, user=None)

    def test_valid_cron_is_accepted(self):
        form = self.build_form()
        self.assertTrue(form.is_valid(), form.errors)

    def test_schedule_enabled_without_cron_uses_the_default(self):
        data = {key: value for key, value in INTUNE_POST.items() if key != "schedule_cron"}
        form = IntuneConfigForm(data=data, tenant=None, row=None, user=None)
        self.assertTrue(form.is_valid(), form.errors)

    def test_invalid_cron_is_rejected_when_scheduling_is_enabled(self):
        form = self.build_form(schedule_cron="not-a-cron")
        self.assertFalse(form.is_valid())
        self.assertIn("schedule_cron", form.errors)

    def test_six_field_cron_is_rejected(self):
        form = self.build_form(schedule_cron="0 3 * * * *")
        self.assertFalse(form.is_valid())
        self.assertIn("schedule_cron", form.errors)

    def test_invalid_cron_is_tolerated_when_scheduling_is_disabled(self):
        data = {**INTUNE_POST, "schedule_cron": "not-a-cron"}
        data.pop("schedule_enabled")
        form = IntuneConfigForm(data=data, tenant=None, row=None, user=None)
        self.assertTrue(form.is_valid(), form.errors)


class IntuneScheduleUiTests(TenantTestMixin, TestCase):
    """Schedule lifecycle wired to the config save/delete views."""

    def setUp(self):
        cache.clear()
        self.setup_tenant_context(name="Alpha", slug="alpha", permissions=ALL_PERMS)
        self.beta = Tenant.objects.create(name="Beta", slug="beta")
        self.outsider = User.objects.create_user(username="outsider", email="out@example.com", password="password")

    def login_alpha_admin(self):
        self.client_login_to_tenant(self.tenant_user, self.tenant)

    def edit_url(self, tenant=None):
        return reverse(
            "organization:tenant_integration_config_edit",
            kwargs={"pk": (tenant or self.tenant).pk, "config_type": "intune"},
        )

    def delete_url(self, tenant=None):
        return reverse(
            "organization:tenant_integration_config_delete",
            kwargs={"pk": (tenant or self.tenant).pk, "config_type": "intune"},
        )

    def detail_url(self, tenant=None):
        return reverse(
            "organization:tenant_integration_config_detail",
            kwargs={"pk": (tenant or self.tenant).pk, "config_type": "intune"},
        )

    def schedules(self, tenant=None):
        return Schedule.objects.filter(
            func=INTUNE_SYNC_TASK_PATH, name=intune_schedule_name((tenant or self.tenant).pk)
        )

    def test_save_with_schedule_registers_on_commit(self):
        self.login_alpha_admin()

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.edit_url(), INTUNE_POST)

        self.assertEqual(response.status_code, 302)
        schedule = self.schedules().get()
        self.assertEqual(schedule.cron, "0 3 * * *")
        self.assertEqual(schedule.schedule_type, Schedule.CRON)
        self.assertEqual(schedule.args, str(self.tenant.pk))
        self.assertEqual(schedule.repeats, -1)

    def test_save_without_schedule_registers_nothing(self):
        self.login_alpha_admin()
        data = {key: value for key, value in INTUNE_POST.items() if key != "schedule_enabled"}

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.edit_url(), data)

        self.assertEqual(response.status_code, 302)
        self.assertFalse(self.schedules().exists())

    def test_resave_with_new_cron_updates_the_single_schedule(self):
        self.login_alpha_admin()
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.edit_url(), INTUNE_POST)

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.edit_url(), {**INTUNE_POST, "schedule_cron": "30 4 * * *"})

        self.assertEqual(self.schedules().count(), 1)
        self.assertEqual(self.schedules().get().cron, "30 4 * * *")

    def test_disabling_scheduling_removes_the_schedule(self):
        self.login_alpha_admin()
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.edit_url(), INTUNE_POST)
        self.assertTrue(self.schedules().exists())

        data = {key: value for key, value in INTUNE_POST.items() if key != "schedule_enabled"}
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.edit_url(), data)

        self.assertFalse(self.schedules().exists())

    def test_disabling_the_config_removes_the_schedule(self):
        self.login_alpha_admin()
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.edit_url(), INTUNE_POST)
        self.assertTrue(self.schedules().exists())

        data = {key: value for key, value in INTUNE_POST.items() if key != "enabled"}
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.edit_url(), data)

        self.assertFalse(self.schedules().exists())

    def test_invalid_form_leaves_no_schedule(self):
        self.login_alpha_admin()

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.edit_url(), {**INTUNE_POST, "schedule_cron": "not-a-cron"})

        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.schedules().exists())
        self.assertFalse(TenantIntegrationConfig.objects.filter(tenant=self.tenant).exists())

    def test_delete_removes_the_schedule_on_commit(self):
        self.login_alpha_admin()
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.edit_url(), INTUNE_POST)
        self.assertTrue(self.schedules().exists())

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.delete_url())

        self.assertEqual(response.status_code, 302)
        self.assertFalse(self.schedules().exists())

    def test_env_pinned_config_refuses_mutation_and_keeps_env_schedule(self):
        self.login_alpha_admin()
        with override_settings(ITAMBOX_TENANT_INTUNE_CONFIGS={"alpha": ENV_INTUNE_ENTRY}):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(self.edit_url(), INTUNE_POST)

        self.assertEqual(response.status_code, 409)
        self.assertFalse(self.schedules().exists())

    def test_detail_page_shows_schedule_status_and_dry_run_button(self):
        self.login_alpha_admin()
        make_intune_row(
            self.tenant,
            settings_data={"schedule_enabled": True, "schedule_cron": "0 3 * * *"},
        )
        from assets.tasks.intune_sync import reconcile_intune_schedule

        reconcile_intune_schedule(self.tenant, TenantIntegrationConfig.objects.get(tenant=self.tenant))

        response = self.client.get(self.detail_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Scheduled sync")
        self.assertContains(response, "Run Dry-Run Sync")
        self.assertContains(response, "0 3 * * *")

    def test_detail_page_hides_dry_run_button_when_unconfigured(self):
        self.login_alpha_admin()

        response = self.client.get(self.detail_url())

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Run Dry-Run Sync")


class IntuneDryRunSyncViewTests(TenantTestMixin, TestCase):
    """POST-only "Run Dry-Run Sync" action."""

    def setUp(self):
        cache.clear()
        self.setup_tenant_context(name="Alpha", slug="alpha", permissions=ALL_PERMS)
        self.beta = Tenant.objects.create(name="Beta", slug="beta")
        self.outsider = User.objects.create_user(username="outsider", email="out@example.com", password="password")
        self.member = User.objects.create_user(username="member", email="member@example.com", password="password")

    def login_alpha_admin(self):
        self.client_login_to_tenant(self.tenant_user, self.tenant)

    def dry_run_url(self, tenant=None, config_type="intune"):
        return reverse(
            "organization:tenant_integration_dry_run_sync",
            kwargs={"pk": (tenant or self.tenant).pk, "config_type": config_type},
        )

    def detail_url(self, tenant=None):
        return reverse(
            "organization:tenant_integration_config_detail",
            kwargs={"pk": (tenant or self.tenant).pk, "config_type": "intune"},
        )

    def post_dry_run(self, tenant=None, config_type="intune"):
        with patch("organization.views.integration_config_views.async_task") as mock_async:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(self.dry_run_url(tenant, config_type))
        return response, mock_async

    def test_enqueue_creates_job_and_dispatches_dry_run_task(self):
        self.login_alpha_admin()
        make_intune_row(self.tenant)

        response, mock_async = self.post_dry_run()

        job = Job.objects.get(tenant=self.tenant)
        self.assertEqual(job.name, "intune-sync:alpha")
        self.assertEqual(job.data["dry_run"], True)
        self.assertEqual(job.status, Job.STATUS_PENDING)
        mock_async.assert_called_once_with(
            "assets.tasks.intune_sync.sync_tenant_intune",
            tenant_id=self.tenant.pk,
            user_id=self.tenant_user.pk,
            job_id=job.pk,
            dry_run=True,
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("job_detail", kwargs={"pk": job.pk}))

    def test_get_is_not_allowed(self):
        self.login_alpha_admin()
        make_intune_row(self.tenant)

        response = self.client.get(self.dry_run_url())

        self.assertEqual(response.status_code, 405)

    def test_non_intune_config_type_is_404(self):
        self.login_alpha_admin()

        response, mock_async = self.post_dry_run(config_type="oidc")

        self.assertEqual(response.status_code, 404)
        mock_async.assert_not_called()

    def test_missing_config_refuses_without_a_job(self):
        self.login_alpha_admin()

        response, mock_async = self.post_dry_run()

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, self.detail_url())
        self.assertFalse(Job.objects.filter(tenant=self.tenant).exists())
        mock_async.assert_not_called()

    def test_disabled_config_refuses_without_a_job(self):
        self.login_alpha_admin()
        make_intune_row(self.tenant, enabled=False)

        response, mock_async = self.post_dry_run()

        self.assertEqual(response.status_code, 302)
        self.assertFalse(Job.objects.filter(tenant=self.tenant).exists())
        mock_async.assert_not_called()

    def test_active_job_refuses_a_duplicate(self):
        self.login_alpha_admin()
        make_intune_row(self.tenant)
        Job.objects.create(name="intune-sync:alpha", tenant=self.tenant, status=Job.STATUS_PENDING)

        response, mock_async = self.post_dry_run()

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, self.detail_url())
        self.assertEqual(Job.objects.filter(tenant=self.tenant).count(), 1)
        mock_async.assert_not_called()

    def test_env_managed_config_can_run_a_dry_run(self):
        self.login_alpha_admin()
        with override_settings(ITAMBOX_TENANT_INTUNE_CONFIGS={"alpha": ENV_INTUNE_ENTRY}):
            response, mock_async = self.post_dry_run()

        self.assertEqual(response.status_code, 302)
        self.assertEqual(Job.objects.filter(tenant=self.tenant).count(), 1)
        mock_async.assert_called_once()

    def test_member_without_change_permission_is_refused(self):
        make_intune_row(self.tenant)
        self.client_login_to_tenant(self.member, self.tenant, role_permissions=["organization.view_tenant"])

        response, mock_async = self.post_dry_run()

        self.assertEqual(response.status_code, 403)
        self.assertFalse(Job.objects.filter(tenant=self.tenant).exists())
        mock_async.assert_not_called()

    def test_outsider_gets_404(self):
        make_intune_row(self.tenant)
        self.client.force_login(self.outsider)

        response, mock_async = self.post_dry_run()

        self.assertEqual(response.status_code, 404)
        mock_async.assert_not_called()

    def test_other_tenant_admin_gets_404(self):
        make_intune_row(self.tenant)
        beta_admin = User.objects.create_user(username="beta_admin", email="beta@example.com", password="password")
        self.client_login_to_tenant(beta_admin, self.beta, role_permissions=ALL_PERMS)

        response, mock_async = self.post_dry_run()

        self.assertEqual(response.status_code, 404)
        mock_async.assert_not_called()

    def test_htmx_request_gets_hx_redirect(self):
        self.login_alpha_admin()
        make_intune_row(self.tenant)

        with patch("organization.views.integration_config_views.async_task"):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(self.dry_run_url(), HTTP_HX_REQUEST="true")

        job = Job.objects.get(tenant=self.tenant)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["HX-Redirect"], reverse("job_detail", kwargs={"pk": job.pk}))

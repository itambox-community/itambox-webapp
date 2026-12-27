"""Tests for the #1258 WP3 install-wide Admin Config UI (requisition auto-approval).

Covers the superuser-only boundary, the env-over-UI read-only contract with
the 409 mutation guard, UI-managed persistence with global audit attribution,
threshold validation and the HTMX dry-run test action.
"""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from core.config_diagnostics import DiagnosticCheck, DiagnosticResult
from core.models import ObjectChange, TenantIntegrationConfig
from core.tests.mixins import TenantTestMixin

User = get_user_model()

PAGE_URL = reverse("integration_auto_approval")
TEST_URL = reverse("integration_auto_approval_test")


def make_result(passed=True):
    status = "passed" if passed else "failed"
    return DiagnosticResult(
        "requisition_auto_approval",
        (DiagnosticCheck("auto_approval.thresholds", status, "Constant message."),),
    )


class AutoApprovalUITests(TenantTestMixin, TestCase):
    def setUp(self):
        cache.clear()
        self.setup_tenant_context(name="Alpha", slug="alpha")
        self.superuser = User.objects.create_superuser(username="root", email="root@example.com", password="password")

    def login_superuser(self):
        self.client.force_login(self.superuser)

    def test_anonymous_is_redirected_to_login(self):
        response = self.client.get(PAGE_URL)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response.url)

    def test_non_superuser_gets_403(self):
        self.client.force_login(self.tenant_user)
        response = self.client.get(PAGE_URL)
        self.assertEqual(response.status_code, 403)
        response = self.client.post(PAGE_URL, data={"enabled": "on", "accessory": "3"})
        self.assertEqual(response.status_code, 403)

    def test_tenant_admin_with_change_perm_still_gets_403(self):
        """Install-wide configuration is superuser-only, role grants do not widen it."""
        self.client_login_to_tenant(
            self.tenant_user,
            self.tenant,
            role_permissions=["core.view_tenantintegrationconfig", "core.change_tenantintegrationconfig"],
        )
        response = self.client.get(PAGE_URL)
        self.assertEqual(response.status_code, 403)

    def test_superuser_gets_form(self):
        self.login_superuser()
        response = self.client.get(PAGE_URL)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="integration-config-form"')

    def test_create_persists_thresholds_with_global_audit(self):
        self.login_superuser()
        response = self.client.post(PAGE_URL, data={"enabled": "on", "accessory": "3", "consumable": "5"})
        self.assertEqual(response.status_code, 302)
        row = TenantIntegrationConfig.objects.get(config_type="requisition_auto_approval", tenant__isnull=True)
        self.assertEqual(row.settings_data, {"accessory": 3, "consumable": 5})
        change = ObjectChange._base_manager.get(changed_object_id=row.pk, action="create")
        self.assertIsNone(change.tenant)

    def test_negative_threshold_is_rejected(self):
        self.login_superuser()
        response = self.client.post(PAGE_URL, data={"enabled": "on", "accessory": "-1"})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(TenantIntegrationConfig.all_objects.exists())

    def test_enabled_without_thresholds_is_rejected(self):
        self.login_superuser()
        response = self.client.post(PAGE_URL, data={"enabled": "on"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Set at least one threshold")
        self.assertFalse(TenantIntegrationConfig.all_objects.exists())

    def test_update_existing_row(self):
        self.login_superuser()
        self.client.post(PAGE_URL, data={"enabled": "on", "accessory": "3"})
        response = self.client.post(PAGE_URL, data={"enabled": "on", "accessory": "7"})
        self.assertEqual(response.status_code, 302)
        row = TenantIntegrationConfig.objects.get(config_type="requisition_auto_approval", tenant__isnull=True)
        self.assertEqual(row.settings_data, {"accessory": 7})

    def test_test_action_records_result_on_saved_row(self):
        self.login_superuser()
        self.client.post(PAGE_URL, data={"enabled": "on", "accessory": "3"})
        with patch("core.views.integration_config.run_diagnostics", return_value=make_result()):
            response = self.client.post(TEST_URL)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Constant message.")
        row = TenantIntegrationConfig.objects.get(config_type="requisition_auto_approval", tenant__isnull=True)
        self.assertEqual(row.last_test_status, "passed")

    def test_test_action_does_not_record_draft(self):
        self.login_superuser()
        self.client.post(PAGE_URL, data={"enabled": "on", "accessory": "3"})
        with patch("core.views.integration_config.run_diagnostics", return_value=make_result()):
            response = self.client.post(TEST_URL, data={"enabled": "on", "accessory": "9"})
        self.assertEqual(response.status_code, 200)
        row = TenantIntegrationConfig.objects.get(config_type="requisition_auto_approval", tenant__isnull=True)
        self.assertIsNone(row.last_tested_at)

    def test_test_action_requires_superuser(self):
        self.client.force_login(self.tenant_user)
        response = self.client.post(TEST_URL)
        self.assertEqual(response.status_code, 403)

    def test_test_action_rate_limited(self):
        self.login_superuser()
        self.client.post(PAGE_URL, data={"enabled": "on", "accessory": "3"})
        with patch("core.views.integration_config.run_diagnostics", return_value=make_result()):
            for _ in range(10):
                response = self.client.post(TEST_URL)
                self.assertEqual(response.status_code, 200)
            response = self.client.post(TEST_URL)
        self.assertEqual(response.status_code, 429)


class AutoApprovalEnvManagedTests(TenantTestMixin, TestCase):
    """Environment-pinned auto-approval is read-only and refuses mutations."""

    def setUp(self):
        cache.clear()
        self.setup_tenant_context(name="Alpha", slug="alpha")
        self.superuser = User.objects.create_superuser(username="root", email="root@example.com", password="password")
        self.env_override = override_settings(ITAMBOX_REQUISITION_AUTO_APPROVAL_THRESHOLDS={"accessory": 4})
        self.env_override.enable()
        self.addCleanup(self.env_override.disable)
        self.client.force_login(self.superuser)

    def test_read_only_rendering_names_env_var(self):
        response = self.client.get(PAGE_URL)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "ITAMBOX_REQUISITION_AUTO_APPROVAL_THRESHOLDS")
        self.assertContains(response, "Env")
        self.assertNotContains(response, 'id="integration-config-form"')

    def test_post_returns_409(self):
        response = self.client.post(PAGE_URL, data={"enabled": "on", "accessory": "9"})
        self.assertEqual(response.status_code, 409)
        self.assertFalse(TenantIntegrationConfig.all_objects.exists())

    def test_test_action_allowed_but_not_recorded(self):
        with patch("core.views.integration_config.run_diagnostics", return_value=make_result()):
            response = self.client.post(TEST_URL)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(TenantIntegrationConfig.all_objects.exists())

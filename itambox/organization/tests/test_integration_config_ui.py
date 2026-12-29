"""Tests for the #1258 WP3 Admin Config UI (per-tenant integration configuration).

Covers the env-over-UI contract (read-only rendering, 409 mutation guard,
secret masking), UI-managed create/edit/rotate/preserve/clear/delete with
audit history, tenant-anchored permissions and isolation, the superuser-only
login-discovery claim policy, the provider-role-mapping escalation guard,
the HTMX test-connection action (recorded vs. draft payloads, rate limit)
and menu/tab routing.
"""

import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.test import TestCase, override_settings
from django.urls import reverse

from core import config_store
from core.config_diagnostics import DiagnosticCheck, DiagnosticResult
from core.models import ObjectChange, TenantIntegrationConfig, TenantLoginDomain
from core.tests.mixins import TenantTestMixin
from organization.models import Tenant

User = get_user_model()

VIEW_PERM = "core.view_tenantintegrationconfig"
CHANGE_PERM = "core.change_tenantintegrationconfig"
DELETE_PERM = "core.delete_tenantintegrationconfig"
# view_tenant is included so the role can open the tenant detail page that
# hosts the Integrations & SSO tab; the integration codenames gate the UI.
ALL_PERMS = [VIEW_PERM, CHANGE_PERM, DELETE_PERM, "organization.view_tenant"]

OIDC_POST = {
    "enabled": "on",
    "OIDC_RP_CLIENT_ID": "itambox",
    "OIDC_RP_CLIENT_SECRET": "super-secret-value",
    "OIDC_OP_ISSUER": "https://idp.example.com/",
    "OIDC_OP_AUTHORIZATION_ENDPOINT": "https://idp.example.com/authorize",
    "OIDC_OP_TOKEN_ENDPOINT": "https://idp.example.com/token",
    "OIDC_OP_USER_ENDPOINT": "https://idp.example.com/userinfo",
    "OIDC_RP_SIGN_ALGO": "RS256",
    "OIDC_RP_SCOPES": "openid email profile",
}

ENV_OIDC_ENTRY = {
    "OIDC_RP_CLIENT_ID": "env-client",
    "OIDC_RP_CLIENT_SECRET": "env-secret-value",
    "OIDC_OP_ISSUER": "https://env-idp.example.com/",
    "OIDC_OP_AUTHORIZATION_ENDPOINT": "https://env-idp.example.com/authorize",
    "OIDC_OP_TOKEN_ENDPOINT": "https://env-idp.example.com/token",
    "OIDC_OP_USER_ENDPOINT": "https://env-idp.example.com/userinfo",
}

SAML_METADATA_XML = (
    '<EntityDescriptor xmlns="urn:oasis:names:tc:SAML:2.0:metadata" entityID="https://idp.example.com/metadata">'
    '<IDPSSODescriptor protocolSupportEnumeration="urn:oasis:names:tc:SAML:2.0:protocol">'
    '<KeyDescriptor use="signing">'
    '<KeyInfo xmlns="http://www.w3.org/2000/09/xmldsig#">'
    "<X509Data><X509Certificate>FAKEBASE64CERT</X509Certificate></X509Data>"
    "</KeyInfo>"
    "</KeyDescriptor>"
    '<SingleSignOnService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect" '
    'Location="https://idp.example.com/sso"/>'
    "</IDPSSODescriptor>"
    "</EntityDescriptor>"
)

SAML_POST = {
    "enabled": "on",
    "entityid": "https://sp.example.com/saml2/metadata/",
    "base_url": "https://sp.example.com",
    "metadata": json.dumps({"inline": [SAML_METADATA_XML]}),
    "want_assertions_signed": "on",
    "want_response_signed": "on",
    "SAML_CREATE_UNKNOWN_USER": "on",
}

#: A draft LDAP payload naming an arbitrary internal host: the port-scan
#: vector #1319 closes. ldaps:// keeps the form valid in every environment.
LDAP_POST = {
    "enabled": "on",
    "SERVER_URI": "ldaps://10.0.0.5:636",
    "BIND_DN": "cn=admin,dc=example,dc=com",
    "USER_SEARCH": json.dumps(
        {"base_dn": "ou=users,dc=example,dc=com", "filter": "(uid=%(user)s)", "scope": "SUBTREE"}
    ),
}


def make_result(config_type="oidc", passed=True):
    status = "passed" if passed else "failed"
    return DiagnosticResult(config_type, (DiagnosticCheck(f"{config_type}.payload", status, "Constant message."),))


class IntegrationConfigTestBase(TenantTestMixin, TestCase):
    """Two tenants, a per-tenant admin, an outsider and a superuser."""

    def setUp(self):
        cache.clear()
        self.setup_tenant_context(name="Alpha", slug="alpha", permissions=ALL_PERMS)
        self.beta = Tenant.objects.create(name="Beta", slug="beta")
        self.superuser = User.objects.create_superuser(username="root", email="root@example.com", password="password")
        self.outsider = User.objects.create_user(username="outsider", email="out@example.com", password="password")
        self.beta_admin = User.objects.create_user(username="beta_admin", email="beta@example.com", password="password")
        # Member of alpha with tenant visibility but no integration permissions.
        self.member = User.objects.create_user(username="member", email="member@example.com", password="password")

    def login_alpha_admin(self):
        self.client_login_to_tenant(self.tenant_user, self.tenant)

    def login_member(self):
        self.client_login_to_tenant(self.member, self.tenant, role_permissions=["organization.view_tenant"])

    def login_beta_admin(self):
        self.client_login_to_tenant(self.beta_admin, self.beta, role_permissions=ALL_PERMS)

    def login_superuser(self, *, global_view=True):
        self.client.force_login(self.superuser)
        if not global_view:
            session = self.client.session
            session["active_tenant_id"] = self.tenant.pk
            session.save()

    @staticmethod
    def url(name, tenant, config_type, *args):
        return reverse(f"organization:{name}", kwargs={"pk": tenant.pk, "config_type": config_type})

    def detail_url(self, tenant, config_type):
        return self.url("tenant_integration_config_detail", tenant, config_type)

    def edit_url(self, tenant, config_type):
        return self.url("tenant_integration_config_edit", tenant, config_type)

    def delete_url(self, tenant, config_type):
        return self.url("tenant_integration_config_delete", tenant, config_type)

    def conn_test_url(self, tenant, config_type):
        return self.url("tenant_integration_config_test", tenant, config_type)

    def create_oidc_row(self, tenant, **overrides):
        """A saved UI-managed OIDC row, written through the model contract."""
        payload = dict(OIDC_POST)
        payload.pop("enabled")
        payload.update(overrides)
        settings_data, secrets = config_store.split_secrets(config_store.CONFIG_OIDC, payload)
        row = TenantIntegrationConfig(tenant=tenant, config_type=config_store.CONFIG_OIDC, settings_data=settings_data)
        row.set_secrets(secrets)
        row.save()
        return row

    def create_ldap_row(self, tenant, **overrides):
        """A saved UI-managed LDAP row pointing at the tenant's own directory."""
        payload = {
            "SERVER_URI": "ldaps://directory.alpha.example:636",
            "BIND_DN": "cn=admin,dc=alpha,dc=example,dc=com",
            "USER_SEARCH": {"base_dn": "ou=users,dc=alpha,dc=example,dc=com", "filter": "(uid=%(user)s)"},
        }
        payload.update(overrides)
        settings_data, secrets = config_store.split_secrets(config_store.CONFIG_LDAP, payload)
        row = TenantIntegrationConfig(tenant=tenant, config_type=config_store.CONFIG_LDAP, settings_data=settings_data)
        row.set_secrets(secrets)
        row.save()
        return row


class OverviewViewTests(IntegrationConfigTestBase):
    def test_overview_lists_only_scoped_tenants_for_tenant_admin(self):
        self.login_alpha_admin()
        response = self.client.get(reverse("organization:integration_overview"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Alpha")
        self.assertNotContains(response, "Beta")

    def test_overview_superuser_global_view_sees_all_tenants(self):
        self.login_superuser()
        response = self.client.get(reverse("organization:integration_overview"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Alpha")
        self.assertContains(response, "Beta")

    def test_overview_shows_not_configured_badge(self):
        self.login_alpha_admin()
        response = self.client.get(reverse("organization:integration_overview"))
        self.assertContains(response, "Not configured")

    def test_overview_shows_ui_badge_and_test_status_for_saved_row(self):
        row = self.create_oidc_row(self.tenant)
        row.last_test_status = "passed"
        row.save(update_fields=["last_test_status", "updated_at"])
        self.login_alpha_admin()
        response = self.client.get(reverse("organization:integration_overview"))
        self.assertContains(response, "UI")
        self.assertContains(response, "Test passed")

    def test_overview_requires_authentication(self):
        response = self.client.get(reverse("organization:integration_overview"))
        self.assertEqual(response.status_code, 302)

    def test_outsider_sees_no_tenants(self):
        self.client_login_to_tenant(self.outsider, self.tenant)
        response = self.client.get(reverse("organization:integration_overview"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Alpha")
        self.assertNotContains(response, "Beta")


class EnvManagedReadOnlyTests(IntegrationConfigTestBase):
    """Environment-pinned entries are read-only in the UI and refuse mutations."""

    def setUp(self):
        super().setUp()
        self.env_override = override_settings(ITAMBOX_TENANT_OIDC_CONFIGS={"alpha": dict(ENV_OIDC_ENTRY)})
        self.env_override.enable()
        self.addCleanup(self.env_override.disable)

    def test_detail_renders_env_badge_and_names_env_var(self):
        self.login_alpha_admin()
        response = self.client.get(self.detail_url(self.tenant, "oidc"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Env")
        self.assertContains(response, "ITAMBOX_TENANT_OIDC_CONFIGS")

    def test_detail_never_renders_env_secret(self):
        self.login_alpha_admin()
        response = self.client.get(self.detail_url(self.tenant, "oidc"))
        self.assertNotContains(response, "env-secret-value")
        self.assertContains(response, "••••••••")

    def test_edit_get_renders_read_only_without_form(self):
        self.login_alpha_admin()
        response = self.client.get(self.edit_url(self.tenant, "oidc"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'id="integration-config-form"')
        self.assertNotContains(response, "env-secret-value")
        # Non-secret values render read-only for verification; only secrets stay masked.
        self.assertContains(response, "env-client")

    def test_edit_post_returns_409(self):
        self.login_alpha_admin()
        response = self.client.post(self.edit_url(self.tenant, "oidc"), data=OIDC_POST)
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "ITAMBOX_TENANT_OIDC_CONFIGS", status_code=409)
        self.assertFalse(TenantIntegrationConfig.all_objects.filter(tenant=self.tenant, config_type="oidc").exists())

    def test_delete_post_returns_409(self):
        row = self.create_oidc_row(self.tenant)
        self.login_alpha_admin()
        response = self.client.post(self.delete_url(self.tenant, "oidc"))
        self.assertEqual(response.status_code, 409)
        row.refresh_from_db()
        self.assertIsNone(row.deleted_at)

    def test_shadowed_row_is_reported(self):
        self.create_oidc_row(self.tenant)
        self.login_alpha_admin()
        response = self.client.get(self.detail_url(self.tenant, "oidc"))
        self.assertContains(response, "shadowed")

    def test_test_connection_remains_available(self):
        self.login_alpha_admin()
        with patch("organization.views.integration_config_views.run_diagnostics", return_value=make_result()) as mocked:
            response = self.client.post(self.conn_test_url(self.tenant, "oidc"))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(mocked.called)
        self.assertContains(response, "Constant message.")

    def test_overview_shows_env_badge(self):
        self.login_alpha_admin()
        response = self.client.get(reverse("organization:integration_overview"))
        self.assertContains(response, "Env")


class UIManagedCrudTests(IntegrationConfigTestBase):
    def test_create_stores_settings_and_encrypted_secrets(self):
        self.login_alpha_admin()
        response = self.client.post(self.edit_url(self.tenant, "oidc"), data=OIDC_POST)
        self.assertEqual(response.status_code, 302)
        row = TenantIntegrationConfig.objects.get(tenant=self.tenant, config_type="oidc")
        self.assertTrue(row.enabled)
        self.assertEqual(row.settings_data["OIDC_RP_CLIENT_ID"], "itambox")
        self.assertNotIn("OIDC_RP_CLIENT_SECRET", row.settings_data)
        self.assertTrue(row.secrets_encrypted.startswith("enc$"))
        self.assertNotIn("super-secret-value", row.secrets_encrypted)
        self.assertEqual(row.get_secrets()["OIDC_RP_CLIENT_SECRET"], "super-secret-value")
        self.assertEqual(row.secrets_version, 1)

    def test_create_race_integrity_error_shows_form_error(self):
        """A concurrent create winning the (tenant, type) race must not 500 or persist a row."""
        self.login_alpha_admin()
        with patch.object(TenantIntegrationConfig, "save", side_effect=IntegrityError("duplicate key")):
            response = self.client.post(self.edit_url(self.tenant, "oidc"), data=OIDC_POST)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "changed concurrently")
        self.assertFalse(TenantIntegrationConfig.objects.filter(tenant=self.tenant, config_type="oidc").exists())

    def test_create_writes_audit_log_without_secret_material(self):
        self.login_alpha_admin()
        self.client.post(self.edit_url(self.tenant, "oidc"), data=OIDC_POST)
        row = TenantIntegrationConfig.objects.get(tenant=self.tenant, config_type="oidc")
        change = ObjectChange._base_manager.get(changed_object_id=row.pk, action="create")
        snapshot = json.dumps(change.postchange_data)
        self.assertNotIn("super-secret-value", snapshot)
        self.assertNotIn("enc$", snapshot)
        self.assertNotIn("secrets_encrypted", snapshot)
        self.assertIn("secrets_version", snapshot)

    def test_edit_get_does_not_render_stored_secret(self):
        self.create_oidc_row(self.tenant)
        self.login_alpha_admin()
        response = self.client.get(self.edit_url(self.tenant, "oidc"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "super-secret-value")

    def test_blank_secret_preserves_stored_value(self):
        row = self.create_oidc_row(self.tenant)
        self.login_alpha_admin()
        data = dict(OIDC_POST)
        data["OIDC_RP_CLIENT_SECRET"] = ""
        data["OIDC_RP_CLIENT_ID"] = "changed-client"
        response = self.client.post(self.edit_url(self.tenant, "oidc"), data=data)
        self.assertEqual(response.status_code, 302)
        row.refresh_from_db()
        self.assertEqual(row.get_secrets()["OIDC_RP_CLIENT_SECRET"], "super-secret-value")
        self.assertEqual(row.secrets_version, 1)
        self.assertEqual(row.settings_data["OIDC_RP_CLIENT_ID"], "changed-client")

    def test_typed_secret_rotates_and_bumps_version(self):
        row = self.create_oidc_row(self.tenant)
        self.login_alpha_admin()
        data = dict(OIDC_POST)
        data["OIDC_RP_CLIENT_SECRET"] = "rotated-secret"
        response = self.client.post(self.edit_url(self.tenant, "oidc"), data=data)
        self.assertEqual(response.status_code, 302)
        row.refresh_from_db()
        self.assertEqual(row.get_secrets()["OIDC_RP_CLIENT_SECRET"], "rotated-secret")
        self.assertEqual(row.secrets_version, 2)
        change = ObjectChange._base_manager.filter(changed_object_id=row.pk, action="update").last()
        snapshot = json.dumps(change.postchange_data)
        self.assertNotIn("rotated-secret", snapshot)
        self.assertIn('"secrets_version": 2', snapshot)

    def test_clear_checkbox_removes_optional_secret(self):
        row = self.create_oidc_row(self.tenant, OIDC_RP_IDP_SIGN_KEY="sign-key-value")
        self.assertEqual(row.get_secrets()["OIDC_RP_IDP_SIGN_KEY"], "sign-key-value")
        self.login_alpha_admin()
        data = dict(OIDC_POST)
        data["OIDC_RP_CLIENT_SECRET"] = ""
        data["clear_OIDC_RP_IDP_SIGN_KEY"] = "on"
        response = self.client.post(self.edit_url(self.tenant, "oidc"), data=data)
        self.assertEqual(response.status_code, 302)
        row.refresh_from_db()
        self.assertNotIn("OIDC_RP_IDP_SIGN_KEY", row.get_secrets())
        self.assertEqual(row.get_secrets()["OIDC_RP_CLIENT_SECRET"], "super-secret-value")

    def test_delete_soft_deletes_row(self):
        row = self.create_oidc_row(self.tenant)
        self.login_alpha_admin()
        response = self.client.post(self.delete_url(self.tenant, "oidc"))
        self.assertEqual(response.status_code, 302)
        row.refresh_from_db()
        self.assertIsNotNone(row.deleted_at)
        self.assertFalse(TenantIntegrationConfig.objects.filter(tenant=self.tenant, config_type="oidc").exists())

    def test_delete_get_renders_confirmation(self):
        self.create_oidc_row(self.tenant)
        self.login_alpha_admin()
        response = self.client.get(self.delete_url(self.tenant, "oidc"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Delete configuration")

    def test_duplicate_issuer_across_tenants_is_rejected(self):
        self.create_oidc_row(self.beta)
        self.login_alpha_admin()
        response = self.client.post(self.edit_url(self.tenant, "oidc"), data=OIDC_POST)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Another tenant already uses this issuer")
        self.assertFalse(TenantIntegrationConfig.objects.filter(tenant=self.tenant, config_type="oidc").exists())

    def test_detail_page_masks_stored_secret(self):
        self.create_oidc_row(self.tenant)
        self.login_alpha_admin()
        response = self.client.get(self.detail_url(self.tenant, "oidc"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "super-secret-value")
        self.assertContains(response, "Stored encrypted")


class SAMLMetadataGuardTests(IntegrationConfigTestBase):
    """UI-managed SAML metadata is inline XML only (SSRF / file-read hardening).

    ``local`` paths would make pysaml2 read arbitrary server files and
    ``remote`` URLs would trigger unpinned outbound fetches at login time, so
    both are refused for database-managed rows — for tenant admins and
    superusers alike. Environment-managed entries are operator-controlled and
    keep the full pysaml2 metadata contract (they never pass through this form).
    """

    def post_saml(self, metadata, user="admin"):
        if user == "admin":
            self.login_alpha_admin()
        else:
            self.login_superuser()
        data = dict(SAML_POST)
        data["metadata"] = json.dumps(metadata)
        return self.client.post(self.edit_url(self.tenant, "saml"), data=data)

    def test_inline_metadata_is_accepted(self):
        response = self.post_saml({"inline": [SAML_METADATA_XML]})
        self.assertEqual(response.status_code, 302)
        row = TenantIntegrationConfig.objects.get(tenant=self.tenant, config_type="saml")
        self.assertEqual(row.settings_data["metadata"]["inline"], [SAML_METADATA_XML])

    def test_inline_metadata_string_form_is_accepted(self):
        response = self.post_saml({"inline": SAML_METADATA_XML})
        self.assertEqual(response.status_code, 302)

    def test_local_metadata_path_is_rejected_for_tenant_admin(self):
        response = self.post_saml({"local": ["/etc/passwd"]})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "not allowed in UI-managed SAML configurations")
        self.assertFalse(TenantIntegrationConfig.objects.filter(tenant=self.tenant, config_type="saml").exists())

    def test_local_metadata_path_is_rejected_for_superuser(self):
        """Superusers editing through the UI still produce database rows."""
        response = self.post_saml({"local": ["/etc/passwd"]}, user="superuser")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "not allowed in UI-managed SAML configurations")
        self.assertFalse(TenantIntegrationConfig.objects.filter(tenant=self.tenant, config_type="saml").exists())

    def test_remote_metadata_url_is_rejected(self):
        response = self.post_saml({"remote": [{"url": "https://idp.example.com/metadata"}]})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "not allowed in UI-managed SAML configurations")
        self.assertFalse(TenantIntegrationConfig.objects.filter(tenant=self.tenant, config_type="saml").exists())

    def test_remote_metadata_url_to_internal_address_is_rejected(self):
        response = self.post_saml({"remote": [{"url": "https://169.254.169.254/latest/meta-data"}]})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(TenantIntegrationConfig.objects.filter(tenant=self.tenant, config_type="saml").exists())

    def test_empty_local_list_is_tolerated(self):
        """``{"local": []}`` declares no local source and stays valid."""
        response = self.post_saml({"inline": [SAML_METADATA_XML], "local": []})
        self.assertEqual(response.status_code, 302)

    def test_missing_inline_metadata_is_rejected(self):
        response = self.post_saml({"idp_entity_id": "https://idp.example.com/metadata"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "inline")
        self.assertFalse(TenantIntegrationConfig.objects.filter(tenant=self.tenant, config_type="saml").exists())

    def test_mdq_metadata_source_is_rejected(self):
        """pysaml2 ``mdq`` would perform unpinned outbound fetches (SSRF)."""
        response = self.post_saml(
            {"inline": [SAML_METADATA_XML], "mdq": [{"url": "http://169.254.169.254/latest/meta-data"}]}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "not allowed in UI-managed SAML configurations")
        self.assertFalse(TenantIntegrationConfig.objects.filter(tenant=self.tenant, config_type="saml").exists())

    def test_mdfile_metadata_source_is_rejected(self):
        """pysaml2 ``mdfile`` would read arbitrary server files."""
        response = self.post_saml({"inline": [SAML_METADATA_XML], "mdfile": ["/etc/passwd"]})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "not allowed in UI-managed SAML configurations")
        self.assertFalse(TenantIntegrationConfig.objects.filter(tenant=self.tenant, config_type="saml").exists())

    def test_loader_metadata_source_is_rejected(self):
        """pysaml2 ``loader`` would import arbitrary classes."""
        response = self.post_saml({"inline": [SAML_METADATA_XML], "loader": ["saml2.mdstore.MetaDataFile"]})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "not allowed in UI-managed SAML configurations")
        self.assertFalse(TenantIntegrationConfig.objects.filter(tenant=self.tenant, config_type="saml").exists())

    def test_unknown_metadata_key_with_content_is_rejected(self):
        """Keys future pysaml2 versions may add are refused ahead of time."""
        response = self.post_saml(
            {"inline": [SAML_METADATA_XML], "future_source": [{"url": "https://idp.example.com/metadata"}]}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "not allowed in UI-managed SAML configurations")
        self.assertFalse(TenantIntegrationConfig.objects.filter(tenant=self.tenant, config_type="saml").exists())

    def test_non_object_metadata_is_rejected(self):
        """A pysaml2 list spec would import arbitrary classes via importlib."""
        response = self.post_saml([{"class": "saml2.mdstore.MetaDataFile", "metadata": ["/etc/passwd"]}])
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "inline")
        self.assertFalse(TenantIntegrationConfig.objects.filter(tenant=self.tenant, config_type="saml").exists())

    def test_inline_metadata_with_non_text_items_is_rejected(self):
        """``inline`` carries XML text only, never nested objects."""
        response = self.post_saml({"inline": [{"xml": SAML_METADATA_XML}]})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "inline")
        self.assertFalse(TenantIntegrationConfig.objects.filter(tenant=self.tenant, config_type="saml").exists())

    def test_idp_entity_id_hint_is_accepted(self):
        """The ITAMbox-only duplicate-IdP hint is allowlisted alongside inline."""
        response = self.post_saml({"inline": [SAML_METADATA_XML], "idp_entity_id": "https://idp.example.com/metadata"})
        self.assertEqual(response.status_code, 302)

    def test_rejection_message_never_echoes_source_values(self):
        """Only key names reach the error: paths, URLs and class names never do."""
        from organization.forms.integration_config_forms import SAMLConfigForm

        form = SAMLConfigForm(
            data={
                **SAML_POST,
                "metadata": json.dumps(
                    {
                        "inline": [SAML_METADATA_XML],
                        "mdq": [{"url": "http://169.254.169.254/latest/meta-data"}],
                        "mdfile": ["/etc/passwd"],
                    }
                ),
            },
            tenant=self.tenant,
            user=self.tenant_user,
        )
        self.assertFalse(form.is_valid())
        errors = " ".join(form.errors["metadata"])
        self.assertNotIn("169.254.169.254", errors)
        self.assertNotIn("/etc/passwd", errors)

    def test_rejection_message_names_only_the_source_key(self):
        """The validation error never echoes the submitted path or URL."""
        from organization.forms.integration_config_forms import SAMLConfigForm

        form = SAMLConfigForm(
            data={**SAML_POST, "metadata": json.dumps({"local": ["/etc/passwd"]})},
            tenant=self.tenant,
            user=self.tenant_user,
        )
        self.assertFalse(form.is_valid())
        self.assertFalse(any("/etc/passwd" in error for error in form.errors["metadata"]))

    def test_test_connection_with_local_draft_never_reaches_diagnostics(self):
        self.login_alpha_admin()
        data = dict(SAML_POST)
        data["metadata"] = json.dumps({"local": ["/etc/passwd"]})
        with patch("organization.views.integration_config_views.run_diagnostics") as mocked:
            response = self.client.post(self.conn_test_url(self.tenant, "saml"), data=data)
        self.assertEqual(response.status_code, 200)
        mocked.assert_not_called()
        self.assertContains(response, "invalid")


class PermissionTests(IntegrationConfigTestBase):
    def test_outsider_gets_404_on_detail(self):
        """Out-of-scope tenants resolve like missing ones (existence never disclosed)."""
        self.client_login_to_tenant(self.outsider, self.tenant)
        response = self.client.get(self.detail_url(self.tenant, "oidc"))
        self.assertEqual(response.status_code, 404)

    def test_member_without_integration_perm_gets_403_on_detail(self):
        self.login_member()
        response = self.client.get(self.detail_url(self.tenant, "oidc"))
        self.assertEqual(response.status_code, 403)

    def test_member_without_integration_perm_gets_403_on_edit_post(self):
        self.login_member()
        response = self.client.post(self.edit_url(self.tenant, "oidc"), data=OIDC_POST)
        self.assertEqual(response.status_code, 403)

    def test_outsider_gets_404_on_edit_post(self):
        self.client_login_to_tenant(self.outsider, self.tenant)
        response = self.client.post(self.edit_url(self.tenant, "oidc"), data=OIDC_POST)
        self.assertEqual(response.status_code, 404)

    def test_tenant_admin_cannot_edit_sibling_tenant(self):
        """Authorization anchors at the exact tenant, not the ambient context."""
        self.create_oidc_row(self.beta)
        self.login_alpha_admin()
        response = self.client.get(self.detail_url(self.beta, "oidc"))
        self.assertEqual(response.status_code, 404)
        response = self.client.post(self.edit_url(self.beta, "oidc"), data=OIDC_POST)
        self.assertEqual(response.status_code, 404)

    def test_beta_admin_cannot_edit_alpha(self):
        self.login_beta_admin()
        response = self.client.post(self.edit_url(self.tenant, "oidc"), data=OIDC_POST)
        self.assertEqual(response.status_code, 404)

    def test_superuser_global_view_can_edit_any_tenant(self):
        self.login_superuser()
        response = self.client.post(self.edit_url(self.beta, "oidc"), data=OIDC_POST)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(TenantIntegrationConfig.objects.filter(tenant=self.beta, config_type="oidc").exists())

    def test_login_discovery_edit_is_superuser_only(self):
        self.login_alpha_admin()
        response = self.client.get(self.edit_url(self.tenant, "login_discovery"))
        self.assertEqual(response.status_code, 403)
        response = self.client.post(
            self.edit_url(self.tenant, "login_discovery"),
            data={"enabled": "on", "method": "", "domains": "example.com"},
        )
        self.assertEqual(response.status_code, 403)

    def test_login_discovery_detail_remains_viewable_with_view_perm(self):
        self.login_alpha_admin()
        response = self.client.get(self.detail_url(self.tenant, "login_discovery"))
        self.assertEqual(response.status_code, 200)

    def test_provider_role_mapping_rejected_for_non_superuser(self):
        row = self.create_oidc_row(self.tenant, OIDC_GROUP_PROVIDER_ROLE_MAPPING={"msp-admins": "ProviderAdmin"})
        self.login_alpha_admin()
        data = dict(OIDC_POST)
        data["OIDC_RP_CLIENT_SECRET"] = ""
        data["OIDC_GROUP_PROVIDER_ROLE_MAPPING"] = json.dumps({"evil-group": "ProviderAdmin"})
        response = self.client.post(self.edit_url(self.tenant, "oidc"), data=data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Only platform superusers may edit the provider role mapping.")
        row.refresh_from_db()
        self.assertEqual(row.settings_data["OIDC_GROUP_PROVIDER_ROLE_MAPPING"], {"msp-admins": "ProviderAdmin"})

    def test_provider_role_mapping_preserved_when_not_submitted(self):
        row = self.create_oidc_row(self.tenant, OIDC_GROUP_PROVIDER_ROLE_MAPPING={"msp-admins": "ProviderAdmin"})
        self.login_alpha_admin()
        data = dict(OIDC_POST)
        data["OIDC_RP_CLIENT_SECRET"] = ""
        data["OIDC_RP_CLIENT_ID"] = "changed-client"
        response = self.client.post(self.edit_url(self.tenant, "oidc"), data=data)
        self.assertEqual(response.status_code, 302)
        row.refresh_from_db()
        self.assertEqual(row.settings_data["OIDC_GROUP_PROVIDER_ROLE_MAPPING"], {"msp-admins": "ProviderAdmin"})
        self.assertEqual(row.settings_data["OIDC_RP_CLIENT_ID"], "changed-client")

    def test_superuser_can_edit_provider_role_mapping(self):
        self.create_oidc_row(self.tenant)
        self.login_superuser()
        data = dict(OIDC_POST)
        data["OIDC_RP_CLIENT_SECRET"] = ""
        data["OIDC_GROUP_PROVIDER_ROLE_MAPPING"] = json.dumps({"msp-admins": "ProviderAdmin"})
        response = self.client.post(self.edit_url(self.tenant, "oidc"), data=data)
        self.assertEqual(response.status_code, 302)
        row = TenantIntegrationConfig.objects.get(tenant=self.tenant, config_type="oidc")
        self.assertEqual(row.settings_data["OIDC_GROUP_PROVIDER_ROLE_MAPPING"], {"msp-admins": "ProviderAdmin"})


class TestConnectionTests(IntegrationConfigTestBase):
    def test_saved_config_test_records_result(self):
        row = self.create_oidc_row(self.tenant)
        self.login_alpha_admin()
        with patch("organization.views.integration_config_views.run_diagnostics", return_value=make_result()):
            response = self.client.post(self.conn_test_url(self.tenant, "oidc"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Constant message.")
        self.assertContains(response, "Result saved")
        row.refresh_from_db()
        self.assertEqual(row.last_test_status, "passed")
        self.assertIsNotNone(row.last_tested_at)

    def test_failed_result_recorded_as_failed(self):
        row = self.create_oidc_row(self.tenant)
        self.login_alpha_admin()
        with patch(
            "organization.views.integration_config_views.run_diagnostics",
            return_value=make_result(passed=False),
        ):
            self.client.post(self.conn_test_url(self.tenant, "oidc"))
        row.refresh_from_db()
        self.assertEqual(row.last_test_status, "failed")

    def test_draft_payload_is_not_recorded(self):
        row = self.create_oidc_row(self.tenant)
        self.login_alpha_admin()
        data = dict(OIDC_POST)
        data["OIDC_RP_CLIENT_SECRET"] = ""
        data["OIDC_RP_CLIENT_ID"] = "draft-client"
        with patch("organization.views.integration_config_views.run_diagnostics", return_value=make_result()):
            response = self.client.post(self.conn_test_url(self.tenant, "oidc"), data=data)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Result saved")
        row.refresh_from_db()
        self.assertIsNone(row.last_tested_at)

    def test_typed_secret_marks_payload_as_draft(self):
        row = self.create_oidc_row(self.tenant)
        self.login_alpha_admin()
        with patch("organization.views.integration_config_views.run_diagnostics", return_value=make_result()):
            response = self.client.post(self.conn_test_url(self.tenant, "oidc"), data=OIDC_POST)
        self.assertEqual(response.status_code, 200)
        row.refresh_from_db()
        self.assertIsNone(row.last_tested_at)

    def test_invalid_form_payload_returns_failed_result_without_recording(self):
        row = self.create_oidc_row(self.tenant)
        self.login_alpha_admin()
        data = dict(OIDC_POST)
        data["OIDC_RP_CLIENT_SECRET"] = ""
        data["OIDC_OP_ISSUER"] = ""  # required field blanked
        response = self.client.post(self.conn_test_url(self.tenant, "oidc"), data=data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Failed")
        row.refresh_from_db()
        self.assertIsNone(row.last_tested_at)

    def test_test_requires_change_permission(self):
        self.login_member()
        response = self.client.post(self.conn_test_url(self.tenant, "oidc"))
        self.assertEqual(response.status_code, 403)

    def test_test_get_is_not_allowed(self):
        self.login_alpha_admin()
        response = self.client.get(self.conn_test_url(self.tenant, "oidc"))
        self.assertEqual(response.status_code, 405)

    def test_rate_limit_kicks_in(self):
        self.create_oidc_row(self.tenant)
        self.login_alpha_admin()
        with patch("organization.views.integration_config_views.run_diagnostics", return_value=make_result()):
            for _ in range(10):
                response = self.client.post(self.conn_test_url(self.tenant, "oidc"))
                self.assertEqual(response.status_code, 200)
            response = self.client.post(self.conn_test_url(self.tenant, "oidc"))
        self.assertEqual(response.status_code, 429)

    def test_unknown_config_type_is_404(self):
        self.login_alpha_admin()
        response = self.client.get(
            reverse(
                "organization:tenant_integration_config_detail",
                kwargs={"pk": self.tenant.pk, "config_type": "unknown"},
            )
        )
        self.assertEqual(response.status_code, 404)


class LdapTestGateTests(IntegrationConfigTestBase):
    """The LDAP bind probe is a raw-socket reachability oracle (#1319).

    The test action is gated to platform superusers: a tenant admin holding
    the change permission must not be able to probe arbitrary hosts, while
    the authorized path keeps working against internal directory servers.
    """

    def test_tenant_admin_gets_403_on_ldap_test(self):
        self.create_ldap_row(self.tenant)
        self.login_alpha_admin()
        with patch("organization.views.integration_config_views.run_diagnostics") as mock_run:
            response = self.client.post(self.conn_test_url(self.tenant, "ldap"))
        self.assertEqual(response.status_code, 403)
        mock_run.assert_not_called()

    def test_tenant_admin_cannot_probe_arbitrary_host_with_draft_payload(self):
        """The port-scan vector: a draft SERVER_URI naming any internal host:port."""
        self.login_alpha_admin()
        with patch("organization.views.integration_config_views.run_diagnostics") as mock_run:
            response = self.client.post(self.conn_test_url(self.tenant, "ldap"), data=LDAP_POST)
        self.assertEqual(response.status_code, 403)
        mock_run.assert_not_called()

    def test_member_without_change_permission_gets_403_on_ldap_test(self):
        self.login_member()
        response = self.client.post(self.conn_test_url(self.tenant, "ldap"))
        self.assertEqual(response.status_code, 403)

    def test_superuser_can_test_saved_ldap_config(self):
        row = self.create_ldap_row(self.tenant)
        self.login_superuser()
        with patch(
            "organization.views.integration_config_views.run_diagnostics",
            return_value=make_result(config_type="ldap"),
        ):
            response = self.client.post(self.conn_test_url(self.tenant, "ldap"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Constant message.")
        self.assertContains(response, "Result saved")
        row.refresh_from_db()
        self.assertEqual(row.last_test_status, "passed")
        self.assertIsNotNone(row.last_tested_at)

    def test_superuser_can_test_ldap_draft_payload(self):
        """The authorized path still reaches the diagnostics with a draft host."""
        self.login_superuser()
        with patch(
            "organization.views.integration_config_views.run_diagnostics",
            return_value=make_result(config_type="ldap"),
        ) as mock_run:
            response = self.client.post(self.conn_test_url(self.tenant, "ldap"), data=LDAP_POST)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Constant message.")
        mock_run.assert_called_once()

    def test_test_button_hidden_from_tenant_admin_on_ldap_detail(self):
        self.create_ldap_row(self.tenant)
        self.login_alpha_admin()
        response = self.client.get(self.detail_url(self.tenant, "ldap"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Test Connection")

    def test_test_button_visible_for_superuser_on_ldap_pages(self):
        self.create_ldap_row(self.tenant)
        self.login_superuser()
        response = self.client.get(self.detail_url(self.tenant, "ldap"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Test Connection")
        response = self.client.get(self.edit_url(self.tenant, "ldap"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Test Connection")

    def test_other_connectors_keep_the_tenant_admin_test(self):
        """The gate is LDAP-specific; OIDC testing is unchanged for tenant admins."""
        self.create_oidc_row(self.tenant)
        self.login_alpha_admin()
        with patch("organization.views.integration_config_views.run_diagnostics", return_value=make_result()):
            response = self.client.post(self.conn_test_url(self.tenant, "oidc"))
        self.assertEqual(response.status_code, 200)


class LdapConfigGateTests(IntegrationConfigTestBase):
    """The whole LDAP connector is superuser-managed (#1319).

    The saved ``SERVER_URI`` names the host and port that every outbound LDAP
    connection targets, so editing the configuration is itself the port-scan
    vector: a tenant admin holding the change permission could store an
    arbitrary internal address and trigger the connection through the LDAP
    sync job (classified errors surface in job logs and notifications) or
    through login attempts against ``MultiTenantLDAPBackend``. Edit, delete
    and test are therefore gated on the platform superuser; tenant admins
    keep read access to the detail page.
    """

    def test_tenant_admin_gets_403_on_ldap_edit_get(self):
        self.create_ldap_row(self.tenant)
        self.login_alpha_admin()
        response = self.client.get(self.edit_url(self.tenant, "ldap"))
        self.assertEqual(response.status_code, 403)

    def test_tenant_admin_gets_403_on_ldap_edit_post_and_nothing_is_saved(self):
        """The port-scan vector: saving an arbitrary internal SERVER_URI."""
        self.login_alpha_admin()
        response = self.client.post(self.edit_url(self.tenant, "ldap"), data=LDAP_POST)
        self.assertEqual(response.status_code, 403)
        self.assertFalse(TenantIntegrationConfig.all_objects.filter(tenant=self.tenant, config_type="ldap").exists())

    def test_tenant_admin_cannot_retarget_a_saved_ldap_row(self):
        row = self.create_ldap_row(self.tenant)
        self.login_alpha_admin()
        response = self.client.post(self.edit_url(self.tenant, "ldap"), data=LDAP_POST)
        self.assertEqual(response.status_code, 403)
        row.refresh_from_db()
        self.assertEqual(row.settings_data["SERVER_URI"], "ldaps://directory.alpha.example:636")

    def test_tenant_admin_gets_403_on_ldap_delete(self):
        row = self.create_ldap_row(self.tenant)
        self.login_alpha_admin()
        response = self.client.get(self.delete_url(self.tenant, "ldap"))
        self.assertEqual(response.status_code, 403)
        response = self.client.post(self.delete_url(self.tenant, "ldap"))
        self.assertEqual(response.status_code, 403)
        row.refresh_from_db()
        self.assertIsNone(row.deleted_at)

    def test_tenant_admin_keeps_read_access_to_ldap_detail(self):
        self.create_ldap_row(self.tenant)
        self.login_alpha_admin()
        response = self.client.get(self.detail_url(self.tenant, "ldap"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "ldaps://directory.alpha.example:636")
        # No mutation or probe controls are rendered for the tenant admin.
        self.assertNotContains(response, "Test Connection")
        self.assertNotContains(response, self.edit_url(self.tenant, "ldap"))
        self.assertNotContains(response, self.delete_url(self.tenant, "ldap"))

    def test_superuser_can_edit_ldap_config(self):
        self.login_superuser()
        response = self.client.post(self.edit_url(self.tenant, "ldap"), data=LDAP_POST)
        self.assertEqual(response.status_code, 302)
        row = TenantIntegrationConfig.objects.get(tenant=self.tenant, config_type="ldap")
        self.assertEqual(row.settings_data["SERVER_URI"], "ldaps://10.0.0.5:636")

    def test_superuser_can_delete_ldap_config(self):
        row = self.create_ldap_row(self.tenant)
        self.login_superuser()
        response = self.client.post(self.delete_url(self.tenant, "ldap"))
        self.assertEqual(response.status_code, 302)
        row.refresh_from_db()
        self.assertIsNotNone(row.deleted_at)

    def test_other_connectors_keep_the_tenant_admin_edit(self):
        """The gate is LDAP-specific; OIDC editing is unchanged for tenant admins."""
        self.login_alpha_admin()
        response = self.client.post(self.edit_url(self.tenant, "oidc"), data=OIDC_POST)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(TenantIntegrationConfig.objects.filter(tenant=self.tenant, config_type="oidc").exists())


class LoginDiscoveryTests(IntegrationConfigTestBase):
    def login_superuser(self, *, global_view=True):
        super().login_superuser(global_view=global_view)

    def post_discovery(self, domains, method=""):
        return self.client.post(
            self.edit_url(self.tenant, "login_discovery"),
            data={"enabled": "on", "method": method, "domains": domains},
        )

    def test_superuser_can_claim_domains(self):
        self.login_superuser()
        response = self.post_discovery("example.com\nexample.org")
        self.assertEqual(response.status_code, 302)
        row = TenantIntegrationConfig.objects.get(tenant=self.tenant, config_type="login_discovery")
        claimed = set(row.login_domains.values_list("domain", flat=True))
        self.assertEqual(claimed, {"example.com", "example.org"})

    def test_public_email_domain_is_rejected(self):
        self.login_superuser()
        response = self.post_discovery("gmail.com")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "not a claimable domain")
        self.assertFalse(TenantLoginDomain.all_objects.exists())

    def test_domain_claimed_by_other_tenant_is_rejected(self):
        self.login_superuser()
        self.post_discovery("example.com")
        other = Tenant.objects.create(name="Gamma", slug="gamma")
        response = self.client.post(
            self.edit_url(other, "login_discovery"),
            data={"enabled": "on", "method": "", "domains": "example.com"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "already claimed by another tenant")

    def test_env_claimed_domain_is_rejected(self):
        self.login_superuser()
        with override_settings(ITAMBOX_TENANT_LOGIN_DOMAINS={"beta": {"domains": ["example.com"], "method": "oidc"}}):
            response = self.post_discovery("example.com")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "already claimed via the environment")
        self.assertFalse(TenantLoginDomain.all_objects.exists())

    def test_removed_domain_is_soft_deleted(self):
        self.login_superuser()
        self.post_discovery("example.com\nexample.org")
        response = self.post_discovery("example.com")
        self.assertEqual(response.status_code, 302)
        row = TenantIntegrationConfig.objects.get(tenant=self.tenant, config_type="login_discovery")
        active = set(row.login_domains.values_list("domain", flat=True))
        self.assertEqual(active, {"example.com"})
        self.assertTrue(TenantLoginDomain.all_objects.filter(domain="example.org", deleted_at__isnull=False).exists())

    def test_delete_removes_claimed_domains(self):
        self.login_superuser()
        self.post_discovery("example.com")
        response = self.client.post(self.delete_url(self.tenant, "login_discovery"))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(TenantLoginDomain.objects.exists())

    def test_claim_race_integrity_error_rolls_back_and_shows_form_error(self):
        """A claim race on the unique domain constraint rolls back the row save (no 500, no partial state)."""
        self.login_superuser()
        with patch.object(TenantLoginDomain, "save", side_effect=IntegrityError("duplicate key")):
            response = self.post_discovery("example.com")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "claimed concurrently")
        self.assertFalse(
            TenantIntegrationConfig.objects.filter(tenant=self.tenant, config_type="login_discovery").exists()
        )
        self.assertFalse(TenantLoginDomain.all_objects.exists())

    def test_sync_validation_error_rolls_back_row_save(self):
        """A model-level rejection during the domain sync must not leave the saved row behind."""
        self.login_superuser()
        with patch.object(TenantLoginDomain, "full_clean", side_effect=ValidationError("model-level rejection")):
            response = self.post_discovery("example.com")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "model-level rejection")
        self.assertFalse(
            TenantIntegrationConfig.objects.filter(tenant=self.tenant, config_type="login_discovery").exists()
        )

    def test_sync_failure_on_edit_preserves_previous_state(self):
        """A failed sync on an existing config rolls back both the row update and the claim changes."""
        self.login_superuser()
        self.post_discovery("example.com", method="oidc")
        row = TenantIntegrationConfig.objects.get(tenant=self.tenant, config_type="login_discovery")
        before_settings = dict(row.settings_data)
        with patch.object(TenantLoginDomain, "full_clean", side_effect=ValidationError("model-level rejection")):
            response = self.post_discovery("example.com\nexample.org", method="saml")
        self.assertEqual(response.status_code, 200)
        row.refresh_from_db()
        self.assertEqual(row.settings_data, before_settings)
        self.assertEqual(set(row.login_domains.values_list("domain", flat=True)), {"example.com"})

    def test_delete_rolls_back_claim_removal_when_row_delete_fails(self):
        """A failing row delete rolls back the already-removed domain claims."""
        self.login_superuser()
        self.post_discovery("example.com")
        row = TenantIntegrationConfig.objects.get(tenant=self.tenant, config_type="login_discovery")
        with patch.object(TenantIntegrationConfig, "delete", side_effect=IntegrityError("delete failed")):
            with self.assertRaises(IntegrityError):
                self.client.post(self.delete_url(self.tenant, "login_discovery"))
        self.assertTrue(TenantIntegrationConfig.objects.filter(pk=row.pk).exists())
        self.assertTrue(TenantLoginDomain.objects.filter(domain="example.com").exists())

    def test_discovery_test_action_is_superuser_only(self):
        self.login_alpha_admin()
        response = self.client.post(self.conn_test_url(self.tenant, "login_discovery"))
        self.assertEqual(response.status_code, 403)


class NavigationTests(IntegrationConfigTestBase):
    def test_admin_menu_contains_authentication_group(self):
        from core.navigation.menu import ADMIN_MENU

        group = next(g for g in ADMIN_MENU.groups if str(g.label) == "Authentication & Integrations")
        links = [item.link for item in group.items]
        self.assertIn("organization:integration_overview", links)
        self.assertIn("integration_auto_approval", links)

    def test_admin_menu_item_permissions(self):
        from core.navigation.menu import ADMIN_MENU

        group = next(g for g in ADMIN_MENU.groups if str(g.label) == "Authentication & Integrations")
        overview = next(item for item in group.items if item.link == "organization:integration_overview")
        self.assertEqual(list(overview.permissions), [VIEW_PERM])
        auto_approval = next(item for item in group.items if item.link == "integration_auto_approval")
        self.assertIsNotNone(auto_approval.condition)
        self.assertFalse(auto_approval.condition(self.outsider))
        self.assertTrue(auto_approval.condition(self.superuser))

    def test_tenant_detail_renders_integrations_tab_for_permitted_user(self):
        self.login_alpha_admin()
        response = self.client.get(reverse("organization:tenant_detail", kwargs={"pk": self.tenant.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Integrations &amp; SSO")

    def test_tenant_detail_hides_integrations_tab_without_perm(self):
        self.login_member()
        response = self.client.get(reverse("organization:tenant_detail", kwargs={"pk": self.tenant.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Integrations &amp; SSO")

    def test_tab_partial_renders_cards(self):
        self.create_oidc_row(self.tenant)
        self.login_alpha_admin()
        response = self.client.get(
            reverse("organization:tenant_integrations_tab", kwargs={"pk": self.tenant.pk}),
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "OIDC")
        self.assertContains(response, "UI")

    def test_tab_partial_forbidden_without_perm(self):
        self.login_member()
        response = self.client.get(
            reverse("organization:tenant_integrations_tab", kwargs={"pk": self.tenant.pk}),
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(response.status_code, 403)

    def test_tab_partial_out_of_scope_tenant_is_404(self):
        self.client_login_to_tenant(self.outsider, self.tenant)
        response = self.client.get(
            reverse("organization:tenant_integrations_tab", kwargs={"pk": self.tenant.pk}),
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(response.status_code, 404)

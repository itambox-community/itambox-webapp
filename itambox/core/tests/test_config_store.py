"""Tests for ``core.config_store`` — the #1258 env-over-DB integration config resolver.

Covers the resolution contract (environment authoritative and whole-entry,
database fallback, unconfigured), secret storage and key rotation, the
login-domain claim rules, and parity of the migrated runtime consumers.
"""

import os
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.fernet import Fernet
from django.core.cache import caches
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.db import IntegrityError, connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from assets.tasks.intune_sync import _run_sync as run_intune_sync
from core import config_store
from core.auth.ldap import MultiTenantLDAPBackend, TenantLDAPSettings
from core.auth.oidc import TenantOIDCBackend
from core.auth.saml import _configured_saml_tenant
from core.context import set_current_tenant
from core.data_transfer import policy_for_label
from core.errors import IntegrationConfigurationError, IntegrationContext
from core.management.commands.bind_oidc_identity import configured_oidc_issuers
from core.management.commands.rotate_encryption_keys import encrypted_field_specs
from core.models import TenantIntegrationConfig, TenantLoginDomain
from core.validators import saml_metadata_source_has_content, ui_saml_metadata_refused
from organization.models import Tenant

OIDC_CONFIG = {
    "OIDC_RP_CLIENT_ID": "itambox",
    "OIDC_RP_CLIENT_SECRET": "test",
    "OIDC_OP_AUTHORIZATION_ENDPOINT": "https://idp.example.com/authorize",
    "OIDC_OP_TOKEN_ENDPOINT": "https://idp.example.com/token",
    "OIDC_OP_USER_ENDPOINT": "https://idp.example.com/userinfo",
    "OIDC_OP_ISSUER": "https://idp.example.com/",
    "OIDC_OP_JWKS_ENDPOINT": "https://idp.example.com/jwks",
}

SAML_CONFIG = {
    "entityid": "https://sp.example.com/saml2/metadata/",
    "metadata": {"remote": [{"url": "https://idp.example.com/metadata"}]},
}

# Database-managed SAML rows support inline metadata only (see
# ui_saml_metadata_forbidden_sources); remote/local sources are env-only.
SAML_DB_CONFIG = {
    "entityid": "https://sp.example.com/saml2/metadata/",
    "metadata": {"inline": ["<EntityDescriptor/>"]},
}


class ConfigStoreResolutionTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Acme Corp", slug="acme")

    def _db_config(self, config_type, settings_data, *, tenant=None, secrets=None, enabled=True):
        row = TenantIntegrationConfig.objects.create(
            tenant=tenant if tenant is not None else self.tenant,
            config_type=config_type,
            settings_data=settings_data,
            enabled=enabled,
        )
        if secrets:
            row.set_secrets(secrets)
            row.save()
        return row

    def test_env_pinned_entry_resolves_without_any_database_query(self):
        self._db_config(config_store.CONFIG_OIDC, {"OIDC_RP_CLIENT_ID": "db-client"})
        with override_settings(ITAMBOX_TENANT_OIDC_CONFIGS={"acme": {"OIDC_RP_CLIENT_ID": "env-client"}}):
            with CaptureQueriesContext(connection) as queries:
                resolved = config_store.resolve("acme", config_store.CONFIG_OIDC)

        self.assertEqual(len(queries), 0)
        self.assertEqual(resolved.source, config_store.SOURCE_ENV)
        self.assertEqual(resolved.data, {"OIDC_RP_CLIENT_ID": "env-client"})
        self.assertTrue(resolved.read_only)
        self.assertTrue(resolved.enabled)
        self.assertEqual(resolved.env_setting, "ITAMBOX_TENANT_OIDC_CONFIGS")

    def test_env_entry_shadows_database_row_whole_entry(self):
        self._db_config(
            config_store.CONFIG_OIDC,
            {"OIDC_RP_CLIENT_ID": "db-client", "OIDC_OP_ISSUER": "https://db-idp.example/"},
            secrets={"OIDC_RP_CLIENT_SECRET": "db-secret"},
        )
        with override_settings(ITAMBOX_TENANT_OIDC_CONFIGS={"acme": {"OIDC_RP_CLIENT_ID": "env-client"}}):
            resolved = config_store.resolve("acme", config_store.CONFIG_OIDC)

        # No field-level merge: the database half (issuer, secret) never leaks through.
        self.assertEqual(resolved.data, {"OIDC_RP_CLIENT_ID": "env-client"})
        self.assertEqual(resolved.source, config_store.SOURCE_ENV)

    def test_database_fallback_merges_settings_and_decrypted_secrets(self):
        self._db_config(
            config_store.CONFIG_OIDC,
            {"OIDC_RP_CLIENT_ID": "db-client"},
            secrets={"OIDC_RP_CLIENT_SECRET": "db-secret"},
        )
        resolved = config_store.resolve("acme", config_store.CONFIG_OIDC)

        self.assertEqual(resolved.source, config_store.SOURCE_DB)
        self.assertFalse(resolved.read_only)
        self.assertTrue(resolved.enabled)
        self.assertEqual(
            resolved.data,
            {"OIDC_RP_CLIENT_ID": "db-client", "OIDC_RP_CLIENT_SECRET": "db-secret"},
        )

    def test_database_row_of_deleted_tenant_never_resolves(self):
        self._db_config(config_store.CONFIG_OIDC, {"OIDC_RP_CLIENT_ID": "db-client"})
        # Archive-flow semantics: the tenant FK is PROTECT, so archiving retires
        # the tenant row directly instead of cascading through delete().
        self.tenant.deleted_at = timezone.now()
        self.tenant.save(update_fields=["deleted_at"])

        resolved = config_store.resolve("acme", config_store.CONFIG_OIDC)
        self.assertEqual(resolved.source, config_store.SOURCE_UNCONFIGURED)
        self.assertFalse(resolved.configured)

    def test_disabled_database_row_never_resolves(self):
        self._db_config(config_store.CONFIG_OIDC, {"OIDC_RP_CLIENT_ID": "db-client"}, enabled=False)

        resolved = config_store.resolve("acme", config_store.CONFIG_OIDC)
        self.assertFalse(resolved.configured)

    def test_unconfigured_pair_reports_unconfigured(self):
        resolved = config_store.resolve("acme", config_store.CONFIG_OIDC)

        self.assertEqual(resolved.source, config_store.SOURCE_UNCONFIGURED)
        self.assertIsNone(resolved.data)
        self.assertFalse(resolved.configured)
        self.assertFalse(resolved.enabled)
        self.assertFalse(config_store.is_configured("acme", config_store.CONFIG_OIDC))

    def test_enabled_reports_env_flag_without_changing_entry_precedence(self):
        with override_settings(ITAMBOX_TENANT_OIDC_CONFIGS={"acme": {"enabled": False}}):
            resolved = config_store.resolve("acme", config_store.CONFIG_OIDC)
            # WP1 preserves the legacy env-key presence semantics for consumers.
            self.assertTrue(config_store.is_configured("acme", config_store.CONFIG_OIDC))

        self.assertEqual(resolved.source, config_store.SOURCE_ENV)
        self.assertTrue(resolved.configured)
        self.assertFalse(resolved.enabled)

    def test_unknown_config_type_is_rejected(self):
        with self.assertRaises(ValueError):
            config_store.resolve("acme", "bogus")
        with self.assertRaises(ValueError):
            config_store.resolve_global(config_store.CONFIG_OIDC)

    def test_resolution_never_crosses_tenants(self):
        other = Tenant.objects.create(name="Other Corp", slug="other")
        self._db_config(config_store.CONFIG_OIDC, {"OIDC_RP_CLIENT_ID": "acme-client"})
        self._db_config(config_store.CONFIG_OIDC, {"OIDC_RP_CLIENT_ID": "other-client"}, tenant=other)

        self.assertEqual(
            config_store.resolve("acme", config_store.CONFIG_OIDC).data["OIDC_RP_CLIENT_ID"], "acme-client"
        )
        self.assertEqual(
            config_store.resolve("other", config_store.CONFIG_OIDC).data["OIDC_RP_CLIENT_ID"], "other-client"
        )
        self.assertFalse(config_store.resolve("missing", config_store.CONFIG_OIDC).configured)

    def test_configured_entries_merge_env_and_database_with_env_precedence(self):
        other = Tenant.objects.create(name="Other Corp", slug="other")
        self._db_config(config_store.CONFIG_OIDC, {"OIDC_RP_CLIENT_ID": "acme-db"})
        self._db_config(config_store.CONFIG_OIDC, {"OIDC_RP_CLIENT_ID": "other-db"}, tenant=other)

        with override_settings(ITAMBOX_TENANT_OIDC_CONFIGS={"acme": {"OIDC_RP_CLIENT_ID": "acme-env"}}):
            entries = config_store.configured_entries(config_store.CONFIG_OIDC)

        self.assertEqual(set(entries), {"acme", "other"})
        self.assertEqual(entries["acme"].data, {"OIDC_RP_CLIENT_ID": "acme-env"})
        self.assertEqual(entries["acme"].source, config_store.SOURCE_ENV)
        self.assertEqual(entries["other"].data, {"OIDC_RP_CLIENT_ID": "other-db"})
        self.assertEqual(entries["other"].source, config_store.SOURCE_DB)

    def test_saml_default_key_resolves_into_sole_live_tenant(self):
        with override_settings(ITAMBOX_TENANT_SAML_CONFIGS={"default": SAML_CONFIG}):
            resolved = config_store.resolve("acme", config_store.CONFIG_SAML)
            entries = config_store.configured_entries(config_store.CONFIG_SAML)

        self.assertEqual(resolved.source, config_store.SOURCE_ENV)
        self.assertEqual(resolved.data, SAML_CONFIG)
        self.assertEqual(set(entries), {"acme"})
        self.assertEqual(entries["acme"].data, SAML_CONFIG)

    def test_saml_default_key_stays_unresolved_with_multiple_live_tenants(self):
        Tenant.objects.create(name="Other Corp", slug="other")
        with override_settings(ITAMBOX_TENANT_SAML_CONFIGS={"default": SAML_CONFIG}):
            resolved = config_store.resolve("acme", config_store.CONFIG_SAML)
            entries = config_store.configured_entries(config_store.CONFIG_SAML)

        self.assertFalse(resolved.configured)
        self.assertEqual(entries, {})

    def test_saml_default_does_not_override_a_tenants_own_env_entry(self):
        own = {**SAML_CONFIG, "entityid": "https://own.example.com/"}
        with override_settings(ITAMBOX_TENANT_SAML_CONFIGS={"acme": own, "default": SAML_CONFIG}):
            resolved = config_store.resolve("acme", config_store.CONFIG_SAML)

        self.assertEqual(resolved.data, own)

    def test_auto_approval_thresholds_env_then_database(self):
        self.assertIsNone(config_store.auto_approval_thresholds())

        TenantIntegrationConfig.objects.create(
            tenant=None,
            config_type=config_store.CONFIG_REQUISITION_AUTO_APPROVAL,
            settings_data={"accessory": 3},
        )
        self.assertEqual(config_store.auto_approval_thresholds(), {"accessory": 3})

        with override_settings(ITAMBOX_REQUISITION_AUTO_APPROVAL_THRESHOLDS={"consumable": 2}):
            self.assertEqual(config_store.auto_approval_thresholds(), {"consumable": 2})

    def test_auto_approval_thresholds_keep_legacy_setting_parity(self):
        with override_settings(REQUISITION_AUTO_APPROVAL_THRESHOLDS={"accessory": 7}):
            self.assertEqual(config_store.auto_approval_thresholds(), {"accessory": 7})

    def test_resolve_global_rejects_per_tenant_types(self):
        with self.assertRaises(ValueError):
            config_store.resolve_global(config_store.CONFIG_LDAP)


class IntegrationConfigSecretsTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Acme Corp", slug="acme")

    def _row(self, **kwargs):
        return TenantIntegrationConfig.objects.create(
            tenant=self.tenant, config_type=config_store.CONFIG_OIDC, **kwargs
        )

    def test_secrets_are_encrypted_at_rest_and_round_trip(self):
        row = self._row(settings_data={"OIDC_RP_CLIENT_ID": "client"})
        row.set_secrets({"OIDC_RP_CLIENT_SECRET": "super-secret", "OIDC_RP_IDP_SIGN_KEY": "sign-key"})
        row.save()
        row.refresh_from_db()

        self.assertTrue(row.secrets_encrypted.startswith("enc$"))
        self.assertNotIn("super-secret", row.secrets_encrypted)
        self.assertEqual(
            row.get_secrets(),
            {"OIDC_RP_CLIENT_SECRET": "super-secret", "OIDC_RP_IDP_SIGN_KEY": "sign-key"},
        )
        self.assertEqual(row.settings_data, {"OIDC_RP_CLIENT_ID": "client"})
        self.assertEqual(row.secrets_version, 1)
        self.assertIsNotNone(row.secrets_updated_at)

    def test_set_secrets_is_a_no_op_when_nothing_changes(self):
        row = self._row()
        row.set_secrets({"OIDC_RP_CLIENT_SECRET": "super-secret"})
        row.save()
        row.refresh_from_db()

        row.set_secrets({"OIDC_RP_CLIENT_SECRET": "super-secret"})
        self.assertEqual(row.secrets_version, 1)

        row.set_secrets({"OIDC_RP_CLIENT_SECRET": "rotated"})
        self.assertEqual(row.secrets_version, 2)
        self.assertEqual(row.get_secrets(), {"OIDC_RP_CLIENT_SECRET": "rotated"})

    def test_set_secrets_filters_empty_values_and_clears(self):
        row = self._row()
        row.set_secrets({"OIDC_RP_CLIENT_SECRET": "super-secret", "OIDC_RP_IDP_SIGN_KEY": ""})
        self.assertEqual(row.get_secrets(), {"OIDC_RP_CLIENT_SECRET": "super-secret"})

        row.set_secrets({})
        self.assertEqual(row.secrets_encrypted, "")
        self.assertEqual(row.get_secrets(), {})
        self.assertEqual(row.secrets_version, 2)

    def test_split_secrets_matches_keys_case_insensitively(self):
        settings_data, secrets = config_store.split_secrets(
            config_store.CONFIG_OIDC,
            {
                "OIDC_RP_CLIENT_ID": "client",
                "oidc_rp_client_secret": "secret",
                "OIDC_OP_ISSUER": "https://idp.example/",
            },
        )
        self.assertEqual(settings_data, {"OIDC_RP_CLIENT_ID": "client", "OIDC_OP_ISSUER": "https://idp.example/"})
        self.assertEqual(secrets, {"oidc_rp_client_secret": "secret"})

        settings_data, secrets = config_store.split_secrets(config_store.CONFIG_LOGIN_DISCOVERY, {"domains": []})
        self.assertEqual(secrets, {})

    def test_secret_ciphertext_is_excluded_from_the_changelog(self):
        self.assertIn("secrets_encrypted", TenantIntegrationConfig._change_logging_excluded_fields)

    def test_resolution_never_writes_to_the_shared_cache(self):
        row = self._row(settings_data={"OIDC_RP_CLIENT_ID": "client"})
        row.set_secrets({"OIDC_RP_CLIENT_SECRET": "super-secret"})
        row.save()

        with patch.object(caches["default"], "set") as cache_set:
            resolved = config_store.resolve("acme", config_store.CONFIG_OIDC)

        cache_set.assert_not_called()
        self.assertEqual(resolved.data["OIDC_RP_CLIENT_SECRET"], "super-secret")

    def test_key_rotation_spec_registered_and_round_trip(self):
        self.assertIn((TenantIntegrationConfig, "secrets_encrypted"), encrypted_field_specs())

        old_key = Fernet.generate_key().decode()
        new_key = Fernet.generate_key().decode()

        with patch.dict(os.environ, {"ITAMBOX_FIELD_ENCRYPTION_KEYS": old_key}):
            row = self._row(settings_data={"OIDC_RP_CLIENT_ID": "client"})
            row.set_secrets({"OIDC_RP_CLIENT_SECRET": "super-secret"})
            row.save()

        with patch.dict(os.environ, {"ITAMBOX_FIELD_ENCRYPTION_KEYS": f"{new_key},{old_key}"}):
            call_command("rotate_encryption_keys", stdout=StringIO(), stderr=StringIO())

        with patch.dict(os.environ, {"ITAMBOX_FIELD_ENCRYPTION_KEYS": new_key}):
            row.refresh_from_db()
            self.assertEqual(row.get_secrets(), {"OIDC_RP_CLIENT_SECRET": "super-secret"})
            resolved = config_store.resolve("acme", config_store.CONFIG_OIDC)
            self.assertEqual(resolved.data["OIDC_RP_CLIENT_SECRET"], "super-secret")

    def test_both_models_are_denied_in_data_transfer(self):
        for label in ("core.tenantintegrationconfig", "core.tenantlogindomain"):
            with self.subTest(label=label):
                policy = policy_for_label(label)
                self.assertFalse(policy.export)
                self.assertFalse(policy.import_)


class IntegrationConfigModelTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Acme Corp", slug="acme")

    def test_per_tenant_type_requires_a_tenant(self):
        row = TenantIntegrationConfig(tenant=None, config_type=config_store.CONFIG_OIDC)
        with self.assertRaises(ValidationError):
            row.full_clean()

    def test_global_type_must_not_name_a_tenant(self):
        row = TenantIntegrationConfig(tenant=self.tenant, config_type=config_store.CONFIG_REQUISITION_AUTO_APPROVAL)
        with self.assertRaises(ValidationError):
            row.full_clean()

    def test_valid_combinations_pass_clean(self):
        TenantIntegrationConfig(tenant=self.tenant, config_type=config_store.CONFIG_OIDC).full_clean()
        TenantIntegrationConfig(tenant=None, config_type=config_store.CONFIG_REQUISITION_AUTO_APPROVAL).full_clean()

    def test_one_active_row_per_tenant_and_type(self):
        TenantIntegrationConfig.objects.create(tenant=self.tenant, config_type=config_store.CONFIG_OIDC)
        with self.assertRaises(IntegrityError):
            TenantIntegrationConfig.objects.create(tenant=self.tenant, config_type=config_store.CONFIG_OIDC)

    def test_soft_deleted_row_frees_the_unique_slot(self):
        row = TenantIntegrationConfig.objects.create(tenant=self.tenant, config_type=config_store.CONFIG_OIDC)
        row.delete()
        TenantIntegrationConfig.objects.create(tenant=self.tenant, config_type=config_store.CONFIG_OIDC)

    def test_one_active_install_wide_row_per_type(self):
        TenantIntegrationConfig.objects.create(tenant=None, config_type=config_store.CONFIG_REQUISITION_AUTO_APPROVAL)
        with self.assertRaises(IntegrityError):
            TenantIntegrationConfig.objects.create(
                tenant=None, config_type=config_store.CONFIG_REQUISITION_AUTO_APPROVAL
            )

    def test_saml_row_with_local_metadata_fails_clean(self):
        row = TenantIntegrationConfig(
            tenant=self.tenant,
            config_type=config_store.CONFIG_SAML,
            settings_data={"metadata": {"local": ["/etc/passwd"]}},
        )
        with self.assertRaises(ValidationError) as ctx:
            row.full_clean()
        self.assertIn("settings_data", ctx.exception.message_dict)
        self.assertNotIn("/etc/passwd", str(ctx.exception))

    def test_saml_row_with_remote_metadata_fails_clean(self):
        row = TenantIntegrationConfig(
            tenant=self.tenant,
            config_type=config_store.CONFIG_SAML,
            settings_data={"metadata": {"remote": [{"url": "https://169.254.169.254/latest/meta-data"}]}},
        )
        with self.assertRaises(ValidationError) as ctx:
            row.full_clean()
        self.assertIn("settings_data", ctx.exception.message_dict)
        self.assertNotIn("169.254.169.254", str(ctx.exception))

    def test_saml_row_with_inline_metadata_passes_clean(self):
        TenantIntegrationConfig(
            tenant=self.tenant,
            config_type=config_store.CONFIG_SAML,
            settings_data=SAML_DB_CONFIG,
        ).full_clean()

    def test_saml_row_with_empty_local_list_passes_clean(self):
        """``{"local": []}`` declares no local source and stays valid."""
        TenantIntegrationConfig(
            tenant=self.tenant,
            config_type=config_store.CONFIG_SAML,
            settings_data={"metadata": {"inline": ["<EntityDescriptor/>"], "local": []}},
        ).full_clean()

    def test_saml_row_with_mdq_metadata_fails_clean(self):
        """pysaml2 ``mdq`` would perform unpinned outbound fetches (SSRF)."""
        row = TenantIntegrationConfig(
            tenant=self.tenant,
            config_type=config_store.CONFIG_SAML,
            settings_data={
                "metadata": {
                    "inline": ["<EntityDescriptor/>"],
                    "mdq": [{"url": "http://169.254.169.254/latest/meta-data"}],
                }
            },
        )
        with self.assertRaises(ValidationError) as ctx:
            row.full_clean()
        self.assertIn("settings_data", ctx.exception.message_dict)
        self.assertNotIn("169.254.169.254", str(ctx.exception))

    def test_saml_row_with_mdfile_metadata_fails_clean(self):
        """pysaml2 ``mdfile`` would read arbitrary server files."""
        row = TenantIntegrationConfig(
            tenant=self.tenant,
            config_type=config_store.CONFIG_SAML,
            settings_data={"metadata": {"inline": ["<EntityDescriptor/>"], "mdfile": ["/etc/passwd"]}},
        )
        with self.assertRaises(ValidationError) as ctx:
            row.full_clean()
        self.assertIn("settings_data", ctx.exception.message_dict)
        self.assertNotIn("/etc/passwd", str(ctx.exception))

    def test_saml_row_with_loader_metadata_fails_clean(self):
        """pysaml2 ``loader`` would import arbitrary classes."""
        row = TenantIntegrationConfig(
            tenant=self.tenant,
            config_type=config_store.CONFIG_SAML,
            settings_data={"metadata": {"inline": ["<EntityDescriptor/>"], "loader": ["saml2.mdstore.MetaDataFile"]}},
        )
        with self.assertRaises(ValidationError) as ctx:
            row.full_clean()
        self.assertIn("settings_data", ctx.exception.message_dict)
        self.assertNotIn("saml2.mdstore.MetaDataFile", str(ctx.exception))

    def test_saml_row_with_unknown_metadata_key_fails_clean(self):
        """Keys future pysaml2 versions may add are refused ahead of time."""
        row = TenantIntegrationConfig(
            tenant=self.tenant,
            config_type=config_store.CONFIG_SAML,
            settings_data={
                "metadata": {
                    "inline": ["<EntityDescriptor/>"],
                    "future_source": [{"url": "https://idp.example.com/metadata"}],
                }
            },
        )
        with self.assertRaises(ValidationError) as ctx:
            row.full_clean()
        self.assertIn("settings_data", ctx.exception.message_dict)
        self.assertNotIn("idp.example.com", str(ctx.exception))

    def test_saml_row_with_non_object_metadata_fails_clean(self):
        """A pysaml2 list spec must never reach ``MetadataStore.imp`` (importlib)."""
        row = TenantIntegrationConfig(
            tenant=self.tenant,
            config_type=config_store.CONFIG_SAML,
            settings_data={"metadata": [{"class": "saml2.mdstore.MetaDataFile", "metadata": ["/etc/passwd"]}]},
        )
        with self.assertRaises(ValidationError) as ctx:
            row.full_clean()
        self.assertIn("settings_data", ctx.exception.message_dict)
        self.assertNotIn("/etc/passwd", str(ctx.exception))

    def test_saml_row_with_non_text_inline_fails_clean(self):
        """``inline`` carries XML text only, never nested objects."""
        row = TenantIntegrationConfig(
            tenant=self.tenant,
            config_type=config_store.CONFIG_SAML,
            settings_data={"metadata": {"inline": [{"xml": "<EntityDescriptor/>"}]}},
        )
        with self.assertRaises(ValidationError) as ctx:
            row.full_clean()
        self.assertIn("settings_data", ctx.exception.message_dict)

    def test_saml_row_with_idp_entity_id_hint_passes_clean(self):
        """The ITAMbox-only duplicate-IdP hint is allowlisted alongside inline."""
        TenantIntegrationConfig(
            tenant=self.tenant,
            config_type=config_store.CONFIG_SAML,
            settings_data={
                "metadata": {"inline": ["<EntityDescriptor/>"], "idp_entity_id": "https://idp.example.com/metadata"}
            },
        ).full_clean()

    def test_non_saml_rows_are_not_affected_by_the_metadata_guard(self):
        TenantIntegrationConfig(
            tenant=self.tenant,
            config_type=config_store.CONFIG_OIDC,
            settings_data={"metadata": {"local": ["/etc/passwd"]}},
        ).full_clean()


class SAMLMetadataGuardHelperTests(TestCase):
    """Unit tests for the pure UI-SAML metadata guard helpers in core.validators."""

    def test_none_source_value_declares_no_content(self):
        self.assertFalse(saml_metadata_source_has_content(None))

    def test_scalar_source_values_count_by_truthiness(self):
        self.assertTrue(saml_metadata_source_has_content(1))
        self.assertFalse(saml_metadata_source_has_content(0))

    def test_absent_metadata_payload_is_not_refused(self):
        self.assertFalse(ui_saml_metadata_refused(None))

    def test_payload_with_forbidden_source_key_is_refused(self):
        self.assertTrue(ui_saml_metadata_refused({"mdq": [{"url": "http://169.254.169.254/latest/meta-data"}]}))


class LoginDomainModelTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Acme Corp", slug="acme")
        self.config = TenantIntegrationConfig.objects.create(
            tenant=self.tenant, config_type=config_store.CONFIG_LOGIN_DISCOVERY, settings_data={"method": "oidc"}
        )

    def _domain(self, domain, **kwargs):
        return TenantLoginDomain(config=self.config, tenant=self.tenant, domain=domain, **kwargs)

    def test_clean_normalizes_the_domain(self):
        row = self._domain(" Acme.COM. ")
        row.full_clean()
        self.assertEqual(row.domain, "acme.com")

    def test_public_email_provider_domains_are_rejected(self):
        with self.assertRaises(ValidationError):
            self._domain("gmail.com").full_clean()

    def test_malformed_domains_are_rejected(self):
        with self.assertRaises(ValidationError):
            self._domain("bad..example").full_clean()

    def test_env_claimed_domains_are_rejected(self):
        with override_settings(ITAMBOX_TENANT_LOGIN_DOMAINS={"acme": {"domains": ["acme.example"]}}):
            with self.assertRaises(ValidationError):
                self._domain("acme.example").full_clean()

    def test_env_claimed_domains_are_compared_after_normalization(self):
        with override_settings(ITAMBOX_TENANT_LOGIN_DOMAINS={"acme": {"domains": [" Acme.COM. "]}}):
            with self.assertRaises(ValidationError):
                self._domain("acme.com").full_clean()

    def test_login_domains_require_a_login_discovery_config(self):
        oidc_config = TenantIntegrationConfig.objects.create(tenant=self.tenant, config_type=config_store.CONFIG_OIDC)
        row = TenantLoginDomain(config=oidc_config, tenant=self.tenant, domain="acme.example")
        with self.assertRaises(ValidationError):
            row.full_clean()

    def test_domain_tenant_must_match_the_config_tenant(self):
        other = Tenant.objects.create(name="Other Corp", slug="other")
        row = TenantLoginDomain(config=self.config, tenant=other, domain="acme.example")
        with self.assertRaises(ValidationError):
            row.full_clean()

    def test_active_domains_are_unique_across_tenants(self):
        self._domain("acme.example").save()
        other = Tenant.objects.create(name="Other Corp", slug="other")
        other_config = TenantIntegrationConfig.objects.create(
            tenant=other, config_type=config_store.CONFIG_LOGIN_DISCOVERY
        )
        with self.assertRaises(IntegrityError):
            TenantLoginDomain.objects.create(config=other_config, tenant=other, domain="acme.example")

    def test_soft_deleted_domain_frees_the_claim(self):
        row = self._domain("acme.example")
        row.save()
        row.delete()
        self._domain("acme.example").save()


class LoginDiscoveryResolutionTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Acme Corp", slug="acme")
        self.config = TenantIntegrationConfig.objects.create(
            tenant=self.tenant,
            config_type=config_store.CONFIG_LOGIN_DISCOVERY,
            settings_data={"method": "oidc"},
        )

    def _claim(self, domain, *, tenant=None, config=None):
        return TenantLoginDomain.objects.create(
            config=config if config is not None else self.config,
            tenant=tenant if tenant is not None else self.tenant,
            domain=domain,
        )

    def test_login_domains_configured_short_circuits_on_env_without_queries(self):
        with override_settings(ITAMBOX_TENANT_LOGIN_DOMAINS={"acme": {"domains": ["acme.example"]}}):
            with CaptureQueriesContext(connection) as queries:
                self.assertTrue(config_store.login_domains_configured())
        self.assertEqual(len(queries), 0)

    def test_login_domains_configured_reads_database_claims(self):
        self.assertFalse(config_store.login_domains_configured())
        self._claim("acme.example")
        self.assertTrue(config_store.login_domains_configured())

    def test_environment_only_helper_stays_database_free(self):
        self._claim("acme.example")
        self.assertFalse(config_store.env_login_domains_configured())
        with override_settings(ITAMBOX_TENANT_LOGIN_DOMAINS={"acme": {"domains": ["acme.example"]}}):
            self.assertTrue(config_store.env_login_domains_configured())

    def test_resolve_db_login_domain_returns_the_claiming_tenant(self):
        self._claim("acme.example")
        self.assertEqual(config_store.resolve_db_login_domain("acme.example"), "acme")
        self.assertIsNone(config_store.resolve_db_login_domain("unknown.example"))

    def test_resolve_db_login_domain_excludes_env_pinned_slugs(self):
        self._claim("acme.example")
        self.assertIsNone(config_store.resolve_db_login_domain("acme.example", exclude_slugs={"acme"}))

    def test_resolve_db_login_domain_ignores_deleted_tenants_and_configs(self):
        self._claim("acme.example")
        self.tenant.deleted_at = timezone.now()
        self.tenant.save(update_fields=["deleted_at"])
        self.assertIsNone(config_store.resolve_db_login_domain("acme.example"))

        other = Tenant.objects.create(name="Other Corp", slug="other")
        other_config = TenantIntegrationConfig.objects.create(
            tenant=other, config_type=config_store.CONFIG_LOGIN_DISCOVERY, enabled=False
        )
        self._claim("other.example", tenant=other, config=other_config)
        self.assertIsNone(config_store.resolve_db_login_domain("other.example"))

    def test_login_discovery_method_reads_env_then_database(self):
        self.assertEqual(config_store.login_discovery_method("acme"), "oidc")

        with override_settings(ITAMBOX_TENANT_LOGIN_DOMAINS={"acme": {"domains": ["acme.example"], "method": "saml"}}):
            self.assertEqual(config_store.login_discovery_method("acme"), "saml")

        self.assertIsNone(config_store.login_discovery_method("missing"))

    def test_discovery_tenant_slug_for_domain_uses_database_claims_on_env_miss(self):
        from core.auth import discovery

        self._claim("acme.example")
        with override_settings(ITAMBOX_TENANT_LOGIN_DOMAINS={}):
            self.assertEqual(discovery._tenant_slug_for_domain("acme.example"), "acme")
            self.assertIsNone(discovery._tenant_slug_for_domain("unknown.example"))

    def test_env_mapping_wins_over_database_claim_for_the_same_domain(self):
        from core.auth import discovery

        other = Tenant.objects.create(name="Other Corp", slug="other")
        other_config = TenantIntegrationConfig.objects.create(
            tenant=other, config_type=config_store.CONFIG_LOGIN_DISCOVERY
        )
        self._claim("acme.example", tenant=other, config=other_config)

        with override_settings(ITAMBOX_TENANT_LOGIN_DOMAINS={"acme": {"domains": ["acme.example"]}}):
            self.assertEqual(discovery._tenant_slug_for_domain("acme.example"), "acme")

    def test_env_pinned_mapping_fails_closed_for_deleted_tenants(self):
        from core.auth import discovery

        self._claim("acme.example")
        self.tenant.deleted_at = timezone.now()
        self.tenant.save(update_fields=["deleted_at"])
        with override_settings(ITAMBOX_TENANT_LOGIN_DOMAINS={"acme": {"domains": ["acme.example"]}}):
            self.assertIsNone(discovery._tenant_slug_for_domain("acme.example"))

    def test_claimable_domain_rejects_public_and_malformed_input(self):
        self.assertEqual(config_store.claimable_domain(" Acme.COM. "), "acme.com")
        self.assertIsNone(config_store.claimable_domain("gmail.com"))
        self.assertIsNone(config_store.claimable_domain("bad..example"))


class ConsumerParityTests(TestCase):
    """Each migrated runtime consumer resolves through core.config_store."""

    def setUp(self):
        self.tenant = Tenant.objects.create(name="Acme Corp", slug="acme")

    def _db_config(self, config_type, settings_data, *, secrets=None, enabled=True):
        row = TenantIntegrationConfig.objects.create(
            tenant=self.tenant, config_type=config_type, settings_data=settings_data, enabled=enabled
        )
        if secrets:
            row.set_secrets(secrets)
            row.save()
        return row

    def test_oidc_settings_read_database_config_and_env_wins(self):
        self._db_config(config_store.CONFIG_OIDC, {"OIDC_RP_CLIENT_ID": "db-client"})
        set_current_tenant(self.tenant)

        self.assertEqual(TenantOIDCBackend.get_settings("OIDC_RP_CLIENT_ID"), "db-client")

        with override_settings(ITAMBOX_TENANT_OIDC_CONFIGS={"acme": {"OIDC_RP_CLIENT_ID": "env-client"}}):
            self.assertEqual(TenantOIDCBackend.get_settings("OIDC_RP_CLIENT_ID"), "env-client")

    def test_oidc_usable_config_reads_database_row(self):
        from core.auth.oidc import _usable_tenant_oidc_config

        self.assertIsNone(_usable_tenant_oidc_config(self.tenant))
        self._db_config(config_store.CONFIG_OIDC, OIDC_CONFIG)
        self.assertEqual(_usable_tenant_oidc_config(self.tenant), OIDC_CONFIG)

    def test_saml_tenant_config_reads_database_row_with_secrets(self):
        self._db_config(
            config_store.CONFIG_SAML,
            SAML_DB_CONFIG,
            secrets={"SP_PRIVATE_KEY": "private-key"},
        )
        config = _configured_saml_tenant("acme")
        self.assertEqual(config["entityid"], SAML_DB_CONFIG["entityid"])
        self.assertEqual(config["SP_PRIVATE_KEY"], "private-key")

        with override_settings(
            ITAMBOX_TENANT_SAML_CONFIGS={"acme": {**SAML_DB_CONFIG, "entityid": "https://env.example/"}}
        ):
            self.assertEqual(_configured_saml_tenant("acme")["entityid"], "https://env.example/")

    def test_saml_database_row_with_local_metadata_fails_closed_at_load(self):
        """Defense in depth: a row written without model validation is refused at load.

        ``bulk_create`` sends no pre_save signal, simulating a write path that
        bypassed the form and model guards.
        """
        TenantIntegrationConfig.objects.bulk_create(
            [
                TenantIntegrationConfig(
                    tenant=self.tenant,
                    config_type=config_store.CONFIG_SAML,
                    settings_data={**SAML_DB_CONFIG, "metadata": {"local": ["/etc/passwd"]}},
                )
            ]
        )
        self.assertIsNone(_configured_saml_tenant("acme"))

    def test_saml_database_row_with_remote_metadata_fails_closed_at_load(self):
        TenantIntegrationConfig.objects.bulk_create(
            [
                TenantIntegrationConfig(
                    tenant=self.tenant, config_type=config_store.CONFIG_SAML, settings_data=SAML_CONFIG
                )
            ]
        )
        self.assertIsNone(_configured_saml_tenant("acme"))

    def test_saml_database_row_with_mdq_metadata_fails_closed_at_load(self):
        """A bypassed row with an ``mdq`` source is refused before pysaml2 sees it."""
        TenantIntegrationConfig.objects.bulk_create(
            [
                TenantIntegrationConfig(
                    tenant=self.tenant,
                    config_type=config_store.CONFIG_SAML,
                    settings_data={
                        **SAML_DB_CONFIG,
                        "metadata": {
                            "inline": ["<EntityDescriptor/>"],
                            "mdq": [{"url": "http://169.254.169.254/latest/meta-data"}],
                        },
                    },
                )
            ]
        )
        self.assertIsNone(_configured_saml_tenant("acme"))

    def test_saml_database_row_with_non_object_metadata_fails_closed_at_load(self):
        """A bypassed list-spec row would reach ``MetadataStore.imp`` (importlib)."""
        TenantIntegrationConfig.objects.bulk_create(
            [
                TenantIntegrationConfig(
                    tenant=self.tenant,
                    config_type=config_store.CONFIG_SAML,
                    settings_data={
                        **SAML_DB_CONFIG,
                        "metadata": [{"class": "saml2.mdstore.MetaDataFile", "metadata": ["/etc/passwd"]}],
                    },
                )
            ]
        )
        self.assertIsNone(_configured_saml_tenant("acme"))

    def test_saml_env_entry_keeps_remote_and_local_metadata(self):
        """Environment entries are operator-controlled and keep the full contract."""
        with override_settings(ITAMBOX_TENANT_SAML_CONFIGS={"acme": SAML_CONFIG}):
            self.assertEqual(_configured_saml_tenant("acme"), SAML_CONFIG)
        with override_settings(
            ITAMBOX_TENANT_SAML_CONFIGS={"acme": {**SAML_CONFIG, "metadata": {"local": ["/srv/idp.xml"]}}}
        ):
            config = _configured_saml_tenant("acme")
            self.assertEqual(config["metadata"], {"local": ["/srv/idp.xml"]})

    def test_saml_disabled_entries_fail_closed(self):
        self._db_config(config_store.CONFIG_SAML, SAML_DB_CONFIG, enabled=False)
        self.assertIsNone(_configured_saml_tenant("acme"))

        with override_settings(ITAMBOX_TENANT_SAML_CONFIGS={"acme": {**SAML_CONFIG, "enabled": False}}):
            self.assertIsNone(_configured_saml_tenant("acme"))

    def test_ldap_backend_settings_read_database_config(self):
        set_current_tenant(self.tenant)
        backend = MultiTenantLDAPBackend()
        self.assertFalse(backend._is_configured())

        self._db_config(
            config_store.CONFIG_LDAP,
            {
                "SERVER_URI": "ldap://db.internal",
                "BIND_DN": "cn=service",
                "USER_DN_TEMPLATE": "uid=%(user)s,ou=users,dc=internal",
            },
            secrets={"BIND_PASSWORD": "bind-secret"},
        )
        settings_obj = backend.settings
        self.assertIsInstance(settings_obj, TenantLDAPSettings)
        self.assertEqual(settings_obj.SERVER_URI, "ldap://db.internal")
        self.assertEqual(settings_obj.BIND_PASSWORD, "bind-secret")
        self.assertTrue(backend._is_configured())

    def test_intune_task_reads_database_config(self):
        context = IntegrationContext(provider="microsoft-graph", operation="sync", tenant_id=self.tenant.pk)
        stub = SimpleNamespace(pk=self.tenant.pk, slug=self.tenant.slug)

        with self.assertRaises(IntegrationConfigurationError):
            run_intune_sync(stub, dry_run=True, job=None, integration_context=context)

        self._db_config(
            config_store.CONFIG_INTUNE,
            {"azure_tenant_id": "tenant-id", "client_id": "client-id"},
            secrets={"client_secret": "client-secret"},
        )
        # Configuration now resolves; the write guard fires before any client work.
        with self.assertRaises(PermissionDenied):
            run_intune_sync(stub, dry_run=False, job=None, integration_context=context, actor=None)

    def test_intune_command_gate_reads_database_config(self):
        self.assertFalse(config_store.is_configured("acme", config_store.CONFIG_INTUNE))
        self._db_config(config_store.CONFIG_INTUNE, {"azure_tenant_id": "tenant-id", "client_id": "client-id"})
        self.assertTrue(config_store.is_configured("acme", config_store.CONFIG_INTUNE))

    def test_bind_oidc_identity_issuers_include_database_configs(self):
        self._db_config(config_store.CONFIG_OIDC, OIDC_CONFIG)
        self.assertIn("https://idp.example.com/", configured_oidc_issuers())

        with override_settings(
            ITAMBOX_TENANT_OIDC_CONFIGS={"acme": {**OIDC_CONFIG, "OIDC_OP_ISSUER": "https://env-idp.example/"}}
        ):
            issuers = configured_oidc_issuers()
        self.assertIn("https://env-idp.example/", issuers)
        self.assertNotIn("https://idp.example.com/", issuers)

    def test_login_page_provider_enumeration_includes_database_configs(self):
        from core.auth.providers import get_login_providers

        self._db_config(config_store.CONFIG_OIDC, OIDC_CONFIG)
        with override_settings(ITAMBOX_TENANT_SAML_CONFIGS={}, ITAMBOX_TENANT_OIDC_CONFIGS={}):
            providers = get_login_providers()

        self.assertEqual([(p["protocol"], p["key"]) for p in providers], [("OIDC", "acme")])

    def test_login_page_provider_enumeration_env_still_wins(self):
        from core.auth.providers import get_login_providers

        self._db_config(config_store.CONFIG_OIDC, OIDC_CONFIG)
        env_config = {**OIDC_CONFIG, "OIDC_RP_CLIENT_ID": "env-client"}
        with override_settings(ITAMBOX_TENANT_SAML_CONFIGS={}, ITAMBOX_TENANT_OIDC_CONFIGS={"acme": env_config}):
            providers = get_login_providers()

        self.assertEqual([(p["protocol"], p["key"]) for p in providers], [("OIDC", "acme")])

    def test_login_page_provider_enumeration_includes_database_saml_rows(self):
        from core.auth.providers import get_login_providers

        self._db_config(config_store.CONFIG_SAML, SAML_DB_CONFIG)
        with override_settings(ITAMBOX_TENANT_SAML_CONFIGS={}, ITAMBOX_TENANT_OIDC_CONFIGS={}):
            providers = get_login_providers()

        self.assertEqual([(p["protocol"], p["key"]) for p in providers], [("SAML", "acme")])

    def test_login_page_provider_enumeration_skips_refused_database_saml_rows(self):
        """A row that bypassed validation (bulk_create) must not advertise a login button."""
        from core.auth.providers import get_login_providers

        TenantIntegrationConfig.objects.bulk_create(
            [
                TenantIntegrationConfig(
                    tenant=self.tenant,
                    config_type=config_store.CONFIG_SAML,
                    settings_data={
                        **SAML_DB_CONFIG,
                        "metadata": {
                            "inline": ["<EntityDescriptor/>"],
                            "mdq": [{"url": "http://169.254.169.254/latest/meta-data"}],
                        },
                    },
                )
            ]
        )
        with override_settings(ITAMBOX_TENANT_SAML_CONFIGS={}, ITAMBOX_TENANT_OIDC_CONFIGS={}):
            providers = get_login_providers()

        self.assertEqual(providers, [])

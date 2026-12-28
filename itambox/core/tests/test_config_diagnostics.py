"""Tests for ``core.config_diagnostics`` — the #1258 WP2 dry-run connection testers.

Covers each connector's checks with mocked network probes and LDAP clients:
valid configurations, failure classification, no persistence on dry-run, no
secret leakage in results or logs, timeout/redirect/HTTPS guards, the LDAP
sizelimit probe, the Intune token-cache bypass and login-discovery
collision/method checks.
"""

import socket
from unittest.mock import MagicMock, patch

import ldap as real_ldap
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings

from core import config_diagnostics, config_store
from core.errors import (
    IntegrationAuthenticationError,
    IntegrationConfigurationError,
    IntegrationContractError,
    IntegrationUnavailableError,
)
from core.models import TenantIntegrationConfig, TenantLoginDomain
from organization.models import Tenant

OIDC_CONFIG = {
    "OIDC_RP_CLIENT_ID": "itambox",
    "OIDC_RP_CLIENT_SECRET": "test-secret",
    "OIDC_OP_AUTHORIZATION_ENDPOINT": "https://idp.example.com/authorize",
    "OIDC_OP_TOKEN_ENDPOINT": "https://idp.example.com/token",
    "OIDC_OP_USER_ENDPOINT": "https://idp.example.com/userinfo",
    "OIDC_OP_ISSUER": "https://idp.example.com/",
    "OIDC_OP_JWKS_ENDPOINT": "https://idp.example.com/jwks",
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

SAML_METADATA_NO_CERT_XML = (
    '<EntityDescriptor xmlns="urn:oasis:names:tc:SAML:2.0:metadata" entityID="https://idp.example.com/metadata">'
    '<IDPSSODescriptor protocolSupportEnumeration="urn:oasis:names:tc:SAML:2.0:protocol">'
    '<SingleSignOnService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect" '
    'Location="https://idp.example.com/sso"/>'
    "</IDPSSODescriptor>"
    "</EntityDescriptor>"
)

SAML_CONFIG = {
    "entityid": "https://sp.example.com/saml2/metadata/",
    "base_url": "https://sp.example.com",
    "metadata": {"inline": [SAML_METADATA_XML]},
}

LDAP_CONFIG = {
    "SERVER_URI": "ldaps://ldap.example.com",
    "BIND_DN": "cn=admin,dc=example,dc=com",
    "BIND_PASSWORD": "bind-secret",
    "USER_SEARCH": {"base_dn": "ou=users,dc=example,dc=com", "filter": "(uid=%(user)s)", "scope": "SUBTREE"},
}

INTUNE_CONFIG = {
    "azure_tenant_id": "azure-tenant",
    "client_id": "client-id",
    "client_secret": "intune-secret",
    "default_status": "deployable",
}


def _response(status=200, json_data=None, text=""):
    response = MagicMock()
    response.status_code = status
    response.json.return_value = json_data
    response.text = text
    return response


def _check(result, name):
    return next((check for check in result.checks if check.name == name), None)


def _all_messages(result):
    return " ".join(check.message for check in result.checks) + " " + result.summary()


class OIDCDiagnosticsTests(TestCase):
    def test_valid_config_passes_with_network_probes_disabled(self):
        result = config_diagnostics.run_diagnostics(config_store.CONFIG_OIDC, OIDC_CONFIG, probe_network=False)
        self.assertTrue(result.passed)
        self.assertEqual(_check(result, "oidc.well_known").status, config_diagnostics.STATUS_SKIPPED)
        self.assertEqual(_check(result, "oidc.jwks").status, config_diagnostics.STATUS_SKIPPED)

    def test_missing_required_settings_are_named_without_values(self):
        payload = {key: value for key, value in OIDC_CONFIG.items() if key != "OIDC_RP_CLIENT_SECRET"}
        result = config_diagnostics.run_diagnostics(config_store.CONFIG_OIDC, payload, probe_network=False)
        self.assertFalse(result.passed)
        check = _check(result, "oidc.required_settings")
        self.assertEqual(check.status, config_diagnostics.STATUS_FAILED)
        self.assertIn("OIDC_RP_CLIENT_SECRET", check.message)
        self.assertNotIn("test-secret", _all_messages(result))

    def test_rs256_without_key_or_jwks_fails_signing_check(self):
        payload = {key: value for key, value in OIDC_CONFIG.items() if key != "OIDC_OP_JWKS_ENDPOINT"}
        result = config_diagnostics.run_diagnostics(config_store.CONFIG_OIDC, payload, probe_network=False)
        self.assertFalse(result.passed)
        self.assertEqual(_check(result, "oidc.signing").status, config_diagnostics.STATUS_FAILED)

    def test_well_known_probe_passes_on_issuer_match(self):
        with patch("core.config_diagnostics.request_pinned") as mock_pinned:
            mock_pinned.side_effect = [
                _response(200, {"issuer": "https://idp.example.com/"}),
                _response(200, {"keys": [{"kty": "RSA"}]}),
            ]
            result = config_diagnostics.run_diagnostics(config_store.CONFIG_OIDC, OIDC_CONFIG)
        self.assertTrue(result.passed, result.summary())
        self.assertEqual(_check(result, "oidc.well_known").status, config_diagnostics.STATUS_PASSED)
        method, url = mock_pinned.call_args_list[0].args
        self.assertEqual(method, "GET")
        self.assertEqual(url, "https://idp.example.com/.well-known/openid-configuration")
        self.assertEqual(mock_pinned.call_args_list[0].kwargs["timeout"], config_diagnostics.HTTP_TIMEOUT)

    def test_well_known_probe_fails_on_issuer_mismatch(self):
        with patch("core.config_diagnostics.request_pinned") as mock_pinned:
            mock_pinned.side_effect = [
                _response(200, {"issuer": "https://other.example.com/"}),
                _response(200, {"keys": [{"kty": "RSA"}]}),
            ]
            result = config_diagnostics.run_diagnostics(config_store.CONFIG_OIDC, OIDC_CONFIG)
        self.assertFalse(result.passed)
        self.assertEqual(_check(result, "oidc.well_known").status, config_diagnostics.STATUS_FAILED)
        self.assertEqual(_check(result, "oidc.jwks").status, config_diagnostics.STATUS_PASSED)

    def test_well_known_probe_classifies_timeout_as_unavailable(self):
        import requests as real_requests

        with patch("core.config_diagnostics.request_pinned") as mock_pinned:
            mock_pinned.side_effect = real_requests.exceptions.Timeout()
            result = config_diagnostics.run_diagnostics(config_store.CONFIG_OIDC, OIDC_CONFIG)
        self.assertFalse(result.passed)
        check = _check(result, "oidc.well_known")
        self.assertEqual(check.status, config_diagnostics.STATUS_FAILED)
        self.assertEqual(check.message, IntegrationUnavailableError.user_message)

    def test_well_known_probe_refuses_redirects(self):
        with patch("core.config_diagnostics.request_pinned") as mock_pinned:
            mock_pinned.return_value = _response(302)
            result = config_diagnostics.run_diagnostics(config_store.CONFIG_OIDC, OIDC_CONFIG)
        self.assertFalse(result.passed)
        check = _check(result, "oidc.well_known")
        self.assertEqual(check.message, IntegrationContractError.user_message)

    @override_settings(DEBUG=False)
    def test_plaintext_issuer_is_refused_outside_debug(self):
        payload = dict(OIDC_CONFIG, OIDC_OP_ISSUER="http://idp.example.com/")
        with patch("core.config_diagnostics.request_pinned") as mock_pinned:
            mock_pinned.return_value = _response(200, {"keys": [{"kty": "RSA"}]})
            result = config_diagnostics.run_diagnostics(config_store.CONFIG_OIDC, payload)
        requested_urls = [call.args[1] for call in mock_pinned.call_args_list]
        self.assertFalse(any("well-known" in url for url in requested_urls))
        self.assertFalse(result.passed)
        check = _check(result, "oidc.well_known")
        self.assertEqual(check.message, IntegrationConfigurationError.user_message)

    @override_settings(DEBUG=True)
    def test_plaintext_issuer_warns_in_debug(self):
        payload = dict(OIDC_CONFIG, OIDC_OP_ISSUER="http://idp.example.com/")
        with patch("core.config_diagnostics.request_pinned") as mock_pinned:
            mock_pinned.return_value = _response(200, {"issuer": "http://idp.example.com/"})
            result = config_diagnostics.run_diagnostics(config_store.CONFIG_OIDC, payload)
        warning = _check(result, "oidc.well_known.transport")
        self.assertIsNotNone(warning)
        self.assertEqual(warning.status, config_diagnostics.STATUS_WARNING)

    def test_jwks_probe_requires_non_empty_key_set(self):
        with patch("core.config_diagnostics.request_pinned") as mock_pinned:
            mock_pinned.side_effect = [
                _response(200, {"issuer": "https://idp.example.com/"}),
                _response(200, {"keys": []}),
            ]
            result = config_diagnostics.run_diagnostics(config_store.CONFIG_OIDC, OIDC_CONFIG)
        self.assertFalse(result.passed)
        self.assertEqual(_check(result, "oidc.jwks").status, config_diagnostics.STATUS_FAILED)
        self.assertEqual(_check(result, "oidc.well_known").status, config_diagnostics.STATUS_PASSED)

    def test_jwks_probe_passes_with_keys(self):
        with patch("core.config_diagnostics.request_pinned") as mock_pinned:
            mock_pinned.side_effect = [
                _response(200, {"issuer": "https://idp.example.com/"}),
                _response(200, {"keys": [{"kty": "RSA"}]}),
            ]
            result = config_diagnostics.run_diagnostics(config_store.CONFIG_OIDC, OIDC_CONFIG)
        self.assertTrue(result.passed, result.summary())

    def test_non_dict_payload_fails_cleanly(self):
        result = config_diagnostics.run_diagnostics(config_store.CONFIG_OIDC, "not-a-dict", probe_network=False)
        self.assertFalse(result.passed)
        self.assertEqual(_check(result, "oidc.payload").status, config_diagnostics.STATUS_FAILED)

    def test_unknown_config_type_is_rejected(self):
        with self.assertRaises(ValueError):
            config_diagnostics.run_diagnostics("unknown", {}, probe_network=False)


class SSRFGuardTests(TestCase):
    """Negative proof: tenant-controlled probe targets never leave the host.

    These tests run the REAL ``core.http.request_pinned`` guard while DNS
    fails closed and the actual socket send is patched, so any HTTP request to
    a blocked target would fail the test. Refusal messages must not leak
    internal addresses or DNS answers.
    """

    def run_without_network(self, config_type, payload, **kwargs):
        """Run diagnostics with DNS refused and the raw socket send patched."""
        with (
            patch("socket.getaddrinfo", side_effect=socket.gaierror),
            patch("requests.sessions.Session.request") as send,
        ):
            result = config_diagnostics.run_diagnostics(config_type, payload, **kwargs)
        return result, send

    def test_diagnostics_module_has_no_direct_requests_binding(self):
        # The pinned transport is the single outbound seam; a direct
        # ``requests`` binding in this module would bypass it unnoticed.
        self.assertFalse(hasattr(config_diagnostics, "requests"))

    def test_probes_route_through_request_pinned(self):
        with (
            patch("core.config_diagnostics.request_pinned") as mock_pinned,
            patch("requests.sessions.Session.request") as send,
        ):
            mock_pinned.side_effect = [
                _response(200, {"issuer": "https://idp.example.com/"}),
                _response(200, {"keys": [{"kty": "RSA"}]}),
            ]
            result = config_diagnostics.run_diagnostics(config_store.CONFIG_OIDC, OIDC_CONFIG)
        self.assertTrue(result.passed, result.summary())
        called_urls = [call.args[1] for call in mock_pinned.call_args_list]
        self.assertIn("https://idp.example.com/.well-known/openid-configuration", called_urls)
        self.assertIn("https://idp.example.com/jwks", called_urls)
        send.assert_not_called()

    def test_loopback_issuer_is_refused_without_any_http_send(self):
        payload = dict(OIDC_CONFIG, OIDC_OP_ISSUER="https://127.0.0.1:8443/")
        result, send = self.run_without_network(config_store.CONFIG_OIDC, payload)
        send.assert_not_called()
        check = _check(result, "oidc.well_known")
        self.assertEqual(check.status, config_diagnostics.STATUS_FAILED)
        self.assertEqual(check.message, IntegrationConfigurationError.user_message)
        self.assertNotIn("127.0.0.1", _all_messages(result))

    def test_ipv6_loopback_jwks_endpoint_is_refused(self):
        payload = dict(OIDC_CONFIG, OIDC_OP_JWKS_ENDPOINT="https://[::1]/jwks")
        result, send = self.run_without_network(config_store.CONFIG_OIDC, payload)
        send.assert_not_called()
        check = _check(result, "oidc.jwks")
        self.assertEqual(check.status, config_diagnostics.STATUS_FAILED)
        self.assertEqual(check.message, IntegrationConfigurationError.user_message)
        self.assertNotIn("::1", _all_messages(result))

    def test_cloud_metadata_endpoint_is_refused(self):
        payload = dict(OIDC_CONFIG, OIDC_OP_ISSUER="https://169.254.169.254/latest/meta-data")
        result, send = self.run_without_network(config_store.CONFIG_OIDC, payload)
        send.assert_not_called()
        self.assertFalse(result.passed)
        self.assertNotIn("169.254.169.254", _all_messages(result))

    def test_rfc1918_saml_remote_metadata_is_refused(self):
        payload = dict(SAML_CONFIG, metadata={"remote": [{"url": "https://10.0.0.1/idp.xml"}]})
        result, send = self.run_without_network(
            config_store.CONFIG_SAML, payload, tenant_slug="acme", probe_network=True
        )
        send.assert_not_called()
        check = _check(result, "saml.metadata_remote")
        self.assertEqual(check.status, config_diagnostics.STATUS_FAILED)
        self.assertEqual(check.message, IntegrationConfigurationError.user_message)
        self.assertNotIn("10.0.0.1", _all_messages(result))

    def test_host_resolving_to_internal_address_is_refused(self):
        # A DNS answer pointing at an internal address (rebinding-style) fails
        # closed before any connection is attempted.
        payload = dict(OIDC_CONFIG, OIDC_OP_JWKS_ENDPOINT="https://idp.example.com/jwks")
        fake_infos = [(None, None, None, None, ("10.0.0.1", 443))]
        with (
            patch("socket.getaddrinfo", return_value=fake_infos),
            patch("requests.sessions.Session.request") as send,
        ):
            result = config_diagnostics.run_diagnostics(config_store.CONFIG_OIDC, payload)
        send.assert_not_called()
        check = _check(result, "oidc.jwks")
        self.assertEqual(check.status, config_diagnostics.STATUS_FAILED)
        self.assertEqual(check.message, IntegrationConfigurationError.user_message)
        self.assertNotIn("10.0.0.1", _all_messages(result))

    def test_blocked_url_refusal_never_leaks_internal_addresses_into_logs(self):
        payload = dict(OIDC_CONFIG, OIDC_OP_ISSUER="https://169.254.169.254/latest/meta-data")
        with (
            patch("socket.getaddrinfo", side_effect=socket.gaierror),
            self.assertLogs("core.config_diagnostics", level="WARNING") as logs,
        ):
            result = config_diagnostics.run_diagnostics(config_store.CONFIG_OIDC, payload)
        joined = "\n".join(logs.output)
        self.assertNotIn("169.254.169.254", joined)
        self.assertNotIn("169.254.169.254", _all_messages(result))


class SAMLDiagnosticsTests(TestCase):
    def test_valid_inline_metadata_passes(self):
        result = config_diagnostics.run_diagnostics(
            config_store.CONFIG_SAML, SAML_CONFIG, tenant_slug="acme", probe_network=False
        )
        self.assertTrue(result.passed, result.summary())
        self.assertEqual(_check(result, "saml.metadata_inline.sso_endpoint").status, config_diagnostics.STATUS_PASSED)
        self.assertEqual(_check(result, "saml.metadata_inline.signing_cert").status, config_diagnostics.STATUS_PASSED)

    def test_missing_entity_identity_fails(self):
        payload = {"metadata": {"inline": [SAML_METADATA_XML]}}
        result = config_diagnostics.run_diagnostics(
            config_store.CONFIG_SAML, payload, tenant_slug="acme", probe_network=False
        )
        self.assertFalse(result.passed)
        self.assertEqual(_check(result, "saml.entity").status, config_diagnostics.STATUS_FAILED)

    def test_missing_metadata_fails(self):
        payload = {"entityid": "https://sp.example.com/saml2/metadata/"}
        result = config_diagnostics.run_diagnostics(
            config_store.CONFIG_SAML, payload, tenant_slug="acme", probe_network=False
        )
        self.assertFalse(result.passed)
        self.assertEqual(_check(result, "saml.metadata_present").status, config_diagnostics.STATUS_FAILED)

    def test_metadata_without_signing_cert_fails_cert_check(self):
        payload = dict(SAML_CONFIG, metadata={"inline": [SAML_METADATA_NO_CERT_XML]})
        result = config_diagnostics.run_diagnostics(
            config_store.CONFIG_SAML, payload, tenant_slug="acme", probe_network=False
        )
        self.assertFalse(result.passed)
        self.assertEqual(_check(result, "saml.metadata_inline.signing_cert").status, config_diagnostics.STATUS_FAILED)

    def test_unparseable_metadata_fails(self):
        payload = dict(SAML_CONFIG, metadata={"inline": ["<not-xml"]})
        result = config_diagnostics.run_diagnostics(
            config_store.CONFIG_SAML, payload, tenant_slug="acme", probe_network=False
        )
        self.assertFalse(result.passed)
        self.assertEqual(_check(result, "saml.metadata_inline").status, config_diagnostics.STATUS_FAILED)

    def test_disabled_signature_requirements_warn(self):
        payload = dict(SAML_CONFIG, want_assertions_signed=False, want_response_signed=False)
        result = config_diagnostics.run_diagnostics(
            config_store.CONFIG_SAML, payload, tenant_slug="acme", probe_network=False
        )
        self.assertTrue(result.passed)
        self.assertEqual(_check(result, "saml.want_assertions_signed").status, config_diagnostics.STATUS_WARNING)
        self.assertEqual(_check(result, "saml.want_response_signed").status, config_diagnostics.STATUS_WARNING)

    def test_remote_metadata_is_fetched_with_guards(self):
        payload = dict(
            SAML_CONFIG,
            metadata={"remote": [{"url": "https://idp.example.com/metadata"}]},
        )
        with patch("core.config_diagnostics.request_pinned") as mock_pinned:
            mock_pinned.return_value = _response(200, text=SAML_METADATA_XML)
            result = config_diagnostics.run_diagnostics(
                config_store.CONFIG_SAML, payload, tenant_slug="acme", probe_network=True
            )
        self.assertTrue(result.passed, result.summary())
        method, url = mock_pinned.call_args.args
        self.assertEqual(method, "GET")
        self.assertEqual(url, "https://idp.example.com/metadata")
        self.assertEqual(mock_pinned.call_args.kwargs["timeout"], config_diagnostics.HTTP_TIMEOUT)
        self.assertEqual(_check(result, "saml.metadata_remote").status, config_diagnostics.STATUS_PASSED)

    def test_remote_metadata_fetch_failure_is_classified(self):
        payload = dict(SAML_CONFIG, metadata={"remote": [{"url": "https://idp.example.com/metadata"}]})
        with patch("core.config_diagnostics.request_pinned") as mock_pinned:
            mock_pinned.return_value = _response(500)
            result = config_diagnostics.run_diagnostics(
                config_store.CONFIG_SAML, payload, tenant_slug="acme", probe_network=True
            )
        self.assertFalse(result.passed)
        check = _check(result, "saml.metadata_remote")
        self.assertEqual(check.message, IntegrationUnavailableError.user_message)

    def test_sp_config_compile_failure_is_reported(self):
        with (
            patch("core.config_diagnostics.shutil") as mock_shutil,
            patch("core.config_diagnostics.SPConfig") as mock_sp_config,
        ):
            mock_shutil.which.return_value = "/usr/bin/xmlsec1"
            mock_sp_config.return_value.load.side_effect = ValueError("bad config")
            result = config_diagnostics.run_diagnostics(
                config_store.CONFIG_SAML, SAML_CONFIG, tenant_slug="acme", probe_network=False
            )
        self.assertFalse(result.passed)
        self.assertEqual(_check(result, "saml.sp_config").status, config_diagnostics.STATUS_FAILED)

    def test_sp_config_check_never_hands_local_paths_to_pysaml2(self):
        """Local files are not read during the dry-run (no file-read oracle)."""
        payload = dict(SAML_CONFIG, metadata={"local": ["/etc/passwd"], "inline": [SAML_METADATA_XML]})
        with (
            patch("core.config_diagnostics.shutil") as mock_shutil,
            patch("core.config_diagnostics.SPConfig") as mock_sp_config,
        ):
            mock_shutil.which.return_value = "/usr/bin/xmlsec1"
            result = config_diagnostics.run_diagnostics(
                config_store.CONFIG_SAML, payload, tenant_slug="acme", probe_network=False
            )
        self.assertTrue(result.passed, result.summary())
        sp_config_dict = mock_sp_config.return_value.load.call_args.args[0]
        self.assertNotIn("local", sp_config_dict["metadata"])
        self.assertEqual(sp_config_dict["metadata"]["inline"], [SAML_METADATA_XML])
        local_check = _check(result, "saml.metadata_local")
        self.assertIsNotNone(local_check)
        self.assertEqual(local_check.status, config_diagnostics.STATUS_SKIPPED)

    def test_sp_config_check_skipped_without_xmlsec1(self):
        with patch("core.config_diagnostics.shutil") as mock_shutil:
            mock_shutil.which.return_value = None
            result = config_diagnostics.run_diagnostics(
                config_store.CONFIG_SAML, SAML_CONFIG, tenant_slug="acme", probe_network=False
            )
        self.assertEqual(_check(result, "saml.sp_config").status, config_diagnostics.STATUS_SKIPPED)


class LDAPDiagnosticsTests(TestCase):
    def _mock_ldap_module(self):
        mock_ldap = MagicMock()
        mock_ldap.SCOPE_BASE = real_ldap.SCOPE_BASE
        mock_ldap.SCOPE_ONELEVEL = real_ldap.SCOPE_ONELEVEL
        mock_ldap.SCOPE_SUBTREE = real_ldap.SCOPE_SUBTREE
        mock_ldap.OPT_NETWORK_TIMEOUT = real_ldap.OPT_NETWORK_TIMEOUT
        return mock_ldap

    def test_dependency_unavailable_fails(self):
        with patch("core.auth.ldap.django_auth_ldap_installed", False):
            result = config_diagnostics.run_diagnostics(config_store.CONFIG_LDAP, LDAP_CONFIG, probe_network=False)
        self.assertFalse(result.passed)
        self.assertEqual(_check(result, "ldap.dependency").status, config_diagnostics.STATUS_FAILED)

    def test_missing_server_uri_fails(self):
        result = config_diagnostics.run_diagnostics(config_store.CONFIG_LDAP, {}, probe_network=False)
        self.assertFalse(result.passed)
        self.assertEqual(_check(result, "ldap.server_uri").status, config_diagnostics.STATUS_FAILED)

    def test_plaintext_ldap_without_start_tls_warns(self):
        payload = dict(LDAP_CONFIG, SERVER_URI="ldap://ldap.example.com")
        result = config_diagnostics.run_diagnostics(config_store.CONFIG_LDAP, payload, probe_network=False)
        self.assertTrue(result.passed)
        self.assertEqual(_check(result, "ldap.server_uri").status, config_diagnostics.STATUS_WARNING)

    def test_invalid_scheme_fails(self):
        payload = dict(LDAP_CONFIG, SERVER_URI="http://ldap.example.com")
        result = config_diagnostics.run_diagnostics(config_store.CONFIG_LDAP, payload, probe_network=False)
        self.assertFalse(result.passed)
        self.assertEqual(_check(result, "ldap.server_uri").status, config_diagnostics.STATUS_FAILED)

    def test_bind_and_sizelimit_search_probe_pass(self):
        mock_ldap = self._mock_ldap_module()
        connection = mock_ldap.initialize.return_value
        with patch("core.auth.ldap.ldap", mock_ldap):
            result = config_diagnostics.run_diagnostics(config_store.CONFIG_LDAP, LDAP_CONFIG, probe_network=True)
        self.assertTrue(result.passed, result.summary())
        connection.simple_bind_s.assert_called_once_with("cn=admin,dc=example,dc=com", "bind-secret")
        search_kwargs = connection.search_ext_s.call_args
        self.assertEqual(search_kwargs.args[0], "ou=users,dc=example,dc=com")
        self.assertEqual(search_kwargs.kwargs["sizelimit"], 1)
        self.assertEqual(search_kwargs.kwargs["attrlist"], [])
        self.assertNotIn("bind-secret", _all_messages(result))

    def test_anonymous_bind_when_no_bind_dn(self):
        payload = {key: value for key, value in LDAP_CONFIG.items() if key not in ("BIND_DN", "BIND_PASSWORD")}
        mock_ldap = self._mock_ldap_module()
        connection = mock_ldap.initialize.return_value
        with patch("core.auth.ldap.ldap", mock_ldap):
            result = config_diagnostics.run_diagnostics(config_store.CONFIG_LDAP, payload, probe_network=True)
        self.assertTrue(result.passed, result.summary())
        connection.simple_bind_s.assert_called_once_with()

    def test_bind_failure_is_classified_and_skips_search(self):
        from core.auth.ldap import LDAPAuthenticationError

        mock_ldap = self._mock_ldap_module()
        connection = mock_ldap.initialize.return_value
        connection.simple_bind_s.side_effect = real_ldap.INVALID_CREDENTIALS()
        with patch("core.auth.ldap.ldap", mock_ldap):
            result = config_diagnostics.run_diagnostics(config_store.CONFIG_LDAP, LDAP_CONFIG, probe_network=True)
        self.assertFalse(result.passed)
        check = _check(result, "ldap.bind")
        self.assertEqual(check.status, config_diagnostics.STATUS_FAILED)
        self.assertEqual(check.message, LDAPAuthenticationError.user_message)
        self.assertEqual(_check(result, "ldap.search_probe").status, config_diagnostics.STATUS_SKIPPED)
        connection.search_ext_s.assert_not_called()

    def test_search_probe_failure_is_classified(self):
        from core.auth.ldap import LDAPUnavailableError

        mock_ldap = self._mock_ldap_module()
        connection = mock_ldap.initialize.return_value
        connection.search_ext_s.side_effect = real_ldap.SERVER_DOWN()
        with patch("core.auth.ldap.ldap", mock_ldap):
            result = config_diagnostics.run_diagnostics(config_store.CONFIG_LDAP, LDAP_CONFIG, probe_network=True)
        self.assertFalse(result.passed)
        check = _check(result, "ldap.search_probe")
        self.assertEqual(check.message, LDAPUnavailableError.user_message)

    def test_no_search_base_skips_probe(self):
        payload = {key: value for key, value in LDAP_CONFIG.items() if key != "USER_SEARCH"}
        mock_ldap = self._mock_ldap_module()
        with patch("core.auth.ldap.ldap", mock_ldap):
            result = config_diagnostics.run_diagnostics(config_store.CONFIG_LDAP, payload, probe_network=True)
        self.assertTrue(result.passed)
        self.assertEqual(_check(result, "ldap.search_probe").status, config_diagnostics.STATUS_SKIPPED)

    def test_network_disabled_skips_probes(self):
        result = config_diagnostics.run_diagnostics(config_store.CONFIG_LDAP, LDAP_CONFIG, probe_network=False)
        self.assertEqual(_check(result, "ldap.bind").status, config_diagnostics.STATUS_SKIPPED)
        self.assertEqual(_check(result, "ldap.search_probe").status, config_diagnostics.STATUS_SKIPPED)


class IntuneDiagnosticsTests(TestCase):
    def setUp(self):
        from assets.models import StatusLabel

        StatusLabel.objects.get_or_create(name="Deployable", defaults={"slug": "deployable"})

    def test_missing_required_fields_fail(self):
        payload = {key: value for key, value in INTUNE_CONFIG.items() if key != "client_secret"}
        result = config_diagnostics.run_diagnostics(config_store.CONFIG_INTUNE, payload, probe_network=False)
        self.assertFalse(result.passed)
        check = _check(result, "intune.required_fields")
        self.assertIn("client_secret", check.message)
        self.assertNotIn("intune-secret", _all_messages(result))

    def test_unknown_default_status_slug_fails(self):
        payload = dict(INTUNE_CONFIG, default_status="no-such-status")
        result = config_diagnostics.run_diagnostics(config_store.CONFIG_INTUNE, payload, probe_network=False)
        self.assertFalse(result.passed)
        self.assertEqual(_check(result, "intune.default_status").status, config_diagnostics.STATUS_FAILED)

    def test_known_default_status_slug_passes(self):
        result = config_diagnostics.run_diagnostics(config_store.CONFIG_INTUNE, INTUNE_CONFIG, probe_network=False)
        self.assertEqual(_check(result, "intune.default_status").status, config_diagnostics.STATUS_PASSED)

    def test_token_and_graph_probes_pass_without_touching_token_cache(self):
        from core.integrations import intune as intune_module

        cache_before = dict(intune_module._TOKEN_CACHE)
        with patch("core.config_diagnostics.request_pinned") as mock_pinned:
            mock_pinned.side_effect = [
                _response(200, {"access_token": "fresh-token"}),
                _response(200, {"value": []}),
            ]
            result = config_diagnostics.run_diagnostics(config_store.CONFIG_INTUNE, INTUNE_CONFIG, probe_network=True)
        self.assertTrue(result.passed, result.summary())
        self.assertEqual(intune_module._TOKEN_CACHE, cache_before)
        token_call, graph_call = mock_pinned.call_args_list
        self.assertEqual(token_call.args[0], "POST")
        self.assertIn("login.microsoftonline.com", token_call.args[1])
        self.assertEqual(token_call.kwargs["timeout"], config_diagnostics.HTTP_TIMEOUT)
        self.assertEqual(token_call.kwargs["data"]["client_secret"], "intune-secret")
        self.assertEqual(graph_call.args[0], "GET")
        self.assertEqual(graph_call.kwargs["timeout"], config_diagnostics.HTTP_TIMEOUT)
        self.assertNotIn("intune-secret", _all_messages(result))
        self.assertNotIn("fresh-token", _all_messages(result))

    def test_token_failure_is_classified_and_skips_graph_probe(self):
        with patch("core.config_diagnostics.request_pinned") as mock_pinned:
            mock_pinned.return_value = _response(401, {"error": "invalid_client"})
            result = config_diagnostics.run_diagnostics(config_store.CONFIG_INTUNE, INTUNE_CONFIG, probe_network=True)
        self.assertFalse(result.passed)
        check = _check(result, "intune.token")
        self.assertEqual(check.message, IntegrationAuthenticationError.user_message)
        self.assertEqual(_check(result, "intune.graph_probe").status, config_diagnostics.STATUS_SKIPPED)
        self.assertEqual(mock_pinned.call_count, 1)

    def test_token_guard_refusal_is_classified_as_blocked_url_without_leaks(self):
        """The URL guard's refusal reaches the token probe as a constant cause type."""
        with patch("core.config_diagnostics.request_pinned") as mock_pinned:
            mock_pinned.side_effect = ValidationError("host 10.0.0.1 is not a public address")
            result = config_diagnostics.run_diagnostics(config_store.CONFIG_INTUNE, INTUNE_CONFIG, probe_network=True)
        self.assertFalse(result.passed)
        check = _check(result, "intune.token")
        self.assertEqual(check.status, config_diagnostics.STATUS_FAILED)
        self.assertEqual(check.message, IntegrationConfigurationError.user_message)
        self.assertEqual(_check(result, "intune.graph_probe").status, config_diagnostics.STATUS_SKIPPED)
        self.assertNotIn("10.0.0.1", _all_messages(result))

    def test_graph_probe_403_fails_consent_check(self):
        with patch("core.config_diagnostics.request_pinned") as mock_pinned:
            mock_pinned.side_effect = [
                _response(200, {"access_token": "fresh-token"}),
                _response(403),
            ]
            result = config_diagnostics.run_diagnostics(config_store.CONFIG_INTUNE, INTUNE_CONFIG, probe_network=True)
        self.assertFalse(result.passed)
        check = _check(result, "intune.graph_probe")
        self.assertEqual(check.message, IntegrationAuthenticationError.user_message)

    def test_network_disabled_skips_probes(self):
        result = config_diagnostics.run_diagnostics(config_store.CONFIG_INTUNE, INTUNE_CONFIG, probe_network=False)
        self.assertEqual(_check(result, "intune.token").status, config_diagnostics.STATUS_SKIPPED)
        self.assertEqual(_check(result, "intune.graph_probe").status, config_diagnostics.STATUS_SKIPPED)


class LoginDiscoveryDiagnosticsTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Acme Corp", slug="acme")
        self.other_tenant = Tenant.objects.create(name="Other Corp", slug="other")

    def _run(self, payload, **kwargs):
        return config_diagnostics.run_diagnostics(
            config_store.CONFIG_LOGIN_DISCOVERY, payload, tenant_slug="acme", probe_network=False, **kwargs
        )

    def test_invalid_method_fails(self):
        result = self._run({"method": "saml2", "domains": ["example.com"]})
        self.assertFalse(result.passed)
        self.assertEqual(_check(result, "login_discovery.method").status, config_diagnostics.STATUS_FAILED)

    def test_public_email_domain_is_rejected(self):
        result = self._run({"method": "oidc", "domains": ["gmail.com"]})
        self.assertFalse(result.passed)
        self.assertEqual(_check(result, "login_discovery.domains").status, config_diagnostics.STATUS_FAILED)

    def test_invalid_domain_is_rejected(self):
        result = self._run({"method": "oidc", "domains": ["not a domain"]})
        self.assertFalse(result.passed)

    def test_missing_domains_fail(self):
        result = self._run({"method": "oidc", "domains": []})
        self.assertFalse(result.passed)
        self.assertEqual(_check(result, "login_discovery.domains").status, config_diagnostics.STATUS_FAILED)

    def test_missing_tenant_slug_fails(self):
        result = config_diagnostics.run_diagnostics(
            config_store.CONFIG_LOGIN_DISCOVERY, {"method": "oidc", "domains": ["example.com"]}, probe_network=False
        )
        self.assertFalse(result.passed)

    @override_settings(ITAMBOX_TENANT_OIDC_CONFIGS={"acme": OIDC_CONFIG})
    def test_valid_payload_with_matching_provider_passes(self):
        result = self._run({"method": "oidc", "domains": ["example.com"]})
        self.assertTrue(result.passed, result.summary())
        self.assertEqual(_check(result, "login_discovery.provider_match").status, config_diagnostics.STATUS_PASSED)

    @override_settings(ITAMBOX_TENANT_OIDC_CONFIGS={"acme": OIDC_CONFIG})
    def test_method_mismatch_with_available_providers_fails(self):
        result = self._run({"method": "saml", "domains": ["example.com"]})
        self.assertFalse(result.passed)
        self.assertEqual(_check(result, "login_discovery.provider_match").status, config_diagnostics.STATUS_FAILED)

    def test_no_provider_configured_fails(self):
        result = self._run({"method": "oidc", "domains": ["example.com"]})
        self.assertFalse(result.passed)
        self.assertEqual(_check(result, "login_discovery.provider_match").status, config_diagnostics.STATUS_FAILED)

    @override_settings(
        ITAMBOX_TENANT_LOGIN_DOMAINS={"other": {"method": "oidc", "domains": ["example.com"]}},
        ITAMBOX_TENANT_OIDC_CONFIGS={"acme": OIDC_CONFIG, "other": OIDC_CONFIG},
    )
    def test_env_collision_with_another_tenant_fails(self):
        result = self._run({"method": "oidc", "domains": ["example.com"]})
        self.assertFalse(result.passed)
        self.assertEqual(_check(result, "login_discovery.env_collision").status, config_diagnostics.STATUS_FAILED)

    @override_settings(
        ITAMBOX_TENANT_LOGIN_DOMAINS={"acme": {"method": "oidc", "domains": ["example.com"]}},
        ITAMBOX_TENANT_OIDC_CONFIGS={"acme": OIDC_CONFIG},
    )
    def test_env_claim_for_own_tenant_warns_about_shadowing(self):
        result = self._run({"method": "oidc", "domains": ["example.com"]})
        self.assertTrue(result.passed)
        self.assertEqual(_check(result, "login_discovery.env_collision").status, config_diagnostics.STATUS_WARNING)

    @override_settings(ITAMBOX_TENANT_OIDC_CONFIGS={"acme": OIDC_CONFIG, "other": OIDC_CONFIG})
    def test_db_collision_with_another_tenant_fails(self):
        other_config = TenantIntegrationConfig.objects.create(
            tenant=self.other_tenant,
            config_type=config_store.CONFIG_LOGIN_DISCOVERY,
            settings_data={"method": "oidc"},
        )
        TenantLoginDomain.objects.create(config=other_config, tenant=self.other_tenant, domain="example.com")
        result = self._run({"method": "oidc", "domains": ["example.com"]})
        self.assertFalse(result.passed)
        self.assertEqual(_check(result, "login_discovery.db_collision").status, config_diagnostics.STATUS_FAILED)

    @override_settings(ITAMBOX_TENANT_OIDC_CONFIGS={"acme": OIDC_CONFIG})
    def test_unsaved_domain_route_simulation_is_skipped(self):
        result = self._run({"method": "oidc", "domains": ["example.com"]})
        route_check = _check(result, "login_discovery.route[example.com]")
        self.assertEqual(route_check.status, config_diagnostics.STATUS_SKIPPED)

    @override_settings(ITAMBOX_TENANT_OIDC_CONFIGS={"acme": OIDC_CONFIG})
    def test_persisted_domain_route_simulation_passes(self):
        config = TenantIntegrationConfig.objects.create(
            tenant=self.tenant,
            config_type=config_store.CONFIG_LOGIN_DISCOVERY,
            settings_data={"method": "oidc"},
        )
        TenantLoginDomain.objects.create(config=config, tenant=self.tenant, domain="example.com")
        result = self._run({"method": "oidc", "domains": ["example.com"]})
        self.assertTrue(result.passed, result.summary())
        route_check = _check(result, "login_discovery.route[example.com]")
        self.assertEqual(route_check.status, config_diagnostics.STATUS_PASSED)

    @override_settings(ITAMBOX_TENANT_OIDC_CONFIGS={"acme": OIDC_CONFIG})
    def test_dry_run_persists_nothing(self):
        result = self._run({"method": "oidc", "domains": ["example.com"]})
        self.assertTrue(result.passed, result.summary())
        self.assertEqual(TenantIntegrationConfig.objects.count(), 0)
        self.assertEqual(TenantLoginDomain.objects.count(), 0)


class AutoApprovalDiagnosticsTests(TestCase):
    def _run(self, payload):
        return config_diagnostics.run_diagnostics(
            config_store.CONFIG_REQUISITION_AUTO_APPROVAL, payload, probe_network=False
        )

    def test_valid_thresholds_pass(self):
        result = self._run({"accessory": 5, "consumable": 0})
        self.assertTrue(result.passed)

    def test_negative_threshold_fails(self):
        result = self._run({"accessory": -1})
        self.assertFalse(result.passed)
        self.assertEqual(_check(result, "auto_approval.thresholds").status, config_diagnostics.STATUS_FAILED)

    def test_boolean_threshold_is_rejected(self):
        result = self._run({"accessory": True})
        self.assertFalse(result.passed)

    def test_non_integer_threshold_fails(self):
        result = self._run({"consumable": "5"})
        self.assertFalse(result.passed)

    def test_unknown_key_fails(self):
        result = self._run({"licenses": 3})
        self.assertFalse(result.passed)
        self.assertEqual(_check(result, "auto_approval.keys").status, config_diagnostics.STATUS_FAILED)

    def test_empty_payload_warns_but_passes(self):
        result = self._run({})
        self.assertTrue(result.passed)
        self.assertEqual(_check(result, "auto_approval.thresholds").status, config_diagnostics.STATUS_WARNING)


class StoredSecretResolutionTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Acme Corp", slug="acme")

    def _run_intune_blank_secret(self, payload):
        from assets.models import StatusLabel

        StatusLabel.objects.get_or_create(name="Deployable", defaults={"slug": "deployable"})
        with patch("core.config_diagnostics.request_pinned") as mock_pinned:
            mock_pinned.side_effect = [
                _response(200, {"access_token": "fresh-token"}),
                _response(200, {"value": []}),
            ]
            result = config_diagnostics.run_diagnostics(
                config_store.CONFIG_INTUNE, payload, tenant_slug="acme", probe_network=True
            )
        return result, mock_pinned

    def test_blank_secret_resolves_from_database_row_in_memory(self):
        row = TenantIntegrationConfig.objects.create(
            tenant=self.tenant,
            config_type=config_store.CONFIG_OIDC,
            settings_data={key: value for key, value in OIDC_CONFIG.items() if key != "OIDC_RP_CLIENT_SECRET"},
        )
        row.set_secrets({"OIDC_RP_CLIENT_SECRET": "stored-db-secret"})
        row.save()
        payload = dict(OIDC_CONFIG, OIDC_RP_CLIENT_SECRET="")
        result = config_diagnostics.run_diagnostics(
            config_store.CONFIG_OIDC, payload, tenant_slug="acme", probe_network=False
        )
        self.assertTrue(result.passed, result.summary())
        self.assertNotIn("stored-db-secret", _all_messages(result))

    @override_settings(ITAMBOX_TENANT_OIDC_CONFIGS={"acme": OIDC_CONFIG})
    def test_blank_secret_resolves_from_environment_entry(self):
        payload = dict(OIDC_CONFIG, OIDC_RP_CLIENT_SECRET="")
        result = config_diagnostics.run_diagnostics(
            config_store.CONFIG_OIDC, payload, tenant_slug="acme", probe_network=False
        )
        self.assertTrue(result.passed, result.summary())
        self.assertNotIn("test-secret", _all_messages(result))

    def test_intune_blank_secret_resolves_from_database_row_in_memory(self):
        row = TenantIntegrationConfig.objects.create(
            tenant=self.tenant,
            config_type=config_store.CONFIG_INTUNE,
            settings_data={key: value for key, value in INTUNE_CONFIG.items() if key != "client_secret"},
        )
        row.set_secrets({"client_secret": "stored-intune-db-secret"})
        row.save()
        payload = dict(INTUNE_CONFIG, client_secret="")

        result, mock_pinned = self._run_intune_blank_secret(payload)

        self.assertTrue(result.passed, result.summary())
        self.assertEqual(mock_pinned.call_args_list[0].kwargs["data"]["client_secret"], "stored-intune-db-secret")
        self.assertEqual(payload["client_secret"], "")
        self.assertNotIn("stored-intune-db-secret", _all_messages(result))

    @override_settings(ITAMBOX_TENANT_INTUNE_CONFIGS={"acme": INTUNE_CONFIG})
    def test_intune_blank_secret_resolves_from_environment_entry(self):
        payload = dict(INTUNE_CONFIG, client_secret="")

        result, mock_pinned = self._run_intune_blank_secret(payload)

        self.assertTrue(result.passed, result.summary())
        self.assertEqual(mock_pinned.call_args_list[0].kwargs["data"]["client_secret"], "intune-secret")
        self.assertEqual(payload["client_secret"], "")
        self.assertNotIn("intune-secret", _all_messages(result))

    @override_settings(ITAMBOX_TENANT_INTUNE_CONFIGS={"acme": dict(INTUNE_CONFIG, client_secret="")})
    def test_intune_blank_secret_does_not_resolve_a_blank_stored_secret(self):
        payload = dict(INTUNE_CONFIG, client_secret="")
        with patch("core.config_diagnostics.request_pinned") as mock_pinned:
            result = config_diagnostics.run_diagnostics(
                config_store.CONFIG_INTUNE, payload, tenant_slug="acme", probe_network=True
            )

        self.assertFalse(result.passed)
        self.assertEqual(_check(result, "intune.required_fields").status, config_diagnostics.STATUS_FAILED)
        mock_pinned.assert_not_called()

    def test_typed_secret_wins_over_stored_secret(self):
        row = TenantIntegrationConfig.objects.create(
            tenant=self.tenant,
            config_type=config_store.CONFIG_OIDC,
            settings_data={key: value for key, value in OIDC_CONFIG.items() if key != "OIDC_RP_CLIENT_SECRET"},
        )
        row.set_secrets({"OIDC_RP_CLIENT_SECRET": "stored-db-secret"})
        row.save()
        payload = dict(OIDC_CONFIG, OIDC_RP_CLIENT_SECRET="typed-secret")
        with patch("core.config_diagnostics.request_pinned") as mock_pinned:
            mock_pinned.side_effect = [
                _response(200, {"issuer": "https://idp.example.com/"}),
                _response(200, {"keys": [{"kty": "RSA"}]}),
            ]
            result = config_diagnostics.run_diagnostics(
                config_store.CONFIG_OIDC, payload, tenant_slug="acme", probe_network=True
            )
        self.assertTrue(result.passed, result.summary())
        self.assertNotIn("typed-secret", _all_messages(result))
        self.assertNotIn("stored-db-secret", _all_messages(result))

    def test_failures_never_leak_secrets_into_logs(self):
        row = TenantIntegrationConfig.objects.create(
            tenant=self.tenant,
            config_type=config_store.CONFIG_OIDC,
            settings_data={key: value for key, value in OIDC_CONFIG.items() if key != "OIDC_RP_CLIENT_SECRET"},
        )
        row.set_secrets({"OIDC_RP_CLIENT_SECRET": "stored-db-secret"})
        row.save()
        payload = dict(OIDC_CONFIG, OIDC_RP_CLIENT_SECRET="")
        with patch("core.config_diagnostics.request_pinned") as mock_pinned:
            mock_pinned.return_value = _response(500)
            with self.assertLogs("core.config_diagnostics", level="WARNING") as logs:
                result = config_diagnostics.run_diagnostics(
                    config_store.CONFIG_OIDC, payload, tenant_slug="acme", probe_network=True
                )
        self.assertFalse(result.passed)
        joined = "\n".join(logs.output)
        self.assertNotIn("stored-db-secret", joined)
        self.assertNotIn("stored-db-secret", _all_messages(result))


class RecordTestResultTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Acme Corp", slug="acme")

    def test_refuses_unsaved_rows(self):
        row = TenantIntegrationConfig(tenant=self.tenant, config_type=config_store.CONFIG_OIDC)
        result = config_diagnostics.run_diagnostics(config_store.CONFIG_OIDC, OIDC_CONFIG, probe_network=False)
        with self.assertRaises(ValueError):
            config_diagnostics.record_test_result(row, result)

    def test_updates_last_tested_fields_on_saved_row(self):
        row = TenantIntegrationConfig.objects.create(
            tenant=self.tenant, config_type=config_store.CONFIG_OIDC, settings_data=dict(OIDC_CONFIG)
        )
        result = config_diagnostics.run_diagnostics(config_store.CONFIG_OIDC, OIDC_CONFIG, probe_network=False)
        config_diagnostics.record_test_result(row, result)
        row.refresh_from_db()
        self.assertIsNotNone(row.last_tested_at)
        self.assertEqual(row.last_test_status, "passed")
        self.assertLessEqual(len(row.last_test_message), 500)

    def test_failed_result_marks_row_failed(self):
        row = TenantIntegrationConfig.objects.create(
            tenant=self.tenant, config_type=config_store.CONFIG_OIDC, settings_data={}
        )
        result = config_diagnostics.run_diagnostics(config_store.CONFIG_OIDC, {}, probe_network=False)
        config_diagnostics.record_test_result(row, result)
        row.refresh_from_db()
        self.assertEqual(row.last_test_status, "failed")

    def test_dry_run_alone_never_updates_last_tested_fields(self):
        row = TenantIntegrationConfig.objects.create(
            tenant=self.tenant, config_type=config_store.CONFIG_OIDC, settings_data=dict(OIDC_CONFIG)
        )
        config_diagnostics.run_diagnostics(
            config_store.CONFIG_OIDC, OIDC_CONFIG, tenant_slug="acme", probe_network=False
        )
        row.refresh_from_db()
        self.assertIsNone(row.last_tested_at)
        self.assertEqual(row.last_test_status, "untested")


class SummaryTests(TestCase):
    def test_summary_is_compact_and_secret_free(self):
        result = config_diagnostics.run_diagnostics(config_store.CONFIG_OIDC, {}, probe_network=False)
        summary = result.summary()
        self.assertLessEqual(len(summary), 500)
        self.assertNotIn("test-secret", summary)

    def test_passed_ignores_warnings(self):
        result = config_diagnostics.run_diagnostics(
            config_store.CONFIG_REQUISITION_AUTO_APPROVAL, {}, probe_network=False
        )
        self.assertTrue(result.passed)
        self.assertTrue(any(check.status == config_diagnostics.STATUS_WARNING for check in result.checks))

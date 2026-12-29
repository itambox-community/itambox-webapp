"""Dry-run connection testers for per-tenant integration configs (#1258 WP2).

Implements the "Test Connection" diagnostics contract from the #1258 design:
each connector's configuration payload is validated in memory and probed with
bounded, secret-free network checks. Nothing here persists unverified state:

* :func:`run_diagnostics` never writes to the database. When a secret field is
  blank in the payload being tested (the Admin UI leaves secret inputs empty
  when editing an existing config), the stored secret is resolved in memory
  for the probe only and never returned or logged.
* :func:`record_test_result` is the single write path and updates
  ``last_tested_*`` exclusively on an explicitly tested, already-saved
  ``TenantIntegrationConfig`` row. Draft payloads are never persisted.

All failures are classified through :mod:`core.errors` ``IntegrationError``
subclasses whose messages are constant strings: raw exception text, response
bodies, tokens and bind passwords never reach the UI, the persisted
``last_test_message`` or the logs. Credential-handling helpers carry
``@sensitive_variables()`` so Django error reports redact their locals.

Network probes use strict connect/read timeouts, refuse redirects
(``allow_redirects=False``) and require HTTPS for remote endpoints outside
debug mode. Every outbound HTTP(S) probe routes through
:func:`core.http.request_pinned`: the target URL is validated against internal,
loopback, link-local and otherwise non-routable addresses (fail closed, incl.
unresolvable hosts) and the connection is pinned to the validated address, so a
tenant-admin-controlled payload cannot turn a dry-run into an SSRF probe.
``ValidationError`` from that guard is classified as an
``IntegrationConfigurationError`` with a constant cause type — blocked
addresses and DNS answers never reach the UI, persisted messages or logs.

The LDAP bind probe is the one non-HTTP probe whose target (host and port
from ``SERVER_URI``) is operator-supplied; python-ldap offers no pinnable
transport comparable to ``request_pinned``, so the UI gates that test action
to platform superusers instead of validating the target address — blocking
private ranges outright would break internal directory servers (#1319).
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from urllib.parse import quote, urlsplit
from xml.etree import ElementTree

from django.apps import apps
from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from requests import exceptions as requests_exceptions
from saml2.config import SPConfig

from core import config_store
from core.auth import ldap as ldap_auth
from core.auth.discovery import resolve_login_route
from core.auth.ldap import classify_ldap_error
from core.auth.providers import REQUIRED_OIDC_SETTINGS, get_login_providers, is_usable_tenant_oidc_config
from core.email_domains import PUBLIC_EMAIL_DOMAINS, normalize_domain
from core.errors import (
    IntegrationAuthenticationError,
    IntegrationConfigurationError,
    IntegrationContext,
    IntegrationContractError,
    IntegrationError,
    IntegrationNotFoundError,
    IntegrationRateLimitedError,
    IntegrationRequestError,
    IntegrationUnavailableError,
    IntegrationUnexpectedError,
)
from core.http import request_pinned

logger = logging.getLogger(__name__)

# Strict connect/read timeouts for every outbound probe (design: 5-10 s).
HTTP_TIMEOUT = (5, 10)
LDAP_NETWORK_TIMEOUT = 10

STATUS_PASSED = "passed"
STATUS_FAILED = "failed"
STATUS_WARNING = "warning"
STATUS_SKIPPED = "skipped"

#: Install-wide auto-approval keys and their value contract.
AUTO_APPROVAL_KEYS = frozenset({"accessory", "consumable"})

#: Login discovery methods; ``""`` means "any usable SSO provider".
LOGIN_DISCOVERY_METHODS = frozenset({"", "oidc", "saml"})

_GRAPH_PROBE_URL = "https://graph.microsoft.com/v1.0/deviceManagement/managedDevices?$top=1&$select=id"


@dataclass(frozen=True)
class DiagnosticCheck:
    """One named check outcome; ``message`` is always secret-free."""

    name: str
    status: str
    message: str


@dataclass(frozen=True)
class DiagnosticResult:
    """The outcome of one dry-run test across all of a connector's checks."""

    config_type: str
    checks: tuple[DiagnosticCheck, ...]

    @property
    def passed(self) -> bool:
        """True when no check failed; warnings do not fail a test."""
        return all(check.status != STATUS_FAILED for check in self.checks)

    def summary(self, *, limit: int = 500) -> str:
        """A compact secret-free summary safe for ``last_test_message``."""
        total = len(self.checks)
        passed = sum(1 for check in self.checks if check.status == STATUS_PASSED)
        parts = [f"{passed}/{total} checks passed"]
        for check in self.checks:
            if check.status == STATUS_FAILED:
                parts.append(f"{check.name}: {check.message}")
        warnings = sum(1 for check in self.checks if check.status == STATUS_WARNING)
        if warnings:
            parts.append(f"{warnings} warning(s)")
        return "; ".join(parts)[:limit]


def _context(provider, operation, *, tenant_id=None, actor_id=None, request_id=None):
    return IntegrationContext(
        provider=provider,
        operation=operation,
        tenant_id=tenant_id,
        actor_id=actor_id,
        request_id=str(request_id) if request_id else None,
    )


def _failed_check(name, error):
    """Log a classified failure with allowlisted fields only and map it to a check."""
    log_extra = error.log_extra(cause_type=error.cause_type)
    logger.warning("Integration diagnostic check %s failed", name, extra=log_extra)
    return DiagnosticCheck(name, STATUS_FAILED, error.display_message())


def _raise_for_status(response, *, context):
    """Classify an HTTP error status without exposing body, headers or URL."""
    status_code = response.status_code
    if status_code < 400:
        if 300 <= status_code < 400:
            # Redirects are never followed (allow_redirects=False); a provider
            # answering a probe with a redirect is a contract violation.
            raise IntegrationContractError(context=context, status_code=status_code, cause_type="redirect")
        return
    if status_code in (401, 403):
        raise IntegrationAuthenticationError(context=context, status_code=status_code)
    if status_code == 429:
        raise IntegrationRateLimitedError(context=context, status_code=status_code)
    if status_code == 404:
        raise IntegrationNotFoundError(context=context, status_code=status_code)
    if status_code >= 500:
        raise IntegrationUnavailableError(context=context, status_code=status_code)
    raise IntegrationRequestError(context=context, status_code=status_code)


def _check_remote_url(url, *, context):
    """Enforce HTTPS outside debug mode; return a dev-mode warning or ``None``."""
    try:
        scheme = urlsplit(url).scheme.lower()
    except ValueError:
        scheme = ""
    if scheme == "https":
        return None
    if settings.DEBUG:
        return "Remote endpoint uses a plaintext scheme; HTTPS is required outside debug mode."
    raise IntegrationConfigurationError(context=context, cause_type="insecure_transport")


@sensitive_variables("headers")
def _http_get(url, *, context, operation, headers=None):
    """GET via the pinned SSRF-guarded transport; classify failures safely."""
    context = IntegrationContext(
        provider=context.provider,
        operation=operation,
        tenant_id=context.tenant_id,
        actor_id=context.actor_id,
        request_id=context.request_id,
    )
    try:
        response = request_pinned("GET", url, headers=headers, timeout=HTTP_TIMEOUT)
    except ValidationError:
        # validate_external_url refuses internal/loopback/link-local targets and
        # unresolvable hosts (fail closed). The refusal reason names internal
        # addresses or DNS answers, so it is reduced to a constant cause type:
        # neither the UI, persisted messages nor logs may see it.
        raise IntegrationConfigurationError(context=context, cause_type="blocked_url") from None
    except (
        requests_exceptions.SSLError,
        requests_exceptions.InvalidURL,
        requests_exceptions.MissingSchema,
        requests_exceptions.InvalidSchema,
        requests_exceptions.TooManyRedirects,
    ) as exc:
        raise IntegrationConfigurationError(context=context, cause_type=type(exc).__name__) from None
    except requests_exceptions.RequestException as exc:
        raise IntegrationUnavailableError(context=context, cause_type=type(exc).__name__) from None
    _raise_for_status(response, context=context)
    return response


def _http_json(url, *, context, operation, headers=None):
    """GET JSON with the same guards; classify unparseable bodies as contract errors."""
    response = _http_get(url, context=context, operation=operation, headers=headers)
    try:
        data = response.json()
    except (TypeError, ValueError) as exc:
        raise IntegrationContractError(
            context=context, status_code=response.status_code, cause_type=type(exc).__name__
        ) from None
    if not isinstance(data, dict):
        raise IntegrationContractError(context=context, status_code=response.status_code, cause_type="json_type")
    return data


# --- Payload helpers ---------------------------------------------------------


def _payload_setting(payload, name):
    """Case-tolerant config lookup mirroring the runtime consumers."""
    if not isinstance(payload, dict):
        return None
    for candidate in (name, name.lower()):
        if candidate in payload:
            return payload[candidate]
    return None


@sensitive_variables()
def _merge_stored_secrets(config_type, tenant_slug, payload):
    """Return a probe copy of ``payload`` with blank secret fields resolved in memory.

    The Admin UI submits secret inputs blank when editing an existing config;
    the stored secret (database row or environment entry) is decrypted into
    this copy only. The copy never leaves the diagnostics module: results and
    messages are built from constant strings, never from payload values.
    """
    merged = dict(payload) if isinstance(payload, dict) else {}
    secret_keys = config_store.SECRET_KEYS_BY_CONFIG_TYPE.get(config_type, frozenset())
    if not secret_keys or not tenant_slug:
        return merged
    if config_type in config_store.GLOBAL_CONFIG_TYPES:
        resolved = config_store.resolve_global(config_type)
    else:
        resolved = config_store.resolve(tenant_slug, config_type)
    if not resolved.configured or not isinstance(resolved.data, dict):
        return merged
    for key in secret_keys:
        candidates = tuple(dict.fromkeys((key, key.lower(), key.upper())))
        if any(candidate in merged and merged[candidate] not in (None, "") for candidate in candidates):
            continue
        stored_key = next((candidate for candidate in candidates if candidate in resolved.data), None)
        if stored_key is None:
            continue
        stored = resolved.data[stored_key]
        if stored in (None, ""):
            continue
        # Runtime consumers read the resolved mapping directly, so preserve its
        # key case (Intune uses lowercase, OIDC/LDAP uppercase) and remove blank
        # aliases that could otherwise shadow the resolved value.
        for candidate in candidates:
            merged.pop(candidate, None)
        merged[stored_key] = stored
    return merged


# --- OIDC --------------------------------------------------------------------


def _test_oidc(payload, *, context_factory, probe_network):
    checks = []
    if not isinstance(payload, dict):
        return [DiagnosticCheck("oidc.payload", STATUS_FAILED, "Configuration payload must be an object.")]

    missing = [name for name in REQUIRED_OIDC_SETTINGS if not _payload_setting(payload, name)]
    if missing:
        checks.append(
            DiagnosticCheck(
                "oidc.required_settings",
                STATUS_FAILED,
                f"Missing required setting(s): {', '.join(missing)}.",
            )
        )
    else:
        checks.append(DiagnosticCheck("oidc.required_settings", STATUS_PASSED, "All required settings are present."))

    if not is_usable_tenant_oidc_config(payload):
        checks.append(
            DiagnosticCheck(
                "oidc.usable",
                STATUS_FAILED,
                "The configuration is disabled or incomplete for tenant-bound login.",
            )
        )
    else:
        checks.append(DiagnosticCheck("oidc.usable", STATUS_PASSED, "Configuration is usable for tenant-bound login."))

    algorithm = _payload_setting(payload, "OIDC_RP_SIGN_ALGO") or "RS256"
    if str(algorithm).upper().startswith(("RS", "ES")):
        if _payload_setting(payload, "OIDC_RP_IDP_SIGN_KEY") or _payload_setting(payload, "OIDC_OP_JWKS_ENDPOINT"):
            checks.append(
                DiagnosticCheck("oidc.signing", STATUS_PASSED, "Signing algorithm has a key or JWKS endpoint.")
            )
        else:
            checks.append(
                DiagnosticCheck(
                    "oidc.signing",
                    STATUS_FAILED,
                    f"Signing algorithm {algorithm} requires OIDC_RP_IDP_SIGN_KEY or OIDC_OP_JWKS_ENDPOINT.",
                )
            )
    else:
        checks.append(DiagnosticCheck("oidc.signing", STATUS_PASSED, "Symmetric signing uses the client secret."))

    issuer = _payload_setting(payload, "OIDC_OP_ISSUER")
    checks.extend(_oidc_well_known_probe(issuer, context_factory=context_factory, probe_network=probe_network))
    jwks_endpoint = _payload_setting(payload, "OIDC_OP_JWKS_ENDPOINT")
    checks.extend(_oidc_jwks_probe(jwks_endpoint, context_factory=context_factory, probe_network=probe_network))
    return checks


def _oidc_well_known_probe(issuer, *, context_factory, probe_network):
    name = "oidc.well_known"
    if not issuer or not isinstance(issuer, str):
        return [DiagnosticCheck(name, STATUS_SKIPPED, "No issuer configured; discovery probe not applicable.")]
    if not probe_network:
        return [DiagnosticCheck(name, STATUS_SKIPPED, "Network probe disabled.")]
    url = issuer.rstrip("/") + "/.well-known/openid-configuration"
    context = context_factory("diagnostics.well_known")
    try:
        warning = _check_remote_url(url, context=context)
        data = _http_json(url, context=context, operation="diagnostics.well_known")
        fetched = data.get("issuer")
        if not isinstance(fetched, str) or fetched.rstrip("/") != issuer.rstrip("/"):
            raise IntegrationContractError(context=context, cause_type="issuer_mismatch")
    except IntegrationError as error:
        return [_failed_check(name, error)]
    checks = [DiagnosticCheck(name, STATUS_PASSED, "Discovery document reachable; issuer matches.")]
    if warning:
        checks.append(DiagnosticCheck(name + ".transport", STATUS_WARNING, warning))
    return checks


def _oidc_jwks_probe(jwks_endpoint, *, context_factory, probe_network):
    name = "oidc.jwks"
    if not jwks_endpoint or not isinstance(jwks_endpoint, str):
        return [DiagnosticCheck(name, STATUS_SKIPPED, "No JWKS endpoint configured; probe not applicable.")]
    if not probe_network:
        return [DiagnosticCheck(name, STATUS_SKIPPED, "Network probe disabled.")]
    context = context_factory("diagnostics.jwks")
    try:
        warning = _check_remote_url(jwks_endpoint, context=context)
        data = _http_json(jwks_endpoint, context=context, operation="diagnostics.jwks")
        keys = data.get("keys")
        if not isinstance(keys, list) or not keys:
            raise IntegrationContractError(context=context, cause_type="empty_jwks")
    except IntegrationError as error:
        return [_failed_check(name, error)]
    checks = [DiagnosticCheck(name, STATUS_PASSED, "JWKS endpoint reachable; key set is non-empty.")]
    if warning:
        checks.append(DiagnosticCheck(name + ".transport", STATUS_WARNING, warning))
    return checks


# --- SAML --------------------------------------------------------------------


def _metadata_sources(payload):
    """Split the metadata declaration into inline XML, remote URLs and local paths."""
    metadata = payload.get("metadata") if isinstance(payload, dict) else None
    if not isinstance(metadata, dict):
        return [], [], []
    inline = metadata.get("inline")
    if isinstance(inline, str):
        inline = [inline]
    inline = [item for item in inline if isinstance(item, str)] if isinstance(inline, (list, tuple)) else []
    remote = metadata.get("remote")
    if isinstance(remote, dict):
        remote = [remote]
    urls = []
    if isinstance(remote, (list, tuple)):
        urls = [item["url"] for item in remote if isinstance(item, dict) and isinstance(item.get("url"), str)]
    local = metadata.get("local")
    if isinstance(local, str):
        local = [local]
    local = [item for item in local if isinstance(item, str)] if isinstance(local, (list, tuple)) else []
    return inline, urls, local


def _parse_idp_metadata(xml_text):
    """Return ``(sso_endpoint_count, signing_cert_count)`` for one metadata document."""
    root = ElementTree.fromstring(xml_text)
    has_idp = False
    sso_endpoints = 0
    signing_certs = 0
    for element in root.iter():
        tag = element.tag.rsplit("}", 1)[-1]
        if tag == "IDPSSODescriptor":
            has_idp = True
        elif tag == "SingleSignOnService":
            sso_endpoints += 1
        elif tag == "KeyDescriptor" and element.get("use") in (None, "signing"):
            for child in element.iter():
                if child.tag.rsplit("}", 1)[-1] == "X509Certificate" and (child.text or "").strip():
                    signing_certs += 1
                    break
    if not has_idp:
        raise ValueError("no IDPSSODescriptor")
    return sso_endpoints, signing_certs


def _saml_metadata_checks(documents, *, origin):
    """Verify SSO endpoint and signing certificate presence across documents."""
    name = f"saml.metadata_{origin}"
    if not documents:
        return [DiagnosticCheck(name, STATUS_SKIPPED, f"No {origin} metadata configured.")]
    sso_total = 0
    cert_total = 0
    for xml_text in documents:
        try:
            sso_endpoints, signing_certs = _parse_idp_metadata(xml_text)
        except (ElementTree.ParseError, TypeError, ValueError):
            return [
                DiagnosticCheck(
                    name,
                    STATUS_FAILED,
                    f"{origin.capitalize()} metadata is not parseable IdP metadata (no IDPSSODescriptor).",
                )
            ]
        sso_total += sso_endpoints
        cert_total += signing_certs
    checks = []
    if sso_total:
        checks.append(DiagnosticCheck(name + ".sso_endpoint", STATUS_PASSED, "SingleSignOnService endpoint present."))
    else:
        checks.append(
            DiagnosticCheck(name + ".sso_endpoint", STATUS_FAILED, "No SingleSignOnService endpoint in metadata.")
        )
    if cert_total:
        checks.append(DiagnosticCheck(name + ".signing_cert", STATUS_PASSED, "Signing certificate present."))
    else:
        checks.append(DiagnosticCheck(name + ".signing_cert", STATUS_FAILED, "No signing certificate in IdP metadata."))
    return checks


def _saml_entity_check(payload):
    entityid = payload.get("entityid")
    base_url = payload.get("base_url")
    if not (isinstance(entityid, str) and entityid.strip()) and not (isinstance(base_url, str) and base_url.strip()):
        return [DiagnosticCheck("saml.entity", STATUS_FAILED, "Either entityid or base_url is required.")]
    return [DiagnosticCheck("saml.entity", STATUS_PASSED, "SP entity identity is configured.")]


def _saml_remote_fetch(remote_urls, *, context_factory, probe_network):
    """Fetch remote IdP metadata under our own guards; return ``(checks, documents)``."""
    name = "saml.metadata_remote"
    if not probe_network:
        return [DiagnosticCheck(name, STATUS_SKIPPED, "Network probe disabled.")], []
    checks = []
    documents = []
    context = context_factory("diagnostics.metadata")
    for url in remote_urls:
        try:
            warning = _check_remote_url(url, context=context)
            response = _http_get(url, context=context, operation="diagnostics.metadata")
            xml_text = response.text
            if not isinstance(xml_text, str) or not xml_text.strip():
                raise IntegrationContractError(context=context, cause_type="empty_metadata")
            documents.append(xml_text)
            if warning:
                checks.append(DiagnosticCheck(name + ".transport", STATUS_WARNING, warning))
        except IntegrationError as error:
            checks.append(_failed_check(name, error))
            return checks, documents
    checks.append(DiagnosticCheck(name, STATUS_PASSED, "Remote metadata fetched successfully."))
    return checks, documents


def _saml_signature_flag_checks(payload):
    checks = []
    for flag in ("want_assertions_signed", "want_response_signed"):
        if payload.get(flag) is False:
            checks.append(
                DiagnosticCheck(
                    f"saml.{flag}",
                    STATUS_WARNING,
                    f"{flag} is disabled; unsigned assertions or responses are accepted.",
                )
            )
        else:
            checks.append(DiagnosticCheck(f"saml.{flag}", STATUS_PASSED, f"{flag} stays enabled."))
    return checks


def _test_saml(payload, *, context_factory, probe_network, tenant_slug):
    if not isinstance(payload, dict):
        return [DiagnosticCheck("saml.payload", STATUS_FAILED, "Configuration payload must be an object.")]

    checks = _saml_entity_check(payload)

    inline, remote_urls, local = _metadata_sources(payload)
    if not (inline or remote_urls or local):
        checks.append(
            DiagnosticCheck(
                "saml.metadata_present", STATUS_FAILED, "No IdP metadata (inline, remote or local) configured."
            )
        )
    else:
        checks.append(DiagnosticCheck("saml.metadata_present", STATUS_PASSED, "IdP metadata is configured."))

    checks.extend(_saml_metadata_checks(inline, origin="inline"))

    fetched_remote = []
    if remote_urls:
        remote_checks, fetched_remote = _saml_remote_fetch(
            remote_urls, context_factory=context_factory, probe_network=probe_network
        )
        checks.extend(remote_checks)
        checks.extend(_saml_metadata_checks(fetched_remote, origin="remote"))
    if local:
        # Local files are never read during a dry-run: handing tenant-influenced
        # paths to pysaml2 would turn the probe into a server file-read oracle.
        # Environment-managed entries load them at runtime instead.
        checks.append(
            DiagnosticCheck(
                "saml.metadata_local",
                STATUS_SKIPPED,
                "Local metadata files are not read during the dry-run.",
            )
        )

    checks.extend(_saml_sp_config_check(payload, inline, fetched_remote, tenant_slug=tenant_slug))
    checks.extend(_saml_signature_flag_checks(payload))
    return checks


def _saml_sp_config_check(payload, inline, fetched_remote, *, tenant_slug):
    """Compile the pysaml2 SPConfig exactly as the runtime loader builds it.

    Only inline XML (including remote documents fetched through the pinned
    transport above) is handed to pysaml2: ``local`` paths are never passed, so
    the compile cannot read server files, and pysaml2 never fetches ``remote``
    URLs itself during the dry-run.
    """
    name = "saml.sp_config"
    if shutil.which("xmlsec1") is None:
        # pysaml2 initialises its xmlsec backend at load time; without the
        # binary no SAML flow works in this environment either, so a compile
        # failure here would say nothing about the configuration under test.
        return [
            DiagnosticCheck(
                name,
                STATUS_SKIPPED,
                "xmlsec1 binary is unavailable in this environment; SP config compile not verified.",
            )
        ]
    base_url = payload.get("base_url") or f"https://{tenant_slug or 'itambox'}.local"
    metadata = {}
    if inline or fetched_remote:
        metadata["inline"] = [*inline, *fetched_remote]
    sp_config = {
        "entityid": payload.get("entityid") or f"{base_url}/saml2/metadata/",
        "service": {
            "sp": {
                "name": "ITAMbox SP",
                "endpoints": {
                    "assertion_consumer_service": [
                        (f"{base_url}/saml2/acs/", "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST")
                    ],
                    "single_logout_service": [
                        (f"{base_url}/saml2/ls/", "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect")
                    ],
                },
                "allow_unsolicited": payload.get("allow_unsolicited", False),
                "authn_requests_signed": payload.get("authn_requests_signed", False),
                "logout_requests_signed": payload.get("logout_requests_signed", False),
                "want_assertions_signed": payload.get("want_assertions_signed", True),
                "want_response_signed": payload.get("want_response_signed", True),
            }
        },
        "metadata": metadata,
        "debug": settings.DEBUG,
    }
    try:
        config = SPConfig()
        config.load(sp_config)
    # broad except: boundary-isolation: pysaml2 raises provider-specific config errors
    except Exception as exc:
        error = IntegrationConfigurationError(
            context=_context("saml", "diagnostics.sp_config"), cause_type=type(exc).__name__
        )
        return [_failed_check(name, error)]
    return [DiagnosticCheck(name, STATUS_PASSED, "SP configuration compiles.")]


# --- LDAP --------------------------------------------------------------------


def _user_search_parts(payload):
    """Return ``(base_dn, scope_name, filterstr)`` from USER_SEARCH or the flat keys."""
    user_search = _payload_setting(payload, "USER_SEARCH")
    if isinstance(user_search, dict):
        base_dn = user_search.get("base_dn") or user_search.get("base") or ""
        filterstr = user_search.get("filter") or "(uid=%(user)s)"
        scope = user_search.get("scope") or "SUBTREE"
        return base_dn, str(scope).upper(), filterstr
    if isinstance(user_search, (list, tuple)) and user_search:
        base_dn = user_search[0]
        filterstr = user_search[2] if len(user_search) > 2 else "(uid=%(user)s)"
        return base_dn, "SUBTREE", filterstr
    base_dn = _payload_setting(payload, "USER_SEARCH_BASE")
    if isinstance(base_dn, str) and base_dn.strip():
        filterstr = _payload_setting(payload, "USER_SEARCH_FILTER") or "(objectClass=*)"
        return base_dn, "SUBTREE", filterstr
    return "", "SUBTREE", "(objectClass=*)"


def _ldap_server_uri_check(payload):
    """Validate SERVER_URI; return ``(checks, server_uri, scheme, start_tls)``."""
    server_uri = _payload_setting(payload, "SERVER_URI")
    if not isinstance(server_uri, str) or not server_uri.strip():
        return [DiagnosticCheck("ldap.server_uri", STATUS_FAILED, "SERVER_URI is required.")], None, "", False
    try:
        scheme = urlsplit(server_uri).scheme.lower()
    except ValueError:
        scheme = ""
    start_tls = bool(_payload_setting(payload, "START_TLS"))
    if scheme not in ("ldap", "ldaps"):
        return (
            [DiagnosticCheck("ldap.server_uri", STATUS_FAILED, "SERVER_URI must use the ldap:// or ldaps:// scheme.")],
            None,
            scheme,
            start_tls,
        )
    if scheme == "ldap" and not start_tls:
        return (
            [
                DiagnosticCheck(
                    "ldap.server_uri",
                    STATUS_WARNING,
                    "Plaintext ldap:// without START_TLS; bind credentials travel unencrypted.",
                )
            ],
            server_uri,
            scheme,
            start_tls,
        )
    return (
        [DiagnosticCheck("ldap.server_uri", STATUS_PASSED, "SERVER_URI scheme is acceptable.")],
        server_uri,
        scheme,
        start_tls,
    )


@sensitive_variables()
def _ldap_bind_probe(server_uri, scheme, start_tls, payload, *, context):
    """Open one connection and bind; return ``(check, connection)``."""
    bind_dn = _payload_setting(payload, "BIND_DN")
    bind_password = _payload_setting(payload, "BIND_PASSWORD")
    try:
        connection = ldap_auth.ldap.initialize(server_uri)
        connection.set_option(ldap_auth.ldap.OPT_NETWORK_TIMEOUT, LDAP_NETWORK_TIMEOUT)
        if start_tls and scheme == "ldap":
            connection.start_tls_s()
        if isinstance(bind_dn, str) and bind_dn.strip():
            connection.simple_bind_s(bind_dn, bind_password if isinstance(bind_password, str) else "")
        else:
            connection.simple_bind_s()
    # broad except: boundary-isolation: python-ldap raises provider-specific error types
    except Exception as exc:
        return _failed_check("ldap.bind", classify_ldap_error(exc, context=context)), None
    return DiagnosticCheck("ldap.bind", STATUS_PASSED, "Bind succeeded."), connection


def _ldap_search_probe(connection, payload, *, context):
    """Run the sizelimit=1 search probe; no user attributes or PII are returned."""
    base_dn, scope_name, filterstr = _user_search_parts(payload)
    if not base_dn:
        return DiagnosticCheck(
            "ldap.search_probe", STATUS_SKIPPED, "No user search base configured; probe not applicable."
        )
    scope = {
        "BASE": ldap_auth.ldap.SCOPE_BASE,
        "ONELEVEL": ldap_auth.ldap.SCOPE_ONELEVEL,
    }.get(scope_name, ldap_auth.ldap.SCOPE_SUBTREE)
    try:
        # sizelimit=1 with an empty attribute list: the probe proves the search
        # base is readable without returning any user attributes or PII.
        connection.search_ext_s(base_dn, scope, filterstr, attrlist=[], sizelimit=1)
        connection.unbind_s()
    # broad except: boundary-isolation: python-ldap raises provider-specific error types
    except Exception as exc:
        return _failed_check("ldap.search_probe", classify_ldap_error(exc, context=context))
    return DiagnosticCheck(
        "ldap.search_probe", STATUS_PASSED, "User search base is readable (sizelimit=1, no attributes)."
    )


@sensitive_variables()
def _test_ldap(payload, *, context_factory, probe_network):
    if not isinstance(payload, dict):
        return [DiagnosticCheck("ldap.payload", STATUS_FAILED, "Configuration payload must be an object.")]

    if not ldap_auth.django_auth_ldap_installed:
        return [
            DiagnosticCheck(
                "ldap.dependency",
                STATUS_FAILED,
                "django-auth-ldap is unavailable in this environment; LDAP cannot be tested here.",
            )
        ]
    checks = [DiagnosticCheck("ldap.dependency", STATUS_PASSED, "django-auth-ldap is available.")]

    uri_checks, server_uri, scheme, start_tls = _ldap_server_uri_check(payload)
    checks.extend(uri_checks)
    if server_uri is None:
        return checks

    if not probe_network:
        checks.append(DiagnosticCheck("ldap.bind", STATUS_SKIPPED, "Network probe disabled."))
        checks.append(DiagnosticCheck("ldap.search_probe", STATUS_SKIPPED, "Network probe disabled."))
        return checks

    context = context_factory("diagnostics.bind")
    bind_check, connection = _ldap_bind_probe(server_uri, scheme, start_tls, payload, context=context)
    checks.append(bind_check)
    if connection is None:
        checks.append(DiagnosticCheck("ldap.search_probe", STATUS_SKIPPED, "Bind failed; search probe not run."))
        return checks
    checks.append(_ldap_search_probe(connection, payload, context=context))
    return checks


# --- Intune ------------------------------------------------------------------


@sensitive_variables()
def _fetch_intune_token(azure_tenant_id, client_id, client_secret, *, context):
    """Fetch an OAuth2 token without touching the shared ``_TOKEN_CACHE``.

    Unverified credentials must never populate the cache the sync task reads,
    so the probe performs its own token request instead of reusing
    ``core.integrations.intune._get_token``.
    """
    url = f"https://login.microsoftonline.com/{quote(azure_tenant_id, safe='')}/oauth2/v2.0/token"
    try:
        response = request_pinned(
            "POST",
            url,
            data={
                "grant_type": "client_credentials",
                "client_id": client_id,
                "client_secret": client_secret,
                "scope": "https://graph.microsoft.com/.default",
            },
            timeout=HTTP_TIMEOUT,
        )
    except ValidationError:
        # Same fail-closed classification as _http_get: the guard's reason
        # (internal addresses, DNS answers) never leaves this module.
        raise IntegrationConfigurationError(context=context, cause_type="blocked_url") from None
    except (
        requests_exceptions.SSLError,
        requests_exceptions.InvalidURL,
        requests_exceptions.MissingSchema,
        requests_exceptions.InvalidSchema,
        requests_exceptions.TooManyRedirects,
    ) as exc:
        raise IntegrationConfigurationError(context=context, cause_type=type(exc).__name__) from None
    except requests_exceptions.RequestException as exc:
        raise IntegrationUnavailableError(context=context, cause_type=type(exc).__name__) from None
    _raise_for_status(response, context=context)
    try:
        data = response.json()
    except (TypeError, ValueError) as exc:
        raise IntegrationContractError(
            context=context, status_code=response.status_code, cause_type=type(exc).__name__
        ) from None
    token = data.get("access_token") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token:
        raise IntegrationContractError(context=context, status_code=response.status_code, cause_type="missing_token")
    return token


@sensitive_variables("token")
def _probe_intune_graph(token, *, context):
    """Confirm DeviceManagementManagedDevices.Read.All consent with a $top=1 probe."""
    response = _http_get(
        _GRAPH_PROBE_URL,
        context=context,
        operation="diagnostics.graph_probe",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    return response


def _test_intune(payload, *, context_factory, probe_network):
    checks = []
    if not isinstance(payload, dict):
        return [DiagnosticCheck("intune.payload", STATUS_FAILED, "Configuration payload must be an object.")]

    required = ("azure_tenant_id", "client_id", "client_secret")
    missing = [name for name in required if not _payload_setting(payload, name)]
    if missing:
        checks.append(
            DiagnosticCheck(
                "intune.required_fields",
                STATUS_FAILED,
                f"Missing required setting(s): {', '.join(missing)}.",
            )
        )
        return checks
    checks.append(DiagnosticCheck("intune.required_fields", STATUS_PASSED, "All required settings are present."))

    default_status = _payload_setting(payload, "default_status") or "deployable"
    checks.append(_intune_status_check(default_status))

    if not probe_network:
        checks.append(DiagnosticCheck("intune.token", STATUS_SKIPPED, "Network probe disabled."))
        checks.append(DiagnosticCheck("intune.graph_probe", STATUS_SKIPPED, "Network probe disabled."))
        return checks

    context = context_factory("diagnostics.token")
    try:
        token = _fetch_intune_token(
            _payload_setting(payload, "azure_tenant_id"),
            _payload_setting(payload, "client_id"),
            _payload_setting(payload, "client_secret"),
            context=context,
        )
    except IntegrationError as error:
        checks.append(_failed_check("intune.token", error))
        checks.append(DiagnosticCheck("intune.graph_probe", STATUS_SKIPPED, "Token acquisition failed; probe not run."))
        return checks
    checks.append(
        DiagnosticCheck("intune.token", STATUS_PASSED, "OAuth2 token acquired (cache bypassed for this probe).")
    )

    try:
        _probe_intune_graph(token, context=context_factory("diagnostics.graph_probe"))
    except IntegrationError as error:
        checks.append(_failed_check("intune.graph_probe", error))
        return checks
    checks.append(
        DiagnosticCheck(
            "intune.graph_probe",
            STATUS_PASSED,
            "Graph probe succeeded; DeviceManagementManagedDevices.Read.All consent confirmed.",
        )
    )
    return checks


def _intune_status_check(default_status):
    name = "intune.default_status"
    if not isinstance(default_status, str) or not default_status.strip():
        return DiagnosticCheck(name, STATUS_FAILED, "default_status must be a non-empty StatusLabel slug.")
    try:
        status_label_model = apps.get_model("assets", "StatusLabel")
    except LookupError:
        return DiagnosticCheck(name, STATUS_SKIPPED, "StatusLabel catalogue is unavailable; slug not verified.")
    exists = status_label_model.objects.filter(slug=default_status).exists()
    if not exists:
        return DiagnosticCheck(name, STATUS_FAILED, f"No active StatusLabel with slug {default_status!r} exists.")
    return DiagnosticCheck(name, STATUS_PASSED, f"StatusLabel slug {default_status!r} exists.")


# --- Login discovery ---------------------------------------------------------


def _test_login_discovery(payload, *, context_factory, probe_network, tenant_slug):
    checks = []
    if not isinstance(payload, dict):
        return [DiagnosticCheck("login_discovery.payload", STATUS_FAILED, "Configuration payload must be an object.")]
    if not tenant_slug:
        return [
            DiagnosticCheck(
                "login_discovery.payload", STATUS_FAILED, "A tenant slug is required to test login discovery."
            )
        ]

    method = payload.get("method") or ""
    method = str(method).strip().lower()
    if method not in LOGIN_DISCOVERY_METHODS:
        checks.append(
            DiagnosticCheck(
                "login_discovery.method",
                STATUS_FAILED,
                'method must be one of "", "oidc" or "saml".',
            )
        )
    else:
        checks.append(DiagnosticCheck("login_discovery.method", STATUS_PASSED, "Discovery method is valid."))

    domains = payload.get("domains")
    if not isinstance(domains, (list, tuple)) or not domains:
        checks.append(DiagnosticCheck("login_discovery.domains", STATUS_FAILED, "At least one domain must be claimed."))
        return checks

    normalized_domains = []
    for domain in domains:
        try:
            normalized = normalize_domain(domain)
        except ValueError:
            checks.append(
                DiagnosticCheck("login_discovery.domains", STATUS_FAILED, f"Invalid domain name: {domain!r}.")
            )
            continue
        if normalized in PUBLIC_EMAIL_DOMAINS:
            checks.append(
                DiagnosticCheck(
                    "login_discovery.domains",
                    STATUS_FAILED,
                    f"Public email provider domain {normalized!r} cannot be claimed.",
                )
            )
            continue
        normalized_domains.append(normalized)
    if normalized_domains:
        checks.append(DiagnosticCheck("login_discovery.domains", STATUS_PASSED, "All domains are valid and claimable."))

    checks.extend(_login_discovery_collision_checks(normalized_domains, tenant_slug=tenant_slug))
    checks.extend(_login_discovery_provider_check(payload, method, tenant_slug=tenant_slug))
    checks.extend(
        _login_discovery_route_checks(normalized_domains, tenant_slug=tenant_slug, probe_network=probe_network)
    )
    return checks


def _env_domain_owner(domain, env_mapping):
    """The env slug claiming ``domain``, or ``None``."""
    for slug, entry in env_mapping.items():
        entry_domains = entry.get("domains") if isinstance(entry, dict) else None
        if not isinstance(entry_domains, (list, tuple)):
            continue
        for candidate in entry_domains:
            try:
                if normalize_domain(candidate) == domain:
                    return slug
            except ValueError:
                continue
    return None


def _login_discovery_collision_checks(domains, *, tenant_slug):
    """Detect domain claims colliding with the environment or other tenants."""
    checks = []
    env_mapping = config_store.env_mapping(config_store.CONFIG_LOGIN_DISCOVERY)
    login_domain_model = apps.get_model("core", "TenantLoginDomain")
    for domain in domains:
        env_owner = _env_domain_owner(domain, env_mapping)
        if env_owner and env_owner != tenant_slug:
            checks.append(
                DiagnosticCheck(
                    "login_discovery.env_collision",
                    STATUS_FAILED,
                    f"Domain {domain!r} is already claimed by the environment for another tenant.",
                )
            )
        elif env_owner == tenant_slug:
            checks.append(
                DiagnosticCheck(
                    "login_discovery.env_collision",
                    STATUS_WARNING,
                    f"Domain {domain!r} is pinned by the environment for this tenant; the database entry is shadowed.",
                )
            )
        # Cross-tenant read by design: login domains are globally unique, so a
        # collision check must see every tenant's active claims.
        conflict = (
            login_domain_model.objects.filter(
                domain=domain,
                deleted_at__isnull=True,
                tenant__deleted_at__isnull=True,
            )
            .exclude(tenant__slug=tenant_slug)
            .select_related("tenant")
            .first()
        )
        if conflict is not None:
            checks.append(
                DiagnosticCheck(
                    "login_discovery.db_collision",
                    STATUS_FAILED,
                    f"Domain {domain!r} is already claimed by another tenant.",
                )
            )
    if not any(check.status == STATUS_FAILED for check in checks):
        checks.append(DiagnosticCheck("login_discovery.collisions", STATUS_PASSED, "No domain collisions detected."))
    return checks


def _login_discovery_provider_check(payload, method, *, tenant_slug):
    """Verify the tenant owns a usable OIDC/SAML provider matching ``method``."""
    name = "login_discovery.provider_match"
    actions = get_login_providers("", tenant_slug=tenant_slug)
    protocols = {
        str(action.get("protocol", "")).lower()
        for action in actions
        if action.get("tenant_bound") and action.get("url")
    }
    if method and method not in protocols:
        return [
            DiagnosticCheck(
                name,
                STATUS_FAILED,
                f"No usable {method.upper()} provider is configured for this tenant.",
            )
        ]
    if not method and not protocols:
        return [DiagnosticCheck(name, STATUS_FAILED, "No usable OIDC or SAML provider is configured for this tenant.")]
    return [DiagnosticCheck(name, STATUS_PASSED, "A usable provider matches the discovery method.")]


def _login_discovery_route_checks(domains, *, tenant_slug, probe_network):
    """Simulate ``resolve_login_route`` for domains that are already persisted."""
    checks = []
    login_domain_model = apps.get_model("core", "TenantLoginDomain")
    env_mapping = config_store.env_mapping(config_store.CONFIG_LOGIN_DISCOVERY)
    own_entry = env_mapping.get(tenant_slug)
    own_env_domains = set()
    if isinstance(own_entry, dict):
        for candidate in own_entry.get("domains") or ():
            try:
                own_env_domains.add(normalize_domain(candidate))
            except ValueError:
                continue
    for domain in domains:
        name = f"login_discovery.route[{domain}]"
        persisted = (
            domain in own_env_domains
            or login_domain_model.objects.filter(
                domain=domain,
                deleted_at__isnull=True,
                tenant__slug=tenant_slug,
                tenant__deleted_at__isnull=True,
            ).exists()
        )
        if not persisted:
            checks.append(
                DiagnosticCheck(
                    name, STATUS_SKIPPED, "Domain is not yet persisted; route simulation runs after saving."
                )
            )
            continue
        route = resolve_login_route(f"probe@{domain}")
        if route.mode == "password":
            checks.append(
                DiagnosticCheck(
                    name, STATUS_FAILED, "Login discovery would fall back to password login for this domain."
                )
            )
        else:
            checks.append(DiagnosticCheck(name, STATUS_PASSED, f"Login discovery resolves to mode {route.mode!r}."))
    return checks


# --- Requisition auto-approval ------------------------------------------------


def _test_auto_approval(payload, *, context_factory, probe_network):
    checks = []
    if not isinstance(payload, dict):
        return [DiagnosticCheck("auto_approval.payload", STATUS_FAILED, "Configuration payload must be an object.")]

    unknown = sorted(set(payload) - AUTO_APPROVAL_KEYS)
    if unknown:
        checks.append(
            DiagnosticCheck(
                "auto_approval.keys",
                STATUS_FAILED,
                f"Unsupported threshold key(s): {', '.join(unknown)}.",
            )
        )
    else:
        checks.append(DiagnosticCheck("auto_approval.keys", STATUS_PASSED, "Only supported keys are used."))

    present = [key for key in sorted(AUTO_APPROVAL_KEYS) if key in payload]
    if not present:
        checks.append(
            DiagnosticCheck(
                "auto_approval.thresholds", STATUS_WARNING, "No thresholds configured; auto-approval stays inert."
            )
        )
        return checks
    invalid = []
    for key in present:
        value = payload[key]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            invalid.append(key)
    if invalid:
        checks.append(
            DiagnosticCheck(
                "auto_approval.thresholds",
                STATUS_FAILED,
                f"Threshold(s) {', '.join(invalid)} must be non-negative integers.",
            )
        )
    else:
        checks.append(
            DiagnosticCheck("auto_approval.thresholds", STATUS_PASSED, "Thresholds are non-negative integers.")
        )
    return checks


# --- Entry points ------------------------------------------------------------


_TESTERS = {
    config_store.CONFIG_OIDC: _test_oidc,
    config_store.CONFIG_SAML: _test_saml,
    config_store.CONFIG_LDAP: _test_ldap,
    config_store.CONFIG_INTUNE: _test_intune,
    config_store.CONFIG_LOGIN_DISCOVERY: _test_login_discovery,
    config_store.CONFIG_REQUISITION_AUTO_APPROVAL: _test_auto_approval,
}

_PROVIDERS = {
    config_store.CONFIG_OIDC: "oidc",
    config_store.CONFIG_SAML: "saml",
    config_store.CONFIG_LDAP: "ldap",
    config_store.CONFIG_INTUNE: "microsoft-graph",
    config_store.CONFIG_LOGIN_DISCOVERY: "login-discovery",
    config_store.CONFIG_REQUISITION_AUTO_APPROVAL: "requisition-auto-approval",
}


def run_diagnostics(
    config_type,
    payload,
    *,
    tenant_slug=None,
    tenant_id=None,
    actor_id=None,
    request_id=None,
    probe_network=True,
):
    """Run the dry-run checks for one config payload; never persists anything.

    ``payload`` is the form payload under test (settings plus any secret values
    the operator typed). Blank secret fields are resolved from the stored
    config in memory for the probe only. ``probe_network=False`` skips every
    outbound probe and reports those checks as skipped.
    """
    if config_type not in _TESTERS:
        raise ValueError(f"Unknown config type: {config_type!r}")
    provider = _PROVIDERS[config_type]
    if not isinstance(payload, dict):
        return DiagnosticResult(
            config_type,
            (DiagnosticCheck(f"{config_type}.payload", STATUS_FAILED, "Configuration payload must be an object."),),
        )

    def context_factory(operation):
        return _context(provider, operation, tenant_id=tenant_id, actor_id=actor_id, request_id=request_id)

    merged = _merge_stored_secrets(config_type, tenant_slug, payload)
    tester = _TESTERS[config_type]
    try:
        if config_type in (config_store.CONFIG_SAML, config_store.CONFIG_LOGIN_DISCOVERY):
            checks = tester(
                merged, context_factory=context_factory, probe_network=probe_network, tenant_slug=tenant_slug
            )
        else:
            checks = tester(merged, context_factory=context_factory, probe_network=probe_network)
    # broad except: render-degrade: a diagnostic must never escape as an
    # unclassified error; unexpected probe failures become a failed check whose
    # message is a constant string (cause type only ever reaches the logs).
    except Exception as exc:
        error = IntegrationUnexpectedError(
            context=context_factory("diagnostics.unexpected"), cause_type=type(exc).__name__
        )
        checks = [_failed_check("diagnostics.unexpected", error)]
    return DiagnosticResult(config_type, tuple(checks))


def record_test_result(row, result):
    """Persist the outcome on an explicitly tested, saved DB config row only.

    Draft (unsaved) payloads must never reach this helper: it refuses rows
    without a primary key. The message is the secret-free summary; the
    ``last_tested_*`` fields are excluded from change-log snapshots.
    """
    if row is None or row.pk is None:
        raise ValueError("record_test_result requires a saved TenantIntegrationConfig row")
    row.last_tested_at = timezone.now()
    row.last_test_status = "passed" if result.passed else "failed"
    row.last_test_message = result.summary()
    row.save(update_fields=["last_tested_at", "last_test_status", "last_test_message", "updated_at"])

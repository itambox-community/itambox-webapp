"""Per-tenant integration config forms for the Admin Config UI (#1258 WP3).

Field names are the configuration keys the runtime consumers read
(``core.auth.oidc``/``saml``/``ldap``, ``assets.tasks.intune_sync``,
``core.config_store`` login discovery), so a cleaned payload can be persisted
through :meth:`IntegrationConfigFormBase.apply_to_row` without a mapping
layer. Structured values (role mappings, search bases, SAML metadata) are
edited as JSON; secrets are write-only password inputs.
"""

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from assets.tasks.intune_sync import DEFAULT_INTUNE_SCHEDULE_CRON
from core import config_store
from core.email_domains import normalize_domain
from core.forms.integration_config_forms import IntegrationConfigFormBase, _is_empty
from core.models import TenantLoginDomain
from core.schedules import valid_cron_expression
from core.validators import (
    saml_metadata_source_has_content,
    ui_saml_metadata_forbidden_sources,
    ui_saml_metadata_inline_is_text,
)

_SECRET_WIDGET = forms.PasswordInput(render_value=False, attrs={"autocomplete": "new-password"})
_JSON_WIDGET = forms.Textarea(attrs={"rows": 4, "class": "font-monospace"})

OIDC_SIGN_ALGOS = ("RS256", "RS384", "RS512", "ES256", "ES384", "ES512", "HS256", "HS384", "HS512")
LDAP_SEARCH_SCOPES = ("SUBTREE", "BASE", "ONELEVEL")


def _secret_field(label, *, required=False, help_text=""):
    return forms.CharField(
        required=required,
        label=label,
        help_text=help_text,
        widget=_SECRET_WIDGET,
    )


def _clear_field(label):
    return forms.BooleanField(required=False, label=label)


def _json_field(label, *, required=False, help_text=""):
    return forms.JSONField(required=required, label=label, help_text=help_text, widget=_JSON_WIDGET)


def _config_value(data, key):
    """Case-tolerant config lookup mirroring the runtime consumers."""
    if not isinstance(data, dict):
        return None
    for candidate in (key, key.lower(), key.upper()):
        if candidate in data:
            return data[candidate]
    return None


def _other_tenant_identities(config_type, identity_key, own_slug):
    """Identity values other tenants already use for one config type.

    Mirrors the startup duplicate-IdP check (core.W007) for the UI: the
    environment and enabled database entries of every other tenant count,
    because a duplicate issuer/entityID crosses tenant identity boundaries.
    """
    identities = set()
    for slug, entry in config_store.configured_entries(config_type).items():
        if slug == own_slug:
            continue
        value = _config_value(entry.data, identity_key)
        if isinstance(value, str) and value.strip():
            identities.add(value.strip())
    return identities


class OIDCConfigForm(IntegrationConfigFormBase):
    """Per-tenant OpenID Connect provider configuration."""

    config_type = config_store.CONFIG_OIDC
    secret_fields = ("OIDC_RP_CLIENT_SECRET", "OIDC_RP_IDP_SIGN_KEY")
    superuser_only_fields = ("OIDC_GROUP_PROVIDER_ROLE_MAPPING",)

    display_name = forms.CharField(
        required=False, label=_("Display name"), help_text=_("Label shown on the login button.")
    )
    OIDC_RP_CLIENT_ID = forms.CharField(required=True, label=_("Client ID"))
    OIDC_RP_CLIENT_SECRET = _secret_field(
        _("Client secret"),
        help_text=_("Write-only: leave blank to keep the stored secret, enter a new value to rotate it."),
    )
    OIDC_OP_ISSUER = forms.CharField(
        required=True, label=_("Issuer"), help_text=_("The identity provider's issuer URL.")
    )
    OIDC_OP_AUTHORIZATION_ENDPOINT = forms.CharField(required=True, label=_("Authorization endpoint"))
    OIDC_OP_TOKEN_ENDPOINT = forms.CharField(required=True, label=_("Token endpoint"))
    OIDC_OP_USER_ENDPOINT = forms.CharField(required=True, label=_("Userinfo endpoint"))
    OIDC_OP_JWKS_ENDPOINT = forms.CharField(required=False, label=_("JWKS endpoint"))
    OIDC_RP_SIGN_ALGO = forms.ChoiceField(
        choices=[(algo, algo) for algo in OIDC_SIGN_ALGOS],
        initial="RS256",
        label=_("Sign algorithm"),
    )
    OIDC_RP_SCOPES = forms.CharField(
        required=False,
        initial="openid email profile",
        label=_("Scopes"),
    )
    OIDC_RP_IDP_SIGN_KEY = _secret_field(
        _("IdP sign key"),
        help_text=_("Optional symmetric/private key for HS*/ES* providers without JWKS. Write-only."),
    )
    clear_OIDC_RP_IDP_SIGN_KEY = _clear_field(_("Clear the stored IdP sign key"))
    OIDC_GROUP_ROLE_MAPPING = _json_field(
        _("Group role mapping"),
        help_text=_('JSON object mapping IdP group names to tenant role names, e.g. {"it-admins": "Admin"}.'),
    )
    OIDC_GROUP_PROVIDER_ROLE_MAPPING = _json_field(
        _("Provider role mapping"),
        help_text=_(
            "JSON object mapping IdP groups to provider-staff roles on the provider tenant. "
            "Grants MSP permissions: superusers only."
        ),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "OIDC_RP_CLIENT_SECRET" not in self._stored_secret_keys():
            self.fields["OIDC_RP_CLIENT_SECRET"].required = True

    def clean_OIDC_OP_ISSUER(self):
        issuer = self.cleaned_data["OIDC_OP_ISSUER"].strip()
        own_slug = self.tenant.slug if self.tenant is not None else None
        if issuer and issuer in _other_tenant_identities(config_store.CONFIG_OIDC, "OIDC_OP_ISSUER", own_slug):
            raise ValidationError(
                _("Another tenant already uses this issuer; IdP identities must be unique per tenant.")
            )
        return issuer

    def clean(self):
        cleaned = super().clean()
        if not self.is_superuser and not _is_empty(cleaned.get("OIDC_GROUP_PROVIDER_ROLE_MAPPING")):
            # Non-field error: the field itself is excluded from the crispy
            # layout for non-superusers, so a field error would never render.
            self.add_error(
                None,
                _("Only platform superusers may edit the provider role mapping."),
            )
        return cleaned

    def preserve_protected_fields(self, payload, row):
        """Non-superusers never rewrite the provider role mapping.

        The field is not rendered for them, so a tampered POST is rejected in
        ``clean`` and an honest POST preserves the stored value untouched.
        """
        if self.is_superuser:
            return payload
        key = "OIDC_GROUP_PROVIDER_ROLE_MAPPING"
        stored = row.settings_data if row is not None and isinstance(row.settings_data, dict) else {}
        if key in stored:
            payload[key] = stored[key]
        else:
            payload.pop(key, None)
        return payload


class SAMLConfigForm(IntegrationConfigFormBase):
    """Per-tenant SAML service provider configuration."""

    config_type = config_store.CONFIG_SAML
    secret_fields = ("sp_private_key",)

    display_name = forms.CharField(
        required=False, label=_("Display name"), help_text=_("Label shown on the login button.")
    )
    entityid = forms.CharField(
        required=False,
        label=_("Entity ID"),
        help_text=_("Service provider entity ID; defaults to <base_url>/saml2/metadata/ when empty."),
    )
    base_url = forms.CharField(
        required=False,
        label=_("Base URL"),
        help_text=_("Base URL used to derive the entity ID and endpoints when no explicit entity ID is set."),
    )
    metadata = _json_field(
        _("IdP metadata"),
        required=True,
        help_text=_(
            'JSON object with "inline" (XML string or list of XML strings), optionally "idp_entity_id". '
            "No other metadata source keys are accepted for UI-managed configurations (no local files, "
            "remote URLs, mdq/mdfile/loader); paste the IdP metadata XML inline."
        ),
    )
    allow_unsolicited = forms.BooleanField(required=False, initial=False, label=_("Allow unsolicited responses"))
    authn_requests_signed = forms.BooleanField(required=False, initial=False, label=_("Sign AuthnRequests"))
    logout_requests_signed = forms.BooleanField(required=False, initial=False, label=_("Sign LogoutRequests"))
    want_assertions_signed = forms.BooleanField(required=False, initial=True, label=_("Want assertions signed"))
    want_response_signed = forms.BooleanField(required=False, initial=True, label=_("Want responses signed"))
    SAML_CREATE_UNKNOWN_USER = forms.BooleanField(
        required=False,
        initial=True,
        label=_("Create unknown users"),
        help_text=_("Provision a local user on first successful SAML login."),
    )
    SAML_GROUP_ROLE_MAPPING = _json_field(
        _("Group role mapping"),
        help_text=_('JSON object mapping IdP group names to tenant role names, e.g. {"it-admins": "Admin"}.'),
    )
    sp_private_key = _secret_field(
        _("SP private key"),
        help_text=_("Optional PEM private key for signed AuthnRequests/LogoutRequests. Write-only."),
    )
    clear_sp_private_key = _clear_field(_("Clear the stored SP private key"))

    def clean(self):
        cleaned = super().clean()
        if _is_empty(cleaned.get("entityid")) and _is_empty(cleaned.get("base_url")):
            self.add_error("entityid", _("Set an entity ID or a base URL to derive one from."))
        self._validate_idp_identity(cleaned)
        return cleaned

    def clean_metadata(self):
        """UI-managed SAML metadata is inline XML only.

        The saved row is handed to pysaml2 at login time, so only the
        allowlisted keys (``inline`` plus the ITAMbox-only ``idp_entity_id``
        hint) are accepted: any other source key with content — ``local``
        paths, ``remote`` URLs, ``mdq``/``mdfile``/``loader`` or unknown keys —
        would make pysaml2 read arbitrary server files, perform unpinned
        outbound fetches (SSRF) or import arbitrary classes. Non-object
        payloads (e.g. pysaml2 list specs) and non-text ``inline`` values are
        refused as well. This is enforced again in
        ``TenantIntegrationConfig.clean()`` and at load time in
        ``core.auth.saml``; environment-managed entries are operator-controlled
        and keep the full pysaml2 metadata contract.
        """
        metadata = self.cleaned_data["metadata"]
        if not isinstance(metadata, dict):
            raise ValidationError(_('Provide the IdP metadata as inline XML under the "inline" key.'))
        forbidden = ui_saml_metadata_forbidden_sources(metadata)
        if forbidden:
            raise ValidationError(
                _(
                    "Metadata source(s) %(sources)s are not allowed in UI-managed SAML configurations; "
                    'paste the IdP metadata XML as "inline" instead.'
                )
                % {"sources": ", ".join(f'"{key}"' for key in forbidden)}
            )
        inline = metadata.get("inline")
        if not ui_saml_metadata_inline_is_text(inline) or not saml_metadata_source_has_content(inline):
            raise ValidationError(_('Provide the IdP metadata as inline XML under the "inline" key.'))
        return metadata

    def _validate_idp_identity(self, cleaned):
        """Mirror the startup duplicate-IdP check (core.W007) for explicit ids."""
        metadata = cleaned.get("metadata")
        if not isinstance(metadata, dict):
            return
        identity = metadata.get("idp_entity_id") or metadata.get("idp_entityid")
        if not isinstance(identity, str) or not identity.strip():
            return
        own_slug = self.tenant.slug if self.tenant is not None else None
        for slug, entry in config_store.configured_entries(config_store.CONFIG_SAML).items():
            if slug == own_slug:
                continue
            other = entry.data if isinstance(entry.data, dict) else {}
            other_metadata = other.get("metadata") if isinstance(other.get("metadata"), dict) else {}
            other_identity = other_metadata.get("idp_entity_id") or other_metadata.get("idp_entityid")
            if isinstance(other_identity, str) and other_identity.strip() == identity.strip():
                self.add_error(
                    "metadata",
                    _("Another tenant already uses this IdP entity ID; IdP identities must be unique per tenant."),
                )
                return


class LDAPConfigForm(IntegrationConfigFormBase):
    """Per-tenant LDAP authentication configuration."""

    config_type = config_store.CONFIG_LDAP
    secret_fields = ("BIND_PASSWORD",)

    SERVER_URI = forms.CharField(
        required=True,
        label=_("Server URI"),
        help_text=_("ldap:// or ldaps:// URI of the directory server."),
    )
    START_TLS = forms.BooleanField(
        required=False,
        initial=False,
        label=_("StartTLS"),
        help_text=_("Upgrade plaintext ldap:// connections to TLS. Required for ldap:// in production."),
    )
    BIND_DN = forms.CharField(required=False, label=_("Bind DN"), help_text=_("Leave empty for anonymous binds."))
    BIND_PASSWORD = _secret_field(
        _("Bind password"),
        help_text=_("Write-only: leave blank to keep the stored secret, enter a new value to rotate it."),
    )
    clear_BIND_PASSWORD = _clear_field(_("Clear the stored bind password"))
    USER_SEARCH = _json_field(
        _("User search"),
        required=True,
        help_text=_(
            'JSON object, e.g. {"base_dn": "ou=users,dc=example,dc=com", "filter": "(uid=%(user)s)", '
            '"scope": "SUBTREE"}.'
        ),
    )
    GROUP_SEARCH = _json_field(
        _("Group search"),
        help_text=_('Optional JSON object with "base_dn", "filter" and "scope" keys.'),
    )
    GROUP_TYPE = forms.CharField(
        required=False,
        label=_("Group type"),
        help_text=_("django-auth-ldap group type class name, e.g. GroupOfNamesType or PosixGroupType."),
    )
    REQUIRE_GROUP = forms.CharField(
        required=False, label=_("Require group"), help_text=_("Optional group DN users must belong to.")
    )
    LDAP_GROUP_ROLE_MAPPING = _json_field(
        _("Group role mapping"),
        help_text=_(
            'JSON object mapping directory groups to tenant role names, e.g. {"cn=admins,dc=example,dc=com": "Admin"}.'
        ),
    )
    OPT_NETWORK_TIMEOUT = forms.IntegerField(required=False, min_value=1, label=_("Network timeout (seconds)"))

    def clean_SERVER_URI(self):
        uri = self.cleaned_data["SERVER_URI"].strip()
        scheme = uri.split(":", 1)[0].lower() if ":" in uri else ""
        if scheme not in ("ldap", "ldaps"):
            raise ValidationError(_("Enter an ldap:// or ldaps:// URI."))
        return uri

    def clean(self):
        cleaned = super().clean()
        uri = cleaned.get("SERVER_URI") or ""
        if uri.lower().startswith("ldap://") and not cleaned.get("START_TLS") and not settings.DEBUG:
            self.add_error(
                "START_TLS",
                _("Plaintext ldap:// without StartTLS is refused in production; use ldaps:// or enable StartTLS."),
            )
        return cleaned


class IntuneConfigForm(IntegrationConfigFormBase):
    """Per-tenant Microsoft Intune discovery configuration."""

    config_type = config_store.CONFIG_INTUNE
    secret_fields = ("client_secret",)

    azure_tenant_id = forms.CharField(required=True, label=_("Azure tenant ID"))
    client_id = forms.CharField(required=True, label=_("Client ID"))
    client_secret = _secret_field(
        _("Client secret"),
        help_text=_("Write-only: leave blank to keep the stored secret, enter a new value to rotate it."),
    )
    create_missing = forms.BooleanField(
        required=False,
        initial=False,
        label=_("Create missing assets"),
        help_text=_("Create ITAMbox assets for Intune devices that have no matching record."),
    )
    default_status = forms.CharField(
        required=False,
        initial="deployable",
        label=_("Default status"),
        help_text=_("Status label slug assigned to discovered devices (validated by Test Connection)."),
    )
    sync_software = forms.BooleanField(
        required=False,
        initial=True,
        label=_("Sync software"),
        help_text=_("Also discover installed software reported by Intune."),
    )
    schedule_enabled = forms.BooleanField(
        required=False,
        initial=False,
        label=_("Enable scheduled sync"),
        help_text=_("Run the Intune sync automatically on a recurring django-q2 schedule."),
    )
    schedule_cron = forms.CharField(
        required=False,
        initial=DEFAULT_INTUNE_SCHEDULE_CRON,
        label=_("Schedule cron"),
        help_text=_("Five-field cron expression for the scheduled sync, e.g. '0 3 * * *' (nightly at 03:00)."),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "CLIENT_SECRET" not in self._stored_secret_keys():
            self.fields["client_secret"].required = True

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("schedule_enabled"):
            cron = cleaned.get("schedule_cron") or DEFAULT_INTUNE_SCHEDULE_CRON
            if not valid_cron_expression(cron):
                self.add_error("schedule_cron", _("Enter a valid five-field cron expression, e.g. '0 3 * * *'."))
        return cleaned


class LoginDiscoveryConfigForm(IntegrationConfigFormBase):
    """Per-tenant login discovery configuration (superuser-managed claims).

    Domain claiming is restricted to superusers per the design's claim policy;
    the views enforce this, and the form additionally validates every domain
    against the public-provider blocklist and cross-tenant collisions.
    """

    config_type = config_store.CONFIG_LOGIN_DISCOVERY

    method = forms.ChoiceField(
        choices=[
            ("", _("Any usable SSO provider")),
            ("oidc", _("OIDC only")),
            ("saml", _("SAML only")),
        ],
        required=False,
        initial="",
        label=_("Discovery method"),
    )
    domains = forms.CharField(
        required=True,
        label=_("Email domains"),
        help_text=_("One domain per line. Public email provider domains and domains claimed elsewhere are rejected."),
        widget=forms.Textarea(attrs={"rows": 4}),
    )

    def _apply_initial_from_row(self):
        super()._apply_initial_from_row()
        if self.row is not None and self.row.pk is not None:
            claimed = list(self.row.login_domains.order_by("domain").values_list("domain", flat=True))
            if claimed:
                self.initial.setdefault("domains", "\n".join(claimed))

    def clean_domains(self):
        raw = self.cleaned_data["domains"]
        domains = []
        errors = []
        for line in raw.splitlines():
            candidate = line.strip()
            if not candidate:
                continue
            normalized = config_store.claimable_domain(candidate)
            if normalized is None:
                errors.append(
                    _("%(domain)s is not a claimable domain (invalid or a public email provider).")
                    % {"domain": candidate}
                )
            elif normalized in domains:
                errors.append(_("%(domain)s is listed more than once.") % {"domain": candidate})
            elif self._env_claimed(normalized):
                errors.append(_("%(domain)s is already claimed via the environment.") % {"domain": normalized})
            elif self.tenant is not None and TenantLoginDomain.claimed_elsewhere(
                normalized, exclude_tenant_id=self.tenant.pk
            ):
                errors.append(_("%(domain)s is already claimed by another tenant.") % {"domain": normalized})
            else:
                domains.append(normalized)
        if errors:
            raise ValidationError(errors)
        if not domains:
            raise ValidationError(_("Claim at least one email domain."))
        return domains

    @staticmethod
    def _env_claimed(normalized):
        """Whether the environment already claims this domain (mirrors model validation)."""
        mapping = config_store.env_mapping(config_store.CONFIG_LOGIN_DISCOVERY)
        for entry in mapping.values():
            candidates = entry.get("domains") if isinstance(entry, dict) else None
            if not isinstance(candidates, (list, tuple)):
                continue
            for candidate in candidates:
                try:
                    if normalize_domain(candidate) == normalized:
                        return True
                except ValueError:
                    continue
        return False

    def sync_login_domains(self, row):
        """Reconcile the row's claimed domains with the submitted set.

        Called by the view after the row is saved. New claims are validated
        through the model (public-provider blocklist, environment claims,
        global uniqueness) before they are written; removed domains are
        soft-deleted so the audit log keeps the history.
        """
        submitted = set(self.cleaned_data["domains"])
        existing = {claim.domain: claim for claim in row.login_domains.all()}
        for domain in sorted(submitted - set(existing)):
            claim = TenantLoginDomain(config=row, tenant=row.tenant, domain=domain)
            claim.full_clean()
            claim.save()
        for domain, claim in existing.items():
            if domain not in submitted:
                claim.delete()


FORM_BY_CONFIG_TYPE = {
    config_store.CONFIG_OIDC: OIDCConfigForm,
    config_store.CONFIG_SAML: SAMLConfigForm,
    config_store.CONFIG_LDAP: LDAPConfigForm,
    config_store.CONFIG_INTUNE: IntuneConfigForm,
    config_store.CONFIG_LOGIN_DISCOVERY: LoginDiscoveryConfigForm,
}

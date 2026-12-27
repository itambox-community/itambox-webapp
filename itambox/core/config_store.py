"""Unified env-over-Db resolution for per-tenant integration configuration.

Implements the #1258 resolution contract: the environment
(``ITAMBOX_TENANT_*_CONFIGS``, ``ITAMBOX_TENANT_LOGIN_DOMAINS``,
``ITAMBOX_REQUISITION_AUTO_APPROVAL_THRESHOLDS``) is authoritative and wins
**whole-entry**; database rows (``TenantIntegrationConfig`` /
``TenantLoginDomain``) are the fallback for entries the environment does not
pin. Precedence is never field-level — a pinned entry completely shadows any
database row for the same (tenant, config type).

Plaintext secrets are decrypted in memory only and are never written to the
shared cache. Hot anonymous lookups (login page, discovery) use indexed
queries on the explicit-scope managers: no ambient tenant context exists on
those paths, and every read here anchors on an explicit tenant slug or
domain rather than widening to all rows.

Startup system checks must stay database-free (they run before migrations),
so they use the ``env_*`` helpers, which never touch the database.
"""

import json
from dataclasses import dataclass

from django.apps import apps
from django.conf import settings

from core import tenant_scope
from core.crypto import decrypt_string
from core.email_domains import PUBLIC_EMAIL_DOMAINS, normalize_domain

SOURCE_ENV = "env"
SOURCE_DB = "db"
SOURCE_UNCONFIGURED = "unconfigured"

CONFIG_OIDC = "oidc"
CONFIG_SAML = "saml"
CONFIG_LDAP = "ldap"
CONFIG_INTUNE = "intune"
CONFIG_LOGIN_DISCOVERY = "login_discovery"
CONFIG_REQUISITION_AUTO_APPROVAL = "requisition_auto_approval"

PER_TENANT_CONFIG_TYPES = frozenset({CONFIG_OIDC, CONFIG_SAML, CONFIG_LDAP, CONFIG_INTUNE, CONFIG_LOGIN_DISCOVERY})
GLOBAL_CONFIG_TYPES = frozenset({CONFIG_REQUISITION_AUTO_APPROVAL})

#: Environment setting holding the per-tenant mapping for each config type.
ENV_SETTING_BY_CONFIG_TYPE = {
    CONFIG_OIDC: "ITAMBOX_TENANT_OIDC_CONFIGS",
    CONFIG_SAML: "ITAMBOX_TENANT_SAML_CONFIGS",
    CONFIG_LDAP: "ITAMBOX_TENANT_LDAP_CONFIGS",
    CONFIG_INTUNE: "ITAMBOX_TENANT_INTUNE_CONFIGS",
    CONFIG_LOGIN_DISCOVERY: "ITAMBOX_TENANT_LOGIN_DOMAINS",
}

#: SAML mapping key that is not a tenant slug (deployment-wide default).
SAML_DEFAULT_KEY = "default"

#: Secret keys per config type, matched case-insensitively. Everything else in
#: an entry is non-secret settings data. This is the storage contract used to
#: split payloads on write; resolution merges both halves back together.
SECRET_KEYS_BY_CONFIG_TYPE = {
    CONFIG_OIDC: frozenset({"OIDC_RP_CLIENT_SECRET", "OIDC_RP_IDP_SIGN_KEY"}),
    CONFIG_SAML: frozenset({"SP_PRIVATE_KEY"}),
    CONFIG_LDAP: frozenset({"BIND_PASSWORD"}),
    CONFIG_INTUNE: frozenset({"CLIENT_SECRET"}),
    CONFIG_LOGIN_DISCOVERY: frozenset(),
    CONFIG_REQUISITION_AUTO_APPROVAL: frozenset(),
}


@dataclass(frozen=True)
class ResolvedConfig:
    """The effective configuration for one (tenant, config type) pair.

    ``data`` is the entry mapping for ``env``/``db`` sources (secrets already
    merged in memory for ``db``) and ``None`` when unconfigured. ``read_only``
    marks environment-pinned entries, which the Admin UI renders read-only and
    the server refuses to mutate.
    """

    source: str
    config_type: str
    tenant_slug: str | None
    data: object
    read_only: bool
    env_setting: str | None = None

    @property
    def configured(self) -> bool:
        """Whether an entry exists, independently of its enabled flag.

        This preserves the env-only consumer contract: key presence pins an
        entry whole-entry even when its payload carries ``enabled: False``.
        Consumers that historically honored that flag continue to inspect the
        payload; database rows are filtered to ``enabled=True`` at read time.
        """
        return self.source != SOURCE_UNCONFIGURED

    @property
    def enabled(self) -> bool:
        """Whether the resolved entry is enabled, without changing precedence."""
        if self.source == SOURCE_DB:
            return True  # database querysets already filter enabled=True
        if self.source == SOURCE_ENV and isinstance(self.data, dict):
            return self.data.get("enabled", True) is not False
        return False


def _integration_config_model():
    return apps.get_model("core", "TenantIntegrationConfig")


def _login_domain_model():
    return apps.get_model("core", "TenantLoginDomain")


def env_setting_mapping(setting_name):
    """Return a settings mapping, tolerating a malformed (non-dict) value."""
    value = getattr(settings, setting_name, {})
    if not isinstance(value, dict):
        return {}
    return {key: entry for key, entry in value.items() if isinstance(key, str)}


def env_mapping(config_type):
    """The environment mapping for a per-tenant config type (no database)."""
    return env_setting_mapping(ENV_SETTING_BY_CONFIG_TYPE[config_type])


def _unconfigured(config_type, tenant_slug):
    return ResolvedConfig(SOURCE_UNCONFIGURED, config_type, tenant_slug, None, read_only=False)


def _env_resolved(config_type, tenant_slug, data):
    return ResolvedConfig(
        SOURCE_ENV,
        config_type,
        tenant_slug,
        data,
        read_only=True,
        env_setting=ENV_SETTING_BY_CONFIG_TYPE[config_type],
    )


def _sole_live_tenant():
    """The sole live tenant, or ``None`` when a deployment-wide default is ambiguous."""
    # unscoped: anonymous auth flows resolve the sole live tenant before any tenant context exists
    tenants = list(tenant_scope.tenant_model()._base_manager.filter(deleted_at__isnull=True).order_by("pk")[:2])
    return tenants[0] if len(tenants) == 1 else None


def _row_data(row, *, include_login_domains=False):
    """Merge a database row's settings and decrypted secrets into one mapping.

    Decryption happens in memory only; the plaintext is never cached or
    logged. Login discovery entries additionally carry their claimed domains.
    """
    data = dict(row.settings_data) if isinstance(row.settings_data, dict) else {}
    if row.secrets_encrypted:
        secrets = json.loads(decrypt_string(row.secrets_encrypted))
        if isinstance(secrets, dict):
            data.update(secrets)
    if include_login_domains:
        data["domains"] = list(
            _login_domain_model()
            .objects.filter(config=row, deleted_at__isnull=True)
            .order_by("domain")
            .values_list("domain", flat=True)
        )
    return data


def _db_row_for(tenant_slug, config_type):
    """The active, enabled database row for (tenant slug, type), or ``None``.

    Rows of soft-deleted tenants never resolve: an archived tenant's
    configuration is inert until the tenant is restored.
    """
    return (
        _integration_config_model()
        .objects.filter(
            config_type=config_type,
            enabled=True,
            deleted_at__isnull=True,
            tenant__deleted_at__isnull=True,
            tenant__slug=tenant_slug,
        )
        .select_related("tenant")
        .first()
    )


def resolve(tenant_slug, config_type):
    """Resolve the effective configuration for one tenant and config type.

    Environment first — authoritative, whole-entry, and free of database
    queries when the tenant slug is pinned directly; then the database
    fallback; then unconfigured. Install-wide types ignore ``tenant_slug``
    and resolve through :func:`resolve_global`.
    """
    if config_type in GLOBAL_CONFIG_TYPES:
        return resolve_global(config_type)
    if config_type not in PER_TENANT_CONFIG_TYPES:
        raise ValueError(f"Unknown config type: {config_type!r}")
    mapping = env_mapping(config_type)
    if tenant_slug in mapping:
        return _env_resolved(config_type, tenant_slug, mapping[tenant_slug])
    if config_type == CONFIG_SAML and SAML_DEFAULT_KEY in mapping:
        # A deployment-wide SAML default applies only to an unambiguous sole
        # live tenant without its own entry (one bounded query on this path).
        sole = _sole_live_tenant()
        if sole is not None and sole.slug == tenant_slug:
            return _env_resolved(config_type, tenant_slug, mapping[SAML_DEFAULT_KEY])
    row = _db_row_for(tenant_slug, config_type)
    if row is not None:
        return ResolvedConfig(
            SOURCE_DB,
            config_type,
            tenant_slug,
            _row_data(row, include_login_domains=config_type == CONFIG_LOGIN_DISCOVERY),
            read_only=False,
        )
    return _unconfigured(config_type, tenant_slug)


def resolve_global(config_type):
    """Resolve an install-wide config type (requisition auto-approval)."""
    if config_type not in GLOBAL_CONFIG_TYPES:
        raise ValueError(f"{config_type!r} is not an install-wide config type")
    thresholds = getattr(settings, "ITAMBOX_REQUISITION_AUTO_APPROVAL_THRESHOLDS", None)
    if thresholds is None:
        # Legacy setting name kept for parity with the pre-resolver readers.
        thresholds = getattr(settings, "REQUISITION_AUTO_APPROVAL_THRESHOLDS", None)
    if thresholds is not None:
        return ResolvedConfig(
            SOURCE_ENV,
            config_type,
            None,
            thresholds,
            read_only=True,
            env_setting="ITAMBOX_REQUISITION_AUTO_APPROVAL_THRESHOLDS",
        )
    row = (
        _integration_config_model()
        .objects.filter(config_type=config_type, enabled=True, deleted_at__isnull=True, tenant__isnull=True)
        .first()
    )
    if row is not None:
        return ResolvedConfig(SOURCE_DB, config_type, None, _row_data(row), read_only=False)
    return _unconfigured(config_type, None)


def is_configured(tenant_slug, config_type) -> bool:
    """Whether any effective configuration exists for (tenant slug, type)."""
    return resolve(tenant_slug, config_type).configured


def auto_approval_thresholds():
    """The effective auto-approval thresholds, or ``None`` when unconfigured."""
    resolved = resolve_global(CONFIG_REQUISITION_AUTO_APPROVAL)
    if not resolved.configured or not isinstance(resolved.data, dict):
        return None
    return resolved.data


def configured_entries(config_type):
    """All configured entries for a per-tenant type as ``{slug: ResolvedConfig}``.

    Environment entries first; database rows follow for the slugs the
    environment does not pin (whole-entry precedence, mirroring
    :func:`resolve`). The SAML ``default`` key is resolved into the sole live
    tenant's slug here so enumeration and per-tenant resolution agree.
    """
    if config_type not in PER_TENANT_CONFIG_TYPES:
        raise ValueError(f"{config_type!r} is not a per-tenant config type")
    mapping = env_mapping(config_type)
    entries = {}
    for slug, data in mapping.items():
        if config_type == CONFIG_SAML and slug == SAML_DEFAULT_KEY:
            continue  # deployment-wide default; resolved into the sole tenant below
        entries[slug] = _env_resolved(config_type, slug, data)
    if config_type == CONFIG_SAML and SAML_DEFAULT_KEY in mapping:
        sole = _sole_live_tenant()
        if sole is not None and sole.slug not in mapping:
            entries[sole.slug] = _env_resolved(config_type, sole.slug, mapping[SAML_DEFAULT_KEY])
    rows = (
        _integration_config_model()
        .objects.filter(
            config_type=config_type,
            enabled=True,
            deleted_at__isnull=True,
            tenant__deleted_at__isnull=True,
        )
        .select_related("tenant")
    )
    for row in rows:
        slug = row.tenant.slug
        if slug in entries:
            continue  # the environment pins this (tenant, type) whole-entry
        entries[slug] = ResolvedConfig(
            SOURCE_DB,
            config_type,
            slug,
            _row_data(row, include_login_domains=config_type == CONFIG_LOGIN_DISCOVERY),
            read_only=False,
        )
    return entries


def split_secrets(config_type, data):
    """Split an entry payload into ``(settings_data, secrets)`` per the storage contract."""
    secret_keys = SECRET_KEYS_BY_CONFIG_TYPE.get(config_type, frozenset())
    settings_data, secrets = {}, {}
    for key, value in (data or {}).items():
        if isinstance(key, str) and key.upper() in secret_keys:
            secrets[key] = value
        else:
            settings_data[key] = value
    return settings_data, secrets


# --- Login discovery ---------------------------------------------------------


def env_login_domains_configured() -> bool:
    """Whether the environment alone enables login discovery (database-free)."""
    return bool(env_mapping(CONFIG_LOGIN_DISCOVERY))


def login_domains_configured() -> bool:
    """Whether login discovery is active: environment mapping or database domains."""
    if env_login_domains_configured():
        return True
    return (
        _login_domain_model()
        .objects.filter(
            deleted_at__isnull=True,
            tenant__deleted_at__isnull=True,
            config__deleted_at__isnull=True,
            config__enabled=True,
            config__config_type=CONFIG_LOGIN_DISCOVERY,
        )
        .exists()
    )


def _entry_domains(entry):
    if not isinstance(entry, dict):
        return ()
    domains = entry.get("domains")
    return domains if isinstance(domains, (list, tuple)) else ()


def resolve_db_login_domain(domain, *, exclude_slugs=()):
    """Resolve a normalized domain through database-backed login domains.

    The caller checks the environment first; rows of tenants whose login
    discovery the environment pins are excluded (whole-entry precedence), and
    rows of archived tenants or disabled/deleted configs never resolve.
    """
    row = (
        _login_domain_model()
        .objects.filter(
            domain=domain,
            deleted_at__isnull=True,
            tenant__deleted_at__isnull=True,
            config__deleted_at__isnull=True,
            config__enabled=True,
            config__config_type=CONFIG_LOGIN_DISCOVERY,
        )
        .exclude(tenant__slug__in=exclude_slugs)
        .select_related("tenant")
        .first()
    )
    return row.tenant.slug if row is not None else None


def login_discovery_method(tenant_slug):
    """The configured discovery method (``"oidc"``/``"saml"``) or ``None``."""
    mapping = env_mapping(CONFIG_LOGIN_DISCOVERY)
    if tenant_slug in mapping:
        entry = mapping[tenant_slug]
        method = entry.get("method") if isinstance(entry, dict) else None
        return method if isinstance(method, str) else None
    row = _db_row_for(tenant_slug, CONFIG_LOGIN_DISCOVERY)
    if row is None:
        return None
    settings_data = row.settings_data if isinstance(row.settings_data, dict) else {}
    method = settings_data.get("method")
    return method if isinstance(method, str) else None


def claimable_domain(value):
    """The normalized claimable domain, or ``None`` for invalid/public input."""
    try:
        normalized = normalize_domain(value)
    except ValueError:
        return None
    return None if normalized in PUBLIC_EMAIL_DOMAINS else normalized

"""Discovery of the external identity providers offered on the login page.

A provider is advertised only when its deployment configuration can genuinely
start *and complete* a login: an entry that is disabled, malformed, incomplete,
or points at a tenant that does not exist produces no button at all rather than
a broken one.

The per-tenant configuration entries are keyed by tenant slug and resolve
through :mod:`core.config_store`: the environment
(``ITAMBOX_TENANT_SAML_CONFIGS`` / ``ITAMBOX_TENANT_OIDC_CONFIGS``) is
authoritative and whole-entry, database-backed integration configs are the
fallback for entries the environment does not pin, and SAML additionally
understands the ``default`` key handled by
:func:`core.auth.saml.load_saml_config`. OIDC settings may also come from the
global Django settings, which :class:`core.auth.oidc.TenantOIDCSettingsMixin`
falls back to.
"""

from django.conf import settings
from django.urls import NoReverseMatch, reverse
from django.utils.http import urlencode

from core import config_store, tenant_scope
from core.validators import ui_saml_metadata_refused

SAML = "SAML"
OIDC = "OIDC"

#: SAML config key that is not a tenant slug (see ``load_saml_config``).
DEFAULT_KEY = "default"

#: Settings an OIDC provider must resolve before its action can complete a
#: login. ``OIDC_OP_ISSUER`` is included deliberately: ``TenantOIDCBackend``
#: rejects every token when it is missing, so a button without it always fails.
REQUIRED_OIDC_SETTINGS = (
    "OIDC_RP_CLIENT_ID",
    "OIDC_RP_CLIENT_SECRET",
    "OIDC_OP_AUTHORIZATION_ENDPOINT",
    "OIDC_OP_TOKEN_ENDPOINT",
    "OIDC_OP_USER_ENDPOINT",
    "OIDC_OP_ISSUER",
)


def get_login_providers(next_url="", *, tenant_slug=None):
    """Return the SSO actions to render on the login page.

    Each entry is a dict with ``protocol`` (``"SAML"``/``"OIDC"``), ``key`` (the
    configuration key, i.e. the tenant slug), ``name`` (a distinct, human
    readable label), ``url`` (the entry point, carrying ``next`` when a
    validated destination was supplied), and ``tenant_bound``. Supplying
    ``tenant_slug`` returns only actions pinned to that tenant; in particular,
    deployment-wide OIDC settings are never used as a tenant fallback.
    """
    # Environment entries first (authoritative, whole-entry); database-backed
    # integration configs follow for the slugs the environment does not pin.
    # The SAML ``default`` key is already resolved into the sole live tenant's
    # slug by ``configured_entries``. A database row whose metadata fails the
    # inline-only guard is refused at load time (``core.auth.saml``), so its
    # login button is not advertised either — it would only 404 on click.
    saml_configs = {}
    for slug, entry in config_store.configured_entries(config_store.CONFIG_SAML).items():
        if entry.source == config_store.SOURCE_DB and isinstance(entry.data, dict):
            if ui_saml_metadata_refused(entry.data.get("metadata")):
                continue
        saml_configs[slug] = entry.data
    oidc_configs = {
        slug: entry.data for slug, entry in config_store.configured_entries(config_store.CONFIG_OIDC).items()
    }

    tenant_model = tenant_scope.tenant_model()
    tenants = _tenants_by_slug(tenant_model, set(saml_configs) | set(oidc_configs))

    providers = _saml_login_providers(saml_configs, next_url, tenants, tenant_slug)
    providers.extend(_oidc_login_providers(oidc_configs, next_url, tenants, tenant_slug))

    if _global_oidc_available(tenant_slug, oidc_configs):
        # Single-tenant deployments may configure OIDC entirely in the Django
        # settings; that is the untenanted entry point.
        _add(
            providers,
            OIDC,
            DEFAULT_KEY,
            {},
            tenants,
            _entry_point("oidc_authentication_init", next_url),
            tenant_bound=False,
        )

    providers.sort(key=lambda provider: (provider["name"].lower(), provider["protocol"]))
    return providers


def _saml_login_providers(saml_configs, next_url, tenants, tenant_slug):
    providers = []
    for key, config in saml_configs.items():
        if not _is_usable_saml_config(config):
            continue
        resolved = _saml_entry_point(key, next_url, tenants)
        if resolved is None:
            continue
        key, url = resolved
        if tenant_slug is not None and tenant_slug != key:
            continue
        _add(providers, SAML, key, config, tenants, url, tenant_bound=True)
    return providers


def _oidc_login_providers(oidc_configs, next_url, tenants, tenant_slug):
    providers = []
    for key, config in oidc_configs.items():
        if not _oidc_provider_available(key, config, tenants, tenant_slug):
            continue
        url = _entry_point("oidc_authentication_init_tenant", next_url, tenant_slug=key)
        _add(providers, OIDC, key, config, tenants, url, tenant_bound=True)
    return providers


def _oidc_provider_available(key, config, tenants, tenant_slug):
    if key not in tenants:
        return False
    if tenant_slug is None:
        return is_usable_oidc_config(config)
    return tenant_slug == key and is_usable_tenant_oidc_config(config)


def _global_oidc_available(tenant_slug, oidc_configs):
    return tenant_slug is None and not oidc_configs and is_usable_oidc_config({})


def _tenants_by_slug(tenant_model, slugs):
    """Resolve live tenants for the configured slugs.

    ``_base_manager``: the login page is anonymous, so no tenant scope is
    established yet (the same bootstrap lookup ``TenantMiddleware`` performs).
    """
    if not slugs:
        return {}
    # unscoped: anonymous login page resolves configured tenant slugs before tenant context exists
    tenants = tenant_model._base_manager.filter(slug__in=slugs, deleted_at__isnull=True)
    return {tenant.slug: tenant for tenant in tenants}


def _saml_entry_point(key, next_url, tenants):
    """Resolve a configured SAML key to a tenant-pinned login action."""
    if key not in tenants:
        return None
    return key, _entry_point("saml2_login_tenant", next_url, tenant_slug=key)


def _is_enabled(config):
    return isinstance(config, dict) and config.get("enabled", True) is not False


def _is_usable_saml_config(config):
    """A SAML entry needs IdP metadata and an SP identity to be usable."""
    if not _is_enabled(config):
        return False
    metadata = config.get("metadata")
    if not isinstance(metadata, dict) or not any(metadata.values()):
        return False
    return bool(config.get("entityid") or config.get("base_url"))


def is_usable_oidc_config(config):
    if not _is_enabled(config):
        return False
    if not all(_resolve_oidc_setting(config, name) for name in REQUIRED_OIDC_SETTINGS):
        return False

    sign_algorithm = _resolve_oidc_setting(config, "OIDC_RP_SIGN_ALGO") or "RS256"
    if str(sign_algorithm).upper().startswith(("RS", "ES")):
        return bool(
            _resolve_oidc_setting(config, "OIDC_RP_IDP_SIGN_KEY")
            or _resolve_oidc_setting(config, "OIDC_OP_JWKS_ENDPOINT")
        )
    return True


def is_usable_tenant_oidc_config(config):
    """Check a tenant OIDC provider without borrowing global OIDC settings."""
    if not _is_enabled(config):
        return False
    if not all(_tenant_oidc_setting(config, name) for name in REQUIRED_OIDC_SETTINGS):
        return False

    sign_algorithm = _tenant_oidc_setting(config, "OIDC_RP_SIGN_ALGO") or "RS256"
    if str(sign_algorithm).upper().startswith(("RS", "ES")):
        return bool(
            _tenant_oidc_setting(config, "OIDC_RP_IDP_SIGN_KEY")
            or _tenant_oidc_setting(config, "OIDC_OP_JWKS_ENDPOINT")
        )
    return True


def _resolve_oidc_setting(config, name):
    """Mirror ``TenantOIDCSettingsMixin.get_settings`` resolution order."""
    for candidate in (name, name.lower()):
        if candidate in config:
            return config[candidate]
    return getattr(settings, name, None)


def _tenant_oidc_setting(config, name):
    if not isinstance(config, dict):
        return None
    for candidate in (name, name.lower()):
        if candidate in config:
            return config[candidate]
    return None


def _add(providers, protocol, key, config, tenants, url, *, tenant_bound):
    """Record a provider action, unless its entry point could not be resolved.

    A button with an empty href is exactly the broken placeholder the login page
    must never render, so a missing route drops the provider instead.
    """
    if not url:
        return
    providers.append(
        {
            "protocol": protocol,
            "key": key,
            "name": _display_name(protocol, key, config, tenants),
            "url": url,
            "tenant_bound": tenant_bound,
        }
    )


def _display_name(protocol, key, config, tenants):
    """A label that stays distinct when several providers are configured."""
    label = config.get("display_name") or config.get("label")
    if not label and key in tenants:
        label = tenants[key].name
    if not label:
        return protocol
    return f"{label} ({protocol})"


def _entry_point(url_name, next_url, **kwargs):
    try:
        url = reverse(url_name, kwargs=kwargs)
    except NoReverseMatch:
        return ""
    if next_url:
        url = f"{url}?{urlencode({'next': next_url})}"
    return url

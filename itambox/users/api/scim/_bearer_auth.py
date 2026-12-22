import logging
import re
from dataclasses import dataclass

from django.utils import timezone
from rest_framework import exceptions
from rest_framework.authentication import get_authorization_header
from rest_framework.request import Request

from itambox.ratelimit import get_client_ip
from organization.models import Tenant
from users.models import Token

logger = logging.getLogger("itambox.scim.auth")

_WRITE_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH", "DELETE"})


@dataclass(frozen=True)
class SCIMMountConfig:
    """Per-mount parameters shared by tenant and provider SCIM authenticators."""

    slug_kwarg: str
    path_pattern: re.Pattern[str]
    is_provider: bool
    scope_mismatch_message: str
    log_label: str


def _extract_slug(request: Request, config: SCIMMountConfig) -> str | None:
    if request.resolver_match and config.slug_kwarg in request.resolver_match.kwargs:
        slug = request.resolver_match.kwargs[config.slug_kwarg]
        return str(slug) if slug else None
    match = config.path_pattern.search(request.path)
    return match.group(1) if match else None


def _resolve_target_tenant(slug: str, config: SCIMMountConfig) -> Tenant:
    # unscoped: SCIM bearer auth runs before any tenant context exists and must
    # resolve the URL-mounted target tenant directly.
    tenant = Tenant._base_manager.filter(
        slug=slug,
        is_provider=config.is_provider,
        deleted_at__isnull=True,
    ).first()
    if tenant is None:
        # Do not disclose whether a tenant or provider slug exists to anonymous callers.
        raise exceptions.AuthenticationFailed("Authentication credentials were not provided.")
    return tenant


def _extract_bearer_token(request: Request) -> str | None:
    auth = get_authorization_header(request).split()
    if not auth or auth[0].lower() != b"bearer":
        return None
    if len(auth) == 1:
        raise exceptions.AuthenticationFailed("Invalid token header. No credentials provided.")
    if len(auth) > 2:
        raise exceptions.AuthenticationFailed("Invalid token header. Token string should not contain spaces.")
    try:
        return auth[1].decode()
    except UnicodeError:
        raise exceptions.AuthenticationFailed(
            "Invalid token header. Token string should not contain invalid characters."
        ) from None


def _validate_token(
    request: Request,
    token_key: str,
    tenant: Tenant,
    config: SCIMMountConfig,
) -> tuple[object, Token]:
    token = Token.find_by_key(token_key)
    if token is None:
        raise exceptions.AuthenticationFailed("Invalid token.")
    if token.is_expired:
        raise exceptions.AuthenticationFailed("Token expired.")
    if token.allowed_ips:
        client_ip = get_client_ip(request)
        if not token.validate_client_ip(client_ip):
            logger.warning(
                "%s %s... rejected: source IP %s not in allowed_ips",
                config.log_label,
                token_key[:6],
                client_ip,
            )
            raise exceptions.AuthenticationFailed("Source IP address is not permitted to use this token.")
    return _authorize_token(request, token, tenant, config)


def _authorize_token(
    request: Request,
    token: Token,
    tenant: Tenant,
    config: SCIMMountConfig,
) -> tuple[object, Token]:
    user = token.user
    if not user.is_active:
        raise exceptions.AuthenticationFailed("User inactive or deleted.")

    # Authorization: superusers always pass. Everyone else must BOTH (a) present a
    # token scoped to THIS tenant/provider and (b) hold the real
    # organization.change_membership permission inside it — never a Role.name match.
    if token.tenant_id != tenant.pk:
        raise exceptions.AuthenticationFailed(config.scope_mismatch_message)
    if not user.is_superuser and not user.has_perm("organization.change_membership", obj=tenant):
        raise exceptions.AuthenticationFailed(
            "User does not have sufficient permissions (organization.change_membership required)."
        )
    if request.method in _WRITE_METHODS and not token.write_enabled:
        raise exceptions.AuthenticationFailed("Token does not have write permissions.")
    return user, token


def _touch_last_used(token: Token) -> None:
    if not token.last_used or (timezone.now() - token.last_used).total_seconds() > 60:
        # unscoped-objects: heartbeat updates only the already-authenticated token row by primary key.
        Token.objects.filter(pk=token.pk).update(last_used=timezone.now())


def authenticate_scim_bearer(request: Request, config: SCIMMountConfig) -> tuple[object, Token] | None:
    """Authenticate a SCIM v2 bearer request against the configured tenant or provider mount."""
    slug = _extract_slug(request, config)
    if not slug:
        return None
    tenant = _resolve_target_tenant(slug, config)
    token_key = _extract_bearer_token(request)
    if token_key is None:
        return None
    user, token = _validate_token(request, token_key, tenant, config)
    _touch_last_used(token)
    return (user, token)

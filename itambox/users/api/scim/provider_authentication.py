import re
from typing import Protocol

from drf_spectacular.extensions import OpenApiAuthenticationExtension
from rest_framework.authentication import BaseAuthentication
from rest_framework.request import Request

from users.api.scim._bearer_auth import SCIMMountConfig, authenticate_scim_bearer

_PROVIDER_SCIM_CONFIG = SCIMMountConfig(
    slug_kwarg="provider_slug",
    path_pattern=re.compile(r"/api/providers/([^/]+)/scim/v2/"),
    is_provider=True,
    scope_mismatch_message="Token is not scoped to this provider.",
    log_label="SCIM provider token",
)


class _SCIMAuthenticatedPrincipal(Protocol):
    """Minimal principal contract returned by DRF authentication."""

    is_authenticated: bool


_SCIMAuthenticationResult = tuple[_SCIMAuthenticatedPrincipal, object] | None


class SCIMProviderBearerTokenAuthentication(BaseAuthentication):
    """Bearer-token auth for the provider-level (staff) SCIM endpoint.

    Shares all token validation and authorization mechanics with
    ``SCIMBearerTokenAuthentication``, resolving the managing (``is_provider``)
    tenant from the ``/api/providers/<slug>/scim/v2/`` mount.
    """

    def authenticate(self, request: Request) -> _SCIMAuthenticationResult:
        return authenticate_scim_bearer(request, _PROVIDER_SCIM_CONFIG)

    def authenticate_header(self, request: Request) -> str:
        return "Bearer"


class SCIMProviderBearerTokenAuthenticationScheme(OpenApiAuthenticationExtension):
    target_class = SCIMProviderBearerTokenAuthentication
    name = "SCIMProviderBearerAuth"

    def get_security_definition(self, auto_schema: object) -> dict[str, str]:
        return {
            "type": "http",
            "scheme": "bearer",
            "bearerFormat": "opaque SCIM token",
            "description": "SCIM provider authentication using the Bearer HTTP authorization scheme.",
        }

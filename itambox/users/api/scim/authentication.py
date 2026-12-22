import re
from typing import Protocol

from drf_spectacular.extensions import OpenApiAuthenticationExtension
from rest_framework.authentication import BaseAuthentication
from rest_framework.request import Request

from users.api.scim._bearer_auth import SCIMMountConfig, authenticate_scim_bearer

_TENANT_SCIM_CONFIG = SCIMMountConfig(
    slug_kwarg="tenant_slug",
    path_pattern=re.compile(r"/api/tenants/([^/]+)/scim/v2/"),
    is_provider=False,
    scope_mismatch_message="Token is not scoped to this tenant.",
    log_label="SCIM token",
)


class _SCIMAuthenticatedPrincipal(Protocol):
    """Minimal principal contract returned by DRF authentication."""

    is_authenticated: bool


_SCIMAuthenticationResult = tuple[_SCIMAuthenticatedPrincipal, object] | None


class SCIMBearerTokenAuthentication(BaseAuthentication):
    def authenticate(self, request: Request) -> _SCIMAuthenticationResult:
        return authenticate_scim_bearer(request, _TENANT_SCIM_CONFIG)

    def authenticate_header(self, request: Request) -> str:
        return "Bearer"


class SCIMBearerTokenAuthenticationScheme(OpenApiAuthenticationExtension):
    target_class = SCIMBearerTokenAuthentication
    name = "SCIMBearerAuth"

    def get_security_definition(self, auto_schema: object) -> dict[str, str]:
        return {
            "type": "http",
            "scheme": "bearer",
            "bearerFormat": "opaque SCIM token",
            "description": "SCIM tenant authentication using the Bearer HTTP authorization scheme.",
        }

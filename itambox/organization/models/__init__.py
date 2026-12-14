"""organization.models package -- re-exports every public name from the
former flat organization/models.py module so all consumers and migrations keep
working unchanged (import-preserving refactor, Part of #1163).

Import order: tenancy -> geography -> people -> rbac.
"""

# Preserve the documented model dependency order so future imports cannot
# introduce an initialization cycle.
# isort: off

from organization.models.tenancy import (
    Tenant,
    TenantGroup,
    _default_currency,
)
from organization.models.geography import (
    Location,
    Region,
    Site,
    SiteGroup,
)
from organization.models.people import (
    AssetHolder,
    Contact,
    ContactAssignment,
    ContactAssignmentQuerySet,
    ContactRole,
    CostCenter,
    _visible_assignment_targets,
)
from organization.models.rbac import (
    Membership,
    Role,
    RoleGrant,
    RoleGrantScope,
    TenantResourceGrant,
    TenantResourceGrantExpiryRevocation,
    TenantResourceGrantExpiryRevocationQuerySet,
    TenantResourceGrantExpiryRun,
)

# isort: on

__all__ = [
    # tenancy
    "TenantGroup",
    "Tenant",
    "_default_currency",
    # geography
    "Region",
    "SiteGroup",
    "Site",
    "Location",
    # people & finance
    "AssetHolder",
    "ContactRole",
    "Contact",
    "_visible_assignment_targets",
    "ContactAssignmentQuerySet",
    "ContactAssignment",
    "CostCenter",
    # rbac & resource grants
    "Role",
    "Membership",
    "RoleGrant",
    "RoleGrantScope",
    "TenantResourceGrant",
    "TenantResourceGrantExpiryRun",
    "TenantResourceGrantExpiryRevocationQuerySet",
    "TenantResourceGrantExpiryRevocation",
]

"""Dashboard widget package.

Importing the package registers the built-in widgets in a fixed order. The
registry is an ordered dict and its order drives the add-widget modal, so the
registration sequence below is part of the public contract.
"""

from extras.dashboard.widgets.assets import AssetAgeWidget, EOLAlertsWidget, MaintenanceWidget, StatusLabelsWidget
from extras.dashboard.widgets.base import DashboardWidget, WidgetConfigForm
from extras.dashboard.widgets.finance import FinancialWidget, TenantSpendWidget
from extras.dashboard.widgets.general import (
    OBJECT_COUNT_MODEL_CHOICES,
    BookmarksWidget,
    ChangelogWidget,
    NoteWidget,
    ObjectCountsWidget,
)
from extras.dashboard.widgets.inventory import LowStockWidget, ScopedAccessoryWrapper, ScopedConsumableWrapper
from extras.dashboard.widgets.licenses import LicenseWidget
from extras.dashboard.widgets.registry import _registry, get_registered_widgets, get_widget, register_widget
from extras.dashboard.widgets.scoping import (
    _MISSING,
    _TARGET_SCOPE_ATTR,
    _coerce_target_tenant_id,
    _dashboard_render_scope,
    _narrow_queryset_to_tenant,
    _request_target_scope,
    _resolve_target_tenant,
    _scoped_all,
    _target_tenant_value,
    dashboard_target_tenants,
    get_scoped_queryset,
    internal_change_noise_q,
    resolve_dashboard_target_tenant,
)
from extras.dashboard.widgets.subscriptions import RenewalsWidget

BUILTIN_WIDGET_ORDER = (
    NoteWidget,
    ObjectCountsWidget,
    FinancialWidget,
    StatusLabelsWidget,
    LicenseWidget,
    MaintenanceWidget,
    EOLAlertsWidget,
    ChangelogWidget,
    RenewalsWidget,
    LowStockWidget,
    BookmarksWidget,
    AssetAgeWidget,
    TenantSpendWidget,
)

for _widget_class in BUILTIN_WIDGET_ORDER:
    register_widget(_widget_class)

__all__ = [
    "BUILTIN_WIDGET_ORDER",
    "OBJECT_COUNT_MODEL_CHOICES",
    "_MISSING",
    "_TARGET_SCOPE_ATTR",
    "AssetAgeWidget",
    "BookmarksWidget",
    "ChangelogWidget",
    "DashboardWidget",
    "EOLAlertsWidget",
    "FinancialWidget",
    "LicenseWidget",
    "LowStockWidget",
    "MaintenanceWidget",
    "NoteWidget",
    "ObjectCountsWidget",
    "RenewalsWidget",
    "ScopedAccessoryWrapper",
    "ScopedConsumableWrapper",
    "StatusLabelsWidget",
    "TenantSpendWidget",
    "WidgetConfigForm",
    "_coerce_target_tenant_id",
    "_dashboard_render_scope",
    "_narrow_queryset_to_tenant",
    "_registry",
    "_request_target_scope",
    "_resolve_target_tenant",
    "_scoped_all",
    "_target_tenant_value",
    "dashboard_target_tenants",
    "get_registered_widgets",
    "get_scoped_queryset",
    "get_widget",
    "internal_change_noise_q",
    "register_widget",
    "resolve_dashboard_target_tenant",
]

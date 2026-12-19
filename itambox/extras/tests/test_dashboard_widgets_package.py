"""Import surface, identity and registry order of the dashboard widgets package."""

from django.test import SimpleTestCase

from extras.dashboard import widgets
from extras.dashboard.widgets import (
    assets,
    base,
    finance,
    general,
    inventory,
    licenses,
    registry,
    scoping,
    subscriptions,
)

EXPECTED_ORDER = [
    "note",
    "object-counts",
    "financial-overview",
    "status-labels",
    "license-utilization",
    "active-maintenances",
    "eol-alerts",
    "recent-activity",
    "upcoming-renewals",
    "low-stock",
    "my-bookmarks",
    "asset-age",
    "tenant-spend",
]

OWNERS = {
    "NoteWidget": general,
    "ObjectCountsWidget": general,
    "ChangelogWidget": general,
    "BookmarksWidget": general,
    "OBJECT_COUNT_MODEL_CHOICES": general,
    "StatusLabelsWidget": assets,
    "MaintenanceWidget": assets,
    "EOLAlertsWidget": assets,
    "AssetAgeWidget": assets,
    "FinancialWidget": finance,
    "TenantSpendWidget": finance,
    "LowStockWidget": inventory,
    "ScopedAccessoryWrapper": inventory,
    "ScopedConsumableWrapper": inventory,
    "LicenseWidget": licenses,
    "RenewalsWidget": subscriptions,
    "WidgetConfigForm": base,
    "DashboardWidget": base,
    "register_widget": registry,
    "get_widget": registry,
    "get_registered_widgets": registry,
    "_registry": registry,
    "_narrow_queryset_to_tenant": scoping,
    "_scoped_all": scoping,
    "_resolve_target_tenant": scoping,
    "_request_target_scope": scoping,
    "_dashboard_render_scope": scoping,
    "_coerce_target_tenant_id": scoping,
    "_target_tenant_value": scoping,
    "_TARGET_SCOPE_ATTR": scoping,
    "_MISSING": scoping,
    "dashboard_target_tenants": scoping,
    "resolve_dashboard_target_tenant": scoping,
    "get_scoped_queryset": scoping,
    "internal_change_noise_q": scoping,
}


class DashboardWidgetsPackageSurfaceTests(SimpleTestCase):
    def test_every_legacy_name_is_the_owning_module_object(self):
        for name, module in OWNERS.items():
            with self.subTest(name=name):
                self.assertTrue(hasattr(widgets, name))
                self.assertIs(getattr(widgets, name), getattr(module, name))

    def test_registry_order_is_pinned(self):
        self.assertEqual(list(registry._registry), EXPECTED_ORDER)
        self.assertEqual([w.widget_id for w in widgets.get_registered_widgets()], EXPECTED_ORDER)
        self.assertEqual([w.widget_id for w in widgets.BUILTIN_WIDGET_ORDER], EXPECTED_ORDER)

    def test_lookup_returns_registered_class(self):
        self.assertIs(widgets.get_widget("note"), general.NoteWidget)
        self.assertIsNone(widgets.get_widget("missing"))

    def test_object_count_choices_live_with_their_consumers(self):
        self.assertIs(widgets.OBJECT_COUNT_MODEL_CHOICES, general.OBJECT_COUNT_MODEL_CHOICES)

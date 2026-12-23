"""Keyboard-driven command palette data endpoint.

Returns permission- and tenant-scoped quick actions, navigation entries,
workspace switching items, and live global search results for the modal
command palette (Ctrl/Cmd+K).
"""

from urllib.parse import urlencode

from django.conf import settings
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import JsonResponse
from django.urls import reverse
from django.utils.module_loading import import_string
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy
from django.views import View

from core.tenant_scope import accessible_tenant_ids, tenant_model

MAX_SEARCH_ITEMS_PER_MODEL = 5
MAX_SEARCH_ITEMS = 15
MAX_FILTERED_TENANTS = 8

QUICK_ACTION_SPECS = (
    {
        "id": "action-new-asset",
        "title": _lazy("New Asset"),
        "subtitle": _lazy("Create a new asset"),
        "icon": "mdi-plus",
        "url_name": "assets:asset_create",
        "permission": "assets.add_asset",
        "action": "navigate",
        "keywords": ("create", "add", "new", "asset", "hardware"),
    },
    {
        "id": "action-new-asset-holder",
        "title": _lazy("New Asset Holder"),
        "subtitle": _lazy("Create a new asset holder"),
        "icon": "mdi-account-plus-outline",
        "url_name": "organization:assetholder_create",
        "permission": "organization.add_assetholder",
        "action": "navigate",
        "keywords": ("create", "add", "new", "asset holder", "person", "user"),
    },
    {
        "id": "action-new-location",
        "title": _lazy("New Location"),
        "subtitle": _lazy("Create a new location"),
        "icon": "mdi-map-marker-plus-outline",
        "url_name": "organization:location_create",
        "permission": "organization.add_location",
        "action": "navigate",
        "keywords": ("create", "add", "new", "location", "site"),
    },
    {
        "id": "action-new-license",
        "title": _lazy("New License"),
        "subtitle": _lazy("Create a new software license"),
        "icon": "mdi-key-plus",
        "url_name": "licenses:license_create",
        "permission": "licenses.add_license",
        "action": "navigate",
        "keywords": ("create", "add", "new", "license", "software"),
    },
    {
        "id": "action-new-subscription",
        "title": _lazy("New Subscription"),
        "subtitle": _lazy("Create a new subscription"),
        "icon": "mdi-card-plus-outline",
        "url_name": "subscriptions:subscription_create",
        "permission": "subscriptions.add_subscription",
        "action": "navigate",
        "keywords": ("create", "add", "new", "subscription", "saas"),
    },
    {
        "id": "action-open-scanner",
        "title": _lazy("Open Barcode / QR Scanner"),
        "subtitle": _lazy("Scan a barcode or QR code to find an asset"),
        "icon": "mdi-barcode-scan",
        "url_name": None,
        "permission": "assets.view_asset",
        "action": "open-scanner",
        "keywords": ("open", "scanner", "scan", "barcode", "qr", "camera"),
    },
    {
        "id": "action-bulk-checkin-scan",
        "title": _lazy("Bulk Check-In Scanner"),
        "subtitle": _lazy("Scan assets to check them in"),
        "icon": "mdi-inbox-arrow-down-outline",
        "url_name": "assets:asset_bulk_checkin_scan",
        "permission": "assets.change_asset",
        "action": "navigate",
        "keywords": ("bulk", "checkin", "check in", "scan", "scanner", "return"),
    },
    {
        "id": "action-bulk-checkout-scan",
        "title": _lazy("Bulk Check-Out Scanner"),
        "subtitle": _lazy("Scan assets to check them out"),
        "icon": "mdi-logout",
        "url_name": "assets:asset_bulk_checkout_scan",
        "permission": "assets.change_asset",
        "action": "navigate",
        "keywords": ("bulk", "checkout", "check out", "scan", "scanner", "deploy"),
    },
    {
        "id": "action-offboarding",
        "title": _lazy("Offboarding / Asset Holders"),
        "subtitle": _lazy("View asset holders and manage offboarding"),
        "icon": "mdi-account-arrow-right-outline",
        "url_name": "organization:assetholder_list",
        "permission": "organization.view_assetholder",
        "action": "navigate",
        "keywords": ("offboarding", "offboard", "asset holders", "asset holder", "holders", "people"),
    },
)

NAVIGATION_SPECS = (
    {
        "id": "nav-dashboard",
        "title": _lazy("Dashboard"),
        "subtitle": _lazy("Go to the dashboard"),
        "icon": "mdi-view-dashboard-outline",
        "url_name": "dashboard",
        "permission": None,
        "keywords": ("home", "overview", "dashboard"),
    },
    {
        "id": "nav-assets",
        "title": _lazy("Assets"),
        "subtitle": _lazy("Browse assets"),
        "icon": "mdi-server",
        "url_name": "assets:asset_list",
        "permission": "assets.view_asset",
        "keywords": ("asset", "assets", "hardware", "inventory"),
    },
    {
        "id": "nav-asset-holders",
        "title": _lazy("Asset Holders"),
        "subtitle": _lazy("View asset holders"),
        "icon": "mdi-account-group-outline",
        "url_name": "organization:assetholder_list",
        "permission": "organization.view_assetholder",
        "keywords": ("asset holders", "asset holder", "holders", "people"),
    },
    {
        "id": "nav-locations",
        "title": _lazy("Locations"),
        "subtitle": _lazy("Browse locations"),
        "icon": "mdi-map-marker-outline",
        "url_name": "organization:location_list",
        "permission": "organization.view_location",
        "keywords": ("location", "locations", "sites", "site"),
    },
    {
        "id": "nav-licenses",
        "title": _lazy("Licenses"),
        "subtitle": _lazy("Browse licenses"),
        "icon": "mdi-key-outline",
        "url_name": "licenses:license_list",
        "permission": "licenses.view_license",
        "keywords": ("license", "licenses", "software", "seats"),
    },
    {
        "id": "nav-subscriptions",
        "title": _lazy("Subscriptions"),
        "subtitle": _lazy("Browse subscriptions"),
        "icon": "mdi-card-account-details-outline",
        "url_name": "subscriptions:subscription_list",
        "permission": "subscriptions.view_subscription",
        "keywords": ("subscription", "subscriptions", "saas"),
    },
    {
        "id": "nav-custody-receipts",
        "title": _lazy("Custody Receipts"),
        "subtitle": _lazy("View custody receipts"),
        "icon": "mdi-clipboard-text-outline",
        "url_name": "compliance:custodyreceipt_list",
        "permission": "compliance.view_custodyreceipt",
        "keywords": ("custody", "receipt", "receipts", "compliance"),
    },
    {
        "id": "nav-changelog",
        "title": _lazy("Changelog"),
        "subtitle": _lazy("View object change history"),
        "icon": "mdi-history",
        "url_name": "objectchange_list",
        "permission": "core.view_objectchange",
        "keywords": ("changelog", "change", "changes", "history", "audit"),
    },
)


def _has_permission(user, permission, active_tenant):
    if permission is None:
        return True
    if active_tenant is not None:
        return user.has_perm(permission, obj=active_tenant)
    return user.has_perm(permission)


def _matches(query, *values):
    if not query:
        return True
    haystack = " ".join(str(value) for value in values if value not in (None, "")).casefold()
    return all(token in haystack for token in query.casefold().split())


def _build_spec_items(request, specs, query):
    user = request.user
    active_tenant = getattr(request, "active_tenant", None)
    items = []
    for spec in specs:
        if not _has_permission(user, spec.get("permission"), active_tenant):
            continue
        title = str(spec["title"])
        subtitle = str(spec["subtitle"])
        if not _matches(query, title, subtitle, *spec.get("keywords", ())):
            continue
        url = reverse(spec["url_name"]) if spec.get("url_name") else ""
        items.append(
            {
                "id": spec["id"],
                "title": title,
                "subtitle": subtitle,
                "icon": spec["icon"],
                "url": url,
                "action": spec.get("action", "navigate"),
            }
        )
    return items


def _build_tenant_items(request, query):
    accessible_ids = accessible_tenant_ids(request.user)
    if len(accessible_ids) <= 1:
        return []

    Tenant = tenant_model()
    # unscoped-objects: workspace switching must list every accessible tenant regardless of the active scope
    tenants = list(Tenant.objects.filter(pk__in=accessible_ids).order_by("name"))

    items = []
    for tenant in tenants:
        title = str(tenant.name)
        subtitle = _("Switch tenant")
        if not _matches(query, title, subtitle, getattr(tenant, "slug", ""), tenant.pk):
            continue
        items.append(
            {
                "id": f"tenant-{tenant.pk}",
                "title": title,
                "subtitle": subtitle,
                "icon": "mdi-briefcase-outline",
                "url": f"?switch_tenant={tenant.pk}",
                "action": "navigate",
            }
        )
        if query and len(items) >= MAX_FILTERED_TENANTS:
            break
    return items


def _build_search_items(request, query):
    if len(query) < 2:
        return []

    backend_class = import_string(settings.SEARCH_BACKEND)
    results = backend_class().search(query, user=request.user) or {}

    items = []
    for model, data in results.items():
        queryset = data.get("queryset") if isinstance(data, dict) else None
        if queryset is None:
            continue
        model_item_count = 0
        for obj in queryset:
            if model_item_count >= MAX_SEARCH_ITEMS_PER_MODEL or len(items) >= MAX_SEARCH_ITEMS:
                break
            items.append(
                {
                    "id": f"search-{model._meta.app_label}-{model._meta.model_name}-{obj.pk}",
                    "title": str(obj),
                    "subtitle": str(model._meta.verbose_name).title(),
                    "icon": "mdi-magnify",
                    "url": obj.get_absolute_url(),
                    "action": "navigate",
                }
            )
            model_item_count += 1
        if len(items) >= MAX_SEARCH_ITEMS:
            break

    view_all_url = f"{reverse('search')}?{urlencode({'q': query})}"
    items.append(
        {
            "id": "search-view-all",
            "title": _("View all search results for '%(query)s'") % {"query": query},
            "subtitle": _("Global search"),
            "icon": "mdi-magnify",
            "url": view_all_url,
            "action": "navigate",
        }
    )
    return items


class CommandPaletteView(LoginRequiredMixin, View):
    http_method_names = ["get"]

    def get(self, request, *args, **kwargs):
        query = request.GET.get("q", "").strip()
        groups = []

        actions = _build_spec_items(request, QUICK_ACTION_SPECS, query)
        if actions:
            groups.append({"id": "actions", "label": _("Quick Actions"), "items": actions})

        navigation = _build_spec_items(request, NAVIGATION_SPECS, query)
        if navigation:
            groups.append({"id": "navigation", "label": _("Navigation"), "items": navigation})

        tenants = _build_tenant_items(request, query)
        if tenants:
            groups.append({"id": "tenants", "label": _("Switch Tenant"), "items": tenants})

        search_items = _build_search_items(request, query)
        if search_items:
            groups.append({"id": "search", "label": _("Search Results"), "items": search_items})

        return JsonResponse({"query": query, "groups": groups})

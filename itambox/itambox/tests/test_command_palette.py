from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from assets.models import Asset, AssetType, Manufacturer, StatusLabel
from core.tests.mixins import grant
from organization.models import Role, Tenant

User = get_user_model()


class CommandPaletteTestMixin:
    def create_tenant(self, name, slug):
        return Tenant.objects.create(name=name, slug=slug)

    def create_member(self, username, tenant, permissions, role_name=None):
        user = User.objects.create_user(username=username, password="pw")
        role = Role.objects.create(
            tenant=tenant,
            name=role_name or f"{username} role",
            permissions=list(permissions),
        )
        grant(user, tenant, role)
        return user

    def add_tenant_access(self, user, tenant, permissions=(), role_name=None):
        role = Role.objects.create(
            tenant=tenant,
            name=role_name or f"{tenant.slug} {user.username} role",
            permissions=list(permissions),
        )
        grant(user, tenant, role)

    def login_to_tenant(self, user, tenant):
        self.client.force_login(user)
        session = self.client.session
        session["active_tenant_id"] = tenant.pk
        session.save()

    def get_palette(self, query=None):
        url = reverse("extras:command_palette")
        params = {} if query is None else {"q": query}
        response = self.client.get(url, params)
        self.assertEqual(response.status_code, 200)
        return response.json()

    def groups_by_id(self, data):
        return {group["id"]: group for group in data["groups"]}

    @staticmethod
    def item_ids(group):
        return {item["id"] for item in group["items"]}

    @staticmethod
    def item_titles(group):
        return {item["title"] for item in group["items"]}


class CommandPaletteAccessTests(TestCase):
    def test_anonymous_user_is_redirected_to_login(self):
        response = self.client.get(reverse("extras:command_palette"))

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response["Location"])


class CommandPalettePermissionTests(CommandPaletteTestMixin, TestCase):
    def setUp(self):
        self.tenant = self.create_tenant("Palette Tenant", "palette-tenant")
        self.other_tenant = self.create_tenant("Other Palette Tenant", "other-palette-tenant")

    def test_read_only_user_sees_only_permitted_actions_and_navigation(self):
        user = self.create_member("palette-readonly", self.tenant, ["assets.view_asset"])
        self.login_to_tenant(user, self.tenant)

        data = self.get_palette()
        groups = self.groups_by_id(data)

        action_ids = self.item_ids(groups["actions"])
        self.assertIn("action-open-scanner", action_ids)
        self.assertNotIn("action-new-asset", action_ids)
        self.assertNotIn("action-bulk-checkin-scan", action_ids)
        self.assertNotIn("action-bulk-checkout-scan", action_ids)
        self.assertNotIn("action-offboarding", action_ids)

        nav_ids = self.item_ids(groups["navigation"])
        self.assertIn("nav-dashboard", nav_ids)
        self.assertIn("nav-assets", nav_ids)
        self.assertNotIn("nav-asset-holders", nav_ids)
        self.assertNotIn("nav-locations", nav_ids)
        self.assertNotIn("nav-licenses", nav_ids)
        self.assertNotIn("nav-subscriptions", nav_ids)
        self.assertNotIn("nav-custody-receipts", nav_ids)
        self.assertNotIn("nav-changelog", nav_ids)

        # Only one accessible tenant: the Switch Tenant group must be omitted.
        self.assertNotIn("tenants", groups)

    def test_permitted_user_sees_all_actions_and_navigation(self):
        permissions = [
            "assets.add_asset",
            "assets.change_asset",
            "assets.view_asset",
            "organization.add_assetholder",
            "organization.view_assetholder",
            "organization.add_location",
            "organization.view_location",
            "licenses.add_license",
            "licenses.view_license",
            "subscriptions.add_subscription",
            "subscriptions.view_subscription",
            "compliance.view_custodyreceipt",
            "core.view_objectchange",
        ]
        user = self.create_member("palette-admin", self.tenant, permissions)
        self.login_to_tenant(user, self.tenant)

        data = self.get_palette()
        groups = self.groups_by_id(data)

        self.assertEqual(
            self.item_ids(groups["actions"]),
            {
                "action-new-asset",
                "action-new-asset-holder",
                "action-new-location",
                "action-new-license",
                "action-new-subscription",
                "action-open-scanner",
                "action-bulk-checkin-scan",
                "action-bulk-checkout-scan",
                "action-offboarding",
            },
        )
        self.assertEqual(
            self.item_ids(groups["navigation"]),
            {
                "nav-dashboard",
                "nav-assets",
                "nav-asset-holders",
                "nav-locations",
                "nav-licenses",
                "nav-subscriptions",
                "nav-custody-receipts",
                "nav-changelog",
            },
        )

        items = {item["id"]: item for item in groups["actions"]["items"]}
        self.assertEqual(items["action-new-asset"]["url"], reverse("assets:asset_create"))
        self.assertEqual(items["action-open-scanner"]["url"], "")
        self.assertEqual(items["action-open-scanner"]["action"], "open-scanner")

    def test_query_filter_narrows_actions_and_navigation_case_insensitively(self):
        permissions = [
            "assets.add_asset",
            "assets.change_asset",
            "assets.view_asset",
            "organization.add_assetholder",
            "organization.view_assetholder",
            "licenses.add_license",
            "licenses.view_license",
            "core.view_objectchange",
        ]
        user = self.create_member("palette-filter", self.tenant, permissions)
        self.login_to_tenant(user, self.tenant)

        data = self.get_palette("NEW ASSET")
        groups = self.groups_by_id(data)
        action_ids = self.item_ids(groups["actions"])
        self.assertIn("action-new-asset", action_ids)
        self.assertIn("action-new-asset-holder", action_ids)
        self.assertNotIn("action-bulk-checkin-scan", action_ids)
        self.assertNotIn("nav-licenses", self.item_ids(groups.get("navigation", {"items": []})))

        data = self.get_palette("changelog")
        groups = self.groups_by_id(data)
        self.assertNotIn("actions", groups)
        self.assertEqual(self.item_ids(groups["navigation"]), {"nav-changelog"})

    def test_rendered_page_includes_command_palette_modal(self):
        user = self.create_member("palette-page", self.tenant, ["assets.view_asset"])
        self.login_to_tenant(user, self.tenant)

        response = self.client.get(reverse("dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="command-palette-modal"')
        self.assertContains(response, f'data-palette-url="{reverse("extras:command_palette")}"')
        self.assertContains(response, 'id="command-palette-input"')
        self.assertContains(response, 'id="command-palette-results"')
        self.assertContains(response, 'role="combobox"')
        self.assertContains(response, 'role="listbox"')


class CommandPaletteTenantTests(CommandPaletteTestMixin, TestCase):
    def setUp(self):
        self.tenant_a = self.create_tenant("Alpha Workspace", "alpha-workspace")
        self.tenant_b = self.create_tenant("Beta Workspace", "beta-workspace")
        self.tenant_c = self.create_tenant("Gamma Hidden", "gamma-hidden")

    def test_switch_tenant_lists_only_accessible_tenants(self):
        user = self.create_member("palette-multi", self.tenant_a, ["assets.view_asset"])
        self.add_tenant_access(user, self.tenant_b, ["assets.view_asset"])
        self.login_to_tenant(user, self.tenant_a)

        data = self.get_palette()
        groups = self.groups_by_id(data)
        tenant_items = groups["tenants"]["items"]
        titles = {item["title"] for item in tenant_items}

        self.assertEqual(titles, {"Alpha Workspace", "Beta Workspace"})
        self.assertNotIn("Gamma Hidden", titles)
        self.assertNotIn(f"?switch_tenant={self.tenant_c.pk}", {item["url"] for item in tenant_items})
        self.assertEqual(
            {item["url"] for item in tenant_items},
            {f"?switch_tenant={self.tenant_a.pk}", f"?switch_tenant={self.tenant_b.pk}"},
        )

    def test_switch_tenant_is_omitted_for_single_accessible_tenant(self):
        user = self.create_member("palette-single", self.tenant_a, ["assets.view_asset"])
        self.login_to_tenant(user, self.tenant_a)

        groups = self.groups_by_id(self.get_palette())

        self.assertNotIn("tenants", groups)

    def test_filtered_tenant_matches_are_limited_to_eight(self):
        user = self.create_member("palette-many", self.tenant_a, ["assets.view_asset"])
        for index in range(8):
            tenant = self.create_tenant(f"Switch Tenant {index}", f"switch-tenant-{index}")
            self.add_tenant_access(user, tenant, ["assets.view_asset"])
        self.login_to_tenant(user, self.tenant_a)

        groups = self.groups_by_id(self.get_palette("Switch Tenant"))

        self.assertEqual(len(groups["tenants"]["items"]), 8)


class CommandPaletteSearchTests(CommandPaletteTestMixin, TestCase):
    def setUp(self):
        self.tenant_a = self.create_tenant("Search Tenant A", "search-tenant-a")
        self.tenant_b = self.create_tenant("Search Tenant B", "search-tenant-b")
        self.user = self.create_member("palette-search", self.tenant_a, ["assets.view_asset"])
        self.login_to_tenant(self.user, self.tenant_a)

        mfr = Manufacturer.objects.create(name="Palette Maker", slug="palette-maker")
        asset_type = AssetType.objects.create(manufacturer=mfr, model="Palette Model")
        status = StatusLabel.objects.create(
            name="Palette Active",
            slug="palette-active",
            type=StatusLabel.TYPE_DEPLOYABLE,
        )
        self.asset_a = Asset.objects.create(
            name="Visible Palette Asset",
            asset_tag="PALETTEA123",
            asset_type=asset_type,
            status=status,
            tenant=self.tenant_a,
        )
        self.asset_b = Asset.objects.create(
            name="Hidden Palette Asset",
            asset_tag="PALETTEB999",
            asset_type=asset_type,
            status=status,
            tenant=self.tenant_b,
        )

    def test_live_search_returns_matching_tenant_scoped_assets(self):
        data = self.get_palette("PALETTEA123")
        groups = self.groups_by_id(data)

        self.assertIn("search", groups)
        titles = self.item_titles(groups["search"])
        self.assertTrue(any("Visible Palette Asset" in title for title in titles))
        self.assertFalse(any("Hidden Palette Asset" in title for title in titles))

        item_urls = {item["url"] for item in groups["search"]["items"]}
        self.assertIn(self.asset_a.get_absolute_url(), item_urls)
        self.assertNotIn(self.asset_b.get_absolute_url(), item_urls)

        view_all_titles = [item["title"] for item in groups["search"]["items"] if item["id"] == "search-view-all"]
        self.assertEqual(view_all_titles, ["View all search results for 'PALETTEA123'"])
        view_all = next(item for item in groups["search"]["items"] if item["id"] == "search-view-all")
        self.assertEqual(view_all["url"], f"{reverse('search')}?q=PALETTEA123")

    def test_live_search_never_leaks_other_tenant_objects(self):
        data = self.get_palette("PALETTEB999")
        groups = self.groups_by_id(data)

        # The search group still offers the global-search link, but no object
        # from tenant B may appear in its results.
        if "search" in groups:
            titles = self.item_titles(groups["search"])
            self.assertFalse(any("Hidden Palette Asset" in title for title in titles))
            urls = {item["url"] for item in groups["search"]["items"]}
            self.assertNotIn(self.asset_b.get_absolute_url(), urls)

    def test_short_query_omits_search_group(self):
        data = self.get_palette("a")
        groups = self.groups_by_id(data)

        self.assertNotIn("search", groups)

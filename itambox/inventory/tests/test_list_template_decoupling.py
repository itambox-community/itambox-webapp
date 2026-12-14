"""Part of #1164: inventory tabs and the bulk check-out modal live in an inventory-owned list template."""

from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from organization.models import Tenant

User = get_user_model()

GENERIC_LIST_TEMPLATE = Path(settings.BASE_DIR) / "templates" / "generic" / "object_list.html"

CATALOG_ROUTES = ("component", "accessory", "consumable")
TAB_ROUTES = {
    "component": ("component_list", "componentstock_list", "componentallocation_list"),
    "accessory": ("accessory_list", "accessorystock_list", "accessoryassignment_list"),
    "consumable": ("consumable_list", "consumablestock_list", "consumableassignment_list"),
}
MODAL_ROUTES = {
    "component_list",
    "componentstock_list",
    "accessory_list",
    "accessorystock_list",
    "consumable_list",
    "consumablestock_list",
}


class GenericListTemplateIsDomainAgnosticTests(TestCase):
    def test_generic_template_has_no_inventory_references(self):
        text = GENERIC_LIST_TEMPLATE.read_text(encoding="utf-8").lower()
        for needle in ("inventory", "component", "accessory", "consumable", "bulk-checkout-inventory-modal"):
            self.assertNotIn(needle, text)


class InventoryListTemplateTests(TestCase):
    def setUp(self):
        User.objects.create_user(username="invlist", password="pw", is_staff=True, is_superuser=True)
        self.client.login(username="invlist", password="pw")
        tenant = Tenant.objects.create(name="Inv List Tenant", slug="inv-list-tenant")
        session = self.client.session
        session["active_tenant_id"] = tenant.pk
        session.save()

    def test_every_list_view_uses_inventory_template_with_tabs(self):
        for family, names in TAB_ROUTES.items():
            for name in names:
                with self.subTest(route=name):
                    url = reverse("inventory:%s" % name)
                    response = self.client.get(url)
                    self.assertEqual(response.status_code, 200)
                    self.assertTemplateUsed(response, "inventory/inventory_list.html")
                    self.assertTemplateUsed(response, "generic/object_list.html")
                    body = response.content.decode()
                    self.assertIn("card-header-tabs", body)
                    for tab in names:
                        self.assertIn('href="%s"' % reverse("inventory:%s" % tab), body)

    def test_bulk_checkout_modal_only_on_catalog_and_stock_lists(self):
        for names in TAB_ROUTES.values():
            for name in names:
                with self.subTest(route=name):
                    body = self.client.get(reverse("inventory:%s" % name)).content.decode()
                    if name in MODAL_ROUTES:
                        self.assertIn('id="bulk-checkout-inventory-modal"', body)
                    else:
                        self.assertNotIn('id="bulk-checkout-inventory-modal"', body)

    def test_from_location_field_only_on_catalog_lists(self):
        for family, names in TAB_ROUTES.items():
            with self.subTest(family=family):
                catalog = self.client.get(reverse("inventory:%s" % names[0])).content.decode()
                stock = self.client.get(reverse("inventory:%s" % names[1])).content.decode()
                self.assertIn('id="bulk-checkout-from-location"', catalog)
                self.assertNotIn('id="bulk-checkout-from-location"', stock)

    def test_htmx_partial_does_not_render_tabs_or_modal(self):
        response = self.client.get(reverse("inventory:component_list"), HTTP_HX_REQUEST="true")
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertNotIn("card-header-tabs", body)
        self.assertNotIn('id="bulk-checkout-inventory-modal"', body)

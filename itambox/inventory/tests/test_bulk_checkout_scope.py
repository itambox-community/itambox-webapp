"""Bulk checkout resolves targets inside the active scope and isolates items."""

from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from assets.models import Category, Manufacturer
from core.tests.mixins import TenantTestMixin
from inventory.models import Consumable, ConsumableAssignment, ConsumableStock
from organization.models import AssetHolder, Location, Site, Tenant


class BulkCheckoutScopeTests(TenantTestMixin, TestCase):
    def setUp(self):
        self.setup_tenant_context(name="Bulk Scope A", slug="bulk-scope-a")
        self.tenant_role.permissions = [
            "inventory.view_consumable",
            "inventory.change_consumable",
            "inventory.checkout_consumable",
            "inventory.add_consumableassignment",
            "inventory.view_consumablestock",
        ]
        self.tenant_role.save(update_fields=["permissions"])
        self.other = Tenant.objects.create(name="Bulk Scope B", slug="bulk-scope-b")
        mfr = Manufacturer.objects.create(name="Bulk mfr", slug="bulk-mfr")
        cat = Category.objects.create(name="Bulk cat", slug="bulk-cat", applies_to={"consumable": True})
        site = Site.objects.create(name="Bulk site", slug="bulk-site", tenant=self.tenant)
        self.loc = Location.objects.create(name="Bulk loc", slug="bulk-loc", site=site, tenant=self.tenant)
        other_site = Site.objects.create(name="Bulk site B", slug="bulk-site-b", tenant=self.other)
        self.other_loc = Location.objects.create(
            name="Bulk loc B", slug="bulk-loc-b", site=other_site, tenant=self.other
        )
        self.holder = AssetHolder.objects.create(first_name="In", last_name="Scope", upn="in.scope", tenant=self.tenant)
        self.other_holder = AssetHolder.objects.create(
            first_name="Out", last_name="Scope", upn="out.scope", tenant=self.other
        )
        self.items = []
        for n in (1, 2):
            item = Consumable.objects.create(name=f"Bulk toner {n}", manufacturer=mfr, category=cat, tenant=self.tenant)
            ConsumableStock.objects.create(consumable=item, location=self.loc, qty=10)
            self.items.append(item)
        self.url = reverse("inventory:inventory_bulk_checkout")
        self.client_login_to_tenant(self.tenant_user, self.tenant)

    def _post(self, **extra):
        data = {
            "model_name": "inventory.consumable",
            "pk": [i.pk for i in self.items],
            "assigned_holder": self.holder.pk,
            "qty": 1,
            "from_location": self.loc.pk,
        }
        data.update(extra)
        return self.client.post(self.url, data)

    def test_foreign_and_missing_targets_are_indistinguishable(self):
        foreign = self._post(assigned_holder=self.other_holder.pk)
        missing = self._post(assigned_holder=999999)
        self.assertEqual(foreign.status_code, missing.status_code)
        foreign_loc = self._post(from_location=self.other_loc.pk)
        missing_loc = self._post(from_location=999999)
        self.assertEqual(foreign_loc.status_code, missing_loc.status_code)
        self.assertEqual(ConsumableAssignment.objects.count(), 0)

    def test_in_scope_checkout_succeeds(self):
        self.assertEqual(self._post().status_code, 302)
        self.assertEqual(ConsumableAssignment.objects.count(), 2)

    def test_item_failure_does_not_poison_remaining_items(self):
        from django.db import DatabaseError

        from inventory.views import base_views

        real = base_views.checkout_inventory_item
        calls = {"n": 0}

        def flaky(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                from django.db import connection

                with connection.cursor() as cursor:
                    try:
                        cursor.execute("SELECT 1/0")
                    except DatabaseError:
                        raise
            return real(**kwargs)

        with patch.object(base_views, "checkout_inventory_item", side_effect=flaky):
            self._post()
        self.assertEqual(ConsumableAssignment.objects.count(), 1)

    def test_list_and_stock_list_scope_bulk_checkout_asset_holders(self):
        for url_name in ("inventory:consumable_list", "inventory:consumable_stock_list"):
            response = self.client.get(reverse(url_name))
            self.assertEqual(response.status_code, 200)
            holders = list(response.context["asset_holders"])
            self.assertIn(self.holder, holders)
            self.assertNotIn(self.other_holder, holders)

            partial = self.client.get(reverse(url_name), HTTP_HX_REQUEST="true")
            self.assertEqual(partial.status_code, 200)
            self.assertNotIn("asset_holders", partial.context)

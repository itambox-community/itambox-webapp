"""Low-stock double counting and explicit attachment parent scoping."""

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.contrib.sessions.middleware import SessionMiddleware
from django.http import Http404
from django.test import RequestFactory, TestCase

from assets.models import Manufacturer
from core.tests.mixins import TenantTestMixin
from extras.attachment_views import _attachment_parent_for_change
from extras.dashboard.widgets import LowStockWidget
from inventory.models import (
    Accessory,
    AccessoryAssignment,
    AccessoryStock,
    Consumable,
    ConsumableAssignment,
    ConsumableStock,
)
from inventory.tests.factories import create_assignment_fixture
from itambox.middleware import set_current_user
from organization.models import AssetHolder, Location, Site, Tenant

User = get_user_model()


class LowStockNoDoubleCountTests(TenantTestMixin, TestCase):
    def setUp(self):
        self.setup_tenant_context(name="Low A", slug="low-a")
        self.tenant_role.permissions = ["inventory.view_accessory", "inventory.view_consumable"]
        self.tenant_role.save(update_fields=["permissions"])
        self.mfr = Manufacturer.objects.create(name="Low mfr", slug="low-mfr")
        site = Site.objects.create(name="Low site", slug="low-site", tenant=self.tenant)
        self.loc = Location.objects.create(name="Low loc", slug="low-loc", site=site, tenant=self.tenant)
        self.holder = AssetHolder.objects.create(first_name="L", last_name="H", upn="l.h", tenant=self.tenant)

    def _context(self):
        self.set_active_tenant(self.tenant, self.tenant_membership)
        set_current_user(self.tenant_user)
        request = RequestFactory().get("/")
        request.user = self.tenant_user
        SessionMiddleware(lambda r: None).process_request(request)
        request.session["active_tenant_id"] = self.tenant.pk
        request.active_tenant = self.tenant
        return LowStockWidget().get_context(request)

    def test_stock_backed_accessory_checkout_is_not_subtracted_twice(self):
        acc = Accessory.objects.create(name="Stock backed", manufacturer=self.mfr, min_qty=5, tenant=self.tenant)
        # 8 on hand; the stock-backed checkout of 3 decrements Stock.qty to 5 on save.
        AccessoryStock.objects.create(accessory=acc, location=self.loc, qty=8)
        create_assignment_fixture(
            AccessoryAssignment, accessory=acc, assigned_holder=self.holder, qty=3, from_location=self.loc
        )
        self.assertEqual(self._context()["low_stock_accessory_count"], 0)

    def test_target_only_accessory_assignment_still_counts(self):
        acc = Accessory.objects.create(name="Target only", manufacturer=self.mfr, min_qty=5, tenant=self.tenant)
        AccessoryStock.objects.create(accessory=acc, location=self.loc, qty=10)
        create_assignment_fixture(AccessoryAssignment, accessory=acc, assigned_holder=self.holder, qty=8)
        context = self._context()
        self.assertEqual(context["low_stock_accessory_count"], 1)
        self.assertEqual(context["low_stock_accessories"][0].available, 2)

    def test_stock_backed_consumable_checkout_is_not_subtracted_twice(self):
        con = Consumable.objects.create(name="Stock toner", manufacturer=self.mfr, min_qty=3, tenant=self.tenant)
        ConsumableStock.objects.create(consumable=con, location=self.loc, qty=5)
        create_assignment_fixture(
            ConsumableAssignment, consumable=con, assigned_holder=self.holder, qty=2, from_location=self.loc
        )
        ConsumableStock.objects.get(consumable=con).refresh_from_db()
        self.assertEqual(ConsumableStock.objects.get(consumable=con).qty, 3)
        self.assertEqual(self._context()["low_stock_consumable_count"], 0)


class AttachmentParentScopeTests(TenantTestMixin, TestCase):
    def setUp(self):
        self.setup_tenant_context(name="Att A", slug="att-a")
        self.tenant_role.permissions = ["organization.change_assetholder"]
        self.tenant_role.save(update_fields=["permissions"])
        self.other = Tenant.objects.create(name="Att B", slug="att-b")
        self.own = AssetHolder.objects.create(first_name="O", last_name="W", upn="o.w", tenant=self.tenant)
        self.foreign = AssetHolder.objects.create(first_name="F", last_name="N", upn="f.n", tenant=self.other)

    def test_parent_outside_scope_is_not_resolved(self):
        self.set_active_tenant(self.tenant, self.tenant_membership)
        set_current_user(self.tenant_user)
        request = RequestFactory().post("/")
        request.user = self.tenant_user
        own = _attachment_parent_for_change(request, ContentType.objects.get_for_model(AssetHolder), self.own.pk)
        self.assertEqual(own.pk, self.own.pk)
        with self.assertRaises(Http404):
            _attachment_parent_for_change(request, ContentType.objects.get_for_model(AssetHolder), self.foreign.pk)

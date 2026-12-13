"""PO line writes hold the owning tenant's change permission under aggregate scopes."""

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from assets.models import AssetType, Manufacturer, Supplier
from core.tests.mixins import grant
from organization.models import Location, Membership, Role, Site, Tenant, TenantGroup
from procurement.models import PurchaseOrder, PurchaseOrderLine

User = get_user_model()


class PurchaseOrderLineWriteScopeTests(TestCase):
    def setUp(self):
        self.group = TenantGroup.objects.create(name="Line Group", slug="line-group")
        self.tenant_a = Tenant.objects.create(name="Line A", slug="line-a", group=self.group)
        self.tenant_b = Tenant.objects.create(name="Line B", slug="line-b", group=self.group)
        self.user = User.objects.create_user(username="line_scope_user", password="password123")
        role_a = Role.objects.create(
            tenant=self.tenant_a,
            name="PO writer",
            permissions=["procurement.view_purchaseorder", "procurement.change_purchaseorder"],
        )
        role_b = Role.objects.create(
            tenant=self.tenant_b, name="PO reader", permissions=["procurement.view_purchaseorder"]
        )
        grant(self.user, self.tenant_a, role_a)
        grant(self.user, self.tenant_b, role_b)
        self.assertEqual(Membership.objects.filter(user=self.user).count(), 2)
        site = Site.objects.create(name="Line Site", slug="line-site")
        supplier = Supplier.objects.create(name="Line Supplier", slug="line-supplier")
        manufacturer = Manufacturer.objects.create(name="Line Mfr", slug="line-mfr")
        self.asset_type = AssetType.objects.create(manufacturer=manufacturer, model="Line Model", slug="line-model")
        self.po_a = self._po(self.tenant_a, "PO-LINE-A", site, supplier)
        self.po_b = self._po(self.tenant_b, "PO-LINE-B", site, supplier)
        self.line_a = self._line(self.po_a)
        self.line_b = self._line(self.po_b)

    def _po(self, tenant, number, site, supplier):
        location = Location.objects.create(name=f"Loc {number}", slug=f"loc-{number.lower()}", site=site, tenant=tenant)
        return PurchaseOrder.objects.create(
            tenant=tenant, order_number=number, supplier=supplier, destination_location=location, created_by=self.user
        )

    def _line(self, po):
        return PurchaseOrderLine.objects.create(
            tenant=po.tenant, purchase_order=po, asset_type=self.asset_type, qty_ordered=1
        )

    def _activate(self, kind):
        self.client.force_login(self.user)
        session = self.client.session
        for key in ("active_tenant_id", "active_tenant_group_id", "active_all_accessible"):
            session.pop(key, None)
        if kind == "group":
            session["active_tenant_group_id"] = self.group.pk
        elif kind == "all":
            session["active_all_accessible"] = True
        else:
            session["active_tenant_id"] = kind.pk
        session.save()

    def _add(self, po):
        return self.client.post(
            reverse("procurement:purchaseorderline_add", kwargs={"po_pk": po.pk}),
            {"item_category": "asset_type", "asset_type": self.asset_type.pk, "qty_ordered": 2},
        )

    def _edit(self, line):
        return self.client.post(
            reverse("procurement:purchaseorderline_edit", kwargs={"pk": line.pk}),
            {"qty_ordered": 7, "unit_price": "3.50"},
        )

    def test_add_line_denied_on_read_only_tenant_in_aggregate_scopes(self):
        for kind in ("group", "all"):
            with self.subTest(scope=kind):
                self._activate(kind)
                response = self._add(self.po_b)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(self.po_b.lines.count(), 1)
                self.assertEqual(
                    self.client.get(
                        reverse("procurement:purchaseorderline_add", kwargs={"po_pk": self.po_b.pk})
                    ).status_code,
                    403,
                )

    def test_edit_line_denied_on_read_only_tenant_in_aggregate_scopes(self):
        for kind in ("group", "all"):
            with self.subTest(scope=kind):
                self._activate(kind)
                self.assertEqual(self._edit(self.line_b).status_code, 403)
                self.line_b.refresh_from_db()
                self.assertEqual(self.line_b.qty_ordered, 1)

    def test_add_and_edit_succeed_on_writable_tenant_in_every_scope(self):
        for kind in ("group", "all", self.tenant_a):
            with self.subTest(scope=getattr(kind, "slug", kind)):
                self._activate(kind)
                before = self.po_a.lines.count()
                self.assertIn(self._add(self.po_a).status_code, (200, 302))
                self.assertEqual(self.po_a.lines.count(), before + 1)
                self.assertIn(self._edit(self.line_a).status_code, (200, 302))
                self.line_a.refresh_from_db()
                self.assertEqual(self.line_a.qty_ordered, 7)
                self.line_a.qty_ordered = 1
                self.line_a.save()

    def test_single_tenant_scope_still_denies_read_only_tenant(self):
        self._activate(self.tenant_b)
        self.assertIn(self._add(self.po_b).status_code, (403, 404))
        self.assertEqual(self.po_b.lines.count(), 1)

    def test_non_draft_order_rejects_line_writes_under_lock(self):
        PurchaseOrder.objects.filter(pk=self.po_a.pk).update(status=PurchaseOrder.STATUS_APPROVED)
        self._activate(self.tenant_a)
        self.assertEqual(self._add(self.po_a).status_code, 302)
        self._edit(self.line_a)
        self.line_a.refresh_from_db()
        self.assertEqual(self.po_a.lines.count(), 1)
        self.assertEqual(self.line_a.qty_ordered, 1)

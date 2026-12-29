"""Query budgets for the supplier/manufacturer detail pages and the bulk
receive render (#1322).

Embedded detail tabs build their tables through ``RequestConfig``, which does
not run the shared ``BaseTable.configure`` prefetching, so each tab queryset
must load its own row relations. Before #1322 the supplier page grew +12
queries per related row (71 -> 143 for 2 -> 8 rows per tab), the manufacturer
page +25 (101 -> 253), and the bulk receive render +7 per request (38 -> 80).
The tab querysets now mirror their list-view counterparts.
"""

import datetime

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from model_bakery import baker

from assets.models import Asset, AssetMaintenance, AssetRole, AssetType, Manufacturer, StatusLabel, Supplier
from assets.models.requests import AssetRequest
from assets.models.tagsequence import AssetTagSequence
from core.tests.mixins import TenantTestMixin
from inventory.models import Accessory, Component, Consumable
from licenses.models import License
from organization.models import Location, Site
from software.models import InstalledSoftware, Software
from subscriptions.models import Subscription

SUPPLIER_PERMISSIONS = ["assets.view_supplier"]
MANUFACTURER_PERMISSIONS = ["assets.view_manufacturer"]
BULK_RECEIVE_PERMISSIONS = ["assets.view_assetrequest", "assets.fulfill_assetrequest"]

# Measured on the fixtures below: 48 queries at 2 rows per tab and 48 at 8
# (supplier), 52 -> 52 (manufacturer). Before #1322 the same pages cost 71
# queries at 2 rows per tab and 143 at 8 (supplier), 101 -> 253 (manufacturer).
SUPPLIER_DETAIL_QUERY_BUDGET = 52
MANUFACTURER_DETAIL_QUERY_BUDGET = 56

# Measured on the fixture below: 32 queries at 2 requests and 50 at 8. Each
# additional rendered form costs exactly three queries — the choice iteration
# of its status, location and supplier ModelChoiceFields. Django's
# ModelChoiceIterator falls back to a server-side cursor per form instance
# because every form owns its choice querysets; sharing them across forms is
# a framework-level change and is deliberately left open (see #1322). The
# allowance pins that growth so any additional per-form query fails here.
BULK_RECEIVE_BASE_QUERY_BUDGET = 36
BULK_RECEIVE_PER_FORM_QUERY_ALLOWANCE = 3


class _DetailPageFixture(TenantTestMixin, TestCase):
    """Shared fixture: one tenant with the relations the tabs render."""

    permissions = []

    def setUp(self):
        self.setup_tenant_context(name="Detail Budget", slug="detail-budget", permissions=self.permissions)
        self.set_active_tenant(self.tenant, self.tenant_membership)
        self.manufacturer = Manufacturer.objects.create(name="DB Mfr", slug="db-mfr")
        self.supplier = Supplier.objects.create(name="DB Supplier", slug="db-supplier")
        self.asset_type = AssetType.objects.create(manufacturer=self.manufacturer, model="DB Model", slug="db-model")
        self.role = AssetRole.objects.create(name="DB Role", slug="db-role")
        self.status = StatusLabel.objects.create(name="DB Deployable", slug="db-deployable", type="deployable")
        site = Site.objects.create(name="DB Site", slug="db-site")
        self.location = Location.objects.create(name="DB Loc", slug="db-loc", tenant=self.tenant, site=site)
        self.software = Software.objects.create(name="DB Software", manufacturer=self.manufacturer, tenant=self.tenant)
        self.created = 0
        self.client_login_to_tenant(self.tenant_user, self.tenant)

    def _add_asset(self, index, **kwargs):
        kwargs.setdefault("asset_type", self.asset_type)
        return Asset.objects.create(
            name=f"DB Asset {index}",
            asset_tag=f"DB-{index}",
            asset_role=self.role,
            status=self.status,
            tenant=self.tenant,
            location=self.location,
            **kwargs,
        )

    def _count_get(self, url):
        # Warm per-process caches so the budget measures the page, not which test ran first.
        self.assertEqual(self.client.get(url).status_code, 200)
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return len(ctx.captured_queries), response


class SupplierDetailQueryCountTests(_DetailPageFixture):
    permissions = SUPPLIER_PERMISSIONS

    def _add_rows(self, total):
        """Add one row per supplier tab: asset, accessory, maintenance, license, subscription."""
        while self.created < total:
            index = self.created
            self.created += 1
            asset = self._add_asset(index, supplier=self.supplier)
            baker.make(Accessory, name=f"DB Accessory {index}", supplier=self.supplier, tenant=self.tenant)
            baker.make(AssetMaintenance, asset=asset, supplier=self.supplier, start_date=datetime.date.today())
            baker.make(
                License,
                name=f"DB License {index}",
                software=self.software,
                tenant=self.tenant,
                seats=5,
                supplier=self.supplier,
            )
            baker.make(Subscription, name=f"DB Subscription {index}", supplier=self.supplier, tenant=self.tenant)

    def test_detail_query_count_does_not_grow_with_rows(self):
        url = reverse("assets:supplier_detail", kwargs={"pk": self.supplier.pk})
        self._add_rows(2)
        small_queries, _response = self._count_get(url)

        self._add_rows(8)
        large_queries, _response = self._count_get(url)

        for size, queries in (("2 rows", small_queries), ("8 rows", large_queries)):
            with self.subTest(size=size):
                self.assertLessEqual(queries, SUPPLIER_DETAIL_QUERY_BUDGET)
        self.assertEqual(
            small_queries,
            large_queries,
            f"supplier detail queries grew with the row count ({small_queries} -> {large_queries})",
        )

    def test_tabs_keep_rendering_their_rows(self):
        self._add_rows(3)
        _queries, response = self._count_get(reverse("assets:supplier_detail", kwargs={"pk": self.supplier.pk}))

        assets_table = response.context["assets_table"]
        self.assertEqual({row.record.asset_tag for row in assets_table.rows}, {f"DB-{i}" for i in range(3)})

        licenses_table = response.context["licenses_table"]
        license_rows = {row.record.name: row for row in licenses_table.rows}
        self.assertEqual(set(license_rows), {f"DB License {i}" for i in range(3)})
        for row in license_rows.values():
            # The with_counts() annotation keeps the seat columns correct; a
            # non-zero available count renders as a link to the assignments.
            self.assertEqual(row.get_cell("assigned_seats"), 0)
            self.assertEqual(row.record.available_seats, 5)
            self.assertIn(">5</a>", str(row.get_cell("available_seats")))

        accessories_table = response.context["accessories_table"]
        self.assertEqual(len(list(accessories_table.rows)), 3)
        maintenances_table = response.context["maintenances_table"]
        self.assertEqual(len(list(maintenances_table.rows)), 3)
        subscriptions_table = response.context["subscriptions_table"]
        self.assertEqual(len(list(subscriptions_table.rows)), 3)


class ManufacturerDetailQueryCountTests(_DetailPageFixture):
    permissions = MANUFACTURER_PERMISSIONS

    def setUp(self):
        super().setUp()
        self.types = [
            AssetType.objects.create(manufacturer=self.manufacturer, model=f"DB Type {i}", slug=f"db-type-{i}")
            for i in range(2)
        ]

    def _add_rows(self, total):
        """Add one row per manufacturer tab: asset, component, accessory, consumable, software."""
        while self.created < total:
            index = self.created
            self.created += 1
            self._add_asset(index, asset_type=self.types[index % 2])
            baker.make(Component, name=f"DB Component {index}", manufacturer=self.manufacturer, tenant=self.tenant)
            baker.make(Accessory, name=f"DB Accessory {index}", manufacturer=self.manufacturer, tenant=self.tenant)
            baker.make(Consumable, name=f"DB Consumable {index}", manufacturer=self.manufacturer, tenant=self.tenant)
            Software.objects.create(name=f"DB Software {index}", manufacturer=self.manufacturer, tenant=self.tenant)

    def test_detail_query_count_does_not_grow_with_rows(self):
        url = reverse("assets:manufacturer_detail", kwargs={"pk": self.manufacturer.pk})
        self._add_rows(2)
        small_queries, _response = self._count_get(url)

        self._add_rows(8)
        large_queries, _response = self._count_get(url)

        for size, queries in (("2 rows", small_queries), ("8 rows", large_queries)):
            with self.subTest(size=size):
                self.assertLessEqual(queries, MANUFACTURER_DETAIL_QUERY_BUDGET)
        self.assertEqual(
            small_queries,
            large_queries,
            f"manufacturer detail queries grew with the row count ({small_queries} -> {large_queries})",
        )

    def test_tabs_keep_rendering_their_rows(self):
        self._add_rows(3)
        _queries, response = self._count_get(reverse("assets:manufacturer_detail", kwargs={"pk": self.manufacturer.pk}))

        assets_table = response.context["assets_table"]
        self.assertEqual({row.record.asset_tag for row in assets_table.rows}, {f"DB-{i}" for i in range(3)})

        software_table = response.context["software_table"]
        # The fixture's own software shares the manufacturer, so it renders too.
        self.assertEqual(
            {row.record.name for row in software_table.rows},
            {"DB Software"} | {f"DB Software {i}" for i in range(3)},
        )
        components_table = response.context["components_table"]
        self.assertEqual(len(list(components_table.rows)), 3)
        accessories_table = response.context["accessories_table"]
        self.assertEqual(len(list(accessories_table.rows)), 3)
        consumables_table = response.context["consumables_table"]
        self.assertEqual(len(list(consumables_table.rows)), 3)

    def test_software_tab_keeps_rendering_count_columns(self):
        """The annotated install/license counts must keep the software tab correct."""
        self._add_rows(1)
        software = Software.objects.get(name="DB Software 0")
        asset = Asset.objects.get(asset_tag="DB-0")
        InstalledSoftware.objects.create(asset=asset, software=software)
        License.objects.create(name="DB Counted License", software=software, tenant=self.tenant, seats=5)

        _queries, response = self._count_get(reverse("assets:manufacturer_detail", kwargs={"pk": self.manufacturer.pk}))
        software_table = response.context["software_table"]
        rows = {row.record.name: row for row in software_table.rows}
        row = rows["DB Software 0"]
        # The annotated counts keep the tab's count columns correct; non-zero
        # counts render as links to the filtered list views.
        self.assertEqual(row.record.installed_count, 1)
        self.assertEqual(row.record.license_count, 1)
        self.assertIn(">1</a>", str(row.get_cell("installed_count")))
        self.assertIn(">1</a>", str(row.get_cell("license_count")))


class BulkReceiveRenderQueryCountTests(_DetailPageFixture):
    permissions = BULK_RECEIVE_PERMISSIONS

    def setUp(self):
        super().setUp()
        self.requests = []
        AssetTagSequence.objects.create(tenant=self.tenant, prefix="AST-", next_value=100)

    def _add_requests(self, total):
        """Bring the batch to ``total`` approved requests, each with its own requestable asset type."""
        while self.created < total:
            index = self.created
            self.created += 1
            asset_type = AssetType.objects.create(
                manufacturer=self.manufacturer,
                model=f"DB Request Type {index}",
                slug=f"db-request-type-{index}",
                requestable=True,
            )
            self.requests.append(
                AssetRequest.objects.create(
                    tenant=self.tenant,
                    requester=self.tenant_user,
                    asset_type=asset_type,
                    status="approved",
                    qty=1,
                    assigned_location=self.location,
                )
            )
        return self.requests

    def _count_post(self, requests):
        url = reverse("assets:request_bulk_receive")
        data = {"pk": [str(request.pk) for request in requests]}
        # Warm per-process caches so the budget measures the render, not which test ran first.
        self.assertEqual(self.client.post(url, data).status_code, 200)
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.post(url, data)
        self.assertEqual(response.status_code, 200)
        return len(ctx.captured_queries), response

    def test_render_query_growth_stays_within_the_per_form_allowance(self):
        requests = self._add_requests(2)
        small_queries, _response = self._count_post(requests)

        requests = self._add_requests(8)
        large_queries, _response = self._count_post(requests)

        self.assertLessEqual(small_queries, BULK_RECEIVE_BASE_QUERY_BUDGET)
        extra_forms = 8 - 2
        self.assertLessEqual(
            large_queries - small_queries,
            BULK_RECEIVE_PER_FORM_QUERY_ALLOWANCE * extra_forms,
            f"bulk receive render grew by {large_queries - small_queries} queries for {extra_forms} "
            f"additional forms (allowance {BULK_RECEIVE_PER_FORM_QUERY_ALLOWANCE} per form)",
        )

    def test_render_keeps_per_request_initial_values(self):
        """Memoized sequence resolution must still increment the tag preview per row."""
        requests = self._add_requests(3)
        _queries, response = self._count_post(requests)

        forms = list(response.context["formset"])
        self.assertEqual(len(forms), 3)
        tags = [form.initial["asset_tag"] for form in forms]
        self.assertEqual(len(set(tags)), 3)
        self.assertTrue(all(tag.startswith("AST-") for tag in tags))
        self.assertEqual(tags, sorted(tags))
        for form, request in zip(forms, requests, strict=True):
            self.assertEqual(form.initial["request_id"], request.pk)
            self.assertEqual(form.initial["name"], str(request.asset_type))
            # The hoisted deployable-status lookup still populates every form.
            expected_status = StatusLabel.objects.filter(type="deployable").first()
            self.assertEqual(form.initial["status"], expected_status.pk)
            self.assertEqual(form.initial["location"], self.location.pk)

"""Query budget for the license seat assignment API list (#1322).

The nested license branch of ``LicenseSeatAssignmentSerializer`` is a
``SerializerMethodField``, so the serializer-driven auto-prefetch in
``ITAMBoxModelViewSet`` cannot see it. Before #1322 every rendered row
re-fetched its license graph — tenant, tags, software manufacturer and the
available-seats count — costing 42 queries at 4 rows and 126 at 16 rows
(+7 per row). The viewset queryset now prefetches that graph, so the list
cost no longer depends on the row count.
"""

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from assets.models import Asset, AssetRole, AssetType, Manufacturer, StatusLabel
from core.tests.mixins import TenantTestMixin
from licenses.models import License, LicenseSeatAssignment
from organization.models import AssetHolder, Location, Site
from software.models import InstalledSoftware, Software

PERMISSIONS = [
    "licenses.view_license",
    "licenses.view_licenseseatassignment",
]

# Measured on the fixture below for a role-granted member who may view both
# seats and licenses, so the gated nested license branch renders: 17 queries
# at 4 rows and 17 at 16 rows. Before #1322 the same list cost 42 queries at
# 4 rows and 126 at 16 rows.
SEAT_LIST_QUERY_BUDGET = 20


class SeatAssignmentListQueryCountTests(TenantTestMixin, TestCase):
    """The seat list loads each row's license graph in a constant query count."""

    def setUp(self):
        self.setup_tenant_context(name="Seat Budget", slug="seat-budget", permissions=PERMISSIONS)
        self.set_active_tenant(self.tenant, self.tenant_membership)
        manufacturer = Manufacturer.objects.create(name="SB Mfr", slug="sb-mfr")
        self.asset_type = AssetType.objects.create(manufacturer=manufacturer, model="SB Model", slug="sb-model")
        self.role = AssetRole.objects.create(name="SB Role", slug="sb-role")
        self.status = StatusLabel.objects.create(name="SB Deployable", slug="sb-deployable", type="deployable")
        site = Site.objects.create(name="SB Site", slug="sb-site")
        self.location = Location.objects.create(name="SB Loc", slug="sb-loc", tenant=self.tenant, site=site)
        self.software = Software.objects.create(name="SB Software", manufacturer=manufacturer, tenant=self.tenant)
        self.license = License.objects.create(name="SB License", software=self.software, tenant=self.tenant, seats=500)
        self.created = 0
        self.client_login_to_tenant(self.tenant_user, self.tenant)

    def _add_seats(self, total):
        """Bring the list to ``total`` rows, alternating asset-bound and holder-bound seats."""
        while self.created < total:
            index = self.created
            self.created += 1
            if index % 2 == 0:
                asset = Asset.objects.create(
                    name=f"SB Asset {index}",
                    asset_tag=f"SB-{index}",
                    asset_type=self.asset_type,
                    asset_role=self.role,
                    status=self.status,
                    tenant=self.tenant,
                    location=self.location,
                )
                install = InstalledSoftware.objects.create(asset=asset, software=self.software)
                LicenseSeatAssignment.objects.create(license=self.license, asset=asset, installed_software=install)
            else:
                holder = AssetHolder.objects.create(
                    first_name="SB",
                    last_name=f"Holder {index}",
                    upn=f"sb-{index}@example.test",
                    tenant=self.tenant,
                )
                LicenseSeatAssignment.objects.create(license=self.license, assigned_holder=holder)

    def _measure(self):
        url = reverse("api:licenses_api:licenseseatassignment-list")
        # Warm per-process caches so the budget measures the list, not which test ran first.
        self.assertEqual(self.client.get(url).status_code, 200)
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return len(ctx.captured_queries), response.json()

    def test_seat_list_query_count_does_not_grow_with_rows(self):
        self._add_seats(4)
        small_queries, small_payload = self._measure()
        self.assertEqual(small_payload["count"], 4)

        self._add_seats(16)
        large_queries, large_payload = self._measure()
        self.assertEqual(large_payload["count"], 16)

        for size, queries in (("4 rows", small_queries), ("16 rows", large_queries)):
            with self.subTest(size=size):
                self.assertLessEqual(queries, SEAT_LIST_QUERY_BUDGET)
        self.assertEqual(
            small_queries,
            large_queries,
            f"seat list queries grew with the row count ({small_queries} -> {large_queries})",
        )

    def test_nested_license_branch_keeps_rendering_seat_counts(self):
        """The prefetched license graph must keep the gated nested branch correct."""
        self._add_seats(4)
        _queries, payload = self._measure()
        rows = payload["results"]
        self.assertEqual(len(rows), 4)
        for row in rows:
            nested = row["license"]
            self.assertIsNotNone(nested)
            self.assertEqual(nested["name"], "SB License")
            # 500 seats minus the four active assignments on the fixture license.
            self.assertEqual(nested["available_seats"], 496)
        asset_rows = [row for row in rows if row["asset"] is not None]
        self.assertEqual(len(asset_rows), 2)
        for row in asset_rows:
            self.assertIsNotNone(row["installed_software"])

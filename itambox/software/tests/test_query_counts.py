"""Query budget for the software detail page (#1322).

The licenses tab renders ``LicenseTable`` rows whose assigned/available seat
columns read the ``with_counts()`` annotation behind
``License.available_seats``. Before #1322 the tab queryset carried no
annotation, so every rendered license row ran its own COUNT(*): 40 queries
with 2 licenses and instances, 46 with 8 (+1 per row). The tab queryset now
annotates the counts, so the page cost no longer depends on the row count.
"""

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from assets.models import Asset, AssetRole, AssetType, Manufacturer, StatusLabel
from core.tests.mixins import TenantTestMixin
from licenses.models import License
from organization.models import Location, Site
from software.models import InstalledSoftware, Software

PERMISSIONS = ["software.view_software"]

# Measured on the fixture below: 37 queries with 2 rows and 37 with 8 rows.
# Before #1322 the same page cost 40 queries with 2 rows and 46 with 8 rows.
SOFTWARE_DETAIL_QUERY_BUDGET = 40


class SoftwareDetailQueryCountTests(TenantTestMixin, TestCase):
    """The detail tabs load their row relations in a constant query count."""

    def setUp(self):
        self.setup_tenant_context(name="SW Budget", slug="sw-budget", permissions=PERMISSIONS)
        self.set_active_tenant(self.tenant, self.tenant_membership)
        self.manufacturer = Manufacturer.objects.create(name="SWB Mfr", slug="swb-mfr")
        self.asset_type = AssetType.objects.create(manufacturer=self.manufacturer, model="SWB Model", slug="swb-model")
        self.role = AssetRole.objects.create(name="SWB Role", slug="swb-role")
        self.status = StatusLabel.objects.create(name="SWB Deployable", slug="swb-deployable", type="deployable")
        site = Site.objects.create(name="SWB Site", slug="swb-site")
        self.location = Location.objects.create(name="SWB Loc", slug="swb-loc", tenant=self.tenant, site=site)
        self.software = Software.objects.create(name="SWB Software", manufacturer=self.manufacturer, tenant=self.tenant)
        self.created = 0
        self.client_login_to_tenant(self.tenant_user, self.tenant)

    def _add_rows(self, total):
        """Add one installed instance and one license per row."""
        while self.created < total:
            index = self.created
            self.created += 1
            asset = Asset.objects.create(
                name=f"SWB Asset {index}",
                asset_tag=f"SWB-{index}",
                asset_type=self.asset_type,
                asset_role=self.role,
                status=self.status,
                tenant=self.tenant,
                location=self.location,
            )
            InstalledSoftware.objects.create(asset=asset, software=self.software)
            License.objects.create(name=f"SWB License {index}", software=self.software, tenant=self.tenant, seats=5)

    def _measure(self):
        url = reverse("software:software_detail", kwargs={"pk": self.software.pk})
        # Warm per-process caches so the budget measures the page, not which test ran first.
        self.assertEqual(self.client.get(url).status_code, 200)
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return len(ctx.captured_queries), response

    def test_detail_query_count_does_not_grow_with_rows(self):
        self._add_rows(2)
        small_queries, _response = self._measure()

        self._add_rows(8)
        large_queries, _response = self._measure()

        for size, queries in (("2 rows", small_queries), ("8 rows", large_queries)):
            with self.subTest(size=size):
                self.assertLessEqual(queries, SOFTWARE_DETAIL_QUERY_BUDGET)
        self.assertEqual(
            small_queries,
            large_queries,
            f"software detail queries grew with the row count ({small_queries} -> {large_queries})",
        )

    def test_licenses_tab_keeps_rendering_seat_counts(self):
        """The annotated counts must keep the tab's rendered values."""
        self._add_rows(3)
        _queries, response = self._measure()

        table = response.context["licenses_table"]
        rows = {row.record.name: row for row in table.rows}
        self.assertEqual(set(rows), {f"SWB License {index}" for index in range(3)})
        for row in rows.values():
            # The annotation keeps the seat columns correct; a non-zero
            # available count renders as a link to the assignments anchor.
            self.assertEqual(row.get_cell("assigned_seats"), 0)
            self.assertEqual(row.record.available_seats, 5)
            self.assertIn(">5</a>", str(row.get_cell("available_seats")))

        instances = response.context["instances_table"]
        self.assertEqual(len(list(instances.rows)), 3)

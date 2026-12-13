"""Seat targets stay inside the license's tenant and agree with their linked install."""

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from assets.models import Asset, Manufacturer, StatusLabel
from core.tasks.context import TaskContext
from core.tests.mixins import grant
from licenses.models import License, LicenseSeatAssignment, LicenseTypeChoices
from licenses.services import checkout_license
from organization.models import AssetHolder, Role, Tenant, TenantGroup
from software.models import InstalledSoftware, Software

User = get_user_model()
SEAT_PERMS = [
    "licenses.add_licenseseatassignment",
    "licenses.change_licenseseatassignment",
    "licenses.view_licenseseatassignment",
    "licenses.view_license",
]


class SeatTargetConsistencyTests(TestCase):
    def setUp(self):
        self.group = TenantGroup.objects.create(name="Seat Group", slug="seat-group")
        self.tenant_a = Tenant.objects.create(name="Seat A", slug="seat-a", group=self.group)
        self.tenant_b = Tenant.objects.create(name="Seat B", slug="seat-b", group=self.group)
        self.user = User.objects.create_user(username="seat_user", password="password123")
        for tenant in (self.tenant_a, self.tenant_b):
            grant(self.user, tenant, Role.objects.create(tenant=tenant, name="Seat admin", permissions=SEAT_PERMS))
        mfr = Manufacturer.objects.create(name="Seat Mfr", slug="seat-mfr")
        self.software = Software.objects.create(name="Seat Soft", manufacturer=mfr, tenant=self.tenant_a)
        self.license = License.objects.create(
            name="Seat Lic",
            software=self.software,
            license_type=LicenseTypeChoices.PERPETUAL_SEAT,
            seats=5,
            tenant=self.tenant_a,
        )
        status = StatusLabel.objects.create(name="Seat Active", slug="seat-active", type="deployable")
        self.asset_a = Asset.objects.create(name="SA", asset_tag="SEAT-A", status=status, tenant=self.tenant_a)
        self.asset_a2 = Asset.objects.create(name="SA2", asset_tag="SEAT-A2", status=status, tenant=self.tenant_a)
        self.asset_b = Asset.objects.create(name="SB", asset_tag="SEAT-B", status=status, tenant=self.tenant_b)
        self.holder_a = AssetHolder.objects.create(
            first_name="Al", last_name="A", upn="al@seat-a.example.com", tenant=self.tenant_a
        )
        self.holder_b = AssetHolder.objects.create(
            first_name="Bo", last_name="B", upn="bo@seat-b.example.com", tenant=self.tenant_b
        )
        self.install_a = InstalledSoftware.objects.create(asset=self.asset_a, software=self.software)

    def _scope(self, kind):
        self.client.force_login(self.user)
        session = self.client.session
        for key in ("active_tenant_id", "active_tenant_group_id", "active_all_accessible"):
            session.pop(key, None)
        if kind == "group":
            session["active_tenant_group_id"] = self.group.pk
        elif kind == "all":
            session["active_all_accessible"] = True
        else:
            session["active_tenant_id"] = self.tenant_a.pk
        session.save()

    def _post(self, **body):
        body.setdefault("license_id", self.license.pk)
        return self.client.post(
            reverse("api:licenses_api:licenseseatassignment-list"), data=body, content_type="application/json"
        )

    # service + model
    def test_service_rejects_foreign_tenant_targets(self):
        for kwargs in ({"asset": self.asset_b}, {"assigned_holder": self.holder_b}):
            with self.subTest(target=list(kwargs)), self.assertRaises(ValidationError):
                checkout_license(license_obj=self.license, **kwargs)
        self.assertFalse(LicenseSeatAssignment.all_objects.filter(license=self.license).exists())

    def test_model_clean_rejects_foreign_tenant_target(self):
        seat = LicenseSeatAssignment(license=self.license, asset=self.asset_b)
        with self.assertRaises(ValidationError):
            seat.clean()

    def test_service_rejects_install_on_other_asset_and_links_matching_install(self):
        with self.assertRaises(ValidationError):
            checkout_license(license_obj=self.license, asset=self.asset_a2, installed_software=self.install_a)
        with TaskContext(operation="test.checkout_license"):
            seat = checkout_license(license_obj=self.license, asset=self.asset_a, installed_software=self.install_a)
        self.assertEqual(seat.installed_software_id, self.install_a.pk)

    # API under every scope
    def test_api_rejects_foreign_target_in_every_scope(self):
        for scope in ("group", "all", "single"):
            with self.subTest(scope=scope):
                self._scope(scope)
                response = self._post(asset_id=self.asset_b.pk)
                self.assertEqual(response.status_code, 400)
                response = self._post(assigned_holder_id=self.holder_b.pk)
                self.assertEqual(response.status_code, 400)
                self.assertFalse(LicenseSeatAssignment.all_objects.filter(license=self.license).exists())

    def test_api_create_links_install_and_accepts_same_tenant_target(self):
        for scope in ("group", "all", "single"):
            with self.subTest(scope=scope):
                LicenseSeatAssignment.all_objects.filter(license=self.license).delete()
                self._scope(scope)
                response = self._post(asset_id=self.asset_a.pk, installed_software_id=self.install_a.pk)
                self.assertEqual(response.status_code, 201, response.content)
                seat = LicenseSeatAssignment.objects.get(license=self.license)
                self.assertEqual(seat.installed_software_id, self.install_a.pk)

    def test_api_rejects_mismatched_install_and_dual_targets(self):
        self._scope("group")
        self.assertEqual(
            self._post(asset_id=self.asset_a2.pk, installed_software_id=self.install_a.pk).status_code, 400
        )
        self.assertEqual(self._post(asset_id=self.asset_a.pk, assigned_holder_id=self.holder_a.pk).status_code, 400)
        self.assertFalse(LicenseSeatAssignment.all_objects.filter(license=self.license).exists())

    def test_api_patch_cannot_create_dual_target_or_mismatched_install(self):
        with TaskContext(operation="test.checkout_license"):
            seat = checkout_license(license_obj=self.license, asset=self.asset_a)
        url = reverse("api:licenses_api:licenseseatassignment-detail", kwargs={"pk": seat.pk})
        for scope in ("group", "all", "single"):
            with self.subTest(scope=scope):
                self._scope(scope)
                expected_status = 403 if scope == "all" else 400
                for body in (
                    {"assigned_holder_id": self.holder_a.pk},
                    {"asset_id": self.asset_a2.pk, "installed_software_id": self.install_a.pk},
                    {"asset_id": self.asset_b.pk},
                ):
                    etag = self.client.get(url)["ETag"]
                    response = self.client.patch(url, data=body, content_type="application/json", HTTP_IF_MATCH=etag)
                    self.assertEqual(response.status_code, expected_status, (body, response.content))
        seat.refresh_from_db()
        self.assertEqual(
            (seat.asset_id, seat.assigned_holder_id, seat.installed_software_id), (self.asset_a.pk, None, None)
        )

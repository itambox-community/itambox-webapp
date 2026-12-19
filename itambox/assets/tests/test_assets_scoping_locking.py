"""Regression tests for explicit tenant scoping, row locking, and transaction integrity in assets."""

import datetime
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from model_bakery import baker
from rest_framework.test import APIClient

from assets.models import (
    Asset,
    AssetAssignment,
    AssetDisposal,
    AssetRequest,
    AssetType,
    DisposalMethodChoices,
    StatusLabel,
)
from assets.services import checkin_asset, checkout_asset, checkout_kit, dispose_asset
from assets.tasks.checkin import bulk_checkin_task
from assets.tasks.checkout import bulk_checkout_task
from assets.tasks.disposal import bulk_dispose_task
from core.models import Job, ObjectChange
from core.tasks.context import TaskContext
from core.tests.mixins import TenantTestMixin, grant
from inventory.models import Kit, KitItem
from licenses.models import License, LicenseSeatAssignment
from organization.models import AssetHolder, Location, Role, Site, Tenant
from users.models import Token

User = get_user_model()

ASSET_OPERATOR_PERMS = [
    "assets.view_asset",
    "assets.change_asset",
    "assets.add_assetdisposal",
    "assets.view_assetdisposal",
    "assets.dispose_asset",
    "assets.add_assetrequest",
    "assets.view_assetrequest",
    "organization.view_assetholder",
    "organization.view_location",
    "licenses.view_license",
    "licenses.change_license",
    "licenses.add_licenseseatassignment",
]


class AssetsScopingAndLockingTests(TenantTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.tenant_a = Tenant.objects.create(name="Tenant Alpha", slug="assets-sec-alpha")
        self.tenant_b = Tenant.objects.create(name="Tenant Beta", slug="assets-sec-beta")

        self.user_a = User.objects.create_user(username="assets-sec-op-a", password="pw")
        self.role_a = Role.objects.create(tenant=self.tenant_a, name="Assets Op A", permissions=ASSET_OPERATOR_PERMS)
        grant(self.user_a, self.tenant_a, self.role_a)

        self.deployable = baker.make(StatusLabel, name="Deployable Sec", type="deployable")
        self.deployed = baker.make(StatusLabel, name="Deployed Sec", type="deployed")
        self.archived = baker.make(StatusLabel, name="Archived Sec", type="archived")

        self.site_a = baker.make(Site, name="Site A", tenant=self.tenant_a)
        self.site_b = baker.make(Site, name="Site B", tenant=self.tenant_b)
        self.location_a = baker.make(Location, name="Loc A", site=self.site_a, tenant=self.tenant_a)
        self.location_b = baker.make(Location, name="Loc B", site=self.site_b, tenant=self.tenant_b)

        self.holder_a = baker.make(
            AssetHolder, first_name="Alice", last_name="Alpha", upn="alice@alpha.test", tenant=self.tenant_a
        )
        self.holder_b = baker.make(
            AssetHolder, first_name="Bob", last_name="Beta", upn="bob@beta.test", tenant=self.tenant_b
        )

        self.asset_type = baker.make(AssetType, model="ThinkPad Sec", requestable=True)
        self.asset_a = baker.make(
            Asset,
            name="Laptop A",
            asset_tag="SEC-A-001",
            asset_type=self.asset_type,
            status=self.deployable,
            location=self.location_a,
            tenant=self.tenant_a,
        )
        self.asset_b = baker.make(
            Asset,
            name="Laptop B",
            asset_tag="SEC-B-001",
            asset_type=self.asset_type,
            status=self.deployable,
            location=self.location_b,
            tenant=self.tenant_b,
        )

        self.token_a = Token.objects.create(user=self.user_a, tenant=self.tenant_a, write_enabled=True)
        self.api_client = APIClient()
        self.api_client.credentials(HTTP_AUTHORIZATION=f"Token {self.token_a.key}")

    def test_rest_checkout_rejects_foreign_tenant_holder_and_location(self):
        url = reverse("api:assets_api:asset-checkout", kwargs={"pk": self.asset_a.pk})

        res_holder = self.api_client.post(url, {"holder_id": self.holder_b.pk}, format="json")
        self.assertEqual(res_holder.status_code, 400)
        self.assertIn("holder_id", res_holder.data)
        self.assertFalse(AssetAssignment.all_objects.filter(asset=self.asset_a).exists())

        res_loc = self.api_client.post(url, {"location_id": self.location_b.pk}, format="json")
        self.assertEqual(res_loc.status_code, 400)
        self.assertIn("location_id", res_loc.data)
        self.asset_a.refresh_from_db()
        self.assertEqual(self.asset_a.location_id, self.location_a.pk)

        res_ok = self.api_client.post(url, {"holder_id": self.holder_a.pk}, format="json")
        self.assertEqual(res_ok.status_code, 200)
        self.asset_a.refresh_from_db()
        self.assertEqual(self.asset_a.assigned_to, self.holder_a)

    def test_rest_checkin_rejects_foreign_tenant_location(self):
        with TaskContext(tenant_id=self.tenant_a.pk, user_id=self.user_a.pk):
            checkout_asset(self.asset_a, holder=self.holder_a, user=self.user_a)

        url = reverse("api:assets_api:asset-checkin", kwargs={"pk": self.asset_a.pk})
        res_bad = self.api_client.post(url, {"location_id": self.location_b.pk}, format="json")
        self.assertEqual(res_bad.status_code, 400)
        self.assertIn("location_id", res_bad.data)
        self.asset_a.refresh_from_db()
        self.assertIsNotNone(self.asset_a.active_assignment)
        self.assertEqual(self.asset_a.location_id, self.location_a.pk)

        res_ok = self.api_client.post(url, {"location_id": self.location_a.pk}, format="json")
        self.assertEqual(res_ok.status_code, 200)
        self.asset_a.refresh_from_db()
        self.assertIsNone(self.asset_a.active_assignment)

    def test_service_checkout_and_checkin_reject_cross_tenant_targets(self):
        with self.assertRaises(ValidationError):
            checkout_asset(self.asset_a, holder=self.holder_b, user=self.user_a)

        with self.assertRaises(ValidationError):
            checkout_asset(self.asset_a, location=self.location_b, user=self.user_a)

        with self.assertRaises(ValidationError):
            checkout_asset(self.asset_a, asset_target=self.asset_b, user=self.user_a)

        with TaskContext(tenant_id=self.tenant_a.pk, user_id=self.user_a.pk):
            checkout_asset(self.asset_a, holder=self.holder_a, user=self.user_a)
            with self.assertRaises(ValidationError):
                checkin_asset(self.asset_a, user=self.user_a, location=self.location_b)

    def test_bulk_tasks_enforce_tenant_scope_for_assets_and_targets(self):
        job_dispose = Job.objects.create(name="Bulk dispose cross-tenant", tenant=self.tenant_a)
        result_dispose = bulk_dispose_task(
            job_dispose.pk,
            [str(self.asset_b.pk)],
            self.user_a.pk,
            self.tenant_a.pk,
            disposal_kwargs={
                "disposal_method": DisposalMethodChoices.RECYCLE,
                "disposal_date": "2026-12-13",
            },
        )
        self.assertEqual(result_dispose.code, "disposal.all_failed")
        self.assertFalse(AssetDisposal.all_objects.filter(asset=self.asset_b).exists())

        job_checkout_asset = Job.objects.create(name="Bulk checkout cross-tenant asset", tenant=self.tenant_a)
        result_co_asset = bulk_checkout_task(
            job_checkout_asset.pk,
            [str(self.asset_b.pk)],
            "assetholder",
            self.holder_a.pk,
            self.user_a.pk,
            "",
            tenant_id=self.tenant_a.pk,
        )
        self.assertEqual(result_co_asset.code, "checkout.all_failed")
        self.assertFalse(AssetAssignment.all_objects.filter(asset=self.asset_b).exists())

        job_checkout_target = Job.objects.create(name="Bulk checkout cross-tenant target", tenant=self.tenant_a)
        result_co_target = bulk_checkout_task(
            job_checkout_target.pk,
            [str(self.asset_a.pk)],
            "assetholder",
            self.holder_b.pk,
            self.user_a.pk,
            "",
            tenant_id=self.tenant_a.pk,
        )
        self.assertEqual(result_co_target.code, "checkout.boundary_failed")
        self.assertFalse(AssetAssignment.all_objects.filter(asset=self.asset_a).exists())

        with TaskContext(tenant_id=self.tenant_a.pk, user_id=self.user_a.pk):
            checkout_asset(self.asset_a, holder=self.holder_a, user=self.user_a)

        job_checkin_loc = Job.objects.create(name="Bulk checkin cross-tenant loc", tenant=self.tenant_a)
        result_ci_loc = bulk_checkin_task(
            job_checkin_loc.pk,
            [str(self.asset_a.pk)],
            self.user_a.pk,
            self.tenant_a.pk,
            location_id=self.location_b.pk,
        )
        self.assertEqual(result_ci_loc.code, "checkin.location_not_found")
        self.asset_a.refresh_from_db()
        self.assertIsNotNone(self.asset_a.active_assignment)

        job_checkin_asset = Job.objects.create(name="Bulk checkin cross-tenant asset", tenant=self.tenant_a)
        result_ci_asset = bulk_checkin_task(
            job_checkin_asset.pk,
            [str(self.asset_b.pk)],
            self.user_a.pk,
            self.tenant_a.pk,
        )
        self.assertEqual(result_ci_asset.code, "checkin.all_failed")

    def test_dispose_asset_integrity_error_race_uses_nested_savepoint(self):
        # Simulate a concurrent disposal winning the INSERT race between the
        # pre-check and disposal.save(): the competing row exists in the outer
        # transaction when disposal.save() hits the nested savepoint, so the
        # savepoint rolls back only the failed INSERT and _active_disposal_error()
        # can query PostgreSQL cleanly without TransactionManagementError.
        from assets.services import disposals as assets_services

        real_check = assets_services._active_disposal_error
        calls = {"n": 0}

        def precheck_misses_then_competing_row_lands(asset):
            calls["n"] += 1
            if calls["n"] == 1:
                AssetDisposal.objects.create(
                    asset=self.asset_a,
                    disposal_method=DisposalMethodChoices.RECYCLE,
                    disposal_date=datetime.date(2026, 12, 13),
                )
                return None
            return real_check(asset)

        with TaskContext(tenant_id=self.tenant_a.pk, user_id=self.user_a.pk):
            with (
                patch.object(
                    assets_services,
                    "_active_disposal_error",
                    side_effect=precheck_misses_then_competing_row_lands,
                ),
                patch.object(AssetDisposal, "full_clean", return_value=None),
            ):
                with self.assertRaises(ValidationError) as ctx:
                    dispose_asset(
                        asset=self.asset_a,
                        disposal_method=DisposalMethodChoices.RECYCLE,
                        disposal_date=datetime.date(2026, 12, 13),
                        user=self.user_a,
                    )
        self.assertEqual(calls["n"], 2)
        self.assertIn("active disposal", str(ctx.exception).lower())

    def test_soft_deleted_active_assignment_does_not_block_issuable(self):
        with TaskContext(tenant_id=self.tenant_a.pk, user_id=self.user_a.pk):
            checkout_asset(self.asset_a, holder=self.holder_a, user=self.user_a)
            assignment = self.asset_a.active_assignment
            # Simulate a soft-deleted active assignment (retains is_active=True per constraint comment).
            AssetAssignment.all_objects.filter(pk=assignment.pk).update(deleted_at=timezone.now())
            Asset.objects.filter(pk=self.asset_a.pk).update(status=self.deployable)
            self.asset_a.refresh_from_db()

            self.assertFalse(self.asset_a.has_active_assignment)
            self.assertTrue(self.asset_a.is_issuable)
            self.assertTrue(Asset.issuable().filter(pk=self.asset_a.pk).exists())

    def test_dispose_action_view_get_returns_404_for_foreign_tenant_asset(self):
        self.client_login_to_tenant(self.user_a, self.tenant_a)
        url = reverse("assets:asset_dispose", kwargs={"pk": self.asset_b.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 404)

    def test_request_group_creation_rolls_back_atomically_on_child_failure(self):
        self.client_login_to_tenant(self.user_a, self.tenant_a)
        real_save = AssetRequest.save

        for url_name in ("assets:request_create", "assets:assetrequest_create"):
            with self.subTest(url_name=url_name):
                url = reverse(url_name)
                call_count = {"n": 0}

                def fail_on_second_child(instance, *args, _count=call_count, **kwargs):
                    _count["n"] += 1
                    if _count["n"] == 3:
                        raise IntegrityError("simulated child failure")
                    return real_save(instance, *args, **kwargs)

                with patch.object(AssetRequest, "save", side_effect=fail_on_second_child, autospec=True):
                    with self.assertRaises(IntegrityError):
                        self.client.post(
                            url,
                            {
                                "request_category": "asset_type",
                                "asset_type": self.asset_type.pk,
                                "qty": 2,
                                "target_type": "",
                            },
                        )

                self.assertEqual(AssetRequest.all_objects.filter(tenant=self.tenant_a).count(), 0)

    def test_checkout_kit_delegates_license_assignment_to_checkout_license(self):
        lic = baker.make(License, name="Kit Office", seats=2, tenant=self.tenant_a)
        kit = baker.make(Kit, name="Onboarding Kit", tenant=self.tenant_a)
        KitItem.objects.create(kit=kit, license=lic, qty=1)

        with TaskContext(tenant_id=self.tenant_a.pk, user_id=self.user_a.pk):
            checkout_kit(kit=kit, holder=self.holder_a, user=self.user_a)

            self.assertTrue(LicenseSeatAssignment.objects.filter(license=lic, assigned_holder=self.holder_a).exists())
            lic_ct = ContentType.objects.get_for_model(License)
            self.assertTrue(ObjectChange.objects.filter(changed_object_type=lic_ct, changed_object_id=lic.pk).exists())
            # Duplicate seat through a second kit checkout raises clean ValidationError, not IntegrityError.
            with self.assertRaises(ValidationError):
                checkout_kit(kit=kit, holder=self.holder_a, user=self.user_a)

            # Device-targeted kit license checkout also routes through checkout_license.
            device_kit = baker.make(Kit, name="Device Kit", tenant=self.tenant_a)
            hw_item = KitItem.objects.create(kit=device_kit, asset_type=self.asset_type, qty=1)
            KitItem.objects.create(kit=device_kit, license=lic, qty=1)
            checkout_kit(
                kit=device_kit,
                location=self.location_a,
                user=self.user_a,
                selected_assets={hw_item.pk: self.asset_a.pk},
            )
            self.assertTrue(LicenseSeatAssignment.objects.filter(license=lic, asset=self.asset_a).exists())

            # Foreign-tenant license in a kit is rejected when locking license pools.
            foreign_lic = baker.make(License, name="Foreign License", seats=2, tenant=self.tenant_b)
            foreign_kit = baker.make(Kit, name="Foreign License Kit", tenant=self.tenant_a)
            KitItem.objects.create(kit=foreign_kit, license=foreign_lic, qty=1)
            with self.assertRaises(ValidationError):
                checkout_kit(kit=foreign_kit, holder=self.holder_a, user=self.user_a)

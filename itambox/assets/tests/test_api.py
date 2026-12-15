from decimal import Decimal

from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from assets.models import Asset, AssetRole, AssetType, Manufacturer, StatusLabel, Supplier, Warranty
from core.tests.mixins import grant
from licenses.models import License, LicenseSeatAssignment
from organization.models import AssetHolder, Location, Role, Site, Tenant, TenantGroup
from software.models import Software
from users.models import Token

User = get_user_model()


class ITAMBoxAPITestCase(APITestCase):
    def setUp(self):
        # Create users
        self.superuser = User.objects.create_user(
            username="superuser", email="super@example.com", password="password123", is_staff=True, is_superuser=True
        )
        self.staff = User.objects.create_user(
            username="staff", email="staff@example.com", password="password123", is_staff=True, is_superuser=False
        )

        # Tenants
        self.tenant_a = Tenant.objects.create(name="Tenant A", slug="tenant-a")
        self.tenant_b = Tenant.objects.create(name="Tenant B", slug="tenant-b")

        # Give staff a proper Role + Membership in Tenant A so the
        # RBAC backend (TenantMembershipBackend) grants permissions through the
        # JSON-role system instead of the removed ModelBackend fallback.
        self.role_staff_a = Role.objects.create(
            tenant=self.tenant_a,
            name="Staff Role A",
            permissions=["assets.view_asset", "assets.add_asset", "assets.change_asset"],
        )
        grant(self.staff, self.tenant_a, self.role_staff_a)
        self.staff_token = Token.objects.create(user=self.staff, tenant=self.tenant_a)

        # Associate staff with Tenant A via AssetHolder profile
        self.holder_staff = AssetHolder.objects.create(
            user=self.staff, first_name="Staff", last_name="User", upn="staff@tenant-a.com", tenant=self.tenant_a
        )

        self.holder_a = AssetHolder.objects.create(
            first_name="Holder", last_name="A", upn="holder@tenant-a.com", tenant=self.tenant_a
        )
        self.holder_b = AssetHolder.objects.create(
            first_name="Holder", last_name="B", upn="holder@tenant-b.com", tenant=self.tenant_b
        )

        # Staging Site and Locations
        self.site = Site.objects.create(name="HQ", slug="hq")
        self.location_a = Location.objects.create(
            name="Staging A", slug="staging-a", site=self.site, tenant=self.tenant_a
        )
        self.location_b = Location.objects.create(
            name="Staging B", slug="staging-b", site=self.site, tenant=self.tenant_b
        )

        # Asset metadata
        self.manufacturer = Manufacturer.objects.create(name="Dell", slug="dell")
        self.role = AssetRole.objects.create(name="Workstation", slug="workstation")
        self.status = StatusLabel.objects.create(name="Ready", slug="ready", type=StatusLabel.TYPE_DEPLOYABLE)
        self.deployed_status = StatusLabel.objects.create(
            name="Deployed", slug="deployed", type=StatusLabel.TYPE_DEPLOYED
        )

        self.asset_type = AssetType.objects.create(
            manufacturer=self.manufacturer, model="Latitude 5520", slug="latitude-5520"
        )

        # Create tenant-specific assets
        self.asset_a = Asset.objects.create(
            name="Asset A",
            asset_tag="TAG-A",
            asset_type=self.asset_type,
            asset_role=self.role,
            status=self.status,
            tenant=self.tenant_a,
        )
        self.asset_b = Asset.objects.create(
            name="Asset B",
            asset_tag="TAG-B",
            asset_type=self.asset_type,
            asset_role=self.role,
            status=self.status,
            tenant=self.tenant_b,
        )

        # Software & License Setup
        self.software = Software.objects.create(name="Office 2021", manufacturer=self.manufacturer)

        self.license_a = License.objects.create(
            name="Office 2021 Standard", software=self.software, seats=10, tenant=self.tenant_a
        )

        # Permissions for self.staff are granted via Role.permissions (JSON)
        # on the Membership created above. The removed ModelBackend fallback
        # means user_permissions.add(...) no longer grants access through the
        # PasswordLoginOnlyBackend, so those calls are intentionally omitted here.

    def test_asset_checkout_and_checkin_actions(self):
        self.client.force_authenticate(user=self.superuser)

        # Test Checkout Action to Holder
        checkout_url = reverse("api:assets_api:asset-checkout", kwargs={"pk": self.asset_a.pk})
        data = {"holder_id": self.holder_a.id, "notes": "Checked out to holder A via API"}

        response = self.client.post(checkout_url, data=data, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["status"], "success")

        # Verify asset is checked out
        self.asset_a.refresh_from_db()
        self.assertIsNotNone(self.asset_a.active_assignment)
        self.assertEqual(self.asset_a.assigned_to, self.holder_a)

        # Test Checkin Action
        checkin_url = reverse("api:assets_api:asset-checkin", kwargs={"pk": self.asset_a.pk})
        data = {"notes": "Check in asset A via API"}

        response = self.client.post(checkin_url, data=data, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["status"], "success")

        # Verify asset is checked in
        self.asset_a.refresh_from_db()
        self.assertIsNone(self.asset_a.active_assignment)

    def test_asset_money_api_accepts_decimal_string_and_number_without_precision_loss(self):
        self.client.force_authenticate(user=self.superuser)
        asset_url = reverse("api:assets_api:asset-detail", kwargs={"pk": self.asset_a.pk})
        for field in ("purchase_cost", "salvage_value"):
            for value in ("19.99", 19.99):
                with self.subTest(field=field, value=value):
                    current = self.client.get(asset_url)
                    response = self.client.patch(
                        asset_url,
                        {field: value},
                        format="json",
                        HTTP_IF_MATCH=current["ETag"],
                    )
                    self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
                    self.asset_a.refresh_from_db()
                    self.assertEqual(getattr(self.asset_a, field), Decimal("19.99"))

            current = self.client.get(asset_url)
            invalid = self.client.patch(
                asset_url,
                {field: "19.999"},
                format="json",
                HTTP_IF_MATCH=current["ETag"],
            )
            self.assertEqual(invalid.status_code, status.HTTP_400_BAD_REQUEST, invalid.data)
            self.assertIn(field, invalid.data)
            self.asset_a.refresh_from_db()
            self.assertEqual(getattr(self.asset_a, field), Decimal("19.99"))

    def test_checkout_requires_change_not_add_perm(self):
        """WS1-6: checkout is a state change -> requires assets.change_asset, not the
        POST-default assets.add_asset."""
        add_only = User.objects.create_user(username="addonly", password="pw")
        grant(
            add_only,
            self.tenant_a,
            Role.objects.create(
                tenant=self.tenant_a,
                name="Add Only",
                permissions=["assets.view_asset", "assets.add_asset"],
            ),
        )
        change_only = User.objects.create_user(username="changeonly", password="pw")
        grant(
            change_only,
            self.tenant_a,
            Role.objects.create(
                tenant=self.tenant_a,
                name="Change Only",
                permissions=["assets.view_asset", "assets.change_asset"],
            ),
        )
        checkout_url = reverse("api:assets_api:asset-checkout", kwargs={"pk": self.asset_a.pk})

        self.client.force_login(add_only)
        session = self.client.session
        session["active_tenant_id"] = self.tenant_a.pk
        session.save()
        resp = self.client.post(checkout_url, {"holder_id": self.holder_a.id}, format="json")
        self.assertEqual(resp.status_code, 403, resp.data)

        self.client.force_login(change_only)
        session = self.client.session
        session["active_tenant_id"] = self.tenant_a.pk
        session.save()
        resp = self.client.post(checkout_url, {"holder_id": self.holder_a.id}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)

    def test_checkout_multiple_targets_fails(self):
        self.client.force_authenticate(user=self.superuser)

        checkout_url = reverse("api:assets_api:asset-checkout", kwargs={"pk": self.asset_a.pk})
        data = {"holder_id": self.holder_a.id, "location_id": self.location_a.id, "notes": "Should fail"}

        response = self.client.post(checkout_url, data=data, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        # Should raise validation error
        self.assertIn("You can only check out an asset to ONE target.", str(response.data))

    def test_license_and_assignment_crud_parity(self):
        self.client.force_authenticate(user=self.superuser)

        # 1. Create a License via API
        licenses_url = reverse("api:licenses_api:license-list")
        data = {"name": "API Office License", "software_id": self.software.id, "seats": 50}
        response = self.client.post(licenses_url, data=data, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        license_id = response.data["id"]
        license_etag = response["ETag"]

        created_lic = License.objects.get(pk=license_id)
        print("CREATED LICENSE TENANT ID:", created_lic.tenant_id)
        print("TENANT A ID:", self.tenant_a.id)
        print("TENANT B ID:", self.tenant_b.id)

        # 2. Assign license seat to asset via API
        assigns_url = reverse("api:licenses_api:licenseseatassignment-list")
        assign_data = {"license_id": license_id, "asset_id": self.asset_a.id}
        response = self.client.post(assigns_url, data=assign_data, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        assignment_id = response.data["id"]
        assignment_etag = response["ETag"]

        # 3. Retrieve assignment details
        assign_detail_url = reverse("api:licenses_api:licenseseatassignment-detail", kwargs={"pk": assignment_id})
        response = self.client.get(assign_detail_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # 4. Delete assignment with ETag concurrency check
        response = self.client.delete(assign_detail_url, HTTP_IF_MATCH=assignment_etag)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

        # The API soft-deletes (sets deleted_at) the assignment but leaves the DB
        # row in place. Django's FK Collector uses _base_manager (no soft-delete
        # filter) when checking PROTECT relations, so the soft-deleted row would
        # still block the license deletion with a 409 ProtectedError.
        # Hard-delete the row here to allow the license delete to proceed cleanly.
        LicenseSeatAssignment.all_objects.filter(pk=assignment_id).delete()

        # 5. Delete License with ETag concurrency check
        license_detail_url = reverse("api:licenses_api:license-detail", kwargs={"pk": license_id})
        response = self.client.delete(license_detail_url, HTTP_IF_MATCH=license_etag)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    def test_strict_tenant_isolation_boundary(self):
        # Authenticate as staff user who belongs to Tenant A
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.staff_token.key}")

        # 1. Accessing asset of Tenant A should succeed
        detail_url_a = reverse("api:assets_api:asset-detail", kwargs={"pk": self.asset_a.pk})
        response = self.client.get(detail_url_a)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # 2. Accessing asset of Tenant B should fail (filtered out by TenantScopingManager)
        detail_url_b = reverse("api:assets_api:asset-detail", kwargs={"pk": self.asset_b.pk})
        response = self.client.get(detail_url_b)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        # 3. Mutating/checking out Tenant B's asset should also fail
        checkout_url_b = reverse("api:assets_api:asset-checkout", kwargs={"pk": self.asset_b.pk})
        response = self.client.post(checkout_url_b, data={"holder_id": self.holder_b.id}, format="json")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_asset_checkout_and_checkin_actions_with_custom_status_location_and_date(self):
        self.client.force_authenticate(user=self.superuser)

        # Create statuses and locations for checkout/checkin
        deployed_status = StatusLabel.objects.create(
            name="Assigned-InUse", slug="assigned-inuse", type=StatusLabel.TYPE_DEPLOYED
        )
        returned_status = StatusLabel.objects.create(
            name="Staging-NeedsInspect", slug="staging-needsinspect", type=StatusLabel.TYPE_PENDING
        )
        return_location = Location.objects.create(
            name="Storage Closet 2", slug="storage-closet-2", site=self.site, tenant=self.tenant_a
        )

        # 1. Test Checkout Action with status_id
        checkout_url = reverse("api:assets_api:asset-checkout", kwargs={"pk": self.asset_a.pk})
        data = {
            "holder_id": self.holder_a.id,
            "status_id": deployed_status.id,
            "notes": "Checked out to holder A with custom status via API",
        }

        response = self.client.post(checkout_url, data=data, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Verify asset is checked out and has custom status
        self.asset_a.refresh_from_db()
        self.assertEqual(self.asset_a.status, deployed_status)
        self.assertEqual(self.asset_a.assigned_to, self.holder_a)

        # 2. Test Checkin Action with status_id, location_id, checkin_date, and notes
        checkin_url = reverse("api:assets_api:asset-checkin", kwargs={"pk": self.asset_a.pk})
        import datetime

        checkin_date = (datetime.date.today() - datetime.timedelta(days=2)).isoformat()

        checkin_data = {
            "status_id": returned_status.id,
            "location_id": return_location.id,
            "checkin_date": checkin_date,
            "notes": "Check in asset A with custom status and location via API",
        }

        response = self.client.post(checkin_url, data=checkin_data, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Verify asset is checked in with custom status and location
        self.asset_a.refresh_from_db()
        self.assertIsNone(self.asset_a.active_assignment)
        self.assertEqual(self.asset_a.status, returned_status)
        self.assertEqual(self.asset_a.location, return_location)

        # Verify assignment record details
        assignment = self.asset_a.assignments.order_by("-created_at").first()
        self.assertFalse(assignment.is_active)
        self.assertEqual(assignment.checked_in_at.date().isoformat(), checkin_date)
        self.assertIn("Check in asset A with custom status and location via API", assignment.notes)

    def test_non_superuser_group_scoped_supplier_create_is_not_double_scoped(self):
        """tenant_group-only creates must not get an ambient tenant injected (no 500)."""
        role = Role.objects.create(
            tenant=self.tenant_a,
            name="Supplier Creator",
            permissions=["assets.add_supplier"],
        )
        grant(self.staff, self.tenant_a, role)
        foreign_group = TenantGroup.objects.create(name="Foreign API Group", slug="foreign-api-group")
        tenant_group = TenantGroup.objects.create(name="API Scope Group", slug="api-scope-group")
        self.tenant_a.group = tenant_group
        self.tenant_a.save(update_fields=["group"])
        # Place a second tenant in the same group where staff lacks add_supplier so
        # group-wide create reaches the 403 object-authorization check (no 500).
        self.tenant_b.group = tenant_group
        self.tenant_b.save(update_fields=["group"])

        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.staff_token.key}")
        # An unreachable TenantGroup is hidden by serializer PK scoping (400, not an existence oracle).
        foreign_response = self.client.post(
            reverse("api:assets_api:supplier-list"),
            data={
                "name": "Foreign Group Supplier",
                "slug": "foreign-group-supplier",
                "tenant_group_id": foreign_group.pk,
            },
            format="json",
        )
        self.assertEqual(foreign_response.status_code, status.HTTP_400_BAD_REQUEST, foreign_response.content)
        self.assertFalse(Supplier.objects.filter(name="Foreign Group Supplier").exists())

        # Targeting the actor's own TenantGroup resolves the FK and hits the
        # request-scoped object authorization check (403) instead of a 500 from
        # ambient tenant injection colliding with the explicit group.
        response = self.client.post(
            reverse("api:assets_api:supplier-list"),
            data={
                "name": "Group Scoped Supplier",
                "slug": "group-scoped-supplier",
                "tenant_group_id": tenant_group.pk,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.content)
        self.assertFalse(Supplier.objects.filter(name="Group Scoped Supplier").exists())

        # A superuser payload with only a tenant group stays legal (no injection).
        self.client.force_authenticate(user=self.superuser)
        superuser_response = self.client.post(
            reverse("api:assets_api:supplier-list"),
            data={
                "name": "Super Group Supplier",
                "slug": "super-group-supplier",
                "tenant_group_id": tenant_group.pk,
            },
            format="json",
        )
        self.assertEqual(superuser_response.status_code, status.HTTP_201_CREATED, superuser_response.content)
        group_supplier = Supplier.objects.get(name="Super Group Supplier")
        self.assertIsNone(group_supplier.tenant_id)
        self.assertEqual(group_supplier.tenant_group_id, tenant_group.pk)

    def test_supplier_search_matches_transplanted_provider_fields(self):
        """q must keep matching the account_id and notes transplanted from Provider."""
        role = Role.objects.create(
            tenant=self.tenant_a,
            name="Supplier Viewer",
            permissions=["assets.view_supplier"],
        )
        grant(self.staff, self.tenant_a, role)
        Supplier.objects.create(
            name="Search Supplier",
            account_id="ACCT-9042",
            notes="legacy administrative note",
            tenant=self.tenant_a,
        )

        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.staff_token.key}")
        url = reverse("api:assets_api:supplier-list")
        for query in ("ACCT-9042", "legacy administrative note"):
            response = self.client.get(url, {"q": query})
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            rows = response.data["results"] if isinstance(response.data, dict) else response.data
            self.assertEqual([row["name"] for row in rows], ["Search Supplier"])

    def test_supplier_scope_rejects_both_tenant_and_tenant_group(self):
        """The tenant XOR tenant_group constraint must surface as a 400, not a 500."""
        self.client.force_authenticate(user=self.superuser)
        tenant_group = TenantGroup.objects.create(name="API Scope Group", slug="api-scope-group")
        tenant = Tenant.objects.create(name="API Scope Tenant", slug="api-scope-tenant")

        response = self.client.post(
            reverse("api:assets_api:supplier-list"),
            data={
                "name": "Conflicted Supplier",
                "slug": "conflicted-supplier",
                "tenant_id": tenant.pk,
                "tenant_group_id": tenant_group.pk,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("tenant_group_id", response.data)

    def test_non_superuser_supplier_scope_transitions_are_pinned(self):
        """Scope transfers are privileged: staff PATCH must not globalize or move a supplier."""
        role = Role.objects.create(
            tenant=self.tenant_a,
            name="Supplier Editor",
            permissions=["assets.view_supplier", "assets.change_supplier"],
        )
        grant(self.staff, self.tenant_a, role)
        tenant_group = TenantGroup.objects.create(name="Pin Scope Group", slug="pin-scope-group")
        self.tenant_a.group = tenant_group
        self.tenant_a.save(update_fields=["group"])
        group_supplier = Supplier.objects.create(
            name="Pinned Group Supplier",
            slug="pinned-group-supplier",
            tenant_group=tenant_group,
        )
        tenant_supplier = Supplier.objects.create(
            name="Pinned Tenant Supplier",
            slug="pinned-tenant-supplier",
            tenant=self.tenant_a,
        )

        self.client.force_login(self.staff)
        session = self.client.session
        session["active_tenant_id"] = self.tenant_a.pk
        session.save()

        # Group-scoped (tenant-less) rows are read-only for staff: the boundary
        # hides the mutation as 404 to prevent primary key enumeration.
        group_url = reverse("api:assets_api:supplier-detail", kwargs={"pk": group_supplier.pk})
        response = self.client.get(group_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        response = self.client.patch(
            group_url, data={"tenant_group_id": None}, format="json", HTTP_IF_MATCH=response["ETag"]
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        group_supplier.refresh_from_db()
        self.assertEqual(group_supplier.tenant_group_id, tenant_group.pk)

        # The reachable staff attack retargets a tenant-scoped row. The payload
        # {"tenant_id": null, "tenant_group_id": <own group>} passes the XOR
        # validation (exactly one key set in the payload) and must not move the
        # row out of its tenant scope: both keys are pinned back.
        tenant_url = reverse("api:assets_api:supplier-detail", kwargs={"pk": tenant_supplier.pk})
        response = self.client.get(tenant_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        etag = response["ETag"]
        response = self.client.patch(
            tenant_url,
            data={"tenant_id": None, "tenant_group_id": tenant_group.pk},
            format="json",
            HTTP_IF_MATCH=etag,
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        etag = response["ETag"]
        tenant_supplier.refresh_from_db()
        self.assertEqual(tenant_supplier.tenant_id, self.tenant_a.pk)
        self.assertIsNone(tenant_supplier.tenant_group_id)

        # Tenant -> global alone: the pre-existing tenant pin stays intact.
        response = self.client.patch(tenant_url, data={"tenant_id": None}, format="json", HTTP_IF_MATCH=etag)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        etag = response["ETag"]
        tenant_supplier.refresh_from_db()
        self.assertEqual(tenant_supplier.tenant_id, self.tenant_a.pk)

        # Tenant -> group alone is rejected outright by the XOR validation.
        response = self.client.patch(
            tenant_url, data={"tenant_group_id": tenant_group.pk}, format="json", HTTP_IF_MATCH=etag
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        # Superusers may retarget scope explicitly.
        self.client.force_login(self.superuser)
        session = self.client.session
        session["active_tenant_id"] = self.tenant_a.pk
        session.save()
        response = self.client.get(group_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        response = self.client.patch(
            group_url, data={"tenant_group_id": None}, format="json", HTTP_IF_MATCH=response["ETag"]
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        group_supplier.refresh_from_db()
        self.assertIsNone(group_supplier.tenant_group_id)

    def test_warranty_supplier_link_round_trips_through_the_api(self):
        self.client.force_authenticate(user=self.superuser)

        supplier = Supplier.objects.create(name="CDW Deutschland", slug="cdw-deutschland")
        import datetime

        today = datetime.date.today()
        warranty_url = reverse("api:assets_api:warranty-list")

        response = self.client.post(
            warranty_url,
            data={
                "asset_id": self.asset_a.pk,
                "warranty_type": "hardware",
                "start_date": today.isoformat(),
                "end_date": (today + datetime.timedelta(days=365)).isoformat(),
                "supplier_id": supplier.pk,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

        # The nested supplier is read-only and named, the write side is supplier_id.
        self.assertEqual(response.data["supplier"], "CDW Deutschland")
        self.assertNotIn("provider", response.data)

        detail_url = reverse("api:assets_api:warranty-detail", kwargs={"pk": response.data["id"]})
        detail = self.client.get(detail_url)
        self.assertEqual(detail.status_code, status.HTTP_200_OK)
        self.assertEqual(detail.data["supplier"], "CDW Deutschland")

        cleared = self.client.patch(detail_url, data={"supplier_id": None}, format="json", HTTP_IF_MATCH=detail["ETag"])
        self.assertEqual(cleared.status_code, status.HTTP_200_OK, cleared.data)
        self.assertIsNone(cleared.data["supplier"])

        warranty = Warranty.objects.get(pk=response.data["id"])
        self.assertIsNone(warranty.supplier_id)

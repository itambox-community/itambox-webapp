"""REST contract and security tests for discovery upserts (#1260, WP3-WP4)."""

from __future__ import annotations

from datetime import date, datetime
from datetime import timezone as dt_timezone
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, OperationalError
from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework.throttling import ScopedRateThrottle

from assets.api import discovery as discovery_api
from assets.models import (
    Asset,
    AssetAssignment,
    AssetDiscoveryLink,
    AssetDisposal,
    AssetRole,
    AssetTagSequence,
    AssetType,
    Category,
    Manufacturer,
    StatusLabel,
)
from assets.services import discovery_upsert as discovery_upsert_service
from assets.services.discovery_upsert import MAX_BATCH_SIZE, MAX_INSTALLED_SOFTWARE
from core.models import ObjectChange
from core.tests.mixins import TenantTestMixin
from organization.models import AssetHolder, CostCenter, Location, Role, Site, Tenant, TenantGroup
from software.models import InstalledSoftware
from users.models import Token

User = get_user_model()

ALL_PERMISSIONS = [
    "assets.add_asset",
    "assets.change_asset",
    "assets.add_manufacturer",
    "assets.add_assettype",
    "software.add_software",
    "software.add_installedsoftware",
    "software.change_installedsoftware",
    "software.delete_installedsoftware",
]

_DEFAULT = object()


def object_changes(instance):
    content_type = ContentType.objects.get_for_model(instance.__class__)
    return ObjectChange._base_manager.filter(changed_object_type=content_type, changed_object_id=instance.pk)


class DiscoveryUpsertAPITestCase(TenantTestMixin, APITestCase):
    @classmethod
    def setUpTestData(cls):
        from core.management.commands.seed_data import Command

        for name, slug, stype, color in Command._status_label_defs():
            StatusLabel.objects.get_or_create(
                slug=slug,
                defaults={"name": name, "type": stype, "color": color},
            )
        for name, slug in (("Laptop", "laptops"), ("Desktop", "desktops")):
            Category.objects.get_or_create(slug=slug, defaults={"name": name, "applies_to": {"asset": True}})
        super().setUpTestData()

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.setup_tenant_context(
            name="Discovery API Tenant",
            slug="discovery-api-tenant",
            permissions=list(ALL_PERMISSIONS),
        )
        self.url = reverse("api:assets_api:asset-discovery-upsert")
        self.token = Token.objects.create(user=self.tenant_user, tenant=self.tenant)
        self.status_deployable = StatusLabel.objects.get(slug="available")
        self.status_undeployable = StatusLabel.objects.get(slug="decommissioned")
        self.status_archived = StatusLabel.objects.get(slug="retired")
        self.status_deployed = StatusLabel.objects.get(slug="in-use")
        self.role_laptop = AssetRole.objects.create(name="Laptop", slug="laptop")
        self.category_laptop = Category.objects.get(slug="laptops")
        self.manufacturer = Manufacturer.objects.create(name="Apple", slug="apple")
        self.asset_type = AssetType.objects.create(
            manufacturer=self.manufacturer,
            model="MacBook Pro 14",
            slug="macbook-pro-14",
            category=self.category_laptop,
            asset_role=self.role_laptop,
        )
        self.site = Site.objects.create(name="Berlin", slug="berlin", tenant=self.tenant)
        self.location = Location.objects.create(name="Berlin HQ", slug="berlin-hq", site=self.site, tenant=self.tenant)
        self.cost_center = CostCenter.objects.create(
            name="Eng Core",
            slug="eng-core",
            code="CC-ENG",
            tenant=self.tenant,
        )

    def payload(self, items, **controls):
        return {"source": controls.pop("source", "jamf"), "items": items, **controls}

    def post(self, payload, *, token=_DEFAULT, query=None):
        if token is _DEFAULT:
            token = self.token
        if token is None:
            self.client.credentials()
        else:
            self.client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
        url = self.url
        if query is not None:
            query_string = query if isinstance(query, str) else urlencode(query)
            url = f"{url}?{query_string}"
        return self.client.post(url, data=payload, format="json")

    def make_asset(self, **extra):
        values = {
            "tenant": self.tenant,
            "name": f"Asset {uuid4().hex[:6]}",
            "asset_tag": f"TAG-{uuid4().hex[:8]}",
            "status": self.status_deployable,
        }
        values.update(extra)
        return Asset.objects.create(**values)

    def make_role_user(self, permissions, *, tenant=None):
        tenant = tenant or self.tenant
        role = Role.objects.create(
            tenant=tenant,
            name=f"API Role {uuid4().hex[:6]}",
            permissions=permissions,
        )
        user = User.objects.create_user(username=f"api_role_{uuid4().hex[:8]}", password="password")
        self.grant(user, tenant, role)
        return user

    def make_token(self, user, *, tenant=None, write_enabled=True):
        return Token.objects.create(
            user=user,
            tenant=tenant or self.tenant,
            write_enabled=write_enabled,
        )

    def session_post(self, payload, *, user, session):
        self.client.logout()
        self.client.force_login(user)
        client_session = self.client.session
        for key, value in session.items():
            client_session[key] = value
        client_session.save()
        return self.client.post(self.url, data=payload, format="json")


class EndpointContractTests(DiscoveryUpsertAPITestCase):
    def test_route_path_and_response_envelope(self):
        self.assertEqual(self.url, "/api/assets/discovery/upsert/")
        AssetHolder.objects.create(
            first_name="Alice",
            last_name="Example",
            tenant=self.tenant,
            upn="alice@example.com",
        )
        response = self.post(
            self.payload(
                [
                    {
                        "external_id": "jamf-device-4821",
                        "serial_number": "C02ZN123MD6R",
                        "name": "MBP-Alice-01",
                        "manufacturer": "Apple",
                        "model": "MacBook Pro 14",
                        "category": "laptops",
                        "asset_role": "laptop",
                        "status": "available",
                        "location": "berlin-hq",
                        "cost_center": "eng-core",
                        "primary_user_upn": "alice@example.com",
                        "last_seen_at": "2026-12-24T20:15:00Z",
                        "facts": {"os_version": "15.2", "mdm_enrolled": True},
                    }
                ]
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        body = response.json()
        self.assertEqual(set(body), {"dry_run", "source", "tenant", "atomic", "summary", "results"})
        self.assertEqual(body["tenant"], {"id": self.tenant.pk, "slug": self.tenant.slug})
        self.assertFalse(body["dry_run"])
        self.assertEqual(body["source"], "jamf")
        self.assertFalse(body["atomic"])
        self.assertEqual(
            set(body["summary"]),
            {
                "total",
                "created",
                "updated",
                "unchanged",
                "skipped",
                "conflicts",
                "errors",
                "software_upserted",
                "software_removed",
            },
        )
        self.assertEqual(body["summary"]["created"], 1)
        result = body["results"][0]
        self.assertEqual(
            set(result),
            {
                "index",
                "external_id",
                "serial_number",
                "action",
                "matched_by",
                "asset_id",
                "asset_tag",
                "changes",
                "specification_changes",
                "facts_updated",
                "software",
                "warnings",
                "conflict",
                "errors",
            },
        )
        self.assertEqual(result["action"], "create")
        self.assertIsNone(result["matched_by"])
        self.assertIsNone(result["conflict"])
        self.assertIsNone(result["errors"])
        self.assertEqual(result["asset_tag"], "ASSET-000001")

        asset = Asset.objects.get(pk=result["asset_id"])
        self.assertEqual(asset.tenant_id, self.tenant.pk)
        self.assertEqual(asset.serial_number, "C02ZN123MD6R")
        self.assertEqual(asset.status_id, self.status_deployable.pk)
        self.assertEqual(asset.location_id, self.location.pk)
        self.assertEqual(asset.cost_center_id, self.cost_center.pk)
        link = AssetDiscoveryLink.objects.get(tenant=self.tenant, source="jamf", external_id="jamf-device-4821")
        self.assertEqual(link.asset_id, asset.pk)
        self.assertEqual(link.facts["primary_user_upn"], "alice@example.com")
        self.assertIs(link.facts["primary_user_matched"], True)
        self.assertFalse(AssetAssignment.objects.filter(asset=asset).exists())


class AuthenticationAndAuthorizationTests(DiscoveryUpsertAPITestCase):
    def test_unauthenticated_request_is_rejected_with_401(self):
        before_assets = Asset.all_objects.count()
        before_links = AssetDiscoveryLink.all_objects.count()
        response = self.post(
            self.payload([{"external_id": "no-auth", "serial_number": "NOAUTH-SN", "name": "Nope"}]),
            token=None,
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(Asset.all_objects.count(), before_assets)
        self.assertEqual(AssetDiscoveryLink.all_objects.count(), before_links)

    def test_read_only_token_is_rejected_with_401(self):
        token = self.make_token(self.tenant_user, write_enabled=False)
        response = self.post(
            self.payload([{"external_id": "ro-token", "serial_number": "RO-SN", "name": "Nope"}]),
            token=token,
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertFalse(Asset.objects.filter(serial_number="RO-SN").exists())

    def test_token_for_deleted_tenant_is_rejected_with_401(self):
        token = self.make_token(self.tenant_user)
        self.tenant.deleted_at = datetime(2026, 12, 25, tzinfo=dt_timezone.utc)
        self.tenant.save(update_fields=["deleted_at"])
        response = self.post(
            self.payload([{"external_id": "deleted-tenant", "serial_number": "DELETED-T-SN", "name": "Nope"}]),
            token=token,
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertFalse(Asset.all_objects.filter(serial_number="DELETED-T-SN").exists())

    def test_session_single_tenant_scope_with_role_permissions_creates(self):
        response = self.session_post(
            self.payload([{"external_id": "session-1", "serial_number": "SESSION-SN", "name": "Session Device"}]),
            user=self.tenant_user,
            session={"active_tenant_id": self.tenant.pk},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.json()["results"][0]["action"], "create")
        created = Asset.objects.get(pk=response.json()["results"][0]["asset_id"])
        self.assertEqual(created.tenant_id, self.tenant.pk)

    def test_unbound_superuser_session_fails_closed(self):
        superuser = User.objects.create_superuser(
            username="unbound_admin",
            email="unbound_admin@example.com",
            password="password",
        )
        response = self.session_post(
            self.payload([{"external_id": "unbound-1", "serial_number": "UNBOUND-SN", "name": "Nope"}]),
            user=superuser,
            session={},
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Asset.objects.filter(serial_number="UNBOUND-SN").exists())

    def test_superuser_group_scope_fails_closed(self):
        superuser = User.objects.create_superuser(
            username="group_admin",
            email="group_admin@example.com",
            password="password",
        )
        group = TenantGroup.objects.create(name="Scope Group", slug="scope-group")
        response = self.session_post(
            self.payload([{"external_id": "group-1", "serial_number": "GROUP-SN", "name": "Nope"}]),
            user=superuser,
            session={"active_tenant_group_id": group.pk},
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Asset.objects.filter(serial_number="GROUP-SN").exists())

    def test_all_accessible_scope_fails_closed(self):
        response = self.session_post(
            self.payload([{"external_id": "all-1", "serial_number": "ALL-SN", "name": "Nope"}]),
            user=self.tenant_user,
            session={"active_all_accessible": True},
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Asset.objects.filter(serial_number="ALL-SN").exists())

    def test_rbac_requires_asset_write_permissions(self):
        viewer = self.make_role_user(["assets.view_asset"])
        response = self.post(
            self.payload([{"external_id": "viewer-1", "serial_number": "VIEWER-SN", "name": "Nope"}]),
            token=self.make_token(viewer),
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Asset.objects.filter(serial_number="VIEWER-SN").exists())

    def test_create_requires_add_and_update_requires_change_permission(self):
        add_only = self.make_role_user(["assets.add_asset"])
        add_token = self.make_token(add_only)
        created = self.post(
            self.payload([{"external_id": "add-only", "serial_number": "ADD-ONLY-SN", "name": "Created"}]),
            token=add_token,
        )
        self.assertEqual(created.status_code, status.HTTP_200_OK, created.data)
        self.assertEqual(created.json()["results"][0]["action"], "create")

        denied_update = self.post(
            self.payload([{"external_id": "add-only", "name": "Changed"}]),
            token=add_token,
        )
        self.assertEqual(denied_update.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(Asset.objects.get(serial_number="ADD-ONLY-SN").name, "Created")

        change_only = self.make_role_user(["assets.change_asset"])
        change_token = self.make_token(change_only)
        denied_create = self.post(
            self.payload([{"external_id": "change-only-new", "serial_number": "CHANGE-NEW-SN", "name": "Nope"}]),
            token=change_token,
        )
        self.assertEqual(denied_create.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Asset.objects.filter(serial_number="CHANGE-NEW-SN").exists())

        allowed_update = self.post(
            self.payload([{"external_id": "add-only", "name": "Changed By Change Only"}]),
            token=change_token,
        )
        self.assertEqual(allowed_update.status_code, status.HTTP_200_OK, allowed_update.data)
        self.assertEqual(allowed_update.json()["results"][0]["action"], "update")
        self.assertEqual(Asset.objects.get(serial_number="ADD-ONLY-SN").name, "Changed By Change Only")

    def test_software_sync_requires_software_permissions_and_replace_requires_delete(self):
        asset_operator = self.make_role_user(["assets.add_asset", "assets.change_asset"])
        denied = self.post(
            self.payload(
                [
                    {
                        "external_id": "sw-denied",
                        "serial_number": "SW-DENIED-SN",
                        "name": "Nope",
                        "installed_software": [{"name": "App", "version": "1.0"}],
                    }
                ]
            ),
            token=self.make_token(asset_operator),
        )
        self.assertEqual(denied.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Asset.objects.filter(serial_number="SW-DENIED-SN").exists())

        software_merge = [
            "assets.add_asset",
            "assets.change_asset",
            "software.add_software",
            "software.add_installedsoftware",
            "software.change_installedsoftware",
        ]
        Manufacturer.objects.create(name="Google LLC", slug="google-llc")
        merge_user = self.make_role_user(software_merge)
        merge_token = self.make_token(merge_user)
        created = self.post(
            self.payload(
                [
                    {
                        "external_id": "sw-merge",
                        "serial_number": "SW-MERGE-SN",
                        "name": "Software Merge",
                        "installed_software": [
                            {"name": "Google Chrome", "publisher": "Google LLC", "version": "131.0"}
                        ],
                    }
                ]
            ),
            token=merge_token,
        )
        self.assertEqual(created.status_code, status.HTTP_200_OK, created.data)
        asset = Asset.objects.get(pk=created.json()["results"][0]["asset_id"])
        self.assertEqual(InstalledSoftware.objects.filter(asset=asset).count(), 1)

        replace_denied = self.post(
            self.payload(
                [
                    {
                        "external_id": "sw-merge",
                        "installed_software": [
                            {"name": "Google Chrome", "publisher": "Google LLC", "version": "132.0"}
                        ],
                    }
                ],
                software_sync_mode="replace",
            ),
            token=merge_token,
        )
        self.assertEqual(replace_denied.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            InstalledSoftware.objects.get(asset=asset).version_detected,
            "131.0",
        )

    def test_catalog_creation_requires_catalog_permissions(self):
        asset_operator = self.make_role_user(["assets.add_asset", "assets.change_asset"])
        item = {
            "external_id": "catalog-1",
            "serial_number": "CATALOG-SN-1",
            "name": "Catalog Device",
            "manufacturer": "UnknownMaker",
            "model": "Model X",
            "category": "laptops",
        }
        denied = self.post(
            self.payload([item], create_missing_catalog=True),
            token=self.make_token(asset_operator),
        )
        self.assertEqual(denied.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Manufacturer.objects.filter(name="UnknownMaker").exists())
        self.assertFalse(Asset.objects.filter(serial_number="CATALOG-SN-1").exists())

        catalog_user = self.make_role_user(
            ["assets.add_asset", "assets.change_asset", "assets.add_manufacturer", "assets.add_assettype"]
        )
        allowed = self.post(
            self.payload([item], create_missing_catalog=True),
            token=self.make_token(catalog_user),
        )
        self.assertEqual(allowed.status_code, status.HTTP_200_OK, allowed.data)
        self.assertEqual(allowed.json()["results"][0]["action"], "create")
        self.assertTrue(Manufacturer.objects.filter(name="UnknownMaker").exists())
        self.assertTrue(AssetType.objects.filter(manufacturer__name="UnknownMaker", model="Model X").exists())


class TenantIsolationTests(DiscoveryUpsertAPITestCase):
    def setUp(self):
        super().setUp()
        self.other_tenant = Tenant.objects.create(name="Other Tenant", slug="other-api-tenant")
        self.other_asset = self.make_asset(
            tenant=self.other_tenant,
            name="Other Asset",
            asset_tag="OTHER-TAG",
            serial_number="SHARED-SN",
        )
        AssetDiscoveryLink.objects.create(
            tenant=self.other_tenant,
            asset=self.other_asset,
            source="jamf",
            external_id="shared-ext",
        )
        self.other_site = Site.objects.create(name="Other Site", slug="other-site", tenant=self.other_tenant)
        self.other_location = Location.objects.create(
            name="Other Loc",
            slug="other-only",
            site=self.other_site,
            tenant=self.other_tenant,
        )
        self.other_cost_center = CostCenter.objects.create(
            name="Other CC",
            slug="other-cc",
            code="CC-OTHER",
            tenant=self.other_tenant,
        )

    def test_cross_tenant_identity_and_tag_are_invisible(self):
        response = self.post(
            self.payload(
                [
                    {
                        "external_id": "shared-ext",
                        "serial_number": "SHARED-SN",
                        "asset_tag": "OTHER-TAG",
                        "name": "Tenant One Device",
                    }
                ]
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        body = response.json()
        result = body["results"][0]
        self.assertEqual(result["action"], "create")
        created = Asset.objects.get(pk=result["asset_id"])
        self.assertEqual(created.tenant_id, self.tenant.pk)
        self.assertNotEqual(created.pk, self.other_asset.pk)
        self.assertEqual(created.asset_tag, "OTHER-TAG")
        self.other_asset.refresh_from_db()
        self.assertEqual(self.other_asset.name, "Other Asset")
        self.assertEqual(AssetDiscoveryLink.objects.filter(tenant=self.other_tenant).count(), 1)
        self.assertEqual(AssetDiscoveryLink.objects.filter(tenant=self.tenant).count(), 1)

    def test_cross_tenant_serial_lookup_cannot_be_used_as_an_oracle(self):
        response = self.post(
            self.payload(
                [
                    {
                        "external_id": "oracle-probe",
                        "serial_number": "SHARED-SN",
                        "name": "Oracle Probe",
                    }
                ]
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        result = response.json()["results"][0]
        self.assertEqual(result["action"], "create")
        self.assertNotEqual(result["asset_id"], self.other_asset.pk)
        self.assertEqual(result["matched_by"], None)
        self.assertNotIn("OTHER-TAG", str(response.json()))

    def test_cross_tenant_location_and_cost_center_references_fail_as_unknown(self):
        for field, slug in (("location", "other-only"), ("cost_center", "other-cc")):
            with self.subTest(field=field):
                response = self.post(
                    self.payload(
                        [
                            {
                                "external_id": f"cross-ref-{field}",
                                "serial_number": f"CROSS-REF-{field}",
                                "name": "Cross Ref",
                                field: slug,
                            }
                        ]
                    )
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
                result = response.json()["results"][0]
                self.assertEqual(result["action"], "error")
                self.assertIn(f"Unknown {field} '{slug}'", result["errors"][0])
        self.assertFalse(Asset.objects.filter(serial_number__startswith="CROSS-REF-").exists())

    def test_token_tenant_binding_ignores_query_switch_params(self):
        response = self.post(
            self.payload([{"external_id": "bound-1", "serial_number": "BOUND-SN", "name": "Bound"}]),
            query={"switch_tenant": self.other_tenant.pk},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        body = response.json()
        self.assertEqual(body["tenant"]["id"], self.tenant.pk)
        created = Asset.objects.get(pk=body["results"][0]["asset_id"])
        self.assertEqual(created.tenant_id, self.tenant.pk)
        self.assertFalse(Asset.objects.filter(tenant=self.other_tenant).exclude(pk=self.other_asset.pk).exists())


class TenantBindingDefenseInDepthTests(DiscoveryUpsertAPITestCase):
    def _request(self, *, auth=None, active_tenant=None):
        return SimpleNamespace(
            auth=auth,
            active_tenant=active_tenant,
            active_tenant_group=None,
            active_all_accessible=False,
        )

    def _tenant(self, pk, **extra):
        values = {"pk": pk, "deleted_at": None}
        values.update(extra)
        return SimpleNamespace(**values)

    def test_token_tenant_without_matching_bound_tenant_is_rejected(self):
        for auth in (
            SimpleNamespace(tenant_id=self.tenant.pk, tenant=None),
            SimpleNamespace(tenant_id=self.tenant.pk, tenant=self._tenant(self.tenant.pk + 1)),
        ):
            with self.subTest(auth=auth):
                with self.assertRaises(PermissionDenied):
                    discovery_api._resolve_single_tenant(self._request(auth=auth))

    def test_token_tenant_conflict_with_active_tenant_is_rejected(self):
        token_tenant = self._tenant(self.tenant.pk)
        other = self._tenant(self.tenant.pk + 1)
        auth = SimpleNamespace(tenant_id=token_tenant.pk, tenant=token_tenant)
        with (
            patch.object(discovery_api, "get_current_tenant_group", return_value=None),
            patch.object(discovery_api, "get_current_all_accessible", return_value=False),
            patch.object(discovery_api, "get_current_tenant", return_value=other),
        ):
            with self.assertRaises(PermissionDenied):
                discovery_api._resolve_single_tenant(self._request(auth=auth))

    def test_token_tenant_conflict_with_request_tenant_is_rejected(self):
        token_tenant = self._tenant(self.tenant.pk)
        other = self._tenant(self.tenant.pk + 1)
        auth = SimpleNamespace(tenant_id=token_tenant.pk, tenant=token_tenant)
        with (
            patch.object(discovery_api, "get_current_tenant_group", return_value=None),
            patch.object(discovery_api, "get_current_all_accessible", return_value=False),
            patch.object(discovery_api, "get_current_tenant", return_value=token_tenant),
        ):
            with self.assertRaises(PermissionDenied):
                discovery_api._resolve_single_tenant(self._request(auth=auth, active_tenant=other))

    def test_missing_or_deleted_resolved_tenant_is_rejected(self):
        cases = (
            self._tenant(None),
            self._tenant(self.tenant.pk, deleted_at=datetime(2026, 12, 25, tzinfo=dt_timezone.utc)),
        )
        for tenant in cases:
            with self.subTest(tenant=tenant):
                with (
                    patch.object(discovery_api, "get_current_tenant_group", return_value=None),
                    patch.object(discovery_api, "get_current_all_accessible", return_value=False),
                    patch.object(discovery_api, "get_current_tenant", return_value=tenant),
                ):
                    with self.assertRaises(PermissionDenied):
                        discovery_api._resolve_single_tenant(self._request(active_tenant=tenant))


class DryRunContractTests(DiscoveryUpsertAPITestCase):
    def test_dry_run_body_true_has_zero_mutation_and_does_not_advance_sequences(self):
        sequence = AssetTagSequence.objects.create(
            tenant=self.tenant,
            prefix="LAP-",
            next_value=5,
            zero_padding=4,
        )
        before_object_changes = ObjectChange._base_manager.count()
        response = self.post(
            self.payload(
                [
                    {
                        "external_id": "dry-1",
                        "serial_number": "DRY-0001",
                        "name": "Dry Run Laptop",
                        "manufacturer": "Apple",
                        "model": "MacBook Pro 14",
                    }
                ],
                dry_run=True,
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        body = response.json()
        self.assertTrue(body["dry_run"])
        self.assertEqual(body["summary"]["created"], 1)
        result = body["results"][0]
        self.assertEqual(result["action"], "create")
        self.assertIsNone(result["asset_id"])
        self.assertEqual(result["asset_tag"], "LAP-0005")
        self.assertEqual(result["changes"]["asset_tag"], {"from": None, "to": "LAP-0005"})
        self.assertEqual(Asset.all_objects.filter(tenant=self.tenant).count(), 0)
        self.assertEqual(AssetDiscoveryLink.all_objects.filter(source="jamf").count(), 0)
        self.assertEqual(ObjectChange._base_manager.count(), before_object_changes)
        sequence.refresh_from_db()
        self.assertEqual(sequence.next_value, 5)

    def test_dry_run_query_true_without_body_flag_previews(self):
        response = self.post(
            self.payload([{"external_id": "query-dry", "serial_number": "QUERY-DRY-SN", "name": "Preview"}]),
            query={"dry_run": "true"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.json()["dry_run"])
        self.assertFalse(Asset.objects.filter(serial_number="QUERY-DRY-SN").exists())

    def test_dry_run_query_false_with_matching_body_false_writes(self):
        response = self.post(
            self.payload(
                [{"external_id": "live-1", "serial_number": "LIVE-SN", "name": "Live Device"}],
                dry_run=False,
            ),
            query={"dry_run": "false"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        body = response.json()
        self.assertFalse(body["dry_run"])
        self.assertEqual(body["results"][0]["action"], "create")
        self.assertTrue(Asset.objects.filter(serial_number="LIVE-SN", tenant=self.tenant).exists())

    def test_conflicting_dry_run_query_and_body_return_400_without_writes(self):
        cases = ((True, False), (False, True))
        for query_flag, body_flag in cases:
            with self.subTest(query_flag=query_flag, body_flag=body_flag):
                response = self.post(
                    self.payload(
                        [{"external_id": f"conflict-dry-{body_flag}", "serial_number": f"CD-{body_flag}"}],
                        dry_run=body_flag,
                    ),
                    query={"dry_run": "true" if query_flag else "false"},
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
                self.assertIn("dry_run", response.json())
        self.assertFalse(Asset.objects.filter(serial_number__startswith="CD-").exists())

    def test_invalid_dry_run_query_value_returns_400(self):
        response = self.post(
            self.payload([{"external_id": "bad-query", "serial_number": "BAD-QUERY-SN"}]),
            query="dry_run=yes",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        self.assertIn("dry_run", response.json())

    def test_dry_run_body_must_be_a_json_boolean(self):
        for value in ("true", 1, "yes"):
            with self.subTest(value=value):
                response = self.post(
                    self.payload(
                        [{"external_id": "bad-dry", "serial_number": "BAD-DRY-SN"}],
                        dry_run=value,
                    )
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
                self.assertIn("dry_run", response.json())

    def test_dry_run_update_reports_diff_without_mutating(self):
        created = self.post(
            self.payload([{"external_id": "dry-update", "serial_number": "DRY-UP-SN", "name": "Old Name"}])
        )
        asset = Asset.objects.get(pk=created.json()["results"][0]["asset_id"])
        link = AssetDiscoveryLink.objects.get(asset=asset, source="jamf")
        asset_changes_before = object_changes(asset).count()
        link_changes_before = object_changes(link).count()

        response = self.post(
            self.payload(
                [{"external_id": "dry-update", "name": "New Name", "facts": {"os_version": "15.3"}}],
                dry_run=True,
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        result = response.json()["results"][0]
        self.assertEqual(result["action"], "update")
        self.assertEqual(result["changes"]["name"], {"from": "Old Name", "to": "New Name"})
        self.assertEqual(result["facts_updated"], ["os_version"])
        asset.refresh_from_db()
        link.refresh_from_db()
        self.assertEqual(asset.name, "Old Name")
        self.assertEqual(link.facts, {})
        self.assertEqual(object_changes(asset).count(), asset_changes_before)
        self.assertEqual(object_changes(link).count(), link_changes_before)


class IdempotencyAndAuditTests(DiscoveryUpsertAPITestCase):
    def test_identical_resend_is_unchanged_without_objectchange_noise(self):
        item = {
            "external_id": "heartbeat-1",
            "serial_number": "HB-0001",
            "name": "Heartbeat Laptop",
            "manufacturer": "Apple",
            "model": "MacBook Pro 14",
            "last_seen_at": "2026-12-24T20:00:00Z",
            "facts": {"os_version": "15.2"},
        }
        first = self.post(self.payload([item]))
        self.assertEqual(first.status_code, status.HTTP_200_OK, first.data)
        asset = Asset.objects.get(pk=first.json()["results"][0]["asset_id"])
        link = AssetDiscoveryLink.objects.get(asset=asset, source="jamf")
        asset_changes_before = object_changes(asset).count()
        link_changes_before = object_changes(link).count()

        second = self.post(self.payload([{**item, "last_seen_at": "2026-12-24T21:00:00Z"}]))
        self.assertEqual(second.status_code, status.HTTP_200_OK, second.data)
        body = second.json()
        result = body["results"][0]
        self.assertEqual(result["action"], "unchanged")
        self.assertEqual(result["matched_by"], "external_id")
        self.assertEqual(result["changes"], {})
        self.assertEqual(result["facts_updated"], [])
        self.assertEqual(body["summary"]["unchanged"], 1)
        link.refresh_from_db()
        self.assertEqual(link.last_seen_at, datetime(2026, 12, 24, 21, 0, tzinfo=dt_timezone.utc))
        self.assertEqual(object_changes(asset).count(), asset_changes_before)
        self.assertEqual(object_changes(link).count(), link_changes_before)

    def test_update_emits_changes_and_audit_rows(self):
        created = self.post(
            self.payload(
                [
                    {
                        "external_id": "audit-update",
                        "serial_number": "AUDIT-UP-SN",
                        "name": "Before",
                        "status": "available",
                        "location": "berlin-hq",
                    }
                ]
            )
        )
        asset = Asset.objects.get(pk=created.json()["results"][0]["asset_id"])
        before_changes = object_changes(asset).count()
        response = self.post(
            self.payload(
                [
                    {
                        "external_id": "audit-update",
                        "name": "After",
                        "status": "decommissioned",
                        "cost_center": "eng-core",
                    }
                ]
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        result = response.json()["results"][0]
        self.assertEqual(result["action"], "update")
        self.assertEqual(result["changes"]["name"], {"from": "Before", "to": "After"})
        self.assertEqual(result["changes"]["status"], {"from": "available", "to": "decommissioned"})
        self.assertEqual(result["changes"]["cost_center"], {"from": None, "to": "eng-core"})
        asset.refresh_from_db()
        self.assertEqual(asset.name, "After")
        self.assertEqual(asset.status_id, self.status_undeployable.pk)
        self.assertEqual(asset.cost_center_id, self.cost_center.pk)
        self.assertGreater(object_changes(asset).count(), before_changes)

    def test_serial_match_is_case_insensitive_and_attaches_link(self):
        asset = self.make_asset(serial_number="C02ABC", asset_tag="LAP-0042")
        response = self.post(
            self.payload(
                [
                    {
                        "external_id": "serial-only-1",
                        "serial_number": "c02abc",
                        "name": "Matched By Serial",
                    }
                ]
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        result = response.json()["results"][0]
        self.assertEqual(result["action"], "update")
        self.assertEqual(result["matched_by"], "serial_number")
        self.assertEqual(result["asset_id"], asset.pk)
        self.assertEqual(result["changes"]["name"], {"from": asset.name, "to": "Matched By Serial"})
        link = AssetDiscoveryLink.objects.get(asset=asset, source="jamf")
        self.assertEqual(link.external_id, "serial-only-1")
        self.assertEqual(Asset.objects.filter(tenant=self.tenant).count(), 1)


class ConflictMatrixAPITests(DiscoveryUpsertAPITestCase):
    def test_identity_collision_returns_candidates_and_does_not_mutate(self):
        asset_a = self.make_asset(serial_number="SN-A", name="Asset A")
        asset_b = self.make_asset(serial_number="SN-B", name="Asset B")
        AssetDiscoveryLink.objects.create(
            tenant=self.tenant,
            asset=asset_a,
            source="jamf",
            external_id="collision-ext",
        )
        response = self.post(self.payload([{"external_id": "collision-ext", "serial_number": "SN-B", "name": "Nope"}]))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        result = response.json()["results"][0]
        self.assertEqual(result["action"], "conflict")
        self.assertEqual(result["conflict"]["code"], "IDENTITY_COLLISION")
        candidates = {candidate["asset_id"]: candidate["matched_on"] for candidate in result["conflict"]["candidates"]}
        self.assertEqual(candidates, {asset_a.pk: "external_id", asset_b.pk: "serial_number"})
        self.assertEqual(response.json()["summary"]["conflicts"], 1)
        asset_a.refresh_from_db()
        asset_b.refresh_from_db()
        self.assertEqual(asset_a.name, "Asset A")
        self.assertEqual(asset_b.name, "Asset B")

    def test_serial_mismatch_and_external_id_mismatch_conflicts(self):
        linked = self.make_asset(serial_number="ORIGINAL", name="Linked Asset")
        AssetDiscoveryLink.objects.create(
            tenant=self.tenant,
            asset=linked,
            source="jamf",
            external_id="ext-serial-mismatch",
        )
        serial_mismatch = self.post(
            self.payload([{"external_id": "ext-serial-mismatch", "serial_number": "DIFFERENT", "name": "Nope"}])
        )
        result = serial_mismatch.json()["results"][0]
        self.assertEqual(result["action"], "conflict")
        self.assertEqual(result["conflict"]["code"], "SERIAL_MISMATCH")
        self.assertEqual(result["conflict"]["candidates"][0]["asset_id"], linked.pk)
        linked.refresh_from_db()
        self.assertEqual(linked.name, "Linked Asset")

        second = self.make_asset(serial_number="SN-LINKED", name="Linked Asset")
        AssetDiscoveryLink.objects.create(
            tenant=self.tenant,
            asset=second,
            source="jamf",
            external_id="old-external",
        )
        external_mismatch = self.post(self.payload([{"external_id": "new-external", "serial_number": "SN-LINKED"}]))
        result = external_mismatch.json()["results"][0]
        self.assertEqual(result["action"], "conflict")
        self.assertEqual(result["conflict"]["code"], "EXTERNAL_ID_MISMATCH")
        self.assertEqual(result["conflict"]["candidates"][0]["asset_id"], second.pk)
        self.assertFalse(AssetDiscoveryLink.objects.filter(external_id="new-external").exists())

    def test_duplicates_inside_batch_conflict_all_participants(self):
        response = self.post(
            self.payload(
                [
                    {"external_id": "dup-1", "serial_number": "DUP-SN-1", "name": "First"},
                    {"external_id": "dup-1", "serial_number": "DUP-SN-2", "name": "Second"},
                    {"external_id": "other", "serial_number": "dup-sn-1", "name": "Third"},
                ]
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        results = response.json()["results"]
        self.assertEqual([result["action"] for result in results], ["conflict", "conflict", "conflict"])
        for result in results:
            self.assertEqual(result["conflict"]["code"], "DUPLICATE_IN_BATCH")
        self.assertEqual(response.json()["summary"]["conflicts"], 3)
        self.assertEqual(Asset.all_objects.filter(tenant=self.tenant).count(), 0)

    def test_soft_deleted_serial_and_asset_tag_collisions(self):
        archived = self.make_asset(serial_number="ARCHIVED-SN")
        archived.deleted_at = datetime(2026, 12, 1, tzinfo=dt_timezone.utc)
        archived.save(update_fields=["deleted_at"])
        soft_deleted = self.post(
            self.payload([{"external_id": "soft-1", "serial_number": "archived-sn", "name": "New"}])
        )
        result = soft_deleted.json()["results"][0]
        self.assertEqual(result["action"], "conflict")
        self.assertEqual(result["conflict"]["code"], "SOFT_DELETED_MATCH")

        tag_owner = self.make_asset(asset_tag="TAG-COLLIDE", serial_number="TAG-OTHER-SN")
        Asset.all_objects.filter(pk=tag_owner.pk).update(deleted_at=datetime(2026, 12, 1, tzinfo=dt_timezone.utc))
        tag_collision = self.post(
            self.payload(
                [
                    {
                        "external_id": "tag-1",
                        "serial_number": "TAG-SN-1",
                        "asset_tag": "TAG-COLLIDE",
                        "name": "New Device",
                    }
                ]
            )
        )
        result = tag_collision.json()["results"][0]
        self.assertEqual(result["action"], "conflict")
        self.assertEqual(result["conflict"]["code"], "ASSET_TAG_COLLISION")
        self.assertEqual(Asset.all_objects.filter(tenant=self.tenant).count(), 2)

    def test_status_and_disposal_guards(self):
        deployed_attempt = self.post(
            self.payload(
                [
                    {
                        "external_id": "status-1",
                        "serial_number": "STATUS-SN-1",
                        "name": "Deployed Attempt",
                        "status": "in-use",
                    }
                ]
            )
        )
        result = deployed_attempt.json()["results"][0]
        self.assertEqual(result["action"], "conflict")
        self.assertEqual(result["conflict"]["code"], "INVALID_STATUS_TRANSITION")

        archived = self.make_asset(serial_number="STATUS-SN-2", status=self.status_archived)
        illegal = self.post(
            self.payload([{"external_id": "status-2", "serial_number": "STATUS-SN-2", "status": "available"}])
        )
        result = illegal.json()["results"][0]
        self.assertEqual(result["action"], "conflict")
        self.assertEqual(result["conflict"]["code"], "INVALID_STATUS_TRANSITION")
        archived.refresh_from_db()
        self.assertEqual(archived.status_id, self.status_archived.pk)

        disposed = self.make_asset(serial_number="DISPOSED-SN", status=self.status_archived, name="Disposed")
        AssetDisposal.objects.create(asset=disposed, disposal_date=date.today())
        blocked = self.post(
            self.payload([{"external_id": "disp-1", "serial_number": "DISPOSED-SN", "name": "Changed"}])
        )
        result = blocked.json()["results"][0]
        self.assertEqual(result["action"], "conflict")
        self.assertEqual(result["conflict"]["code"], "DISPOSED_ASSET_IMMUTABLE")
        disposed.refresh_from_db()
        self.assertEqual(disposed.name, "Disposed")

        heartbeat = self.post(
            self.payload(
                [
                    {
                        "external_id": "disp-1",
                        "serial_number": "DISPOSED-SN",
                        "facts": {"os_version": "15.2"},
                    }
                ]
            )
        )
        result = heartbeat.json()["results"][0]
        self.assertEqual(result["action"], "update")
        self.assertEqual(result["warnings"], ["matched_disposed_asset"])
        link = AssetDiscoveryLink.objects.get(asset=disposed, source="jamf")
        self.assertEqual(link.facts["os_version"], "15.2")

    def test_concurrent_write_integrity_and_deadlock_map_to_conflicts(self):
        created = self.post(
            self.payload([{"external_id": "race-1", "serial_number": "RACE-SN-1", "name": "Race Laptop"}])
        )
        asset = Asset.objects.get(pk=created.json()["results"][0]["asset_id"])
        with patch(
            "assets.services.discovery_upsert._apply_update_plan",
            side_effect=IntegrityError("duplicate key value violates unique constraint"),
        ):
            integrity = self.post(self.payload([{"external_id": "race-1", "name": "Changed Concurrently"}]))
        self.assertEqual(integrity.status_code, status.HTTP_200_OK, integrity.data)
        result = integrity.json()["results"][0]
        self.assertEqual(result["action"], "conflict")
        self.assertEqual(result["conflict"]["code"], "CONCURRENT_WRITE")
        asset.refresh_from_db()
        self.assertEqual(asset.name, "Race Laptop")

        with patch(
            "assets.services.discovery_upsert._apply_update_plan",
            side_effect=OperationalError("deadlock detected"),
        ):
            deadlock = self.post(self.payload([{"external_id": "race-1", "name": "Changed Concurrently"}]))
        self.assertEqual(deadlock.status_code, status.HTTP_200_OK, deadlock.data)
        self.assertEqual(deadlock.json()["results"][0]["conflict"]["code"], "CONCURRENT_WRITE")

    def test_update_only_skips_unmatched_items(self):
        response = self.post(
            self.payload(
                [{"external_id": "missing-1", "serial_number": "MISSING-SN", "name": "Skipped"}],
                mode="update_only",
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        body = response.json()
        self.assertEqual(body["results"][0]["action"], "skipped")
        self.assertEqual(body["summary"]["skipped"], 1)
        self.assertEqual(Asset.all_objects.filter(tenant=self.tenant).count(), 0)


class AtomicModeAPITests(DiscoveryUpsertAPITestCase):
    def test_atomic_conflict_returns_409_with_report_and_rolls_back(self):
        tag_owner = self.make_asset(asset_tag="ATOMIC-TAG")
        response = self.post(
            self.payload(
                [
                    {
                        "external_id": "atomic-ok",
                        "serial_number": "ATOMIC-OK-SN",
                        "asset_tag": "ATOMIC-NEW-TAG",
                        "name": "Would Create",
                    },
                    {
                        "external_id": "atomic-bad",
                        "serial_number": "ATOMIC-BAD-SN",
                        "asset_tag": "ATOMIC-TAG",
                        "name": "Collides",
                    },
                ],
                atomic=True,
            )
        )
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT, response.data)
        body = response.json()
        self.assertTrue(body["atomic"])
        self.assertEqual(body["summary"]["created"], 1)
        self.assertEqual(body["summary"]["conflicts"], 1)
        self.assertEqual(len(body["results"]), 2)
        self.assertEqual(body["results"][1]["conflict"]["code"], "ASSET_TAG_COLLISION")
        self.assertFalse(Asset.objects.filter(asset_tag="ATOMIC-NEW-TAG").exists())
        self.assertFalse(AssetDiscoveryLink.objects.filter(external_id="atomic-ok").exists())
        self.assertTrue(Asset.objects.filter(pk=tag_owner.pk).exists())

    def test_atomic_item_error_returns_400_with_report_and_rolls_back(self):
        response = self.post(
            self.payload(
                [
                    {
                        "external_id": "atomic-error-ok",
                        "serial_number": "ATOMIC-ERR-OK-SN",
                        "name": "Would Create",
                    },
                    {
                        "external_id": "atomic-error-bad",
                        "serial_number": "ATOMIC-ERR-BAD-SN",
                        "name": "Bad Status",
                        "status": "no-such-status",
                    },
                ],
                atomic=True,
            )
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        body = response.json()
        self.assertEqual(body["summary"]["created"], 1)
        self.assertEqual(body["summary"]["errors"], 1)
        self.assertEqual(body["results"][1]["action"], "error")
        self.assertFalse(Asset.all_objects.filter(tenant=self.tenant).exists())

    def test_atomic_runtime_conflict_returns_409_and_rolls_back(self):
        for index in range(1, 4):
            self.post(
                self.payload(
                    [
                        {
                            "external_id": f"atomic-race-{index}",
                            "serial_number": f"ATOMIC-RACE-SN-{index}",
                            "name": f"Original {index}",
                        }
                    ]
                )
            )

        original_apply = discovery_upsert_service._apply_update_plan

        def raise_for_second(plan, ctx):
            if plan.item.external_id == "atomic-race-2":
                raise IntegrityError("simulated concurrent write")
            return original_apply(plan, ctx)

        with patch("assets.services.discovery_upsert._apply_update_plan", side_effect=raise_for_second):
            response = self.post(
                self.payload(
                    [
                        {"external_id": "atomic-race-1", "name": "Changed 1"},
                        {"external_id": "atomic-race-2", "name": "Changed 2"},
                        {"external_id": "atomic-race-3", "name": "Changed 3"},
                    ],
                    atomic=True,
                )
            )
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT, response.data)
        body = response.json()
        self.assertEqual([result["action"] for result in body["results"]], ["update", "conflict", "update"])
        self.assertEqual(body["results"][1]["conflict"]["code"], "CONCURRENT_WRITE")
        for index in range(1, 4):
            asset = Asset.objects.get(serial_number=f"ATOMIC-RACE-SN-{index}")
            self.assertEqual(asset.name, f"Original {index}")

    def test_non_atomic_batch_keeps_successes_and_reports_errors_with_200(self):
        response = self.post(
            self.payload(
                [
                    {"external_id": "mixed-ok", "serial_number": "MIXED-OK-SN", "name": "Created"},
                    {
                        "external_id": "mixed-bad",
                        "serial_number": "MIXED-BAD-SN",
                        "name": "Bad",
                        "status": "no-such-status",
                    },
                ]
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        body = response.json()
        self.assertEqual(body["summary"]["created"], 1)
        self.assertEqual(body["summary"]["errors"], 1)
        self.assertTrue(Asset.objects.filter(serial_number="MIXED-OK-SN").exists())
        self.assertFalse(Asset.objects.filter(serial_number="MIXED-BAD-SN").exists())


class SchemaAndBoundsAPITests(DiscoveryUpsertAPITestCase):
    def test_non_object_json_envelope_returns_400(self):
        response = self.post([])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_batch_envelope_and_unknown_keys_fail_fast(self):
        valid_item = {"external_id": "schema-1", "serial_number": "SCHEMA-SN-1", "name": "Schema"}
        bad_envelopes = [
            {"items": [valid_item]},
            {"source": "jamf"},
            {"source": "jamf", "items": []},
            {"source": "jamf", "items": "not-a-list"},
            {"source": "jamf", "items": [valid_item], "typo": True},
            {"source": "jamf", "items": [valid_item], "tenant": self.tenant.pk},
            {"source": "jamf", "items": [1]},
            {"source": "jamf", "items": [{**valid_item, "typo": True}]},
            {"source": "jamf", "items": [{**valid_item, "specification_patch": {"typo": {}}}]},
            {"source": "jamf", "items": [{**valid_item, "installed_software": [{"name": "App", "typo": "x"}]}]},
        ]
        for payload in bad_envelopes:
            with self.subTest(payload=payload):
                response = self.post(payload)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        self.assertEqual(Asset.all_objects.filter(tenant=self.tenant).count(), 0)

    def test_batch_controls_validation_returns_400(self):
        valid_item = {"external_id": "controls-1", "serial_number": "CONTROLS-SN", "name": "Controls"}
        invalid_controls = [
            {"source": "Bad Source!"},
            {"source": "JAMF"},
            {"source": " jamf"},
            {"source": None},
            {"mode": "replace"},
            {"software_sync_mode": "upsert"},
            {"atomic": "yes"},
            {"create_missing_catalog": 1},
            {"default_status": 42},
            {"default_status": "no-such-status"},
        ]
        for controls in invalid_controls:
            with self.subTest(controls=controls):
                payload = self.payload([valid_item], **controls)
                response = self.post(payload)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        self.assertEqual(Asset.all_objects.filter(tenant=self.tenant).count(), 0)

    def test_batch_bound_follows_setting_and_defaults_to_200(self):
        self.assertEqual(settings.ITAMBOX_DISCOVERY_MAX_BATCH_SIZE, 200)
        with override_settings(ITAMBOX_DISCOVERY_MAX_BATCH_SIZE=2):
            accepted = self.post(
                self.payload(
                    [
                        {"external_id": "bound-1", "serial_number": "BOUND-SN-1"},
                        {"external_id": "bound-2", "serial_number": "BOUND-SN-2"},
                    ],
                    dry_run=True,
                )
            )
            self.assertEqual(accepted.status_code, status.HTTP_200_OK, accepted.data)
            rejected = self.post(
                self.payload(
                    [
                        {"external_id": "bound-1", "serial_number": "BOUND-SN-1"},
                        {"external_id": "bound-2", "serial_number": "BOUND-SN-2"},
                        {"external_id": "bound-3", "serial_number": "BOUND-SN-3"},
                    ],
                    dry_run=True,
                )
            )
            self.assertEqual(rejected.status_code, status.HTTP_400_BAD_REQUEST, rejected.data)

        default_items = [{"external_id": f"default-{index}"} for index in range(201)]
        default_rejected = self.post(self.payload(default_items, dry_run=True))
        self.assertEqual(default_rejected.status_code, status.HTTP_400_BAD_REQUEST, default_rejected.data)
        self.assertFalse(Asset.all_objects.filter(tenant=self.tenant).exists())

    def test_item_level_validation_errors_are_reported_per_item(self):
        items = [
            {"external_id": 123, "name": 5, "last_seen_at": 123, "facts": []},
            {"external_id": "   ", "serial_number": "S" * 101, "asset_tag": "T" * 51, "name": "N" * 256},
            {
                "serial_number": "BAD-DATES",
                "last_seen_at": "not-a-date",
                "installed_software": [
                    {"name": "App One", "install_date": 123},
                    {"name": "App Two", "install_date": "not-a-date", "last_seen_at": "also-not-a-date"},
                ],
            },
            {"serial_number": "BAD-PATCH", "specification_patch": []},
            {"serial_number": "BAD-PATCH-SET", "specification_patch": {"set": []}},
            {"serial_number": "BAD-SOFTWARE", "installed_software": "nope"},
            {"serial_number": "BAD-SW-ENTRY", "installed_software": [1, {"name": "   "}]},
            {
                "serial_number": "DUP-SW",
                "installed_software": [
                    {"name": "Duplicate App", "version": "1.0"},
                    {"name": "duplicate app", "version": "1.0"},
                ],
            },
            {"name": "Missing Match Key"},
        ]
        response = self.post(self.payload(items))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        body = response.json()
        self.assertEqual([result["action"] for result in body["results"]], ["error"] * len(items))
        for result in body["results"]:
            self.assertTrue(result["errors"])
        self.assertEqual(body["summary"]["errors"], len(items))
        self.assertEqual(Asset.all_objects.filter(tenant=self.tenant).count(), 0)

    def test_openapi_documents_batch_and_software_bounds(self):
        # Lazy import: drf_spectacular must not load before DRF has finished initializing.
        from drf_spectacular.generators import SchemaGenerator

        schema = SchemaGenerator().get_schema(request=None, public=True)
        components = schema["components"]["schemas"]
        items = components["DiscoveryUpsertInputRequest"]["properties"]["items"]
        self.assertEqual(items["minItems"], 1)
        self.assertEqual(items["maxItems"], MAX_BATCH_SIZE)
        installed = components["DiscoveryItemRequest"]["properties"]["installed_software"]
        self.assertEqual(installed["maxItems"], MAX_INSTALLED_SOFTWARE)

    def test_batch_bound_clamps_non_positive_setting_to_one(self):
        item = {"external_id": "clamp-1", "serial_number": "CLAMP-SN-1"}
        with override_settings(ITAMBOX_DISCOVERY_MAX_BATCH_SIZE=0):
            accepted = self.post(self.payload([item], dry_run=True))
            self.assertEqual(accepted.status_code, status.HTTP_200_OK, accepted.data)
            rejected = self.post(
                self.payload(
                    [item, {"external_id": "clamp-2", "serial_number": "CLAMP-SN-2"}],
                    dry_run=True,
                )
            )
            self.assertEqual(rejected.status_code, status.HTTP_400_BAD_REQUEST, rejected.data)

    def test_service_level_input_errors_use_structured_400_payload(self):
        cases = [
            self.payload([{"external_id": "facts-shape", "facts": {"blob": "a" * (64 * 1024)}}]),
            self.payload([{"external_id": "status-shape"}], default_status="no-such-status"),
        ]
        for payload in cases:
            with self.subTest(external_id=payload["items"][0]["external_id"]):
                response = self.post(payload)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
                body = response.json()
                self.assertEqual(set(body), {"detail", "errors"})
                self.assertEqual(body["detail"], body["errors"][0])

    def test_unexpected_service_input_error_does_not_leak_exception_details(self):
        payload = self.payload([{"external_id": "fallback-1", "serial_number": "FALLBACK-SN"}], dry_run=True)
        with patch.object(
            discovery_api,
            "upsert_discovered_assets",
            side_effect=discovery_api.DiscoveryUpsertInputError("sensitive internal detail"),
        ):
            response = self.post(payload)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        body = response.json()
        self.assertEqual(set(body), {"detail", "errors"})
        self.assertNotIn("sensitive internal detail", str(body))
        self.assertEqual(body["detail"], body["errors"][0])

    def test_default_status_validation_accepts_blank_and_known_slug(self):
        for index, default_status in enumerate(("", None, "available")):
            with self.subTest(default_status=default_status):
                response = self.post(
                    self.payload(
                        [{"external_id": f"status-ok-{index}", "serial_number": f"STATUS-OK-{index}"}],
                        dry_run=True,
                        default_status=default_status,
                    )
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_facts_and_installed_software_bounds_return_400(self):
        cases = [
            self.payload([{"external_id": "facts-keys", "facts": {f"k{index}": index for index in range(101)}}]),
            self.payload([{"external_id": "facts-bytes", "facts": {"blob": "a" * (64 * 1024)}}]),
            self.payload(
                [
                    {
                        "external_id": "sw-bound",
                        "installed_software": [{"name": f"App {index}", "version": "1"} for index in range(2001)],
                    }
                ]
            ),
        ]
        for payload in cases:
            with self.subTest(external_id=payload["items"][0]["external_id"]):
                response = self.post(payload)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        self.assertEqual(Asset.all_objects.filter(tenant=self.tenant).count(), 0)


class RateLimitTests(DiscoveryUpsertAPITestCase):
    def test_discovery_upsert_scope_throttles_bursts(self):
        payload = self.payload(
            [{"external_id": "throttle-1", "serial_number": "THROTTLE-SN", "name": "Throttled"}],
            dry_run=True,
        )
        with patch.object(ScopedRateThrottle, "THROTTLE_RATES", {"discovery_upsert": "2/min"}):
            statuses = [self.post(payload).status_code for _ in range(3)]
        self.assertEqual(statuses, [200, 200, 429])

"""Service-level contract tests for discovery upserts (#1260, WP2)."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime
from datetime import timezone as dt_timezone
from unittest.mock import PropertyMock, patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, OperationalError
from django.test import TestCase

from assets.archive_services import archive_asset, restore_asset
from assets.models import (
    Asset,
    AssetAssignment,
    AssetDiscoveryLink,
    AssetRole,
    AssetTagSequence,
    AssetType,
    AssetTypeFieldset,
    Category,
    Manufacturer,
    StatusLabel,
)
from assets.services.discovery_upsert import (
    MAX_BATCH_SIZE,
    DiscoveryUpsertInputError,
    upsert_discovered_assets,
)
from assets.services.specifications.contracts import CommandRejectedDTO, DomainIssueDTO
from core.archive_handlers import ArchiveBlocked
from core.models import ObjectChange
from core.tests.mixins import TenantTestMixin
from extras.models import CustomField, CustomFieldset, CustomFieldsetField
from itambox.middleware import _current_user, _request_id
from organization.models import AssetHolder, CostCenter, Location, Site, Tenant
from software.models import InstalledSoftware, Software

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


@contextmanager
def acting_as(user=None):
    request_token = _request_id.set(uuid4())
    user_token = _current_user.set(user)
    try:
        yield
    finally:
        _request_id.reset(request_token)
        _current_user.reset(user_token)


def object_changes(instance):
    content_type = ContentType.objects.get_for_model(instance.__class__)
    return ObjectChange._base_manager.filter(changed_object_type=content_type, changed_object_id=instance.pk)


class DiscoveryUpsertTestCase(TenantTestMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        from core.management.commands.seed_data import Command

        for name, slug, stype, color in Command._status_label_defs():
            StatusLabel.objects.get_or_create(
                slug=slug,
                defaults={"name": name, "type": stype, "color": color},
            )
        for name, slug in (("Laptop", "laptops"), ("Desktop", "desktops")):
            Category.objects.get_or_create(
                slug=slug,
                defaults={"name": name, "applies_to": {"asset": True}},
            )
        super().setUpTestData()

    def setUp(self):
        self.setup_tenant_context(
            name="Discovery Tenant",
            slug="discovery-tenant",
            permissions=list(ALL_PERMISSIONS),
        )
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
        self.location = Location.objects.create(
            name="Berlin HQ",
            slug="berlin-hq",
            site=self.site,
            tenant=self.tenant,
        )
        self.cost_center = CostCenter.objects.create(
            name="Eng Core",
            slug="eng-core",
            code="CC-ENG",
            tenant=self.tenant,
        )

    def upsert(self, items, *, actor=None, tenant=None, **kwargs):
        actor = actor or self.tenant_user
        tenant = tenant or self.tenant
        with self.tenant_context(tenant), acting_as(actor):
            return upsert_discovered_assets(tenant, actor, kwargs.pop("source", "jamf"), items, **kwargs)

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
        role = self.tenant_role.__class__.objects.create(
            tenant=tenant,
            name=f"Limited {uuid4().hex[:6]}",
            permissions=permissions,
        )
        user = User.objects.create_user(username=f"limited_{uuid4().hex[:8]}", password="password")
        self.grant(user, tenant, role)
        return user

    def add_custom_field(self, asset_type, name, *, required=False, field_type=CustomField.FIELD_TYPE_TEXT):
        field = CustomField.objects.create(
            name=name,
            namespace="local",
            label=name.replace("_", " ").title(),
            field_type=field_type,
            activation=CustomField.ACTIVATION_COMPOSED,
            required=required,
            management_kind=CustomField.MANAGEMENT_LOCAL,
        )
        field.object_types.add(ContentType.objects.get_for_model(Asset))
        fieldset = CustomFieldset.objects.create(
            namespace="local",
            slug=f"discovery-{name}-{uuid4().hex[:8]}",
            label=name,
            management_kind=CustomFieldset.MANAGEMENT_LOCAL,
        )
        CustomFieldsetField.objects.create(fieldset=fieldset, custom_field=field, position=1)
        AssetTypeFieldset.objects.create(asset_type=asset_type, fieldset=fieldset, position=1)
        return field


class CreateAndIdempotencyTests(DiscoveryUpsertTestCase):
    def test_create_asset_link_and_primary_user_hint(self):
        # A holder with the matching UPN proves the hint is read-only and matched.
        AssetHolder.objects.create(
            first_name="Alice",
            last_name="Example",
            tenant=self.tenant,
            upn="alice@example.com",
        )
        response = self.upsert(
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
        self.assertEqual(response["summary"]["total"], 1)
        self.assertEqual(response["summary"]["created"], 1)
        result = response["results"][0]
        self.assertEqual(result["action"], "create")
        self.assertIsNone(result["matched_by"])
        self.assertIsNotNone(result["asset_id"])
        self.assertEqual(result["asset_tag"], "ASSET-000001")
        self.assertEqual(result["changes"]["name"], {"from": None, "to": "MBP-Alice-01"})
        self.assertEqual(result["changes"]["asset_tag"], {"from": None, "to": "ASSET-000001"})
        self.assertEqual(result["changes"]["status"], {"from": None, "to": "available"})
        self.assertEqual(result["warnings"], [])
        self.assertIsNone(result["conflict"])
        self.assertIsNone(result["errors"])
        self.assertEqual(
            set(result["facts_updated"]),
            {"os_version", "mdm_enrolled", "primary_user_upn", "primary_user_matched"},
        )

        asset = Asset.objects.get(pk=result["asset_id"])
        self.assertEqual(asset.tenant_id, self.tenant.pk)
        self.assertEqual(asset.serial_number, "C02ZN123MD6R")
        self.assertEqual(asset.asset_tag, "ASSET-000001")
        self.assertEqual(asset.asset_type_id, self.asset_type.pk)
        self.assertEqual(asset.location_id, self.location.pk)
        self.assertEqual(asset.cost_center_id, self.cost_center.pk)
        self.assertEqual(asset.status_id, self.status_deployable.pk)

        link = AssetDiscoveryLink.objects.get(tenant=self.tenant, source="jamf", external_id="jamf-device-4821")
        self.assertEqual(link.asset_id, asset.pk)
        self.assertEqual(link.facts["primary_user_upn"], "alice@example.com")
        self.assertIs(link.facts["primary_user_matched"], True)
        self.assertEqual(link.facts["os_version"], "15.2")
        self.assertTrue(link.last_payload_hash)
        self.assertEqual(link.last_seen_at, datetime(2026, 12, 24, 20, 15, tzinfo=dt_timezone.utc))
        self.assertGreaterEqual(object_changes(asset).count(), 1)
        self.assertGreaterEqual(object_changes(link).count(), 1)
        self.assertFalse(AssetAssignment.objects.filter(asset=asset).exists())

    def test_identical_resend_is_unchanged_without_audit_noise(self):
        item = {
            "external_id": "heartbeat-1",
            "serial_number": "HB-0001",
            "name": "Heartbeat Laptop",
            "manufacturer": "Apple",
            "model": "MacBook Pro 14",
            "last_seen_at": "2026-12-24T20:00:00Z",
            "facts": {"os_version": "15.2"},
        }
        first = self.upsert([item])
        asset = Asset.objects.get(pk=first["results"][0]["asset_id"])
        link = AssetDiscoveryLink.objects.get(asset=asset, source="jamf")
        asset_changes_before = object_changes(asset).count()
        link_changes_before = object_changes(link).count()

        second = self.upsert([{**item, "last_seen_at": "2026-12-24T21:00:00Z"}])

        result = second["results"][0]
        self.assertEqual(result["action"], "unchanged")
        self.assertEqual(result["matched_by"], "external_id")
        self.assertEqual(result["changes"], {})
        self.assertEqual(result["facts_updated"], [])
        self.assertEqual(second["summary"]["unchanged"], 1)
        link.refresh_from_db()
        self.assertEqual(link.last_seen_at, datetime(2026, 12, 24, 21, 0, tzinfo=dt_timezone.utc))
        self.assertEqual(object_changes(asset).count(), asset_changes_before)
        self.assertEqual(object_changes(link).count(), link_changes_before)

    def test_dry_run_creates_nothing_and_never_advances_tag_sequence(self):
        sequence = AssetTagSequence.objects.create(
            tenant=self.tenant,
            prefix="LAP-",
            next_value=5,
            zero_padding=4,
        )
        response = self.upsert(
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
        result = response["results"][0]
        self.assertTrue(response["dry_run"])
        self.assertEqual(result["action"], "create")
        self.assertEqual(result["asset_tag"], "LAP-0005")
        self.assertEqual(result["changes"]["asset_tag"], {"from": None, "to": "LAP-0005"})
        self.assertEqual(AssetDiscoveryLink.all_objects.filter(source="jamf").count(), 0)
        self.assertEqual(Asset.all_objects.filter(tenant=self.tenant).count(), 0)
        self.assertEqual(ObjectChange._base_manager.count(), 0)
        sequence.refresh_from_db()
        self.assertEqual(sequence.next_value, 5)

    def test_dry_run_reports_updates_without_mutating(self):
        first = self.upsert(
            [
                {
                    "external_id": "dry-update",
                    "serial_number": "DRY-UP-1",
                    "name": "Old Name",
                }
            ]
        )
        asset = Asset.objects.get(pk=first["results"][0]["asset_id"])
        changes_before = object_changes(asset).count()
        response = self.upsert(
            [{"external_id": "dry-update", "name": "New Name", "facts": {"os_version": "15.3"}}],
            dry_run=True,
        )
        result = response["results"][0]
        self.assertEqual(result["action"], "update")
        self.assertEqual(result["changes"]["name"], {"from": "Old Name", "to": "New Name"})
        self.assertEqual(result["facts_updated"], ["os_version"])
        asset.refresh_from_db()
        self.assertEqual(asset.name, "Old Name")
        self.assertEqual(object_changes(asset).count(), changes_before)
        self.assertEqual(AssetDiscoveryLink.objects.get(asset=asset, source="jamf").facts, {})


class MatchingMatrixTests(DiscoveryUpsertTestCase):
    def test_serial_match_attaches_link_case_insensitively(self):
        asset = self.make_asset(serial_number="C02ABC", asset_tag="LAP-0042")
        response = self.upsert(
            [
                {
                    "external_id": "jamf-serial-1",
                    "serial_number": "c02abc",
                    "name": "Updated Name",
                }
            ]
        )
        result = response["results"][0]
        self.assertEqual(result["action"], "update")
        self.assertEqual(result["matched_by"], "serial_number")
        self.assertEqual(result["asset_id"], asset.pk)
        self.assertEqual(result["changes"]["name"]["to"], "Updated Name")
        link = AssetDiscoveryLink.objects.get(asset=asset, source="jamf")
        self.assertEqual(link.external_id, "jamf-serial-1")
        self.assertEqual(Asset.objects.filter(tenant=self.tenant).count(), 1)

    def test_external_match_backfills_blank_serial(self):
        first = self.upsert([{"external_id": "ext-backfill", "name": "No Serial Device", "status": "available"}])
        asset = Asset.objects.get(pk=first["results"][0]["asset_id"])
        self.assertEqual(asset.serial_number, "")

        second = self.upsert([{"external_id": "ext-backfill", "serial_number": "NEW-SERIAL-1", "name": "Renamed"}])
        result = second["results"][0]
        self.assertEqual(result["action"], "update")
        self.assertEqual(result["matched_by"], "external_id")
        self.assertEqual(result["changes"]["serial_number"], {"from": "", "to": "NEW-SERIAL-1"})
        asset.refresh_from_db()
        self.assertEqual(asset.serial_number, "NEW-SERIAL-1")

    def test_external_match_nonblank_different_serial_conflicts(self):
        asset = self.make_asset(serial_number="ORIGINAL")
        AssetDiscoveryLink.objects.create(
            tenant=self.tenant,
            asset=asset,
            source="jamf",
            external_id="ext-serial-mismatch",
        )
        response = self.upsert([{"external_id": "ext-serial-mismatch", "serial_number": "DIFFERENT", "name": "Nope"}])
        result = response["results"][0]
        self.assertEqual(result["action"], "conflict")
        self.assertEqual(result["conflict"]["code"], "SERIAL_MISMATCH")
        self.assertEqual(result["conflict"]["candidates"][0]["asset_id"], asset.pk)
        asset.refresh_from_db()
        self.assertNotEqual(asset.name, "Nope")

    def test_serial_match_with_other_active_external_id_conflicts(self):
        asset = self.make_asset(serial_number="SN-LINKED")
        AssetDiscoveryLink.objects.create(
            tenant=self.tenant,
            asset=asset,
            source="jamf",
            external_id="old-external",
        )
        response = self.upsert([{"external_id": "new-external", "serial_number": "SN-LINKED"}])
        result = response["results"][0]
        self.assertEqual(result["action"], "conflict")
        self.assertEqual(result["conflict"]["code"], "EXTERNAL_ID_MISMATCH")
        self.assertEqual(result["conflict"]["candidates"][0]["asset_id"], asset.pk)
        self.assertFalse(AssetDiscoveryLink.objects.filter(external_id="new-external").exists())

    def test_external_and_serial_matching_different_assets_is_collision(self):
        asset_a = self.make_asset(serial_number="SN-A")
        asset_b = self.make_asset(serial_number="SN-B")
        AssetDiscoveryLink.objects.create(
            tenant=self.tenant,
            asset=asset_a,
            source="jamf",
            external_id="collision-ext",
        )
        response = self.upsert([{"external_id": "collision-ext", "serial_number": "SN-B"}])
        result = response["results"][0]
        self.assertEqual(result["action"], "conflict")
        self.assertEqual(result["conflict"]["code"], "IDENTITY_COLLISION")
        candidates = {candidate["asset_id"]: candidate["matched_on"] for candidate in result["conflict"]["candidates"]}
        self.assertEqual(candidates, {asset_a.pk: "external_id", asset_b.pk: "serial_number"})

    def test_duplicates_inside_batch_conflict_all_participants(self):
        response = self.upsert(
            [
                {"external_id": "dup-1", "serial_number": "DUP-SN-1", "name": "First"},
                {"external_id": "dup-1", "serial_number": "DUP-SN-2", "name": "Second"},
                {"external_id": "other", "serial_number": "dup-sn-1", "name": "Third"},
            ]
        )
        actions = [result["action"] for result in response["results"]]
        self.assertEqual(actions, ["conflict", "conflict", "conflict"])
        for result in response["results"]:
            self.assertEqual(result["conflict"]["code"], "DUPLICATE_IN_BATCH")
        self.assertEqual(Asset.all_objects.count(), 0)
        self.assertEqual(response["summary"]["conflicts"], 3)

    def test_soft_deleted_serial_match_conflicts(self):
        asset = self.make_asset(serial_number="ARCHIVED-SN")
        asset.deleted_at = datetime(2026, 12, 1, tzinfo=dt_timezone.utc)
        asset.save(update_fields=["deleted_at"])
        response = self.upsert([{"external_id": "soft-1", "serial_number": "archived-sn", "name": "Clone"}])
        result = response["results"][0]
        self.assertEqual(result["action"], "conflict")
        self.assertEqual(result["conflict"]["code"], "SOFT_DELETED_MATCH")
        self.assertEqual(Asset.all_objects.filter(tenant=self.tenant).count(), 1)

    def test_asset_tag_collision_including_soft_deleted_rows(self):
        deleted_owner = self.make_asset(asset_tag="TAG-COLLIDE", serial_number="TAG-OTHER-SN")
        Asset.all_objects.filter(pk=deleted_owner.pk).update(deleted_at=datetime(2026, 12, 1, tzinfo=dt_timezone.utc))
        response = self.upsert(
            [
                {
                    "external_id": "tag-1",
                    "serial_number": "TAG-SN-1",
                    "asset_tag": "TAG-COLLIDE",
                    "name": "New Device",
                }
            ]
        )
        result = response["results"][0]
        self.assertEqual(result["action"], "conflict")
        self.assertEqual(result["conflict"]["code"], "ASSET_TAG_COLLISION")

        second = self.upsert(
            [
                {
                    "external_id": "tag-2",
                    "serial_number": "TAG-SN-2",
                    "asset_tag": "TAG-FREE",
                    "name": "New Device",
                }
            ]
        )
        self.assertEqual(second["results"][0]["action"], "create")

    def test_default_status_applies_only_to_creation(self):
        created = self.upsert(
            [{"external_id": "default-status-1", "serial_number": "DEFAULT-STATUS-SN", "name": "Default Status"}],
            default_status="decommissioned",
        )["results"][0]
        self.assertEqual(created["action"], "create")
        asset = Asset.objects.get(pk=created["asset_id"])
        self.assertEqual(asset.status_id, self.status_undeployable.pk)

        updated = self.upsert(
            [{"external_id": "default-status-1", "name": "Default Status"}],
            default_status="retired",
        )["results"][0]
        self.assertEqual(updated["action"], "unchanged")
        asset.refresh_from_db()
        self.assertEqual(asset.status_id, self.status_undeployable.pk)

    def test_concurrent_unique_conflict_maps_to_structured_conflict(self):
        first = self.upsert([{"external_id": "race-1", "serial_number": "RACE-SN-1", "name": "Race Laptop"}])[
            "results"
        ][0]
        asset = Asset.objects.get(pk=first["asset_id"])
        with patch(
            "assets.services.discovery_upsert._apply_update_plan",
            side_effect=IntegrityError("duplicate key value violates unique constraint"),
        ):
            response = self.upsert([{"external_id": "race-1", "name": "Changed Concurrently"}])
        result = response["results"][0]
        self.assertEqual(result["action"], "conflict")
        self.assertEqual(result["conflict"]["code"], "CONCURRENT_WRITE")
        asset.refresh_from_db()
        self.assertEqual(asset.name, "Race Laptop")

    def test_update_only_skips_unmatched_items(self):
        response = self.upsert(
            [{"external_id": "missing-1", "serial_number": "MISSING-SN", "name": "Skipped"}],
            mode="update_only",
        )
        result = response["results"][0]
        self.assertEqual(result["action"], "skipped")
        self.assertEqual(response["summary"]["skipped"], 1)
        self.assertEqual(Asset.all_objects.count(), 0)

    def test_status_deployed_and_illegal_transition_conflict(self):
        deployed = self.upsert(
            [
                {
                    "external_id": "status-1",
                    "serial_number": "STATUS-SN-1",
                    "name": "Deployed Attempt",
                    "status": "in-use",
                }
            ]
        )["results"][0]
        self.assertEqual(deployed["action"], "conflict")
        self.assertEqual(deployed["conflict"]["code"], "INVALID_STATUS_TRANSITION")

        asset = self.make_asset(serial_number="STATUS-SN-2", status=self.status_archived)
        illegal = self.upsert([{"external_id": "status-2", "serial_number": "STATUS-SN-2", "status": "available"}])[
            "results"
        ][0]
        self.assertEqual(illegal["action"], "conflict")
        self.assertEqual(illegal["conflict"]["code"], "INVALID_STATUS_TRANSITION")
        asset.refresh_from_db()
        self.assertEqual(asset.status_id, self.status_archived.pk)

    def test_disposed_asset_rejects_mutations_and_warns_on_facts_only(self):
        from assets.models import AssetDisposal

        asset = self.make_asset(serial_number="DISPOSED-SN", status=self.status_archived)
        AssetDisposal.objects.create(asset=asset, disposal_date=date.today())

        blocked = self.upsert([{"external_id": "disp-1", "serial_number": "DISPOSED-SN", "name": "Changed"}])[
            "results"
        ][0]
        self.assertEqual(blocked["action"], "conflict")
        self.assertEqual(blocked["conflict"]["code"], "DISPOSED_ASSET_IMMUTABLE")
        asset.refresh_from_db()
        self.assertNotEqual(asset.name, "Changed")

        heartbeat = self.upsert(
            [
                {
                    "external_id": "disp-1",
                    "serial_number": "DISPOSED-SN",
                    "facts": {"os_version": "15.2"},
                }
            ]
        )["results"][0]
        self.assertEqual(heartbeat["action"], "update")
        self.assertEqual(heartbeat["warnings"], ["matched_disposed_asset"])
        link = AssetDiscoveryLink.objects.get(asset=asset, source="jamf")
        self.assertEqual(link.facts["os_version"], "15.2")


class SpecificationAndSoftwareTests(DiscoveryUpsertTestCase):
    def test_specification_patch_validates_and_writes_via_canonical_service(self):
        self.add_custom_field(self.asset_type, "ram_gb")
        created = self.upsert(
            [
                {
                    "external_id": "spec-1",
                    "serial_number": "SPEC-SN-1",
                    "name": "Spec Laptop",
                    "manufacturer": "Apple",
                    "model": "MacBook Pro 14",
                    "category": "laptops",
                }
            ]
        )
        asset_id = created["results"][0]["asset_id"]

        response = self.upsert(
            [
                {
                    "external_id": "spec-1",
                    "specification_patch": {"set": {"ram_gb": "36"}},
                }
            ]
        )
        result = response["results"][0]
        self.assertEqual(result["action"], "update")
        self.assertEqual(result["specification_changes"], {"ram_gb": {"from": None, "to": "36"}})
        asset = Asset.objects.get(pk=asset_id)
        self.assertEqual(asset.custom_field_data, {"ram_gb": "36"})

        cleared = self.upsert(
            [
                {
                    "external_id": "spec-1",
                    "specification_patch": {"clear": ["ram_gb"]},
                }
            ]
        )["results"][0]
        self.assertEqual(cleared["specification_changes"], {"ram_gb": {"from": "36", "to": None}})
        asset.refresh_from_db()
        self.assertEqual(asset.custom_field_data, {})

    def test_invalid_specification_key_is_item_error_without_mutation(self):
        self.add_custom_field(self.asset_type, "ram_gb")
        response = self.upsert(
            [
                {
                    "external_id": "spec-bad",
                    "serial_number": "SPEC-BAD-1",
                    "name": "Spec Laptop",
                    "manufacturer": "Apple",
                    "model": "MacBook Pro 14",
                    "category": "laptops",
                    "specification_patch": {"set": {"unknown_field": "x"}},
                }
            ]
        )
        result = response["results"][0]
        self.assertEqual(result["action"], "error")
        self.assertTrue(result["errors"])
        self.assertEqual(Asset.all_objects.count(), 0)

    def test_required_field_is_enforced_on_create(self):
        self.add_custom_field(self.asset_type, "cpu_model", required=True)
        response = self.upsert(
            [
                {
                    "external_id": "spec-required",
                    "serial_number": "SPEC-REQ-1",
                    "name": "Needs CPU",
                    "manufacturer": "Apple",
                    "model": "MacBook Pro 14",
                    "category": "laptops",
                }
            ]
        )
        result = response["results"][0]
        self.assertEqual(result["action"], "error")
        self.assertEqual(Asset.all_objects.count(), 0)

    def test_specification_type_switch_uses_destination_definition(self):
        self.add_custom_field(self.asset_type, "old_field")
        other_type = AssetType.objects.create(
            manufacturer=self.manufacturer,
            model="ThinkPad X1",
            slug="thinkpad-x1",
            category=self.category_laptop,
            asset_role=self.role_laptop,
        )
        lenovo = Manufacturer.objects.create(name="Lenovo", slug="lenovo")
        other_type.manufacturer = lenovo
        other_type.save()
        self.add_custom_field(other_type, "cpu_model")
        created = self.upsert(
            [
                {
                    "external_id": "switch-1",
                    "serial_number": "SWITCH-SN",
                    "name": "Switch Laptop",
                    "manufacturer": "Apple",
                    "model": "MacBook Pro 14",
                    "category": "laptops",
                }
            ]
        )
        asset_id = created["results"][0]["asset_id"]
        self.upsert(
            [
                {
                    "external_id": "switch-1",
                    "specification_patch": {"set": {"old_field": "kept-for-now"}},
                }
            ]
        )
        response = self.upsert(
            [
                {
                    "external_id": "switch-1",
                    "manufacturer": "Lenovo",
                    "model": "ThinkPad X1",
                    "specification_patch": {"set": {"cpu_model": "Intel Core Ultra 7"}},
                }
            ]
        )
        result = response["results"][0]
        self.assertEqual(result["action"], "update")
        self.assertIn("asset_type", result["changes"])
        asset = Asset.objects.get(pk=asset_id)
        self.assertEqual(asset.asset_type_id, other_type.pk)
        self.assertEqual(asset.custom_field_data.get("cpu_model"), "Intel Core Ultra 7")

    def test_software_merge_creates_updates_and_reuses_existing_catalog(self):
        first = self.upsert(
            [
                {
                    "external_id": "sw-1",
                    "serial_number": "SW-SN-1",
                    "name": "Software Laptop",
                    "last_seen_at": "2026-12-24T20:15:00Z",
                    "installed_software": [
                        {
                            "name": "Google Chrome",
                            "publisher": "Google LLC",
                            "version": "131.0",
                            "install_date": "2026-06-12",
                        },
                        {
                            "name": "Slack",
                            "publisher": "Salesforce",
                            "version": "4.40",
                        },
                    ],
                }
            ],
            create_missing_catalog=True,
            software_sync_mode="merge",
        )
        result = first["results"][0]
        self.assertEqual(result["action"], "create")
        self.assertEqual(result["software"], {"created": 2, "updated": 0, "unchanged": 0, "removed": 0})
        self.assertEqual(first["summary"]["software_upserted"], 2)
        software = Software.objects.get(tenant=self.tenant, name="Google Chrome")
        self.assertEqual(software.manufacturer.name, "Google LLC")
        installed = InstalledSoftware.objects.get(asset_id=result["asset_id"], software=software)
        self.assertEqual(installed.discovered_by_agent, "jamf")
        self.assertEqual(installed.version_detected, "131.0")
        self.assertEqual(installed.last_seen_date, datetime(2026, 12, 24, 20, 15, tzinfo=dt_timezone.utc))

        repeat = self.upsert(
            [
                {
                    "external_id": "sw-1",
                    "last_seen_at": "2026-12-24T20:15:00Z",
                    "installed_software": [
                        {
                            "name": "Google Chrome",
                            "publisher": "Google LLC",
                            "version": "131.0",
                            "install_date": "2026-06-12",
                        },
                        {
                            "name": "Slack",
                            "publisher": "Salesforce",
                            "version": "4.40",
                        },
                    ],
                }
            ],
            software_sync_mode="merge",
        )["results"][0]
        self.assertEqual(repeat["action"], "unchanged")
        self.assertEqual(repeat["software"], {"created": 0, "updated": 0, "unchanged": 2, "removed": 0})

        updated = self.upsert(
            [
                {
                    "external_id": "sw-1",
                    "installed_software": [
                        {
                            "name": "Google Chrome",
                            "version": "131.0",
                            "install_date": "2026-07-01",
                            "last_seen_at": "2026-12-25T10:00:00Z",
                        }
                    ],
                }
            ],
            software_sync_mode="merge",
        )["results"][0]
        self.assertEqual(updated["software"], {"created": 0, "updated": 1, "unchanged": 0, "removed": 0})
        installed.refresh_from_db()
        self.assertEqual(installed.install_date, date(2026, 7, 1))

    def test_merge_preserves_manual_software_origin_and_replace_keeps_it(self):
        created = self.upsert(
            [
                {
                    "external_id": "sw-merge-replace-1",
                    "serial_number": "SW-MERGE-REPLACE-SN",
                    "name": "Merge Replace Laptop",
                    "installed_software": [
                        {"name": "Manual App", "publisher": "Vendor", "version": "1.0"},
                    ],
                }
            ],
            create_missing_catalog=True,
        )["results"][0]
        asset_id = created["asset_id"]
        software = Software.objects.get(tenant=self.tenant, name="Manual App")
        manual_row = InstalledSoftware.objects.create(
            asset_id=asset_id,
            software=software,
            version_detected="manual-1",
            discovered_by_agent="",
        )

        merged = self.upsert(
            [
                {
                    "external_id": "sw-merge-replace-1",
                    "installed_software": [{"name": "Manual App", "version": "manual-1"}],
                }
            ],
            software_sync_mode="merge",
        )["results"][0]
        self.assertEqual(merged["software"], {"created": 0, "updated": 0, "unchanged": 1, "removed": 0})
        manual_row.refresh_from_db()
        self.assertEqual(manual_row.discovered_by_agent, "")

        replaced = self.upsert(
            [
                {
                    "external_id": "sw-merge-replace-1",
                    "installed_software": [],
                }
            ],
            software_sync_mode="replace",
        )["results"][0]
        self.assertEqual(replaced["software"], {"created": 0, "updated": 0, "unchanged": 0, "removed": 1})
        manual_row.refresh_from_db()
        self.assertEqual(manual_row.discovered_by_agent, "")
        self.assertEqual(
            list(InstalledSoftware.objects.filter(asset_id=asset_id).values_list("pk", "version_detected")),
            [(manual_row.pk, "manual-1")],
        )

    def test_software_replace_removes_only_source_rows(self):
        first = self.upsert(
            [
                {
                    "external_id": "sw-replace-1",
                    "serial_number": "SW-REP-SN",
                    "name": "Replace Laptop",
                    "installed_software": [
                        {"name": "App One", "publisher": "Vendor One", "version": "1.0"},
                        {"name": "App Two", "publisher": "Vendor Two", "version": "2.0"},
                    ],
                }
            ],
            create_missing_catalog=True,
        )
        asset_id = first["results"][0]["asset_id"]
        manual_software = Software.objects.get(tenant=self.tenant, name="App One")
        manual_row = InstalledSoftware.objects.create(
            asset_id=asset_id,
            software=manual_software,
            version_detected="manual-version",
            discovered_by_agent="",
        )
        other_source = Software.objects.get(tenant=self.tenant, name="App Two")
        other_row = InstalledSoftware.objects.create(
            asset_id=asset_id,
            software=other_source,
            version_detected="other-version",
            discovered_by_agent="intune",
        )

        response = self.upsert(
            [
                {
                    "external_id": "sw-replace-1",
                    "installed_software": [
                        {"name": "App One", "publisher": "Vendor One", "version": "1.0"},
                    ],
                }
            ],
            software_sync_mode="replace",
        )
        result = response["results"][0]
        self.assertEqual(result["software"]["removed"], 1)
        self.assertEqual(
            InstalledSoftware.objects.filter(asset_id=asset_id)
            .values_list("software__name", "version_detected")
            .order_by("software__name", "version_detected")
            .count(),
            3,
        )
        self.assertTrue(InstalledSoftware.objects.filter(pk=manual_row.pk).exists())
        self.assertTrue(InstalledSoftware.objects.filter(pk=other_row.pk).exists())
        remaining = InstalledSoftware.objects.get(asset_id=asset_id, software__name="App One", version_detected="1.0")
        self.assertEqual(remaining.discovered_by_agent, "jamf")

    def test_software_ignore_and_missing_publisher(self):
        ignored = self.upsert(
            [
                {
                    "external_id": "sw-ignore-1",
                    "serial_number": "SW-IGN-SN",
                    "name": "Ignore Laptop",
                    "installed_software": [{"name": "App", "version": "1.0"}],
                }
            ],
            software_sync_mode="ignore",
        )["results"][0]
        self.assertIsNone(ignored["software"])
        self.assertEqual(InstalledSoftware.all_objects.count(), 0)

        missing_publisher = self.upsert(
            [
                {
                    "external_id": "sw-publisher-1",
                    "serial_number": "SW-PUB-SN",
                    "name": "Publisher Laptop",
                    "installed_software": [{"name": "Mystery", "publisher": "Unknown Vendor", "version": "1.0"}],
                }
            ],
            software_sync_mode="merge",
            create_missing_catalog=False,
        )["results"][0]
        self.assertEqual(missing_publisher["action"], "error")
        self.assertTrue(missing_publisher["errors"])

        dry = self.upsert(
            [
                {
                    "external_id": "sw-dry-1",
                    "serial_number": "SW-DRY-SN",
                    "name": "Dry Software Laptop",
                    "installed_software": [{"name": "Planned App", "publisher": "Planned Vendor", "version": "1.0"}],
                }
            ],
            software_sync_mode="merge",
            create_missing_catalog=True,
            dry_run=True,
        )["results"][0]
        self.assertEqual(dry["software"], {"created": 1, "updated": 0, "unchanged": 0, "removed": 0})
        self.assertEqual(Software.all_objects.count(), 0)
        self.assertEqual(InstalledSoftware.all_objects.count(), 0)


class ScopeRbacAndArchiveTests(DiscoveryUpsertTestCase):
    def test_tenant_isolation_prevents_cross_tenant_match_and_references(self):
        other_tenant = Tenant.objects.create(name="Other Tenant", slug="other-tenant")
        other_asset = Asset.objects.create(
            tenant=other_tenant,
            name="Other Asset",
            asset_tag="OTHER-TAG",
            serial_number="SHARED-SN",
            status=self.status_deployable,
        )
        AssetDiscoveryLink.objects.create(
            tenant=other_tenant,
            asset=other_asset,
            source="jamf",
            external_id="shared-ext",
        )
        other_site = Site.objects.create(name="Other Site", slug="other-site", tenant=other_tenant)
        Location.objects.create(name="Other Loc", slug="other-only", site=other_site, tenant=other_tenant)

        response = self.upsert(
            [
                {
                    "external_id": "shared-ext",
                    "serial_number": "SHARED-SN",
                    "asset_tag": "OTHER-TAG",
                    "name": "Tenant One Device",
                }
            ]
        )
        result = response["results"][0]
        self.assertEqual(result["action"], "create")
        created = Asset.objects.get(pk=result["asset_id"])
        self.assertEqual(created.tenant_id, self.tenant.pk)
        self.assertNotEqual(created.pk, other_asset.pk)
        other_asset.refresh_from_db()
        self.assertEqual(other_asset.name, "Other Asset")
        self.assertEqual(AssetDiscoveryLink.objects.filter(tenant=other_tenant).count(), 1)

        cross_reference = self.upsert(
            [
                {
                    "external_id": "cross-ref-1",
                    "serial_number": "CROSS-REF-SN",
                    "name": "Cross Ref",
                    "location": "other-only",
                }
            ]
        )["results"][0]
        self.assertEqual(cross_reference["action"], "error")
        self.assertIn("Unknown location", cross_reference["errors"][0])
        self.assertFalse(Asset.objects.filter(serial_number="CROSS-REF-SN").exists())

    def test_rbac_requires_asset_and_software_permissions(self):
        add_only = self.make_role_user(["assets.add_asset"])
        denied_update = self.upsert(
            [{"external_id": "rbac-1", "serial_number": "RBAC-SN-1", "name": "Create Allowed"}],
            actor=add_only,
        )
        self.assertEqual(denied_update["results"][0]["action"], "create")
        with self.assertRaises(PermissionDenied):
            self.upsert(
                [{"external_id": "rbac-1", "name": "Not Allowed"}],
                actor=add_only,
            )

        no_catalog = self.make_role_user(["assets.add_asset", "assets.change_asset"])
        with self.assertRaises(PermissionDenied):
            self.upsert(
                [{"external_id": "rbac-2", "serial_number": "RBAC-SN-2", "name": "No Catalog"}],
                actor=no_catalog,
                create_missing_catalog=True,
            )

        no_software = self.make_role_user(["assets.change_asset"])
        with self.assertRaises(PermissionDenied):
            self.upsert(
                [
                    {
                        "external_id": "rbac-3",
                        "serial_number": "RBAC-SN-3",
                        "name": "Software Denied",
                        "installed_software": [{"name": "App", "version": "1.0"}],
                    }
                ],
                actor=no_software,
                create_missing_catalog=True,
            )

    def test_unauthenticated_actor_is_rejected(self):
        with self.assertRaises(PermissionDenied):
            with self.tenant_context(self.tenant), acting_as(None):
                upsert_discovered_assets(None, None, "jamf", [{"external_id": "x", "serial_number": "y"}])

    def test_input_bounds_and_strict_envelope(self):
        with self.assertRaises(DiscoveryUpsertInputError):
            self.upsert([], dry_run=True)
        with self.assertRaises(DiscoveryUpsertInputError):
            self.upsert(
                [{"external_id": f"x{i}", "serial_number": f"s{i}"} for i in range(MAX_BATCH_SIZE + 1)],
                dry_run=True,
            )
        with self.assertRaises(DiscoveryUpsertInputError):
            self.upsert([{"external_id": "x", "serial_number": "s", "typo": True}], dry_run=True)
        with self.assertRaises(DiscoveryUpsertInputError):
            self.upsert([{"external_id": "x", "serial_number": "s"}], source="Bad Source!", dry_run=True)
        with self.assertRaises(DiscoveryUpsertInputError):
            self.upsert([{"external_id": "x", "serial_number": "s"}], source="JAMF", dry_run=True)
        with self.assertRaises(DiscoveryUpsertInputError):
            self.upsert([{"external_id": "x", "serial_number": "s"}], source=" jamf", dry_run=True)
        with self.assertRaises(DiscoveryUpsertInputError):
            self.upsert([{"external_id": "x", "serial_number": "s"}], dry_run="yes")
        with self.assertRaises(DiscoveryUpsertInputError):
            self.upsert(
                [{"external_id": "x", "serial_number": "s", "facts": {"blob": "x" * (64 * 1024)}}],
                dry_run=True,
            )

    def test_atomic_batch_rolls_back_when_any_item_conflicts(self):
        tag_owner = self.make_asset(asset_tag="ATOMIC-TAG")
        response = self.upsert(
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
        self.assertTrue(response["atomic"])
        self.assertEqual(response["summary"]["created"], 1)
        self.assertEqual(response["summary"]["conflicts"], 1)
        self.assertFalse(Asset.objects.filter(asset_tag="ATOMIC-NEW-TAG").exists())
        self.assertFalse(AssetDiscoveryLink.objects.filter(external_id="atomic-ok").exists())
        self.assertTrue(Asset.objects.filter(pk=tag_owner.pk).exists())

    def test_archive_and_restore_cascade_discovery_links(self):
        created = self.upsert(
            [{"external_id": "archive-1", "serial_number": "ARCHIVE-SN-1", "name": "Archived Device"}]
        )
        asset = Asset.objects.get(pk=created["results"][0]["asset_id"])
        link = AssetDiscoveryLink.objects.get(asset=asset, source="jamf")
        with self.tenant_context(self.tenant), acting_as(self.tenant_user):
            result = archive_asset(asset)
        self.assertIsNotNone(result.operation_id)
        link = AssetDiscoveryLink.all_objects.get(pk=link.pk)
        self.assertIsNotNone(link.deleted_at)
        self.assertEqual(link.archive_operation_id, result.operation_id)

        with self.tenant_context(self.tenant), acting_as(self.tenant_user):
            restore_asset(asset)
        link = AssetDiscoveryLink.all_objects.get(pk=link.pk)
        self.assertIsNone(link.deleted_at)
        self.assertIsNone(link.archive_operation_id)

    def test_restore_refuses_when_discovery_slot_was_reclaimed(self):
        created = self.upsert([{"external_id": "slot-1", "serial_number": "SLOT-SN-1", "name": "Slot Device"}])
        asset = Asset.objects.get(pk=created["results"][0]["asset_id"])
        with self.tenant_context(self.tenant), acting_as(self.tenant_user):
            archive_asset(asset)
        other = self.make_asset(serial_number="SLOT-SN-2")
        AssetDiscoveryLink.objects.create(
            tenant=self.tenant,
            asset=other,
            source="jamf",
            external_id="slot-1",
        )
        with self.tenant_context(self.tenant), acting_as(self.tenant_user):
            with self.assertRaises(ArchiveBlocked):
                restore_asset(asset)
        link = AssetDiscoveryLink.all_objects.get(asset=asset, source="jamf")
        self.assertIsNotNone(link.deleted_at)


class InputValidationTests(DiscoveryUpsertTestCase):
    def test_item_level_validation_errors_are_reported_per_item(self):
        cases = [
            {
                "external_id": 123,
                "name": 5,
                "last_seen_at": 123,
                "facts": [],
            },
            {
                "external_id": "   ",
                "serial_number": "S" * 101,
                "asset_tag": "T" * 51,
                "name": "N" * 256,
            },
            {
                "serial_number": "BAD-DATES",
                "last_seen_at": "not-a-date",
                "installed_software": [
                    {"name": "App One", "install_date": 123},
                    {"name": "App Two", "install_date": "not-a-date", "last_seen_at": "also-not-a-date"},
                    {"name": "App Three", "last_seen_at": 456},
                ],
            },
            {"serial_number": "BAD-PATCH", "specification_patch": []},
            {"serial_number": "BAD-PATCH-SET", "specification_patch": {"set": []}},
            {
                "serial_number": "BAD-PATCH-KEYS",
                "specification_patch": {
                    "set": {"": "x", 1: "y", "bad": {1, 2}},
                    "clear": "nope",
                },
            },
            {"serial_number": "BAD-CLEAR", "specification_patch": {"clear": ["", 5]}},
            {"serial_number": "BAD-SOFTWARE", "installed_software": "nope"},
            {"serial_number": "BAD-SW-ENTRY", "installed_software": [1, {"name": "   "}]},
            {
                "serial_number": "DUP-SW",
                "installed_software": [
                    {"name": "Duplicate App", "version": "1.0"},
                    {"name": "duplicate app", "version": "1.0"},
                ],
            },
            {"serial_number": "BAD-FACTS-NAN", "facts": {"value": float("nan")}},
            {"serial_number": "BAD-FACTS-OBJ", "facts": {"value": object()}},
            {"serial_number": "BAD-FACTS-KEY", "facts": {1: "value"}},
            {"name": "Missing Match Key"},
        ]
        for index, item in enumerate(cases):
            with self.subTest(index=index, item=item):
                result = self.upsert([item])["results"][0]
                self.assertEqual(result["action"], "error", result)
                self.assertTrue(result["errors"], result)
        self.assertEqual(Asset.all_objects.count(), 0)
        self.assertEqual(AssetDiscoveryLink.all_objects.count(), 0)

    def test_valid_nested_facts_and_naive_timestamp_are_accepted(self):
        result = self.upsert(
            [
                {
                    "external_id": "nested-facts",
                    "serial_number": "NESTED-FACTS-SN",
                    "name": "Nested Facts",
                    "last_seen_at": "2026-12-24T20:15:00",
                    "facts": {
                        "number": 2.5,
                        "items": [1, 2.5, None, True],
                        "nested": {"list": [1.5]},
                    },
                }
            ]
        )["results"][0]
        self.assertEqual(result["action"], "create")
        link = AssetDiscoveryLink.objects.get(external_id="nested-facts")
        self.assertEqual(link.last_seen_at, datetime(2026, 12, 24, 20, 15, tzinfo=dt_timezone.utc))
        self.assertEqual(link.facts["items"], [1, 2.5, None, True])
        self.assertEqual(link.facts["nested"], {"list": [1.5]})

    def test_merged_facts_are_bounded_across_repeated_pushes(self):
        first_facts = {f"first_{index}": index for index in range(60)}
        second_facts = {f"second_{index}": index for index in range(60)}
        created = self.upsert(
            [
                {
                    "external_id": "merged-facts-bound-1",
                    "serial_number": "MERGED-FACTS-BOUND-SN",
                    "name": "Merged Facts Bound",
                    "facts": first_facts,
                }
            ]
        )["results"][0]
        self.assertEqual(created["action"], "create")
        link = AssetDiscoveryLink.objects.get(external_id="merged-facts-bound-1")
        self.assertEqual(len(link.facts), 60)

        updated = self.upsert(
            [
                {
                    "external_id": "merged-facts-bound-1",
                    "facts": second_facts,
                }
            ]
        )["results"][0]
        self.assertEqual(updated["action"], "error", updated)
        self.assertEqual(updated["errors"], ["facts must not contain more than 100 top-level keys."])
        link.refresh_from_db()
        self.assertEqual(len(link.facts), 60)
        self.assertNotIn("second_0", link.facts)

        oversized = self.upsert(
            [
                {
                    "external_id": "merged-facts-bound-1",
                    "facts": {"blob": "a" * 65000},
                }
            ]
        )["results"][0]
        self.assertEqual(oversized["action"], "error", oversized)
        self.assertEqual(oversized["errors"], ["facts must not exceed 65536 bytes of JSON."])
        link.refresh_from_db()
        self.assertEqual(len(link.facts), 60)
        self.assertNotIn("blob", link.facts)

    def test_batch_envelope_and_control_validation(self):
        item = {"external_id": "envelope-1", "serial_number": "ENV-SN-1", "name": "Envelope"}
        invalid_calls = [
            (["not", "a", "list"], {}),
            ([1], {}),
            ([{**item, "facts": {f"k{i}": i for i in range(101)}}], {}),
            (
                [
                    {
                        **item,
                        "installed_software": [{"name": f"App {i}", "version": "1"} for i in range(2001)],
                    }
                ],
                {},
            ),
            ([{**item, "specification_patch": {"typo": {}}}], {}),
            ([{**item, "installed_software": [{"name": "App", "typo": "x"}]}], {}),
            ([item], {"mode": "replace"}),
            ([item], {"software_sync_mode": "upsert"}),
            ([item], {"default_status": 42}),
            ([item], {"atomic": "yes"}),
            ([item], {"create_missing_catalog": "yes"}),
            ([item], {"source": None}),
            ([item], {"default_status": "no-such-status"}),
        ]
        for index, (items, kwargs) in enumerate(invalid_calls):
            with self.subTest(index=index, kwargs=kwargs):
                with self.assertRaises(DiscoveryUpsertInputError):
                    self.upsert(items, dry_run=False, **kwargs)
        self.assertEqual(Asset.all_objects.count(), 0)

    def test_tenant_and_rbac_preconditions(self):
        item = {"external_id": "precondition-1", "serial_number": "PRE-SN-1", "name": "Precondition"}
        with self.tenant_context(self.tenant), acting_as(self.tenant_user):
            with self.assertRaises(PermissionDenied):
                upsert_discovered_assets(None, self.tenant_user, "jamf", [item])
        no_asset_perm = self.make_role_user(["software.add_software"])
        with self.assertRaises(PermissionDenied):
            self.upsert([item], actor=no_asset_perm)


class ReferenceResolutionTests(DiscoveryUpsertTestCase):
    def test_reference_and_catalog_resolution_errors(self):
        cases = [
            ({"serial_number": "REF-1", "name": "No Model", "manufacturer": "Apple"}, "model is required"),
            ({"serial_number": "REF-2", "name": "No Manufacturer", "model": "MacBook Pro 14"}, "manufacturer"),
            (
                {"serial_number": "REF-3", "name": "Category Only", "category": "laptops"},
                "category requires manufacturer and model",
            ),
            (
                {
                    "serial_number": "REF-4",
                    "name": "Wrong Category",
                    "manufacturer": "Apple",
                    "model": "MacBook Pro 14",
                    "category": "desktops",
                },
                "does not match the existing Asset Type's category",
            ),
            (
                {"serial_number": "REF-5", "name": "Unknown Maker", "manufacturer": "Unknown Maker", "model": "X"},
                "Unknown manufacturer",
            ),
            (
                {
                    "serial_number": "REF-6",
                    "name": "Unknown Type",
                    "manufacturer": "Apple",
                    "model": "MacBook Unknown",
                },
                "Unknown Asset Type",
            ),
            (
                {
                    "serial_number": "REF-7",
                    "name": "Unknown Refs",
                    "status": "no-such",
                    "asset_role": "no-such",
                    "location": "no-such",
                    "cost_center": "no-such",
                    "category": "no-such",
                },
                "Unknown status",
            ),
            ({"serial_number": "REF-8", "manufacturer": "Apple", "model": "MacBook Pro 14"}, "name is required"),
        ]
        for index, (item, expected) in enumerate(cases):
            with self.subTest(index=index, expected=expected):
                result = self.upsert([item])["results"][0]
                self.assertEqual(result["action"], "error", result)
                self.assertTrue(any(expected in error for error in result["errors"]), result["errors"])
        self.assertEqual(Asset.all_objects.count(), 0)

    def test_matched_asset_category_change_validation(self):
        created = self.upsert(
            [
                {
                    "external_id": "cat-match-1",
                    "serial_number": "CAT-MATCH-SN",
                    "name": "Category Laptop",
                    "manufacturer": "Apple",
                    "model": "MacBook Pro 14",
                    "category": "laptops",
                }
            ]
        )["results"][0]
        self.assertEqual(created["action"], "create")

        mismatch = self.upsert([{"external_id": "cat-match-1", "category": "desktops"}])["results"][0]
        self.assertEqual(mismatch["action"], "error")
        self.assertIn("does not match", mismatch["errors"][0])

        same = self.upsert([{"external_id": "cat-match-1", "category": "laptops"}])["results"][0]
        self.assertEqual(same["action"], "unchanged")

    def test_create_missing_catalog_materializes_manufacturer_and_type_once(self):
        items = [
            {
                "external_id": "new-catalog-1",
                "serial_number": "NEW-CAT-SN-1",
                "name": "ThinkPad One",
                "manufacturer": "Lenovo",
                "model": "ThinkPad T14",
                "category": "laptops",
                "asset_role": "laptop",
            },
            {
                "external_id": "new-catalog-2",
                "serial_number": "NEW-CAT-SN-2",
                "name": "ThinkPad Two",
                "manufacturer": "Lenovo",
                "model": "ThinkPad T14",
                "category": "laptops",
                "asset_role": "laptop",
            },
        ]
        response = self.upsert(items, create_missing_catalog=True)
        self.assertEqual([result["action"] for result in response["results"]], ["create", "create"])
        lenovo = Manufacturer.objects.get(name="Lenovo")
        asset_type = AssetType.objects.get(manufacturer=lenovo, model="ThinkPad T14")
        self.assertEqual(asset_type.slug, "lenovo-thinkpad-t14")
        assets = list(Asset.objects.filter(pk__in=[result["asset_id"] for result in response["results"]]))
        self.assertEqual({asset.asset_type_id for asset in assets}, {asset_type.pk})
        self.assertEqual(Manufacturer.objects.filter(name="Lenovo").count(), 1)
        self.assertEqual(AssetType.objects.filter(manufacturer=lenovo, model="ThinkPad T14").count(), 1)

    def test_preview_slug_accounts_for_soft_deleted_asset_type(self):
        deleted_type = AssetType.objects.create(
            manufacturer=self.manufacturer,
            model="MacBook Air M4",
            slug="apple-macbook-air-m4",
            category=self.category_laptop,
            asset_role=self.role_laptop,
        )
        AssetType.all_objects.filter(pk=deleted_type.pk).update(
            deleted_at=datetime(2026, 12, 1, tzinfo=dt_timezone.utc)
        )
        item = {
            "external_id": "slug-soft-deleted-1",
            "serial_number": "SLUG-SOFT-DELETED-SN",
            "name": "Air M4",
            "manufacturer": "Apple",
            "model": "MacBook Air M4",
            "category": "laptops",
            "asset_role": "laptop",
        }
        preview = self.upsert([item], dry_run=True, create_missing_catalog=True)["results"][0]
        self.assertEqual(preview["action"], "create", preview)
        self.assertEqual(preview["changes"]["asset_type"]["to"], "apple-macbook-air-m4-1")

        live = self.upsert([item], create_missing_catalog=True)["results"][0]
        self.assertEqual(live["action"], "create", live)
        self.assertEqual(live["changes"]["asset_type"]["to"], "apple-macbook-air-m4-1")
        created_type = AssetType.objects.get(pk=Asset.objects.get(pk=live["asset_id"]).asset_type_id)
        self.assertEqual(created_type.slug, "apple-macbook-air-m4-1")

    def test_preview_slug_suffixes_when_generated_slug_is_taken(self):
        AssetType.objects.create(
            manufacturer=self.manufacturer,
            model="Different 16",
            slug="apple-macbook-pro-16",
            category=self.category_laptop,
            asset_role=self.role_laptop,
        )
        result = self.upsert(
            [
                {
                    "external_id": "slug-suffix-1",
                    "serial_number": "SLUG-SN-1",
                    "name": "Pro 16",
                    "manufacturer": "Apple",
                    "model": "MacBook Pro 16",
                    "category": "laptops",
                    "asset_role": "laptop",
                }
            ],
            dry_run=True,
            create_missing_catalog=True,
        )["results"][0]
        self.assertEqual(result["action"], "create")
        self.assertEqual(result["changes"]["asset_type"]["to"], "apple-macbook-pro-16-1")

    def test_update_can_switch_to_newly_materialized_type(self):
        created = self.upsert(
            [
                {
                    "external_id": "new-type-switch-1",
                    "serial_number": "NEW-TYPE-SWITCH-SN",
                    "name": "Switch New Type",
                    "manufacturer": "Apple",
                    "model": "MacBook Pro 14",
                    "category": "laptops",
                }
            ]
        )["results"][0]
        result = self.upsert(
            [
                {
                    "external_id": "new-type-switch-1",
                    "manufacturer": "Lenovo",
                    "model": "ThinkPad New",
                    "category": "laptops",
                }
            ],
            create_missing_catalog=True,
        )["results"][0]
        self.assertEqual(result["action"], "update")
        self.assertIn("asset_type", result["changes"])
        asset = Asset.objects.get(pk=created["asset_id"])
        new_type = AssetType.objects.get(manufacturer__name="Lenovo", model="ThinkPad New")
        self.assertEqual(asset.asset_type_id, new_type.pk)


class MatchingAndFieldUpdateTests(DiscoveryUpsertTestCase):
    def test_serial_only_match_creates_then_reuses_serial_fallback_link(self):
        asset = self.make_asset(serial_number="SERIAL-FALLBACK-SN", name="Fallback")
        first = self.upsert([{"serial_number": "serial-fallback-sn", "name": "Fallback Renamed"}])["results"][0]
        self.assertEqual(first["action"], "update")
        self.assertEqual(first["matched_by"], "serial_number")
        link = AssetDiscoveryLink.objects.get(asset=asset, source="jamf")
        self.assertEqual(link.external_id, "serial-fallback-sn")
        second = self.upsert([{"serial_number": "SERIAL-FALLBACK-SN", "name": "Fallback Renamed Twice"}])["results"][0]
        self.assertEqual(second["action"], "update")
        self.assertEqual(second["matched_by"], "serial_number")
        self.assertEqual(AssetDiscoveryLink.objects.filter(asset=asset, source="jamf").count(), 1)

    def test_deleted_link_soft_deleted_asset_conflicts_but_active_asset_does_not(self):
        active_asset = self.make_asset(serial_number="DELETED-LINK-ACTIVE-SN")
        active_link = AssetDiscoveryLink.objects.create(
            tenant=self.tenant,
            asset=active_asset,
            source="jamf",
            external_id="deleted-link-active",
        )
        AssetDiscoveryLink.all_objects.filter(pk=active_link.pk).update(
            deleted_at=datetime(2026, 12, 1, tzinfo=dt_timezone.utc)
        )
        recreated = self.upsert([{"external_id": "deleted-link-active", "name": "New Device From Deleted Link"}])[
            "results"
        ][0]
        self.assertEqual(recreated["action"], "create")
        self.assertNotEqual(recreated["asset_id"], active_asset.pk)

        deleted_asset = self.make_asset(serial_number="DELETED-LINK-ASSET-SN")
        deleted_link = AssetDiscoveryLink.objects.create(
            tenant=self.tenant,
            asset=deleted_asset,
            source="jamf",
            external_id="deleted-link-asset",
        )
        Asset.all_objects.filter(pk=deleted_asset.pk).update(deleted_at=datetime(2026, 12, 1, tzinfo=dt_timezone.utc))
        AssetDiscoveryLink.all_objects.filter(pk=deleted_link.pk).update(
            deleted_at=datetime(2026, 12, 1, tzinfo=dt_timezone.utc)
        )
        conflict = self.upsert([{"external_id": "deleted-link-asset", "name": "Deleted Asset"}])["results"][0]
        self.assertEqual(conflict["action"], "conflict")
        self.assertEqual(conflict["conflict"]["code"], "SOFT_DELETED_MATCH")

    def test_update_fields_references_status_and_facts(self):
        desktop_role = AssetRole.objects.create(name="Desktop", slug="desktop")
        other_site = Site.objects.create(name="Munich", slug="munich", tenant=self.tenant)
        other_location = Location.objects.create(
            name="Munich Office",
            slug="munich-office",
            site=other_site,
            tenant=self.tenant,
        )
        other_cost_center = CostCenter.objects.create(
            name="Platform", slug="platform", code="CC-PLAT", tenant=self.tenant
        )
        created = self.upsert(
            [
                {
                    "external_id": "field-update-1",
                    "serial_number": "FIELD-UPDATE-SN",
                    "name": "Before Update",
                    "manufacturer": "Apple",
                    "model": "MacBook Pro 14",
                    "category": "laptops",
                    "asset_role": "laptop",
                    "status": "available",
                    "location": "berlin-hq",
                    "cost_center": "eng-core",
                }
            ]
        )["results"][0]
        result = self.upsert(
            [
                {
                    "external_id": "field-update-1",
                    "name": "After Update",
                    "asset_tag": "FIELD-NEW-TAG",
                    "status": "decommissioned",
                    "asset_role": "desktop",
                    "location": "munich-office",
                    "cost_center": "platform",
                    "facts": {"os_version": "15.3"},
                }
            ]
        )["results"][0]
        self.assertEqual(result["action"], "update")
        self.assertEqual(result["changes"]["asset_tag"], {"from": "ASSET-000001", "to": "FIELD-NEW-TAG"})
        self.assertEqual(result["changes"]["status"], {"from": "available", "to": "decommissioned"})
        self.assertEqual(result["changes"]["asset_role"], {"from": "laptop", "to": "desktop"})
        self.assertEqual(result["changes"]["location"], {"from": "berlin-hq", "to": "munich-office"})
        self.assertEqual(result["changes"]["cost_center"], {"from": "eng-core", "to": "platform"})
        self.assertEqual(result["facts_updated"], ["os_version"])
        asset = Asset.objects.get(pk=created["asset_id"])
        self.assertEqual(asset.asset_tag, "FIELD-NEW-TAG")
        self.assertEqual(asset.status_id, self.status_undeployable.pk)
        self.assertEqual(asset.asset_role_id, desktop_role.pk)
        self.assertEqual(asset.location_id, other_location.pk)
        self.assertEqual(asset.cost_center_id, other_cost_center.pk)
        link = AssetDiscoveryLink.objects.get(asset=asset, source="jamf")
        self.assertEqual(link.facts, {"os_version": "15.3"})

    def test_update_asset_tag_collision_and_priority_over_status_conflict(self):
        target = self.make_asset(asset_tag="TAKEN-TAG")
        asset = self.make_asset(
            asset_tag="SOURCE-TAG",
            serial_number="TAG-PRIORITY-SN",
            status=self.status_archived,
        )
        AssetDiscoveryLink.objects.create(
            tenant=self.tenant,
            asset=asset,
            source="jamf",
            external_id="tag-priority",
        )
        result = self.upsert(
            [
                {
                    "external_id": "tag-priority",
                    "asset_tag": "TAKEN-TAG",
                    "status": "available",
                }
            ]
        )["results"][0]
        self.assertEqual(result["action"], "conflict")
        self.assertEqual(result["conflict"]["code"], "ASSET_TAG_COLLISION")
        asset.refresh_from_db()
        self.assertEqual(asset.asset_tag, "SOURCE-TAG")
        self.assertEqual(target.asset_tag, "TAKEN-TAG")

    def test_deployed_status_update_and_active_assignment_guard(self):
        created = self.upsert(
            [
                {
                    "external_id": "status-update-1",
                    "serial_number": "STATUS-UPDATE-SN",
                    "name": "Status Laptop",
                    "status": "available",
                }
            ]
        )["results"][0]
        deployed = self.upsert([{"external_id": "status-update-1", "status": "in-use"}])["results"][0]
        self.assertEqual(deployed["action"], "conflict")
        self.assertEqual(deployed["conflict"]["code"], "INVALID_STATUS_TRANSITION")
        self.assertEqual(deployed["conflict"]["detail"], "The deployed status is managed by checkout and check-in.")

        with patch.object(Asset, "has_active_assignment", new_callable=PropertyMock, return_value=True):
            assigned = self.upsert([{"external_id": "status-update-1", "status": "decommissioned"}])["results"][0]
        self.assertEqual(assigned["action"], "conflict")
        self.assertEqual(assigned["conflict"]["code"], "INVALID_STATUS_TRANSITION")
        self.assertIn("active assignment", assigned["conflict"]["detail"])
        asset = Asset.objects.get(pk=created["asset_id"])
        self.assertEqual(asset.status_id, self.status_deployable.pk)


class ProspectiveValidationAndTagPreviewTests(DiscoveryUpsertTestCase):
    def test_dry_run_and_live_agree_on_invalid_stored_status(self):
        asset = self.make_asset(serial_number="LEGACY-DEPLOYED-SN", name="Legacy Deployed")
        Asset.objects.filter(pk=asset.pk).update(status=self.status_deployed)
        AssetDiscoveryLink.objects.create(
            tenant=self.tenant,
            asset=asset,
            source="jamf",
            external_id="legacy-deployed-1",
        )
        payload = [{"external_id": "legacy-deployed-1", "name": "Renamed"}]

        preview = self.upsert(payload, dry_run=True)["results"][0]
        self.assertEqual(preview["action"], "conflict", preview)
        self.assertEqual(preview["conflict"]["code"], "INVALID_STATUS_TRANSITION")
        self.assertEqual(preview["conflict"]["detail"], "The deployed status is managed by checkout and check-in.")

        live = self.upsert(payload)["results"][0]
        self.assertEqual(live["action"], "conflict", live)
        self.assertEqual(live["conflict"]["code"], "INVALID_STATUS_TRANSITION")
        self.assertEqual(live["conflict"]["detail"], preview["conflict"]["detail"])

        asset.refresh_from_db()
        self.assertEqual(asset.name, "Legacy Deployed")

    def test_dry_run_and_live_agree_on_invalid_active_assignment_status(self):
        asset = self.make_asset(serial_number="LEGACY-ASSIGNED-SN", name="Legacy Assigned")
        AssetDiscoveryLink.objects.create(
            tenant=self.tenant,
            asset=asset,
            source="jamf",
            external_id="legacy-assigned-1",
        )
        payload = [{"external_id": "legacy-assigned-1", "name": "Renamed Assigned"}]
        with patch.object(Asset, "has_active_assignment", new_callable=PropertyMock, return_value=True):
            preview = self.upsert(payload, dry_run=True)["results"][0]
            live = self.upsert(payload)["results"][0]
        for result in (preview, live):
            self.assertEqual(result["action"], "conflict", result)
            self.assertEqual(result["conflict"]["code"], "INVALID_STATUS_TRANSITION")
            self.assertEqual(
                result["conflict"]["detail"],
                "An active assignment requires the asset to have deployed status.",
            )
        asset.refresh_from_db()
        self.assertEqual(asset.name, "Legacy Assigned")

    def test_global_non_default_sequence_does_not_skew_dry_run_preview(self):
        global_sequence = AssetTagSequence.objects.create(
            tenant=None,
            category=None,
            prefix="GLOBAL-",
            next_value=7,
            zero_padding=4,
        )
        item = {
            "external_id": "preview-global-1",
            "serial_number": "PREVIEW-GLOBAL-SN",
            "name": "Preview Laptop",
            "manufacturer": "Apple",
            "model": "MacBook Pro 14",
            "category": "laptops",
        }
        preview = self.upsert([item], dry_run=True)["results"][0]
        self.assertEqual(preview["action"], "create", preview)
        self.assertEqual(preview["asset_tag"], "ASSET-000001")

        live = self.upsert([item])["results"][0]
        self.assertEqual(live["action"], "create", live)
        self.assertEqual(live["asset_tag"], "ASSET-000001")
        asset = Asset.objects.get(pk=live["asset_id"])
        self.assertEqual(asset.asset_tag, "ASSET-000001")
        global_sequence.refresh_from_db()
        self.assertEqual(global_sequence.next_value, 7)

    def test_batch_dry_run_previews_distinct_asset_tags_per_planned_create(self):
        sequence = AssetTagSequence.objects.create(
            tenant=self.tenant,
            prefix="LAP-",
            next_value=5,
            zero_padding=4,
        )
        items = [
            {
                "external_id": f"batch-preview-{index}",
                "serial_number": f"BATCH-PREVIEW-SN-{index}",
                "name": f"Batch Preview {index}",
                "manufacturer": "Apple",
                "model": "MacBook Pro 14",
                "category": "laptops",
            }
            for index in (1, 2, 3)
        ]
        preview = self.upsert(items, dry_run=True)["results"]
        self.assertEqual([result["action"] for result in preview], ["create", "create", "create"])
        self.assertEqual([result["asset_tag"] for result in preview], ["LAP-0005", "LAP-0006", "LAP-0007"])
        self.assertEqual(
            [result["changes"]["asset_tag"]["to"] for result in preview],
            ["LAP-0005", "LAP-0006", "LAP-0007"],
        )
        sequence.refresh_from_db()
        self.assertEqual(sequence.next_value, 5)
        self.assertEqual(Asset.all_objects.count(), 0)

    def test_batch_dry_run_previews_distinct_global_default_tags(self):
        items = [
            {
                "external_id": f"batch-default-{index}",
                "serial_number": f"BATCH-DEFAULT-SN-{index}",
                "name": f"Batch Default {index}",
            }
            for index in (1, 2)
        ]
        preview = self.upsert(items, dry_run=True)["results"]
        self.assertEqual([result["action"] for result in preview], ["create", "create"])
        self.assertEqual([result["asset_tag"] for result in preview], ["ASSET-000001", "ASSET-000002"])
        self.assertFalse(AssetTagSequence.all_objects.exists())

        live = self.upsert(items)["results"]
        self.assertEqual([result["asset_tag"] for result in live], ["ASSET-000001", "ASSET-000002"])

    def test_dry_run_and_live_agree_on_invalid_status_for_specification_only_update(self):
        self.add_custom_field(self.asset_type, "ram_gb")
        created = self.upsert(
            [
                {
                    "external_id": "spec-invalid-status-1",
                    "serial_number": "SPEC-INVALID-STATUS-SN",
                    "name": "Spec Invalid Status",
                    "manufacturer": "Apple",
                    "model": "MacBook Pro 14",
                    "category": "laptops",
                }
            ]
        )["results"][0]
        asset_id = created["asset_id"]
        Asset.objects.filter(pk=asset_id).update(status=self.status_deployed)
        payload = [
            {
                "external_id": "spec-invalid-status-1",
                "specification_patch": {"set": {"ram_gb": "36"}},
            }
        ]
        preview = self.upsert(payload, dry_run=True)["results"][0]
        self.assertEqual(preview["action"], "conflict", preview)
        self.assertEqual(preview["conflict"]["code"], "INVALID_STATUS_TRANSITION")
        self.assertEqual(preview["conflict"]["detail"], "The deployed status is managed by checkout and check-in.")

        live = self.upsert(payload)["results"][0]
        self.assertEqual(live["action"], "conflict", live)
        self.assertEqual(live["conflict"]["code"], preview["conflict"]["code"])
        self.assertEqual(live["conflict"]["detail"], preview["conflict"]["detail"])
        self.assertEqual(Asset.objects.get(pk=asset_id).custom_field_data, {})


class AdvancedSpecificationTests(DiscoveryUpsertTestCase):
    def _create_spec_asset(self, external_id="advanced-spec-1"):
        self.add_custom_field(self.asset_type, "ram_gb")
        return self.upsert(
            [
                {
                    "external_id": external_id,
                    "serial_number": f"{external_id}-SN",
                    "name": "Advanced Spec Laptop",
                    "manufacturer": "Apple",
                    "model": "MacBook Pro 14",
                    "category": "laptops",
                }
            ]
        )["results"][0]["asset_id"]

    def test_specification_structure_error_is_item_error(self):
        asset_id = self._create_spec_asset("spec-structure")
        with patch(
            "assets.services.discovery_upsert.load_effective_definition",
            side_effect=ValueError("broken definition"),
        ):
            result = self.upsert([{"external_id": "spec-structure", "specification_patch": {"set": {"ram_gb": "16"}}}])[
                "results"
            ][0]
        self.assertEqual(result["action"], "error")
        self.assertEqual(result["errors"], ["Specification structure could not be resolved."])
        self.assertEqual(Asset.objects.get(pk=asset_id).custom_field_data, {})

    def test_prospective_validation_error_is_item_error(self):
        self.add_custom_field(self.asset_type, "ram_gb")
        with patch(
            "assets.services.discovery_upsert.write_custom_field_data",
            side_effect=ValidationError({"ram_gb": ["Must be a number."]}),
        ):
            result = self.upsert(
                [
                    {
                        "external_id": "spec-prospective",
                        "serial_number": "SPEC-PROSPECTIVE-SN",
                        "name": "Prospective Laptop",
                        "manufacturer": "Apple",
                        "model": "MacBook Pro 14",
                        "category": "laptops",
                        "specification_patch": {"set": {"ram_gb": "16"}},
                    }
                ]
            )["results"][0]
        self.assertEqual(result["action"], "error")
        self.assertEqual(result["errors"], ["ram_gb: Must be a number."])
        self.assertEqual(Asset.all_objects.count(), 0)

    def test_specification_command_validation_error_is_item_error(self):
        asset_id = self._create_spec_asset("spec-command-validation")
        with patch(
            "assets.services.discovery_upsert.update_asset_specifications",
            side_effect=ValidationError({"ram_gb": ["Rejected by command."]}),
        ):
            result = self.upsert(
                [
                    {
                        "external_id": "spec-command-validation",
                        "specification_patch": {"set": {"ram_gb": "16"}},
                    }
                ]
            )["results"][0]
        self.assertEqual(result["action"], "error")
        self.assertEqual(result["errors"], ["ram_gb: Rejected by command."])
        self.assertEqual(Asset.objects.get(pk=asset_id).custom_field_data, {})

    def test_specification_command_rejection_is_item_error(self):
        asset_id = self._create_spec_asset("spec-command-rejected")
        rejected = CommandRejectedDTO(
            outcome="rejected",
            safe_owner=None,
            issues=(
                DomainIssueDTO(
                    code="STALE_RESOURCE",
                    path=(),
                    field_key=None,
                    message_key="specifications.stale_resource",
                ),
            ),
        )
        with patch(
            "assets.services.discovery_upsert.update_asset_specifications",
            return_value=rejected,
        ):
            result = self.upsert(
                [
                    {
                        "external_id": "spec-command-rejected",
                        "specification_patch": {"set": {"ram_gb": "16"}},
                    }
                ]
            )["results"][0]
        self.assertEqual(result["action"], "error")
        self.assertTrue(result["errors"])
        self.assertEqual(Asset.objects.get(pk=asset_id).custom_field_data, {})

    def test_specification_apply_definition_error_is_item_error(self):
        from assets.services import discovery_upsert as service

        self._create_spec_asset("spec-apply-definition")
        original = service.load_effective_definition
        calls = {"count": 0}

        def flaky_load(*args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 2:
                raise ValueError("broken during apply")
            return original(*args, **kwargs)

        with patch(
            "assets.services.discovery_upsert.load_effective_definition",
            side_effect=flaky_load,
        ):
            result = self.upsert(
                [
                    {
                        "external_id": "spec-apply-definition",
                        "specification_patch": {"set": {"ram_gb": "16"}},
                    }
                ]
            )["results"][0]
        self.assertEqual(result["action"], "error")
        self.assertEqual(result["errors"], ["Specification structure could not be resolved."])

    def test_specification_authorization_failure_raises_permission_denied(self):
        self._create_spec_asset("spec-auth-failure")
        with patch(
            "assets.services.discovery_upsert.resolve_access_scope",
            return_value=None,
        ):
            with self.assertRaises(PermissionDenied):
                self.upsert(
                    [
                        {
                            "external_id": "spec-auth-failure",
                            "specification_patch": {"set": {"ram_gb": "16"}},
                        }
                    ]
                )


class AdvancedSoftwareTests(DiscoveryUpsertTestCase):
    def test_software_rows_for_same_new_catalog_entry_and_new_versions(self):
        created = self.upsert(
            [
                {
                    "external_id": "software-advanced-1",
                    "serial_number": "SOFTWARE-ADVANCED-SN",
                    "name": "Software Advanced",
                    "installed_software": [
                        {"name": "Chrome", "publisher": "Google LLC", "version": "131.0"},
                        {"name": "Chrome", "publisher": "Google LLC", "version": "132.0"},
                    ],
                }
            ],
            create_missing_catalog=True,
        )["results"][0]
        self.assertEqual(created["software"], {"created": 2, "updated": 0, "unchanged": 0, "removed": 0})
        self.assertEqual(Software.objects.filter(tenant=self.tenant, name="Chrome").count(), 1)
        asset_id = created["asset_id"]

        software = Software.objects.get(tenant=self.tenant, name="Chrome")
        manual_row = InstalledSoftware.objects.create(
            asset_id=asset_id,
            software=software,
            version_detected="manual-1",
            discovered_by_agent="",
        )
        updated = self.upsert(
            [
                {
                    "external_id": "software-advanced-1",
                    "installed_software": [{"name": "Chrome", "version": "manual-1"}],
                }
            ]
        )["results"][0]
        self.assertEqual(updated["software"], {"created": 0, "updated": 0, "unchanged": 1, "removed": 0})
        manual_row.refresh_from_db()
        self.assertEqual(manual_row.discovered_by_agent, "")

        new_versions = self.upsert(
            [
                {
                    "external_id": "software-advanced-1",
                    "installed_software": [
                        {"name": "Chrome", "version": "133.0"},
                        {"name": "Chrome", "version": "134.0"},
                    ],
                }
            ]
        )["results"][0]
        self.assertEqual(new_versions["software"], {"created": 2, "updated": 0, "unchanged": 0, "removed": 0})
        self.assertEqual(
            set(
                InstalledSoftware.objects.filter(asset_id=asset_id, software=software).values_list(
                    "version_detected", flat=True
                )
            ),
            {"131.0", "132.0", "manual-1", "133.0", "134.0"},
        )

    def test_conflicting_software_publishers_within_request_are_item_error(self):
        created = self.upsert(
            [
                {
                    "external_id": "software-conflict-1",
                    "serial_number": "SOFTWARE-CONFLICT-SN",
                    "name": "Software Conflict",
                    "installed_software": [
                        {"name": "Shared App", "publisher": "Vendor One", "version": "1.0"},
                        {"name": "Shared App", "publisher": "Vendor Two", "version": "2.0"},
                    ],
                }
            ],
            create_missing_catalog=True,
        )["results"][0]
        self.assertEqual(created["action"], "error")
        self.assertIn("Conflicting software publishers", created["errors"][0])
        self.assertEqual(Asset.all_objects.count(), 0)

        existing = self.upsert(
            [{"external_id": "software-conflict-2", "serial_number": "SOFTWARE-CONFLICT-SN-2", "name": "Existing"}]
        )["results"][0]
        self.assertEqual(existing["action"], "create")
        matched_error = self.upsert(
            [
                {
                    "external_id": "software-conflict-2",
                    "installed_software": [
                        {"name": "Shared App", "publisher": "Vendor One", "version": "1.0"},
                        {"name": "Shared App", "publisher": "Vendor Two", "version": "2.0"},
                    ],
                }
            ],
            create_missing_catalog=True,
        )["results"][0]
        self.assertEqual(matched_error["action"], "error")
        self.assertIn("Conflicting software publishers", matched_error["errors"][0])


class AtomicExecutionTests(DiscoveryUpsertTestCase):
    def test_atomic_success_executes_all_items(self):
        response = self.upsert(
            [
                {
                    "external_id": "atomic-success-1",
                    "serial_number": "ATOMIC-SUCCESS-SN-1",
                    "name": "Atomic One",
                },
                {
                    "external_id": "atomic-success-2",
                    "serial_number": "ATOMIC-SUCCESS-SN-2",
                    "name": "Atomic Two",
                },
            ],
            atomic=True,
        )
        self.assertEqual(response["summary"]["created"], 2)
        self.assertEqual(Asset.objects.filter(serial_number__startswith="ATOMIC-SUCCESS-SN").count(), 2)

    def test_atomic_runtime_conflict_rolls_back_and_reports_remaining_items(self):
        from assets.services import discovery_upsert as service

        for index in range(1, 4):
            self.upsert(
                [
                    {
                        "external_id": f"atomic-race-{index}",
                        "serial_number": f"ATOMIC-RACE-SN-{index}",
                        "name": f"Original {index}",
                    }
                ]
            )
        original_apply = service._apply_update_plan

        def flaky_apply(plan, ctx):
            if plan.item.external_id == "atomic-race-2":
                raise IntegrityError("simulated concurrent write")
            return original_apply(plan, ctx)

        with patch(
            "assets.services.discovery_upsert._apply_update_plan",
            side_effect=flaky_apply,
        ):
            response = self.upsert(
                [
                    {"external_id": "atomic-race-1", "name": "Changed 1"},
                    {"external_id": "atomic-race-2", "name": "Changed 2"},
                    {"external_id": "atomic-race-3", "name": "Changed 3"},
                ],
                atomic=True,
            )
        self.assertEqual(
            [result["action"] for result in response["results"]],
            ["update", "conflict", "update"],
        )
        self.assertEqual(response["results"][1]["conflict"]["code"], "CONCURRENT_WRITE")
        for index in range(1, 4):
            asset = Asset.objects.get(serial_number=f"ATOMIC-RACE-SN-{index}")
            self.assertEqual(asset.name, f"Original {index}")

    def test_deadlock_operational_error_maps_to_structured_concurrent_write(self):
        self.upsert([{"external_id": "deadlock-1", "serial_number": "DEADLOCK-SN", "name": "Original"}])
        with patch(
            "assets.services.discovery_upsert._apply_update_plan",
            side_effect=OperationalError("deadlock detected"),
        ):
            response = self.upsert([{"external_id": "deadlock-1", "name": "Changed"}])
        result = response["results"][0]
        self.assertEqual(result["action"], "conflict")
        self.assertEqual(result["conflict"]["code"], "CONCURRENT_WRITE")
        asset = Asset.objects.get(serial_number="DEADLOCK-SN")
        self.assertEqual(asset.name, "Original")

    def test_deadlock_sqlstate_maps_to_structured_concurrent_write(self):
        self.upsert(
            [{"external_id": "deadlock-sqlstate-1", "serial_number": "DEADLOCK-SQLSTATE-SN", "name": "Original"}]
        )

        class Cause(Exception):
            sqlstate = "40P01"

        def raise_deadlock(*args, **kwargs):
            raise OperationalError("wrapped error") from Cause()

        with patch("assets.services.discovery_upsert._apply_update_plan", side_effect=raise_deadlock):
            response = self.upsert([{"external_id": "deadlock-sqlstate-1", "name": "Changed"}])
        result = response["results"][0]
        self.assertEqual(result["action"], "conflict")
        self.assertEqual(result["conflict"]["code"], "CONCURRENT_WRITE")

    def test_non_concurrency_operational_error_propagates(self):
        self.upsert([{"external_id": "operational-1", "serial_number": "OPERATIONAL-SN", "name": "Original"}])
        with patch(
            "assets.services.discovery_upsert._apply_update_plan",
            side_effect=OperationalError("server closed the connection unexpectedly"),
        ):
            with self.assertRaises(OperationalError):
                self.upsert([{"external_id": "operational-1", "name": "Changed"}])

    def test_validation_error_during_apply_returns_structured_item_error(self):
        self.upsert([{"external_id": "apply-validation-1", "serial_number": "APPLY-VALIDATION-SN", "name": "Original"}])
        with patch.object(
            Asset,
            "save",
            side_effect=ValidationError({"name": ["forced validation failure"]}),
        ):
            response = self.upsert([{"external_id": "apply-validation-1", "name": "Changed"}])
        result = response["results"][0]
        self.assertEqual(result["action"], "error")
        self.assertEqual(result["errors"], ["name: forced validation failure"])
        asset = Asset.objects.get(serial_number="APPLY-VALIDATION-SN")
        self.assertEqual(asset.name, "Original")

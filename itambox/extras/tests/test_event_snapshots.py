"""Opt-in webhook object snapshot coverage (#1259 PR 2)."""

import decimal
import json
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

import requests
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import OperationalError, ProgrammingError, connection
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import NoReverseMatch, reverse
from rest_framework import status
from rest_framework.test import APIRequestFactory, APITestCase

from assets.models import Asset, AssetType, Category, Manufacturer, StatusLabel
from core.managers import set_current_membership, set_current_tenant
from core.tests.mixins import TenantTestMixin, grant
from extras.api.serializers import WebhookDeliverySerializer, WebhookEndpointSerializer
from extras.forms import WebhookEndpointForm
from extras.models import Event, EventRule, WebhookDelivery, WebhookEndpoint
from extras.services import event_snapshots
from extras.services.event_snapshots import (
    MAX_SNAPSHOT_BYTES,
    build_event_snapshot,
    enforce_snapshot_cap,
    object_url_for,
    sanitize_snapshot,
    snapshot_payload_data,
)
from extras.services.events import _event_rule_target_snapshot, _webhook_profile_column_ready
from extras.tasks.webhooks import (
    WebhookDeliveryAssertions,
    redeliver_webhook_delivery,
    send_webhook_task,
    send_webhook_test,
)
from itambox.middleware import set_current_user
from licenses.models import License
from organization.models import Role, Tenant
from software.models import Software

User = get_user_model()

V1_ENVELOPE_MEMBERS = {
    "schema_version",
    "event_id",
    "delivery_id",
    "attempt",
    "tenant",
    "event",
    "model",
    "object_id",
    "timestamp",
    "data",
}


def _response(status_code=200):
    response = MagicMock(status_code=status_code)
    response.raise_for_status.return_value = None
    return response


class SnapshotFixtureMixin:
    def make_fixtures(self):
        self.tenant = Tenant.objects.create(name="Snapshot Tenant", slug="snapshot-tenant")
        self.other_tenant = Tenant.objects.create(name="Other Snapshot Tenant", slug="other-snapshot-tenant")
        self.actor = User.objects.create_superuser(
            username="snapshot-admin", email="snapshot-admin@example.com", password="password"
        )
        self.mfr = Manufacturer.objects.create(name="Lenovo", slug="lenovo")
        self.category = Category.objects.create(name="Workstations", slug="workstations")
        self.asset_type = AssetType.objects.create(
            manufacturer=self.mfr,
            model="ThinkPad X1",
            slug="thinkpad-x1",
            category=self.category,
        )
        self.status_in_stock = StatusLabel.objects.create(name="In Stock", slug="in-stock", type="deployable")
        self.status_in_repair = StatusLabel.objects.create(name="In Repair", slug="in-repair", type="in_repair")
        self.asset = Asset.objects.create(
            name="ThinkPad X1 Carbon",
            asset_tag="AST-00042",
            serial_number="PF3ABC12",
            asset_type=self.asset_type,
            status=self.status_in_stock,
            tenant=self.tenant,
            purchase_date=date(2025, 1, 15),
            in_service_date=date(2025, 2, 1),
        )
        self.asset_ct = ContentType.objects.get_for_model(Asset)

    def make_endpoint(self, profile="metadata", *, tenant="default", name="Snapshot endpoint"):
        if tenant == "default":
            tenant = self.tenant
        return WebhookEndpoint.objects.create(
            name=name,
            url="http://8.8.8.8/snapshot-hook",
            tenant=tenant,
            payload_profile=profile,
            secret="endpoint-signing-secret",
            headers={"X-Endpoint-Header": "endpoint-header-secret"},
            retry_count=0,
            retry_backoff=0,
        )

    def make_rule(self, endpoint, events=("update",), *, tenant="default", model=None):
        if tenant == "default":
            tenant = self.tenant
        return EventRule.objects.create(
            name=f"Rule {endpoint.name}",
            model=model or self.asset_ct,
            events=list(events),
            action_type=EventRule.ACTION_WEBHOOK,
            webhook=endpoint,
            tenant=tenant,
            enabled=True,
        )

    def update_asset_status(self):
        self.asset.status = self.status_in_repair
        self.asset.save()


class SnapshotProjectorTests(SnapshotFixtureMixin, TestCase):
    def setUp(self):
        self.make_fixtures()

    @override_settings(ITAMBOX_BASE_URL="https://itam.example.com")
    def test_asset_projector_matches_curated_allowlist_and_design_shape(self):
        snapshot = build_event_snapshot(
            self.asset,
            changes={"status": {"from": "in-stock", "to": "in-repair"}},
        )
        obj = snapshot["object"]
        self.assertEqual(obj["id"], self.asset.pk)
        self.assertEqual(obj["display"], "AST-00042 — ThinkPad X1 Carbon")
        self.assertEqual(obj["asset_tag"], "AST-00042")
        self.assertEqual(obj["name"], "ThinkPad X1 Carbon")
        self.assertEqual(obj["serial"], "PF3ABC12")
        self.assertEqual(obj["status"], {"slug": "in-stock", "name": "In Stock"})
        self.assertEqual(
            obj["asset_type"],
            {"slug": "thinkpad-x1", "name": "Lenovo ThinkPad X1"},
        )
        self.assertEqual(obj["category"], {"slug": "workstations", "name": "Workstations"})
        self.assertEqual(
            obj["tenant"],
            {"id": self.tenant.pk, "slug": "snapshot-tenant", "name": "Snapshot Tenant"},
        )
        self.assertEqual(obj["manufacturer"]["name"], "Lenovo")
        self.assertEqual(obj["model"], "ThinkPad X1")
        self.assertEqual(obj["purchase_date"], "2025-01-15")
        self.assertEqual(obj["in_service_date"], "2025-02-01")
        self.assertEqual(snapshot["changes"], {"status": {"from": "in-stock", "to": "in-repair"}})
        self.assertTrue(snapshot["object_url"].startswith("https://itam.example.com/"))
        self.assertNotIn("notes", obj)
        self.assertNotIn("custom_field_data", obj)
        self.assertNotIn("product_key", obj)

    def test_object_url_omitted_when_base_url_unset_or_url_invalid(self):
        with override_settings(ITAMBOX_BASE_URL=""):
            self.assertNotIn("object_url", build_event_snapshot(self.asset))
            self.assertIsNone(object_url_for(self.asset))
        with override_settings(ITAMBOX_BASE_URL="ftp://itam.example.com"):
            self.assertIsNone(object_url_for(self.asset))
        with override_settings(ITAMBOX_BASE_URL="https://itam.example.com"):
            self.assertIsNone(object_url_for(SimpleNamespace()))
            self.assertIsNone(object_url_for(SimpleNamespace(get_absolute_url=lambda: "relative/path")))
            self.assertIsNone(object_url_for(SimpleNamespace(get_absolute_url=lambda: "//evil.example/x")))
            self.assertEqual(
                object_url_for(SimpleNamespace(get_absolute_url=lambda: "/assets/7/")),
                "https://itam.example.com/assets/7/",
            )

    def test_model_without_projector_falls_back_to_minimal_identity(self):
        mfr = Manufacturer.objects.create(name="Fallback Vendor", slug="fallback-vendor")
        snapshot = build_event_snapshot(mfr)
        self.assertEqual(snapshot["object"], {"id": mfr.pk, "display": "Fallback Vendor"})
        self.assertEqual(snapshot["changes"], {})

    def test_license_projection_excludes_product_key_and_ciphertext(self):
        software = Software.objects.create(name="Office", manufacturer=self.mfr, tenant=self.tenant)
        license_row = License(
            name="Office 365",
            software=software,
            license_type="subscription_seat",
            seats=25,
            product_key="LIC-PLAINTEXT-SECRET",
            tenant=self.tenant,
        )
        snapshot = build_event_snapshot(license_row)
        rendered = json.dumps(snapshot, default=str)
        self.assertNotIn("LIC-PLAINTEXT-SECRET", rendered)
        self.assertNotIn("product_key", rendered)
        self.assertNotIn("enc$", rendered)
        self.assertEqual(snapshot["object"]["seats"], 25)
        self.assertEqual(snapshot["object"]["software"]["name"], "Office")

    def test_ciphertext_and_forbidden_values_are_dropped(self):
        token = "enc$ciphertext-value-that-must-not-leak"
        snapshot = build_event_snapshot(self.asset, changes={"secret": {"from": "a", "to": "b"}})
        self.assertEqual(snapshot["changes"], {})
        # Any value shaped like encrypted ciphertext is dropped by the cleaner.
        data = snapshot_payload_data(
            {"app_label": "assets", "model_name": "asset"},
            {"object": {"id": 1, "display": token, "status": token}, "changes": {"status": {"from": "a", "to": "b"}}},
            model_label="assets.asset",
            profile="detailed",
        )
        rendered = json.dumps(data, default=str)
        self.assertNotIn(token, rendered)
        self.assertNotIn("enc$", rendered)

    def test_snapshot_specs_never_reference_excluded_or_forbidden_fields(self):
        from django.apps import apps

        from extras.services import event_snapshots

        forbidden = event_snapshots._FORBIDDEN_SNAPSHOT_FIELDS
        for label, spec in event_snapshots._SNAPSHOT_SPECS.items():
            model = apps.get_model(label)
            self.assertIsNotNone(model, label)
            excluded = set(getattr(model, "_change_logging_excluded_fields", ()) or ())
            names = {name for name, _ in (*spec.summary, *spec.detailed)}
            self.assertFalse(names & excluded, f"{label} exposes excluded fields: {names & excluded}")
            self.assertFalse(names & forbidden, f"{label} exposes forbidden fields: {names & forbidden}")

    def test_enforce_snapshot_cap_is_deterministic_and_bounded(self):
        snapshot = {
            "object": {
                "id": 7,
                "display": "A" * 500,
                "optional_a": "x" * 1000,
                "optional_b": "y" * 1000,
            },
            "changes": {"status": {"from": "a", "to": "b"}},
            "object_url": "https://itam.example.com/assets/7/",
        }
        capped = enforce_snapshot_cap(snapshot, limit=1200)
        encoded = json.dumps(capped, sort_keys=True, separators=(",", ":"))
        self.assertLessEqual(len(encoded.encode("utf-8")), 1200)
        self.assertTrue(capped["truncated"])
        self.assertEqual(capped["object"]["id"], 7)
        self.assertIn("display", capped["object"])
        self.assertNotIn("optional_b", capped["object"])
        self.assertEqual(capped, enforce_snapshot_cap(snapshot, limit=1200))

    def test_oversized_changes_are_truncated_within_16kb(self):
        changes = {f"field_{index}": {"from": "a" * 100, "to": "b" * 100} for index in range(200)}
        first = build_event_snapshot(self.asset, changes=changes)
        second = build_event_snapshot(self.asset, changes=changes)
        size = len(json.dumps(first, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8"))
        self.assertLessEqual(size, MAX_SNAPSHOT_BYTES)
        self.assertTrue(first["truncated"])
        self.assertEqual(first["object"]["id"], self.asset.pk)
        self.assertIn("display", first["object"])
        self.assertEqual(first, second)

    def test_snapshot_payload_data_filters_summary_fields_and_omits_missing_url(self):
        snapshot = {
            "object": {
                "id": 5,
                "display": "Asset 5",
                "name": "Asset 5",
                "status": {"slug": "in-repair", "name": "In Repair"},
                "location": {"id": 9, "name": "Berlin"},
            },
            "changes": {"status": {"from": "in-stock", "to": "in-repair"}},
        }
        summary = snapshot_payload_data(
            {"app_label": "assets", "model_name": "asset", "tenant_scope": "tenant"},
            snapshot,
            model_label="assets.asset",
            profile="summary",
        )
        self.assertEqual(summary["snapshot_profile"], "summary")
        self.assertEqual(set(summary["object"]), {"id", "display", "name", "status"})
        self.assertNotIn("object_url", summary)
        detailed = snapshot_payload_data(
            {"app_label": "assets", "model_name": "asset", "tenant_scope": "tenant"},
            snapshot,
            model_label="assets.asset",
            profile="detailed",
        )
        self.assertIn("location", detailed["object"])
        # Metadata profile is returned unchanged.
        self.assertEqual(
            snapshot_payload_data(
                {"app_label": "assets", "model_name": "asset"},
                snapshot,
                model_label="assets.asset",
                profile="metadata",
            ),
            {"app_label": "assets", "model_name": "asset"},
        )


class _EmptyStr:
    """Object whose string form is empty and which carries no attributes."""

    def __str__(self):
        return ""


class _StrRaises:
    def __str__(self):
        raise ValueError("no string form")


class SnapshotHelperDefenseTests(SimpleTestCase):
    """Direct exercises of the defensive branches in the snapshot helpers."""

    def test_safe_get_returns_default_for_none_and_missing_attrs(self):
        self.assertEqual(event_snapshots._safe_get(None, "pk", "fallback"), "fallback")
        self.assertIsNone(event_snapshots._safe_get(None, "pk"))
        self.assertEqual(event_snapshots._safe_get(SimpleNamespace(), "missing", 7), 7)

    def test_safe_text_returns_none_when_str_raises_or_is_blank(self):
        self.assertIsNone(event_snapshots._safe_text(_StrRaises()))
        self.assertIsNone(event_snapshots._safe_text(None))
        self.assertIsNone(event_snapshots._safe_text("   "))

    def test_safe_display_falls_back_to_model_label_when_str_empty(self):
        class _NoStr:
            _meta = SimpleNamespace(model_name="widget")
            pk = 3

            def __str__(self):
                return ""

        self.assertEqual(event_snapshots._safe_display(_NoStr()), "widget 3")

    def test_asset_display_falls_back_when_tag_or_name_missing(self):
        bare = SimpleNamespace(asset_tag="", name=None, pk=5)
        self.assertEqual(event_snapshots._asset_display(bare), event_snapshots._safe_display(bare))
        tagged = SimpleNamespace(asset_tag="AST-1", name="Laptop")
        self.assertEqual(event_snapshots._asset_display(tagged), "AST-1 — Laptop")

    def test_entity_ref_handles_none_and_sparse_objects(self):
        self.assertIsNone(event_snapshots._entity_ref(None))
        named = SimpleNamespace(pk=None, slug=None, name=None)
        ref = event_snapshots._entity_ref(named)
        self.assertNotIn("id", ref)
        self.assertEqual(ref["name"], str(named))
        self.assertIsNone(event_snapshots._entity_ref(_EmptyStr()))

    def test_slug_ref_handles_none_sparse_and_empty(self):
        self.assertIsNone(event_snapshots._slug_ref(None))
        self.assertEqual(event_snapshots._slug_ref(SimpleNamespace(name="Only Name")), {"name": "Only Name"})
        self.assertIsNone(event_snapshots._slug_ref(_EmptyStr()))

    def test_tenant_ref_handles_none_and_sparse_objects(self):
        self.assertIsNone(event_snapshots._tenant_ref(None))
        self.assertEqual(event_snapshots._tenant_ref(SimpleNamespace(pk=11)), {"id": 11})
        self.assertIsNone(event_snapshots._tenant_ref(_EmptyStr()))

    def test_resolve_tenant_object_lookup_paths(self):
        holder = SimpleNamespace(tenant=SimpleNamespace(pk=1, slug="t", name="T"))
        self.assertEqual(event_snapshots._resolve_tenant_object(holder).pk, 1)

        class _LookupHolder:
            tenant = None
            tenant_lookup = "owner__tenant"

            def __init__(self, owner):
                self.owner = owner

        resolved = event_snapshots._resolve_tenant_object(_LookupHolder(SimpleNamespace(tenant=SimpleNamespace(pk=2))))
        self.assertEqual(resolved.pk, 2)
        self.assertIsNone(event_snapshots._resolve_tenant_object(_LookupHolder(None)))
        self.assertIsNone(event_snapshots._tenant_of(SimpleNamespace(tenant=None)))

    def test_slug_rel_extractor_returns_none_for_missing_path(self):
        self.assertIsNone(event_snapshots._slug_rel("missing__deep")(SimpleNamespace()))
        extract = event_snapshots._slug_rel("status")
        self.assertEqual(
            extract(SimpleNamespace(status=SimpleNamespace(slug="s", name="S"))),
            {"slug": "s", "name": "S"},
        )

    def test_tag_slugs_returns_none_when_tags_not_a_manager(self):
        self.assertIsNone(event_snapshots._tag_slugs(SimpleNamespace(tags=None)))
        self.assertIsNone(event_snapshots._tag_slugs(SimpleNamespace(tags="not-a-manager")))

    def test_model_snapshot_label_variants(self):
        self.assertIsNone(event_snapshots.model_snapshot_label(None))
        self.assertEqual(
            event_snapshots.model_snapshot_label(SimpleNamespace(app_label="assets", model="asset")),
            "assets.asset",
        )
        self.assertEqual(event_snapshots.model_snapshot_label(Asset), "assets.asset")
        self.assertIsNone(event_snapshots.model_snapshot_label(SimpleNamespace()))

    def test_summary_field_names_falls_back_to_essentials_for_unknown_label(self):
        self.assertEqual(event_snapshots.summary_field_names("unknown.model"), ("id", "display"))
        self.assertEqual(event_snapshots.summary_field_names(None), ("id", "display"))
        self.assertIn("asset_tag", event_snapshots.summary_field_names("assets.asset"))

    def test_clean_scalar_drops_deep_nesting(self):
        clean = event_snapshots._clean_scalar
        self.assertIsNone(clean([[[[["x"]]]]]))
        self.assertIsNone(clean({"a": {"a": {"a": {"a": {"a": 1}}}}}))

    def test_clean_mapping_skips_non_str_forbidden_and_empty_values(self):
        cleaned = event_snapshots._clean_scalar({1: "x", "secret": "y", "enc": "enc$abc", "ok": "z"})
        self.assertEqual(cleaned, {"ok": "z"})

    def test_clean_scalar_handles_float_decimal_uuid_and_bytes_leaves(self):
        clean = event_snapshots._clean_scalar
        self.assertEqual(clean(1.5), 1.5)
        self.assertIsNone(clean(float("nan")))
        self.assertIsNone(clean(float("inf")))
        self.assertEqual(clean(decimal.Decimal("1.50")), "1.50")
        self.assertEqual(clean(UUID("12345678-1234-5678-1234-567812345678")), "12345678-1234-5678-1234-567812345678")
        self.assertIsNone(clean(b"bytes"))
        self.assertIsNone(clean(bytearray(b"bytes")))
        self.assertIsNone(clean(memoryview(b"bytes")))

    def test_clean_scalar_falls_back_to_safe_text_for_unknown_types(self):
        self.assertEqual(event_snapshots._clean_scalar({1, 2}), "{1, 2}")

    def test_normalize_changes_skips_malformed_entries(self):
        changes = {
            1: {"from": "a", "to": "b"},
            "notadict": "x",
            "missing_to": {"from": "a"},
            "same": {"from": "v", "to": "v"},
            "secret": {"from": "a", "to": "b"},
            "ok": {"from": "a", "to": "b"},
        }
        self.assertEqual(
            event_snapshots._normalize_changes(changes, frozenset()),
            {"ok": {"from": "a", "to": "b"}},
        )

    @override_settings(ITAMBOX_BASE_URL="https://itam.example.com")
    def test_object_url_returns_none_when_get_absolute_url_raises(self):
        class _Broken:
            def get_absolute_url(self):
                raise NoReverseMatch("no route")

        self.assertIsNone(object_url_for(_Broken()))

    def test_build_event_snapshot_uses_object_id_when_pk_missing(self):
        fake = SimpleNamespace(_meta=SimpleNamespace(app_label="assets", model_name="asset"))
        snapshot = build_event_snapshot(fake, object_id=42)
        self.assertEqual(snapshot["object"]["id"], 42)

    def test_build_event_snapshot_skips_excluded_fields_and_raising_extractors(self):
        class _ExcludedName:
            _meta = SimpleNamespace(app_label="assets", model_name="asset")
            _change_logging_excluded_fields = ("name",)
            pk = 7
            asset_tag = "AST-7"
            name = "Should Not Appear"

        snapshot = build_event_snapshot(_ExcludedName())
        self.assertNotIn("name", snapshot["object"])
        self.assertEqual(snapshot["object"]["asset_tag"], "AST-7")

        def _boom(instance):
            raise ValueError("boom")

        fake_spec = event_snapshots._SnapshotSpec(summary=(("boom_field", _boom),))
        with patch.dict(event_snapshots._SNAPSHOT_SPECS, {"assets.asset": fake_spec}):
            snapshot = build_event_snapshot(_ExcludedName())
        self.assertNotIn("boom_field", snapshot["object"])

    def test_sanitize_snapshot_handles_non_dict_and_sparse_input(self):
        self.assertEqual(sanitize_snapshot(None), {})
        self.assertEqual(sanitize_snapshot(["x"]), {})
        self.assertEqual(sanitize_snapshot("text"), {})
        self.assertEqual(
            sanitize_snapshot({"changes": {"a": {"from": 1, "to": 2}}}),
            {"object": {}, "changes": {"a": {"from": 1, "to": 2}}},
        )
        cleaned = sanitize_snapshot({"object": {1: "x", "secret": "y", "ok": "z"}})
        self.assertEqual(cleaned["object"], {"ok": "z"})
        cleaned = sanitize_snapshot({"object": {"id": 1}, "changes": {}, "truncated": True})
        self.assertTrue(cleaned["truncated"])

    def test_cap_shrinkers_pass_through_non_dict_structures(self):
        snap = {"object": "not-a-dict", "changes": {}}
        self.assertIs(event_snapshots._drop_object_tail(snap, limit=1), snap)
        snap = {"object": {}, "changes": "not-a-dict"}
        self.assertIs(event_snapshots._drop_change_tail(snap, limit=1), snap)
        snap = {"object": {"id": 1}, "changes": {}}
        self.assertIs(event_snapshots._trim_display(snap, limit=1), snap)
        reduced = event_snapshots._reduce_to_essentials({"object": {"id": 1}, "changes": {}}, limit=1)
        self.assertEqual(reduced, {"object": {"id": 1}, "changes": {}, "truncated": True})

    def test_enforce_snapshot_cap_runs_full_shrinker_chain_at_tiny_limit(self):
        snapshot = {
            "object": {"id": 7, "display": "A" * 500, "optional": "x" * 100},
            "changes": {"status": {"from": "a", "to": "b"}},
            "object_url": "https://itam.example.com/assets/7/",
        }
        capped = enforce_snapshot_cap(snapshot, limit=10)
        self.assertEqual(capped, {"object": {}, "changes": {}, "truncated": True})

    def test_snapshot_payload_data_applies_fallback_id_and_truncated_marker(self):
        data = snapshot_payload_data(
            {"app_label": "assets", "model_name": "asset"},
            {"object": {}, "changes": {}, "truncated": True},
            model_label="assets.asset",
            profile="summary",
            fallback_object_id=99,
        )
        self.assertEqual(data["object"], {"id": 99})
        self.assertTrue(data["truncated"])

    def test_enforce_data_cap_shrinks_oversized_payload(self):
        huge_base = {"app_label": "assets", "model_name": "asset", "blob": "x" * 20000}
        data = snapshot_payload_data(
            huge_base,
            {"object": {"id": 1, "display": "d", "extra": "e" * 100}, "changes": {"f": {"from": "a", "to": "b"}}},
            model_label="assets.asset",
            profile="detailed",
        )
        self.assertTrue(data["truncated"])
        self.assertEqual(data["object"], {"id": 1, "display": "d"})
        self.assertEqual(data["changes"], {})

        # Big object plus a moderate base block: the snapshot cap shrinks the
        # object first, the data cap then drops object tail fields until the
        # whole payload fits again (844/846 false arcs).
        big_object = {f"field_{index}": "v" * 500 for index in range(40)}
        big_object["id"] = 1
        big_object["display"] = "d"
        data = snapshot_payload_data(
            {"app_label": "assets", "blob": "x" * 2000},
            {"object": big_object, "changes": {}},
            model_label="assets.asset",
            profile="detailed",
        )
        self.assertTrue(data["truncated"])
        self.assertEqual(data["object"]["id"], 1)
        encoded = json.dumps(data, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        self.assertLessEqual(len(encoded), MAX_SNAPSHOT_BYTES)

        direct = event_snapshots._enforce_data_cap({"object": "not-a-dict", "blob": "x" * 20000}, limit=100)
        self.assertTrue(direct["truncated"])
        self.assertEqual(direct["object"], {})


class EventSnapshotDeliveryTests(SnapshotFixtureMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.make_fixtures()

    def tearDown(self):
        set_current_tenant(None)
        set_current_membership(None)
        set_current_user(None)
        super().tearDown()

    def _latest_update_event(self):
        return Event._base_manager.filter(
            model=self.asset_ct, object_id=self.asset.pk, action=Event.ACTION_UPDATE
        ).latest("pk")

    @patch("core.http.request_pinned")
    def test_metadata_default_keeps_exact_1x_envelope_and_no_snapshot(self, request_pinned):
        request_pinned.return_value = _response()
        endpoint = self.make_endpoint("metadata")
        self.make_rule(endpoint)

        self.update_asset_status()

        event = self._latest_update_event()
        self.assertEqual(event.snapshot, {})
        delivery = WebhookDelivery._base_manager.get(event=event)
        self.assertEqual(delivery.target_payload_profile, WebhookEndpoint.PAYLOAD_PROFILE_METADATA)
        body = json.loads(request_pinned.call_args.kwargs["data"])
        self.assertEqual(set(body), V1_ENVELOPE_MEMBERS)
        self.assertEqual(body["schema_version"], 1)
        self.assertEqual(
            body["data"],
            {"app_label": "assets", "model_name": "asset", "tenant_scope": "tenant"},
        )
        self.assertEqual(body["event"], "update")
        self.assertEqual(body["model"], "assets.asset")
        self.assertEqual(body["object_id"], self.asset.pk)
        self.assertEqual(body["tenant"], self.tenant.pk)

    @patch("core.http.request_pinned")
    def test_legacy_action_config_rule_stays_metadata_only(self, request_pinned):
        request_pinned.return_value = _response()
        EventRule.objects.create(
            name="Legacy URL rule",
            model=self.asset_ct,
            events=[Event.ACTION_CREATE],
            action_type=EventRule.ACTION_WEBHOOK,
            action_config={"url": "http://8.8.8.8/legacy-hook", "method": "POST"},
            tenant=self.tenant,
        )
        asset = Asset.objects.create(
            name="Second asset",
            asset_tag="AST-00043",
            serial_number="PF3ABC13",
            asset_type=self.asset_type,
            status=self.status_in_stock,
            tenant=self.tenant,
        )
        event = Event._base_manager.filter(model=self.asset_ct, object_id=asset.pk).latest("pk")
        self.assertEqual(event.snapshot, {})
        delivery = WebhookDelivery._base_manager.get(event=event)
        self.assertEqual(delivery.target_payload_profile, WebhookEndpoint.PAYLOAD_PROFILE_METADATA)
        body = json.loads(request_pinned.call_args.kwargs["data"])
        self.assertEqual(
            body["data"],
            {"app_label": "assets", "model_name": "asset", "tenant_scope": "tenant"},
        )

    @override_settings(ITAMBOX_BASE_URL="https://itam.example.com")
    @patch("core.http.request_pinned")
    def test_summary_profile_emits_snapshot_and_delivers_curated_data(self, request_pinned):
        request_pinned.return_value = _response()
        endpoint = self.make_endpoint("summary")
        self.make_rule(endpoint)
        endpoint_secret = endpoint.secret_decrypted

        self.update_asset_status()

        event = self._latest_update_event()
        snapshot = event.snapshot
        self.assertEqual(snapshot["changes"]["status"], {"from": "in-stock", "to": "in-repair"})
        self.assertEqual(snapshot["changes"]["status_type"], {"from": "deployable", "to": "in_repair"})
        self.assertEqual(snapshot["object"]["status"], {"slug": "in-repair", "name": "In Repair"})
        self.assertEqual(snapshot["object"]["id"], self.asset.pk)
        self.assertGreater(event.facts["values"]["status"], "")

        body = json.loads(request_pinned.call_args.kwargs["data"])
        self.assertEqual(set(body), V1_ENVELOPE_MEMBERS)
        self.assertEqual(body["schema_version"], 1)
        data = body["data"]
        self.assertEqual(data["app_label"], "assets")
        self.assertEqual(data["model_name"], "asset")
        self.assertEqual(data["tenant_scope"], "tenant")
        self.assertEqual(data["snapshot_profile"], "summary")
        self.assertEqual(data["object"]["display"], "AST-00042 — ThinkPad X1 Carbon")
        self.assertEqual(data["object"]["serial"], "PF3ABC12")
        self.assertEqual(data["object"]["status"], {"slug": "in-repair", "name": "In Repair"})
        self.assertEqual(data["changes"]["status"], {"from": "in-stock", "to": "in-repair"})
        self.assertTrue(data["object_url"].startswith("https://itam.example.com/"))
        # Summary omits detailed-only metadata.
        self.assertNotIn("manufacturer", data["object"])
        self.assertNotIn("model", data["object"])
        self.assertNotIn("purchase_date", data["object"])
        rendered = json.dumps(body, default=str)
        self.assertNotIn(endpoint_secret, rendered)
        self.assertNotIn("endpoint-header-secret", rendered)
        self.assertNotIn("endpoint-signing-secret", rendered)

    @override_settings(ITAMBOX_BASE_URL="https://itam.example.com")
    @patch("core.http.request_pinned")
    def test_detailed_profile_includes_secondary_metadata(self, request_pinned):
        request_pinned.return_value = _response()
        endpoint = self.make_endpoint("detailed")
        self.make_rule(endpoint)

        self.update_asset_status()

        body = json.loads(request_pinned.call_args.kwargs["data"])
        data = body["data"]
        self.assertEqual(data["snapshot_profile"], "detailed")
        self.assertEqual(data["object"]["manufacturer"]["name"], "Lenovo")
        self.assertEqual(data["object"]["model"], "ThinkPad X1")
        self.assertEqual(data["object"]["purchase_date"], "2025-01-15")
        self.assertEqual(data["object"]["in_service_date"], "2025-02-01")
        self.assertIn("object_url", data)

    @patch("core.http.request_pinned")
    def test_metadata_rule_also_present_does_not_change_summary_delivery(self, request_pinned):
        request_pinned.side_effect = [_response(), _response()]
        metadata_endpoint = self.make_endpoint("metadata", name="Metadata endpoint")
        summary_endpoint = self.make_endpoint("summary", name="Summary endpoint")
        self.make_rule(metadata_endpoint)
        self.make_rule(summary_endpoint)

        self.update_asset_status()

        event = self._latest_update_event()
        self.assertTrue(event.snapshot)
        deliveries = dict(
            WebhookDelivery._base_manager.filter(event=event).values_list("endpoint_id", "target_payload_profile")
        )
        self.assertEqual(deliveries[metadata_endpoint.pk], "metadata")
        self.assertEqual(deliveries[summary_endpoint.pk], "summary")
        payloads = [json.loads(call.kwargs["data"]) for call in request_pinned.call_args_list]
        by_endpoint_data = {payload["data"].get("snapshot_profile", "metadata"): payload for payload in payloads}
        self.assertEqual(
            by_endpoint_data["metadata"]["data"],
            {"app_label": "assets", "model_name": "asset", "tenant_scope": "tenant"},
        )
        self.assertEqual(by_endpoint_data["summary"]["data"]["snapshot_profile"], "summary")

    @patch("core.http.request_pinned")
    def test_endpoint_profile_change_refreshes_rule_index_for_future_events(self, request_pinned):
        request_pinned.return_value = _response()
        endpoint = self.make_endpoint("metadata")
        self.make_rule(endpoint)

        self.update_asset_status()
        first_event = self._latest_update_event()
        self.assertEqual(first_event.snapshot, {})

        endpoint.payload_profile = "summary"
        endpoint.save()
        self.asset.name = "ThinkPad X1 Carbon Gen 2"
        self.asset.save()
        second_event = self._latest_update_event()
        self.assertNotEqual(second_event.pk, first_event.pk)
        self.assertEqual(second_event.snapshot["object"]["name"], "ThinkPad X1 Carbon Gen 2")

    @patch("core.http.request_pinned")
    def test_delete_event_snapshot_keeps_identity_and_fields(self, request_pinned):
        request_pinned.return_value = _response()
        endpoint = self.make_endpoint("summary")
        self.make_rule(endpoint, events=("delete",))

        self.asset.delete()

        event = Event._base_manager.filter(
            model=self.asset_ct, object_id=self.asset.pk, action=Event.ACTION_DELETE
        ).latest("pk")
        self.assertEqual(event.snapshot["object"]["id"], self.asset.pk)
        self.assertEqual(event.snapshot["object"]["serial"], "PF3ABC12")
        payload = json.loads(request_pinned.call_args.kwargs["data"])
        self.assertEqual(payload["event"], "delete")
        self.assertEqual(payload["data"]["object"]["asset_tag"], "AST-00042")
        self.assertEqual(payload["data"]["object"]["status"]["slug"], "in-stock")

    @patch("core.http.request_pinned")
    def test_license_secret_never_reaches_snapshot_or_payload(self, request_pinned):
        request_pinned.return_value = _response()
        software = Software.objects.create(name="Office", manufacturer=self.mfr, tenant=self.tenant)
        license_row = License.objects.create(
            name="Office 365",
            software=software,
            license_type="subscription_seat",
            seats=25,
            product_key="LIC-PLAINTEXT-SECRET",
            tenant=self.tenant,
        )
        license_ct = ContentType.objects.get_for_model(License)
        endpoint = self.make_endpoint("summary")
        EventRule.objects.create(
            name="License summary rule",
            model=license_ct,
            events=[Event.ACTION_UPDATE],
            action_type=EventRule.ACTION_WEBHOOK,
            webhook=endpoint,
            tenant=self.tenant,
            enabled=True,
        )
        license_row.seats = 30
        license_row.save()

        event = Event._base_manager.filter(model=license_ct, object_id=license_row.pk).latest("pk")
        body_text = request_pinned.call_args.kwargs["data"]
        self.assertNotIn("LIC-PLAINTEXT-SECRET", json.dumps(event.snapshot, default=str))
        self.assertNotIn("product_key", json.dumps(event.snapshot, default=str))
        self.assertNotIn("LIC-PLAINTEXT-SECRET", body_text)
        self.assertNotIn("product_key", body_text)
        payload = json.loads(body_text)
        self.assertEqual(payload["data"]["object"]["seats"], 30)
        self.assertEqual(payload["data"]["object"]["license_type"], "subscription_seat")

    @patch("core.http.request_pinned")
    def test_redelivery_replays_immutable_snapshot_and_snapshotted_profile(self, request_pinned):
        request_pinned.return_value = _response()
        endpoint = self.make_endpoint("summary")
        self.make_rule(endpoint)

        self.update_asset_status()
        source = WebhookDelivery._base_manager.get(event=self._latest_update_event())
        original_payload = json.loads(request_pinned.call_args.kwargs["data"])
        self.assertEqual(original_payload["data"]["snapshot_profile"], "summary")

        # Mutate the source object and the endpoint configuration after emission.
        self.asset.name = "Renamed After Emission"
        self.asset.status = self.status_in_stock
        self.asset.save()
        endpoint.payload_profile = "detailed"
        endpoint.save()

        with patch("extras.tasks.webhooks.async_task") as async_task:
            redelivery = redeliver_webhook_delivery(source.pk, actor_id=self.actor.pk)
            task_args, task_kwargs = async_task.call_args
        self.assertEqual(redelivery.target_payload_profile, "summary")
        self.assertEqual(redelivery.redelivered_from_id, source.pk)
        with patch("core.http.request_pinned", return_value=_response()) as redelivery_request:
            send_webhook_task(task_args[1], **task_kwargs)
        replay_payload = json.loads(redelivery_request.call_args.kwargs["data"])
        self.assertEqual(replay_payload["data"], original_payload["data"])
        self.assertEqual(replay_payload["data"]["object"]["name"], "ThinkPad X1 Carbon")
        self.assertEqual(replay_payload["data"]["object"]["status"]["slug"], "in-repair")
        self.assertEqual(replay_payload["data"]["snapshot_profile"], "summary")

    @patch("core.http.request_pinned")
    def test_test_send_uses_synthetic_sample_for_non_metadata_profile(self, request_pinned):
        request_pinned.return_value = _response()
        endpoint = self.make_endpoint("summary")
        with patch("extras.tasks.webhooks.async_task") as async_task:
            delivery = send_webhook_test(endpoint.pk, actor_id=self.actor.pk)
            task_args, task_kwargs = async_task.call_args
        self.assertEqual(delivery.target_payload_profile, "summary")
        send_webhook_task(task_args[1], **task_kwargs)
        payload = json.loads(request_pinned.call_args.kwargs["data"])
        self.assertEqual(payload["event"], "test")
        self.assertEqual(payload["model"], "extras.WebhookEndpoint")
        data = payload["data"]
        self.assertEqual(data["snapshot_profile"], "summary")
        self.assertEqual(data["object"]["display"], "ITAMbox webhook sample object")
        self.assertEqual(data["changes"], {"status": {"from": "pending", "to": "active"}})
        rendered = json.dumps(payload, default=str)
        self.assertNotIn(self.tenant.slug, rendered)
        self.assertNotIn("ThinkPad X1 Carbon", rendered)
        self.assertNotIn("snapshot-tenant", rendered)

    @patch("core.http.request_pinned")
    def test_metadata_test_send_keeps_exact_legacy_test_data(self, request_pinned):
        request_pinned.return_value = _response()
        endpoint = self.make_endpoint("metadata")
        with patch("extras.tasks.webhooks.async_task") as async_task:
            send_webhook_test(endpoint.pk, actor_id=self.actor.pk)
            task_args, task_kwargs = async_task.call_args
        send_webhook_task(task_args[1], **task_kwargs)
        payload = json.loads(request_pinned.call_args.kwargs["data"])
        self.assertEqual(
            payload["data"],
            {"app_label": "extras", "model_name": "webhookendpoint"},
        )
        self.assertNotIn("snapshot_profile", payload["data"])

    def test_delivery_rejects_event_from_another_tenant_for_snapshot_profiles(self):
        endpoint = self.make_endpoint("summary")
        event = Event._base_manager.create(
            model=self.asset_ct,
            object_id=999,
            action=Event.ACTION_UPDATE,
            data={"app_label": "assets", "model_name": "asset", "tenant_scope": "tenant"},
            snapshot={"object": {"id": 999, "display": "CROSS-TENANT-MARKER"}, "changes": {}},
            tenant_id=self.other_tenant.pk,
        )
        delivery = WebhookDelivery._base_manager.create(
            tenant=self.tenant,
            endpoint=endpoint,
            event=event,
            delivery_id=str(uuid4()),
            status=WebhookDelivery.STATUS_PENDING,
            payload_timestamp=event.timestamp,
            target_url=endpoint.url,
            target_http_method="POST",
            target_headers={},
            target_secret="",
            target_enabled=True,
            target_tenant_id=self.tenant.pk,
            target_retry_count=0,
            target_retry_backoff=0,
            target_payload_profile="summary",
        )
        assertions = WebhookDeliveryAssertions(
            delivery_pk=delivery.pk,
            delivery_id=UUID(delivery.delivery_id),
            webhook_endpoint_id=endpoint.pk,
            event_id=event.pk,
            tenant_id=self.tenant.pk,
            test_send=False,
        )
        with patch("core.http.request_pinned") as request_pinned:
            result = send_webhook_task(assertions=assertions)
        self.assertEqual(result.disposition.value, "terminal")
        request_pinned.assert_not_called()
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, WebhookDelivery.STATUS_DEAD)
        self.assertNotIn("CROSS-TENANT-MARKER", delivery.error_message)

    def test_delivery_with_unknown_target_profile_fails_closed(self):
        endpoint = self.make_endpoint("summary")
        event = Event._base_manager.create(
            model=self.asset_ct,
            object_id=1002,
            action=Event.ACTION_UPDATE,
            data={"app_label": "assets", "model_name": "asset", "tenant_scope": "tenant"},
            snapshot={"object": {"id": 1002, "display": "PROFILE-MARKER"}, "changes": {}},
            tenant_id=self.tenant.pk,
        )
        delivery = WebhookDelivery._base_manager.create(
            tenant=self.tenant,
            endpoint=endpoint,
            event=event,
            delivery_id=str(uuid4()),
            status=WebhookDelivery.STATUS_PENDING,
            payload_timestamp=event.timestamp,
            target_url=endpoint.url,
            target_http_method="POST",
            target_headers={},
            target_secret="",
            target_enabled=True,
            target_tenant_id=self.tenant.pk,
            target_retry_count=0,
            target_retry_backoff=0,
            target_payload_profile="bogus-profile",
        )
        assertions = WebhookDeliveryAssertions(
            delivery_pk=delivery.pk,
            delivery_id=UUID(delivery.delivery_id),
            webhook_endpoint_id=endpoint.pk,
            event_id=event.pk,
            tenant_id=self.tenant.pk,
            test_send=False,
        )
        with patch("core.http.request_pinned") as request_pinned:
            result = send_webhook_task(assertions=assertions)
        self.assertEqual(result.disposition.value, "terminal")
        request_pinned.assert_not_called()
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, WebhookDelivery.STATUS_DEAD)
        self.assertNotIn("PROFILE-MARKER", delivery.error_message or "")

    def test_cross_tenant_endpoint_target_is_not_snapshotted(self):
        endpoint = self.make_endpoint("summary")
        rule = self.make_rule(endpoint)
        self.assertIsNone(_event_rule_target_snapshot(rule, self.other_tenant.pk))

    def test_snapshot_contents_never_reach_error_message_or_logs(self):
        endpoint = self.make_endpoint("summary")
        event = Event._base_manager.create(
            model=self.asset_ct,
            object_id=1001,
            action=Event.ACTION_UPDATE,
            data={"app_label": "assets", "model_name": "asset", "tenant_scope": "tenant"},
            snapshot={"object": {"id": 1001, "display": "SNAP-SECRET-MARKER"}, "changes": {}},
            tenant_id=self.tenant.pk,
        )
        delivery = WebhookDelivery._base_manager.create(
            tenant=self.tenant,
            endpoint=endpoint,
            event=event,
            delivery_id=str(uuid4()),
            status=WebhookDelivery.STATUS_PENDING,
            payload_timestamp=event.timestamp,
            target_url=endpoint.url,
            target_http_method="POST",
            target_headers={},
            target_secret="",
            target_enabled=True,
            target_tenant_id=self.tenant.pk,
            target_retry_count=0,
            target_retry_backoff=0,
            target_payload_profile="summary",
        )
        assertions = WebhookDeliveryAssertions(
            delivery_pk=delivery.pk,
            delivery_id=UUID(delivery.delivery_id),
            webhook_endpoint_id=endpoint.pk,
            event_id=event.pk,
            tenant_id=self.tenant.pk,
            test_send=False,
        )
        with (
            patch("core.http.request_pinned", side_effect=requests.ConnectionError("boom")),
            self.assertLogs("extras.tasks.webhooks", level="WARNING") as captured,
        ):
            send_webhook_task(assertions=assertions)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, WebhookDelivery.STATUS_DEAD)
        self.assertNotIn("SNAP-SECRET-MARKER", delivery.error_message)
        self.assertNotIn("SNAP-SECRET-MARKER", "\n".join(captured.output))


class SnapshotSystemWideEndpointTests(SnapshotFixtureMixin, TestCase):
    def setUp(self):
        self.make_fixtures()
        self.operator = User.objects.create_user(username="snapshot-operator", password="pw")
        self.staff = User.objects.create_user(username="snapshot-staff", password="pw", is_staff=True)

    def tearDown(self):
        set_current_user(None)
        set_current_tenant(None)
        set_current_membership(None)
        super().tearDown()

    def test_model_clean_rejects_system_wide_endpoint_for_non_admin_actor(self):
        set_current_user(self.operator)
        endpoint = WebhookEndpoint(name="Global by operator", url="http://8.8.8.8/global", tenant=None)
        with self.assertRaisesMessage(ValidationError, "Only platform administrators"):
            endpoint.full_clean()
        set_current_user(self.staff)
        endpoint.full_clean()
        set_current_user(self.actor)
        endpoint.full_clean()
        # System contexts (no ambient user) remain allowed for migrations/workers.
        set_current_user(None)
        endpoint.full_clean()

    def test_form_binds_non_admin_create_to_active_tenant(self):
        set_current_user(self.operator)
        set_current_tenant(self.tenant)
        form = WebhookEndpointForm(
            data={
                "name": "Operator endpoint",
                "url": "http://8.8.8.8/operator-hook",
                "http_method": "POST",
                "payload_profile": "summary",
                "payload_format": "auto",
                "payload_preset": "",
                "secret": "",
                "headers": "{}",
                "enabled": "on",
                "retry_count": 2,
                "retry_backoff": 30,
                "tenant": str(self.other_tenant.pk),
            }
        )
        self.assertTrue(form.is_valid(), form.errors)
        endpoint = form.save()
        self.assertEqual(endpoint.tenant_id, self.tenant.pk)
        self.assertEqual(endpoint.payload_profile, "summary")

    def test_form_rejects_non_admin_create_without_single_active_tenant(self):
        set_current_user(self.operator)
        set_current_tenant(None)
        form = WebhookEndpointForm(
            data={
                "name": "Operator global attempt",
                "url": "http://8.8.8.8/operator-global",
                "http_method": "POST",
                "payload_profile": "metadata",
                "payload_format": "auto",
                "payload_preset": "",
                "secret": "",
                "headers": "{}",
                "enabled": "on",
                "retry_count": 2,
                "retry_backoff": 30,
            }
        )
        self.assertFalse(form.is_valid())
        self.assertTrue(form.non_field_errors())
        self.assertEqual(WebhookEndpoint._base_manager.filter(name="Operator global attempt").count(), 0)

    def test_form_admin_create_keeps_explicit_tenant_choice_and_save_commit_false(self):
        set_current_user(self.actor)
        set_current_tenant(self.tenant)
        form = WebhookEndpointForm(
            data={
                "name": "Admin chosen endpoint",
                "url": "http://8.8.8.8/admin-chosen",
                "http_method": "POST",
                "payload_profile": "metadata",
                "payload_format": "auto",
                "payload_preset": "",
                "secret": "",
                "headers": "{}",
                "enabled": "on",
                "retry_count": 0,
                "retry_backoff": 0,
                "tenant": str(self.tenant.pk),
            }
        )
        self.assertTrue(form.is_valid(), form.errors)
        endpoint = form.save(commit=False)
        self.assertIsNone(endpoint.pk)
        endpoint.save()
        self.assertIsNotNone(endpoint.pk)
        self.assertEqual(endpoint.tenant_id, self.tenant.pk)


class WebhookProfileColumnReadyTests(TestCase):
    def test_introspection_failure_fails_closed(self):
        introspection_class = type(connection.introspection)
        for exc in (OperationalError("gone"), ProgrammingError("gone")):
            with patch.object(introspection_class, "get_table_description", side_effect=exc):
                self.assertFalse(_webhook_profile_column_ready())
        self.assertTrue(_webhook_profile_column_ready())


class SnapshotApiTests(SnapshotFixtureMixin, TenantTestMixin, APITestCase):
    def setUp(self):
        self.make_fixtures()
        self.operator = User.objects.create_user(username="snapshot_api_operator", password="pw")
        grant(
            self.operator,
            self.tenant,
            Role.objects.create(
                tenant=self.tenant,
                name="Snapshot API operator",
                permissions=[
                    "extras.view_webhookendpoint",
                    "extras.add_webhookendpoint",
                    "extras.change_webhookendpoint",
                ],
            ),
        )
        self.list_url = reverse("api:extras_api:webhookendpoint-list")

    def _login(self, user, tenant):
        self.client.force_login(user)
        session = self.client.session
        session["active_tenant_id"] = tenant.pk
        session.save()
        membership = user.memberships.filter(tenant=tenant, is_active=True).first()
        self.set_active_tenant(tenant, membership)

    def test_serializer_exposes_payload_profile_with_metadata_default(self):
        endpoint = self.make_endpoint("metadata")
        context = {"request": APIRequestFactory().get("/")}
        data = WebhookEndpointSerializer(endpoint, context=context).data
        self.assertEqual(data["payload_profile"], "metadata")
        self.assertIn("payload_profile_display", data)
        delivery = WebhookDelivery._base_manager.create(
            tenant=self.tenant,
            endpoint=endpoint,
            delivery_id=str(uuid4()),
            status=WebhookDelivery.STATUS_PENDING,
        )
        delivery_data = WebhookDeliverySerializer(delivery, context=context).data
        self.assertEqual(delivery_data["target_payload_profile"], "metadata")

    def test_api_rejects_unknown_payload_profile(self):
        self.client.force_authenticate(self.actor)
        response = self.client.post(
            self.list_url,
            {"name": "Bad profile", "target_url": "http://8.8.8.8/bad-profile", "payload_profile": "raw"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("payload_profile", response.data)
        self.assertEqual(WebhookEndpoint._base_manager.filter(name="Bad profile").count(), 0)

    def test_non_superuser_api_create_binds_active_tenant_even_with_null_tenant_submitted(self):
        self._login(self.operator, self.tenant)
        response = self.client.post(
            self.list_url,
            {
                "name": "Operator API endpoint",
                "target_url": "http://8.8.8.8/operator-api",
                "payload_profile": "summary",
                "tenant": None,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        endpoint = WebhookEndpoint._base_manager.get(pk=response.data["id"])
        self.assertEqual(endpoint.tenant_id, self.tenant.pk)
        self.assertEqual(endpoint.payload_profile, "summary")

    def test_superuser_api_can_create_system_wide_endpoint(self):
        self.client.force_authenticate(self.actor)
        response = self.client.post(
            self.list_url,
            {
                "name": "Global API endpoint",
                "target_url": "http://8.8.8.8/global-api",
                "payload_profile": "detailed",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        endpoint = WebhookEndpoint._base_manager.get(pk=response.data["id"])
        self.assertIsNone(endpoint.tenant_id)
        self.assertEqual(endpoint.payload_profile, "detailed")

import json
from datetime import date
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from model_bakery import baker

from core.models import Notification
from extras.api.serializers import EventRuleSerializer
from extras.forms import EventRuleForm
from extras.models import Event, EventRule
from extras.models.event_catalog import (
    allowed_fields,
    evaluate_document,
    extract_predicate_values,
    has_authored_conditions,
    validate_rule_conditions,
    validate_version1_conditions,
)
from extras.services import events as event_service
from itambox.middleware import set_current_user
from organization.models import Site, Tenant
from procurement.models import Contract


def _doc(predicates, match="all"):
    return {"version": 1, "match": match, "predicates": predicates}


class ConditionCatalogValidationTests(TestCase):
    def test_empty_and_legacy_classification(self):
        self.assertFalse(has_authored_conditions({}))
        self.assertFalse(has_authored_conditions(None))
        self.assertFalse(has_authored_conditions({"rules": []}))
        self.assertFalse(has_authored_conditions(_doc([{"field": "status", "op": "eq", "value": "active"}])))
        self.assertTrue(has_authored_conditions({"rules": [{"field": "x"}]}))
        self.assertTrue(has_authored_conditions({"field": "status", "op": "eq", "value": "x"}))
        self.assertTrue(has_authored_conditions({"version": 2, "match": "all", "predicates": []}))
        self.assertTrue(has_authored_conditions([]))

    def test_valid_version1_documents_across_catalog_models(self):
        cases = [
            ("procurement.contract", {"field": "status", "op": "eq", "value": "active"}),
            ("procurement.contract", {"field": "auto_renew", "op": "eq", "value": True}),
            ("assets.asset", {"field": "status", "op": "changed_to", "value": "deployed"}),
            ("assets.asset", {"field": "assigned_to_present", "op": "exists", "value": True}),
            ("assets.asset", {"field": "asset_type", "op": "in", "value": ["laptop", 4]}),
            ("assets.asset", {"field": "tags", "op": "contains", "value": "production"}),
            ("inventory.accessory", {"field": "category", "op": "neq", "value": "spares"}),
            ("organization.location", {"field": "tenant", "op": "eq", "value": "acme"}),
        ]
        for model_label, predicate in cases:
            with self.subTest(model=model_label, predicate=predicate):
                self.assertEqual(validate_rule_conditions(_doc([predicate]), model_label), [])

    def test_invalid_schema_rejected(self):
        invalid_documents = [
            {"version": 1, "match": "all", "predicates": []},
            _doc([{"field": "status", "op": "eq", "value": "x"}] * 11),
            {"version": 1, "match": "xor", "predicates": [{"field": "status", "op": "eq", "value": "x"}]},
            _doc([]),
            {"version": 1, "match": "all", "predicates": [{"field": "status", "op": "eq", "value": "x"}], "extra": 1},
            _doc(["not-object"]),
            _doc([{"field": "status", "op": "eq"}]),
            _doc([{"field": "status", "op": "regex", "value": "x"}]),
            _doc([{"field": "status", "op": "eq", "value": "x", "nested": {"x": 1}}]),
            _doc([{"field": "unknown", "op": "eq", "value": "x"}]),
            _doc([{"field": "status", "op": "eq", "value": "x" * 201}]),
            _doc([{"field": "status", "op": "eq", "value": {"nested": True}}]),
            _doc([{"field": "status", "op": "in", "value": "not-a-list"}]),
            _doc([{"field": "status", "op": "in", "value": [["nested"]]}]),
            _doc([{"field": "status", "op": "in", "value": [f"v{i}" for i in range(51)]}]),
            _doc([{"field": "auto_renew", "op": "eq", "value": "yes"}]),
            _doc([{"field": "auto_renew", "op": "contains", "value": "tr"}]),
            _doc([{"field": "auto_renew", "op": "exists", "value": "yes"}]),
            _doc([{"field": "auto_renew", "op": "changed", "value": 1}]),
        ]
        for document in invalid_documents:
            with self.subTest(document=document):
                self.assertTrue(validate_rule_conditions(document, "procurement.contract"))

    def test_legacy_document_is_withdrawn_on_write(self):
        errors = validate_rule_conditions({"field": "status", "op": "eq", "value": "x"}, "procurement.contract")
        self.assertTrue(errors)
        self.assertIn("withdrawn", errors[0])

    def test_cross_tenant_guard_in_validation(self):
        tenant_a = Tenant.objects.create(name="Tenant A", slug="tenant-a")
        tenant_b = Tenant.objects.create(name="Tenant B", slug="tenant-b")
        own = _doc([{"field": "tenant", "op": "eq", "value": "tenant-a"}])
        other = _doc([{"field": "tenant", "op": "eq", "value": "tenant-b"}])
        other_by_id = _doc([{"field": "tenant", "op": "in", "value": [tenant_b.pk]}])

        self.assertEqual(
            validate_rule_conditions(own, "procurement.contract", tenant_id=tenant_a.pk, tenant_slug="tenant-a"), []
        )
        self.assertTrue(
            validate_rule_conditions(other, "procurement.contract", tenant_id=tenant_a.pk, tenant_slug="tenant-a")
        )
        self.assertTrue(
            validate_rule_conditions(other_by_id, "procurement.contract", tenant_id=tenant_a.pk, tenant_slug="tenant-a")
        )
        # System-wide rules may filter by tenant.
        self.assertEqual(validate_rule_conditions(other, "procurement.contract"), [])

    def test_generic_model_only_exposes_tenant(self):
        self.assertEqual(allowed_fields("organization.location"), ("tenant",))
        self.assertEqual(allowed_fields("extras.tag"), ())

    def test_maintenance_catalog_uses_actual_content_type_label(self):
        from assets.models import AssetMaintenance

        self.assertEqual(set(allowed_fields("assets.assetmaintenance")), {"maintenance_type", "status", "tenant"})
        self.assertEqual(allowed_fields(AssetMaintenance), ("maintenance_type", "status", "tenant"))
        self.assertEqual(allowed_fields("assets.maintenance"), ())

    def test_rule_model_clean_rejects_invalid_structured_conditions(self):
        ct = ContentType.objects.get_for_model(Contract)
        rule = EventRule(
            name="Bad structured rule",
            model=ct,
            events=["update"],
            action_type=EventRule.ACTION_NOTIFICATION,
            conditions=_doc([{"field": "secret_field", "op": "eq", "value": "x"}]),
        )
        with self.assertRaises(ValidationError):
            rule.clean()

    def test_rule_model_clean_rejects_cross_tenant_predicate(self):
        tenant_a = Tenant.objects.create(name="Tenant A", slug="tenant-a")
        tenant_b = Tenant.objects.create(name="Tenant B", slug="tenant-b")
        rule = EventRule(
            name="Cross tenant rule",
            model=ContentType.objects.get_for_model(Contract),
            tenant=tenant_a,
            events=["update"],
            action_type=EventRule.ACTION_NOTIFICATION,
            conditions=_doc([{"field": "tenant", "op": "eq", "value": tenant_b.slug}]),
        )
        with self.assertRaises(ValidationError):
            rule.clean()


class ConditionEvaluationTests(TestCase):
    def test_value_and_transition_operator_semantics(self):
        facts = {
            "values": {
                "status": "Deployed",
                "asset_type": {"id": 7, "slug": "laptop"},
                "tags": ["production", "audit"],
                "assigned_to_present": True,
            },
            "changes": {
                "status": {"from": "in-stock", "to": "Deployed"},
                "assigned_to_present": {"from": False, "to": True},
            },
        }
        cases = [
            ({"field": "status", "op": "eq", "value": "Deployed"}, True),
            ({"field": "status", "op": "eq", "value": "deployed"}, False),
            ({"field": "status", "op": "neq", "value": "in-stock"}, True),
            ({"field": "status", "op": "in", "value": ["deployed", "Deployed"]}, True),
            ({"field": "status", "op": "not_in", "value": ["deployed"]}, True),
            ({"field": "status", "op": "contains", "value": "ploy"}, True),
            ({"field": "status", "op": "contains", "value": "retired"}, False),
            ({"field": "asset_type", "op": "eq", "value": "laptop"}, True),
            ({"field": "asset_type", "op": "eq", "value": 7}, True),
            ({"field": "asset_type", "op": "eq", "value": "desktop"}, False),
            ({"field": "tags", "op": "contains", "value": "production"}, True),
            ({"field": "tags", "op": "contains", "value": "spare"}, False),
            ({"field": "tags", "op": "exists", "value": True}, True),
            ({"field": "assigned_to_present", "op": "eq", "value": True}, True),
            ({"field": "assigned_to_present", "op": "changed", "value": True}, True),
            ({"field": "status", "op": "changed", "value": True}, True),
            ({"field": "status", "op": "changed", "value": False}, False),
            ({"field": "status", "op": "changed_to", "value": "Deployed"}, True),
            ({"field": "status", "op": "changed_to", "value": "in-stock"}, False),
            ({"field": "status", "op": "changed_from", "value": "in-stock"}, True),
            ({"field": "status", "op": "changed_from", "value": "Deployed"}, False),
            ({"field": "status", "op": "changed_to", "value": "laptop"}, False),
        ]
        for predicate, expected in cases:
            with self.subTest(predicate=predicate):
                self.assertIs(
                    evaluate_document(_doc([predicate]), facts, model="assets.asset"),
                    expected,
                )

    def test_match_all_any_and_missing_transition(self):
        facts = {
            "values": {"status": "Deployed", "assigned_to_present": False},
            "changes": {"status": {"from": "in-stock", "to": "Deployed"}},
        }
        all_doc = _doc(
            [
                {"field": "status", "op": "eq", "value": "Deployed"},
                {"field": "assigned_to_present", "op": "eq", "value": False},
            ]
        )
        any_doc = _doc(
            [
                {"field": "status", "op": "eq", "value": "retired"},
                {"field": "assigned_to_present", "op": "eq", "value": False},
            ],
            match="any",
        )
        no_transition = _doc([{"field": "assigned_to_present", "op": "changed", "value": False}])

        self.assertTrue(evaluate_document(all_doc, facts, model="assets.asset"))
        self.assertTrue(evaluate_document(any_doc, facts, model="assets.asset"))
        self.assertFalse(evaluate_document(no_transition, facts, model="assets.asset"))
        self.assertFalse(evaluate_document(all_doc, {}, model="assets.asset"))
        self.assertFalse(evaluate_document(all_doc, {"values": {}, "changes": {}}, model="assets.asset"))

    def test_invalid_or_unknown_evaluation_fails_closed(self):
        facts = {"values": {"status": "Deployed"}, "changes": {}}
        invalid = _doc([{"field": "status", "op": "eq", "value": "Deployed"}])
        invalid["extra"] = True
        self.assertFalse(evaluate_document(invalid, facts, model="assets.asset"))
        wrong_model = _doc([{"field": "network_secret", "op": "eq", "value": "x"}])
        self.assertFalse(evaluate_document(wrong_model, facts, model="assets.asset"))

    def test_evaluation_enforces_tenant_boundary(self):
        tenant_a = Tenant.objects.create(name="Tenant A", slug="tenant-a")
        Tenant.objects.create(name="Tenant B", slug="tenant-b")
        facts = {"values": {"status": "active", "tenant": {"id": tenant_a.pk, "slug": "tenant-a"}}, "changes": {}}
        cross = _doc([{"field": "tenant", "op": "neq", "value": "tenant-b"}])
        own = _doc([{"field": "tenant", "op": "eq", "value": "tenant-a"}])
        self.assertTrue(evaluate_document(cross, facts, model="procurement.contract"))
        self.assertFalse(
            evaluate_document(
                cross, facts, model="procurement.contract", tenant_id=tenant_a.pk, tenant_slug=tenant_a.slug
            )
        )
        self.assertTrue(
            evaluate_document(
                own, facts, model="procurement.contract", tenant_id=tenant_a.pk, tenant_slug=tenant_a.slug
            )
        )


class EventRuleWriteValidationTests(TestCase):
    def setUp(self):
        self.ct = ContentType.objects.get_for_model(Contract)
        self.tenant = Tenant.objects.create(name="Write Tenant", slug="write-tenant")
        self.admin = get_user_model().objects.create_superuser(
            username="form-admin", password="pw", email="form-admin@example.test"
        )
        set_current_user(self.admin)

    def tearDown(self):
        set_current_user(None)

    def form_data(self, conditions, **overrides):
        data = {
            "name": "Rule",
            "model": self.ct.pk,
            "events": ["update"],
            "action_type": EventRule.ACTION_NOTIFICATION,
            "conditions": json.dumps(conditions),
            "action_config": "{}",
            "enabled": True,
            "tenant": self.tenant.pk,
        }
        data.update(overrides)
        return data

    def test_form_rejects_cross_tenant_predicate(self):
        other = Tenant.objects.create(name="Other Tenant", slug="other-tenant")
        conditions = _doc([{"field": "tenant", "op": "eq", "value": other.slug}])
        form = EventRuleForm(data=self.form_data(conditions))

        self.assertFalse(form.is_valid())
        self.assertIn("cross-tenant", str(form.errors["conditions"]))

    def test_form_accepts_own_tenant_predicate(self):
        conditions = _doc([{"field": "tenant", "op": "eq", "value": self.tenant.slug}])
        form = EventRuleForm(data=self.form_data(conditions))

        self.assertTrue(form.is_valid(), form.errors)

    def test_serializer_rejects_cross_tenant_predicate_on_update(self):
        rule = EventRule._base_manager.create(
            name="API Rule",
            model=self.ct,
            tenant=self.tenant,
            events=["update"],
            action_type=EventRule.ACTION_NOTIFICATION,
            conditions=_doc([{"field": "status", "op": "eq", "value": "active"}]),
        )
        other = Tenant.objects.create(name="Other API Tenant", slug="other-api-tenant")
        serializer = EventRuleSerializer(
            instance=rule,
            data={"conditions": _doc([{"field": "tenant", "op": "eq", "value": other.slug}])},
            partial=True,
        )

        self.assertFalse(serializer.is_valid())
        self.assertIn("cross-tenant", str(serializer.errors["conditions"]))

    def test_serializer_accepts_valid_version1_update(self):
        rule = EventRule._base_manager.create(
            name="API Rule",
            model=self.ct,
            tenant=self.tenant,
            events=["update"],
            action_type=EventRule.ACTION_NOTIFICATION,
            conditions=_doc([{"field": "status", "op": "eq", "value": "active"}]),
        )
        valid = _doc([{"field": "status", "op": "changed_to", "value": "active"}])
        serializer = EventRuleSerializer(instance=rule, data={"conditions": valid}, partial=True)

        self.assertTrue(serializer.is_valid(), serializer.errors)


class EventFactCaptureTests(TransactionTestCase):
    def setUp(self):
        self.ct = ContentType.objects.get_for_model(Contract)
        self.root = get_user_model().objects.create_superuser(
            username="event-facts-root", password="pw", email="root@example.test"
        )

    def _create_contract(self, **overrides):
        values = {
            "name": "Support Contract",
            "contract_number": "C-100",
            "status": "draft",
            "start_date": date(2026, 1, 1),
            "end_date": date(2026, 12, 31),
        }
        values.update(overrides)
        return Contract.objects.create(**values)

    def _rule(self, conditions):
        return EventRule.objects.create(
            name="Structured rule",
            model=self.ct,
            events=["update"],
            action_type=EventRule.ACTION_NOTIFICATION,
            action_config={"subject": "STRUCTURED-CONDITION-FIRED", "body": "x"},
            conditions=conditions,
            enabled=True,
        )

    def test_update_captures_values_and_changes_and_evaluates_after_live_mutation(self):
        self._rule(_doc([{"field": "status", "op": "changed_to", "value": "active"}]))
        contract = self._create_contract()
        with patch("extras.services.events._publish_hint"):
            contract.status = "active"
            contract.save(update_fields=["status"])
            event = Event.objects.get(model=self.ct, object_id=contract.pk, action="update")

        self.assertEqual(event.facts["values"]["status"], "active")
        self.assertEqual(event.facts["changes"]["status"], {"from": "draft", "to": "active"})
        self.assertEqual(event.facts["changes"]["contract_type"], {"from": "support", "to": "support"})

        # Later live mutations or deletion must not change evaluation of the recorded event.
        with patch("extras.services.events._publish_hint"):
            contract.status = "cancelled"
            contract.save(update_fields=["status"])
            Contract._base_manager.filter(pk=contract.pk)._raw_delete(Contract._base_manager.db)
            self.assertFalse(Contract._base_manager.filter(pk=contract.pk).exists())

        self.assertTrue(
            event_service._check_conditions(_doc([{"field": "status", "op": "changed_to", "value": "active"}]), event)
        )
        self.assertTrue(event_service.process_event(event.pk))
        notification = Notification.objects.get(subject="STRUCTURED-CONDITION-FIRED", user=self.root)
        self.assertEqual(notification.kind, Notification.KIND_GLOBAL)

    def test_non_matching_transition_does_not_dispatch(self):
        self._rule(_doc([{"field": "status", "op": "changed_to", "value": "active"}]))
        contract = self._create_contract()
        with patch("extras.services.events._publish_hint"):
            contract.status = "expired"
            contract.save(update_fields=["status"])
            event = Event.objects.get(model=self.ct, object_id=contract.pk, action="update")

        self.assertTrue(event_service.process_event(event.pk))
        self.assertFalse(Notification.objects.filter(subject="STRUCTURED-CONDITION-FIRED").exists())

    def test_unconditional_rule_fast_path_captures_no_facts_and_queries_no_prior_row(self):
        EventRule.objects.create(
            name="Unconditional rule",
            model=self.ct,
            events=["update"],
            action_type=EventRule.ACTION_NOTIFICATION,
            action_config={"subject": "UNCONDITIONAL-FIRED", "body": "x"},
            conditions={},
            enabled=True,
        )
        contract = self._create_contract()
        event_service._rule_index()  # warm the cached index
        ContentType.objects.get_for_model(Contract)  # warm ContentType cache
        contract._presave_deleted_at = None

        with patch("extras.signals.capture_prior_predicate_values") as capture_values:
            with CaptureQueriesContext(connection) as queries:
                from extras.signals import capture_prior_predicate_facts

                capture_prior_predicate_facts(Contract, contract)
        self.assertEqual(len(queries), 0, [q["sql"] for q in queries.captured_queries])
        capture_values.assert_not_called()

    def test_structured_rule_captures_prior_values_only_for_matching_action(self):
        self._rule(_doc([{"field": "status", "op": "eq", "value": "active"}]))
        contract = self._create_contract()
        event_service._rule_index()
        ContentType.objects.get_for_model(Contract)
        contract._presave_deleted_at = None

        with patch("extras.signals.capture_prior_predicate_values", return_value={"status": "draft"}) as capture:
            from extras.signals import capture_prior_predicate_facts

            capture_prior_predicate_facts(Contract, contract)

        capture.assert_called_once()
        self.assertEqual(contract._presave_fact_values, {"status": "draft"})


class StructuredConditionExtractorTests(TestCase):
    def test_asset_extraction_covers_catalog_fields(self):
        from assets.models import Asset, StatusLabel

        tenant = Tenant.objects.create(name="Asset Tenant", slug="asset-tenant")
        status = StatusLabel.objects.create(name="Extract Status", slug="extract-status", type="deployable")
        asset = baker.make(Asset, tenant=tenant, status=status)
        values = extract_predicate_values(asset)
        self.assertEqual(values["status"], "extract-status")
        self.assertEqual(values["status_type"], "deployable")
        self.assertEqual(values["tenant"], {"id": tenant.pk, "slug": "asset-tenant"})
        self.assertIs(values["assigned_to_present"], False)
        self.assertEqual(values["tags"], [])
        self.assertIn("asset_type", values)
        self.assertIn("category", values)
        self.assertIn("location", values)
        self.assertIn("manufacturer", values)

    def test_contract_extraction_includes_tenant_reference(self):
        tenant = Tenant.objects.create(name="Extract Tenant", slug="extract-tenant")
        contract = Contract.objects.create(
            name="Extract Contract",
            contract_number="EX-1",
            tenant=tenant,
            status="active",
            contract_type="support",
            auto_renew=True,
            start_date=date(2026, 1, 1),
            end_date=date(2026, 12, 31),
        )
        values = extract_predicate_values(contract)
        self.assertEqual(values["status"], "active")
        self.assertEqual(values["contract_type"], "support")
        self.assertTrue(values["auto_renew"])
        self.assertEqual(values["tenant"], {"id": tenant.pk, "slug": "extract-tenant"})

    def test_generic_tenant_only_extraction(self):
        tenant = Tenant.objects.create(name="Location Tenant", slug="location-tenant")
        site = Site.objects.create(name="HQ", slug="hq", tenant=tenant)
        values = extract_predicate_values(site)
        self.assertEqual(set(values), {"tenant"})
        self.assertEqual(values["tenant"], {"id": tenant.pk, "slug": "location-tenant"})
        self.assertTrue(
            validate_version1_conditions(
                _doc([{"field": "status", "op": "eq", "value": "active"}]),
                "organization.site",
            )
        )


class ConditionCatalogInternalTests(TestCase):
    """Unit coverage for every catalog extractor, validator branch, and comparator."""

    @staticmethod
    def _fake_model(app_label, model_name, **attrs):
        meta = type("Meta", (), {"app_label": app_label, "model_name": model_name})()
        cls = type("FakeModel", (), {"_meta": meta})
        obj = cls()
        for key, value in attrs.items():
            setattr(obj, key, value)
        return obj

    def test_relation_and_tenant_extractor_edge_cases(self):
        from extras.models import event_catalog as cat

        self.assertIsNone(cat._relation_ref(None))
        self.assertEqual(cat._relation_ref(type("R", (), {"pk": 1})()), {"id": 1})
        self.assertEqual(cat._relation_ref(type("R", (), {"slug": "only"})()), {"slug": "only"})
        self.assertIsNone(cat._relation_fk(None, "asset_type"))

        tenant = Tenant.objects.create(name="Ref Tenant", slug="ref-tenant")
        fake = self._fake_model(
            "assets",
            "asset",
            status=None,
            tags=None,
            asset_type=None,
            tenant_id=tenant.pk,
            has_active_assignment=False,
        )
        values = extract_predicate_values(fake)
        self.assertIsNone(values["status"])
        self.assertIsNone(values["asset_type"])
        bare = extract_predicate_values(self._fake_model("assets", "asset"))
        self.assertIsNone(bare["tenant"])
        self.assertIsNone(values["category"])
        self.assertEqual(values["tags"], [])
        self.assertEqual(values["tenant"], {"id": tenant.pk, "slug": "ref-tenant"})

        class BrokenTags:
            def values_list(self, *args, **kwargs):
                raise ValueError("tags unavailable")

        fake2 = self._fake_model(
            "assets",
            "asset",
            status=type("S", (), {"slug": "ready", "type": "deployable"})(),
            tags=BrokenTags(),
            asset_type=type(
                "AT",
                (),
                {
                    "pk": 2,
                    "slug": "laptop",
                    "category": None,
                    "manufacturer": type("M", (), {"pk": 3, "slug": "acme"})(),
                },
            )(),
            location=type("L", (), {"pk": 4, "slug": "hq"})(),
            has_active_assignment=True,
            tenant=type("T", (), {"pk": tenant.pk, "slug": "ref-tenant"})(),
        )
        values2 = extract_predicate_values(fake2)
        self.assertEqual(values2["status"], "ready")
        self.assertEqual(values2["status_type"], "deployable")
        self.assertEqual(values2["asset_type"], {"id": 2, "slug": "laptop"})
        self.assertIsNone(values2["category"])
        self.assertEqual(values2["manufacturer"], {"id": 3, "slug": "acme"})
        self.assertEqual(values2["location"], {"id": 4, "slug": "hq"})
        self.assertEqual(values2["tags"], [])
        self.assertTrue(values2["assigned_to_present"])

        fake_ref = self._fake_model(
            "assets", "asset", status=type("NoSlug", (), {})(), tenant=type("EmptyTenant", (), {})()
        )
        self.assertIsNone(extract_predicate_values(fake_ref)["status"])
        self.assertIsNone(extract_predicate_values(fake_ref)["tenant"])

        with patch.object(cat.apps, "get_model", side_effect=RuntimeError("unavailable")):
            fake_tenant = self._fake_model("assets", "asset", tenant_id=tenant.pk)
            self.assertEqual(cat._tenant_ref(fake_tenant), {"id": tenant.pk})

    def test_lookup_tenant_resolution_paths(self):
        from extras.models import event_catalog as cat

        tenant = Tenant.objects.create(name="Lookup Tenant", slug="lookup-tenant")

        class LookupModel:
            _meta = type("Meta", (), {"app_label": "assets", "model_name": "assetassignment"})()
            tenant_lookup = "asset__tenant"

            def __init__(self, asset):
                self.asset = asset

        asset = type("Asset", (), {"tenant": type("T", (), {"pk": tenant.pk, "slug": "lookup-tenant"})()})()
        values = extract_predicate_values(LookupModel(asset))
        self.assertEqual(values["tenant"], {"id": tenant.pk, "slug": "lookup-tenant"})
        values_missing = extract_predicate_values(LookupModel(None))
        self.assertIsNone(values_missing["tenant"])
        self.assertIsNone(cat._resolve_tenant_id(type("NoLookup", (), {"tenant": None})()))

    def test_all_catalog_model_extractors(self):
        tenant = type("T", (), {"pk": 1, "slug": "t"})()
        status = type("S", (), {"slug": "st"})()
        relation = type("R", (), {"pk": 2, "slug": "rel"})()
        cases = [
            (
                "assets",
                "assetassignment",
                {"is_active": True, "asset": type("A", (), {"status": status, "asset_type": relation})()},
            ),
            ("assets", "assetrequest", {"status": "pending", "asset_type": relation}),
            ("assets", "assetmaintenance", {"maintenance_type": "repair", "status": "scheduled"}),
            ("assets", "warranty", {"warranty_type": "hardware"}),
            ("procurement", "purchaseorder", {"status": "draft", "supplier": relation}),
            ("procurement", "contract", {"status": "active", "contract_type": "support", "auto_renew": False}),
            ("licenses", "license", {"license_type": "subscription_seat"}),
            ("subscriptions", "subscription", {"status": "active", "billing_cycle": "annual"}),
            ("inventory", "accessory", {"category": relation, "manufacturer": relation}),
            ("inventory", "consumable", {"category": relation, "manufacturer": relation}),
            ("inventory", "component", {"category": relation, "manufacturer": relation}),
            ("compliance", "custodyreceipt", {"acceptance_status": "accepted", "status": "ignored"}),
            ("compliance", "custodyreceipt", {"acceptance_status": None, "status": "accepted"}),
        ]
        for app_label, model_name, attrs in cases:
            with self.subTest(model=f"{app_label}.{model_name}", attrs=attrs):
                fake = self._fake_model(app_label, model_name, tenant=tenant, **attrs)
                values = extract_predicate_values(fake)
                self.assertIn("tenant", values)
                self.assertTrue(values)

    def test_model_resolution_and_field_spec_helpers(self):
        from assets.models import Manufacturer
        from extras.models import event_catalog as cat

        self.assertIsNone(cat.resolve_model_class(None))
        self.assertIsNone(cat.resolve_model_class("missing.model"))
        self.assertIsNone(cat.resolve_model_class(object()))
        self.assertIs(cat.resolve_model_class(Contract), Contract)

        class RaisingContentType:
            def model_class(self):
                raise LookupError("no model")

            app_label = "assets"
            model = "asset"

        self.assertIsNone(cat.resolve_model_class(RaisingContentType()))
        self.assertEqual(cat.model_label_for(RaisingContentType()), "assets.asset")
        self.assertIsNone(cat.model_label_for(object()))
        self.assertIs(cat.resolve_model_class(ContentType.objects.get_for_model(Contract)), Contract)
        self.assertFalse(cat._model_is_tenant_anchored(None))
        self.assertEqual(cat.field_specs(Manufacturer), {})
        self.assertEqual(cat.field_specs("assets.asset"), cat.MODEL_FIELD_CATALOG["assets.asset"])
        self.assertEqual(cat.field_specs(RaisingContentType()), cat.MODEL_FIELD_CATALOG["assets.asset"])
        self.assertIn("status", cat._validation_catalog(None)[1])
        from assets.models import AssetAssignment

        self.assertTrue(cat._model_is_tenant_anchored(AssetAssignment))

    def test_validator_edge_branches(self):
        from extras.models import event_catalog as cat

        self.assertEqual(cat.validate_version1_conditions("not-a-dict"), ["conditions must be a JSON object."])
        self.assertTrue(cat.validate_version1_conditions({"version": 2, "match": "all", "predicates": []}))
        self.assertTrue(cat.validate_version1_conditions({"version": 1, "predicates": []}))
        self.assertTrue(cat.validate_version1_conditions({"version": 1, "match": "all", "predicates": "nope"}))
        self.assertTrue(
            cat.validate_version1_conditions(_doc([{"field": 5, "op": "eq", "value": "x"}]), "procurement.contract")
        )
        self.assertTrue(
            cat.validate_version1_conditions(
                _doc([{"field": "tenant", "op": "contains", "value": "x"}]), "procurement.contract"
            )
        )
        self.assertTrue(
            cat.validate_version1_conditions(
                _doc([{"field": "status", "op": "contains", "value": 5}]), "procurement.contract"
            )
        )
        self.assertTrue(
            cat.validate_version1_conditions(
                _doc([{"field": "status", "op": "eq", "value": 1.5}]), "procurement.contract"
            )
        )
        self.assertTrue(
            cat.validate_version1_conditions(
                _doc([{"field": "auto_renew", "op": "eq", "value": None}]), "procurement.contract"
            )
        )
        self.assertTrue(
            cat.validate_version1_conditions(
                _doc([{"field": "auto_renew", "op": "in", "value": ["yes"]}]), "procurement.contract"
            )
        )
        self.assertEqual(
            cat.validate_version1_conditions(
                _doc([{"field": "status", "op": "in", "value": [None, "active"]}]), "procurement.contract"
            ),
            [],
        )
        # Tenant guard bool operator is allowed and non-tenant predicates are untouched.
        self.assertEqual(
            cat.validate_version1_conditions(
                _doc([{"field": "tenant", "op": "exists", "value": True}]), "procurement.contract", tenant_id=1
            ),
            [],
        )

    def test_tenant_target_helper_branches(self):
        from extras.models import event_catalog as cat

        self.assertTrue(cat.tenant_target_is_allowed({"field": "status", "op": "eq", "value": "x"}, 1, "t"))
        self.assertTrue(cat.tenant_target_is_allowed({"field": "tenant", "op": "exists", "value": False}, 1, None))
        self.assertTrue(cat.tenant_target_is_allowed({"field": "tenant", "op": "eq", "value": 1}, 1, "t"))
        self.assertTrue(cat.tenant_target_is_allowed({"field": "tenant", "op": "eq", "value": 1}, 1, None))
        self.assertTrue(cat.tenant_target_is_allowed({"field": "tenant", "op": "in", "value": [1, "t"]}, 1, "t"))
        self.assertFalse(cat.tenant_target_is_allowed({"field": "tenant", "op": "eq", "value": 2}, 1, "t"))
        self.assertFalse(cat.tenant_target_is_allowed({"field": "tenant", "op": "eq", "value": "u"}, 1, "t"))
        self.assertFalse(cat.tenant_target_is_allowed({"field": "tenant", "op": "eq", "value": None}, 1, "t"))
        self.assertFalse(cat.tenant_target_is_allowed({"field": "tenant", "op": "eq", "value": True}, 1, "t"))
        self.assertFalse(cat.tenant_target_is_allowed({"field": "tenant", "op": "eq", "value": 1.5}, 1, "t"))

    def test_comparator_and_evaluator_edge_branches(self):
        from extras.models import event_catalog as cat

        self.assertFalse(cat.fact_equals(["a"], None))
        self.assertTrue(cat.fact_equals(["a"], "a"))
        self.assertTrue(cat.fact_equals(None, None))
        self.assertFalse(cat.fact_equals("a", None))
        self.assertTrue(cat.fact_equals(True, True))
        self.assertFalse(cat.fact_equals(1, True))
        self.assertFalse(cat.fact_equals("a", 1))
        self.assertTrue(cat._fact_is_empty(None))
        self.assertTrue(cat._fact_is_empty(""))
        self.assertTrue(cat._fact_is_empty([]))
        self.assertTrue(cat._fact_is_empty({}))
        self.assertFalse(cat._fact_is_empty(0))
        self.assertEqual(cat._fact_text(None), "")
        self.assertEqual(cat._fact_text({"id": 7, "slug": "x"}), "x")
        self.assertEqual(cat._fact_text({"id": 7}), "7")
        self.assertFalse(
            cat._eval_value_predicate({"field": "status", "op": "regex", "value": "x"}, {"status": "a"}, {})
        )
        self.assertFalse(cat._eval_transition_predicate({"field": "status", "op": "regex"}, {"status": "a"}, {}))

        # Exists semantics on absent/empty values.
        facts = {"values": {"status": None, "tags": [], "auto_renew": False}}
        cases = [
            (_doc([{"field": "status", "op": "exists", "value": False}]), "assets.asset", True),
            (_doc([{"field": "status", "op": "exists", "value": True}]), "assets.asset", False),
            (_doc([{"field": "tags", "op": "exists", "value": False}]), "assets.asset", True),
            (_doc([{"field": "auto_renew", "op": "exists", "value": True}]), "procurement.contract", True),
            (_doc([{"field": "status", "op": "contains", "value": "x"}]), "assets.asset", False),
            (_doc([{"field": "status", "op": "eq", "value": None}]), "assets.asset", True),
        ]
        for document, model, expected in cases:
            with self.subTest(document=document):
                self.assertIs(cat.evaluate_document(document, facts, model=model), expected)

        # Malformed facts containers fail closed.
        valid = _doc([{"field": "status", "op": "eq", "value": "x"}])
        self.assertFalse(cat.evaluate_document(valid, None, model="assets.asset"))
        self.assertFalse(cat.evaluate_document(valid, {"values": "nope"}, model="assets.asset"))
        self.assertTrue(cat.evaluate_document(valid, {"values": {"status": "x"}}, model="assets.asset"))


class ReviewRegressionTests(TestCase):
    def test_unhashable_match_value_returns_validation_error(self):
        from extras.models.event_catalog import validate_rule_conditions

        for match in ([], {}, 1, True):
            with self.subTest(match=match):
                document = {
                    "version": 1,
                    "match": match,
                    "predicates": [{"field": "status", "op": "eq", "value": "active"}],
                }
                errors = validate_rule_conditions(document, "procurement.contract")
                self.assertTrue(any("match must be 'all' or 'any'" in error for error in errors))

    def test_serializer_revalidates_conditions_when_only_model_changes(self):
        ct = ContentType.objects.get_for_model(Contract)
        rule = EventRule.all_objects.create(
            name="Model-change rule",
            model=ct,
            events=["update"],
            action_type=EventRule.ACTION_NOTIFICATION,
            conditions=_doc([{"field": "auto_renew", "op": "eq", "value": True}]),
        )
        serializer = EventRuleSerializer(
            instance=rule,
            data={"model": "assets.asset"},
            partial=True,
        )

        self.assertFalse(serializer.is_valid())
        self.assertIn("conditions", serializer.errors)
        self.assertIn("auto_renew", str(serializer.errors["conditions"]))

    def test_serializer_create_superuser_uses_global_scope_not_ambient_tenant(self):
        from core.managers import set_current_tenant
        from organization.models import Tenant

        active = Tenant.objects.create(name="Active Ambient", slug="active-ambient")
        other = Tenant.objects.create(name="Other Target", slug="other-target")
        admin = get_user_model().objects.create_superuser(
            username="serializer-superuser", password="pw", email="ss@example.test"
        )
        self.addCleanup(set_current_tenant, None)
        set_current_tenant(active)
        serializer = EventRuleSerializer(
            data={
                "name": "Global API rule",
                "model": "procurement.contract",
                "events": ["update"],
                "action_type": EventRule.ACTION_NOTIFICATION,
                "conditions": _doc([{"field": "tenant", "op": "eq", "value": other.slug}]),
                "action_config": {},
                "enabled": True,
            },
            context={"request": type("Request", (), {"user": admin})()},
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_form_superuser_global_scope_not_ambient_tenant(self):
        from core.managers import set_current_tenant
        from organization.models import Tenant

        active = Tenant.objects.create(name="Active Form Tenant", slug="active-form-tenant")
        other = Tenant.objects.create(name="Other Form Tenant", slug="other-form-tenant")
        admin = get_user_model().objects.create_superuser(
            username="form-global-superuser", password="pw", email="fg@example.test"
        )
        set_current_user(admin)
        self.addCleanup(set_current_user, None)
        self.addCleanup(set_current_tenant, None)
        set_current_tenant(active)
        form = EventRuleForm(
            data={
                "name": "Global form rule",
                "model": ContentType.objects.get_for_model(Contract).pk,
                "events": ["update"],
                "action_type": EventRule.ACTION_NOTIFICATION,
                "conditions": json.dumps(_doc([{"field": "tenant", "op": "eq", "value": other.slug}])),
                "action_config": "{}",
                "enabled": True,
                "tenant": "",
            }
        )

        form.is_valid()
        self.assertNotIn("conditions", form.errors)


class LegacyModelCleanTests(TestCase):
    def setUp(self):
        self.ct = ContentType.objects.get_for_model(Contract)
        self.legacy = {"field": "status", "op": "eq", "value": "active"}

    def _seed_legacy(self, conditions):
        rule = EventRule.all_objects.create(
            name="Legacy clean rule",
            model=self.ct,
            events=["update"],
            action_type=EventRule.ACTION_NOTIFICATION,
            conditions={},
        )
        EventRule.all_objects.filter(pk=rule.pk).update(conditions=conditions)
        rule.conditions = conditions
        return rule

    def test_new_legacy_rule_fails_model_validation(self):
        rule = EventRule(
            name="New legacy",
            model=self.ct,
            events=["update"],
            action_type=EventRule.ACTION_NOTIFICATION,
            conditions=self.legacy,
        )
        with self.assertRaises(ValidationError):
            rule.full_clean()

    def test_unchanged_persisted_legacy_rule_remains_valid_but_mutation_fails(self):
        rule = self._seed_legacy(self.legacy)
        rule.full_clean()

        rule.conditions = {**self.legacy, "value": "cancelled"}
        with self.assertRaises(ValidationError):
            rule.full_clean()

    def test_clearing_or_migrating_persisted_legacy_rule_is_valid(self):
        rule = self._seed_legacy(self.legacy)
        rule.conditions = {}
        rule.full_clean()

        rule.conditions = _doc([{"field": "status", "op": "eq", "value": "active"}])
        rule.full_clean()


class CheckinTransitionCaptureTests(TransactionTestCase):
    def test_checkin_event_captures_and_evaluates_is_active_transition(self):
        from assets.models import Asset, AssetAssignment, StatusLabel
        from assets.services import checkin_asset, checkout_asset
        from organization.models import AssetHolder

        root = get_user_model().objects.create_superuser(
            username="checkin-facts-root", password="pw", email="checkin@example.test"
        )
        deployable = StatusLabel.objects.create(name="Checkin Deployable", slug="checkin-deployable", type="deployable")
        StatusLabel.objects.create(name="Checkin Deployed", slug="checkin-deployed", type="deployed")
        asset = baker.make(Asset, status=deployable, tenant=None)
        holder = baker.make(AssetHolder, user=root, tenant=None)
        ct = ContentType.objects.get_for_model(AssetAssignment)
        conditions = _doc([{"field": "is_active", "op": "changed_from", "value": True}])
        EventRule.objects.create(
            name="Checkin transition rule",
            model=ct,
            events=["checkin"],
            action_type=EventRule.ACTION_NOTIFICATION,
            action_config={"subject": "CHECKIN-TRANSITION-FIRED", "body": "x"},
            conditions=conditions,
            enabled=True,
        )

        checkout_asset(asset=asset, holder=holder, user=root)
        with patch("extras.services.events._publish_hint"):
            checkin_asset(asset=asset, user=root)
            event = Event.objects.filter(model=ct, action="checkin").latest("pk")

        self.assertEqual(event.facts["values"]["is_active"], False)
        self.assertEqual(event.facts["changes"]["is_active"], {"from": True, "to": False})
        self.assertTrue(event_service._check_conditions(conditions, event))
        self.assertTrue(event_service.process_event(event.pk))
        self.assertTrue(Notification.objects.filter(subject="CHECKIN-TRANSITION-FIRED", user=root).exists())


class TransitionEventCompatibilityTests(TestCase):
    def setUp(self):
        self.ct = ContentType.objects.get_for_model(Contract)
        self.transition = _doc([{"field": "status", "op": "changed_from", "value": "active"}])

    def test_model_clean_requires_transition_capable_event(self):
        for events in (["create"], ["delete"], ["restore"], ["checkout"]):
            with self.subTest(events=events):
                rule = EventRule(
                    name="Transition event rule",
                    model=self.ct,
                    events=events,
                    action_type=EventRule.ACTION_NOTIFICATION,
                    conditions=self.transition,
                )
                with self.assertRaises(ValidationError):
                    rule.full_clean()

        rule = EventRule(
            name="Mixed transition event rule",
            model=self.ct,
            events=["create", "update"],
            action_type=EventRule.ACTION_NOTIFICATION,
            conditions=self.transition,
        )
        rule.full_clean()

    def test_form_rejects_transition_predicate_for_delete_only(self):
        data = {
            "name": "Delete transition rule",
            "model": self.ct.pk,
            "events": ["delete"],
            "action_type": EventRule.ACTION_NOTIFICATION,
            "conditions": json.dumps(self.transition),
            "action_config": "{}",
            "enabled": True,
        }
        form = EventRuleForm(data=data)

        self.assertFalse(form.is_valid())
        self.assertIn("transition operator", str(form.errors["conditions"]))

        data["events"] = ["update"]
        valid_form = EventRuleForm(data={**data, "name": "Update transition rule"})
        self.assertTrue(valid_form.is_valid(), valid_form.errors)

    def test_serializer_rejects_transition_predicate_when_events_patch_removes_transition(self):
        rule = EventRule.all_objects.create(
            name="Existing transition rule",
            model=self.ct,
            events=["update"],
            action_type=EventRule.ACTION_NOTIFICATION,
            conditions=self.transition,
        )
        serializer = EventRuleSerializer(instance=rule, data={"events": ["restore"]}, partial=True)

        self.assertFalse(serializer.is_valid())
        self.assertIn("transition operator", str(serializer.errors["conditions"]))

    def test_serializer_create_rejects_transition_predicate_for_checkout_only(self):
        serializer = EventRuleSerializer(
            data={
                "name": "Checkout transition rule",
                "model": "procurement.contract",
                "events": ["checkout"],
                "action_type": EventRule.ACTION_NOTIFICATION,
                "conditions": self.transition,
                "action_config": {},
                "enabled": True,
            }
        )

        self.assertFalse(serializer.is_valid())
        self.assertIn("transition operator", str(serializer.errors["conditions"]))

    def test_non_scalar_events_members_fail_validation_instead_of_raising_type_error(self):
        for events in ([{}], [["update"]], ["update", {}]):
            with self.subTest(events=events):
                errors = validate_rule_conditions(self.transition, "procurement.contract", events=events)
                if events == ["update", {}]:
                    self.assertEqual(errors, [])
                else:
                    self.assertTrue(errors)
                    self.assertIn("transition operator", errors[0])

        rule = EventRule(
            name="Malformed events rule",
            model=self.ct,
            events=[{}],
            action_type=EventRule.ACTION_NOTIFICATION,
            conditions=self.transition,
        )
        with self.assertRaises(ValidationError):
            rule.full_clean()

        serializer = EventRuleSerializer(
            data={
                "name": "Malformed events API rule",
                "model": "procurement.contract",
                "events": [{}],
                "action_type": EventRule.ACTION_NOTIFICATION,
                "conditions": self.transition,
                "action_config": {},
                "enabled": True,
            }
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("events", serializer.errors)

    def test_transition_check_tolerates_malformed_documents_and_missing_model(self):
        non_list = {"version": 1, "match": "all", "predicates": "nope"}
        self.assertTrue(validate_rule_conditions(non_list, "procurement.contract", events=["create"]))
        non_dict = {"version": 1, "match": "all", "predicates": ["not-object"]}
        self.assertTrue(validate_rule_conditions(non_dict, "procurement.contract", events=["create"]))
        self.assertEqual(validate_rule_conditions(self.transition, events=["update"]), [])
        self.assertTrue(validate_rule_conditions(self.transition, events=["checkin"]))

    def test_checkin_transition_capability_is_scoped_to_asset_assignment(self):
        from assets.models import AssetAssignment

        contract_errors = validate_rule_conditions(self.transition, "procurement.contract", events=["checkin"])
        self.assertTrue(contract_errors)
        self.assertIn("transition operator", contract_errors[0])

        contract_rule = EventRule(
            name="Contract checkin transition rule",
            model=self.ct,
            events=["checkin"],
            action_type=EventRule.ACTION_NOTIFICATION,
            conditions=self.transition,
        )
        with self.assertRaises(ValidationError):
            contract_rule.full_clean()

        assignment_ct = ContentType.objects.get_for_model(AssetAssignment)
        assignment_condition = _doc([{"field": "is_active", "op": "changed_from", "value": True}])
        self.assertEqual(
            validate_rule_conditions(assignment_condition, "assets.assetassignment", events=["checkin"]), []
        )
        assignment_rule = EventRule(
            name="Assignment checkin transition rule",
            model=assignment_ct,
            events=["checkin"],
            action_type=EventRule.ACTION_NOTIFICATION,
            conditions=assignment_condition,
        )
        assignment_rule.full_clean()

        contract_serializer = EventRuleSerializer(
            data={
                "name": "Contract checkin API rule",
                "model": "procurement.contract",
                "events": ["checkin"],
                "action_type": EventRule.ACTION_NOTIFICATION,
                "conditions": self.transition,
                "action_config": {},
                "enabled": True,
            }
        )
        self.assertFalse(contract_serializer.is_valid())
        self.assertIn("transition operator", str(contract_serializer.errors["conditions"]))

        assignment_serializer = EventRuleSerializer(
            data={
                "name": "Assignment checkin API rule",
                "model": "assets.assetassignment",
                "events": ["checkin"],
                "action_type": EventRule.ACTION_NOTIFICATION,
                "conditions": assignment_condition,
                "action_config": {},
                "enabled": True,
            }
        )
        self.assertTrue(assignment_serializer.is_valid(), assignment_serializer.errors)

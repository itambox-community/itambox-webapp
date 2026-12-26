"""Component specifications: validation, REST, detail view and GraphQL exposure."""

import json

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from rest_framework.exceptions import ValidationError as DRFValidationError

from assets.models import Category, Manufacturer
from core.tests.mixins import grant
from extras.models import (
    CustomField,
    CustomFieldChoice,
    CustomFieldChoiceSet,
    CustomFieldset,
    CustomFieldsetField,
)
from inventory.api.serializers import ComponentSerializer
from inventory.models import Component
from organization.models import Role, Tenant
from users.models import Token

User = get_user_model()


def _make_core_weight_field():
    """Ensure the core weight and form-factor vocabulary rows exist.

    ``assets.0005_core_vocabulary`` seeds these rows on a fresh database, but
    ``TransactionTestCase`` teardown flushes every table and never re-runs data
    migrations, so another test in the same worker can legitimately leave them
    missing. ``get_or_create`` keeps the helper idempotent in both states.
    """
    fieldset, _ = CustomFieldset.objects.get_or_create(
        namespace="itambox",
        slug="product-physical",
        defaults={
            "label": "Product and Physical",
            "management_kind": CustomFieldset.MANAGEMENT_CORE,
            "lifecycle": CustomFieldset.LIFECYCLE_ACTIVE,
        },
    )
    weight, _ = CustomField.objects.get_or_create(
        name="weight",
        defaults={
            "namespace": "itambox",
            "label": "Product weight",
            "field_type": CustomField.FIELD_TYPE_DECIMAL,
            "activation": CustomField.ACTIVATION_COMPOSED,
            "management_kind": CustomField.MANAGEMENT_CORE,
            "lifecycle": CustomField.LIFECYCLE_ACTIVE,
            "quantity_kind": "mass",
            "canonical_unit": "kg",
            "decimal_scale": 3,
        },
    )
    choice_set, _ = CustomFieldChoiceSet.objects.get_or_create(
        namespace="itambox",
        slug="form-factor",
        defaults={
            "label": "Form factor",
            "management_kind": CustomFieldChoiceSet.MANAGEMENT_CORE,
        },
    )
    CustomFieldChoice.objects.get_or_create(
        choice_set=choice_set,
        key="module",
        defaults={"label": "Module", "position": 1},
    )
    form_factor, _ = CustomField.objects.get_or_create(
        name="form_factor",
        defaults={
            "namespace": "itambox",
            "label": "Form factor",
            "field_type": CustomField.FIELD_TYPE_SINGLE_SELECT,
            "activation": CustomField.ACTIVATION_COMPOSED,
            "management_kind": CustomField.MANAGEMENT_CORE,
            "lifecycle": CustomField.LIFECYCLE_ACTIVE,
            "choice_set": choice_set,
            "max_values": 1,
        },
    )
    CustomFieldsetField.objects.get_or_create(fieldset=fieldset, custom_field=weight, defaults={"position": 10})
    CustomFieldsetField.objects.get_or_create(fieldset=fieldset, custom_field=form_factor, defaults={"position": 20})


class ComponentSpecsModelValidationTests(TestCase):
    def setUp(self):
        self.manufacturer = Manufacturer.objects.create(name="Specs Model Mfr", slug="specs-model-mfr")
        self.category = Category.objects.create(
            name="Specs Model Cat", slug="specs-model-cat", applies_to={"component": True}
        )

    def _component(self, specs):
        return Component(
            name="Specs Model Component",
            slug="specs-model-component",
            manufacturer=self.manufacturer,
            category=self.category,
            specs=specs,
        )

    def _assert_invalid(self, specs, message):
        with self.assertRaises(ValidationError) as caught:
            self._component(specs).clean()
        self.assertIn(message, caught.exception.messages)

    def test_valid_shapes_pass_and_none_normalizes_to_empty_object(self):
        valid = {
            "capacity_gb": 32,
            "type": "DDR5",
            "enabled": True,
            "ratio": 1.5,
            "label": None,
            "ports": ["hdmi", 2],
            "memory": {"speed": 4800, "size_gb": 32},
            "x" * 128: "length-boundary",
        }
        component = self._component(valid)
        component.clean()
        self.assertEqual(component.specs, valid)

        none_component = self._component(None)
        none_component.clean()
        self.assertEqual(none_component.specs, {})

        boundary = {f"key_{index}": index for index in range(200)}
        self._component(boundary).clean()

    def test_rejects_non_object_roots(self):
        for value in (["a"], "scalar", 5, True):
            with self.subTest(value=value):
                self._assert_invalid(value, "Specifications must be a JSON object.")

    def test_rejects_invalid_keys_and_too_many_keys(self):
        self._assert_invalid({1: "value"}, "Specification keys must be strings.")
        self._assert_invalid({"   ": "value"}, "Specification keys must not be empty.")
        self._assert_invalid({"k" * 129: "value"}, "Specification keys may be at most 128 characters long.")
        self._assert_invalid(
            {f"key_{index}": index for index in range(201)}, "Specifications may contain at most 200 keys."
        )
        self._assert_invalid({"outer": {"": 1}}, "Specification keys must not be empty.")

    def test_rejects_excessive_nesting(self):
        message = "Specifications may be nested at most 2 levels deep."
        self._assert_invalid({"a": {"b": {"c": 1}}}, message)
        self._assert_invalid({"a": [[1]]}, message)
        self._assert_invalid({"a": {"b": [1]}}, message)

    def test_rejects_non_finite_and_non_json_values(self):
        message = "Specification values must be finite JSON values."
        self._assert_invalid({"metric": float("nan")}, message)
        self._assert_invalid({"metric": float("inf")}, message)
        self._assert_invalid({"nested": {"metric": float("-inf")}}, message)
        self._assert_invalid({"nested": {"metric": ("a", "b")}}, message)

    def test_rejects_unbounded_nested_keys_list_items_and_strings(self):
        boundary = {f"root_{index}": index for index in range(197)} | {"nested": {"a": 1, "b": 2}}
        self._component(boundary).clean()
        over_keys = {f"root_{index}": index for index in range(198)} | {"nested": {"a": 1, "b": 2}}
        self._assert_invalid(over_keys, "Specifications may contain at most 200 keys.")
        self._component({"items": list(range(200))}).clean()
        self._assert_invalid({"items": list(range(201))}, "Specification lists may contain at most 200 items.")
        self._component({"note": "x" * 4096}).clean()
        self._assert_invalid({"note": "x" * 4097}, "Specification text values may be at most 4096 characters long.")

    def test_save_enforces_validation_and_normalizes_none(self):
        with self.assertRaises(ValidationError):
            Component.objects.create(
                name="Invalid Save",
                slug="invalid-save",
                manufacturer=self.manufacturer,
                category=self.category,
                specs=["not", "an", "object"],
            )
        saved = Component.objects.create(
            name="None Save",
            slug="none-save",
            manufacturer=self.manufacturer,
            category=self.category,
            specs=None,
        )
        saved.refresh_from_db()
        self.assertEqual(saved.specs, {})

    def test_legacy_invalid_specs_stay_editable_until_specs_change(self):
        component = Component.objects.create(
            name="Legacy Specs",
            slug="legacy-specs",
            manufacturer=self.manufacturer,
            category=self.category,
            specs={},
        )
        legacy = {"power": {"limits": {"max_w": 285}}}
        Component.objects.filter(pk=component.pk).update(specs=legacy)
        component.refresh_from_db()

        component.clean()
        self.assertEqual(component.specs, legacy)
        component.name = "Edited Legacy"
        component.save()
        component.refresh_from_db()
        self.assertEqual(component.name, "Edited Legacy")
        self.assertEqual(component.specs, legacy)

        component.specs = {"power": {"limits": {"max_w": 286}}}
        with self.assertRaises(ValidationError):
            component.save()


class ComponentSpecsRestApiTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Specs Api Tenant", slug="specs-api-tenant")
        self.user = User.objects.create_user(username="specs_api_user", password="pw")
        role = Role.objects.create(
            tenant=self.tenant,
            name="Specs Api Role",
            permissions=[
                "inventory.view_component",
                "inventory.add_component",
                "inventory.change_component",
            ],
        )
        grant(self.user, self.tenant, role)
        self.client.force_login(self.user)
        session = self.client.session
        session["active_tenant_id"] = self.tenant.pk
        session.save()
        self.manufacturer = Manufacturer.objects.create(name="Specs Api Mfr", slug="specs-api-mfr")
        self.category = Category.objects.create(
            name="Specs Api Cat", slug="specs-api-cat", applies_to={"component": True}
        )
        self.list_url = reverse("api:inventory_api:component-list")

    def _payload(self, specs, name="API Component", slug="api-component"):
        return {
            "name": name,
            "slug": slug,
            "manufacturer_id": self.manufacturer.pk,
            "category_id": self.category.pk,
            "tenant_id": self.tenant.pk,
            "specs": specs,
        }

    def test_post_and_patch_accept_valid_specs_and_round_trip(self):
        specs = {"capacity_gb": 32, "type": "DDR5", "memory": {"speed": 4800, "size_gb": 32}}
        response = self.client.post(self.list_url, self._payload(specs), content_type="application/json")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["specs"], specs)
        etag = response["ETag"]
        component = Component.objects.get(pk=response.json()["id"])
        self.assertEqual(component.specs, specs)

        patch_url = reverse("api:inventory_api:component-detail", args=[component.pk])
        updated = {"cuda_cores": 16384, "memory": {"speed": 5600}}
        response = self.client.patch(
            patch_url, json.dumps({"specs": updated}), content_type="application/json", HTTP_IF_MATCH=etag
        )
        self.assertEqual(response.status_code, 200, response.content)
        component.refresh_from_db()
        self.assertEqual(component.specs, updated)

    def test_post_null_specs_is_normalized_to_empty_object(self):
        payload = self._payload([], name="Null Specs", slug="null-specs")
        payload["specs"] = None
        response = self.client.post(self.list_url, json.dumps(payload), content_type="application/json")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["specs"], {})
        self.assertEqual(Component.objects.get(pk=response.json()["id"]).specs, {})

    def test_post_rejects_invalid_specs_with_field_errors(self):
        cases = (
            (["not", "object"], "Specifications must be a JSON object."),
            ("scalar", "Specifications must be a JSON object."),
            ({"a": {"b": {"c": 1}}}, "Specifications may be nested at most 2 levels deep."),
            ({"a": [[1]]}, "Specifications may be nested at most 2 levels deep."),
            ({f"key_{index}": index for index in range(201)}, "Specifications may contain at most 200 keys."),
            ({"k" * 129: "value"}, "Specification keys may be at most 128 characters long."),
            ({"": "value"}, "Specification keys must not be empty."),
            ({"items": list(range(201))}, "Specification lists may contain at most 200 items."),
            ({"note": "x" * 4097}, "Specification text values may be at most 4096 characters long."),
        )
        for index, (specs, message) in enumerate(cases):
            with self.subTest(message=message):
                payload = self._payload(specs, name=f"Bad {index}", slug=f"bad-{index}")
                response = self.client.post(self.list_url, json.dumps(payload), content_type="application/json")
                self.assertEqual(response.status_code, 400, response.content)
                body = response.json()
                self.assertIn("specs", body)
                self.assertIn(message, body["specs"][0])

    def test_post_rejects_non_finite_specs_value(self):
        payload = self._payload({"metric": float("nan")}, name="NaN", slug="nan-specs")
        raw = json.dumps(payload, allow_nan=True)
        response = self.client.post(self.list_url, raw, content_type="application/json")
        self.assertEqual(response.status_code, 400, response.content)

    def test_serializer_rejects_non_finite_values_with_field_message(self):
        serializer = ComponentSerializer()
        for value in ({"metric": float("nan")}, {"metric": float("inf")}, {"nested": {"metric": float("-inf")}}):
            with self.subTest(value=value), self.assertRaises(DRFValidationError) as caught:
                serializer.validate_specs(value)
            self.assertIn("finite JSON values", str(caught.exception.detail))

    def test_existing_valid_specs_payloads_remain_accepted(self):
        for specs in ({}, {"capacity_gb": 32, "type": "DDR5"}, {"form_factor": "module"}):
            with self.subTest(specs=specs):
                slug = f"valid-{abs(hash(json.dumps(specs, sort_keys=True))) % 100000}"
                payload = self._payload(specs, name=f"Valid {slug}", slug=slug)
                response = self.client.post(self.list_url, json.dumps(payload), content_type="application/json")
                self.assertEqual(response.status_code, 201, response.content)
                self.assertEqual(response.json()["specs"], specs)

    def test_patch_other_field_on_legacy_invalid_specs_preserves_specs(self):
        response = self.client.post(
            self.list_url,
            self._payload({"ok": 1}, name="Legacy API", slug="legacy-api"),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        etag = response["ETag"]
        component = Component.objects.get(pk=response.json()["id"])
        legacy = {"power": {"limits": {"max_w": 285}}}
        Component.objects.filter(pk=component.pk).update(specs=legacy)

        patch_url = reverse("api:inventory_api:component-detail", args=[component.pk])
        response = self.client.patch(
            patch_url,
            json.dumps({"name": "Renamed Legacy"}),
            content_type="application/json",
            HTTP_IF_MATCH=etag,
        )
        self.assertEqual(response.status_code, 200, response.content)
        component.refresh_from_db()
        self.assertEqual(component.name, "Renamed Legacy")
        self.assertEqual(component.specs, legacy)


class ComponentDetailSpecsViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="specs_view_admin", password="pw", is_staff=True, is_superuser=True
        )
        self.client.login(username="specs_view_admin", password="pw")
        self.manufacturer = Manufacturer.objects.create(name="Specs View Mfr", slug="specs-view-mfr")
        self.category = Category.objects.create(
            name="Specs View Cat", slug="specs-view-cat", applies_to={"component": True}
        )

    def _component(self, specs, slug="specs-view-component"):
        return Component.objects.create(
            name=f"Component {slug}",
            slug=slug,
            manufacturer=self.manufacturer,
            category=self.category,
            specs=specs,
        )

    def _detail_url(self, component):
        return reverse("inventory:component_detail", kwargs={"pk": component.pk})

    def test_detail_renders_core_vocabulary_free_form_and_nested_specs(self):
        _make_core_weight_field()
        component = self._component(
            {
                "weight": "0.882",
                "form_factor": "module",
                "cuda_cores": 16384,
                "nested": {"speed": "4800"},
            }
        )
        response = self.client.get(self._detail_url(component))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Component Details")
        self.assertContains(response, "Technical Specifications")
        self.assertContains(response, "Product weight")
        self.assertContains(response, "0.882")
        self.assertContains(response, "Module")
        self.assertContains(response, "CUDA Cores")
        self.assertContains(response, 'title="cuda_cores"')
        self.assertContains(response, "Nested")
        self.assertContains(response, "Speed")
        self.assertNotContains(response, "Unknown field")
        self.assertNotContains(response, "Further stored values")
        self.assertNotContains(response, "Not in current specification")
        self.assertEqual(response.context["spec_panel"].count, 4)
        content = response.content.decode()
        self.assertEqual(content.count("Technical Specifications"), 1)
        self.assertContains(response, 'class="mdi mdi-chip me-2 text-primary"')
        self.assertContains(response, '<span class="badge bg-blue-lt ms-2">4</span>')
        specs_panels = [
            panel for row in response.context["layout"] for column in row for panel in column if panel.name == "specs"
        ]
        self.assertEqual(len(specs_panels), 1)
        self.assertEqual(specs_panels[0].badge, "4")
        self.assertEqual(specs_panels[0].icon, "mdi-chip")

    def test_empty_specs_hide_panel(self):
        component = self._component({}, slug="empty-specs-component")
        response = self.client.get(self._detail_url(component))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Component Details")
        self.assertNotContains(response, "Technical Specifications")
        self.assertFalse(response.context["spec_panel"])
        self.assertFalse(
            [panel for row in response.context["layout"] for column in row for panel in column if panel.name == "specs"]
        )

    def test_more_than_sixteen_entries_render_collapse_controls(self):
        specs = {f"attr_{index:02d}": index for index in range(20)}
        component = self._component(specs, slug="many-specs-component")
        response = self.client.get(self._detail_url(component))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Technical Specifications")
        self.assertContains(response, 'id="component-specs-more"')
        self.assertContains(response, "Show all 20 specifications")
        self.assertContains(response, "Show fewer")
        self.assertContains(response, 'aria-controls="component-specs-more"')
        panel = response.context["spec_panel"]
        self.assertEqual(len(panel.visible_groups[0].entries), 16)
        self.assertEqual(len(panel.collapsed_groups[0].entries), 4)

    def test_detail_escapes_specs_markup(self):
        component = self._component({"evil": "<script>alert(1)</script>"}, slug="evil-specs-component")
        response = self.client.get(self._detail_url(component))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "<script>alert(1)</script>")
        self.assertContains(response, "&lt;script&gt;alert(1)&lt;/script&gt;")

    def test_editing_component_preserves_stored_specs(self):
        specs = {"capacity_gb": 32, "type": "DDR5", "nested": {"speed": 4800}}
        component = self._component(specs, slug="edit-preserves-specs")
        response = self.client.post(
            reverse("inventory:component_update", kwargs={"pk": component.pk}),
            {
                "manufacturer": self.manufacturer.pk,
                "name": "Edited Component",
                "slug": "edit-preserves-specs",
                "category": self.category.pk,
                "min_qty": 0,
                "tags": [],
            },
        )
        self.assertEqual(
            response.status_code, 302, getattr(response, "context", None) and response.context["form"].errors
        )
        component.refresh_from_db()
        self.assertEqual(component.name, "Edited Component")
        self.assertEqual(component.specs, specs)

    def test_editing_legacy_invalid_specs_preserves_specs(self):
        component = self._component({"placeholder": 1}, slug="legacy-edit-preserves-specs")
        legacy = {"power": {"limits": {"max_w": 285}}}
        Component.objects.filter(pk=component.pk).update(specs=legacy)
        response = self.client.post(
            reverse("inventory:component_update", kwargs={"pk": component.pk}),
            {
                "manufacturer": self.manufacturer.pk,
                "name": "Edited Legacy Component",
                "slug": "legacy-edit-preserves-specs",
                "category": self.category.pk,
                "min_qty": 0,
                "tags": [],
            },
        )
        self.assertEqual(
            response.status_code, 302, getattr(response, "context", None) and response.context["form"].errors
        )
        component.refresh_from_db()
        self.assertEqual(component.name, "Edited Legacy Component")
        self.assertEqual(component.specs, legacy)


class ComponentSpecsGraphQLTests(TestCase):
    def setUp(self):
        self.tenant_a = Tenant.objects.create(name="Specs GQL A", slug="specs-gql-a")
        self.tenant_b = Tenant.objects.create(name="Specs GQL B", slug="specs-gql-b")
        self.tokens = {}
        for key, tenant in (("a", self.tenant_a), ("b", self.tenant_b)):
            user = User.objects.create_user(
                username=f"specs_gql_{key}", email=f"specs_gql_{key}@example.com", password="x"
            )
            role = Role.objects.create(
                tenant=tenant, name=f"Specs GQL Role {key}", permissions=["inventory.view_component"]
            )
            grant(user, tenant, role)
            self.tokens[key] = Token.objects.create(user=user, tenant=tenant)
        self.manufacturer = Manufacturer.objects.create(name="Specs GQL Mfr", slug="specs-gql-mfr")
        self.component_a = Component.objects.create(
            name="Specs GQL A Component",
            slug="specs-gql-a-component",
            manufacturer=self.manufacturer,
            tenant=self.tenant_a,
            specs={"cuda_cores": 1024, "nested": {"speed": 4800}},
        )
        self.component_a_empty = Component.objects.create(
            name="Specs GQL A Empty",
            slug="specs-gql-a-empty",
            manufacturer=self.manufacturer,
            tenant=self.tenant_a,
            specs={},
        )
        self.component_b = Component.objects.create(
            name="Specs GQL B Component",
            slug="specs-gql-b-component",
            manufacturer=self.manufacturer,
            tenant=self.tenant_b,
            specs={"cuda_cores": 2048},
        )
        self.url = reverse("graphql")

    def _post(self, key, query):
        return self.client.post(
            self.url,
            data=json.dumps({"query": query}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Token {self.tokens[key].key}",
        )

    def test_list_root_exposes_specs_and_is_tenant_scoped(self):
        response = self._post("a", "{ components { name specs } }")
        payload = response.json()
        self.assertNotIn("errors", payload, payload)
        rows = {row["name"]: row["specs"] for row in payload["data"]["components"]}
        self.assertEqual(
            rows,
            {
                "Specs GQL A Component": {"cuda_cores": 1024, "nested": {"speed": 4800}},
                "Specs GQL A Empty": {},
            },
        )
        self.assertNotIn("Specs GQL B Component", rows)

        response = self._post("b", "{ components { name specs } }")
        payload = response.json()
        self.assertNotIn("errors", payload, payload)
        self.assertEqual(
            {row["name"]: row["specs"] for row in payload["data"]["components"]},
            {"Specs GQL B Component": {"cuda_cores": 2048}},
        )

    def test_single_root_exposes_specs_and_hides_foreign_component(self):
        query = '{ mine: component(id: "%s") { name specs } foreign: component(id: "%s") { name specs } }' % (
            self.component_a.pk,
            self.component_b.pk,
        )
        payload = self._post("a", query).json()
        self.assertNotIn("errors", payload, payload)
        self.assertEqual(payload["data"]["mine"]["specs"], {"cuda_cores": 1024, "nested": {"speed": 4800}})
        self.assertIsNone(payload["data"]["foreign"])

    def test_specs_requires_view_component_permission(self):
        user = User.objects.create_user(username="specs_gql_denied", email="specs_gql_denied@example.com", password="x")
        role = Role.objects.create(tenant=self.tenant_a, name="No Component View", permissions=["assets.view_asset"])
        grant(user, self.tenant_a, role)
        token = Token.objects.create(user=user, tenant=self.tenant_a)
        response = self.client.post(
            self.url,
            data=json.dumps({"query": "{ components { name specs } }"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Token {token.key}",
        )
        payload = response.json()
        self.assertTrue(payload.get("errors"), payload)
        self.assertFalse((payload.get("data") or {}).get("components"), payload)

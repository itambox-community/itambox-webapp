"""Regression tests for ITAMBoxAutoSchema OpenAPI customizations."""

from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.test import SimpleTestCase
from rest_framework.permissions import AllowAny, IsAuthenticated

from itambox.api.openapi import ITAMBoxAutoSchema


class ITAMBoxAutoSchemaTests(SimpleTestCase):
    def test_schema_class_is_wired_into_settings(self):
        self.assertEqual(settings.REST_FRAMEWORK["DEFAULT_SCHEMA_CLASS"], "itambox.api.openapi.ITAMBoxAutoSchema")

    def test_get_operation_id_appends_bulk_suffix_for_collection_mutations(self):
        schema = ITAMBoxAutoSchema()
        schema.path = "/api/assets/assets/"
        schema.method = "PATCH"
        with patch("drf_spectacular.openapi.AutoSchema.get_operation_id", return_value="assets_assets_partial_update"):
            self.assertEqual(schema.get_operation_id(), "assets_assets_partial_update_bulk")

    def test_get_operation_id_keeps_item_and_already_bulk_ids_unchanged(self):
        schema = ITAMBoxAutoSchema()
        schema.path = "/api/assets/assets/{id}/"
        schema.method = "PATCH"
        with patch("drf_spectacular.openapi.AutoSchema.get_operation_id", return_value="assets_assets_partial_update"):
            self.assertEqual(schema.get_operation_id(), "assets_assets_partial_update")

        schema.path = "/api/assets/assets/"
        schema.method = "DELETE"
        with patch("drf_spectacular.openapi.AutoSchema.get_operation_id", return_value="assets_assets_destroy_bulk"):
            self.assertEqual(schema.get_operation_id(), "assets_assets_destroy_bulk")

    def test_get_operation_adds_error_responses_without_maturity_extension(self):
        schema = ITAMBoxAutoSchema()
        schema.path = "/api/assets/assets/{id}/"
        schema.method = "PATCH"
        schema._view = SimpleNamespace(permission_classes=(IsAuthenticated,))

        fake_component = SimpleNamespace(ref={"$ref": "#/components/schemas/APIError"})
        with (
            patch("drf_spectacular.openapi.AutoSchema.get_operation", return_value={"operationId": "op"}),
            patch.object(schema, "resolve_serializer", return_value=fake_component),
        ):
            operation = schema.get_operation("/api/assets/assets/{id}/", "", "", "PATCH", None)

        self.assertNotIn("x-itambox-maturity", operation)
        self.assertEqual(
            set(operation["responses"]),
            {"400", "401", "403", "404", "409", "412", "428"},
        )

    def test_get_operation_handles_none_and_scim_and_allow_any(self):
        schema = ITAMBoxAutoSchema()
        with patch("drf_spectacular.openapi.AutoSchema.get_operation", return_value=None):
            self.assertIsNone(schema.get_operation("/api/status/", "", "", "GET", None))

        schema.path = "/api/scim/v2/Users/"
        schema.method = "POST"
        schema._view = SimpleNamespace(permission_classes=(AllowAny, object()))
        fake_component = SimpleNamespace(ref={"$ref": "#/components/schemas/APIError"})
        with patch.object(schema, "resolve_serializer", return_value=fake_component):
            operation = schema.add_error_responses({"operationId": "scim_create"})
        self.assertEqual(set(operation["responses"]), {"400", "409"})

        schema.path = "/api/assets/assets/"
        schema.method = "DELETE"
        with patch.object(schema, "resolve_serializer", return_value=None):
            untouched = schema.add_error_responses({"operationId": "delete_no_component"})
        self.assertNotIn("responses", untouched)

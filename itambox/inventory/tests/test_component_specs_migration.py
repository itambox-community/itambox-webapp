"""Migration 0003 normalizes legacy non-object Component.specs values only."""

from importlib import import_module
from types import SimpleNamespace

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


@pytest.mark.serial_only
class ComponentSpecsNormalizationMigrationTests(TransactionTestCase):
    migrate_from = ("inventory", "0002_cross_app_relations")
    migrate_to = ("inventory", "0003_normalize_component_specs")

    def setUp(self):
        super().setUp()
        self.apps = self._migrate_to_node(self.migrate_from)

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def _migrate_to_node(self, inventory_node):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        targets = [
            (app_label, name) for app_label, name in executor.loader.graph.leaf_nodes() if app_label != "inventory"
        ]
        targets.append(inventory_node)
        executor.migrate(targets)
        return executor.loader.project_state(targets).apps

    def _create_rows(self):
        Manufacturer = self.apps.get_model("assets", "Manufacturer")
        Component = self.apps.get_model("inventory", "Component")
        manufacturer = Manufacturer.objects.create(name="Migration Specs Mfr", slug="migration-specs-mfr")
        rows = {
            "valid": Component.objects.create(
                name="Valid Specs",
                slug="valid-specs",
                manufacturer=manufacturer,
                specs={"capacity_gb": 32, "nested": {"x": 1}},
            ),
            "list": Component.objects.create(
                name="List Specs", slug="list-specs", manufacturer=manufacturer, specs=[1, 2]
            ),
            "scalar": Component.objects.create(
                name="Scalar Specs", slug="scalar-specs", manufacturer=manufacturer, specs="raw"
            ),
            "number": Component.objects.create(
                name="Number Specs", slug="number-specs", manufacturer=manufacturer, specs=7
            ),
            "empty": Component.objects.create(
                name="Empty Specs", slug="empty-specs", manufacturer=manufacturer, specs={}
            ),
        }
        return rows

    def test_normalizes_non_object_values_preserves_valid_objects_and_is_idempotent(self):
        rows = self._create_rows()
        new_apps = self._migrate_to_node(self.migrate_to)
        Component = new_apps.get_model("inventory", "Component")
        expected = {"capacity_gb": 32, "nested": {"x": 1}}
        self.assertEqual(Component.objects.get(pk=rows["valid"].pk).specs, expected)
        self.assertEqual(Component.objects.get(pk=rows["empty"].pk).specs, {})
        for key in ("list", "scalar", "number"):
            self.assertEqual(Component.objects.get(pk=rows[key].pk).specs, {}, key)

        # A second forward pass leaves every row byte-for-byte equivalent.
        migration = import_module("inventory.migrations.0003_normalize_component_specs")
        migration.normalize_component_specs(new_apps, SimpleNamespace(connection=connection))
        self.assertEqual(Component.objects.get(pk=rows["valid"].pk).specs, expected)
        for key in ("list", "scalar", "number", "empty"):
            self.assertEqual(Component.objects.get(pk=rows[key].pk).specs, {}, key)

        # Reverse is a documented no-op: the discarded non-object values stay normalized.
        reverted_apps = self._migrate_to_node(self.migrate_from)
        RevertedComponent = reverted_apps.get_model("inventory", "Component")
        self.assertEqual(RevertedComponent.objects.get(pk=rows["valid"].pk).specs, expected)
        for key in ("list", "scalar", "number"):
            self.assertEqual(RevertedComponent.objects.get(pk=rows[key].pk).specs, {}, key)

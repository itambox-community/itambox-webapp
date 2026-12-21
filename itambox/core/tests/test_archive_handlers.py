"""Shared aggregate-archive plumbing and its behaviour-table system check (#619)."""

import uuid
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings

from core import archive_handlers
from core.archive_handlers import (
    ArchiveBehaviour,
    ArchiveBlocked,
    ArchiveOperation,
    ArchiveRelation,
    ArchiveResult,
    archive_coverage_problems,
    archive_table,
    archive_table_problems,
    reverse_relation_keys,
)
from core.checks import check_archive_behaviour_tables, check_archive_coverage
from organization.models import AssetHolder

LABEL = AssetHolder._meta.label_lower


class ArchiveTableCheckTests(TestCase):
    def test_registered_holder_table_matches_model_graph(self):
        self.assertEqual(archive_table_problems(), [])
        self.assertEqual(check_archive_behaviour_tables(None), [])
        declared = {row.relation for row in archive_table(LABEL)}
        self.assertEqual(declared, reverse_relation_keys(AssetHolder))

    def test_undeclared_relation_is_an_error(self):
        table = tuple(row for row in archive_table(LABEL) if row.relation != "subscriptions")
        with patch.dict(archive_handlers._ARCHIVE_TABLES, {LABEL: table}):
            errors = check_archive_behaviour_tables(None)
        self.assertEqual([e.id for e in errors], ["core.E003"])
        self.assertIn("relation 'subscriptions' has no archive behaviour", errors[0].msg)

    def test_stale_and_duplicate_rows_are_errors(self):
        table = archive_table(LABEL) + (
            ArchiveRelation("subscriptions", ArchiveBehaviour.DETACH),
            ArchiveRelation("gone.model.field", ArchiveBehaviour.KEEP),
        )
        with patch.dict(archive_handlers._ARCHIVE_TABLES, {LABEL: table}):
            problems = archive_table_problems()
        self.assertEqual(len(problems), 2)
        self.assertTrue(any("declared twice" in p for p in problems))
        self.assertTrue(any("does not exist" in p for p in problems))

    def test_plugin_owned_reverse_relation_is_excluded_from_archive_table_check(self):
        plugin_rel = SimpleNamespace(
            related_model=SimpleNamespace(
                _meta=SimpleNamespace(
                    app_label="example_plugin",
                    label_lower="example_plugin.referenceentry",
                )
            ),
            field=SimpleNamespace(name="tenant"),
        )
        fake_meta = SimpleNamespace(
            related_objects=(*AssetHolder._meta.related_objects, plugin_rel),
            private_fields=AssetHolder._meta.private_fields,
        )
        fake_model = SimpleNamespace(_meta=fake_meta)

        with override_settings(PLUGINS_ACTIVE=["example_plugin"]):
            self.assertNotIn("example_plugin.referenceentry.tenant", reverse_relation_keys(fake_model))
            self.assertIn(
                "example_plugin.referenceentry.tenant", reverse_relation_keys(fake_model, include_plugins=True)
            )

        # Without the app listed in PLUGINS_ACTIVE, an undeclared relation still fails core.E003.
        with override_settings(PLUGINS_ACTIVE=[]):
            self.assertIn("example_plugin.referenceentry.tenant", reverse_relation_keys(fake_model))

    def test_plugin_app_labels_includes_registered_app_config_label(self):
        fake_app_config = SimpleNamespace(label="custom_plugin_label")
        with (
            override_settings(PLUGINS_ACTIVE=["example_plugin", "missing_plugin"]),
            patch.object(
                archive_handlers.apps,
                "get_app_config",
                side_effect=lambda name: (
                    fake_app_config if name == "example_plugin" else (_ for _ in ()).throw(LookupError(name))
                ),
            ),
        ):
            self.assertEqual(
                archive_handlers._plugin_app_labels(),
                {"example_plugin", "custom_plugin_label", "missing_plugin"},
            )


class ArchiveCoverageCheckTests(TestCase):
    """Every soft-deletable model with children is a registered root or a declared leaf (#619)."""

    def test_tree_has_no_uncovered_soft_deletable_parent(self):
        self.assertEqual(archive_coverage_problems(), [])
        self.assertEqual(check_archive_coverage(None), [])

    def test_undeclared_leaf_is_an_error(self):
        leaves = archive_handlers.ARCHIVE_LEAVES - {"assets.assetrole"}
        with patch.object(archive_handlers, "ARCHIVE_LEAVES", leaves):
            errors = check_archive_coverage(None)
        self.assertEqual([e.id for e in errors], ["core.E004"])
        self.assertIn("assets.AssetRole", errors[0].msg)

    def test_leaf_that_is_also_a_root_is_an_error(self):
        leaves = archive_handlers.ARCHIVE_LEAVES | {LABEL}
        with patch.object(archive_handlers, "ARCHIVE_LEAVES", leaves):
            problems = archive_coverage_problems()
        self.assertEqual(problems, [f"{LABEL}: is declared a leaf and a registered archive root."])

    def test_plugin_owned_soft_deletable_model_is_excluded_from_archive_coverage_check(self):
        from core.mixins import SoftDeleteMixin

        class FakePluginModel(SoftDeleteMixin):
            _meta = SimpleNamespace(
                app_label="example_plugin",
                label="example_plugin.FakePluginModel",
                label_lower="example_plugin.fakepluginmodel",
            )

        with (
            override_settings(PLUGINS_ACTIVE=["example_plugin"]),
            patch.object(archive_handlers.apps, "get_models", return_value=[FakePluginModel]),
        ):
            self.assertEqual(archive_coverage_problems(), [])


class ArchivePrimitiveTests(SimpleTestCase):
    def test_result_defaults_describe_a_noop(self):
        self.assertEqual(ArchiveResult(), ArchiveResult(0, 0, 0, None))

    def test_blocked_keeps_blockers_and_user_message(self):
        blocked = ArchiveBlocked("Nope", blockers=["x"])
        self.assertEqual(blocked.blockers, ("x",))
        self.assertEqual(blocked.user_message, "Nope")

    def test_operation_carries_root_identity_and_unique_id(self):
        holder = AssetHolder(pk=7)
        first, second = ArchiveOperation.begin(holder), ArchiveOperation.begin(holder)
        self.assertIsInstance(first.id, uuid.UUID)
        self.assertNotEqual(first.id, second.id)
        self.assertEqual(first.detach_message(), "Detached from organization.AssetHolder 7")

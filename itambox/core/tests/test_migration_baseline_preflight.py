"""Contracts for the read-only migration schema-generation preflight."""

from __future__ import annotations

import copy
import io
import json
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, InterfaceError, connection
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder
from django.test import SimpleTestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext

from core.management.commands.migration_baseline_preflight import _application_tables_present
from core.migration_preflight import (
    application_tables_present,
    classify_applied_migrations,
    format_table,
    load_manifest,
    recorder_unavailable_result,
)

PUBLISHED_GENERATIONS = ("1.0.0", "1.0.1", "1.0.2", "1.2.0")
CURRENT_GENERATION = "1.4.0"
# Rows that `v1.0.0-beta.4` lacks compared with the final beta.5 recorder state.
AFTER_BETA4_IDS = (
    "assets.0127_core_vocabulary_german_translations",
    "core.0101_plugin_diagnostics_permission",
    "extras.0130_definition_translations",
)
EXPECTED_PENDING_COUNTS = {"1.0.0": 13, "1.0.1": 11, "1.0.2": 9, "1.2.0": 7}


def _state(manifest, generation):
    return next(item for item in manifest["known_release_states"] if item["generation"] == generation)


def _recorded(manifest, generation):
    return set(manifest["replaced_ids"]) | set(_state(manifest, generation)["migration_ids"])


def _current(manifest):
    return set(manifest["replaced_ids"]) | set(manifest["known_release_states"][-1]["migration_ids"])


def _pairs(ids):
    return {(item.split(".", 1)[0], item.split(".", 1)[1]): None for item in ids}


def _mutated_manifest(mutate):
    manifest = copy.deepcopy(load_manifest())
    mutate(manifest)
    return manifest


class MigrationBaselineClassifierTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.manifest = load_manifest()

    def classify(self, applied, *, mode="upgrade", manifest=None, application_tables_present=False):
        return classify_applied_migrations(
            set(applied),
            self.manifest if manifest is None else manifest,
            mode,
            application_tables_present=application_tables_present,
        )

    def test_current_state_exits_zero_in_both_modes(self):
        result = self.classify(_current(self.manifest))
        self.assertEqual(result.state, "current")
        self.assertEqual(result.reason_code, "CURRENT")
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.recognized_origin, None)
        self.assertEqual(result.pending_ids, ())
        self.assertEqual(result.counts["first_party_observed"], len(_current(self.manifest)))

        postflight = self.classify(_current(self.manifest), mode="postflight")
        self.assertEqual(postflight.state, "current")
        self.assertEqual(postflight.exit_code, 0)

    def test_every_published_generation_is_upgrade_ready_only_in_upgrade_mode(self):
        for generation in PUBLISHED_GENERATIONS:
            with self.subTest(generation=generation):
                applied = _recorded(self.manifest, generation)
                result = self.classify(applied)
                self.assertEqual(result.state, "upgrade-ready")
                self.assertEqual(result.reason_code, "UPGRADE_READY")
                self.assertEqual(result.exit_code, 0)
                self.assertEqual(result.recognized_origin, generation)
                self.assertEqual(
                    result.pending_ids,
                    tuple(sorted(_current(self.manifest) - applied)),
                )
                self.assertEqual(len(result.pending_ids), EXPECTED_PENDING_COUNTS[generation])
                self.assertIn(generation, result.remediation)

                postflight = self.classify(applied, mode="postflight")
                self.assertEqual(postflight.state, "upgrade-ready")
                self.assertEqual(postflight.exit_code, 1)
                self.assertEqual(postflight.recognized_origin, generation)
                self.assertTrue(postflight.pending_ids)

    def test_fresh_database_is_allowed_only_in_upgrade_mode(self):
        result = self.classify(set())
        self.assertEqual(result.state, "fresh-database")
        self.assertEqual(result.reason_code, "FRESH_DATABASE")
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.pending_ids, ())
        self.assertIn("Fresh database", result.remediation)

        postflight = self.classify(set(), mode="postflight")
        self.assertEqual(postflight.state, "fresh-database")
        self.assertEqual(postflight.exit_code, 1)

    def test_empty_first_party_rows_with_application_tables_require_restore(self):
        for mode in ("upgrade", "postflight"):
            with self.subTest(mode=mode):
                result = self.classify(set(), mode=mode, application_tables_present=True)
                self.assertEqual(result.state, "recorder-missing-on-populated-db")
                self.assertEqual(result.reason_code, "RECORDER_MISSING_ON_POPULATED_DB")
                self.assertEqual(result.exit_code, 1)
                self.assertIn("application tables", result.remediation)
                self.assertIn("do not run migrations", result.remediation)

    def test_application_table_probe_uses_first_party_prefixes(self):
        self.assertTrue(application_tables_present(["django_migrations", "assets_asset"], self.manifest))
        self.assertTrue(application_tables_present(["core_tenant"], self.manifest))
        self.assertFalse(application_tables_present(["django_migrations", "icecat_product"], self.manifest))
        self.assertFalse(application_tables_present([], self.manifest))

    def test_unknown_first_party_ids_fail_closed(self):
        applied = _current(self.manifest) | {"assets.9999_unknown"}
        for mode in ("upgrade", "postflight"):
            with self.subTest(mode=mode):
                result = self.classify(applied, mode=mode)
                self.assertEqual(result.state, "mixed-or-unknown-first-party-state")
                self.assertEqual(result.reason_code, "UNKNOWN_FIRST_PARTY_MIGRATION")
                self.assertEqual(result.unexpected_ids, ("assets.9999_unknown",))
                self.assertEqual(result.exit_code, 1)

    def test_pre_1_0_beta5_state_fails_closed_with_intermediate_hint(self):
        applied = set(self.manifest["replaced_ids"])
        for mode in ("upgrade", "postflight"):
            with self.subTest(mode=mode):
                result = self.classify(applied, mode=mode)
                self.assertEqual(result.state, "unsupported-pre-1-0-state")
                self.assertEqual(result.reason_code, "UNSUPPORTED_PRE_1_0_STATE")
                self.assertEqual(result.exit_code, 1)
                self.assertIn("v1.0.0", result.remediation)
                self.assertIn("v1.3.1", result.remediation)
                self.assertIn("v1.0.0-beta.5", result.remediation)
                self.assertIn("v1.0.0-beta.4", result.remediation)

    def test_pre_1_0_beta4_state_fails_closed(self):
        applied = set(self.manifest["replaced_ids"]) - set(AFTER_BETA4_IDS)
        self.assertTrue(set(AFTER_BETA4_IDS).issubset(self.manifest["replaced_ids"]))
        result = self.classify(applied)
        self.assertEqual(result.state, "unsupported-pre-1-0-state")
        self.assertEqual(result.exit_code, 1)
        self.assertIn("v1.0.0", result.remediation)
        self.assertIn("v1.3.1", result.remediation)

    def test_partial_legacy_subset_fails_closed_as_pre_1_0(self):
        applied = set(sorted(self.manifest["replaced_ids"])[:10])
        result = self.classify(applied, mode="postflight")
        self.assertEqual(result.state, "unsupported-pre-1-0-state")
        self.assertEqual(result.exit_code, 1)

    def test_partial_normalized_baseline_is_rejected(self):
        applied = _recorded(self.manifest, "1.0.0")
        missing = sorted(self.manifest["replaced_ids"])[0]
        applied.remove(missing)
        for mode in ("upgrade", "postflight"):
            with self.subTest(mode=mode):
                result = self.classify(applied, mode=mode)
                self.assertEqual(result.state, "partial-normalized-baseline")
                self.assertEqual(result.reason_code, "NORMALIZED_BASELINE_INCOMPLETE")
                self.assertEqual(result.exit_code, 1)
                self.assertIn(missing, result.missing_ids)

    def test_interrupted_partial_upgrade_fails_closed(self):
        base = _recorded(self.manifest, "1.0.0")
        pending = sorted(_current(self.manifest) - base)
        applied = base | set(pending[: len(pending) // 2])
        for mode in ("upgrade", "postflight"):
            with self.subTest(mode=mode):
                result = self.classify(applied, mode=mode)
                self.assertEqual(result.state, "interrupted-or-unreleased-state")
                self.assertEqual(result.reason_code, "INTERRUPTED_OR_UNRELEASED_STATE")
                self.assertEqual(result.exit_code, 1)
                self.assertEqual(set(result.missing_ids), set(pending[len(pending) // 2 :]))
                self.assertIn("Restore", result.remediation)

    def test_one_extra_pending_migration_is_an_interrupted_state_not_ready(self):
        applied = _recorded(self.manifest, "1.2.0")
        pending = sorted(_current(self.manifest) - applied)
        self.assertEqual(len(pending), 7)
        result = self.classify(applied | {pending[0]})
        self.assertEqual(result.state, "interrupted-or-unreleased-state")
        self.assertEqual(result.exit_code, 1)
        self.assertNotEqual(result.state, "upgrade-ready")

    def test_main_snapshot_without_a_generation_registration_is_interrupted(self):
        replaced = set(self.manifest["replaced_ids"])
        on_disk_removed = next(item for item in sorted(_current(self.manifest)) if item not in replaced)
        applied = _current(self.manifest) - {on_disk_removed}
        result = self.classify(applied)
        self.assertEqual(result.state, "interrupted-or-unreleased-state")
        self.assertEqual(result.exit_code, 1)
        self.assertIn(on_disk_removed, result.missing_ids)

    def test_checkpoint_required_reports_the_intermediate_release(self):
        manifest = _mutated_manifest(lambda m: m.update(required_checkpoints=["1.2.0"]))
        for generation in ("1.0.0", "1.0.1", "1.0.2"):
            with self.subTest(generation=generation):
                applied = _recorded(manifest, generation)
                for mode in ("upgrade", "postflight"):
                    result = self.classify(applied, mode=mode, manifest=manifest)
                    self.assertEqual(result.state, "checkpoint-required")
                    self.assertEqual(result.reason_code, "CHECKPOINT_REQUIRED")
                    self.assertEqual(result.exit_code, 1)
                    self.assertEqual(result.recognized_origin, generation)
                    self.assertEqual(result.required_checkpoint, "1.2.0")
                    self.assertEqual(result.required_checkpoint_release, "v1.2.0")
                    self.assertIn("v1.2.0", result.remediation)

        at_checkpoint = self.classify(_recorded(manifest, "1.2.0"), manifest=manifest)
        self.assertEqual(at_checkpoint.state, "upgrade-ready")
        self.assertEqual(at_checkpoint.exit_code, 0)
        self.assertEqual(at_checkpoint.recognized_origin, "1.2.0")
        self.assertEqual(self.classify(_current(manifest), manifest=manifest).state, "current")

    def test_multiple_checkpoints_advance_in_order(self):
        manifest = _mutated_manifest(lambda m: m.update(required_checkpoints=["1.0.2", "1.2.0"]))
        expectations = {
            "1.0.0": "1.0.2",
            "1.0.1": "1.0.2",
            "1.0.2": "1.2.0",
        }
        for generation, checkpoint in expectations.items():
            with self.subTest(generation=generation):
                result = self.classify(_recorded(manifest, generation), manifest=manifest)
                self.assertEqual(result.state, "checkpoint-required")
                self.assertEqual(result.required_checkpoint, checkpoint)
        ready = self.classify(_recorded(manifest, "1.2.0"), manifest=manifest)
        self.assertEqual(ready.state, "upgrade-ready")
        self.assertEqual(ready.recognized_origin, "1.2.0")

    def test_plugin_and_django_migration_rows_are_ignored(self):
        plugin_rows = {"icecat.0002_mapping", "django_q.0001_initial", "auth.0001_initial"}
        self.assertEqual(self.classify(_current(self.manifest) | plugin_rows).state, "current")
        result = self.classify(_recorded(self.manifest, "1.0.0") | plugin_rows)
        self.assertEqual(result.state, "upgrade-ready")
        self.assertEqual(result.recognized_origin, "1.0.0")
        self.assertEqual(len(result.pending_ids), 13)

    def test_invalid_mode_is_rejected(self):
        with self.assertRaises(ValueError):
            self.classify(_current(self.manifest), mode="verify")


class MigrationBaselineManifestTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.manifest_path = Path(__file__).resolve().parents[1] / "migration_baseline_manifest.json"
        cls.manifest_text = cls.manifest_path.read_text(encoding="utf-8")
        cls.manifest = load_manifest()

    def test_checked_manifest_is_schema_version_two_without_predecessor_recognition(self):
        self.assertEqual(self.manifest["schema_version"], 2)
        self.assertEqual(self.manifest["layout"], "normalized")
        self.assertEqual(self.manifest["upgrade_floor_generation"], "1.0.0")
        self.assertEqual(self.manifest["required_checkpoints"], [])
        self.assertNotIn("recognized_states", self.manifest)
        self.assertNotIn("transition_release_sha", self.manifest)
        self.assertNotIn("supported-predecessor", self.manifest_text)
        self.assertNotIn("beta.5", self.manifest_text)

    def test_checked_manifest_declares_ordered_release_generations(self):
        states = self.manifest["known_release_states"]
        self.assertEqual(
            [state["generation"] for state in states],
            ["1.0.0", "1.0.1", "1.0.2", "1.2.0", "1.4.0"],
        )
        previous_recorded = set()
        previous_leaves = set()
        previous_migrations = set()
        for state in states:
            with self.subTest(generation=state["generation"]):
                self.assertEqual(set(state), {"generation", "leaf_ids", "migration_ids"})
                leaves = state["leaf_ids"]
                migrations = state["migration_ids"]
                self.assertEqual(len(leaves), len(self.manifest["first_party_apps"]))
                self.assertEqual({item.split(".", 1)[0] for item in leaves}, set(self.manifest["first_party_apps"]))
                self.assertEqual(leaves, sorted(set(leaves)))
                self.assertEqual(migrations, sorted(set(migrations)))
                self.assertTrue(set(leaves).issubset(migrations))
                recorded = set(self.manifest["replaced_ids"]) | set(migrations)
                self.assertTrue(previous_recorded < recorded)
                self.assertTrue(previous_migrations < set(migrations))
                self.assertNotEqual(set(leaves), previous_leaves)
                previous_recorded = recorded
                previous_leaves = set(leaves)
                previous_migrations = set(migrations)
        self.assertEqual(states[-1]["leaf_ids"], self.manifest["current_leaf_ids"])
        self.assertEqual(
            [len(state["migration_ids"]) for state in states],
            [34, 36, 38, 40, 47],
        )
        self.assertEqual(len(self.manifest["replaced_ids"]), 397)
        self.assertEqual(len(self.manifest["historical_ids"]), 262)
        self.assertEqual(len(self.manifest["replacement_ids"]), 62)
        self.assertEqual(len(self.manifest["post_transition_ids"]), 120)
        self.assertEqual(self.manifest["baseline_ids"], self.manifest["replacement_ids"])
        self.assertEqual(self.manifest["current_leaf_ids"], self.manifest["post_transition_leaf_ids"])

    def test_checked_manifest_matches_the_migration_modules_on_disk(self):
        loader = MigrationLoader(None, ignore_no_migrations=True)
        apps = set(self.manifest["first_party_apps"])
        on_disk = {f"{app}.{name}" for app, name in loader.disk_migrations if app in apps}
        replaced = {
            f"{app}.{name}"
            for key, migration in loader.disk_migrations.items()
            if key[0] in apps
            for app, name in migration.replaces
        }
        legacy = set(self.manifest["historical_ids"]) | set(self.manifest["replacement_ids"])
        legacy |= set(self.manifest["post_transition_ids"]) - on_disk
        self.assertEqual(replaced, legacy)
        self.assertEqual(set(self.manifest["replaced_ids"]), replaced)
        self.assertTrue(on_disk.issubset(set(self.manifest["post_transition_ids"])))
        self.assertEqual(len(on_disk), 47)
        app_leaves = sorted(f"{app}.{name}" for app in apps for _, name in loader.graph.leaf_nodes(app) if _ == app)
        self.assertEqual(self.manifest["current_leaf_ids"], app_leaves)
        self.assertEqual(set(_current(self.manifest)), on_disk | replaced)
        self.assertEqual(self.manifest["known_release_states"][-1]["migration_ids"], sorted(on_disk))
        for state in self.manifest["known_release_states"]:
            self.assertTrue(set(state["leaf_ids"]).issubset(on_disk))
            self.assertTrue(set(state["migration_ids"]).issubset(on_disk))

    def test_malformed_manifest_shapes_fail_closed(self):
        def swap_leaf(m):
            leaves = set(m["known_release_states"][0]["leaf_ids"])
            removed = sorted(leaves)[0]
            leaves.remove(removed)
            leaves.add("assets.9999_unmanifested")
            m["known_release_states"][0]["leaf_ids"] = sorted(leaves)

        cases = (
            ("schema", lambda m: m.update(schema_version=1)),
            ("layout", lambda m: m.update(layout="unknown")),
            ("transitional_layout", lambda m: m.update(layout="transitional")),
            ("apps_type", lambda m: m.update(first_party_apps="assets")),
            ("duplicate_apps", lambda m: m.update(first_party_apps=["assets", "assets"])),
            ("unsorted_baseline", lambda m: m.update(baseline_ids=["assets.0100_shard", "assets.0100_other"])),
            ("target_set", lambda m: m.update(replacement_target_ids=["assets.0001_initial"])),
            ("baseline_set", lambda m: m.update(baseline_ids=["assets.0100_shard"])),
            ("leaf_set", lambda m: m.update(post_transition_leaf_ids=["assets.0001_initial"])),
            ("current_leaf_mismatch", lambda m: m.update(current_leaf_ids=m["current_leaf_ids"][:-1])),
            (
                "replaced_unknown",
                lambda m: m.update(replaced_ids=sorted(set(m["replaced_ids"]) | {"assets.9999_unmanifested"})),
            ),
            ("replaced_missing_history", lambda m: m["replaced_ids"].remove(m["historical_ids"][0])),
            ("replaced_missing_replacement", lambda m: m.update(replaced_ids=sorted(set(m["historical_ids"])))),
            ("floor_type", lambda m: m.update(upgrade_floor_generation="one")),
            ("floor_not_first", lambda m: m.update(upgrade_floor_generation="1.0.1")),
            ("states_missing", lambda m: m.pop("known_release_states")),
            ("states_empty", lambda m: m.update(known_release_states=[])),
            ("state_not_object", lambda m: m["known_release_states"].__setitem__(0, "1.0.0")),
            ("state_missing_field", lambda m: m["known_release_states"][0].pop("migration_ids")),
            ("generation_bad", lambda m: m["known_release_states"][0].update(generation="v1.0.0")),
            ("generation_unsorted", lambda m: m["known_release_states"].reverse()),
            (
                "generation_duplicate",
                lambda m: m["known_release_states"][1].update(generation=m["known_release_states"][0]["generation"]),
            ),
            ("leaf_count", lambda m: m["known_release_states"][0]["leaf_ids"].pop()),
            ("leaf_duplicate_app", swap_leaf),
            (
                "migrations_unknown",
                lambda m: m["known_release_states"][0].update(
                    migration_ids=sorted(
                        set(m["known_release_states"][0]["migration_ids"]) | {"assets.9999_unmanifested"}
                    )
                ),
            ),
            ("migrations_empty", lambda m: m["known_release_states"][0].update(migration_ids=[])),
            (
                "migrations_not_monotonic",
                lambda m: m["known_release_states"][0].update(
                    migration_ids=list(m["known_release_states"][1]["migration_ids"])
                ),
            ),
            (
                "migrations_missing_leaf",
                lambda m: m["known_release_states"][0]["migration_ids"].remove(
                    m["known_release_states"][0]["leaf_ids"][0]
                ),
            ),
            (
                "migrations_not_on_disk",
                lambda m: m["known_release_states"][0].update(
                    migration_ids=sorted(
                        (set(m["known_release_states"][0]["migration_ids"]) - {"assets.0001_baseline"})
                        | {"assets.0101_seed_canonical_missing_status"}
                    )
                ),
            ),
            (
                "migrations_unsorted",
                lambda m: m["known_release_states"][0].update(
                    migration_ids=list(reversed(m["known_release_states"][0]["migration_ids"]))
                ),
            ),
            (
                "current_leaves_stale",
                lambda m: m["known_release_states"][-1].update(leaf_ids=m["known_release_states"][0]["leaf_ids"]),
            ),
            (
                "current_migrations_stale",
                lambda m: m["known_release_states"][-1]["migration_ids"].remove("extras.0009_event_facts"),
            ),
            ("checkpoints_type", lambda m: m.update(required_checkpoints="1.2.0")),
            ("checkpoint_unknown", lambda m: m.update(required_checkpoints=["1.9.0"])),
            ("checkpoint_unsorted", lambda m: m.update(required_checkpoints=["1.2.0", "1.0.2"])),
            ("checkpoint_floor", lambda m: m.update(required_checkpoints=["1.0.0"])),
            ("checkpoint_current", lambda m: m.update(required_checkpoints=["1.4.0"])),
        )
        for name, mutate in cases:
            with self.subTest(name=name):
                manifest = copy.deepcopy(self.manifest)
                mutate(manifest)
                with self.assertRaises(ValueError):
                    classify_applied_migrations(set(), manifest)

    def test_load_manifest_rejects_invalid_json_and_non_object(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "manifest.json"
            path.write_text("{", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_manifest(path)
            path.write_text("[]", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_manifest(path)


class MigrationBaselineCommandTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.manifest = load_manifest()

    def _run_command(self, *, recorder, mode=None, fmt="json", populated=None):
        stdout = io.StringIO()
        kwargs = {"format": fmt, "stdout": stdout}
        if mode is not None:
            kwargs["mode"] = mode
        error = None
        with (
            patch("core.management.commands.migration_baseline_preflight.MigrationRecorder") as recorder_cls,
            patch("core.management.commands.migration_baseline_preflight._application_tables_present") as tables,
        ):
            recorder_cls.return_value = recorder
            tables.return_value = bool(populated)
            try:
                call_command("migration_baseline_preflight", **kwargs)
            except CommandError as exc:
                error = exc
        raw = stdout.getvalue()
        return (json.loads(raw) if fmt == "json" else None), raw, error, tables

    def test_command_emits_only_safe_json_and_never_records_state(self):
        stdout = io.StringIO()
        recorder = _FakeRecorder(_pairs(_current(self.manifest)))
        with patch("core.management.commands.migration_baseline_preflight.MigrationRecorder", return_value=recorder):
            call_command("migration_baseline_preflight", format="json", stdout=stdout)
        for method in ("record_applied", "record_unapplied", "ensure_schema"):
            self.assertFalse(getattr(recorder, method).called)
        recorder.Migration.objects.create.assert_not_called()
        recorder.Migration.objects.update.assert_not_called()
        recorder.Migration.objects.delete.assert_not_called()
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["schema_version"], 2)
        self.assertEqual(payload["mode"], "upgrade")
        self.assertEqual(payload["state"], "current")
        self.assertEqual(payload["exit_code"], 0)
        rendered = stdout.getvalue().lower()
        for forbidden in ("password", "database_url", "secret", "token"):
            self.assertNotIn(forbidden, rendered)

    def test_command_reports_upgrade_ready_origin_and_pending_ids_in_both_formats(self):
        applied = _pairs(_recorded(self.manifest, "1.0.0"))
        payload, _raw, error, _tables = self._run_command(recorder=_FakeRecorder(applied))
        self.assertIsNone(error)
        self.assertEqual(payload["state"], "upgrade-ready")
        self.assertEqual(payload["reason_code"], "UPGRADE_READY")
        self.assertEqual(payload["exit_code"], 0)
        self.assertEqual(payload["recognized_origin"], "1.0.0")
        self.assertEqual(len(payload["pending_ids"]), 13)

        table_payload, raw, error, _tables = self._run_command(recorder=_FakeRecorder(applied), fmt="table")
        self.assertIsNone(error)
        self.assertIn("state: upgrade-ready", raw)
        self.assertIn("recognized_origin: 1.0.0", raw)
        self.assertIn("pending_ids:", raw)

    def test_command_postflight_requires_current(self):
        payload, _raw, error, _tables = self._run_command(
            recorder=_FakeRecorder(_pairs(_current(self.manifest))), mode="postflight"
        )
        self.assertIsNone(error)
        self.assertEqual(payload["state"], "current")
        self.assertEqual(payload["exit_code"], 0)

        payload, _raw, error, _tables = self._run_command(
            recorder=_FakeRecorder(_pairs(_recorded(self.manifest, "1.0.0"))), mode="postflight"
        )
        self.assertIsNotNone(error)
        self.assertEqual(payload["state"], "upgrade-ready")
        self.assertEqual(payload["exit_code"], 1)
        self.assertIn("UPGRADE_READY", str(error))

    def test_command_fresh_database_is_allowed_only_in_upgrade_mode(self):
        payload, _raw, error, tables = self._run_command(recorder=_FakeRecorder(None, has_table=False), populated=False)
        self.assertIsNone(error)
        self.assertEqual(payload["state"], "fresh-database")
        self.assertEqual(payload["exit_code"], 0)
        tables.assert_called_once()

        payload, _raw, error, _tables = self._run_command(
            recorder=_FakeRecorder(None, has_table=False), mode="postflight", populated=False
        )
        self.assertIsNotNone(error)
        self.assertEqual(payload["state"], "fresh-database")
        self.assertEqual(payload["exit_code"], 1)

    def test_command_missing_recorder_on_populated_database_fails_closed(self):
        for mode in ("upgrade", "postflight"):
            with self.subTest(mode=mode):
                payload, _raw, error, _tables = self._run_command(
                    recorder=_FakeRecorder(None, has_table=False), mode=mode, populated=True
                )
                self.assertIsNotNone(error)
                self.assertEqual(payload["state"], "recorder-missing-on-populated-db")
                self.assertEqual(payload["exit_code"], 1)
                self.assertIn("RECORDER_MISSING_ON_POPULATED_DB", str(error))

    def test_command_zero_first_party_rows_uses_application_table_probe(self):
        applied = _pairs({"jango.0001_initial", "icecat.0001_initial"})
        payload, _raw, error, tables = self._run_command(recorder=_FakeRecorder(applied), populated=True)
        self.assertIsNotNone(error)
        self.assertEqual(payload["state"], "recorder-missing-on-populated-db")
        tables.assert_called_once()

        payload, _raw, error, _tables = self._run_command(recorder=_FakeRecorder(applied), populated=False)
        self.assertIsNone(error)
        self.assertEqual(payload["state"], "fresh-database")

    def test_command_fail_closed_states_report_structured_json(self):
        cases = (
            (
                "unknown",
                _pairs(_current(self.manifest) | {"assets.9999_unknown"}),
                "mixed-or-unknown-first-party-state",
            ),
            ("beta5", _pairs(self.manifest["replaced_ids"]), "unsupported-pre-1-0-state"),
        )
        for name, applied, state in cases:
            with self.subTest(name=name):
                payload, _raw, error, _tables = self._run_command(recorder=_FakeRecorder(applied))
                self.assertIsNotNone(error)
                self.assertEqual(payload["state"], state)
                self.assertEqual(payload["exit_code"], 1)

    def test_command_rejects_unavailable_recorder_without_database_details(self):
        recorder = Mock()
        recorder.has_table.side_effect = DatabaseError("database failure")
        payload, _raw, error, _tables = self._run_command(recorder=recorder)
        self.assertIsNotNone(error)
        self.assertEqual(payload["state"], "migration-recorder-unavailable")
        self.assertEqual(payload["mode"], "upgrade")
        self.assertIn("MIGRATION_RECORDER_UNAVAILABLE", str(error))
        self.assertNotIn("database failure", str(error))

    def test_command_failure_payloads_preserve_postflight_mode(self):
        recorder = Mock()
        recorder.has_table.side_effect = DatabaseError("database failure")
        payload, _raw, error, _tables = self._run_command(recorder=recorder, mode="postflight")
        self.assertIsNotNone(error)
        self.assertEqual(payload["state"], "migration-recorder-unavailable")
        self.assertEqual(payload["mode"], "postflight")

        stdout = io.StringIO()
        with patch(
            "core.management.commands.migration_baseline_preflight.load_manifest",
            side_effect=ValueError("synthetic unreadable manifest"),
        ):
            with self.assertRaises(CommandError):
                call_command("migration_baseline_preflight", mode="postflight", format="json", stdout=stdout)
        manifest_payload = json.loads(stdout.getvalue())
        self.assertEqual(manifest_payload["state"], "migration-preflight-manifest-invalid")
        self.assertEqual(manifest_payload["mode"], "postflight")

    def test_command_rejects_interface_error_without_database_details(self):
        recorder = Mock()
        recorder.has_table.side_effect = InterfaceError("connection to server at db failed")
        payload, _raw, error, _tables = self._run_command(recorder=recorder)
        self.assertIsNotNone(error)
        self.assertEqual(payload["state"], "migration-recorder-unavailable")
        self.assertIn("MIGRATION_RECORDER_UNAVAILABLE", str(error))
        self.assertNotIn("connection to server", str(error))

    def test_command_application_table_probe_uses_introspection(self):
        connection = MagicMock()
        cursor = Mock()
        connection.cursor.return_value.__enter__.return_value = cursor
        connection.introspection.table_names.return_value = ["django_migrations", "assets_asset"]
        self.assertTrue(_application_tables_present(connection, self.manifest))
        connection.introspection.table_names.assert_called_once_with(cursor)

        connection.introspection.table_names.return_value = ["django_migrations", "icecat_product"]
        self.assertFalse(_application_tables_present(connection, self.manifest))

    def test_command_treats_a_classifier_manifest_error_as_manifest_invalid(self):
        stdout = io.StringIO()
        with (
            patch("core.management.commands.migration_baseline_preflight.MigrationRecorder") as recorder_cls,
            patch("core.management.commands.migration_baseline_preflight.classify_applied_migrations") as classify,
        ):
            recorder = recorder_cls.return_value
            recorder.has_table.return_value = True
            recorder.applied_migrations.return_value = _pairs(_current(self.manifest))
            classify.side_effect = ValueError("synthetic classifier manifest failure")
            with self.assertRaises(CommandError) as raised:
                call_command("migration_baseline_preflight", format="json", stdout=stdout)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["state"], "migration-preflight-manifest-invalid")
        self.assertIn("MIGRATION_PREFLIGHT_MANIFEST_INVALID", str(raised.exception))
        self.assertNotIn("synthetic classifier manifest failure", stdout.getvalue())

    def test_command_rejects_manifest_validation_failures_with_structured_safe_json(self):
        for detail in ("synthetic unreadable manifest", "synthetic semantic manifest violation"):
            with self.subTest(detail=detail):
                stdout = io.StringIO()
                with patch(
                    "core.management.commands.migration_baseline_preflight.load_manifest",
                    side_effect=ValueError(detail),
                ):
                    with self.assertRaises(CommandError) as raised:
                        call_command("migration_baseline_preflight", format="json", stdout=stdout)
                payload = json.loads(stdout.getvalue())
                self.assertEqual(payload["state"], "migration-preflight-manifest-invalid")
                self.assertEqual(payload["reason_code"], "MIGRATION_PREFLIGHT_MANIFEST_INVALID")
                self.assertEqual(payload["exit_code"], 1)
                self.assertEqual(payload["counts"], {})
                self.assertIn("MIGRATION_PREFLIGHT_MANIFEST_INVALID", str(raised.exception))
                self.assertNotIn(detail, stdout.getvalue())

    def test_format_table_is_safe_and_contains_ids_and_counts(self):
        result = recorder_unavailable_result()
        rendered = format_table(result)
        self.assertIn("migration-recorder-unavailable", rendered)
        self.assertIn("MIGRATION_RECORDER_UNAVAILABLE", rendered)
        self.assertNotIn("password", rendered.lower())

        manifest = self.manifest
        partial = classify_applied_migrations(_recorded(manifest, "1.0.0") - {manifest["replaced_ids"][0]}, manifest)
        unknown = classify_applied_migrations(_current(manifest) | {"assets.9999_unknown"}, manifest)
        self.assertIn("missing_ids:", format_table(partial))
        self.assertIn("unexpected_ids:", format_table(unknown))
        checkpoint_manifest = copy.deepcopy(manifest)
        checkpoint_manifest["required_checkpoints"] = ["1.2.0"]
        checkpoint = classify_applied_migrations(_recorded(checkpoint_manifest, "1.0.0"), checkpoint_manifest)
        rendered_checkpoint = format_table(checkpoint)
        self.assertIn("required_checkpoint: 1.2.0", rendered_checkpoint)
        self.assertIn("required_checkpoint_release: v1.2.0", rendered_checkpoint)


class _FakeRecorder:
    def __init__(self, applied_migrations, *, has_table=True):
        self._applied = applied_migrations
        self._has_table = has_table
        self.record_applied = _CallableMock()
        self.record_unapplied = _CallableMock()
        self.ensure_schema = _CallableMock()
        self.Migration = _FakeMigrationModel()

    def has_table(self):
        return self._has_table

    def applied_migrations(self):
        if self._applied is None:
            raise AssertionError("applied_migrations must not be called without a recorder table")
        return self._applied


class _FakeMigrationModel:
    def __init__(self):
        self.objects = _FakeManager()


class _FakeManager:
    def __init__(self):
        self.create = _CallableMock()
        self.update = _CallableMock()
        self.delete = _CallableMock()


class _CallableMock:
    def __init__(self):
        self.called = False

    def __call__(self, *args, **kwargs):
        self.called = True

    def assert_not_called(self):
        assert not self.called

    def assert_called_once(self):
        assert self.called


@pytest.mark.serial_only
class PostgreSQLMigrationBaselineCommandTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        super().setUp()
        if connection.vendor != "postgresql":
            self.skipTest("migration-baseline integration requires PostgreSQL")

    def test_current_database_recognition_is_read_only(self):
        recorder = MigrationRecorder(connection)
        before = recorder.applied_migrations()
        applied_ids = {f"{app_label}.{migration_name}" for app_label, migration_name in before}
        manifest = load_manifest()
        first_party_apps = set(manifest["first_party_apps"])
        first_party_applied = {item for item in applied_ids if item.split(".", 1)[0] in first_party_apps}
        self.assertEqual(first_party_applied, _current(manifest))
        stdout = io.StringIO()
        with CaptureQueriesContext(connection) as queries:
            call_command("migration_baseline_preflight", format="json", stdout=stdout)
        after = recorder.applied_migrations()

        self.assertEqual(before, after)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["state"], "current")
        self.assertEqual(payload["exit_code"], 0)
        statements = [query["sql"].lstrip().upper() for query in queries.captured_queries]
        self.assertTrue(statements)
        self.assertTrue(all(statement.startswith("SELECT") for statement in statements), statements)

        postflight = io.StringIO()
        call_command("migration_baseline_preflight", mode="postflight", format="json", stdout=postflight)
        self.assertEqual(json.loads(postflight.getvalue())["state"], "current")

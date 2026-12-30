import ast
import copy
import json
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.migration_audit import (
    MIGRATION_LIVE_IMPORT_ALLOWLIST,
    REVIEWED_SEMANTICS,
    _first_party_app_names,
    _import_statements,
    _is_first_party_module,
    _live_import_signature,
    _validate_published_migrations_unchanged,
    build_inventory,
    load_preflight_manifest,
    render_inventory,
    render_preflight_manifest,
    validate_preflight_manifest,
    validate_preflight_manifest_git_objects,
)

PLAIN = """
from django.db import migrations

class Migration(migrations.Migration):
    dependencies = {dependencies!r}
    replaces = {replaces!r}
    operations = []
"""


class MigrationAuditTests(unittest.TestCase):
    def test_inventory_classifies_graph_and_custom_operations(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            self._write(
                root,
                "users",
                "0001_baseline",
                """
                from django.db import migrations

                def seed(apps, schema_editor):
                    pass

                def undo(apps, schema_editor):
                    pass

                class Migration(migrations.Migration):
                    dependencies = []
                    operations = [
                        migrations.RunPython(seed, undo),
                        migrations.RunSQL("SELECT 1", reverse_sql=migrations.RunSQL.noop),
                    ]
                """,
            )
            self._write(
                root,
                "beta",
                "0001_baseline",
                """
                from django.conf import settings
                from django.db import migrations

                class Migration(migrations.Migration):
                    dependencies = [migrations.swappable_dependency(settings.AUTH_USER_MODEL)]
                    operations = [
                        migrations.SeparateDatabaseAndState(database_operations=[], state_operations=[]),
                        migrations.BtreeGistExtension(),
                        migrations.TrigramExtension(),
                    ]
                """,
            )

            inventory = build_inventory(
                root,
                reviewed_semantics={"users.0001_baseline": "seed", "beta.0001_baseline": "state split"},
            )

        by_id = {migration["id"]: migration for migration in inventory["migrations"]}
        users_operations = by_id["users.0001_baseline"]["operations"]
        self.assertEqual(users_operations["RunPython"]["with_reverse"], 1)
        self.assertEqual(users_operations["RunSQL"]["with_noop_reverse"], 1)
        beta_operations = by_id["beta.0001_baseline"]["operations"]
        self.assertEqual(beta_operations["SeparateDatabaseAndState"]["count"], 1)
        self.assertEqual(beta_operations["BtreeGistExtension"]["count"], 1)
        self.assertEqual(beta_operations["TrigramExtension"]["count"], 1)
        self.assertEqual(users_operations["TrigramExtension"]["count"], 0)
        # The swappable user dependency orders every other app after the first users migration.
        self.assertIn(["users.0001_baseline", "beta.0001_baseline"], inventory["graph"]["edges"])
        self.assertEqual(inventory["graph"]["app_leaves"], ["beta.0001_baseline", "users.0001_baseline"])

    def test_render_is_deterministic_and_does_not_import_migrations(self):
        source = """
        raise RuntimeError("this migration must never be imported")
        from django.db import migrations
        class Migration(migrations.Migration):
            dependencies = []
            operations = []
        """
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            path = self._write(root, "alpha", "0001_baseline", source)
            before = path.read_text(encoding="utf-8")

            first = render_inventory(build_inventory(root, reviewed_semantics={}))
            second = render_inventory(build_inventory(root, reviewed_semantics={}))
            after = path.read_text(encoding="utf-8")

        self.assertEqual(first, second)
        self.assertEqual(before, after)
        json.loads(first)

    def test_custom_operations_require_a_reviewed_rationale(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            self._write(
                root,
                "alpha",
                "0001_baseline",
                """
                from django.db import migrations
                class Migration(migrations.Migration):
                    dependencies = []
                    operations = [migrations.RunSQL("SELECT 1")]
                """,
            )
            with self.assertRaisesRegex(ValueError, "without a reviewed rationale"):
                build_inventory(root, reviewed_semantics={})

    def test_an_extension_operation_requires_a_reviewed_rationale(self):
        # Installing an extension needs the CREATE privilege on the database, so it is reviewed.
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            self._write(
                root,
                "alpha",
                "0001_baseline",
                """
                from django.contrib.postgres.operations import TrigramExtension
                from django.db import migrations
                class Migration(migrations.Migration):
                    dependencies = []
                    operations = [TrigramExtension()]
                """,
            )
            with self.assertRaisesRegex(ValueError, "without a reviewed rationale"):
                build_inventory(root, reviewed_semantics={})
            inventory = build_inventory(root, reviewed_semantics={"alpha.0001_baseline": "pg_trgm"})
        self.assertEqual(inventory["migrations"][0]["operations"]["TrigramExtension"]["count"], 1)

    def test_a_rationale_for_a_plain_migration_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            self._plain(root, "alpha", "0001_baseline")
            with self.assertRaisesRegex(ValueError, "without custom operations"):
                build_inventory(root, reviewed_semantics={"alpha.0001_baseline": "stale"})

    def test_a_replaced_identity_must_not_still_exist(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            self._plain(root, "alpha", "0001_baseline")
            self._plain(
                root,
                "alpha",
                "0002_next",
                dependencies=[("alpha", "0001_baseline")],
                replaces=[("alpha", "0001_baseline")],
            )
            with self.assertRaisesRegex(ValueError, "still exists"):
                build_inventory(root, reviewed_semantics={})

    def test_an_identity_is_replaced_at_most_once(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            self._plain(root, "alpha", "0001_baseline", replaces=[("alpha", "0001_legacy")])
            self._plain(
                root,
                "alpha",
                "0002_next",
                dependencies=[("alpha", "0001_baseline")],
                replaces=[("alpha", "0001_legacy")],
            )
            with self.assertRaisesRegex(ValueError, "replaced by both"):
                build_inventory(root, reviewed_semantics={})

    def test_a_migration_cannot_replace_another_apps_identity(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            self._plain(root, "alpha", "0001_baseline", replaces=[("beta", "0001_legacy")])
            with self.assertRaisesRegex(ValueError, "another app"):
                build_inventory(root, reviewed_semantics={})

    def test_a_missing_first_party_dependency_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            self._plain(root, "alpha", "0001_baseline", dependencies=[("alpha", "0099_missing")])
            with self.assertRaisesRegex(ValueError, "missing first-party migration"):
                build_inventory(root, reviewed_semantics={})

    def test_a_dependency_cycle_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            self._plain(root, "alpha", "0001_baseline", dependencies=[("beta", "0001_baseline")])
            self._plain(root, "beta", "0001_baseline", dependencies=[("alpha", "0001_baseline")])
            with self.assertRaisesRegex(ValueError, "cycle"):
                build_inventory(root, reviewed_semantics={})

    def test_an_app_with_two_leaves_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            self._plain(root, "alpha", "0001_baseline")
            self._plain(root, "alpha", "0002_left", dependencies=[("alpha", "0001_baseline")])
            self._plain(root, "alpha", "0002_right", dependencies=[("alpha", "0001_baseline")])
            with self.assertRaisesRegex(ValueError, "exactly one migration leaf"):
                build_inventory(root, reviewed_semantics={})

    def test_every_repository_custom_migration_has_a_reviewed_rationale(self):
        inventory = build_inventory(Path(__file__).resolve().parents[2] / "itambox")
        reviewed = {item["id"] for item in inventory["migrations"] if item["reviewed_semantics"]}
        self.assertEqual(reviewed, set(REVIEWED_SEMANTICS))
        self.assertEqual(inventory["summary"]["replaced_identities"], 262 + 62 + 73)

    def _plain(self, root, app, name, dependencies=(), replaces=()):
        return self._write(root, app, name, PLAIN.format(dependencies=list(dependencies), replaces=list(replaces)))

    def _write(self, root, app, name, source):
        directory = root / app / "migrations"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{name}.py"
        path.write_text(textwrap.dedent(source).lstrip(), encoding="utf-8")
        return path


class MigrationLiveImportGuardTests(unittest.TestCase):
    def test_apps_get_model_inside_runpython_is_allowed(self):
        source = """
        from django.db import migrations

        def forwards(apps, schema_editor):
            asset = apps.get_model("assets", "Asset")
            asset.objects.update(notes="")

        def backwards(apps, schema_editor):
            pass

        class Migration(migrations.Migration):
            dependencies = []
            operations = [migrations.RunPython(forwards, backwards)]
        """
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            self._write(root, "alpha", "0001_initial", source)
            inventory = build_inventory(root, reviewed_semantics={"alpha.0001_initial": "data fix"})
        self.assertEqual(inventory["migrations"][0]["operations"]["RunPython"]["with_reverse"], 1)

    def test_live_first_party_model_and_service_imports_are_blocked(self):
        statements = (
            ("from_models", "from alpha.models import Asset"),
            ("import_models", "import alpha.models"),
            ("from_models_submodule", "from alpha.models.lifecycle import DateRange"),
            ("from_services", "from alpha.services.pricing import calculate"),
            ("import_services", "import alpha.services.pricing"),
        )
        for name, statement in statements:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary_directory:
                root = Path(temporary_directory)
                source = (
                    "from django.db import migrations\n"
                    f"{statement}\n\n"
                    "class Migration(migrations.Migration):\n"
                    "    dependencies = []\n"
                    "    operations = []\n"
                )
                self._write(root, "alpha", "0001_initial", source)
                with self.assertRaisesRegex(ValueError, "live-import policy violation"):
                    build_inventory(root, reviewed_semantics={})

    def test_inline_live_import_inside_runpython_is_blocked(self):
        source = """
        from django.db import migrations

        def forwards(apps, schema_editor):
            from alpha.services import sync_assets
            sync_assets()

        class Migration(migrations.Migration):
            dependencies = []
            operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
        """
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            self._write(root, "alpha", "0001_initial", source)
            with self.assertRaisesRegex(ValueError, "live-import policy violation"):
                build_inventory(root, reviewed_semantics={"alpha.0001_initial": "data fix"})

    def test_relative_migration_helper_import_is_allowed(self):
        source = """
        from django.db import migrations
        from ._constants import VALUE

        class Migration(migrations.Migration):
            dependencies = []
            operations = []
        """
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            migration = self._write(root, "alpha", "0001_initial", source)
            (migration.parent / "_constants.py").write_text("VALUE = 1\n", encoding="utf-8")
            inventory = build_inventory(root, reviewed_semantics={})
        self.assertEqual(inventory["migrations"][0]["id"], "alpha.0001_initial")

    def test_relative_parent_imports_of_models_and_services_are_blocked(self):
        statements = (
            ("level2_models", "from ..models import Asset", "alpha.models:Asset"),
            ("level2_module_only", "from .. import models", "alpha:models"),
            ("level2_models_submodule", "from ..models.lifecycle import DateRange", "alpha.models.lifecycle:DateRange"),
            ("level2_services", "from ..services.pricing import calculate", "alpha.services.pricing:calculate"),
            ("level3_models", "from ...core.models import Tenant", "core.models:Tenant"),
            ("level3_package_name", "from ... import core", "core:core"),
        )
        for name, statement, signature in statements:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary_directory:
                root = Path(temporary_directory)
                (root / "core").mkdir()
                (root / "core" / "__init__.py").write_text("", encoding="utf-8")
                source = (
                    "from django.db import migrations\n"
                    f"{statement}\n\n"
                    "class Migration(migrations.Migration):\n"
                    "    dependencies = []\n"
                    "    operations = []\n"
                )
                self._write(root, "alpha", "0001_initial", source)
                with self.assertRaises(ValueError) as raised:
                    build_inventory(root, reviewed_semantics={})
                self.assertIn("live-import policy violation", str(raised.exception))
                self.assertIn(signature, str(raised.exception))

    def test_relative_top_level_star_import_is_blocked(self):
        source = """
        from django.db import migrations
        from ... import *

        class Migration(migrations.Migration):
            dependencies = []
            operations = []
        """
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            self._write(root, "alpha", "0001_initial", source)
            with self.assertRaisesRegex(ValueError, "relative star import"):
                build_inventory(root, reviewed_semantics={})

    def test_relative_import_beyond_top_level_package_is_blocked(self):
        source = """
        from django.db import migrations
        from ....models import Asset

        class Migration(migrations.Migration):
            dependencies = []
            operations = []
        """
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            self._write(root, "alpha", "0001_initial", source)
            with self.assertRaisesRegex(ValueError, "beyond the top-level package"):
                build_inventory(root, reviewed_semantics={})

    def test_allowlist_is_scoped_to_exact_migration_and_signature(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            (root / "core").mkdir()
            (root / "core" / "__init__.py").write_text("", encoding="utf-8")
            self._write(
                root,
                "assets",
                "0002_new",
                "from django.db import migrations\nimport core.mixins\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = [('assets', '0001_initial')]\n"
                "    operations = []\n",
            )
            self._write(
                root,
                "assets",
                "0001_initial",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = []\n"
                "    operations = []\n",
            )
            with self.assertRaisesRegex(ValueError, "assets.0002_new"):
                build_inventory(root, reviewed_semantics={})

            self._write(
                root,
                "assets",
                "0001_initial",
                "from django.db import migrations\nfrom core.models import Asset\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = []\n"
                "    operations = []\n",
            )
            with self.assertRaisesRegex(ValueError, "core.models:Asset"):
                build_inventory(root, reviewed_semantics={})

    def test_frozen_allowlist_matches_the_repository_exactly(self):
        source_root = Path(__file__).resolve().parents[2] / "itambox"
        app_names = _first_party_app_names(source_root)
        observed = {}
        for path in sorted(source_root.glob("*/migrations/[0-9]*.py")):
            migration_id = f"{path.parent.parent.name}.{path.stem}"
            tree = ast.parse(path.read_text(encoding="utf-8"))
            signatures = {
                _live_import_signature(statement)
                for statement in _import_statements(tree, migration_id.split(".", 1)[0])
                if _is_first_party_module(statement["module"], app_names)
            }
            if signatures:
                observed[migration_id] = signatures
        self.assertEqual(observed, {key: set(value) for key, value in MIGRATION_LIVE_IMPORT_ALLOWLIST.items()})

    def _write(self, root, app, name, source):
        directory = root / app / "migrations"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{name}.py"
        path.write_text(textwrap.dedent(source).lstrip(), encoding="utf-8")
        return path


class PreflightManifestAuditTests(unittest.TestCase):
    def setUp(self):
        self.repository_root = Path(__file__).resolve().parents[2]
        self.source_root = self.repository_root / "itambox"
        self.manifest_path = self.source_root / "core" / "migration_baseline_manifest.json"
        self.inventory = build_inventory(self.source_root)
        self.manifest = load_preflight_manifest(self.manifest_path)

    def _copy(self):
        return copy.deepcopy(self.manifest)

    def test_checked_manifest_matches_the_current_inventory_and_release_snapshots(self):
        self.assertEqual(self.manifest["schema_version"], 2)
        validate_preflight_manifest(self.inventory, self.manifest)
        validate_preflight_manifest_git_objects(self.manifest, self.repository_root)

    def test_manifest_requires_schema_version_two_and_release_states(self):
        cases = (
            ("schema_version", lambda m: m.update(schema_version=1)),
            ("layout", lambda m: m.update(layout="transitional")),
            ("missing_release_states", lambda m: m.pop("known_release_states")),
            ("empty_release_states", lambda m: m.update(known_release_states=[])),
            ("floor_not_first", lambda m: m.update(upgrade_floor_generation="1.0.1")),
            ("floor_not_semver", lambda m: m.update(upgrade_floor_generation="v1.0.0")),
            ("unsorted_generations", lambda m: m["known_release_states"].reverse()),
            (
                "duplicate_generation",
                lambda m: m["known_release_states"][1].update(generation=m["known_release_states"][0]["generation"]),
            ),
            ("missing_migration_ids", lambda m: m["known_release_states"][0].pop("migration_ids")),
            ("invalid_generation", lambda m: m["known_release_states"][0].update(generation="1.0")),
            ("wrong_leaf_count", lambda m: m["known_release_states"][0]["leaf_ids"].pop()),
            ("unknown_leaf", lambda m: self._replace_leaf(m, "unmanifested")),
            ("leaf_not_on_disk", lambda m: self._replace_leaf(m, "assets.0101_seed_canonical_missing_status")),
            (
                "migration_unknown",
                lambda m: m["known_release_states"][0].update(
                    migration_ids=sorted(
                        set(m["known_release_states"][0]["migration_ids"]) | {"assets.9999_unmanifested"}
                    )
                ),
            ),
            (
                "migration_not_on_disk",
                lambda m: m["known_release_states"][0].update(
                    migration_ids=sorted(
                        (set(m["known_release_states"][0]["migration_ids"]) - {"assets.0001_baseline"})
                        | {"assets.0101_seed_canonical_missing_status"}
                    )
                ),
            ),
            (
                "migration_missing_leaf",
                lambda m: m["known_release_states"][0]["migration_ids"].remove(
                    m["known_release_states"][0]["leaf_ids"][0]
                ),
            ),
            (
                "migrations_not_monotonic",
                lambda m: m["known_release_states"][0].update(
                    migration_ids=list(m["known_release_states"][1]["migration_ids"])
                ),
            ),
            (
                "current_leaf_stale",
                lambda m: m["known_release_states"][-1].update(leaf_ids=list(m["known_release_states"][0]["leaf_ids"])),
            ),
            (
                "current_migration_stale",
                lambda m: m["known_release_states"][-1]["migration_ids"].remove("assets.0001_baseline"),
            ),
            ("checkpoint_unknown", lambda m: m.update(required_checkpoints=["1.9.0"])),
            ("checkpoint_unsorted", lambda m: m.update(required_checkpoints=["1.2.0", "1.0.2"])),
            ("checkpoint_floor", lambda m: m.update(required_checkpoints=["1.0.0"])),
            ("checkpoint_current", lambda m: m.update(required_checkpoints=["1.4.0"])),
        )
        for name, mutate in cases:
            with self.subTest(name=name):
                manifest = self._copy()
                mutate(manifest)
                with self.assertRaises(ValueError):
                    validate_preflight_manifest(self.inventory, manifest)

    def _replace_leaf(self, manifest, replacement):
        leaves = list(manifest["known_release_states"][0]["leaf_ids"])
        index = next(i for i, leaf in enumerate(leaves) if leaf.startswith("assets."))
        leaves[index] = replacement
        manifest["known_release_states"][0]["leaf_ids"] = sorted(leaves)

    def test_valid_required_checkpoints_pass_structural_validation(self):
        manifest = self._copy()
        manifest["required_checkpoints"] = ["1.2.0"]
        validate_preflight_manifest(self.inventory, manifest)

    def test_render_preflight_manifest_refreshes_only_source_derived_fields(self):
        stale = self._copy()
        stale["replaced_ids"] = []
        stale["post_transition_ids"] = []
        stale["post_transition_leaf_ids"] = []
        refreshed = json.loads(render_preflight_manifest(self.inventory, stale))
        for field in ("replaced_ids", "post_transition_ids", "post_transition_leaf_ids", "current_leaf_ids"):
            self.assertEqual(refreshed[field], self.manifest[field])
        self.assertEqual(refreshed["known_release_states"], self.manifest["known_release_states"])
        self.assertEqual(refreshed["required_checkpoints"], self.manifest["required_checkpoints"])
        validate_preflight_manifest(self.inventory, refreshed)

    def test_missing_replacement_id_fails_closed(self):
        manifest = self._copy()
        manifest["replacement_ids"].pop()
        with self.assertRaisesRegex(ValueError, "legacy identities|replacement_ids"):
            validate_preflight_manifest(self.inventory, manifest)

    def test_missing_post_transition_leaf_fails_closed(self):
        manifest = self._copy()
        manifest["post_transition_leaf_ids"].pop()
        with self.assertRaisesRegex(ValueError, "post_transition_leaf_ids"):
            validate_preflight_manifest(self.inventory, manifest)

    def test_unexpected_transitional_layout_fails_closed_against_normalized_source(self):
        manifest = self._copy()
        manifest["layout"] = "transitional"
        with self.assertRaisesRegex(ValueError, "layout"):
            validate_preflight_manifest(self.inventory, manifest)

    def test_legacy_identity_drift_between_source_and_manifest_fails_closed(self):
        manifest = self._copy()
        manifest["historical_ids"].remove(manifest["historical_ids"][0])
        manifest["replacement_target_ids"].remove(manifest["replacement_target_ids"][0])
        with self.assertRaisesRegex(ValueError, "legacy identities"):
            validate_preflight_manifest(self.inventory, manifest)

    def test_unexpected_first_party_baseline_mutation_fails_closed(self):
        manifest = self._copy()
        manifest["baseline_ids"].append("assets.9999_unmanifested")
        with self.assertRaisesRegex(ValueError, "baseline_ids"):
            validate_preflight_manifest(self.inventory, manifest)

    def test_checked_inventory_is_current(self):
        checked = (self.repository_root / "scripts" / "migration_audit.json").read_text(encoding="utf-8")
        self.assertEqual(render_inventory(self.inventory), checked)

    def test_missing_historical_snapshot_tag_fails_closed(self):
        with patch("scripts.migration_audit._resolve_release_tag", return_value=None):
            with self.assertRaisesRegex(ValueError, "tag is unavailable"):
                validate_preflight_manifest_git_objects(self.manifest, self.repository_root)

    def test_release_snapshot_leaf_mismatch_fails_closed(self):
        manifest = self._copy()
        self._replace_leaf(manifest, "assets.0007_asset_type_identity_guard")
        validate_preflight_manifest(self.inventory, manifest)
        with self.assertRaisesRegex(ValueError, "leaves do not match"):
            validate_preflight_manifest_git_objects(manifest, self.repository_root)

    def test_release_snapshot_migration_mismatch_fails_closed(self):
        manifest = self._copy()
        manifest["known_release_states"][0]["migration_ids"].remove("assets.0001_baseline")
        validate_preflight_manifest(self.inventory, manifest)
        with self.assertRaisesRegex(ValueError, "migration IDs do not match"):
            validate_preflight_manifest_git_objects(manifest, self.repository_root)

    def test_release_snapshot_replaced_identity_mismatch_fails_closed(self):
        manifest = self._copy()
        legacy = sorted(
            set(manifest["replaced_ids"]) - set(manifest["historical_ids"]) - set(manifest["replacement_ids"])
        )
        manifest["replaced_ids"].remove(legacy[0])
        with self.assertRaisesRegex(ValueError, "recorded migration IDs do not match"):
            validate_preflight_manifest_git_objects(manifest, self.repository_root)

    def test_released_migration_immutability_helpers_reject_modified_and_deleted_files(self):
        path = "itambox/core/migrations/0001_baseline.py"
        with self.assertRaisesRegex(ValueError, "modified after publication"):
            _validate_published_migrations_unchanged(
                [{"path": path, "source": "# tampered\n"}],
                self.repository_root,
            )
        with self.assertRaisesRegex(ValueError, "deleted after publication"):
            _validate_published_migrations_unchanged(
                [{"path": "itambox/core/migrations/9999_missing.py", "source": ""}],
                self.repository_root,
            )


if __name__ == "__main__":
    unittest.main()
